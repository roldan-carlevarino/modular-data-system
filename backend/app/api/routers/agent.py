"""Knowledge agent: watches Intel (and related modules) and improves it on its own.

Loop (background thread, every AGENT_DETECT_HOURS):
  1. detectors (SQL/Python, no LLM) produce findings: incomplete blocks, empty
     concepts, broken [[links]], weak explanations (from review lapses), fading
     concepts, duplicates, projects with focus time but no notes;
  2. rule actions are applied directly (link typo fixes, reminders);
  3. writing tasks (complete / create / rewrite a block) are queued for the local
     knowledge worker (AGENT_MODEL on Ollama) and applied automatically when the
     result passes validation.

The owner's notes are never edited on the agent's own: every change to an
existing block (or to the concept tree) becomes an agent_proposal that he
accepts or rejects from the dashboard. Everything else (reminders, new notes
marked with a post-it, ...) is logged in agent_action with what is needed to
undo it, and block snapshots go to knowledge_block_revision.
Undoing 3 changes of the same kind within 30 days pauses that kind.
"""
import difflib
import json
import os
import re
import threading
import time
from datetime import datetime, timedelta, timezone
from typing import Optional

import psycopg2
import psycopg2.extras
from fastapi import APIRouter, BackgroundTasks, Body, HTTPException

import intel_cards
from routers import intel_review
from routers.tz import LOCAL_TZ, local_now

router = APIRouter(prefix="/agent", tags=["Agent"])

AGENT_ENABLED = os.getenv("AGENT_ENABLED", "1") == "1"
DETECT_EVERY = timedelta(hours=float(os.getenv("AGENT_DETECT_HOURS", "6")))
MAX_EDITS_PER_DAY = int(os.getenv("AGENT_MAX_EDITS_PER_DAY", "10"))
USER_EDIT_GRACE = timedelta(hours=24)
BLOCK_COOLDOWN = timedelta(days=7)
TASK_LEASE_MINUTES = 30
MAX_NOTE_CHARS = 7000  # longer notes don't fit the prompt, so the LLM never rewrites them
MAX_PENDING_PROPOSALS = 10
PAUSE_AFTER_UNDOS = 3
MIN_CONFIDENCE = 0.6
LLM_KINDS = {"block_todo": "complete", "block_thin": "complete",
             "concept_empty": "create", "weak_block": "rewrite"}
KIND_LABELS = {
    "block_todo": "Incomplete block", "block_thin": "Thin block", "concept_empty": "Empty concept",
    "broken_link": "Broken link", "weak_block": "Hard-to-remember block",
    "fading_concept": "Fading concept", "duplicate_blocks": "Possible duplicate",
    "duplicate_concepts": "Duplicate concept", "undocumented_project": "Undocumented project",
}

TODO_RE = re.compile(r"\b(TODO|TBD|FIXME|PENDIENTE|COMPLETAR)\b|\?\?\?|^\s*(\.\.\.|…)\s*$", re.M)
HEADING_RE = re.compile(r"^(#{1,6})\s+\S")
LINK_RE = re.compile(r"\[\[([^\]|\n]+)(?:\|[^\]\n]+)?\]\]")
FENCE_RE = re.compile(r"```[\s\S]*?```")
WORD_RE = re.compile(r"\w+", re.U)

_scheduler = {"started": False, "last_detect": None}


def _conn():
    return psycopg2.connect(os.getenv("TASKS_URL"), sslmode="require")


def _dict_cur(conn):
    return conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)


def migrate():
    conn = _conn()
    try:
        cur = conn.cursor()
        cur.execute("""
            CREATE TABLE IF NOT EXISTS knowledge_block_revision (
                id BIGSERIAL PRIMARY KEY,
                block_id INTEGER NOT NULL REFERENCES knowledge_blocks(id) ON DELETE CASCADE,
                content TEXT,
                name TEXT,
                source TEXT NOT NULL,          -- user | agent | undo
                agent_action_id INTEGER,
                created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            )
        """)
        cur.execute("CREATE INDEX IF NOT EXISTS knowledge_block_revision_block_idx ON knowledge_block_revision(block_id, created_at DESC)")
        cur.execute("""
            CREATE TABLE IF NOT EXISTS agent_finding (
                id SERIAL PRIMARY KEY,
                kind TEXT NOT NULL,
                subject_type TEXT NOT NULL,
                subject_id INTEGER NOT NULL,
                fingerprint TEXT NOT NULL UNIQUE,
                severity REAL NOT NULL DEFAULT 0.5,
                data JSONB NOT NULL DEFAULT '{}'::jsonb,
                status TEXT NOT NULL DEFAULT 'open',   -- open|queued|acted|skipped|resolved|dismissed
                first_seen TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                last_seen TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                resolved_at TIMESTAMPTZ
            )
        """)
        cur.execute("CREATE INDEX IF NOT EXISTS agent_finding_status_idx ON agent_finding(status)")
        cur.execute("""
            CREATE TABLE IF NOT EXISTS agent_action (
                id SERIAL PRIMARY KEY,
                finding_id INTEGER REFERENCES agent_finding(id) ON DELETE SET NULL,
                kind TEXT NOT NULL,
                finding_kind TEXT,
                subject_type TEXT,
                subject_id INTEGER,
                summary TEXT NOT NULL,
                undo JSONB,
                status TEXT NOT NULL DEFAULT 'applied',  -- applied|undone
                source TEXT NOT NULL DEFAULT 'rule',     -- rule|llm
                model TEXT,
                created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                undone_at TIMESTAMPTZ
            )
        """)
        cur.execute("CREATE INDEX IF NOT EXISTS agent_action_created_idx ON agent_action(created_at DESC)")
        cur.execute("""
            CREATE TABLE IF NOT EXISTS agent_reminder (
                id SERIAL PRIMARY KEY,
                finding_id INTEGER REFERENCES agent_finding(id) ON DELETE CASCADE,
                text TEXT NOT NULL,
                subject_type TEXT,
                subject_id INTEGER,
                status TEXT NOT NULL DEFAULT 'open',    -- open|done|dismissed
                created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                resolved_at TIMESTAMPTZ
            )
        """)
        cur.execute("""
            CREATE TABLE IF NOT EXISTS agent_task (
                id SERIAL PRIMARY KEY,
                finding_id INTEGER NOT NULL REFERENCES agent_finding(id) ON DELETE CASCADE,
                kind TEXT NOT NULL,                      -- complete|create|rewrite
                status TEXT NOT NULL DEFAULT 'pending',  -- pending|in_progress|done|failed
                worker_id TEXT,
                attempts INTEGER NOT NULL DEFAULT 0,
                claimed_at TIMESTAMPTZ,
                finished_at TIMESTAMPTZ,
                error TEXT,
                created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            )
        """)
        cur.execute("CREATE INDEX IF NOT EXISTS agent_task_status_idx ON agent_task(status, id)")
        cur.execute("""
            CREATE TABLE IF NOT EXISTS agent_proposal (
                id SERIAL PRIMARY KEY,
                kind TEXT NOT NULL,                    -- block_edit | concept_move
                tool TEXT NOT NULL,                    -- what produced it (patch_block, rewrite, fix_link...)
                block_id INTEGER REFERENCES knowledge_blocks(id) ON DELETE CASCADE,
                concept_id INTEGER REFERENCES knowledge_concepts(id) ON DELETE CASCADE,
                finding_id INTEGER REFERENCES agent_finding(id) ON DELETE SET NULL,
                before_hash TEXT,
                new_content TEXT,
                data JSONB NOT NULL DEFAULT '{}'::jsonb,
                summary TEXT NOT NULL,
                source TEXT NOT NULL DEFAULT 'rule',
                model TEXT,
                status TEXT NOT NULL DEFAULT 'pending', -- pending|accepted|rejected|stale|superseded
                created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                resolved_at TIMESTAMPTZ
            )
        """)
        cur.execute("CREATE INDEX IF NOT EXISTS agent_proposal_status_idx ON agent_proposal(status, created_at DESC)")
        cur.execute("ALTER TABLE agent_task ADD COLUMN IF NOT EXISTS before_hash TEXT")
        cur.execute("ALTER TABLE agent_task ADD COLUMN IF NOT EXISTS instructions TEXT")
        conn.commit()
    finally:
        conn.close()


# ---------- revisions (also used by intel.py for user edits) ----------

def record_revision(cur, block_id, content, name, source, action_id=None):
    cur.execute("""
        INSERT INTO knowledge_block_revision (block_id, content, name, source, agent_action_id)
        VALUES (%s, %s, %s, %s, %s)
    """, (block_id, content, name, source, action_id))


# ---------- text helpers ----------

def _note_prefix_and_body(content):
    content = content or ""
    m = intel_cards.NOTE_PREFIX_RE.match(content)
    return (m.group(0), content[m.end():]) if m else ("", content)


def prose_of(content):
    """Block text without post-its and fenced code/diagrams/charts."""
    return FENCE_RE.sub(" ", intel_cards.strip_notes(content or "")).strip()


def empty_sections(body):
    """Headings immediately followed by another heading of the same/higher level or EOF."""
    lines = [ln for ln in body.splitlines() if ln.strip()]
    out = []
    for i, ln in enumerate(lines):
        m = HEADING_RE.match(ln)
        if not m or len(m.group(1)) == 1:
            continue
        nxt = lines[i + 1] if i + 1 < len(lines) else None
        n = HEADING_RE.match(nxt) if nxt else None
        if nxt is None or (n and len(n.group(1)) <= len(m.group(1))):
            out.append(ln.strip())
    return out


def _shingles(text, k=3):
    words = [w.lower() for w in WORD_RE.findall(text)]
    return {" ".join(words[i:i + k]) for i in range(max(0, len(words) - k + 1))}


def _jaccard(a, b):
    return len(a & b) / len(a | b) if a and b else 0.0


def _norm(s):
    return re.sub(r"\s+", " ", (s or "").strip().lower())


# ---------- detectors ----------

def _load_blocks(cur):
    cur.execute("""
        SELECT b.id, b.concept_id, b.name, b.block_type, b.content, c.name AS concept_name
        FROM knowledge_blocks b JOIN knowledge_concepts c ON c.id = b.concept_id
        ORDER BY b.id
    """)
    return cur.fetchall()


def detect(cur):
    """Return the current list of findings (dicts)."""
    blocks = _load_blocks(cur)
    cur.execute("SELECT id, name, parent_concept_id FROM knowledge_concepts")
    concepts = cur.fetchall()
    names = {_norm(c["name"]): c for c in concepts}
    found = []

    def add(kind, stype, sid, severity, data, key=None):
        found.append({"kind": kind, "subject_type": stype, "subject_id": sid, "severity": severity,
                      "data": data, "fingerprint": f"{kind}:{stype}:{key or sid}"})

    for b in blocks:
        body = intel_cards.strip_notes(b["content"] or "")
        prose = prose_of(b["content"])
        title = b["name"] or b["concept_name"]
        todos = sorted({m.group(0).strip() for m in TODO_RE.finditer(prose)})
        sections = empty_sections(prose)
        if todos or sections:
            add("block_todo", "block", b["id"], 0.8,
                {"title": title, "markers": todos[:5], "empty_sections": sections[:5]})
        elif (len(prose) < 120 and "```" not in body and "![" not in body
              and (b["block_type"] or "") != "code"):
            add("block_thin", "block", b["id"], 0.5, {"title": title, "chars": len(prose)})

        missing = sorted({m.group(1).strip() for m in LINK_RE.finditer(prose)
                          if _norm(m.group(1)) not in names})
        if missing:
            add("broken_link", "block", b["id"], 0.7, {"title": title, "missing": missing[:10]})

    with_blocks = {b["concept_id"] for b in blocks}
    parents = {c["parent_concept_id"] for c in concepts if c["parent_concept_id"]}
    for c in concepts:
        if c["id"] not in with_blocks and c["id"] not in parents:
            add("concept_empty", "concept", c["id"], 0.6, {"title": c["name"]})

    seen = {}
    for c in concepts:
        k = _norm(c["name"])
        if k in seen:
            a, b2 = sorted((seen[k]["id"], c["id"]))
            add("duplicate_concepts", "concept", a, 0.7, {"title": c["name"], "other_id": b2}, key=f"{a}-{b2}")
        else:
            seen[k] = c

    # Weak explanations: several cards of the block keep being forgotten.
    cur.execute("""
        SELECT block_id, COUNT(*) FILTER (WHERE lapses >= 3) AS hard,
               COUNT(*) FILTER (WHERE status = 'leech') AS leeches
        FROM knowledge_card GROUP BY block_id
        HAVING COUNT(*) FILTER (WHERE lapses >= 3) >= 2 OR COUNT(*) FILTER (WHERE status = 'leech') >= 1
    """)
    by_id = {b["id"]: b for b in blocks}
    for r in cur.fetchall():
        b = by_id.get(r["block_id"])
        if b:
            add("weak_block", "block", b["id"], 0.9,
                {"title": b["name"] or b["concept_name"], "hard_cards": r["hard"], "leeches": r["leeches"]})

    # Fading concepts: low average recall over reviewed cards.
    cur.execute("""
        SELECT k.id, k.state, k.step, k.stability, k.difficulty, k.due, k.last_review, k.reps,
               b.concept_id
        FROM knowledge_card k JOIN knowledge_blocks b ON b.id = k.block_id
        WHERE k.status = 'active' AND k.reps > 0
    """)
    sched = intel_review.make_scheduler(0.9, fuzz=False)
    now = datetime.now(timezone.utc)
    agg = {}
    for r in cur.fetchall():
        a = agg.setdefault(r["concept_id"], [0.0, 0, 0])
        a[0] += intel_review.retrievability(sched, r, now)
        a[1] += 1
        a[2] += 1 if intel_review._aware(r["due"]) <= now else 0
    cnames = {c["id"]: c["name"] for c in concepts}
    for cid, (total, n, due) in agg.items():
        if n >= 3 and due and total / n < 0.7:
            add("fading_concept", "concept", cid, 0.6,
                {"title": cnames.get(cid, f"#{cid}"), "recall": round(total / n, 2), "due": due})

    # Near-duplicate blocks (word 3-shingles).
    sh = [(b["id"], b["name"] or b["concept_name"], _shingles(prose_of(b["content"])))
          for b in blocks]
    sh = [x for x in sh if len(x[2]) >= 40]
    for i in range(len(sh)):
        for j in range(i + 1, len(sh)):
            if _jaccard(sh[i][2], sh[j][2]) >= 0.6:
                add("duplicate_blocks", "block", sh[i][0], 0.5,
                    {"title": sh[i][1], "other_id": sh[j][0], "other_title": sh[j][1]},
                    key=f"{sh[i][0]}-{sh[j][0]}")

    found.extend(_detect_projects(cur))
    return found


def _detect_projects(cur):
    """Projects with >= 3h of focus in 30 days but few Intel blocks."""
    cur.execute("SAVEPOINT agent_projects")
    try:
        cur.execute("""
            WITH focus AS (
                SELECT f.ref_id AS project_id,
                       SUM(LEAST(EXTRACT(EPOCH FROM (COALESCE(f.finished, NOW()) - f.started)), 7200)) / 3600.0 AS hours
                FROM pomodoro_focus_log f
                WHERE f.ref_type <> 'manual' AND f.ref_id > 0 AND f.started > NOW() - INTERVAL '30 days'
                GROUP BY f.ref_id
            )
            SELECT p.id, p.name, f.hours,
                   (SELECT COUNT(DISTINCT b.id) FROM knowledge_blocks b
                    LEFT JOIN knowledge_block_projects bp ON bp.block_id = b.id
                    LEFT JOIN knowledge_concept_projects cp ON cp.concept_id = b.concept_id
                    WHERE bp.project_id = p.id OR cp.project_id = p.id) AS blocks
            FROM focus f JOIN projects p ON p.id = f.project_id
            WHERE f.hours >= 3
        """)
        rows = cur.fetchall()
        cur.execute("RELEASE SAVEPOINT agent_projects")
    except psycopg2.Error:
        cur.execute("ROLLBACK TO SAVEPOINT agent_projects")
        return []
    out = []
    for r in rows:
        hours = float(r["hours"])
        if r["blocks"] < max(1, int(hours // 4)):
            out.append({"kind": "undocumented_project", "subject_type": "project", "subject_id": r["id"],
                        "severity": 0.6, "fingerprint": f"undocumented_project:project:{r['id']}",
                        "data": {"title": r["name"], "hours": round(hours, 1), "blocks": r["blocks"]}})
    return out


# ---------- planning ----------

def _paused_kinds(cur):
    """Finding kinds / brain tools whose changes the owner undid or rejected 3+ times in 30 days.
    Writing the brain requested counts for its finding kind and for request_writing."""
    cur.execute("""
        WITH undone AS (
            SELECT a.finding_kind AS k, f.data->>'requested_by' AS requested_by
            FROM agent_action a LEFT JOIN agent_finding f ON f.id = a.finding_id
            WHERE a.status = 'undone' AND a.undone_at > NOW() - INTERVAL '30 days'
            UNION ALL
            SELECT COALESCE(f.kind, p.tool), f.data->>'requested_by'
            FROM agent_proposal p LEFT JOIN agent_finding f ON f.id = p.finding_id
            WHERE p.status = 'rejected' AND p.resolved_at > NOW() - INTERVAL '30 days'
        )
        SELECT k FROM (
            SELECT k FROM undone WHERE k IS NOT NULL
            UNION ALL
            SELECT 'request_writing' FROM undone WHERE requested_by = 'brain'
        ) x GROUP BY k HAVING COUNT(*) >= %s
    """, (PAUSE_AFTER_UNDOS,))
    return {r["k"] for r in cur.fetchall()}


def _local_day_start():
    n = local_now()
    return datetime(n.year, n.month, n.day, tzinfo=LOCAL_TZ)


def _block_is_busy(cur, block_id):
    """User edited it recently, or the agent already touched it this week."""
    cur.execute("""
        SELECT EXISTS (SELECT 1 FROM knowledge_block_revision
                       WHERE block_id = %s AND source = 'user' AND created_at > NOW() - %s)
            OR EXISTS (SELECT 1 FROM agent_action
                       WHERE subject_type = 'block' AND subject_id = %s AND source = 'llm'
                         AND created_at > NOW() - %s) AS busy
    """, (block_id, USER_EDIT_GRACE, block_id, BLOCK_COOLDOWN))
    return cur.fetchone()["busy"]


def _reminder(cur, finding, text):
    cur.execute("""
        INSERT INTO agent_reminder (finding_id, text, subject_type, subject_id)
        SELECT %s, %s, %s, %s
        WHERE NOT EXISTS (SELECT 1 FROM agent_reminder WHERE finding_id = %s AND status = 'open')
        RETURNING id
    """, (finding["id"], text, finding["subject_type"], finding["subject_id"], finding["id"]))
    r = cur.fetchone()
    if r:
        _log_action(cur, finding, "reminder", text, {"reminder_id": r["id"]})


def _log_action(cur, finding, kind, summary, undo, source="rule", model=None):
    cur.execute("""
        INSERT INTO agent_action (finding_id, kind, finding_kind, subject_type, subject_id, summary, undo, source, model)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s) RETURNING id
    """, (finding["id"] if finding else None, kind, finding["kind"] if finding else None,
          finding["subject_type"] if finding else None, finding["subject_id"] if finding else None,
          summary[:300], json.dumps(undo) if undo is not None else None, source, model))
    return cur.fetchone()["id"]


def _set_finding(cur, finding_id, status):
    cur.execute("UPDATE agent_finding SET status = %s WHERE id = %s", (status, finding_id))


def _apply_block_edit(cur, block_id, new_body, note, finding, kind, source, model=None, summary=None):
    """Replace a block's body (keeping user post-its), add an agent post-it,
    snapshot before/after and resync review cards. Returns the action id."""
    cur.execute("SELECT content, name FROM knowledge_blocks WHERE id = %s FOR UPDATE", (block_id,))
    row = cur.fetchone()
    if not row:
        raise ValueError("block disappeared")
    before = row["content"] or ""
    notes, _ = _note_prefix_and_body(before)
    agent_note = f":::note\n🤖 {note}\n:::\n" if note else ""
    new_content = notes + agent_note + new_body.lstrip("\n")
    from routers.intel import _extract_title
    new_name = _extract_title(new_content) or row["name"]
    action_id = _log_action(cur, finding, kind, summary or note or kind, {
        "type": "block_edit", "block_id": block_id, "before": before, "before_name": row["name"],
        "after_hash": intel_cards.content_hash(new_content)}, source=source, model=model)
    cur.execute("UPDATE knowledge_blocks SET content = %s, name = %s WHERE id = %s",
                (new_content, new_name, block_id))
    record_revision(cur, block_id, new_content, new_name, "agent", action_id)
    intel_review.sync_block_cards(cur, block_id, new_content)
    return action_id


def propose_block_edit(cur, block_id, new_body, summary, tool, source, finding=None, model=None):
    """Store a suggested new body for a block; the owner accepts or rejects it."""
    cur.execute("SELECT content FROM knowledge_blocks WHERE id = %s", (block_id,))
    row = cur.fetchone()
    if not row:
        raise ValueError("block disappeared")
    before = row["content"] or ""
    notes, body = _note_prefix_and_body(before)
    if new_body.strip() == body.strip():
        return None
    cur.execute("SELECT COUNT(*) AS n FROM agent_proposal WHERE status = 'pending'")
    if cur.fetchone()["n"] >= MAX_PENDING_PROPOSALS:
        raise ValueError(f"{MAX_PENDING_PROPOSALS} proposals are already waiting for the owner")
    cur.execute("UPDATE agent_proposal SET status = 'superseded', resolved_at = NOW() "
                "WHERE block_id = %s AND status = 'pending'", (block_id,))
    cur.execute("""
        INSERT INTO agent_proposal (kind, tool, block_id, finding_id, before_hash, new_content, summary, source, model)
        VALUES ('block_edit', %s, %s, %s, %s, %s, %s, %s, %s) RETURNING id
    """, (tool, block_id, finding["id"] if finding else None, intel_cards.content_hash(before),
          notes + new_body.lstrip("\n"), summary[:300], source, model))
    return cur.fetchone()["id"]


def propose_concept_move(cur, concept_id, new_parent_id, summary, source, model=None):
    cur.execute("SELECT COUNT(*) AS n FROM agent_proposal WHERE status = 'pending'")
    if cur.fetchone()["n"] >= MAX_PENDING_PROPOSALS:
        raise ValueError(f"{MAX_PENDING_PROPOSALS} proposals are already waiting for the owner")
    cur.execute("UPDATE agent_proposal SET status = 'superseded', resolved_at = NOW() "
                "WHERE kind = 'concept_move' AND concept_id = %s AND status = 'pending'", (concept_id,))
    cur.execute("""
        INSERT INTO agent_proposal (kind, tool, concept_id, data, summary, source, model)
        VALUES ('concept_move', 'move_concept', %s, %s, %s, %s, %s) RETURNING id
    """, (concept_id, json.dumps({"new_parent_id": new_parent_id}), summary[:300], source, model))
    return cur.fetchone()["id"]


def accept_proposal(cur, proposal_id):
    cur.execute("SELECT * FROM agent_proposal WHERE id = %s FOR UPDATE", (proposal_id,))
    p = cur.fetchone()
    if not p:
        raise HTTPException(404, "Proposal not found")
    if p["status"] != "pending":
        raise HTTPException(409, f"Proposal is {p['status']}")
    if p["kind"] in ("profile_update", "goal_create", "goal_update"):
        from routers import agent_goals
        try:
            undo = agent_goals.accept(cur, p)
        except ValueError as e:
            raise HTTPException(409, str(e))
        action_id = _log_action(cur, {"id": None, "kind": p["tool"], "subject_type": "goal",
                                      "subject_id": undo.get("goal_id")},
                                p["kind"], f"Accepted: {p['summary']}", undo, source="proposal", model=p["model"])
        cur.execute("UPDATE agent_proposal SET status = 'accepted', resolved_at = NOW() WHERE id = %s", (proposal_id,))
        return action_id
    kind = p["tool"]
    if p["finding_id"]:
        cur.execute("SELECT kind FROM agent_finding WHERE id = %s", (p["finding_id"],))
        row = cur.fetchone()
        kind = row["kind"] if row else kind
    fake_finding = {"id": p["finding_id"], "kind": kind, "subject_type": "block", "subject_id": p["block_id"]}
    if p["kind"] == "block_edit":
        cur.execute("SELECT content FROM knowledge_blocks WHERE id = %s FOR UPDATE", (p["block_id"],))
        row = cur.fetchone()
        if not row or intel_cards.content_hash(row["content"] or "") != p["before_hash"]:
            cur.execute("UPDATE agent_proposal SET status = 'stale', resolved_at = NOW() WHERE id = %s", (proposal_id,))
            raise HTTPException(409, "The note changed since the proposal; it is no longer valid")
        _, body = _note_prefix_and_body(p["new_content"] or "")
        action_id = _apply_block_edit(cur, p["block_id"], body, None, fake_finding, kind, "proposal",
                                      p["model"], summary=f"Accepted: {p['summary']}")
    else:
        new_parent = (p["data"] or {}).get("new_parent_id")
        cur.execute("SELECT parent_concept_id, name FROM knowledge_concepts WHERE id = %s", (p["concept_id"],))
        c = cur.fetchone()
        if not c:
            raise HTTPException(404, "Concept no longer exists")
        if new_parent:
            cur.execute("""
                WITH RECURSIVE d AS (SELECT id FROM knowledge_concepts WHERE id = %s
                    UNION ALL SELECT k.id FROM knowledge_concepts k JOIN d ON k.parent_concept_id = d.id)
                SELECT 1 FROM d WHERE id = %s""", (p["concept_id"], new_parent))
            if cur.fetchone():
                raise HTTPException(409, "That move would create a cycle")
        cur.execute("UPDATE knowledge_concepts SET parent_concept_id = %s WHERE id = %s", (new_parent, p["concept_id"]))
        action_id = _log_action(cur, {**fake_finding, "subject_type": "concept", "subject_id": p["concept_id"]},
                                "move_concept", f"Accepted: {p['summary']}",
                                {"type": "concept_move", "concept_id": p["concept_id"],
                                 "old_parent_id": c["parent_concept_id"]}, source="proposal", model=p["model"])
    cur.execute("UPDATE agent_proposal SET status = 'accepted', resolved_at = NOW() WHERE id = %s", (proposal_id,))
    if p["finding_id"]:
        _set_finding(cur, p["finding_id"], "acted")
    return action_id


def reject_proposal(cur, proposal_id):
    cur.execute("""UPDATE agent_proposal SET status = 'rejected', resolved_at = NOW()
                   WHERE id = %s AND status = 'pending' RETURNING finding_id""", (proposal_id,))
    row = cur.fetchone()
    if not row:
        raise HTTPException(404, "Pending proposal not found")
    if row["finding_id"]:
        _set_finding(cur, row["finding_id"], "dismissed")


def _fix_links(cur, finding, concept_names):
    """Fix [[typo]] links with a confident match; remind about the rest."""
    cur.execute("SELECT content FROM knowledge_blocks WHERE id = %s", (finding["subject_id"],))
    row = cur.fetchone()
    if not row:
        return
    content = row["content"] or ""
    fixes, unknown = {}, []
    lower = {_norm(n): n for n in concept_names}
    for missing in finding["data"].get("missing", []):
        match = difflib.get_close_matches(_norm(missing), list(lower), n=1, cutoff=0.85)
        if match:
            fixes[missing] = lower[match[0]]
        else:
            unknown.append(missing)
    if fixes:
        def repl(m):
            target = fixes.get(m.group(1).strip())
            return m.group(0).replace(m.group(1), target, 1) if target else m.group(0)
        notes, body = _note_prefix_and_body(content)
        new_body = LINK_RE.sub(repl, body)
        summary = "Fixed links: " + ", ".join(f"[[{a}]] → [[{b}]]" for a, b in fixes.items())
        try:
            propose_block_edit(cur, finding["subject_id"], new_body, summary, "fix_link", "rule", finding)
        except ValueError:
            # Proposal queue full: keep the finding open so a later cycle proposes it.
            if unknown:
                _reminder(cur, finding, f"«{finding['data']['title']}» links to missing concept(s): "
                                        + ", ".join(f"[[{u}]]" for u in unknown))
            return
    if unknown:
        _reminder(cur, finding, f"«{finding['data']['title']}» links to missing concept(s): "
                                + ", ".join(f"[[{u}]]" for u in unknown))
    _set_finding(cur, finding["id"], "acted")


def plan(cur):
    """Act on open findings: rule actions now, writing tasks for the LLM."""
    paused = _paused_kinds(cur)
    cur.execute("""
        SELECT id, kind, subject_type, subject_id, severity, data FROM agent_finding
        WHERE status = 'open' ORDER BY severity DESC, id
    """)
    findings = cur.fetchall()
    cur.execute("SELECT name FROM knowledge_concepts")
    concept_names = [r["name"] for r in cur.fetchall()]
    cur.execute("SELECT COUNT(*) AS n FROM agent_task WHERE created_at >= %s", (_local_day_start(),))
    budget = MAX_EDITS_PER_DAY - cur.fetchone()["n"]
    queued = 0
    for f in findings:
        if f["kind"] in paused:
            continue
        d, kind = f["data"], f["kind"]
        if kind == "broken_link":
            _fix_links(cur, f, concept_names)
        elif kind == "fading_concept":
            _reminder(cur, f, f"Review «{d['title']}» — recall ≈ {round(d['recall'] * 100)}%, {d['due']} card(s) due")
            _set_finding(cur, f["id"], "acted")
        elif kind == "duplicate_blocks":
            _reminder(cur, f, f"«{d['title']}» and «{d['other_title']}» look like duplicates — consider merging")
            _set_finding(cur, f["id"], "acted")
        elif kind == "duplicate_concepts":
            _reminder(cur, f, f"Concept «{d['title']}» exists twice in Intel")
            _set_finding(cur, f["id"], "acted")
        elif kind == "undocumented_project":
            _reminder(cur, f, f"{d['hours']}h on «{d['title']}» in 30 days with {d['blocks']} Intel block(s) "
                              "— write down what you learned")
            _set_finding(cur, f["id"], "acted")
        elif kind in LLM_KINDS:
            if budget <= 0:
                continue
            if f["subject_type"] == "block":
                if _block_is_busy(cur, f["subject_id"]):
                    continue
                cur.execute("SELECT content FROM knowledge_blocks WHERE id = %s", (f["subject_id"],))
                row = cur.fetchone()
                if not row or len(intel_cards.strip_notes(row["content"] or "")) > MAX_NOTE_CHARS:
                    _set_finding(cur, f["id"], "skipped")
                    continue
            cur.execute("INSERT INTO agent_task (finding_id, kind) VALUES (%s, %s)", (f["id"], LLM_KINDS[kind]))
            _set_finding(cur, f["id"], "queued")
            budget -= 1
            queued += 1
    return queued


def run_cycle(plan_actions=True):
    """Detect -> upsert findings -> resolve vanished ones -> plan (rule mode)."""
    conn = _conn()
    try:
        cur = _dict_cur(conn)
        found = detect(cur)
        fps = []
        for f in found:
            fps.append(f["fingerprint"])
            cur.execute("""
                INSERT INTO agent_finding (kind, subject_type, subject_id, fingerprint, severity, data)
                VALUES (%s, %s, %s, %s, %s, %s)
                ON CONFLICT (fingerprint) DO UPDATE SET
                    last_seen = NOW(), severity = EXCLUDED.severity, data = EXCLUDED.data,
                    status = CASE WHEN agent_finding.status = 'resolved' THEN 'open' ELSE agent_finding.status END,
                    resolved_at = CASE WHEN agent_finding.status = 'resolved' THEN NULL ELSE agent_finding.resolved_at END
            """, (f["kind"], f["subject_type"], f["subject_id"], f["fingerprint"], f["severity"],
                  json.dumps(f["data"])))
        cur.execute("""
            UPDATE agent_finding SET status = 'resolved', resolved_at = NOW()
            WHERE status IN ('open', 'queued', 'acted', 'skipped') AND NOT (fingerprint = ANY(%s))
            RETURNING id
        """, (fps,))
        resolved = [r["id"] for r in cur.fetchall()]
        if resolved:
            cur.execute("""
                UPDATE agent_reminder SET status = 'done', resolved_at = NOW()
                WHERE finding_id = ANY(%s) AND status = 'open'
            """, (resolved,))
        queued = plan(cur) if plan_actions else 0
        conn.commit()
        return {"findings": len(found), "resolved": len(resolved), "queued": queued}
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def scheduler_tick(now=None):
    """Brain mode (OpenAI key set): refresh findings and let the LLM decide, hourly.
    Rule mode: detect + rule-based planning every DETECT_EVERY."""
    from routers import agent_brain
    now = now or datetime.now(timezone.utc)
    if agent_brain.enabled():
        reacted = agent_brain.maybe_react(now)
        if reacted:
            return reacted
        if agent_brain.weekly_review_due(now):
            return agent_brain.run_session(force=True, trigger="weekly")
        last = _scheduler.get("last_session")
        if last is not None and now - last < agent_brain.SESSION_EVERY:
            return None
        _scheduler["last_session"] = now
        _scheduler["last_detect"] = now
        run_cycle(plan_actions=False)
        return agent_brain.run_session()
    last = _scheduler["last_detect"]
    if last is not None and now - last < DETECT_EVERY:
        return None
    _scheduler["last_detect"] = now
    return run_cycle()


def start_agent_loop(poll_sec=20, first_delay=120):
    if _scheduler["started"] or not AGENT_ENABLED:
        return
    _scheduler["started"] = True

    def run():
        time.sleep(first_delay)
        while True:
            try:
                scheduler_tick()
            except Exception as e:
                print(f"[agent] cycle failed: {e}")
            time.sleep(poll_sec)

    threading.Thread(target=run, name="knowledge-agent", daemon=True).start()


# ---------- LLM tasks (knowledge worker) ----------

AGENT_SYSTEM_PROMPT = (
    "You are the autonomous steward of a personal study knowledge base. Each note is "
    "markdown with LaTeX math ($...$ inline, $$...$$ display). You improve ONE note per "
    "request. Return STRICT JSON only:\n"
    '{"action": "edit" | "skip", "content": string, "summary": string, "confidence": number}\n'
    "Rules:\n"
    "- Write in the SAME LANGUAGE as the note (or as the surrounding concepts for new notes).\n"
    "- content is the full new note body in markdown. Keep the first '# Title' line.\n"
    "- Be accurate. Only write facts you are sure about; if unsure, return action 'skip'.\n"
    "- Keep the owner's style: concise, structured with headings/lists, formulas in LaTeX.\n"
    "- summary: one short sentence (max 100 chars) describing what you changed.\n"
    "- confidence: 0..1, how sure you are the change is correct and useful.\n"
    "- Output ONLY the JSON object."
)


def _concept_path(cur, concept_id):
    cur.execute("""
        WITH RECURSIVE up AS (
            SELECT id, name, parent_concept_id, 0 AS depth FROM knowledge_concepts WHERE id = %s
            UNION ALL
            SELECT c.id, c.name, c.parent_concept_id, up.depth + 1
            FROM knowledge_concepts c JOIN up ON c.id = up.parent_concept_id
        )
        SELECT name FROM up ORDER BY depth DESC
    """, (concept_id,))
    return " › ".join(r["name"] for r in cur.fetchall())


def build_task(cur, task):
    """Prompt for a claimed task, or None if its subject vanished."""
    cur.execute("SELECT kind, subject_type, subject_id, data FROM agent_finding WHERE id = %s",
                (task["finding_id"],))
    f = cur.fetchone()
    if not f:
        return None
    if f["subject_type"] == "concept":
        cur.execute("SELECT id, name, parent_concept_id FROM knowledge_concepts WHERE id = %s", (f["subject_id"],))
        c = cur.fetchone()
        if not c:
            return None
        cur.execute("""
            SELECT c.name, (SELECT LEFT(b.content, 400) FROM knowledge_blocks b WHERE b.concept_id = c.id
                            ORDER BY b.position NULLS LAST, b.id LIMIT 1) AS snippet
            FROM knowledge_concepts c
            WHERE c.parent_concept_id IS NOT DISTINCT FROM %s AND c.id <> %s
            ORDER BY c.name LIMIT 8
        """, (c["parent_concept_id"], c["id"]))
        siblings = cur.fetchall()
        context = "\n".join(f"- {s['name']}: {intel_cards.strip_notes(s['snippet'] or '')[:300]!r}"
                            for s in siblings) or "(none)"
        prompt = (
            f"TASK: create the first note for the concept below. Start with '# {c['name']}', then a "
            "clear definition, the key idea/intuition, formulas if relevant and one short example.\n"
            + _instructions(task) + "\n"
            f"CONCEPT PATH: {_concept_path(cur, c['id'])}\n\n"
            f"SIBLING CONCEPTS (for context and language):\n{context}\n"
        )
        return {"prompt": prompt, "concept_id": c["id"], "block_id": None, "before_hash": None}

    cur.execute("""
        SELECT b.id, b.content, b.concept_id, b.block_type FROM knowledge_blocks b WHERE b.id = %s
    """, (f["subject_id"],))
    b = cur.fetchone()
    if not b:
        return None
    body = intel_cards.strip_notes(b["content"] or "")
    d = f["data"]
    if task["kind"] == "rewrite":
        cur.execute("""
            SELECT prompt_md, lapses FROM knowledge_card
            WHERE block_id = %s AND (lapses >= 3 OR status = 'leech') ORDER BY lapses DESC LIMIT 8
        """, (b["id"],))
        hard = "\n".join(f"- ({r['lapses']} lapses) {intel_cards.render_cloze(r['prompt_md'])[:200]}"
                         for r in cur.fetchall()) or "(none)"
        instructions = (
            "TASK: the learner keeps forgetting the flashcards below, generated from this note. Rewrite the "
            "note so it is easier to understand and remember: clearer structure, the intuition first, a "
            "concrete example, mnemonic cues. Keep every fact and formula.\n\n"
            f"HARD CARDS:\n{hard}\n"
        )
    else:
        problems = []
        if d.get("markers"):
            problems.append("unfinished markers: " + ", ".join(d["markers"]))
        if d.get("empty_sections"):
            problems.append("empty sections: " + "; ".join(d["empty_sections"]))
        if f["kind"] == "block_thin":
            problems.append("the note is very short")
        instructions = (
            "TASK: this note is incomplete (" + "; ".join(problems) + "). Complete it: fill the TODOs and "
            "empty sections, add the missing explanation. KEEP all the existing text (fix only obvious "
            "typos) and remove the TODO markers you resolved.\n"
        )
    if task.get("instructions"):
        instructions = {
            "rewrite": "TASK: rewrite this note so it is clearer and easier to remember. Keep every fact and formula.\n",
            "complete": "TASK: complete this note. KEEP all the existing text (fix only obvious typos).\n",
        }.get(task["kind"], "") + _instructions(task)
    prompt = (instructions + f"\nCONCEPT PATH: {_concept_path(cur, b['concept_id'])}\n"
              f"BLOCK TYPE: {b['block_type']}\n\nNOTE:\n{body}\n")
    return {"prompt": prompt, "block_id": b["id"], "concept_id": b["concept_id"],
            "before_hash": intel_cards.content_hash(b["content"] or "")}


def _instructions(task):
    text = (task.get("instructions") or "").strip() if isinstance(task, dict) else ""
    return f"\nSPECIFIC INSTRUCTIONS FROM THE OWNER'S ASSISTANT:\n{text}\n" if text else ""


def _line_keep_ratio(old, new):
    old_lines = [_norm(ln) for ln in old.splitlines() if _norm(ln) and not _norm(ln).startswith(("todo", "tbd", "fixme"))]
    if not old_lines:
        return 1.0
    new_text = _norm(new)
    return sum(1 for ln in old_lines if ln in new_text) / len(old_lines)


def validate_output(task_kind, old_body, out):
    """Return (ok, reason, content, summary, confidence)."""
    if not isinstance(out, dict):
        return False, "invalid output", None, None, 0
    action = str(out.get("action") or "").lower()
    content = str(out.get("content") or "").strip()
    summary = re.sub(r"\s+", " ", str(out.get("summary") or "")).strip()[:160]
    try:
        confidence = float(out.get("confidence") or 0)
    except (TypeError, ValueError):
        confidence = 0.0
    if action != "edit":
        return False, "model skipped", None, summary, confidence
    if confidence < MIN_CONFIDENCE:
        return False, f"low confidence ({confidence:.2f})", None, summary, confidence
    if len(content) < 80 or len(content) > 20000:
        return False, "content length out of bounds", None, summary, confidence
    if task_kind == "complete":
        if len(content) < len(old_body.strip()):
            return False, "completion is shorter than the original", None, summary, confidence
        if _line_keep_ratio(old_body, content) < 0.7:
            return False, "completion dropped existing text", None, summary, confidence
    if task_kind == "rewrite":
        if len(content) < 0.6 * len(old_body.strip()):
            return False, "rewrite lost too much content", None, summary, confidence
        for formula in re.findall(r"\$\$[\s\S]+?\$\$", old_body):
            if _norm(formula) not in _norm(content):
                return False, "rewrite dropped a display formula", None, summary, confidence
    return True, "", content, summary or "Improved the note", confidence


def _claim_task(cur, worker_id):
    cur.execute("""
        WITH nxt AS (
            SELECT id FROM agent_task
            WHERE status = 'pending'
               OR (status = 'in_progress' AND claimed_at < NOW() - make_interval(mins => %s))
            ORDER BY id FOR UPDATE SKIP LOCKED LIMIT 1
        )
        UPDATE agent_task t SET status = 'in_progress', worker_id = %s, attempts = t.attempts + 1,
                                claimed_at = NOW()
        FROM nxt WHERE t.id = nxt.id
        RETURNING t.id, t.finding_id, t.kind, t.attempts, t.instructions
    """, (TASK_LEASE_MINUTES, worker_id))
    return cur.fetchone()


def _finish_task(cur, task_id, status, error=None):
    cur.execute("UPDATE agent_task SET status = %s, finished_at = NOW(), error = %s WHERE id = %s",
                (status, (error or None) and str(error)[:1000], task_id))


@router.post("/worker/claim")
def worker_claim(payload: dict = Body(default={})):
    worker_id = str(payload.get("worker_id") or "worker")[:100]
    conn = _conn()
    try:
        cur = _dict_cur(conn)
        intel_review._heartbeat(cur, worker_id)
        while True:
            task = _claim_task(cur, worker_id)
            if not task:
                conn.commit()
                return {"task": None}
            built = build_task(cur, task)
            if built:
                cur.execute("UPDATE agent_task SET before_hash = %s WHERE id = %s",
                            (built["before_hash"], task["id"]))
                conn.commit()
                return {"task": {"id": task["id"], "kind": task["kind"],
                                 "system_prompt": AGENT_SYSTEM_PROMPT, "prompt": built["prompt"]}}
            _finish_task(cur, task["id"], "failed", "subject no longer exists")
    except Exception as e:
        conn.rollback()
        raise HTTPException(500, f"Claim failed: {e}")
    finally:
        conn.close()


def apply_result(cur, task_id, output, model=None):
    """Validate the LLM output and apply it. Returns a dict describing the outcome."""
    cur.execute("""SELECT id, finding_id, kind, before_hash, instructions FROM agent_task
                   WHERE id = %s AND status = 'in_progress' FOR UPDATE""", (task_id,))
    task = cur.fetchone()
    if not task:
        raise HTTPException(409, "Task is not in progress")
    cur.execute("SELECT id, kind, subject_type, subject_id, data FROM agent_finding WHERE id = %s",
                (task["finding_id"],))
    finding = cur.fetchone()
    built = build_task(cur, task) if finding else None
    if not built:
        _finish_task(cur, task_id, "failed", "subject no longer exists")
        return {"applied": False, "reason": "subject no longer exists"}

    old_body = ""
    if built["block_id"]:
        cur.execute("SELECT content FROM knowledge_blocks WHERE id = %s FOR UPDATE", (built["block_id"],))
        current = cur.fetchone()["content"] or ""
        old_body = intel_cards.strip_notes(current)
        # The model wrote from the text it saw at claim time: never apply over newer edits.
        if (task["before_hash"] and intel_cards.content_hash(current) != task["before_hash"]) \
                or _block_is_busy(cur, built["block_id"]):
            _finish_task(cur, task_id, "done", "block changed since claim")
            _set_finding(cur, finding["id"], "open")
            return {"applied": False, "reason": "block changed since claim"}
        if len(old_body) > MAX_NOTE_CHARS:
            _finish_task(cur, task_id, "done", "note too long")
            _set_finding(cur, finding["id"], "skipped")
            return {"applied": False, "reason": "note too long"}
    ok, reason, content, summary, confidence = validate_output(task["kind"], old_body, output)
    if not ok:
        _finish_task(cur, task_id, "done", reason)
        _set_finding(cur, finding["id"], "skipped")
        return {"applied": False, "reason": reason}

    if built["block_id"]:
        # The owner's notes are never edited directly: this becomes a proposal.
        try:
            proposal_id = propose_block_edit(cur, built["block_id"], content, summary, task["kind"], "llm",
                                             finding, model)
        except ValueError as e:
            _finish_task(cur, task_id, "done", str(e))
            _set_finding(cur, finding["id"], "open")
            return {"applied": False, "reason": str(e)}
        _finish_task(cur, task_id, "done")
        _set_finding(cur, finding["id"], "acted" if proposal_id else "skipped")
        return {"applied": False, "proposed": bool(proposal_id), "proposal_id": proposal_id, "confidence": confidence}
    else:
        from routers.intel import _extract_title
        note = f":::note\n🤖 Agent: {summary}\n:::\n"
        full = note + content
        cur.execute("""
            INSERT INTO knowledge_blocks (concept_id, block_type, content, name, reviewed)
            VALUES (%s, 'definition', %s, %s, TRUE) RETURNING id
        """, (built["concept_id"], full, _extract_title(full)))
        block_id = cur.fetchone()["id"]
        cur.execute("""
            INSERT INTO knowledge_block_projects (block_id, project_id)
            SELECT %s, project_id FROM knowledge_concept_projects WHERE concept_id = %s
            ON CONFLICT DO NOTHING
        """, (block_id, built["concept_id"]))
        action_id = _log_action(cur, finding, "create", f"Agent: {summary}",
                                {"type": "block_create", "block_id": block_id,
                                 "after_hash": intel_cards.content_hash(full)}, source="llm", model=model)
        record_revision(cur, block_id, full, _extract_title(full), "agent", action_id)
        intel_review.sync_block_cards(cur, block_id, full)
    _finish_task(cur, task_id, "done")
    _set_finding(cur, finding["id"], "acted")
    return {"applied": True, "action_id": action_id, "confidence": confidence}


@router.post("/worker/tasks/{task_id}/result")
def worker_result(task_id: int, payload: dict = Body(...)):
    conn = _conn()
    try:
        cur = _dict_cur(conn)
        out = apply_result(cur, task_id, payload.get("output"), str(payload.get("model") or "")[:80] or None)
        conn.commit()
        return {"ok": True, **out}
    except HTTPException:
        conn.rollback()
        raise
    except Exception as e:
        conn.rollback()
        raise HTTPException(500, f"Result failed: {e}")
    finally:
        conn.close()


@router.post("/worker/tasks/{task_id}/fail")
def worker_fail(task_id: int, payload: dict = Body(default={})):
    conn = _conn()
    try:
        cur = _dict_cur(conn)
        cur.execute("SELECT finding_id FROM agent_task WHERE id = %s AND status = 'in_progress'", (task_id,))
        row = cur.fetchone()
        if row:
            _finish_task(cur, task_id, "failed", payload.get("error") or "unknown error")
            _set_finding(cur, row["finding_id"], "open")  # retried on a later cycle
        conn.commit()
        return {"ok": True}
    finally:
        conn.close()


@router.post("/worker/tasks/{task_id}/release")
def worker_release(task_id: int):
    conn = _conn()
    try:
        cur = conn.cursor()
        cur.execute("""
            UPDATE agent_task SET status = 'pending', worker_id = NULL, claimed_at = NULL,
                                  attempts = GREATEST(attempts - 1, 0)
            WHERE id = %s AND status = 'in_progress'
        """, (task_id,))
        conn.commit()
        return {"ok": True}
    finally:
        conn.close()


# ---------- user-facing API ----------

def undo_action(cur, action_id):
    cur.execute("SELECT * FROM agent_action WHERE id = %s FOR UPDATE", (action_id,))
    a = cur.fetchone()
    if not a:
        raise HTTPException(404, "Action not found")
    if a["status"] != "applied":
        raise HTTPException(409, "Action already undone")
    undo = a["undo"] or {}
    kind = undo.get("type")
    if kind == "block_edit":
        cur.execute("SELECT content FROM knowledge_blocks WHERE id = %s FOR UPDATE", (undo["block_id"],))
        row = cur.fetchone()
        if row:
            if intel_cards.content_hash(row["content"] or "") != undo.get("after_hash"):
                raise HTTPException(409, "The block was edited after the agent's change; restore it by hand")
            from routers.intel import _extract_title
            cur.execute("UPDATE knowledge_blocks SET content = %s, name = %s WHERE id = %s",
                        (undo["before"], undo.get("before_name") or _extract_title(undo["before"]), undo["block_id"]))
            record_revision(cur, undo["block_id"], undo["before"], undo.get("before_name"), "undo", action_id)
            intel_review.sync_block_cards(cur, undo["block_id"], undo["before"])
    elif kind == "block_create":
        cur.execute("SELECT content FROM knowledge_blocks WHERE id = %s FOR UPDATE", (undo["block_id"],))
        row = cur.fetchone()
        if row:
            if undo.get("after_hash") and intel_cards.content_hash(row["content"] or "") != undo["after_hash"]:
                raise HTTPException(409, "You edited this note after the agent created it; delete it by hand")
            cur.execute("DELETE FROM knowledge_blocks WHERE id = %s", (undo["block_id"],))
    elif kind in ("profile_update", "goal_create", "goal_update"):
        from routers import agent_goals
        agent_goals.undo(cur, undo)
    elif kind in ("concept_create", "concept_move", "task_create", "calendar_create", "concept_project_link"):
        from routers import agent_brain
        agent_brain.undo(cur, undo)
    elif "reminder_id" in undo:
        cur.execute("UPDATE agent_reminder SET status = 'dismissed', resolved_at = NOW() WHERE id = %s",
                    (undo["reminder_id"],))
    cur.execute("UPDATE agent_action SET status = 'undone', undone_at = NOW() WHERE id = %s", (action_id,))
    if a["finding_id"]:
        _set_finding(cur, a["finding_id"], "dismissed")


@router.post("/actions/{action_id}/undo")
def undo(action_id: int):
    conn = _conn()
    try:
        cur = _dict_cur(conn)
        undo_action(cur, action_id)
        conn.commit()
        return {"ok": True}
    except HTTPException:
        conn.rollback()
        raise
    except Exception as e:
        conn.rollback()
        raise HTTPException(500, f"Undo failed: {e}")
    finally:
        conn.close()


@router.post("/reminders/{reminder_id}")
def update_reminder(reminder_id: int, payload: dict = Body(...)):
    status = payload.get("status")
    if status not in ("done", "dismissed"):
        raise HTTPException(400, "status must be 'done' or 'dismissed'")
    conn = _conn()
    try:
        cur = _dict_cur(conn)
        cur.execute("""
            UPDATE agent_reminder SET status = %s, resolved_at = NOW()
            WHERE id = %s AND status = 'open' RETURNING finding_id
        """, (status, reminder_id))
        row = cur.fetchone()
        if not row:
            raise HTTPException(404, "Open reminder not found")
        if status == "dismissed" and row["finding_id"]:
            _set_finding(cur, row["finding_id"], "dismissed")
        conn.commit()
        return {"ok": True}
    except HTTPException:
        conn.rollback()
        raise
    finally:
        conn.close()


def _pending_proposals(cur):
    cur.execute("SAVEPOINT pp")
    try:
        cur.execute("SELECT COUNT(*) AS n FROM agent_proposal WHERE status = 'pending'")
        n = cur.fetchone()["n"]
        cur.execute("RELEASE SAVEPOINT pp")
        return n
    except psycopg2.Error:
        cur.execute("ROLLBACK TO SAVEPOINT pp")
        return 0


def _subject_label(cur, stype, sid):
    if stype == "block":
        cur.execute("""SELECT COALESCE(b.name, c.name) AS t, b.concept_id FROM knowledge_blocks b
                       JOIN knowledge_concepts c ON c.id = b.concept_id WHERE b.id = %s""", (sid,))
    elif stype == "concept":
        cur.execute("SELECT name AS t, id AS concept_id FROM knowledge_concepts WHERE id = %s", (sid,))
    elif stype == "project":
        cur.execute("SELECT name AS t, NULL::int AS concept_id FROM projects WHERE id = %s", (sid,))
    else:
        return None, None
    r = cur.fetchone()
    return (r["t"], r["concept_id"]) if r else (None, None)


@router.get("/briefing")
def briefing(limit: int = 8):
    conn = _conn()
    try:
        cur = _dict_cur(conn)
        cur.execute("""
            SELECT id, text, subject_type, subject_id, created_at FROM agent_reminder
            WHERE status = 'open' ORDER BY created_at DESC LIMIT %s
        """, (limit,))
        reminders = []
        for r in cur.fetchall():
            title, concept_id = _subject_label(cur, r["subject_type"], r["subject_id"])
            reminders.append({**r, "created_at": r["created_at"].isoformat(),
                              "subject_title": title, "concept_id": concept_id})
        cur.execute("""
            SELECT id, kind, finding_kind, subject_type, subject_id, summary, source, status, created_at
            FROM agent_action
            WHERE kind <> 'reminder' AND created_at > NOW() - INTERVAL '7 days'
            ORDER BY created_at DESC LIMIT %s
        """, (limit,))
        actions = []
        for r in cur.fetchall():
            title, concept_id = _subject_label(cur, r["subject_type"], r["subject_id"])
            actions.append({**r, "created_at": r["created_at"].isoformat(), "subject_title": title,
                            "concept_id": concept_id, "undoable": r["status"] == "applied"})
        cur.execute("""
            SELECT COUNT(*) FILTER (WHERE status IN ('open', 'queued')) AS open,
                   COUNT(*) FILTER (WHERE status = 'queued') AS queued
            FROM agent_finding
        """)
        counts = cur.fetchone()
        cur.execute("""
            SELECT EXISTS (SELECT 1 FROM knowledge_worker_heartbeat
                           WHERE last_seen > NOW() - INTERVAL '10 minutes') AS online
        """)
        online = cur.fetchone()["online"]
        paused = sorted(_paused_kinds(cur))
        from routers import agent_brain
        session = None
        cur.execute("SAVEPOINT brain_last")
        try:
            s = agent_brain.last_session(cur)
            cur.execute("RELEASE SAVEPOINT brain_last")
            if s:
                session = {**s, "started_at": s["started_at"].isoformat(),
                           "finished_at": s["finished_at"].isoformat() if s["finished_at"] else None}
        except psycopg2.Error:
            cur.execute("ROLLBACK TO SAVEPOINT brain_last")
        last_msg = None
        cur.execute("SAVEPOINT brain_msg")
        try:
            cur.execute("""SELECT id, text, kind, created_at FROM agent_message WHERE role = 'agent'
                           AND created_at > NOW() - INTERVAL '1 day' ORDER BY id DESC LIMIT 1""")
            last_msg = cur.fetchone()
            cur.execute("RELEASE SAVEPOINT brain_msg")
        except psycopg2.Error:
            cur.execute("ROLLBACK TO SAVEPOINT brain_msg")
        return {
            "mode": "brain" if agent_brain.enabled() else "rules",
            "last_session": session,
            "pending_proposals": _pending_proposals(cur),
            "last_message": {**last_msg, "created_at": last_msg["created_at"].isoformat()} if last_msg else None,
            "reminders": reminders,
            "actions": actions,
            "open_findings": counts["open"],
            "queued_edits": counts["queued"],
            "worker_online": online,
            "paused_kinds": [KIND_LABELS.get(k, k.replace("_", " ")) for k in paused],
            "last_run": _scheduler["last_detect"].isoformat() if _scheduler["last_detect"] else None,
        }
    finally:
        conn.close()


@router.get("/watch")
def watch_summary():
    """One short line for the T-Watch lock screen."""
    conn = _conn()
    try:
        cur = _dict_cur(conn)
        cur.execute("SELECT text FROM agent_reminder WHERE status = 'open' ORDER BY created_at DESC")
        reminders = [r["text"] for r in cur.fetchall()]
        cur.execute("""
            SELECT COUNT(*) AS n FROM agent_action
            WHERE kind <> 'reminder' AND status = 'applied' AND created_at >= %s
        """, (_local_day_start(),))
        edits = cur.fetchone()["n"]
        if reminders:
            text = reminders[0]
            if len(reminders) > 1:
                text = f"({len(reminders)}) {text}"
        elif _pending_proposals(cur):
            text = f"{_pending_proposals(cur)} note change(s) to review"
        elif edits:
            text = f"{edits} Intel improvement(s) today"
        else:
            text = "All good"
        # Plain ASCII without quotes/backslashes: the watch's tiny JSON parser doesn't unescape.
        plain = re.sub(r"[^\x20-\x7E]|[\"\\]", "", text.replace("«", "'").replace("»", "'").replace("—", "-")
                       .replace("≈", "~").replace("→", "->"))
        return {"text": plain[:60], "reminders": len(reminders), "edits_today": edits}
    finally:
        conn.close()


def _watch_plain(text):
    # Plain ASCII without quotes/backslashes: the watch's tiny JSON parser doesn't unescape.
    text = (text.replace("«", "'").replace("»", "'").replace("—", "-").replace("≈", "~").replace("→", "->")
            .replace("\n", " "))
    import unicodedata
    text = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode()
    return re.sub(r"[\"\\]", "", text)


@router.get("/watch/reply")
def watch_reply(after_id: int = 0, raw: bool = False):
    """Poll from the watch after POST /agent/chat {channel: 'watch'}: first agent answer after
    that message (default: the latest message sent from the watch)."""
    conn = _conn()
    try:
        cur = _dict_cur(conn)
        if not after_id:
            cur.execute("SELECT MAX(id) AS id FROM agent_message WHERE role = 'owner' AND channel = 'watch'")
            after_id = cur.fetchone()["id"]
            if not after_id:
                return {"status": "none", "text": ""}
        cur.execute("SELECT text FROM agent_message WHERE role = 'agent' AND id > %s ORDER BY id LIMIT 1", (after_id,))
        row = cur.fetchone()
        if row:
            return {"status": "done", "text": row["text"] if raw else _watch_plain(row["text"])[:400]}
        cur.execute("SELECT status FROM agent_message WHERE id = %s", (after_id,))
        own = cur.fetchone()
        if own and own["status"] == "answered":
            return {"status": "done", "text": "No answer"}
        return {"status": "thinking", "text": ""}
    finally:
        conn.close()


@router.post("/run")
def run_now():
    """Run a detection/planning cycle immediately."""
    from routers import agent_brain
    try:
        if agent_brain.enabled():
            detected = run_cycle(plan_actions=False)
            return {**detected, "session": agent_brain.run_session(force=True)}
        result = run_cycle()
        _scheduler["last_detect"] = datetime.now(timezone.utc)
        return result
    except Exception as e:
        raise HTTPException(500, f"Agent cycle failed: {e}")


def _settings_out(cur):
    from routers import agent_brain
    st = agent_brain.get_settings(cur)
    return {
        "guidelines": st["guidelines"],
        "custom": st["custom"],
        "default_guidelines": agent_brain.DEFAULT_GUIDELINES,
        "disabled_tools": st["disabled_tools"],
        "tools": [{"name": t["function"]["name"], "description": t["function"]["description"],
                   "write": t["function"]["name"] in agent_brain.WRITE_TOOLS}
                  for t in agent_brain.TOOLS if t["function"]["name"] in agent_brain.TOGGLEABLE_TOOLS],
        "history": [{**h, "created_at": h["created_at"].isoformat()} for h in agent_brain.guidelines_history(cur)],
        "updated_at": st["updated_at"].isoformat() if st["updated_at"] else None,
        "mode": "brain" if agent_brain.enabled() else "rules",
        "limits": {"max_steps": agent_brain.MAX_STEPS, "max_writes_per_session": agent_brain.MAX_WRITES_PER_SESSION,
                   "max_actions_per_day": agent_brain.MAX_ACTIONS_PER_DAY,
                   "session_minutes": int(agent_brain.SESSION_EVERY.total_seconds() // 60),
                   "model": agent_brain.LLM_MODEL},
    }


@router.get("/settings")
def get_agent_settings():
    """The agent's editable guidelines and allowed tools."""
    conn = _conn()
    try:
        return _settings_out(_dict_cur(conn))
    finally:
        conn.close()


@router.put("/settings")
def put_agent_settings(payload: dict = Body(...)):
    from routers import agent_brain
    guidelines = payload.get("guidelines")
    disabled = payload.get("disabled_tools")
    if guidelines is not None and not isinstance(guidelines, str):
        raise HTTPException(400, "guidelines must be a string")
    if disabled is not None and (not isinstance(disabled, list) or not all(isinstance(t, str) for t in disabled)):
        raise HTTPException(400, "disabled_tools must be a list of tool names")
    conn = _conn()
    try:
        cur = _dict_cur(conn)
        agent_brain.save_settings(cur, guidelines=guidelines, disabled_tools=disabled, reset=bool(payload.get("reset")))
        conn.commit()
        return _settings_out(cur)
    except HTTPException:
        conn.rollback()
        raise
    finally:
        conn.close()


@router.post("/settings/restore/{history_id}")
def restore_agent_guidelines(history_id: int):
    from routers import agent_brain
    conn = _conn()
    try:
        cur = _dict_cur(conn)
        agent_brain.restore_guidelines(cur, history_id)
        conn.commit()
        return _settings_out(cur)
    except HTTPException:
        conn.rollback()
        raise
    finally:
        conn.close()


@router.post("/chat")
def chat_send(background_tasks: BackgroundTasks, payload: dict = Body(...)):
    """Write to the agent; it answers (and acts) in a session started right away."""
    text = str(payload.get("text") or "").strip()
    if not text:
        raise HTTPException(400, "Empty message")
    from routers import agent_brain
    if not agent_brain.enabled():
        raise HTTPException(409, "The LLM agent is not enabled (needs OPENAI_API_KEY)")
    conn = _conn()
    try:
        cur = _dict_cur(conn)
        channel = "watch" if payload.get("channel") == "watch" else "dashboard"
        cur.execute("INSERT INTO agent_message (role, text, channel) VALUES ('owner', %s, %s) RETURNING id, created_at",
                    (text[:4000], channel))
        row = cur.fetchone()
        conn.commit()
    finally:
        conn.close()
    # If a session is already running, the scheduler picks the message up right after it.
    background_tasks.add_task(agent_brain.maybe_react)
    return {"id": row["id"], "created_at": row["created_at"].isoformat()}


@router.get("/chat")
def chat_history(after_id: int = 0, limit: int = 50):
    conn = _conn()
    try:
        cur = _dict_cur(conn)
        cur.execute("""SELECT id, role, text, status, kind, created_at FROM agent_message
                       WHERE id > %s ORDER BY id DESC LIMIT %s""", (after_id, max(1, min(limit, 200))))
        msgs = [{**m, "created_at": m["created_at"].isoformat()} for m in reversed(cur.fetchall())]
        cur.execute("""SELECT EXISTS (SELECT 1 FROM agent_session WHERE status = 'running'
                                      AND started_at > NOW() - INTERVAL '10 minutes') AS busy,
                              EXISTS (SELECT 1 FROM agent_message WHERE role = 'owner' AND status IN ('pending', 'seen'))
                              AS waiting""")
        st = cur.fetchone()
        return {"messages": msgs, "thinking": st["busy"] or st["waiting"]}
    finally:
        conn.close()


@router.get("/proposals")
def list_proposals(status: str = "pending", limit: int = 20):
    """Suggested changes to the owner's notes, with before/after text."""
    conn = _conn()
    try:
        cur = _dict_cur(conn)
        cur.execute("""
            SELECT p.id, p.kind, p.tool, p.block_id, p.concept_id, p.summary, p.source, p.status, p.created_at,
                   p.new_content, p.data, b.content AS current_content, b.concept_id AS block_concept_id,
                   COALESCE(b.name, c.name, pc.name) AS title, np.name AS new_parent_name
            FROM agent_proposal p
            LEFT JOIN knowledge_blocks b ON b.id = p.block_id
            LEFT JOIN knowledge_concepts c ON c.id = b.concept_id
            LEFT JOIN knowledge_concepts pc ON pc.id = p.concept_id
            LEFT JOIN knowledge_concepts np ON np.id = (p.data->>'new_parent_id')::int
            WHERE p.status = %s ORDER BY p.created_at DESC LIMIT %s
        """, (status, max(1, min(limit, 50))))
        out = []
        from routers import agent_goals
        for r in cur.fetchall():
            if r["kind"] in ("profile_update", "goal_create", "goal_update"):
                view = agent_goals.proposal_view(cur, r)
                out.append({"id": r["id"], "kind": r["kind"], "tool": r["tool"], "summary": r["summary"],
                            "status": r["status"], "created_at": r["created_at"].isoformat(),
                            "block_id": None, "concept_id": None, "new_parent": None, **view})
                continue
            out.append({
                "id": r["id"], "kind": r["kind"], "tool": r["tool"], "summary": r["summary"], "status": r["status"],
                "created_at": r["created_at"].isoformat(), "title": r["title"],
                "block_id": r["block_id"], "concept_id": r["block_concept_id"] or r["concept_id"],
                "before": intel_cards.strip_notes(r["current_content"] or "") if r["kind"] == "block_edit" else None,
                "after": intel_cards.strip_notes(r["new_content"] or "") if r["kind"] == "block_edit" else None,
                "new_parent": r["new_parent_name"] if r["kind"] == "concept_move" else None,
            })
        return out
    finally:
        conn.close()


@router.post("/proposals/{proposal_id}/accept")
def accept(proposal_id: int):
    conn = _conn()
    try:
        cur = _dict_cur(conn)
        action_id = accept_proposal(cur, proposal_id)
        conn.commit()
        return {"ok": True, "action_id": action_id}
    except HTTPException as e:
        if e.status_code == 409 and "changed" in str(e.detail):
            conn.commit()  # keep the 'stale' status
        else:
            conn.rollback()
        raise
    finally:
        conn.close()


@router.post("/proposals/{proposal_id}/reject")
def reject(proposal_id: int):
    conn = _conn()
    try:
        cur = _dict_cur(conn)
        reject_proposal(cur, proposal_id)
        conn.commit()
        return {"ok": True}
    except HTTPException:
        conn.rollback()
        raise
    finally:
        conn.close()


@router.get("/sessions")
def list_sessions(limit: int = 10):
    """Recent brain sessions with their step-by-step log."""
    conn = _conn()
    try:
        cur = _dict_cur(conn)
        cur.execute("""SELECT id, status, started_at, finished_at, steps, writes, summary, error, model
                       FROM agent_session WHERE status <> 'skipped' ORDER BY id DESC LIMIT %s""",
                    (max(1, min(limit, 50)),))
        sessions = cur.fetchall()
        out = []
        for s_ in sessions:
            cur.execute("""SELECT n, tool, args, LEFT(result, 400) AS result FROM agent_session_step
                           WHERE session_id = %s ORDER BY n""", (s_["id"],))
            out.append({**s_, "started_at": s_["started_at"].isoformat(),
                        "finished_at": s_["finished_at"].isoformat() if s_["finished_at"] else None,
                        "steps_log": cur.fetchall()})
        return out
    finally:
        conn.close()


@router.get("/blocks/{block_id}/revisions")
def block_revisions(block_id: int, limit: int = 20):
    conn = _conn()
    try:
        cur = _dict_cur(conn)
        cur.execute("""
            SELECT id, source, agent_action_id, created_at, LEFT(content, 300) AS preview
            FROM knowledge_block_revision WHERE block_id = %s ORDER BY created_at DESC LIMIT %s
        """, (block_id, limit))
        return [{**r, "created_at": r["created_at"].isoformat()} for r in cur.fetchall()]
    finally:
        conn.close()

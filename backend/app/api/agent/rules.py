"""Rule engine: refresh findings and, in rule mode (no OpenAI key), act on them with fixed rules:
link fixes become proposals, the rest becomes reminders or writing tasks for the local worker.
"""
import difflib
import json

import intel_cards
from agent.actions import add_reminder, block_is_busy, local_day_start, paused_kinds, set_finding
from agent.config import LOCK_RULE_CYCLE, MAX_EDITS_PER_DAY, MAX_NOTE_CHARS
from agent.db import advisory_lock, connect, dict_cursor
from agent.detectors import detect
from agent.proposals import propose_block_edit
from agent.text import LINK_RE, normalize, split_notes

LLM_KINDS = {"block_todo": "complete", "block_thin": "complete",
             "concept_empty": "create", "weak_block": "rewrite"}


def fix_links(cur, finding, concept_names):
    """Fix [[typo]] links with a confident match; remind about the rest."""
    cur.execute("SELECT content FROM knowledge_blocks WHERE id = %s", (finding["subject_id"],))
    row = cur.fetchone()
    if not row:
        return
    content = row["content"] or ""
    fixes, unknown = {}, []
    lower = {normalize(n): n for n in concept_names}
    for missing in finding["data"].get("missing", []):
        match = difflib.get_close_matches(normalize(missing), list(lower), n=1, cutoff=0.85)
        if match:
            fixes[missing] = lower[match[0]]
        else:
            unknown.append(missing)
    if fixes:
        def repl(m):
            target = fixes.get(m.group(1).strip())
            return m.group(0).replace(m.group(1), target, 1) if target else m.group(0)
        notes, body = split_notes(content)
        new_body = LINK_RE.sub(repl, body)
        summary = "Fixed links: " + ", ".join(f"[[{a}]] → [[{b}]]" for a, b in fixes.items())
        try:
            propose_block_edit(cur, finding["subject_id"], new_body, summary, "fix_link", "rule", finding)
        except ValueError:
            # Proposal queue full: keep the finding open so a later cycle proposes it.
            if unknown:
                add_reminder(cur, finding, f"«{finding['data']['title']}» links to missing concept(s): "
                                        + ", ".join(f"[[{u}]]" for u in unknown))
            return
    if unknown:
        add_reminder(cur, finding, f"«{finding['data']['title']}» links to missing concept(s): "
                                + ", ".join(f"[[{u}]]" for u in unknown))
    set_finding(cur, finding["id"], "acted")


def plan(cur):
    """Act on open findings: rule actions now, writing tasks for the LLM."""
    paused = paused_kinds(cur)
    cur.execute("""
        SELECT id, kind, subject_type, subject_id, severity, data FROM agent_finding
        WHERE status = 'open' ORDER BY severity DESC, id
    """)
    findings = cur.fetchall()
    cur.execute("SELECT name FROM knowledge_concepts")
    concept_names = [r["name"] for r in cur.fetchall()]
    cur.execute("SELECT COUNT(*) AS n FROM agent_task WHERE created_at >= %s", (local_day_start(),))
    budget = MAX_EDITS_PER_DAY - cur.fetchone()["n"]
    queued = 0
    for f in findings:
        if f["kind"] in paused:
            continue
        d, kind = f["data"], f["kind"]
        if kind == "broken_link":
            fix_links(cur, f, concept_names)
        elif kind == "fading_concept":
            add_reminder(cur, f, f"Review «{d['title']}» — recall ≈ {round(d['recall'] * 100)}%, {d['due']} card(s) due")
            set_finding(cur, f["id"], "acted")
        elif kind == "duplicate_blocks":
            add_reminder(cur, f, f"«{d['title']}» and «{d['other_title']}» look like duplicates — consider merging")
            set_finding(cur, f["id"], "acted")
        elif kind == "duplicate_concepts":
            add_reminder(cur, f, f"Concept «{d['title']}» exists twice in Intel")
            set_finding(cur, f["id"], "acted")
        elif kind == "undocumented_project":
            add_reminder(cur, f, f"{d['hours']}h on «{d['title']}» in 30 days with {d['blocks']} Intel block(s) "
                              "— write down what you learned")
            set_finding(cur, f["id"], "acted")
        elif kind in LLM_KINDS:
            if budget <= 0:
                continue
            if f["subject_type"] == "block":
                if block_is_busy(cur, f["subject_id"]):
                    continue
                cur.execute("SELECT content FROM knowledge_blocks WHERE id = %s", (f["subject_id"],))
                row = cur.fetchone()
                if not row or len(intel_cards.strip_notes(row["content"] or "")) > MAX_NOTE_CHARS:
                    set_finding(cur, f["id"], "skipped")
                    continue
            cur.execute("INSERT INTO agent_task (finding_id, kind) VALUES (%s, %s)", (f["id"], LLM_KINDS[kind]))
            set_finding(cur, f["id"], "queued")
            budget -= 1
            queued += 1
    return queued


def run_cycle(plan_actions=True):
    """Detect -> upsert findings -> resolve vanished ones -> plan (rule mode).
    Serialised across processes; returns {"status": "busy"} if another cycle is running."""
    with advisory_lock(LOCK_RULE_CYCLE) as acquired:
        if not acquired:
            return {"status": "busy"}
        return _run_cycle(plan_actions)


def _run_cycle(plan_actions):
    conn = connect()
    try:
        cur = dict_cursor(conn)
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
        return {"status": "done", "findings": len(found), "resolved": len(resolved), "queued": queued}
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()

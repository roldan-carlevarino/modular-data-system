"""Long-form writing delegated to the local knowledge worker (Ollama on the owner's Mac):
task prompts, output validation and how results are applied (proposals for existing notes,
direct creation for the first note of an empty concept).
"""
import re

import intel_cards
from agent.actions import block_is_busy, log_action, record_revision, set_finding
from agent.config import MAX_NOTE_CHARS, MIN_CONFIDENCE, TASK_LEASE_MINUTES
from agent.errors import Conflict
from agent.proposals import propose_block_edit
from agent.text import normalize
from routers import intel_review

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


def concept_path(cur, concept_id):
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
            + task_instructions(task) + "\n"
            f"CONCEPT PATH: {concept_path(cur, c['id'])}\n\n"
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
        }.get(task["kind"], "") + task_instructions(task)
    prompt = (instructions + f"\nCONCEPT PATH: {concept_path(cur, b['concept_id'])}\n"
              f"BLOCK TYPE: {b['block_type']}\n\nNOTE:\n{body}\n")
    return {"prompt": prompt, "block_id": b["id"], "concept_id": b["concept_id"],
            "before_hash": intel_cards.content_hash(b["content"] or "")}


def task_instructions(task):
    text = (task.get("instructions") or "").strip() if isinstance(task, dict) else ""
    return f"\nSPECIFIC INSTRUCTIONS FROM THE OWNER'S ASSISTANT:\n{text}\n" if text else ""


def line_keep_ratio(old, new):
    old_lines = [normalize(ln) for ln in old.splitlines() if normalize(ln) and not normalize(ln).startswith(("todo", "tbd", "fixme"))]
    if not old_lines:
        return 1.0
    new_text = normalize(new)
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
        if line_keep_ratio(old_body, content) < 0.7:
            return False, "completion dropped existing text", None, summary, confidence
    if task_kind == "rewrite":
        if len(content) < 0.6 * len(old_body.strip()):
            return False, "rewrite lost too much content", None, summary, confidence
        for formula in re.findall(r"\$\$[\s\S]+?\$\$", old_body):
            if normalize(formula) not in normalize(content):
                return False, "rewrite dropped a display formula", None, summary, confidence
    return True, "", content, summary or "Improved the note", confidence


def claim_task(cur, worker_id):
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


def finish_task(cur, task_id, status, error=None):
    cur.execute("UPDATE agent_task SET status = %s, finished_at = NOW(), error = %s WHERE id = %s",
                (status, (error or None) and str(error)[:1000], task_id))


def apply_result(cur, task_id, output, model=None):
    """Validate the LLM output and apply it. Returns a dict describing the outcome."""
    cur.execute("""SELECT id, finding_id, kind, before_hash, instructions FROM agent_task
                   WHERE id = %s AND status = 'in_progress' FOR UPDATE""", (task_id,))
    task = cur.fetchone()
    if not task:
        raise Conflict("Task is not in progress")
    cur.execute("SELECT id, kind, subject_type, subject_id, data FROM agent_finding WHERE id = %s",
                (task["finding_id"],))
    finding = cur.fetchone()
    built = build_task(cur, task) if finding else None
    if not built:
        finish_task(cur, task_id, "failed", "subject no longer exists")
        return {"applied": False, "reason": "subject no longer exists"}

    old_body = ""
    if built["block_id"]:
        cur.execute("SELECT content FROM knowledge_blocks WHERE id = %s FOR UPDATE", (built["block_id"],))
        current = cur.fetchone()["content"] or ""
        old_body = intel_cards.strip_notes(current)
        # The model wrote from the text it saw at claim time: never apply over newer edits.
        if (task["before_hash"] and intel_cards.content_hash(current) != task["before_hash"]) \
                or block_is_busy(cur, built["block_id"]):
            finish_task(cur, task_id, "done", "block changed since claim")
            set_finding(cur, finding["id"], "open")
            return {"applied": False, "reason": "block changed since claim"}
        if len(old_body) > MAX_NOTE_CHARS:
            finish_task(cur, task_id, "done", "note too long")
            set_finding(cur, finding["id"], "skipped")
            return {"applied": False, "reason": "note too long"}
    ok, reason, content, summary, confidence = validate_output(task["kind"], old_body, output)
    if not ok:
        finish_task(cur, task_id, "done", reason)
        set_finding(cur, finding["id"], "skipped")
        return {"applied": False, "reason": reason}

    if built["block_id"]:
        # The owner's notes are never edited directly: this becomes a proposal.
        try:
            proposal_id = propose_block_edit(cur, built["block_id"], content, summary, task["kind"], "llm",
                                             finding, model)
        except ValueError as e:
            finish_task(cur, task_id, "done", str(e))
            set_finding(cur, finding["id"], "open")
            return {"applied": False, "reason": str(e)}
        finish_task(cur, task_id, "done")
        set_finding(cur, finding["id"], "acted" if proposal_id else "skipped")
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
        action_id = log_action(cur, finding, "create", f"Agent: {summary}",
                                {"type": "block_create", "block_id": block_id,
                                 "after_hash": intel_cards.content_hash(full)}, source="llm", model=model)
        record_revision(cur, block_id, full, _extract_title(full), "agent", action_id)
        intel_review.sync_block_cards(cur, block_id, full)
    finish_task(cur, task_id, "done")
    set_finding(cur, finding["id"], "acted")
    return {"applied": True, "action_id": action_id, "confidence": confidence}

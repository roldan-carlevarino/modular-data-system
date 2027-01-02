"""Primitive agent actions shared by the rule engine and the brain: the audit trail
(agent_action), findings, reminders, revisions, feedback-based pausing and guarded block edits.
"""
import json
from datetime import datetime

import intel_cards
from agent.config import BLOCK_COOLDOWN, PAUSE_AFTER_UNDOS, USER_EDIT_GRACE
from agent.errors import NotFound
from agent.text import split_notes
from routers import intel_review
from routers.tz import LOCAL_TZ, local_now


def record_revision(cur, block_id, content, name, source, action_id=None):
    cur.execute("""
        INSERT INTO knowledge_block_revision (block_id, content, name, source, agent_action_id)
        VALUES (%s, %s, %s, %s, %s)
    """, (block_id, content, name, source, action_id))


def paused_kinds(cur):
    """Finding kinds / brain tools whose changes the owner undid or rejected 3+ times in 30 days.
    Writing the brain requested counts for its finding kind and for request_writing."""
    cur.execute("""
        WITH undone AS (
            SELECT a.finding_kind AS k, f.data->>'requested_by' AS requested_by
            FROM agent_action a LEFT JOIN agent_finding f ON f.id = a.finding_id
            WHERE a.status = 'undone' AND a.undone_at > NOW() - INTERVAL '30 days'
              AND NOT (a.source = 'brain' AND COALESCE(a.finding_kind, '') IN
                       ('create_calendar_event', 'create_recurring_event', 'reschedule_calendar_event'))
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


def local_day_start():
    n = local_now()
    return datetime(n.year, n.month, n.day, tzinfo=LOCAL_TZ)


def block_is_busy(cur, block_id):
    """User edited it recently, or the agent already touched it this week."""
    cur.execute("""
        SELECT EXISTS (SELECT 1 FROM knowledge_block_revision
                       WHERE block_id = %s AND source = 'user' AND created_at > NOW() - %s)
            OR EXISTS (SELECT 1 FROM agent_action
                       WHERE subject_type = 'block' AND subject_id = %s AND source = 'llm'
                         AND created_at > NOW() - %s) AS busy
    """, (block_id, USER_EDIT_GRACE, block_id, BLOCK_COOLDOWN))
    return cur.fetchone()["busy"]


def add_reminder(cur, finding, text):
    cur.execute("""
        INSERT INTO agent_reminder (finding_id, text, subject_type, subject_id)
        SELECT %s, %s, %s, %s
        WHERE NOT EXISTS (SELECT 1 FROM agent_reminder WHERE finding_id = %s AND status = 'open')
        RETURNING id
    """, (finding["id"], text, finding["subject_type"], finding["subject_id"], finding["id"]))
    r = cur.fetchone()
    if r:
        log_action(cur, finding, "reminder", text, {"reminder_id": r["id"]})


def log_action(cur, finding, kind, summary, undo, source="rule", model=None):
    cur.execute("""
        INSERT INTO agent_action (finding_id, kind, finding_kind, subject_type, subject_id, summary, undo, source, model)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s) RETURNING id
    """, (finding["id"] if finding else None, kind, finding["kind"] if finding else None,
          finding["subject_type"] if finding else None, finding["subject_id"] if finding else None,
          summary[:300], json.dumps(undo) if undo is not None else None, source, model))
    return cur.fetchone()["id"]


def set_finding(cur, finding_id, status):
    cur.execute("UPDATE agent_finding SET status = %s WHERE id = %s", (status, finding_id))


def apply_block_edit(cur, block_id, new_body, note, finding, kind, source, model=None, summary=None):
    """Replace a block's body (keeping user post-its), add an agent post-it,
    snapshot before/after and resync review cards. Returns the action id."""
    cur.execute("SELECT content, name FROM knowledge_blocks WHERE id = %s FOR UPDATE", (block_id,))
    row = cur.fetchone()
    if not row:
        raise NotFound("The note no longer exists")
    before = row["content"] or ""
    notes, _ = split_notes(before)
    agent_note = f":::note\n🤖 {note}\n:::\n" if note else ""
    new_content = notes + agent_note + new_body.lstrip("\n")
    from routers.intel import _extract_title
    new_name = _extract_title(new_content) or row["name"]
    action_id = log_action(cur, finding, kind, summary or note or kind, {
        "type": "block_edit", "block_id": block_id, "before": before, "before_name": row["name"],
        "after_hash": intel_cards.content_hash(new_content)}, source=source, model=model)
    cur.execute("UPDATE knowledge_blocks SET content = %s, name = %s WHERE id = %s",
                (new_content, new_name, block_id))
    record_revision(cur, block_id, new_content, new_name, "agent", action_id)
    intel_review.sync_block_cards(cur, block_id, new_content)
    return action_id

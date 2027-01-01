"""Undo any change the agent made (the owner's ↶ button)."""

import intel_cards
from agent import goals
from agent.actions import record_revision, set_finding
from agent.db import fetch_one
from agent.errors import Conflict, NotFound
from routers import intel_review


def undo_action(cur, action_id):
    """Revert an applied action; refused (409) when the owner changed the subject since."""
    cur.execute("SELECT * FROM agent_action WHERE id = %s FOR UPDATE", (action_id,))
    a = cur.fetchone()
    if not a:
        raise NotFound("Action not found")
    if a["status"] != "applied":
        raise Conflict("Action already undone")
    undo = a["undo"] or {}
    kind = undo.get("type")
    if kind == "block_edit":
        cur.execute("SELECT content FROM knowledge_blocks WHERE id = %s FOR UPDATE", (undo["block_id"],))
        row = cur.fetchone()
        if row:
            if intel_cards.content_hash(row["content"] or "") != undo.get("after_hash"):
                raise Conflict("The block was edited after the agent's change; restore it by hand")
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
                raise Conflict("You edited this note after the agent created it; delete it by hand")
            cur.execute("DELETE FROM knowledge_blocks WHERE id = %s", (undo["block_id"],))
    elif kind in ("profile_update", "goal_create", "goal_update"):
        goals.undo(cur, undo)
    elif kind in ("concept_create", "concept_move", "task_create", "calendar_create", "concept_project_link"):
        undo_brain_action(cur, undo)
    elif "reminder_id" in undo:
        cur.execute("UPDATE agent_reminder SET status = 'dismissed', resolved_at = NOW() WHERE id = %s",
                    (undo["reminder_id"],))
    cur.execute("UPDATE agent_action SET status = 'undone', undone_at = NOW() WHERE id = %s", (action_id,))
    if a["finding_id"]:
        set_finding(cur, a["finding_id"], "dismissed")


def undo_brain_action(cur, undo_data):
    """Structural changes made by brain tools (concepts, tasks, calendar, links)."""
    kind = undo_data.get("type")
    if kind == "concept_create":
        if fetch_one(cur, "SELECT 1 AS x FROM knowledge_blocks WHERE concept_id = %s", (undo_data["concept_id"],)) or \
                fetch_one(cur, "SELECT 1 AS x FROM knowledge_concepts WHERE parent_concept_id = %s", (undo_data["concept_id"],)):
            raise Conflict("The concept has content now; delete it by hand")
        cur.execute("DELETE FROM knowledge_concept_projects WHERE concept_id = %s", (undo_data["concept_id"],))
        cur.execute("DELETE FROM knowledge_concepts WHERE id = %s", (undo_data["concept_id"],))
    elif kind == "concept_move":
        cur.execute("UPDATE knowledge_concepts SET parent_concept_id = %s WHERE id = %s",
                    (undo_data["old_parent_id"], undo_data["concept_id"]))
    elif kind == "task_create":
        cur.execute("DELETE FROM task_occurrences WHERE task_id = %s", (undo_data["task_id"],))
        cur.execute("DELETE FROM task WHERE id = %s", (undo_data["task_id"],))
    elif kind == "concept_project_link":
        cur.execute("DELETE FROM knowledge_concept_projects WHERE concept_id = %s AND project_id = %s",
                    (undo_data["concept_id"], undo_data["project_id"]))
    elif kind == "calendar_create":
        cur.execute("DELETE FROM calendar_item WHERE id = %s", (undo_data["item_id"],))
    else:
        return False
    return True

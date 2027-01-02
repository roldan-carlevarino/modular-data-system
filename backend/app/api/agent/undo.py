"""Undo any change the agent made (the owner's ↶ button)."""

from datetime import datetime, time, timedelta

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
    if kind == "irreversible":
        raise Conflict("This action cannot be undone")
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
    elif kind == "weekly_templates_stop":
        from agent.calendar_changes import undo_stop
        undo_stop(cur, undo)
    elif kind in ("review_card_create", "review_card_update"):
        from agent.review_cards import undo_card
        undo_card(cur, undo)
    elif kind == "review_settings_update":
        from agent.review_cards import undo_settings
        undo_settings(cur, undo)
    elif kind == "weekly_templates_replace":
        from agent.calendar_changes import undo_stop
        from routers.tz import local_now
        now = local_now().replace(tzinfo=None)
        if any(datetime.fromisoformat(item["start_time"]) <= now for item in undo["stopped"]["items"]):
            raise Conflict("An original event has started; restore the templates manually")
        _undo_recurrence_create(cur, undo["created"], reject_started=True)
        undo_stop(cur, undo["stopped"])
    elif kind == "task_schedules_stop":
        from agent.task_changes import undo_stop_recurring_tasks
        undo_stop_recurring_tasks(cur, undo)
    elif kind == "calendar_delete":
        from agent.calendar_changes import undo_delete
        undo_delete(cur, undo)
    elif kind == "calendar_delete_batch":
        from agent.calendar_changes import undo_delete_batch
        undo_delete_batch(cur, undo)
    elif kind == "calendar_recurrence_edit":
        from agent.calendar_series import undo_edit
        undo_edit(cur, undo)
    elif kind == "water_add":
        cur.execute("""SELECT 1 FROM water_log
                       WHERE id = %s AND date = %s AND event = 'agent' AND water_increment = %s""",
                    (undo["log_id"], undo["date"], undo["amount_ml"]))
        if not cur.fetchone():
            raise Conflict("The original water entry changed; undo it by hand")
        cur.execute("SELECT water FROM water_day WHERE date = %s FOR UPDATE", (undo["date"],))
        row = cur.fetchone()
        if not row or row["water"] is None or row["water"] < undo["amount_ml"]:
            raise Conflict("The water total changed; undo this entry by hand")
        cur.execute("UPDATE water_day SET water = water - %s WHERE date = %s", (undo["amount_ml"], undo["date"]))
        cur.execute("""INSERT INTO water_log (event, date, water_increment)
                       VALUES ('agent_undo', %s, %s)""", (undo["date"], -undo["amount_ml"]))
    elif kind == "gym_sets_create":
        from agent.gym import undo_sets
        undo_sets(cur, undo)
    elif kind == "healthcare_record":
        from agent.healthcare import undo_record
        undo_record(cur, undo)
    elif kind == "healthcare_shopping":
        from agent.healthcare import undo_shopping
        undo_shopping(cur, undo)
    elif kind == "calendar_recurrence_create":
        _undo_recurrence_create(cur, undo)
    elif kind == "calendar_move":
        cur.execute("""SELECT title, item_kind, featured, calendar_slot_id, start_minute, start_time,
                              end_time, duration_minutes FROM calendar_item WHERE id = %s FOR UPDATE""",
                    (undo["item_id"],))
        item = cur.fetchone()
        if not item:
            raise Conflict("The event no longer exists")
        current = {key: value.isoformat() if isinstance(value, datetime) else value for key, value in item.items()}
        if current != undo["after"]:
            raise Conflict("The event was edited after the agent moved it; restore it by hand")
        before = undo["before"]
        cur.execute("""UPDATE calendar_item SET calendar_slot_id = %s, start_minute = %s, start_time = %s,
                              end_time = %s, duration_minutes = %s WHERE id = %s""",
                    (before["calendar_slot_id"], before["start_minute"], before["start_time"], before["end_time"],
                     before["duration_minutes"], undo["item_id"]))
    elif kind in ("concept_create", "concept_move", "task_create", "calendar_create", "concept_project_link"):
        undo_brain_action(cur, undo)
    elif "reminder_id" in undo:
        cur.execute("UPDATE agent_reminder SET status = 'dismissed', resolved_at = NOW() WHERE id = %s",
                    (undo["reminder_id"],))
    cur.execute("UPDATE agent_action SET status = 'undone', undone_at = NOW() WHERE id = %s", (action_id,))
    if a["finding_id"]:
        set_finding(cur, a["finding_id"], "dismissed")


def _undo_recurrence_create(cur, undo, *, reject_started=False):
    from routers import calendar_recurrence
    from routers.tz import local_now

    calendar_recurrence.lock(cur)
    cur.execute("SELECT 1 FROM calendar_recurrence_revision WHERE recurrence_id = %s LIMIT 1",
                (undo["recurrence_id"],))
    if cur.fetchone():
        raise Conflict("The recurring event has been edited; undo its edits first")
    cur.execute("""SELECT title, start_date, end_date, start_minute, duration_minutes,
                          frequency, interval_count, weekdays, active
                   FROM calendar_recurrence WHERE id = %s FOR UPDATE""", (undo["recurrence_id"],))
    series = cur.fetchone()
    actual = ({key: value.isoformat() if hasattr(value, "isoformat") else value for key, value in series.items()}
              if series else None)
    if actual != undo["series"]:
        raise Conflict("The recurring event has changed; remove it by hand")
    cur.execute("""SELECT ro.occurrence_date, ci.id, ci.title, ci.item_kind, ci.start_time, ci.end_time,
                          ci.duration_minutes, ci.featured
                   FROM calendar_recurrence_occurrence ro JOIN calendar_item ci ON ci.id = ro.item_id
                   WHERE ro.recurrence_id = %s FOR UPDATE OF ci""", (undo["recurrence_id"],))
    occurrences = cur.fetchall()
    for item in occurrences:
        if reject_started and item["start_time"] <= local_now().replace(tzinfo=None):
            raise Conflict("An occurrence has started; restore the templates manually")
        start = datetime.combine(item["occurrence_date"], time.min) + timedelta(minutes=series["start_minute"])
        if (item["title"] != series["title"] or item["item_kind"] != "note" or item["featured"] or
                item["start_time"] != start or item["end_time"] != start + timedelta(minutes=series["duration_minutes"])
                or item["duration_minutes"] != series["duration_minutes"]):
            raise Conflict("An occurrence was edited; remove the recurring event by hand")
    ids = [item["id"] for item in occurrences]
    if ids:
        cur.execute("DELETE FROM calendar_item WHERE id = ANY(%s)", (ids,))
    cur.execute("DELETE FROM calendar_recurrence WHERE id = %s", (undo["recurrence_id"],))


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
        if "after" in undo_data:
            cur.execute("""SELECT title, item_kind, featured, calendar_slot_id, start_minute,
                                  start_time, end_time, duration_minutes
                           FROM calendar_item WHERE id = %s FOR UPDATE""", (undo_data["item_id"],))
            item = cur.fetchone()
            current = ({key: value.isoformat() if isinstance(value, datetime) else value
                        for key, value in item.items()} if item else None)
            if current != undo_data["after"]:
                raise Conflict("The event was edited after the agent created it; remove it by hand")
        cur.execute("DELETE FROM calendar_item WHERE id = %s", (undo_data["item_id"],))
    else:
        return False
    return True

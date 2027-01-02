"""Inspect and stop task schedules without changing existing occurrences."""
import json

from agent.brain.tooling import ToolError, log_brain_action
from agent.calendar_changes import _mark_verified, _verify
from agent.errors import Conflict


def _snapshot(cur, ids):
    cur.execute("SELECT to_jsonb(t) AS task FROM task t WHERE t.id = ANY(%s) ORDER BY t.id", (ids,))
    tasks = [r["task"] for r in cur.fetchall()]
    cur.execute("""SELECT to_jsonb(s) AS schedule FROM task_schedule s
                   WHERE s.task_id = ANY(%s) ORDER BY to_jsonb(s)::text""", (ids,))
    schedules = [r["schedule"] for r in cur.fetchall()]
    cur.execute("""SELECT to_jsonb(t) AS template FROM task_occurrences_template t
                   WHERE t.task_id = ANY(%s) ORDER BY to_jsonb(t)::text""", (ids,))
    templates = [r["template"] for r in cur.fetchall()]
    return {"tasks": tasks, "schedules": schedules, "templates": templates}


def _lock(cur):
    cur.execute("""LOCK TABLE task, task_schedule, task_occurrences_template
                   IN SHARE ROW EXCLUSIVE MODE""")


def stop_recurring_tasks(cur, task_ids):
    if (not isinstance(task_ids, list) or not task_ids or len(task_ids) > 50
            or any(isinstance(i, bool) or not isinstance(i, int) or i <= 0 for i in task_ids)
            or len(set(task_ids)) != len(task_ids)):
        raise ToolError("provide 1-50 distinct task IDs")
    ids = sorted(task_ids)
    cur.execute("SAVEPOINT task_schedule_preview")
    try:
        before = _snapshot(cur, ids)
    finally:
        cur.execute("ROLLBACK TO SAVEPOINT task_schedule_preview")
        cur.execute("RELEASE SAVEPOINT task_schedule_preview")
    active_ids = {s["task_id"] for s in before["schedules"] if s["active"] is True}
    if len(before["tasks"]) != len(ids) or active_ids != set(ids):
        raise ToolError("every selected task must exist and have an active schedule")
    if len(before["schedules"]) > 500 or len(before["templates"]) > 500:
        raise ToolError("too many schedules or templates; narrow the selection")
    identity = lambda row: json.dumps({k: v for k, v in row.items() if k != "active"}, sort_keys=True)
    active = {identity(s) for s in before["schedules"] if s["active"] is True}
    inactive = {identity(s) for s in before["schedules"] if s["active"] is False}
    if active & inactive:
        raise ToolError("indistinguishable active and inactive schedules cannot be safely undone")
    verification = _verify("stop_recurring_tasks", {"task_ids": ids},
                           {**before, "effect": "Disable active schedules only. Existing tasks and history remain."})
    _lock(cur)
    if _snapshot(cur, ids) != before:
        raise ToolError("tasks or schedules changed during verification; no change was made")
    cur.execute("UPDATE task_schedule SET active = FALSE WHERE task_id = ANY(%s) AND active = TRUE", (ids,))
    stopped = cur.rowcount
    after = _snapshot(cur, ids)
    expected_schedules = sorted(
        ({**s, "active": False} if s["active"] is True else s for s in before["schedules"]),
        key=lambda s: json.dumps(s, sort_keys=True),
    )
    if (after["tasks"] != before["tasks"] or after["templates"] != before["templates"]
            or sorted(after["schedules"], key=lambda s: json.dumps(s, sort_keys=True)) != expected_schedules
            or stopped != sum(s["active"] is True for s in before["schedules"])):
        raise ToolError("the schedule update changed unexpected data; no change was made")
    action_id = log_brain_action(cur, "stop_recurring_tasks",
                                 f"Stopped {stopped} recurring task schedules",
                                 {"type": "task_schedules_stop", "before": before, "after": after}, "task")
    _mark_verified(cur, action_id, verification, source="brain_task")
    return {"ok": True, "action_id": action_id, "task_ids": ids, "schedules_stopped": stopped,
            "note": "Existing occurrences, including today's, and task history were not changed."}


def undo_stop_recurring_tasks(cur, data):
    before, after = data["before"], data["after"]
    ids = [t["id"] for t in before["tasks"]]
    _lock(cur)
    if _snapshot(cur, ids) != after:
        raise Conflict("The tasks, templates or schedules changed; restore them manually")
    for schedule in before["schedules"]:
        if schedule["active"] is True:
            stopped = {**schedule, "active": False}
            cur.execute("""UPDATE task_schedule s SET active = TRUE
                           WHERE s.task_id = %s AND to_jsonb(s) = %s::jsonb""",
                        (schedule["task_id"], json.dumps(stopped)))
    if _snapshot(cur, ids) != before:
        raise Conflict("The schedules could not be restored safely; no change was made")

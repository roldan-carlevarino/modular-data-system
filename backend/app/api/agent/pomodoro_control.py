"""Pomodoro controls using the dashboard's existing timer and focus records."""
from agent.brain.tooling import ToolError, ctx, log_brain_action
from agent.db import fetch_all, fetch_one
from routers.pomodoro import REST_SECONDS, STUDY_SECONDS

_MAX_SECONDS = 2147483647


def _requested():
    if ctx.get("trigger") != "chat" or not ctx.get("owner_messages"):
        raise ToolError("Pomodoro changes require a request from the owner in chat")


def _seconds(value, label):
    if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= _MAX_SECONDS:
        raise ToolError(f"{label} must be a whole number of seconds between 0 and {_MAX_SECONDS}")
    return value


def _active(cur, lock=False):
    return fetch_one(cur, """SELECT id, start_time FROM pomodoro_log
                             WHERE status = 'active' ORDER BY start_time DESC, id DESC
                             LIMIT 1""" + (" FOR UPDATE" if lock else ""))


def _focus(cur, project_id):
    if project_id is None:
        return "manual", 0
    if isinstance(project_id, bool) or not isinstance(project_id, int) or project_id < 1:
        raise ToolError("project_id must be a positive project or task ID")
    project = fetch_one(cur, "SELECT id, name, type FROM projects WHERE id = %s", (project_id,))
    if not project or project["type"] not in ("project", "task"):
        raise ToolError("project or task not found; inspect projects first")
    return project["type"], project["id"]


def current(cur):
    session = _active(cur)
    if not session:
        return {"active": False}
    event = fetch_one(cur, """
        SELECT type, started, GREATEST(0, COALESCE(remaining_seconds, 0) -
                   GREATEST(0, EXTRACT(EPOCH FROM (NOW() - started))::int)) AS remaining_seconds
        FROM pomodoro_event WHERE pomodoro_id = %s AND finished IS NULL ORDER BY id DESC LIMIT 1
    """, (session["id"],))
    focus = fetch_one(cur, "SELECT ref_type, ref_id, since FROM pomodoro_focus_now WHERE pomodoro_id = %s",
                      (session["id"],))
    latest = fetch_all(cur, """SELECT DISTINCT ON (type) type, remaining_seconds
                               FROM pomodoro_event WHERE pomodoro_id = %s
                               ORDER BY type, id DESC""", (session["id"],))
    remaining = {"study": STUDY_SECONDS, "rest": REST_SECONDS}
    for row in latest:
        if row["type"] in remaining and row["remaining_seconds"] is not None:
            remaining[row["type"]] = row["remaining_seconds"]
    if event and event["type"] in remaining:
        remaining[event["type"]] = event["remaining_seconds"]
    expectations = fetch_all(cur, """SELECT ref_type, ref_id, weight, to_jsonb(e)->>'details' AS details
                                     FROM pomodoro_expectation e
                                     WHERE pomodoro_id = %s ORDER BY weight DESC""", (session["id"],))
    return {"active": True, "pomodoro_id": session["id"], "started": session["start_time"],
            "event": event, "remaining_seconds": remaining, "focus": focus, "expectations": expectations}


def _log(cur, operation, session_id):
    action_id = log_brain_action(cur, operation, f"Agent: {operation.replace('_', ' ')}",
                                 {"type": "irreversible"}, "pomodoro", session_id)
    return action_id


def start(cur, project_id=None, study_seconds=None, rest_seconds=None):
    _requested()
    study_seconds = STUDY_SECONDS if study_seconds is None else _seconds(study_seconds, "study_seconds")
    rest_seconds = REST_SECONDS if rest_seconds is None else _seconds(rest_seconds, "rest_seconds")
    cur.execute("LOCK TABLE pomodoro_log IN SHARE ROW EXCLUSIVE MODE")
    if _active(cur, lock=True):
        raise ToolError("a Pomodoro is already active; inspect current_pomodoro instead of replacing it")
    ref_type, ref_id = _focus(cur, project_id)
    cur.execute("INSERT INTO pomodoro_log (start_time, status) VALUES (NOW(), 'active') RETURNING id")
    session_id = cur.fetchone()["id"]
    cur.execute("""INSERT INTO pomodoro_event (pomodoro_id, type, started, remaining_seconds)
                   VALUES (%s, 'study', NOW(), %s)""", (session_id, study_seconds))
    cur.execute("""INSERT INTO pomodoro_event (pomodoro_id, type, started, finished, remaining_seconds)
                   VALUES (%s, 'rest', NOW(), NOW(), %s)""", (session_id, rest_seconds))
    if project_id is not None:
        cur.execute("""INSERT INTO pomodoro_expectation (pomodoro_id, ref_type, ref_id, weight)
                       VALUES (%s, %s, %s, 1)""", (session_id, ref_type, ref_id))
    cur.execute("""INSERT INTO pomodoro_focus_now (pomodoro_id, ref_type, ref_id, since)
                   VALUES (%s, %s, %s, NOW())""", (session_id, ref_type, ref_id))
    cur.execute("""INSERT INTO pomodoro_focus_log (pomodoro_id, ref_type, ref_id, started)
                   VALUES (%s, %s, %s, NOW())""", (session_id, ref_type, ref_id))
    return {"ok": True, "pomodoro_id": session_id, "study_seconds": study_seconds,
            "rest_seconds": rest_seconds, "action_id": _log(cur, "start_pomodoro", session_id)}


def change_time(cur, target, operation, seconds):
    _requested()
    if target not in ("study", "rest") or operation not in ("set", "add", "subtract"):
        raise ToolError("provide a study or rest target and set, add or subtract operation")
    seconds = _seconds(seconds, "seconds")
    session = _active(cur, lock=True)
    if not session:
        raise ToolError("no Pomodoro is active")
    active = fetch_one(cur, """SELECT id, type FROM pomodoro_event
                               WHERE pomodoro_id = %s AND finished IS NULL
                               ORDER BY id DESC LIMIT 1 FOR UPDATE""", (session["id"],))
    if not active:
        raise ToolError("active Pomodoro has no running timer")
    event = fetch_one(cur, """SELECT id, remaining_seconds,
                              GREATEST(0, FLOOR(EXTRACT(EPOCH FROM (clock_timestamp() - started))))::bigint AS elapsed
                              FROM pomodoro_event WHERE pomodoro_id = %s AND type = %s
                              ORDER BY id DESC LIMIT 1 FOR UPDATE""", (session["id"], target))
    if not event or event["remaining_seconds"] is None:
        raise ToolError("the requested timer has no recorded remaining time")
    running = active["id"] == event["id"]
    elapsed = event["elapsed"] if running else 0
    before = max(0, event["remaining_seconds"] - elapsed)
    after = seconds if operation == "set" else before + seconds if operation == "add" else before - seconds
    if after < 0:
        raise ToolError("cannot subtract more than the remaining time")
    if after + elapsed > _MAX_SECONDS:
        raise ToolError("requested time exceeds the timer's supported range")
    cur.execute("UPDATE pomodoro_event SET remaining_seconds = %s WHERE id = %s",
                (after + elapsed, event["id"]))
    return {"ok": True, "pomodoro_id": session["id"], "target": target,
            "remaining_seconds": after, "running": running,
            "action_id": _log(cur, "change_pomodoro_time", session["id"])}


def change_state(cur, target):
    _requested()
    if target not in ("study", "rest"):
        raise ToolError("target must be study or rest")
    session = _active(cur, lock=True)
    if not session:
        raise ToolError("no Pomodoro is active")
    event = fetch_one(cur, """SELECT id, type FROM pomodoro_event
                              WHERE pomodoro_id = %s AND finished IS NULL ORDER BY id DESC LIMIT 1 FOR UPDATE""",
                      (session["id"],))
    if not event:
        raise ToolError("active Pomodoro has no running timer")
    if event["type"] == target:
        return {"ok": True, "changed": False, "active_type": target, "pomodoro_id": session["id"]}
    cur.execute("""UPDATE pomodoro_event SET finished = NOW(),
                   remaining_seconds = GREATEST(0, COALESCE(remaining_seconds, 0) -
                       GREATEST(0, EXTRACT(EPOCH FROM (NOW() - started))::int))
                   WHERE id = %s""", (event["id"],))
    previous = fetch_one(cur, """SELECT remaining_seconds FROM pomodoro_event
                                 WHERE pomodoro_id = %s AND type = %s ORDER BY id DESC LIMIT 1""",
                         (session["id"], target))
    remaining = previous["remaining_seconds"] if previous and previous["remaining_seconds"] is not None \
        else STUDY_SECONDS if target == "study" else REST_SECONDS
    cur.execute("""INSERT INTO pomodoro_event (pomodoro_id, type, started, remaining_seconds)
                   VALUES (%s, %s, NOW(), %s)""", (session["id"], target, remaining))
    return {"ok": True, "changed": True, "pomodoro_id": session["id"], "active_type": target,
            "action_id": _log(cur, "change_pomodoro_state", session["id"])}


def change_focus(cur, project_id=None):
    _requested()
    session = _active(cur, lock=True)
    if not session:
        raise ToolError("no Pomodoro is active")
    ref_type, ref_id = _focus(cur, project_id)
    old = fetch_one(cur, "SELECT ref_type, ref_id FROM pomodoro_focus_now WHERE pomodoro_id = %s FOR UPDATE",
                    (session["id"],))
    if old and old["ref_type"] == ref_type and old["ref_id"] == ref_id:
        return {"ok": True, "changed": False, "pomodoro_id": session["id"]}
    cur.execute("UPDATE pomodoro_focus_log SET finished = NOW() WHERE pomodoro_id = %s AND finished IS NULL",
                (session["id"],))
    cur.execute("""UPDATE pomodoro_focus_now SET ref_type = %s, ref_id = %s, since = NOW()
                   WHERE pomodoro_id = %s""", (ref_type, ref_id, session["id"]))
    if not cur.rowcount:
        cur.execute("""INSERT INTO pomodoro_focus_now (pomodoro_id, ref_type, ref_id, since)
                       VALUES (%s, %s, %s, NOW())""", (session["id"], ref_type, ref_id))
    cur.execute("""INSERT INTO pomodoro_focus_log (pomodoro_id, ref_type, ref_id, started)
                   VALUES (%s, %s, %s, NOW())""", (session["id"], ref_type, ref_id))
    return {"ok": True, "changed": True, "pomodoro_id": session["id"], "ref_type": ref_type, "ref_id": ref_id,
            "action_id": _log(cur, "change_pomodoro_focus", session["id"])}


def end(cur):
    _requested()
    session = _active(cur, lock=True)
    if not session:
        raise ToolError("no Pomodoro is active")
    cur.execute("UPDATE pomodoro_log SET status = 'ended', end_time = NOW() WHERE id = %s", (session["id"],))
    cur.execute("UPDATE pomodoro_event SET finished = NOW() WHERE pomodoro_id = %s AND finished IS NULL",
                (session["id"],))
    cur.execute("UPDATE pomodoro_focus_log SET finished = NOW() WHERE pomodoro_id = %s AND finished IS NULL",
                (session["id"],))
    cur.execute("DELETE FROM pomodoro_focus_now WHERE pomodoro_id = %s", (session["id"],))
    from agent_events import emit
    emit(cur, "focus_finished", {"pomodoro_id": session["id"]})
    return {"ok": True, "pomodoro_id": session["id"], "action_id": _log(cur, "end_pomodoro", session["id"])}

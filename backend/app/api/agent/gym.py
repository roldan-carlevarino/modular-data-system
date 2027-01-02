"""Agent access to the dashboard's existing gym routines and workout logs."""
import math
from datetime import date as date_type, timedelta

from agent.brain.tooling import ToolError, log_brain_action
from agent.db import fetch_all, fetch_one
from agent.errors import Conflict
from routers.tz import local_today


def _page(limit, offset):
    if isinstance(offset, bool) or not isinstance(offset, int) or offset < 0:
        raise ToolError("offset must be a non-negative integer")
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 50:
        raise ToolError("limit must be between 1 and 50")
    return limit, offset


def _date(value):
    if value is None:
        return local_today()
    if not isinstance(value, str):
        raise ToolError("date must be YYYY-MM-DD")
    try:
        return date_type.fromisoformat(value)
    except ValueError:
        raise ToolError("date must be YYYY-MM-DD")


def catalog(cur, query=None, routine_id=None, limit=40, offset=0):
    limit, offset = _page(limit, offset)
    if query is not None and (not isinstance(query, str) or not query.strip()):
        raise ToolError("query must be non-empty or omitted")
    term = f"%{query.strip()}%" if query is not None else None
    rows = fetch_all(cur, """
        SELECT e.id AS routine_exercise_id, e.exercise, e.series, e.reps,
               e.weekday, e.position, r.id AS routine_id, r.routine, r.status
        FROM gym_routine_exercise e JOIN gym_routine r ON r.id = e.routine_id
        WHERE (%s IS NULL OR e.exercise ILIKE %s OR r.routine ILIKE %s)
          AND (%s IS NULL OR r.id = %s)
        ORDER BY r.id, e.weekday NULLS LAST, e.position NULLS LAST, e.id
        LIMIT %s OFFSET %s
    """, (term, term, term, routine_id, routine_id, limit + 1, offset))
    return {"exercises": rows[:limit], "next_offset": offset + limit if len(rows) > limit else None}


def history(cur, date=None, routine_exercise_id=None, limit=40, offset=0):
    limit, offset = _page(limit, offset)
    start = _date(date) if date is not None else local_today() - timedelta(days=30)
    end = start if date is not None else local_today()
    rows = fetch_all(cur, """
        SELECT s.id AS session_id, s.date, s.routine_id, r.routine,
               le.id AS exercise_log_id, e.id AS routine_exercise_id, e.exercise,
               ls.id AS set_id, ls.set_number, ls.weight, ls.reps, ls.rir, ls.notes
        FROM gym_log_session s
        JOIN gym_routine r ON r.id = s.routine_id
        LEFT JOIN gym_log_exercise le ON le.log_session_id = s.id
        LEFT JOIN gym_routine_exercise e ON e.id = le.routine_exercise_id
        LEFT JOIN gym_log_set ls ON ls.exercise_log_id = le.id
        WHERE s.date BETWEEN %s AND %s AND (%s IS NULL OR e.id = %s)
        ORDER BY s.date DESC, s.id DESC, le.id, ls.set_number, ls.id
        LIMIT %s OFFSET %s
    """, (start, end, routine_exercise_id, routine_exercise_id, limit + 1, offset))
    return {"from": start.isoformat(), "to": end.isoformat(), "entries": rows[:limit],
            "next_offset": offset + limit if len(rows) > limit else None}


def log_sets(cur, routine_exercise_id, sets, date=None):
    if isinstance(routine_exercise_id, bool) or not isinstance(routine_exercise_id, int) or routine_exercise_id < 1:
        raise ToolError("routine_exercise_id must be a positive integer")
    day = _date(date)
    if day > local_today():
        raise ToolError("workout date cannot be in the future")
    if not isinstance(sets, list) or not 1 <= len(sets) <= 50:
        raise ToolError("sets must contain between 1 and 50 sets")
    numbers = set()
    for item in sets:
        if not isinstance(item, dict) or set(item) - {"set_number", "weight", "reps", "rir", "notes"}:
            raise ToolError("each set must contain only set_number, weight, reps, rir and notes")
        number = item.get("set_number")
        if isinstance(number, bool) or not isinstance(number, int) or not 1 <= number <= 999 or number in numbers:
            raise ToolError("each set_number must be a distinct integer from 1 to 999")
        numbers.add(number)
        for field in ("reps", "rir"):
            value = item.get(field)
            if value is not None and (isinstance(value, bool) or not isinstance(value, int) or
                                      value < (1 if field == "reps" else 0)):
                raise ToolError(f"{field} must be a {'positive' if field == 'reps' else 'non-negative'} integer")
        weight = item.get("weight")
        if weight is not None and (isinstance(weight, bool) or not isinstance(weight, (int, float)) or
                                   (isinstance(weight, float) and not math.isfinite(weight)) or weight < 0):
            raise ToolError("weight must be a non-negative finite number in kg")
        notes = item.get("notes")
        if notes is not None and (not isinstance(notes, str) or len(notes) > 1000):
            raise ToolError("notes must be text of at most 1000 characters")
        if item.get("reps") is None and weight is None:
            raise ToolError("each set needs reported reps or weight; do not guess missing values")

    exercise = fetch_one(cur, """
        SELECT e.id, e.exercise, e.routine_id, r.routine
        FROM gym_routine_exercise e JOIN gym_routine r ON r.id = e.routine_id WHERE e.id = %s
    """, (routine_exercise_id,))
    if not exercise:
        raise ToolError("routine exercise not found; inspect gym_exercises first")
    session = fetch_one(cur, """SELECT id, routine_id FROM gym_log_session
                                WHERE date = %s ORDER BY id DESC LIMIT 1 FOR UPDATE""", (day,))
    created_session = session is None
    if created_session:
        cur.execute("""INSERT INTO gym_log_session (date, routine_id) VALUES (%s, %s)
                       RETURNING id, routine_id""", (day, exercise["routine_id"]))
        session = cur.fetchone()
    log = fetch_one(cur, """SELECT id FROM gym_log_exercise
                            WHERE log_session_id = %s AND routine_exercise_id = %s FOR UPDATE""",
                    (session["id"], routine_exercise_id))
    created_exercise = log is None
    if created_exercise:
        cur.execute("""INSERT INTO gym_log_exercise (log_session_id, routine_exercise_id, position, notes)
                       VALUES (%s, %s, NULL, NULL) ON CONFLICT (log_session_id, routine_exercise_id)
                       DO NOTHING RETURNING id""", (session["id"], routine_exercise_id))
        log = cur.fetchone()
        if not log:
            raise ToolError("exercise was added concurrently; inspect gym_history and retry")
    recorded = []
    for item in sets:
        cur.execute("""
            INSERT INTO gym_log_set (exercise_log_id, set_number, weight, reps, rir, notes)
            VALUES (%s, %s, %s, %s, %s, %s)
            ON CONFLICT (exercise_log_id, set_number) DO NOTHING
            RETURNING id, set_number, weight, reps, rir, notes
        """, (log["id"], item["set_number"], item.get("weight"), item.get("reps"),
              item.get("rir"), item.get("notes")))
        row = cur.fetchone()
        if not row:
            raise ToolError(f"set {item['set_number']} already exists; inspect gym_history before adding sets")
        recorded.append({**row, "weight": float(row["weight"]) if row["weight"] is not None else None})
    undo = {"type": "gym_sets_create", "session_id": session["id"], "exercise_log_id": log["id"],
            "routine_exercise_id": routine_exercise_id, "date": day.isoformat(),
            "routine_id": session["routine_id"], "created_session": created_session,
            "created_exercise": created_exercise, "sets": recorded}
    action_id = log_brain_action(cur, "log_gym_sets",
                                 f"Agent: logged {len(recorded)} sets of {exercise['exercise']} on {day.isoformat()}",
                                 undo, "gym_log_exercise", log["id"])
    return {"ok": True, "action_id": action_id, "session_id": session["id"],
            "exercise_log_id": log["id"], "exercise": exercise["exercise"], "date": day.isoformat(),
            "sets": recorded}


def undo_sets(cur, undo):
    cur.execute("""
        SELECT e.id FROM gym_log_exercise e JOIN gym_log_session s ON s.id = e.log_session_id
        WHERE e.id = %s AND e.log_session_id = %s AND e.routine_exercise_id = %s
          AND s.date = %s AND s.routine_id = %s FOR UPDATE OF e, s
    """, (undo["exercise_log_id"], undo["session_id"], undo["routine_exercise_id"],
          undo["date"], undo["routine_id"]))
    if not cur.fetchone():
        raise Conflict("The workout or exercise was changed; undo these sets by hand")
    for item in undo["sets"]:
        cur.execute("""
            SELECT id FROM gym_log_set WHERE id = %s AND exercise_log_id = %s AND set_number = %s
              AND weight IS NOT DISTINCT FROM %s AND reps IS NOT DISTINCT FROM %s
              AND rir IS NOT DISTINCT FROM %s AND notes IS NOT DISTINCT FROM %s FOR UPDATE
        """, (item["id"], undo["exercise_log_id"], item["set_number"], item["weight"],
              item["reps"], item["rir"], item["notes"]))
        if not cur.fetchone():
            raise Conflict("A logged set was changed or removed; undo this workout by hand")
    cur.execute("DELETE FROM gym_log_set WHERE id = ANY(%s)", ([item["id"] for item in undo["sets"]],))
    if undo["created_exercise"]:
        cur.execute("""
            DELETE FROM gym_log_exercise e WHERE e.id = %s AND e.log_session_id = %s
              AND e.routine_exercise_id = %s AND e.position IS NULL AND e.notes IS NULL
              AND NOT EXISTS (SELECT 1 FROM gym_log_set s WHERE s.exercise_log_id = e.id)
        """, (undo["exercise_log_id"], undo["session_id"], undo["routine_exercise_id"]))
    if undo["created_session"]:
        cur.execute("""
            DELETE FROM gym_log_session s WHERE s.id = %s AND s.date = %s AND s.routine_id = %s
              AND s.duration_minutes IS NULL AND s.feeling IS NULL AND s.notes IS NULL
              AND NOT EXISTS (SELECT 1 FROM gym_log_exercise e WHERE e.log_session_id = s.id)
        """, (undo["session_id"], undo["date"], undo["routine_id"]))

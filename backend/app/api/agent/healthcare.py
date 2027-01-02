"""Agent actions against the existing Healthcare tables."""
import math
from datetime import date, datetime
from decimal import Decimal

from agent.brain.tooling import ToolError, ctx, log_brain_action
from agent.db import fetch_all, fetch_one
from agent.errors import Conflict
from routers.tz import local_today

_TABLES = {
    "weight": ("weight_log", ("id",), ("id", "date", "weight")),
    "mental": ("mental_log", ("id",), ("id", "date", "sleep_hours", "stress", "journal_note")),
    "menu": ("calories_menu", ("id",), ("id", "name", "occurrence", "weekday")),
    "meal": ("calories_mealtrack", ("date", "occurrence"), ("date", "occurrence", "completed")),
    "gym_set": ("gym_log_set", ("id",), ("id", "exercise_log_id", "set_number", "weight", "reps", "rir", "notes")),
}
_MEALS = ("morning", "afternoon", "evening")


def _requested():
    if ctx.get("trigger") != "chat" or not ctx.get("owner_messages"):
        raise ToolError("Healthcare changes require a request from the owner in chat")


def _normalize(row):
    if row is None:
        return None
    return {k: (float(v) if isinstance(v, Decimal) else v.isoformat() if isinstance(v, (date, datetime)) else v)
            for k, v in row.items()}


def _find(cur, entity, key, lock=False):
    table, keys, columns = _TABLES[entity]
    where = " AND ".join(f"{name} = %s" for name in keys)
    rows = fetch_all(cur, f"SELECT {', '.join(columns)} FROM {table} WHERE {where}" +
                     (" FOR UPDATE" if lock else ""), tuple(key[name] for name in keys))
    if len(rows) > 1:
        raise ToolError("multiple matching records; resolve the ambiguity before changing them")
    return _normalize(rows[0]) if rows else None


def _record(cur, entity, key, before, after, summary):
    action_id = log_brain_action(cur, f"healthcare_{entity}", summary,
                                 {"type": "healthcare_record", "entity": entity, "key": key,
                                  "before": before, "after": after}, entity, key.get("id"))
    return {"ok": True, "action_id": action_id, "before": before, "after": after}


def _int(value, minimum, maximum, label):
    if isinstance(value, bool) or not isinstance(value, int) or not minimum <= value <= maximum:
        raise ToolError(f"{label} must be an integer from {minimum} to {maximum}")


def _number(value, minimum, maximum, label):
    if (isinstance(value, bool) or not isinstance(value, (int, float)) or
            (isinstance(value, float) and not math.isfinite(value)) or not minimum <= value <= maximum):
        raise ToolError(f"{label} must be between {minimum} and {maximum}")


def mental_today(cur):
    from routers.welfare import _ensure_mental_tables
    _ensure_mental_tables(cur)
    rows = fetch_all(cur, """SELECT id, date, sleep_hours, stress, journal_note FROM mental_log
                             WHERE date = %s ORDER BY id""", (local_today(),))
    return {"date": local_today().isoformat(), "entries": [_normalize(row) for row in rows]}


def menu(cur):
    return {"menu": fetch_all(cur, "SELECT id, name, weekday, occurrence FROM calories_menu ORDER BY weekday, occurrence, id"),
            "today": local_today().isoformat(),
            "tracking": fetch_all(cur, "SELECT occurrence, completed FROM calories_mealtrack WHERE date = %s",
                                  (local_today(),))}


def shopping(cur):
    return {"list": fetch_all(cur, "SELECT item FROM shopping_list ORDER BY item"),
            "available": fetch_all(cur, """SELECT item FROM shopping_food WHERE active = true
                                          UNION SELECT item FROM shopping_others WHERE active = true ORDER BY item""")}


def log_weight(cur, weight):
    _requested()
    _number(weight, .1, 999.9, "weight in kg")
    from routers.weight import _ensure_weight_table
    _ensure_weight_table(cur)
    cur.execute("INSERT INTO weight_log (date, weight) VALUES (%s, %s) RETURNING id",
                (local_today(), round(float(weight), 1)))
    key = {"id": cur.fetchone()["id"]}
    return _record(cur, "weight", key, None, _find(cur, "weight", key), "Agent: logged weight")


def update_mental(cur, sleep_hours=None, stress=None, journal_note=None):
    _requested()
    if sleep_hours is None and stress is None and journal_note is None:
        raise ToolError("provide at least one requested field")
    if sleep_hours is not None:
        _number(sleep_hours, 0, 24, "sleep_hours")
    if stress is not None:
        _int(stress, 1, 5, "stress")
    if journal_note is not None and (not isinstance(journal_note, str) or len(journal_note) > 5000):
        raise ToolError("journal_note must be text of at most 5000 characters")
    from routers.welfare import _ensure_mental_tables
    _ensure_mental_tables(cur)
    cur.execute("LOCK TABLE mental_log IN SHARE ROW EXCLUSIVE MODE")
    rows = fetch_all(cur, "SELECT id FROM mental_log WHERE date = %s ORDER BY id FOR UPDATE", (local_today(),))
    if len(rows) > 1:
        raise ToolError("multiple entries exist today; clarify which entry should be changed")
    if rows:
        key = {"id": rows[0]["id"]}
        before = _find(cur, "mental", key)
        cur.execute("""UPDATE mental_log SET sleep_hours = COALESCE(%s, sleep_hours),
                       stress = COALESCE(%s, stress), journal_note = COALESCE(%s, journal_note)
                       WHERE id = %s""", (sleep_hours, stress, journal_note, key["id"]))
    else:
        cur.execute("""INSERT INTO mental_log (date, sleep_hours, stress, journal_note)
                       VALUES (%s, %s, %s, %s) RETURNING id""", (local_today(), sleep_hours, stress, journal_note))
        key, before = {"id": cur.fetchone()["id"]}, None
    return _record(cur, "mental", key, before, _find(cur, "mental", key), "Agent: updated wellbeing entry")


def set_menu(cur, weekday, occurrence, operation, name=None):
    _requested()
    _int(weekday, 0, 6, "weekday")
    if occurrence not in _MEALS or operation not in ("set", "delete"):
        raise ToolError("use a valid occurrence and operation")
    if operation == "set" and (not isinstance(name, str) or not name.strip() or len(name) > 500):
        raise ToolError("name must be non-empty text of at most 500 characters")
    if operation == "delete" and name is not None:
        raise ToolError("omit name when deleting a meal")
    row = fetch_one(cur, """SELECT id FROM calories_menu WHERE weekday = %s AND occurrence = %s FOR UPDATE""",
                    (weekday, occurrence))
    if not row and operation == "delete":
        raise ToolError("menu entry not found")
    if row:
        key = {"id": row["id"]}
        before = _find(cur, "menu", key)
        if operation == "delete":
            cur.execute("DELETE FROM calories_menu WHERE id = %s", (key["id"],))
        else:
            cur.execute("UPDATE calories_menu SET name = %s WHERE id = %s", (name.strip(), key["id"]))
    else:
        cur.execute("""INSERT INTO calories_menu (name, weekday, occurrence) VALUES (%s, %s, %s)
                       ON CONFLICT (weekday, occurrence) DO NOTHING RETURNING id""",
                    (name.strip(), weekday, occurrence))
        inserted = cur.fetchone()
        if not inserted:
            raise ToolError("menu changed concurrently; inspect it again")
        key, before = {"id": inserted["id"]}, None
    return _record(cur, "menu", key, before, _find(cur, "menu", key), "Agent: changed weekly menu")


def set_meal(cur, occurrence, completed):
    _requested()
    if occurrence not in _MEALS or not isinstance(completed, bool):
        raise ToolError("provide an occurrence and an explicit true/false completed state")
    if not fetch_one(cur, "SELECT 1 AS x FROM calories_menu WHERE weekday = %s AND occurrence = %s",
                     (local_today().weekday(), occurrence)):
        raise ToolError("no meal is planned for this occurrence today; inspect health_menu first")
    cur.execute("LOCK TABLE calories_mealtrack IN SHARE ROW EXCLUSIVE MODE")
    key = {"date": local_today().isoformat(), "occurrence": occurrence}
    before = _find(cur, "meal", key, lock=True)
    if before is None:
        cur.execute("INSERT INTO calories_mealtrack (date, occurrence, completed) VALUES (%s, %s, %s)",
                    (key["date"], occurrence, completed))
    else:
        cur.execute("UPDATE calories_mealtrack SET completed = %s WHERE date = %s AND occurrence = %s",
                    (completed, key["date"], occurrence))
    return _record(cur, "meal", key, before, _find(cur, "meal", key), "Agent: changed meal tracking")


def change_shopping(cur, item, operation):
    _requested()
    if not isinstance(item, str) or not item.strip() or len(item) > 200 or operation not in ("add", "remove"):
        raise ToolError("provide a non-empty item and add or remove")
    item = item.strip()
    cur.execute("LOCK TABLE shopping_list IN SHARE ROW EXCLUSIVE MODE")
    before = fetch_one(cur, "SELECT COUNT(*) AS n FROM shopping_list WHERE item = %s", (item,))["n"]
    if operation == "add":
        if before:
            raise ToolError("item is already on the list")
        cur.execute("INSERT INTO shopping_list (item) VALUES (%s)", (item,))
    else:
        if not before:
            raise ToolError("item is not on the list")
        cur.execute("DELETE FROM shopping_list WHERE item = %s", (item,))
    after = 1 if operation == "add" else 0
    action_id = log_brain_action(cur, "healthcare_shopping", "Agent: changed shopping list",
                                 {"type": "healthcare_shopping", "item": item, "before": before, "after": after})
    return {"ok": True, "item": item, "operation": operation, "action_id": action_id}


def change_gym_set(cur, set_id, operation, weight=None, reps=None, rir=None, notes=None):
    _requested()
    _int(set_id, 1, 2147483647, "set_id")
    if operation not in ("update", "delete"):
        raise ToolError("operation must be update or delete")
    if weight is not None:
        _number(weight, 0, 9999, "weight")
    if reps is not None:
        _int(reps, 1, 100000, "reps")
    if rir is not None:
        _int(rir, 0, 100000, "rir")
    if notes is not None and (not isinstance(notes, str) or len(notes) > 1000):
        raise ToolError("notes must be text of at most 1000 characters")
    values = {"weight": weight, "reps": reps, "rir": rir, "notes": notes}
    fields = {k: v for k, v in values.items() if v is not None}
    if operation == "update" and not fields:
        raise ToolError("provide at least one field to update")
    if operation == "delete" and fields:
        raise ToolError("omit update fields when deleting a set")
    key = {"id": set_id}
    before = _find(cur, "gym_set", key, lock=True)
    if not before:
        raise ToolError("gym set not found; inspect gym_history first")
    if operation == "delete":
        cur.execute("DELETE FROM gym_log_set WHERE id = %s", (set_id,))
    else:
        cur.execute("UPDATE gym_log_set SET " + ", ".join(f"{k} = %s" for k in fields) + " WHERE id = %s",
                    (*fields.values(), set_id))
    return _record(cur, "gym_set", key, before, _find(cur, "gym_set", key), "Agent: changed a gym set")


def undo_record(cur, undo):
    entity, key, before, after = undo["entity"], undo["key"], undo["before"], undo["after"]
    table, keys, columns = _TABLES[entity]
    if _find(cur, entity, key, lock=True) != after:
        raise Conflict("The record changed after the agent action; restore it manually")
    where = " AND ".join(f"{name} = %s" for name in keys)
    key_values = tuple(key[name] for name in keys)
    if before is None:
        cur.execute(f"DELETE FROM {table} WHERE {where}", key_values)
    elif after is None:
        if entity == "menu" and fetch_one(cur, """SELECT 1 AS x FROM calories_menu
                                                  WHERE weekday = %s AND occurrence = %s""",
                                          (before["weekday"], before["occurrence"])):
            raise Conflict("The weekly meal slot is occupied; restore it manually")
        if entity == "gym_set":
            if not fetch_one(cur, "SELECT 1 AS x FROM gym_log_exercise WHERE id = %s", (before["exercise_log_id"],)):
                raise Conflict("The exercise was removed; restore the set manually")
            if fetch_one(cur, """SELECT 1 AS x FROM gym_log_set WHERE exercise_log_id = %s AND set_number = %s""",
                         (before["exercise_log_id"], before["set_number"])):
                raise Conflict("The set number is occupied; restore the set manually")
        cur.execute(f"INSERT INTO {table} ({', '.join(columns)}) VALUES ({', '.join(['%s'] * len(columns))})",
                    tuple(before[name] for name in columns))
    else:
        fields = [name for name in columns if name not in keys]
        cur.execute(f"UPDATE {table} SET " + ", ".join(f"{name} = %s" for name in fields) + f" WHERE {where}",
                    tuple(before[name] for name in fields) + key_values)


def undo_shopping(cur, undo):
    cur.execute("LOCK TABLE shopping_list IN SHARE ROW EXCLUSIVE MODE")
    count = fetch_one(cur, "SELECT COUNT(*) AS n FROM shopping_list WHERE item = %s", (undo["item"],))["n"]
    if count != undo["after"]:
        raise Conflict("The shopping item changed after the agent action; restore it manually")
    if count:
        cur.execute("DELETE FROM shopping_list WHERE item = %s", (undo["item"],))
    for _ in range(undo["before"]):
        cur.execute("INSERT INTO shopping_list (item) VALUES (%s)", (undo["item"],))

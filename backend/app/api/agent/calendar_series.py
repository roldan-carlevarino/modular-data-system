"""Verified, reversible changes to future occurrences of a calendar series."""
import json
import re
import unicodedata
from datetime import date, datetime, time, timedelta

from agent.brain.tooling import ToolError, log_brain_action
from agent.db import jsonable
from agent.errors import Conflict
from routers import calendar_recurrence
from routers.tz import local_now


def _json(value):
    return json.loads(json.dumps(value, default=jsonable))


def _snapshot(cur, recurrence_id, effective_date):
    calendar_recurrence.lock(cur)
    cur.execute("""SELECT id, title, start_date, end_date, start_minute, duration_minutes,
                          frequency, interval_count, weekdays, active
                   FROM calendar_recurrence WHERE id = %s FOR UPDATE""", (recurrence_id,))
    series = cur.fetchone()
    if not series:
        raise ToolError("calendar series not found")
    cur.execute("""SELECT id, effective_date, data FROM calendar_recurrence_revision
                   WHERE recurrence_id = %s ORDER BY effective_date, id FOR UPDATE""", (recurrence_id,))
    revisions = cur.fetchall()
    cur.execute("""SELECT occurrence_date, item_id FROM calendar_recurrence_occurrence
                   WHERE recurrence_id = %s AND occurrence_date >= %s
                   ORDER BY occurrence_date FOR UPDATE""", (recurrence_id, effective_date))
    occurrences = cur.fetchall()
    ids = [row["item_id"] for row in occurrences if row["item_id"] is not None]
    items = {}
    if ids:
        cur.execute("SELECT id, to_jsonb(ci) AS item FROM calendar_item ci WHERE id = ANY(%s) ORDER BY id FOR UPDATE",
                    (ids,))
        items = {row["id"]: row["item"] for row in cur.fetchall()}
    return _json({"series": series, "revisions": revisions,
                  "occurrences": [{**row, "item": items.get(row["item_id"])} for row in occurrences]})


def _base(series):
    return {key: series[key] for key in ("title", "end_date", "start_minute", "duration_minutes",
                                          "frequency", "interval_count", "weekdays")}


def _version(snapshot, day):
    result = _base(snapshot["series"])
    for revision in snapshot["revisions"]:
        if revision["effective_date"] > day.isoformat():
            break
        result = revision["data"]
    return result


def _occurs(series, version, day):
    end = date.fromisoformat(version["end_date"]) if version["end_date"] else None
    return calendar_recurrence.occurs_on(date.fromisoformat(series["start_date"]), end, version["frequency"],
                                         version["interval_count"], version["weekdays"], day)


def _expected(version, day):
    start = datetime.combine(day, time.min) + timedelta(minutes=version["start_minute"])
    return start, start + timedelta(minutes=version["duration_minutes"])


def _unmodified(item, version, day):
    if item is None:
        return False
    start, end = _expected(version, day)
    return (item["title"] == version["title"] and item["item_kind"] == "note"
            and item["item_ref_id"] is None and not item["featured"] and item["start_time"] == start.isoformat()
            and item["end_time"] == end.isoformat() and item["duration_minutes"] == version["duration_minutes"]
            and item["start_minute"] == start.minute)


def _normalise(series, old, title, start, duration_minutes, frequency, interval, weekdays, end_date, repeat_forever):
    result = dict(old)
    if title is not None:
        if not isinstance(title, str) or not title.strip() or len(title.strip()) > 120:
            raise ToolError("title must be 1-120 chars")
        result["title"] = title.strip()
    if start is not None:
        match = re.fullmatch(r"(\d{1,2}):(\d{2})", start) if isinstance(start, str) else None
        if not match or int(match.group(1)) > 23 or int(match.group(2)) > 59:
            raise ToolError("start must be HH:MM")
        result["start_minute"] = int(match.group(1)) * 60 + int(match.group(2))
    if duration_minutes is not None:
        if isinstance(duration_minutes, bool) or not isinstance(duration_minutes, int) or not 1 <= duration_minutes <= 1440:
            raise ToolError("duration_minutes must be a whole number between 1 and 1440")
        result["duration_minutes"] = duration_minutes
    if frequency is not None:
        if frequency not in ("daily", "weekly", "monthly", "yearly"):
            raise ToolError("frequency must be daily, weekly, monthly or yearly")
        result["frequency"] = frequency
    if interval is not None:
        if isinstance(interval, bool) or not isinstance(interval, int) or not 1 <= interval <= 366:
            raise ToolError("interval must be a whole number between 1 and 366")
        result["interval_count"] = interval
    if result["frequency"] == "weekly":
        days = weekdays if weekdays is not None else (old["weekdays"] if old["frequency"] == "weekly" else None)
        if (not isinstance(days, list) or not days or
                any(isinstance(d, bool) or not isinstance(d, int) or not 0 <= d <= 6 for d in days)):
            raise ToolError("weekly recurrence requires weekdays, Monday=0 through Sunday=6")
        result["weekdays"] = sorted(set(days))
    else:
        if weekdays:
            raise ToolError("weekdays are only valid for weekly recurrence")
        result["weekdays"] = []
    if repeat_forever is not None and not isinstance(repeat_forever, bool):
        raise ToolError("repeat_forever must be a boolean")
    if repeat_forever is True and end_date is not None:
        raise ToolError("choose repeat_forever or end_date, not both")
    if repeat_forever is False and end_date is None:
        raise ToolError("end_date is required when repeat_forever is false")
    if repeat_forever is True:
        result["end_date"] = None
    elif end_date is not None:
        try:
            end = date.fromisoformat(end_date)
        except (TypeError, ValueError):
            raise ToolError("end_date must be YYYY-MM-DD")
        if end < date.fromisoformat(series["start_date"]):
            raise ToolError("end_date cannot be before the series start date")
        result["end_date"] = end.isoformat()
    if result == old:
        raise ToolError("no series fields would change")
    return result


def _apply_occurrences(cur, snapshot, version):
    changed = removed = preserved = 0
    series = snapshot["series"]
    for occurrence in snapshot["occurrences"]:
        day = date.fromisoformat(occurrence["occurrence_date"])
        item = occurrence["item"]
        if item is None:
            preserved += 1
            continue
        old = _version(snapshot, day)
        if not _occurs(series, old, day) or not _unmodified(item, old, day):
            preserved += 1
            continue
        if not _occurs(series, version, day):
            cur.execute("DELETE FROM calendar_recurrence_occurrence WHERE recurrence_id = %s AND occurrence_date = %s",
                        (series["id"], day))
            cur.execute("DELETE FROM calendar_item WHERE id = %s", (item["id"],))
            removed += 1
            continue
        start, end = _expected(version, day)
        slot_start = start.replace(minute=0)
        cur.execute("SELECT id FROM calendar_slot WHERE start_time = %s AND end_time = %s ORDER BY id LIMIT 1",
                    (slot_start, slot_start + timedelta(hours=1)))
        slot = cur.fetchone()
        if slot is None:
            cur.execute("INSERT INTO calendar_slot (start_time, end_time) VALUES (%s, %s) RETURNING id",
                        (slot_start, slot_start + timedelta(hours=1)))
            slot = cur.fetchone()
        slot_id = slot["id"]
        position = item["position"]
        if slot_id != item["calendar_slot_id"]:
            cur.execute("SELECT COALESCE(MAX(position), -1) + 1 AS position FROM calendar_item WHERE calendar_slot_id = %s",
                        (slot_id,))
            position = cur.fetchone()["position"]
        cur.execute("""UPDATE calendar_item SET calendar_slot_id = %s, position = %s, title = %s,
                       start_minute = %s, start_time = %s, end_time = %s, duration_minutes = %s WHERE id = %s""",
                    (slot_id, position, version["title"], start.minute, start, end,
                     version["duration_minutes"], item["id"]))
        changed += 1
    return changed, removed, preserved


def _conflicts(cur, series, version, first):
    from agent.brain.write_tools import _conflict_summary
    from routers import calendar

    last = first + timedelta(days=13)
    plain = cur.connection.cursor()
    cur.execute("SAVEPOINT series_conflicts")
    try:
        day = first - timedelta(days=1)
        while day <= last + timedelta(days=1):
            calendar._apply_template_if_empty(plain, day)
            day += timedelta(days=1)
        calendar_recurrence.materialize_range(plain, first - timedelta(days=1), last + timedelta(days=1))
        conflicts = []
        day = first
        while day <= last:
            if _occurs(series, version, day):
                cur.execute("""SELECT ci.id, ci.start_time, ci.end_time FROM calendar_recurrence_occurrence ro
                               JOIN calendar_item ci ON ci.id = ro.item_id
                               WHERE ro.recurrence_id = %s AND ro.occurrence_date = %s""", (series["id"], day))
                item = cur.fetchone()
                if item and item["start_time"] and item["end_time"]:
                    for conflict in calendar._find_time_overlaps(plain, item["start_time"], item["end_time"],
                                                                 exclude_item_id=item["id"]):
                        conflicts.append({"occurrence": item["start_time"].isoformat(), **conflict})
            day += timedelta(days=1)
    finally:
        cur.execute("ROLLBACK TO SAVEPOINT series_conflicts")
        cur.execute("RELEASE SAVEPOINT series_conflicts")
        plain.close()
    return {"conflicts_checked_through": last.isoformat(), **_conflict_summary(conflicts)}


def _related_series(cur, recurrence_id, title):
    def words(value):
        text = unicodedata.normalize("NFKD", value.casefold())
        text = "".join(char for char in text if not unicodedata.combining(char))
        generic = {"session", "sessions", "sesion", "sesiones", "task", "tasks", "tarea",
                   "tareas", "event", "events", "evento", "eventos", "daily", "weekly", "diario", "semanal"}
        return {word for word in re.findall(r"\w+", text) if len(word) >= 3 and word not in generic}

    terms = words(title)
    if not terms:
        return [], 0
    cur.execute("""SELECT r.id, r.title, rev.data->>'title' AS latest_title
                   FROM calendar_recurrence r LEFT JOIN LATERAL (
                       SELECT data FROM calendar_recurrence_revision
                       WHERE recurrence_id = r.id ORDER BY effective_date DESC, id DESC LIMIT 1
                   ) rev ON TRUE WHERE r.active AND r.id <> %s ORDER BY r.id""", (recurrence_id,))
    matches = [dict(row) for row in cur.fetchall()
               if terms.intersection(words(row["title"]) | words(row["latest_title"] or ""))]
    return matches[:10], max(0, len(matches) - 10)


def apply_edit(cur, recurrence_id, title=None, start=None, duration_minutes=None, frequency=None, interval=None,
               weekdays=None, end_date=None, repeat_forever=None, effective_date=None):
    if isinstance(recurrence_id, bool) or not isinstance(recurrence_id, int) or recurrence_id <= 0:
        raise ToolError("recurrence_id must be a positive integer")
    now = local_now().replace(tzinfo=None)
    try:
        first = date.fromisoformat(effective_date) if effective_date is not None else now.date()
    except (TypeError, ValueError):
        raise ToolError("effective_date must be YYYY-MM-DD")
    if first < now.date():
        raise ToolError("effective_date cannot be in the past")
    if first > date.max - timedelta(days=14):
        raise ToolError("effective_date is too late to check conflicts")
    snapshot = _snapshot(cur, recurrence_id, first)
    series = snapshot["series"]
    if not series["active"]:
        raise ToolError("the calendar series is inactive")
    if any(revision["effective_date"] > first.isoformat() for revision in snapshot["revisions"]):
        raise ToolError("a later series edit is already scheduled")
    old = _version(snapshot, first)
    new = _normalise(series, old, title, start, duration_minutes, frequency, interval, weekdays, end_date,
                     repeat_forever)
    if first == now.date() and any(_occurs(series, v, first) and _expected(v, first)[0] <= now for v in (old, new)):
        if effective_date is not None:
            raise ToolError("today's occurrence has started; choose a later effective date")
        first += timedelta(days=1)
        snapshot = _snapshot(cur, recurrence_id, first)
        if any(revision["effective_date"] > first.isoformat() for revision in snapshot["revisions"]):
            raise ToolError("a later series edit is already scheduled")
        old = _version(snapshot, first)
        new = _normalise(series, old, title, start, duration_minutes, frequency, interval, weekdays, end_date,
                         repeat_forever)
    if len(snapshot["occurrences"]) > 5000:
        raise ToolError("more than 5000 future occurrences; narrow the effective date")
    cur.execute("""INSERT INTO calendar_recurrence_revision (recurrence_id, effective_date, data)
                   VALUES (%s, %s, %s::jsonb) RETURNING id""", (recurrence_id, first, json.dumps(new)))
    revision_id = cur.fetchone()["id"]
    changed, removed, preserved = _apply_occurrences(cur, snapshot, new)
    after = _snapshot(cur, recurrence_id, first)
    conflicts = _conflicts(cur, series, new, first)
    action_id = log_brain_action(cur, "edit_recurring_event", f"Edited recurring calendar «{series['title']}»",
                                 {"type": "calendar_recurrence_edit", "before": snapshot, "after": after,
                                  "revision_id": revision_id, "effective_date": first.isoformat()},
                                 "calendar_recurrence", recurrence_id)
    similar, omitted = _related_series(cur, recurrence_id, old["title"])
    return {"ok": True, "action_id": action_id, "recurrence_id": recurrence_id, "effective_date": first.isoformat(),
            "updated_occurrences": changed, "removed_occurrences": removed, "preserved_exceptions": preserved,
            "similar_series": similar, "similar_series_omitted": omitted,
            "note": "Past events and individually edited or deleted occurrences are preserved. "
                    "Conflicts after the checked date have not been assessed.", **conflicts}


def undo_edit(cur, data):
    before, after = data["before"], data["after"]
    first = date.fromisoformat(data["effective_date"])
    now = local_now().replace(tzinfo=None)
    undo_date = max(first, now.date())
    old_version = _version(before, undo_date)
    new_version = _version(after, undo_date)
    if undo_date == now.date() and any(
            _occurs(before["series"], v, undo_date) and _expected(v, undo_date)[0] <= now
            for v in (old_version, new_version)):
        undo_date += timedelta(days=1)
        old_version = _version(before, undo_date)
    try:
        current = _snapshot(cur, before["series"]["id"], undo_date)
    except ToolError as e:
        raise Conflict("The series no longer exists") from e
    if current["series"] != after["series"] or current["revisions"] != after["revisions"]:
        raise Conflict("The series changed; restore it manually")
    cutoff = undo_date.isoformat()
    old_rows = {row["occurrence_date"]: row for row in before["occurrences"] if row["occurrence_date"] >= cutoff}
    new_rows = {row["occurrence_date"]: row for row in after["occurrences"] if row["occurrence_date"] >= cutoff}
    current_rows = {row["occurrence_date"]: row for row in current["occurrences"]}
    for day, old in old_rows.items():
        if old != new_rows.get(day) and current_rows.get(day) != new_rows.get(day):
            raise Conflict("An affected occurrence changed; restore the series manually")

    extras = [row for day, row in current_rows.items() if day not in new_rows]
    _apply_occurrences(cur, {**current, "occurrences": extras}, old_version)
    for day, old in old_rows.items():
        item = old["item"]
        if not item or old == new_rows.get(day):
            continue
        if item["calendar_slot_id"] is not None:
            cur.execute("SELECT 1 FROM calendar_slot WHERE id = %s FOR UPDATE", (item["calendar_slot_id"],))
            if not cur.fetchone():
                raise Conflict("An original calendar slot no longer exists")
        if day not in new_rows:
            cur.execute("SELECT 1 FROM calendar_item WHERE id = %s", (item["id"],))
            if cur.fetchone():
                raise Conflict("An original event ID is already in use; restore the series manually")
            cur.execute("""SELECT 1 FROM calendar_item WHERE title = %s AND item_kind = %s
                           AND start_time = %s AND end_time = %s AND duration_minutes = %s LIMIT 1""",
                        (item["title"], item["item_kind"], item["start_time"], item["end_time"],
                         item["duration_minutes"]))
            if cur.fetchone():
                raise Conflict("A matching event already exists; restore the series manually")
            cur.execute("INSERT INTO calendar_item SELECT (jsonb_populate_record(NULL::calendar_item, %s::jsonb)).*",
                        (json.dumps(item),))
            cur.execute("""INSERT INTO calendar_recurrence_occurrence (recurrence_id, occurrence_date, item_id)
                           VALUES (%s, %s, %s)""", (before["series"]["id"], day, item["id"]))
        else:
            cur.execute("""UPDATE calendar_item ci SET calendar_slot_id = x.calendar_slot_id, position = x.position,
                           title = x.title, start_minute = x.start_minute, start_time = x.start_time,
                           end_time = x.end_time, duration_minutes = x.duration_minutes
                           FROM jsonb_populate_record(NULL::calendar_item, %s::jsonb) x WHERE ci.id = %s""",
                        (json.dumps(item), item["id"]))
    if undo_date == first:
        cur.execute("DELETE FROM calendar_recurrence_revision WHERE id = %s", (data["revision_id"],))
    else:
        cur.execute("""INSERT INTO calendar_recurrence_revision (recurrence_id, effective_date, data)
                       VALUES (%s, %s, %s::jsonb)""",
                    (before["series"]["id"], undo_date, json.dumps(old_version)))

"""Tools with side effects. Changes to the owner's notes, concept tree, profile and goals are
proposals; everything else is applied directly and logged in agent_action so it can be undone.
"""
import json
import re
from datetime import date as calendar_date, datetime, timedelta, timezone
from datetime import time as dtime

import intel_cards
from agent.actions import block_is_busy, local_day_start
from agent.brain.tooling import ToolError, as_proposal, ctx, goal_fields, log_brain_action, parse_date
from agent.config import LLM_MODEL, MAX_MEMORY, MAX_NOTE_CHARS, MAX_OPEN_REMINDERS, MAX_PROACTIVE_MESSAGES_PER_DAY
from agent.db import fetch_one
from agent.goals import propose_goal, propose_profile, save_weekly_review
from agent.proposals import propose_block_edit, propose_concept_move
from agent.text import split_notes
from routers.tz import local_today


def t_patch_block(cur, block_id, find, replace, reason):
    if not find or len(find) > 2000 or len(replace or "") > 2000:
        raise ToolError("find must be 1-2000 chars and replace at most 2000 chars")
    if block_is_busy(cur, block_id):
        raise ToolError("the owner edited this block in the last 24h (or it was rewritten this week): leave it")
    b = fetch_one(cur, "SELECT content FROM knowledge_blocks WHERE id = %s", (block_id,))
    if not b:
        raise ToolError(f"block {block_id} not found")
    notes, body = split_notes(b["content"] or "")
    count = body.count(find)
    if count != 1:
        raise ToolError(f"`find` must occur exactly once in the block body (found {count}); read_block first")
    new_body = body.replace(find, replace or "", 1)
    if len(new_body) < 0.8 * len(body):
        raise ToolError("patch removes too much text; use request_writing(rewrite) instead")
    return as_proposal(propose_block_edit, cur, block_id, new_body, reason, "patch_block", "brain",
                     model=LLM_MODEL)


def t_request_writing(cur, kind, instructions, block_id=None, concept_id=None):
    if kind in ("complete", "rewrite"):
        if not block_id:
            raise ToolError("block_id is required for complete/rewrite")
        if block_is_busy(cur, block_id):
            raise ToolError("the owner edited this block in the last 24h (or it was rewritten this week): leave it")
        b = fetch_one(cur, "SELECT content FROM knowledge_blocks WHERE id = %s", (block_id,))
        if not b:
            raise ToolError(f"block {block_id} not found")
        if len(intel_cards.strip_notes(b["content"] or "")) > MAX_NOTE_CHARS:
            raise ToolError("block too long for the writer model; use patch_block for targeted edits")
        stype, sid = "block", block_id
    elif kind == "create":
        if not concept_id or not fetch_one(cur, "SELECT 1 AS x FROM knowledge_concepts WHERE id = %s", (concept_id,)):
            raise ToolError("a valid concept_id is required for create")
        stype, sid = "concept", concept_id
    else:
        raise ToolError("kind must be complete, rewrite or create")
    if fetch_one(cur, """SELECT 1 AS x FROM agent_task t JOIN agent_finding f ON f.id = t.finding_id
                    WHERE t.status IN ('pending', 'in_progress') AND f.subject_type = %s AND f.subject_id = %s""",
            (stype, sid)):
        raise ToolError("a writing task for this target is already queued")
    fkind = {"complete": "block_todo", "rewrite": "weak_block", "create": "concept_empty"}[kind]
    cur.execute("""
        INSERT INTO agent_finding (kind, subject_type, subject_id, fingerprint, severity, data, status)
        VALUES (%s, %s, %s, %s, 0.9, %s, 'queued') RETURNING id
    """, (fkind, stype, sid, f"brain:{kind}:{stype}:{sid}:{datetime.now(timezone.utc).timestamp()}",
          json.dumps({"requested_by": "brain", "instructions": instructions[:1500]})))
    finding_id = cur.fetchone()["id"]
    cur.execute("INSERT INTO agent_task (finding_id, kind, instructions) VALUES (%s, %s, %s) RETURNING id",
                (finding_id, kind, instructions[:1500]))
    return {"ok": True, "task_id": cur.fetchone()["id"],
            "note": "queued for the local writer; if valid, complete/rewrite become a proposal for the "
                    "owner and create adds the note"}


def t_create_concept(cur, name, reason, parent_id=None):
    name = (name or "").strip()
    if not name or len(name) > 120:
        raise ToolError("name must be 1-120 chars")
    if fetch_one(cur, "SELECT id FROM knowledge_concepts WHERE LOWER(name) = LOWER(%s)", (name,)):
        raise ToolError("a concept with that name already exists")
    if parent_id and not fetch_one(cur, "SELECT 1 AS x FROM knowledge_concepts WHERE id = %s", (parent_id,)):
        raise ToolError("parent not found")
    cur.execute("INSERT INTO knowledge_concepts (name, parent_concept_id) VALUES (%s, %s) RETURNING id",
                (name, parent_id))
    cid = cur.fetchone()["id"]
    if parent_id:
        cur.execute("""INSERT INTO knowledge_concept_projects (concept_id, project_id)
                       SELECT %s, project_id FROM knowledge_concept_projects WHERE concept_id = %s
                       ON CONFLICT DO NOTHING""", (cid, parent_id))
    action_id = log_brain_action(cur, "create_concept", f"Agent: created concept «{name}» — {reason}",
                     {"type": "concept_create", "concept_id": cid}, "concept", cid)
    return {"ok": True, "concept_id": cid, "action_id": action_id}


def t_move_concept(cur, concept_id, reason, new_parent_id=None):
    c = fetch_one(cur, "SELECT id, name, parent_concept_id FROM knowledge_concepts WHERE id = %s", (concept_id,))
    if not c:
        raise ToolError("concept not found")
    if new_parent_id:
        cycle = fetch_one(cur, """
            WITH RECURSIVE d AS (SELECT id FROM knowledge_concepts WHERE id = %s
                                 UNION ALL SELECT k.id FROM knowledge_concepts k JOIN d ON k.parent_concept_id = d.id)
            SELECT 1 AS x FROM d WHERE id = %s""", (concept_id, new_parent_id))
        if cycle:
            raise ToolError("cannot move a concept under itself or its descendants")
    if c["parent_concept_id"] == new_parent_id:
        raise ToolError("the concept is already there")
    return as_proposal(propose_concept_move, cur, concept_id, new_parent_id,
                     f"Move «{c['name']}»: {reason}", "brain", LLM_MODEL)


def t_link_concept_project(cur, concept_id, project_id):
    c = fetch_one(cur, "SELECT name FROM knowledge_concepts WHERE id = %s", (concept_id,))
    p = fetch_one(cur, "SELECT name FROM projects WHERE id = %s", (project_id,))
    if not c or not p:
        raise ToolError("concept or project not found")
    cur.execute("""INSERT INTO knowledge_concept_projects (concept_id, project_id) VALUES (%s, %s)
                   ON CONFLICT DO NOTHING""", (concept_id, project_id))
    if not cur.rowcount:
        raise ToolError("already linked")
    action_id = log_brain_action(cur, "link_concept_project", f"Linked «{c['name']}» to project {p['name']}",
                     {"type": "concept_project_link", "concept_id": concept_id, "project_id": project_id},
                     "concept", concept_id)
    return {"ok": True, "action_id": action_id}


def t_propose_profile(cur, about, reason):
    return as_proposal(propose_profile, cur, about, reason, "brain", LLM_MODEL)


def t_propose_goal(cur, title, area, reason, **args):
    fields = goal_fields({"title": title, "area": area, **args})
    return as_proposal(propose_goal, cur, fields, f"New goal «{title}»: {reason}",
                     source="brain", model=LLM_MODEL)


def t_propose_goal_update(cur, goal_id, reason, **args):
    return as_proposal(propose_goal, cur, goal_fields(args), reason, goal_id=goal_id,
                     source="brain", model=LLM_MODEL)


def t_weekly_review(cur, text):
    text = (text or "").strip()
    if len(text) < 40:
        raise ToolError("the review is too short")
    try:
        return {"ok": True, "message_id": save_weekly_review(cur, text, ctx.get("session_id"))}
    except ValueError as e:
        raise ToolError(str(e))


def t_create_reminder(cur, text, block_id=None, concept_id=None):
    text = re.sub(r"\s+", " ", text or "").strip()
    if not text or len(text) > 160:
        raise ToolError("text must be 1-160 chars")
    if fetch_one(cur, "SELECT COUNT(*) AS n FROM agent_reminder WHERE status = 'open'")["n"] >= MAX_OPEN_REMINDERS:
        raise ToolError(f"there are already {MAX_OPEN_REMINDERS} open reminders; don't add more")
    stype, sid = ("block", block_id) if block_id else ("concept", concept_id) if concept_id else (None, None)
    cur.execute("""INSERT INTO agent_reminder (text, subject_type, subject_id) VALUES (%s, %s, %s) RETURNING id""",
                (text, stype, sid))
    rid = cur.fetchone()["id"]
    action_id = log_brain_action(cur, "create_reminder", text, {"reminder_id": rid}, stype, sid)
    cur.execute("UPDATE agent_action SET kind = 'reminder' WHERE id = %s", (action_id,))
    return {"ok": True, "reminder_id": rid}


def t_create_task(cur, title, date=None, part_of_day="morning"):
    title = (title or "").strip()
    if not title or len(title) > 120:
        raise ToolError("title must be 1-120 chars")
    d = parse_date(date)
    if part_of_day not in ("morning", "afternoon", "evening"):
        raise ToolError("part_of_day must be morning, afternoon or evening")
    verification = None
    if ctx.get("trigger") == "chat":
        from agent.calendar_changes import _verify
        verification = _verify("create_task", {"title": title, "date": d.isoformat(),
                                                "part_of_day": part_of_day}, {})
    if fetch_one(cur, """SELECT 1 AS x FROM task_occurrences o JOIN task t ON t.id = o.task_id
                    WHERE o.date = %s AND LOWER(t.name) = LOWER(%s)""", (d, title)):
        raise ToolError("that task already exists on that day")
    cur.execute("INSERT INTO task (name) VALUES (%s) RETURNING id", (title,))
    task_id = cur.fetchone()["id"]
    pos = fetch_one(cur, "SELECT COALESCE(MAX(position), -1) + 1 AS p FROM task_occurrences WHERE date = %s", (d,))["p"]
    cur.execute("""INSERT INTO task_occurrences (task_id, date, position, completed, occurrence, intraday_spill)
                   VALUES (%s, %s, %s, FALSE, %s, 0)""", (task_id, d, pos, part_of_day))
    action_id = log_brain_action(cur, "create_task", f"Agent: task «{title}» on {d.isoformat()}",
                     {"type": "task_create", "task_id": task_id}, "task", task_id)
    if verification:
        from agent.calendar_changes import _mark_verified
        _mark_verified(cur, action_id, verification, source="brain_task")
    return {"ok": True, "action_id": action_id}


def t_log_water(cur, mode, amount_ml=None):
    from routers.water import _ensure_water_tables
    from routers.welfare import GOALS

    if mode not in ("amount", "goal"):
        raise ToolError("mode must be amount or goal")
    if mode == "amount" and (isinstance(amount_ml, bool) or not isinstance(amount_ml, int) or amount_ml <= 0):
        raise ToolError("amount_ml must be a positive whole number")
    if mode == "goal" and amount_ml is not None:
        raise ToolError("amount_ml must be omitted when recording the daily goal")

    _ensure_water_tables(cur)
    today = local_today()
    cur.execute("INSERT INTO water_day (date, water) VALUES (%s, 0) ON CONFLICT (date) DO NOTHING", (today,))
    cur.execute("SELECT COALESCE(water, 0) AS water FROM water_day WHERE date = %s FOR UPDATE", (today,))
    before = cur.fetchone()["water"]
    increment = amount_ml if mode == "amount" else max(0, GOALS["water_ml"] - before)
    if not increment:
        return {"ok": True, "recorded": False, "date": today.isoformat(), "total_ml": before,
                "note": "The daily goal was already reached; no water was added."}
    cur.execute("UPDATE water_day SET water = COALESCE(water, 0) + %s WHERE date = %s RETURNING water",
                (increment, today))
    total = cur.fetchone()["water"]
    cur.execute("""INSERT INTO water_log (event, date, water_increment)
                   VALUES ('agent', %s, %s) RETURNING id""", (today, increment))
    log_id = cur.fetchone()["id"]
    action_id = log_brain_action(cur, "log_water", f"Agent: logged {increment} ml of water on {today.isoformat()}",
                                 {"type": "water_add", "log_id": log_id, "date": today.isoformat(),
                                  "amount_ml": increment}, "water_log", log_id)
    return {"ok": True, "recorded": True, "date": today.isoformat(), "added_ml": increment,
            "total_ml": total, "action_id": action_id}


def _conflict_summary(conflicts):
    return {
        "conflict_count": len(conflicts),
        "conflicts": [{**conflict, "title": (conflict.get("title") or "")[:120]}
                      for conflict in conflicts[:12]],
        "conflicts_omitted": max(0, len(conflicts) - 12),
    }


def _apply_create_calendar_event(cur, title, date, start, duration_minutes=60):
    from routers import calendar, calendar_recurrence
    title = (title or "").strip()
    if not title or len(title) > 120:
        raise ToolError("title must be 1-120 chars")
    d = parse_date(date)
    m = re.fullmatch(r"(\d{1,2}):(\d{2})", start or "")
    if not m or int(m.group(1)) > 23 or int(m.group(2)) > 59:
        raise ToolError("start must be HH:MM")
    if isinstance(duration_minutes, bool) or not isinstance(duration_minutes, int) or not 1 <= duration_minutes <= 1440:
        raise ToolError("duration_minutes must be a whole number between 1 and 1440")
    minutes = duration_minutes
    start_dt = datetime.combine(d, dtime(int(m.group(1)), int(m.group(2))))
    end_dt = start_dt + timedelta(minutes=minutes)
    plain = cur.connection.cursor()
    calendar._ensure_day_slots(plain, d)
    calendar._apply_template_if_empty(plain, d)
    calendar_recurrence.materialize_range(plain, d - timedelta(days=1), end_dt.date())
    conflicts = calendar._find_time_overlaps(plain, start_dt, end_dt)
    slot_start = start_dt.replace(minute=0)
    slot = fetch_one(cur, "SELECT id FROM calendar_slot WHERE start_time = %s ORDER BY id LIMIT 1", (slot_start,))
    if not slot:
        cur.execute("INSERT INTO calendar_slot (start_time, end_time) VALUES (%s, %s) RETURNING id",
                    (slot_start, slot_start + timedelta(hours=1)))
        slot = cur.fetchone()
    pos = fetch_one(cur, "SELECT COALESCE(MAX(position), -1) + 1 AS p FROM calendar_item WHERE calendar_slot_id = %s",
               (slot["id"],))["p"]
    cur.execute("""
        INSERT INTO calendar_item (calendar_slot_id, item_kind, title, position, duration_minutes, start_minute,
                                   start_time, end_time, featured)
        VALUES (%s, 'note', %s, %s, %s, %s, %s, %s, FALSE) RETURNING id
    """, (slot["id"], f"🤖 {title}", pos, minutes, start_dt.minute, start_dt, end_dt))
    item_id = cur.fetchone()["id"]
    action_id = log_brain_action(cur, "create_calendar_event", f"Agent: calendar «{title}» {d.isoformat()} {start}",
                     {"type": "calendar_create", "item_id": item_id,
                      "after": {"title": f"🤖 {title}", "item_kind": "note", "featured": False,
                                "calendar_slot_id": slot["id"], "start_minute": start_dt.minute,
                                "start_time": start_dt.isoformat(), "end_time": end_dt.isoformat(),
                                "duration_minutes": minutes}}, "calendar_item", item_id)
    return {"ok": True, "item_id": item_id, "action_id": action_id, **_conflict_summary(conflicts)}


def _apply_create_recurring_event(cur, title, start_date, start, duration_minutes, frequency, repeat_forever,
                                  interval=1, weekdays=None, end_date=None):
    from routers import calendar, calendar_recurrence

    title = (title or "").strip()
    if not title or len(title) > 120:
        raise ToolError("title must be 1-120 chars")
    try:
        first = calendar_date.fromisoformat(start_date)
        last = calendar_date.fromisoformat(end_date) if end_date else None
    except (TypeError, ValueError):
        raise ToolError("start_date and end_date must be YYYY-MM-DD")
    if first < local_today():
        raise ToolError("start_date cannot be in the past")
    if not isinstance(repeat_forever, bool) or repeat_forever == (last is not None):
        raise ToolError("specify either repeat_forever=true or an end_date")
    if last and last < first:
        raise ToolError("end_date cannot be before start_date")
    match = re.fullmatch(r"(\d{1,2}):(\d{2})", start or "")
    if not match or int(match.group(1)) > 23 or int(match.group(2)) > 59:
        raise ToolError("start must be HH:MM")
    if isinstance(duration_minutes, bool) or not isinstance(duration_minutes, int) or not 1 <= duration_minutes <= 1440:
        raise ToolError("duration_minutes must be a whole number between 1 and 1440")
    if frequency not in ("daily", "weekly", "monthly", "yearly"):
        raise ToolError("frequency must be daily, weekly, monthly or yearly")
    if isinstance(interval, bool) or not isinstance(interval, int) or not 1 <= interval <= 366:
        raise ToolError("interval must be a whole number between 1 and 366")
    if frequency == "weekly":
        if (not isinstance(weekdays, list) or not weekdays or
                any(isinstance(v, bool) or not isinstance(v, int) or v < 0 or v > 6 for v in weekdays)):
            raise ToolError("weekly recurrence requires weekdays, with Monday=0 through Sunday=6")
        weekdays = sorted(set(weekdays))
    elif weekdays:
        raise ToolError("weekdays are only valid for weekly recurrence")
    else:
        weekdays = []

    start_minute = int(match.group(1)) * 60 + int(match.group(2))
    plain = cur.connection.cursor()
    calendar_recurrence.lock(plain)
    cur.execute("""
        INSERT INTO calendar_recurrence
            (title, start_date, end_date, start_minute, duration_minutes, frequency, interval_count, weekdays)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s) RETURNING id
    """, (f"🤖 {title}", first, last, start_minute, duration_minutes, frequency, interval, weekdays))
    recurrence_id = cur.fetchone()["id"]
    check_end = min(first + timedelta(days=13), last) if last else first + timedelta(days=13)
    day = first - timedelta(days=1)
    while day <= check_end + timedelta(days=1):
        calendar._apply_template_if_empty(plain, day)
        day += timedelta(days=1)
    calendar_recurrence.materialize_range(plain, first - timedelta(days=1), check_end + timedelta(days=1))
    cur.execute("""
        SELECT ci.id, ci.start_time, ci.end_time FROM calendar_recurrence_occurrence ro
        JOIN calendar_item ci ON ci.id = ro.item_id
        WHERE ro.recurrence_id = %s AND ro.occurrence_date BETWEEN %s AND %s
        ORDER BY ro.occurrence_date
    """, (recurrence_id, first, check_end))
    occurrences = cur.fetchall()
    conflicts = []
    for occurrence in occurrences:
        for conflict in calendar._find_time_overlaps(plain, occurrence["start_time"], occurrence["end_time"],
                                                     exclude_item_id=occurrence["id"]):
            conflicts.append({"occurrence": occurrence["start_time"].isoformat(), **conflict})
    action_id = log_brain_action(cur, "create_recurring_event",
                                 f"Agent: recurring calendar «{title}» from {first.isoformat()}",
                                 {"type": "calendar_recurrence_create", "recurrence_id": recurrence_id,
                                  "series": {"title": f"🤖 {title}", "start_date": first.isoformat(),
                                             "end_date": last.isoformat() if last else None,
                                             "start_minute": start_minute, "duration_minutes": duration_minutes,
                                             "frequency": frequency, "interval_count": interval,
                                             "weekdays": weekdays, "active": True}},
                                 "calendar_recurrence", recurrence_id)
    return {"ok": True, "action_id": action_id, "recurrence_id": recurrence_id,
            "conflicts_checked_through": check_end.isoformat(),
            "note": "Events can overlap. Conflicts after the checked date have not been assessed.",
            **_conflict_summary(conflicts)}


def _apply_reschedule_calendar_event(cur, item_id, date, start):
    from routers import calendar, calendar_recurrence

    if ctx.get("trigger") != "chat":
        raise ToolError("rescheduling requires an explicit request from the owner in chat")
    d = parse_date(date)
    match = re.fullmatch(r"(\d{1,2}):(\d{2})", start or "")
    if not match or int(match.group(1)) > 23 or int(match.group(2)) > 59:
        raise ToolError("start must be HH:MM")
    plain = cur.connection.cursor()
    calendar_recurrence.lock(plain)
    cur.execute("""
        SELECT ci.id, ci.title, ci.item_kind, ci.featured, ci.calendar_slot_id, ci.start_minute,
               ci.start_time, ci.end_time, ci.duration_minutes, cs.start_time AS slot_start
        FROM calendar_item ci LEFT JOIN calendar_slot cs ON cs.id = ci.calendar_slot_id
        WHERE ci.id = %s FOR UPDATE OF ci
    """, (item_id,))
    item = cur.fetchone()
    if not item:
        raise ToolError("calendar event not found")
    old_start = item["start_time"] or (
        item["slot_start"] + timedelta(minutes=item["start_minute"] or 0) if item["slot_start"] else None)
    if not old_start:
        raise ToolError("the event has no valid start time")
    duration = item["duration_minutes"]
    if duration is None and item["end_time"]:
        duration = int((item["end_time"] - old_start).total_seconds() // 60)
    duration = 60 if duration is None else duration
    if duration <= 0 or duration > 1440:
        raise ToolError("the existing event has an invalid duration")
    new_start = datetime.combine(d, dtime(int(match.group(1)), int(match.group(2))))
    new_end = new_start + timedelta(minutes=duration)
    calendar._ensure_day_slots(plain, d)
    calendar._apply_template_if_empty(plain, d)
    calendar_recurrence.materialize_range(plain, d - timedelta(days=1), new_end.date())
    conflicts = calendar._find_time_overlaps(plain, new_start, new_end, exclude_item_id=item_id)
    slot_start = new_start.replace(minute=0)
    cur.execute("SELECT id FROM calendar_slot WHERE start_time = %s ORDER BY id LIMIT 1", (slot_start,))
    slot = cur.fetchone()
    if not slot:
        cur.execute("INSERT INTO calendar_slot (start_time, end_time) VALUES (%s, %s) RETURNING id",
                    (slot_start, slot_start + timedelta(hours=1)))
        slot = cur.fetchone()
    fields = ("title", "item_kind", "featured", "calendar_slot_id", "start_minute",
              "start_time", "end_time", "duration_minutes")
    before = {key: item[key].isoformat() if isinstance(item[key], datetime) else item[key] for key in fields}
    cur.execute("""
        UPDATE calendar_item SET calendar_slot_id = %s, start_minute = %s,
            start_time = %s, end_time = %s, duration_minutes = %s WHERE id = %s
    """, (slot["id"], new_start.minute, new_start, new_end, duration, item_id))
    after = {**before, "calendar_slot_id": slot["id"], "start_minute": new_start.minute,
             "start_time": new_start.isoformat(), "end_time": new_end.isoformat(), "duration_minutes": duration}
    action_id = log_brain_action(cur, "reschedule_calendar_event", f"Agent: moved calendar «{item['title']}»",
                                 {"type": "calendar_move", "item_id": item_id, "before": before, "after": after},
                                 "calendar_item", item_id)
    return {"ok": True, "action_id": action_id, "item_id": item_id,
            "note": "Only this occurrence was moved; a recurring series was not changed.",
            **_conflict_summary(conflicts)}


def t_create_calendar_event(cur, title, date, start, duration_minutes=60):
    from agent.calendar_changes import execute_action
    return execute_action(cur, "create_calendar_event",
                          {"title": title, "date": date, "start": start, "duration_minutes": duration_minutes})


def t_create_recurring_event(cur, title, start_date, start, duration_minutes, frequency, repeat_forever,
                             interval=1, weekdays=None, end_date=None):
    from agent.calendar_changes import execute_action
    return execute_action(cur, "create_recurring_event",
                          {"title": title, "start_date": start_date, "start": start,
                           "duration_minutes": duration_minutes, "frequency": frequency,
                           "repeat_forever": repeat_forever, "interval": interval,
                           "weekdays": weekdays, "end_date": end_date})


def t_edit_recurring_event(cur, recurrence_id, title=None, start=None, duration_minutes=None, frequency=None,
                           interval=None, weekdays=None, end_date=None, repeat_forever=None, effective_date=None):
    from agent.calendar_changes import execute_action
    return execute_action(cur, "edit_recurring_event",
                          {"recurrence_id": recurrence_id, "title": title, "start": start,
                           "duration_minutes": duration_minutes, "frequency": frequency, "interval": interval,
                           "weekdays": weekdays, "end_date": end_date, "repeat_forever": repeat_forever,
                           "effective_date": effective_date})


def t_reschedule_calendar_event(cur, item_id, date, start):
    from agent.calendar_changes import execute_action
    return execute_action(cur, "reschedule_calendar_event", {"item_id": item_id, "date": date, "start": start})


def t_delete_calendar_event(cur, item_id):
    from agent.calendar_changes import delete_event
    return delete_event(cur, item_id)


def t_stop_recurring_tasks(cur, task_ids):
    from agent.task_changes import stop_recurring_tasks
    return stop_recurring_tasks(cur, task_ids)


def t_delete_matching_calendar_events(cur, query):
    from agent.calendar_changes import delete_matching_events
    return delete_matching_events(cur, query)


def t_stop_weekly_templates(cur, template_ids, exclude_item_ids=None):
    from agent.calendar_changes import stop_templates
    return stop_templates(cur, template_ids, exclude_item_ids)


def t_replace_weekly_templates(cur, template_ids, title, start_date, start, duration_minutes, frequency,
                               repeat_forever, interval=1, weekdays=None, end_date=None, exclude_item_ids=None):
    from agent.calendar_changes import replace_templates
    return replace_templates(cur, template_ids, title, start_date, start, duration_minutes, frequency,
                             repeat_forever, interval, weekdays, end_date, exclude_item_ids)


def t_remember(cur, text):
    text = (text or "").strip()[:500]
    if not text:
        raise ToolError("empty memory")
    if fetch_one(cur, "SELECT COUNT(*) AS n FROM agent_memory")["n"] >= MAX_MEMORY:
        raise ToolError(f"memory is full ({MAX_MEMORY}); forget something first")
    cur.execute("INSERT INTO agent_memory (text) VALUES (%s) RETURNING id", (text,))
    return {"ok": True, "memory_id": cur.fetchone()["id"]}


def t_reply(cur, text):
    text = (text or "").strip()
    if not text:
        raise ToolError("empty message")
    if ctx.get("trigger") != "chat":
        if ctx.get("replies", 0) >= 1:
            raise ToolError("only one unsolicited message per session")
        sent = fetch_one(cur, """SELECT COUNT(*) AS n FROM agent_message WHERE role = 'agent'
                            AND created_at >= %s AND session_id IN (SELECT id FROM agent_session WHERE trigger <> 'chat')""",
                    (local_day_start(),))["n"]
        if sent >= MAX_PROACTIVE_MESSAGES_PER_DAY:
            raise ToolError("daily limit of unsolicited messages reached")
    cur.execute("INSERT INTO agent_message (role, text, status, session_id) VALUES ('agent', %s, 'sent', %s) RETURNING id",
                (text[:4000], ctx.get("session_id")))
    ctx["replies"] = ctx.get("replies", 0) + 1
    return {"ok": True, "message_id": cur.fetchone()["id"]}


def t_forget(cur, memory_id):
    cur.execute("DELETE FROM agent_memory WHERE id = %s", (memory_id,))
    return {"ok": bool(cur.rowcount)}

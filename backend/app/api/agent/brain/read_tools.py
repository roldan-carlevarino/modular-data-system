"""Read-only tools: what the model can look at across the dashboard.
Modules whose tables are missing return {"unavailable": ...} instead of failing the session.
"""
import json
from datetime import datetime, timedelta, timezone

import intel_cards
from agent.brain.tooling import ToolError, clamp_limit, concept_recall, safe_rows
from agent.db import fetch_all, fetch_one
from agent.goals import get_about, goals_with_progress
from agent.text import clip
from agent.writing import concept_path
from routers import intel_review
from routers.tz import local_now, local_today


def t_search_notes(cur, query, limit=10):
    q = f"%{query.strip()}%"
    return fetch_all(cur, """
        SELECT b.id AS block_id, b.concept_id, c.name AS concept, COALESCE(b.name, '') AS title,
               LEFT(REGEXP_REPLACE(b.content, '\\s+', ' ', 'g'), 200) AS snippet
        FROM knowledge_blocks b JOIN knowledge_concepts c ON c.id = b.concept_id
        WHERE b.content ILIKE %s OR b.name ILIKE %s OR c.name ILIKE %s
        ORDER BY (c.name ILIKE %s) DESC, b.id LIMIT %s
    """, (q, q, q, q, max(1, min(int(limit or 10), 25))))


def t_concept_tree(cur):
    return fetch_all(cur, """
        SELECT c.id, c.name, c.parent_concept_id AS parent_id,
               (SELECT COUNT(*) FROM knowledge_blocks b WHERE b.concept_id = c.id) AS blocks
        FROM knowledge_concepts c ORDER BY c.parent_concept_id NULLS FIRST, c.name LIMIT 400
    """)


def t_read_concept(cur, concept_id):
    c = fetch_one(cur, "SELECT id, name, parent_concept_id FROM knowledge_concepts WHERE id = %s", (concept_id,))
    if not c:
        raise ToolError(f"concept {concept_id} not found")
    blocks = fetch_all(cur, """
        SELECT id AS block_id, COALESCE(name, '') AS title, block_type, content
        FROM knowledge_blocks WHERE concept_id = %s ORDER BY position NULLS LAST, id
    """, (concept_id,))
    for b in blocks:
        body = intel_cards.strip_notes(b.pop("content") or "")
        b["chars"] = len(body)
        b["content"] = clip(body, 2500)
    return {
        "id": c["id"], "name": c["name"], "path": concept_path(cur, c["id"]),
        "children": fetch_all(cur, "SELECT id, name FROM knowledge_concepts WHERE parent_concept_id = %s ORDER BY name",
                          (concept_id,)),
        "blocks": blocks, "recall": concept_recall(cur, concept_id),
    }


def t_read_block(cur, block_id):
    b = fetch_one(cur, """SELECT b.id, b.concept_id, b.block_type, b.content FROM knowledge_blocks b WHERE b.id = %s""",
             (block_id,))
    if not b:
        raise ToolError(f"block {block_id} not found")
    last = fetch_one(cur, """SELECT source, created_at FROM knowledge_block_revision WHERE block_id = %s
                        ORDER BY created_at DESC LIMIT 1""", (block_id,))
    cards = fetch_all(cur, """SELECT prompt_md AS question, reps, lapses, status FROM knowledge_card
                          WHERE block_id = %s AND status NOT IN ('retired', 'orphaned') ORDER BY lapses DESC, id LIMIT 12""",
                  (block_id,))
    for c in cards:
        c["question"] = clip(intel_cards.render_cloze(c["question"]), 200)
    return {
        "block_id": b["id"], "concept_id": b["concept_id"], "path": concept_path(cur, b["concept_id"]),
        "type": b["block_type"], "content": clip(b["content"] or "", 8000), "cards": cards,
        "last_edit": {"by": last["source"], "at": last["created_at"]} if last else None,
    }


def t_list_issues(cur, kind=None, limit=20):
    args = [max(1, min(int(limit or 20), 50))]
    where = "status IN ('open', 'queued', 'skipped')"
    if kind:
        where += " AND kind = %s"
        args.insert(0, kind)
    return fetch_all(cur, f"""SELECT id, kind, subject_type, subject_id, data, status FROM agent_finding
                          WHERE {where} ORDER BY severity DESC, last_seen DESC LIMIT %s""", args)


def t_review_stats(cur):
    now = datetime.now(timezone.utc)
    counts = fetch_one(cur, """
        SELECT COUNT(*) FILTER (WHERE status = 'active' AND reps > 0 AND due <= %s) AS due,
               COUNT(*) FILTER (WHERE status = 'active' AND reps = 0) AS new,
               COUNT(*) FILTER (WHERE status = 'leech') AS leeches,
               COUNT(*) FILTER (WHERE status = 'active') AS active
        FROM knowledge_card
    """, (now,))
    ret = fetch_one(cur, """SELECT COUNT(*) FILTER (WHERE state_before = 2) AS n,
                              COUNT(*) FILTER (WHERE state_before = 2 AND rating > 1) AS ok,
                              COUNT(*) FILTER (WHERE reviewed_at > NOW() - INTERVAL '1 day') AS today
                       FROM knowledge_review_log WHERE reviewed_at > NOW() - INTERVAL '30 days'""")
    rows = fetch_all(cur, """
        SELECT k.id, k.state, k.step, k.stability, k.difficulty, k.due, k.last_review, k.reps, b.concept_id, c.name
        FROM knowledge_card k JOIN knowledge_blocks b ON b.id = k.block_id
        JOIN knowledge_concepts c ON c.id = b.concept_id
        WHERE k.status = 'active' AND k.reps > 0
    """)
    sched = intel_review.make_scheduler(0.9, fuzz=False)
    agg = {}
    for r in rows:
        a = agg.setdefault(r["concept_id"], [r["name"], 0.0, 0])
        a[1] += intel_review.retrievability(sched, r, now)
        a[2] += 1
    weakest = sorted(({"concept_id": k, "name": v[0], "recall": round(v[1] / v[2], 2), "cards": v[2]}
                      for k, v in agg.items()), key=lambda x: x["recall"])[:10]
    return {**counts, "reviews_today": ret["today"],
            "retention_30d": round(ret["ok"] / ret["n"], 2) if ret["n"] else None,
            "weakest_concepts": weakest}


def t_schedule(cur, days=3):
    from routers import calendar_recurrence

    days = max(1, min(int(days or 3), 14))
    start = local_now().replace(tzinfo=None)
    calendar_recurrence.materialize_range(cur.connection.cursor(), start.date() - timedelta(days=1),
                                          (start + timedelta(days=days)).date())
    events = fetch_all(cur, """
        SELECT ci.id, ci.title, ci.item_kind, ro.recurrence_id,
               COALESCE(ci.start_time, cs.start_time + make_interval(mins => COALESCE(ci.start_minute, 0))) AS start,
               COALESCE(ci.duration_minutes, 60) AS minutes
        FROM calendar_item ci LEFT JOIN calendar_slot cs ON cs.id = ci.calendar_slot_id
        LEFT JOIN calendar_recurrence_occurrence ro ON ro.item_id = ci.id
        WHERE COALESCE(ci.start_time, cs.start_time) >= %s AND COALESCE(ci.start_time, cs.start_time) < %s
        ORDER BY 5 LIMIT 60
    """, (start - timedelta(hours=2), start + timedelta(days=days)))
    tasks = fetch_all(cur, """
        SELECT t.name, o.completed, o.occurrence, o.date FROM task_occurrences o JOIN task t ON t.id = o.task_id
        WHERE o.date >= %s AND o.date < %s ORDER BY o.date, o.position
    """, (local_today(), local_today() + timedelta(days=days)))
    return {"events": events, "tasks": tasks}


def t_calendar_templates(cur):
    return fetch_all(cur, """
        SELECT id, day_of_week, start_hour, start_minute, duration_minutes, title, item_kind, active
        FROM calendar_weekly_template ORDER BY day_of_week, start_hour, start_minute, id
    """)


def t_recurring_tasks(cur, query=None, offset=0):
    if query is not None and (not isinstance(query, str) or not 1 <= len(query.strip()) <= 100):
        raise ToolError("query must contain 1-100 characters")
    if isinstance(offset, bool) or not isinstance(offset, int) or offset < 0:
        raise ToolError("offset must be a nonnegative integer")
    rows = fetch_all(cur, """
        SELECT t.id, t.name,
               (SELECT jsonb_agg(to_jsonb(s) ORDER BY to_jsonb(s)::text)
                FROM task_schedule s WHERE s.task_id = t.id AND s.active = TRUE) AS schedules,
               (SELECT jsonb_agg(to_jsonb(tp) ORDER BY to_jsonb(tp)::text)
                FROM task_occurrences_template tp WHERE tp.task_id = t.id) AS templates
        FROM task t
        WHERE (%s::text IS NULL OR strpos(lower(t.name), lower(%s)) > 0)
          AND EXISTS (SELECT 1 FROM task_schedule s WHERE s.task_id = t.id AND s.active = TRUE)
        ORDER BY t.id LIMIT 11 OFFSET %s
    """, (query.strip() if query else None, query.strip() if query else None, offset))
    tasks = []
    for row in rows[:10]:
        if len(json.dumps(tasks + [row], ensure_ascii=False)) > 5000:
            if not tasks:
                raise ToolError("task schedule details are too large to inspect safely")
            break
        tasks.append(row)
    return {"tasks": tasks, "next_offset": offset + len(tasks) if len(rows) > len(tasks) else None}


def t_find_calendar_events(cur, query, offset=0):
    from agent.calendar_changes import matching_events

    rows = matching_events(cur, query, local_now().replace(tzinfo=None), offset=offset, limit=51)
    events = []
    for r in rows[:50]:
        title = r["item"]["title"]
        event = {"id": r["item"]["id"], "title": title[:100], "title_truncated": len(title) > 100,
                 "start": r["start"], "minutes": r["item"]["duration_minutes"], "recurrence_id": r["recurrence_id"],
                 "matching_template_ids": r["template_ids"][:10], "matching_template_count": len(r["template_ids"])}
        if len(json.dumps(events + [event], ensure_ascii=False)) > 5000:
            break
        events.append(event)
    return {"events": events, "next_offset": offset + len(events) if len(rows) > len(events) else None,
            "note": "No recorded match does not prove an event was manually created."}


def t_calendar_series(cur, query=None, include_inactive=False, offset=0):
    if query is not None and not isinstance(query, str):
        raise ToolError("query must be text")
    if not isinstance(include_inactive, bool):
        raise ToolError("include_inactive must be a boolean")
    if isinstance(offset, bool) or not isinstance(offset, int) or offset < 0:
        raise ToolError("offset must be a nonnegative integer")
    rows = fetch_all(cur, """
        SELECT r.id, r.title, r.start_date, r.end_date, r.start_minute, r.duration_minutes,
               r.frequency, r.interval_count, r.weekdays, r.active,
               current_rev.effective_date AS current_edit_date, current_rev.data AS current_edit,
               rev.effective_date AS latest_edit_date, rev.data AS latest_edit
        FROM calendar_recurrence r
        LEFT JOIN LATERAL (
            SELECT effective_date, data FROM calendar_recurrence_revision
            WHERE recurrence_id = r.id AND effective_date <= %s
            ORDER BY effective_date DESC, id DESC LIMIT 1
        ) current_rev ON TRUE
        LEFT JOIN LATERAL (
            SELECT effective_date, data FROM calendar_recurrence_revision
            WHERE recurrence_id = r.id ORDER BY effective_date DESC, id DESC LIMIT 1
        ) rev ON TRUE
        WHERE (%s OR r.active) AND (%s::text IS NULL OR r.title ILIKE '%%' || %s || '%%'
                                    OR current_rev.data->>'title' ILIKE '%%' || %s || '%%'
                                    OR rev.data->>'title' ILIKE '%%' || %s || '%%')
        ORDER BY r.id LIMIT 6 OFFSET %s
    """, (local_today(), include_inactive, query, query, query, query, offset))
    return {"series": rows[:5], "next_offset": offset + 5 if len(rows) > 5 else None}


def t_focus_stats(cur, days=7):
    days = max(1, min(int(days or 7), 90))
    return fetch_all(cur, """
        WITH focus AS (
            SELECT f.ref_id AS project_id,
                   SUM(LEAST(EXTRACT(EPOCH FROM (COALESCE(f.finished, NOW()) - f.started)), 7200)) / 3600.0 AS hours
            FROM pomodoro_focus_log f
            WHERE f.ref_type <> 'manual' AND f.ref_id > 0 AND f.started > NOW() - make_interval(days => %s)
            GROUP BY f.ref_id
        )
        SELECT p.id AS project_id, p.name, ROUND(f.hours::numeric, 1) AS hours,
               (SELECT COUNT(DISTINCT b.id) FROM knowledge_blocks b
                LEFT JOIN knowledge_block_projects bp ON bp.block_id = b.id
                LEFT JOIN knowledge_concept_projects cp ON cp.concept_id = b.concept_id
                WHERE bp.project_id = p.id OR cp.project_id = p.id) AS intel_blocks
        FROM focus f JOIN projects p ON p.id = f.project_id ORDER BY f.hours DESC LIMIT 20
    """, (days,))


def t_library(cur, query=None, status=None, limit=10):
    where, args = [], []
    if query:
        where.append("""to_tsvector('simple', coalesce(title,'') || ' ' || coalesce(summary,''))
                        @@ plainto_tsquery('simple', %s)""")
        args.append(query)
    if status:
        where.append("status = %s")
        args.append(status)
    sql = f"""SELECT id, type, title, year, status, LEFT(COALESCE(summary, ''), 200) AS summary, due_date, updated_at,
                     (SELECT COUNT(*) FROM lib_note n WHERE n.item_id = i.id) AS notes,
                     (SELECT COUNT(*) FROM lib_highlight h WHERE h.item_id = i.id) AS highlights
              FROM lib_item i {'WHERE ' + ' AND '.join(where) if where else ''}
              ORDER BY updated_at DESC LIMIT %s"""
    return fetch_all(cur, sql, (*args, clamp_limit(limit, 10, 30)))


def t_read_library_item(cur, item_id):
    item = fetch_one(cur, """SELECT id, type, title, year, status, authors, primary_url, summary, start_date, due_date,
                               added_at, updated_at FROM lib_item WHERE id = %s""", (item_id,))
    if not item:
        raise ToolError("library item not found")
    item["summary"] = clip(item["summary"], 2000)
    item["notes"] = [clip(r["body_md"], 1500) for r in fetch_all(cur, """
        SELECT body_md FROM lib_note WHERE item_id = %s ORDER BY updated_at DESC LIMIT 10""", (item_id,))]
    item["highlights"] = fetch_all(cur, """SELECT locator, LEFT(quote, 400) AS quote, comment FROM lib_highlight
                                       WHERE item_id = %s ORDER BY created_at LIMIT 30""", (item_id,))
    item["tags"] = [r["tag"] for r in fetch_all(cur, "SELECT tag FROM lib_tag WHERE item_id = %s", (item_id,))]
    return item


def t_search_sources(cur, query, limit=6):
    rows = fetch_all(cur, """
        SELECT c.document_id, d.title, c.ord, c.text,
               ts_rank(to_tsvector('english', c.text), plainto_tsquery('english', %s)) AS rank
        FROM kn_chunk c JOIN kn_document d ON d.id = c.document_id
        WHERE to_tsvector('english', c.text) @@ plainto_tsquery('english', %s)
        ORDER BY rank DESC LIMIT %s""", (query, query, clamp_limit(limit, 6, 12)))
    return [{"document_id": r["document_id"], "title": r["title"], "chunk": r["ord"],
             "text": clip(r["text"], 700)} for r in rows]


def t_health(cur, days=7):
    days = clamp_limit(days, 7, 30)
    since = local_today() - timedelta(days=days)
    return {
        "gym_sessions": safe_rows(cur, """
            SELECT s.date, r.routine, s.duration_minutes, s.feeling, LEFT(COALESCE(s.notes, ''), 120) AS notes
            FROM gym_log_session s LEFT JOIN gym_routine r ON r.id = s.routine_id
            WHERE s.date >= %s ORDER BY s.date DESC""", (since,)),
        "water_ml": safe_rows(cur, "SELECT date, water FROM water_day WHERE date >= %s ORDER BY date DESC", (since,)),
        "weight_kg": safe_rows(cur, """SELECT DISTINCT ON (date) date, weight FROM weight_log
                                        WHERE date >= %s ORDER BY date DESC, created_at DESC""",
                                (local_today() - timedelta(days=max(days, 30)),)),
        "sleep_stress_journal": safe_rows(cur, """
            SELECT date, sleep_hours, stress, LEFT(COALESCE(journal_note, ''), 200) AS journal
            FROM mental_log WHERE date >= %s ORDER BY date DESC""", (since,)),
        "menu_today": [r["name"] for r in safe_rows(cur, """
            SELECT name FROM calories_menu WHERE weekday = %s ORDER BY occurrence""",
            (local_today().weekday(),)) if "name" in r],
    }


def t_math_stats(cur):
    return {
        "sessions": safe_rows(cur, """SELECT started_at, duration_s, correct, wrong, score_per_min
                                       FROM math_session ORDER BY started_at DESC LIMIT 10"""),
        "weak_pairs": safe_rows(cur, """
            SELECT op, a_value, b_value, COUNT(*) AS attempts,
                   ROUND(AVG(CASE WHEN is_correct THEN 0 ELSE 1 END)::numeric, 2) AS error_rate,
                   ROUND(AVG(latency_ms)) AS avg_ms
            FROM math_attempt WHERE ts > NOW() - INTERVAL '60 days'
            GROUP BY op, a_value, b_value HAVING COUNT(*) >= 3
            ORDER BY error_rate DESC, avg_ms DESC LIMIT 10"""),
    }


def t_careers(cur):
    return {
        "applications": safe_rows(cur, """
            SELECT a.id, a.company, a.role, a.type, a.status, a.deadline, a.applied_at,
                   (SELECT MAX(occurred_at) FROM career_event e WHERE e.application_id = a.id) AS last_event
            FROM career_application a
            WHERE a.status NOT IN ('rejected', 'withdrawn', 'archived', 'closed', 'declined')
            ORDER BY a.deadline NULLS LAST, a.updated_at DESC LIMIT 20"""),
        "top_opportunities": safe_rows(cur, """
            SELECT id, title, company, location, fit_score, LEFT(COALESCE(fit_reason, ''), 200) AS fit_reason,
                   LEFT(COALESCE(gaps, ''), 200) AS gaps, url
            FROM career_opportunity
            WHERE score_status = 'scored' AND promoted_application_id IS NULL AND fit_score IS NOT NULL
            ORDER BY fit_score DESC, created_at DESC LIMIT 8"""),
        "profile": safe_rows(cur, "SELECT headline, skills, interests FROM career_profile WHERE id = 1"),
    }


def t_projects(cur):
    return safe_rows(cur, """
        SELECT p.id, p.name, p.type, p.path, LEFT(COALESCE(p.description, ''), 160) AS description,
               (SELECT ROUND(SUM(EXTRACT(EPOCH FROM (COALESCE(f.finished, f.started) - f.started)) / 3600)::numeric, 1)
                FROM pomodoro_focus_log f
                WHERE f.ref_type <> 'manual' AND f.ref_id = p.id AND f.started > NOW() - INTERVAL '14 days') AS focus_hours_14d,
               (SELECT COUNT(*) FROM knowledge_concept_projects kp WHERE kp.project_id = p.id) AS linked_concepts
        FROM projects_path p WHERE p.status = 'active' ORDER BY focus_hours_14d DESC NULLS LAST, p.path LIMIT 30""")


def t_news(cur, category=None, limit=8):
    limit = clamp_limit(limit, 8, 20)
    if category:
        return safe_rows(cur, """SELECT title, link, top_category, created_at FROM rss_articles
                                  WHERE top_category = %s ORDER BY category_rank LIMIT %s""", (category, limit))
    return safe_rows(cur, """SELECT title, link, top_category, created_at FROM rss_articles
                              WHERE global_rank IS NOT NULL ORDER BY global_rank LIMIT %s""", (limit,))


def t_welfare_today(cur):
    from routers import welfare
    plain = cur.connection.cursor()
    return welfare._calc_daily_index(plain, local_today())


def t_goals(cur):
    return {"about_owner": get_about(cur)["about"] or None,
            "goals": goals_with_progress(cur, include_inactive=True, snapshots=True)}

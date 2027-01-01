"""Who the owner is and what he wants: profile + goals the agent works towards.

- agent_profile: free text "about me" (one row).
- agent_goal: structured goals (area, priority, target date, optional metric) linked to Intel
  concepts, projects and job applications; progress is measured from dashboard data.
- The owner edits both from the Agent tab; the agent only proposes changes (agent_proposal kinds
  profile_update / goal_create / goal_update), applied when the owner accepts them.
- Weekly review: once a week the agent writes a per-goal review (agent_message kind
  'weekly_review'); a progress snapshot is stored so the next review can compare.
"""
import json
from datetime import date, datetime, timedelta, timezone

import psycopg2

from agent.config import MAX_ABOUT_CHARS, MAX_ACTIVE_GOALS, MAX_PENDING_PROPOSALS, WEEKLY_REVIEW_DAY, WEEKLY_REVIEW_HOUR
from agent.errors import Conflict, Invalid, NotFound
from routers.tz import local_now, local_today

AREAS = ("study", "career", "health", "project", "personal")
STATUSES = ("active", "done", "archived")


# metric type -> (label, unit, how it is measured)
METRICS = {
    "recall": ("Average recall of the linked concepts", "%", "FSRS retrievability of their review cards"),
    "focus_hours_per_week": ("Focus hours per week on the linked projects", "h", "pomodoro focus, last 7 days"),
    "gym_sessions_per_week": ("Gym sessions per week", "sessions", "gym log, last 7 days"),
    "sleep_hours_avg": ("Average sleep", "h", "sleep journal, last 7 days"),
    "math_score_per_min": ("Mental-math score per minute", "/min", "average of the last 5 sessions"),
    "applications_sent": ("Job applications sent since the goal was created", "applications", "careers tracker"),
    "weight_kg": ("Body weight", "kg", "latest weight log; progress towards the target from the first weight"),
}


GOAL_FIELDS = ("title", "description", "area", "priority", "target_date", "status", "metric",
               "concept_ids", "project_ids", "application_ids")


def clean_ids(value, name):
    if value is None:
        return []
    if not isinstance(value, list) or not all(isinstance(v, int) and not isinstance(v, bool) for v in value):
        raise ValueError(f"{name} must be a list of ids")
    return sorted(set(value))[:30]


def clean_goal(payload, partial=False):
    """Validate goal fields. Raises ValueError with a readable message."""
    out = {}
    if not partial or "title" in payload:
        title = str(payload.get("title") or "").strip()
        if not title or len(title) > 160:
            raise ValueError("title must be 1-160 characters")
        out["title"] = title
    if "description" in payload:
        out["description"] = str(payload.get("description") or "").strip()[:2000]
    if "area" in payload or not partial:
        area = payload.get("area") or "personal"
        if area not in AREAS:
            raise ValueError(f"area must be one of {', '.join(AREAS)}")
        out["area"] = area
    if "priority" in payload or not partial:
        try:
            priority = int(payload.get("priority") or 2)
        except (TypeError, ValueError):
            raise ValueError("priority must be 1, 2 or 3")
        if priority not in (1, 2, 3):
            raise ValueError("priority must be 1 (high), 2 or 3 (low)")
        out["priority"] = priority
    if "target_date" in payload:
        value = payload.get("target_date")
        if value in (None, ""):
            out["target_date"] = None
        else:
            try:
                out["target_date"] = date.fromisoformat(str(value)[:10])
            except ValueError:
                raise ValueError("target_date must be YYYY-MM-DD")
    if "status" in payload:
        if payload["status"] not in STATUSES:
            raise ValueError(f"status must be one of {', '.join(STATUSES)}")
        out["status"] = payload["status"]
    if "metric" in payload:
        m = payload.get("metric")
        if m in (None, {}, ""):
            out["metric"] = None
        else:
            if not isinstance(m, dict) or m.get("type") not in METRICS:
                raise ValueError(f"metric.type must be one of {', '.join(METRICS)}")
            try:
                target = float(m.get("target"))
            except (TypeError, ValueError):
                raise ValueError("metric.target must be a number")
            if m["type"] == "recall" and target > 1:
                target = target / 100.0  # accept 85 as 85 %
            out["metric"] = {"type": m["type"], "target": target}
    for key in ("concept_ids", "project_ids", "application_ids"):
        if key in payload:
            out[key] = clean_ids(payload.get(key), key)
    return out


def goal_row(cur, goal_id):
    cur.execute(f"SELECT id, {', '.join(GOAL_FIELDS)}, created_by, created_at, updated_at FROM agent_goal WHERE id = %s",
                (goal_id,))
    return cur.fetchone()


def insert_goal(cur, fields, created_by="owner"):
    cur.execute("SELECT COUNT(*) AS n FROM agent_goal WHERE status = 'active'")
    if cur.fetchone()["n"] >= MAX_ACTIVE_GOALS:
        raise Conflict(f"At most {MAX_ACTIVE_GOALS} active goals; finish or archive one first")
    cols = [k for k in GOAL_FIELDS if k in fields]
    vals = [json.dumps(fields[k]) if k == "metric" and fields[k] is not None else fields[k] for k in cols]
    cur.execute(f"""INSERT INTO agent_goal ({', '.join(cols)}, created_by)
                    VALUES ({', '.join(['%s'] * len(cols))}, %s) RETURNING id""", (*vals, created_by))
    return cur.fetchone()["id"]


def update_goal(cur, goal_id, fields):
    if not fields:
        return
    sets = [f"{k} = %s" for k in fields]
    vals = [json.dumps(v) if k == "metric" and v is not None else v for k, v in fields.items()]
    cur.execute(f"UPDATE agent_goal SET {', '.join(sets)}, updated_at = NOW() WHERE id = %s", (*vals, goal_id))
    if not cur.rowcount:
        raise NotFound("Goal not found")


def safe_query(cur, sql, args=(), one=False):
    cur.execute("SAVEPOINT goal_read")
    try:
        cur.execute(sql, args)
        res = cur.fetchone() if one else cur.fetchall()
        cur.execute("RELEASE SAVEPOINT goal_read")
        return res
    except psycopg2.Error:
        cur.execute("ROLLBACK TO SAVEPOINT goal_read")
        return None


def to_num(v):
    return None if v is None else round(float(v), 2)


def concept_progress(cur, concept_ids):
    if not concept_ids:
        return None
    from routers import intel_review
    ids = safe_query(cur, """
        WITH RECURSIVE d AS (SELECT id FROM knowledge_concepts WHERE id = ANY(%s)
            UNION SELECT k.id FROM knowledge_concepts k JOIN d ON k.parent_concept_id = d.id)
        SELECT id FROM d""", (list(concept_ids),)) or []
    ids = [r["id"] for r in ids]
    cards = safe_query(cur, """
        SELECT k.id, k.state, k.step, k.stability, k.difficulty, k.due, k.last_review, k.reps
        FROM knowledge_card k JOIN knowledge_blocks b ON b.id = k.block_id
        WHERE b.concept_id = ANY(%s) AND k.status = 'active'""", (ids,)) or []
    reviewed = [c for c in cards if c["reps"]]
    now = datetime.now(timezone.utc)
    recall = None
    if reviewed:
        sched = intel_review.make_scheduler(0.9, fuzz=False)
        recall = round(sum(intel_review.retrievability(sched, c, now) for c in reviewed) / len(reviewed), 2)
    blocks = safe_query(cur, "SELECT COUNT(*) AS n FROM knowledge_blocks WHERE concept_id = ANY(%s)", (ids,), one=True)
    issues = safe_query(cur, """SELECT COUNT(*) AS n FROM agent_finding
                           WHERE status IN ('open', 'queued', 'skipped')
                             AND ((subject_type = 'concept' AND subject_id = ANY(%s))
                               OR (subject_type = 'block' AND subject_id IN
                                   (SELECT id FROM knowledge_blocks WHERE concept_id = ANY(%s))))""",
                   (ids, ids), one=True)
    return {"concepts": len(ids), "blocks": blocks["n"] if blocks else None, "cards": len(cards),
            "cards_never_reviewed": len(cards) - len(reviewed),
            "cards_due": sum(1 for c in cards if c["due"] and c["due"] <= now),
            "recall": recall, "open_issues": issues["n"] if issues else None}


def focus_hours(cur, project_ids, days):
    if not project_ids:
        return None
    r = safe_query(cur, """
        SELECT SUM(LEAST(EXTRACT(EPOCH FROM (COALESCE(finished, NOW()) - started)), 7200)) / 3600.0 AS h
        FROM pomodoro_focus_log
        WHERE ref_type <> 'manual' AND ref_id = ANY(%s) AND started > NOW() - make_interval(days => %s)""",
              (list(project_ids), days), one=True)
    return to_num(r["h"] or 0) if r else None


def metric_current(cur, goal, concepts):
    m = goal["metric"]
    t, since7 = m["type"], local_today() - timedelta(days=7)
    if t == "recall":
        return concepts["recall"] if concepts else None
    if t == "focus_hours_per_week":
        return focus_hours(cur, goal["project_ids"], 7)
    if t == "gym_sessions_per_week":
        r = safe_query(cur, "SELECT COUNT(*) AS n FROM gym_log_session WHERE date > %s", (since7,), one=True)
        return r["n"] if r else None
    if t == "sleep_hours_avg":
        r = safe_query(cur, "SELECT AVG(sleep_hours) AS v FROM mental_log WHERE date > %s", (since7,), one=True)
        return to_num(r["v"]) if r else None
    if t == "math_score_per_min":
        r = safe_query(cur, """SELECT AVG(score_per_min) AS v FROM
                          (SELECT score_per_min FROM math_session ORDER BY started_at DESC LIMIT 5) x""", one=True)
        return to_num(r["v"]) if r else None
    if t == "applications_sent":
        r = safe_query(cur, "SELECT COUNT(*) AS n FROM career_application WHERE applied_at >= %s",
                  (goal["created_at"].date(),), one=True)
        return r["n"] if r else None
    if t == "weight_kg":
        r = safe_query(cur, "SELECT weight FROM weight_log ORDER BY date DESC, created_at DESC LIMIT 1", one=True)
        return to_num(r["weight"]) if r else None
    return None


def metric_ratio(cur, goal, current):
    m = goal["metric"]
    target = m["target"]
    if current is None or not target:
        return None
    if m["type"] == "weight_kg":
        first = safe_query(cur, "SELECT weight FROM weight_log WHERE date >= %s ORDER BY date, created_at LIMIT 1",
                      (goal["created_at"].date(),), one=True)
        start = float(first["weight"]) if first else current
        if start == target:
            return 1.0
        return round(max(0.0, min(1.0, (start - current) / (start - target))), 2)
    return round(max(0.0, min(1.0, current / target)), 2)


def goal_progress(cur, goal):
    """Measured progress of one goal from dashboard data (missing modules -> None)."""
    today = local_today()
    out = {"days_left": (goal["target_date"] - today).days if goal["target_date"] else None}
    concepts = concept_progress(cur, goal["concept_ids"])
    if concepts:
        out["intel"] = concepts
    if goal["project_ids"]:
        names = safe_query(cur, "SELECT id, name FROM projects WHERE id = ANY(%s)", (list(goal["project_ids"]),)) or []
        out["projects"] = [r["name"] for r in names]
        out["focus_hours_7d"] = focus_hours(cur, goal["project_ids"], 7)
        out["focus_hours_30d"] = focus_hours(cur, goal["project_ids"], 30)
    if goal["application_ids"]:
        out["applications"] = safe_query(cur, """
            SELECT id, company, role, status, deadline FROM career_application WHERE id = ANY(%s)
            ORDER BY deadline NULLS LAST""", (list(goal["application_ids"]),)) or []
    if goal["metric"]:
        current = metric_current(cur, goal, concepts)
        out["metric"] = {**goal["metric"], "label": METRICS[goal["metric"]["type"]][0],
                         "unit": METRICS[goal["metric"]["type"]][1], "current": current,
                         "progress": metric_ratio(cur, goal, current)}
    # A simple, explainable signal; the model judges the rest.
    risks = []
    dl = out["days_left"]
    if dl is not None and dl < 0 and goal["status"] == "active":
        risks.append("target date passed")
    p = (out.get("metric") or {}).get("progress")
    if p is not None and dl is not None and 0 <= dl <= 21 and p < 0.7:
        risks.append(f"{int(p * 100)} % of the metric target with {dl} days left")
    if concepts and concepts["recall"] is not None and concepts["recall"] < 0.7:
        risks.append(f"recall of its concepts is {int(concepts['recall'] * 100)} %")
    if concepts and concepts["cards_due"] >= 20:
        risks.append(f"{concepts['cards_due']} cards due")
    if goal["project_ids"] and out.get("focus_hours_30d") == 0:
        risks.append("no focus time on its projects in 30 days")
    out["risks"] = risks
    return out


def serialize(v):
    if isinstance(v, (date, datetime)):
        return v.isoformat()
    return v


def goals_with_progress(cur, include_inactive=False, snapshots=False):
    cur.execute(f"""SELECT id, {', '.join(GOAL_FIELDS)}, created_by, created_at, updated_at FROM agent_goal
                    {'' if include_inactive else "WHERE status = 'active'"}
                    ORDER BY status = 'active' DESC, priority, target_date NULLS LAST, id""")
    goals = cur.fetchall()
    out = []
    for g in goals:
        item = {k: serialize(v) for k, v in g.items()}
        if g["status"] == "active":
            item["progress"] = goal_progress(cur, g)
            if snapshots:
                last = safe_query(cur, """SELECT progress, taken_at FROM agent_goal_snapshot WHERE goal_id = %s
                                      ORDER BY taken_at DESC LIMIT 1""", (g["id"],), one=True)
                item["last_weekly_snapshot"] = ({"taken_at": last["taken_at"].isoformat(), **last["progress"]}
                                                if last else None)
        out.append(item)
    return out


def get_about(cur):
    cur.execute("SELECT about, updated_at FROM agent_profile WHERE id = 1")
    row = cur.fetchone()
    return row or {"about": "", "updated_at": None}


def situation_block(cur):
    """What the model sees about the owner at the start of every session."""
    about = get_about(cur)["about"].strip()
    goals = goals_with_progress(cur, snapshots=True)
    compact = []
    for g in goals:
        item = {k: g[k] for k in ("id", "title", "area", "priority", "target_date", "description") if g.get(k)}
        item["progress"] = g["progress"]
        if g.get("last_weekly_snapshot"):
            item["last_weekly_snapshot"] = g["last_weekly_snapshot"]
        compact.append(item)
    out = {"about_owner": about or None, "goals": compact}
    if not about and not goals:
        out["profile_missing"] = (
            "You don't know the owner yet. The next time he writes to you, interview him briefly (a few "
            "questions at a time, in Spanish): who he is and what he does, what he studies, his goals for the "
            "coming weeks/months with deadlines, how he likes to work. Then create proposals with "
            "propose_profile and propose_goal (linking concepts/projects/applications) and tell him to "
            "review them in Home > Agent.")
    return out


def weekly_review_due(cur, now=None):
    now_local = local_now() if now is None else now.astimezone(local_now().tzinfo)
    if now_local.weekday() != WEEKLY_REVIEW_DAY or now_local.hour < WEEKLY_REVIEW_HOUR:
        return False
    cur.execute("SELECT EXISTS (SELECT 1 FROM agent_goal WHERE status = 'active') AS any")
    if not cur.fetchone()["any"]:
        return False
    cur.execute("""SELECT
        EXISTS (SELECT 1 FROM agent_message WHERE kind = 'weekly_review' AND created_at > NOW() - INTERVAL '6 days') AS done,
        EXISTS (SELECT 1 FROM agent_session WHERE trigger = 'weekly' AND started_at > NOW() - INTERVAL '20 hours') AS tried""")
    r = cur.fetchone()
    return not r["done"] and not r["tried"]


def save_weekly_review(cur, text, session_id=None):
    cur.execute("""SELECT 1 FROM agent_message WHERE kind = 'weekly_review'
                   AND created_at > NOW() - INTERVAL '6 days'""")
    if cur.fetchone():
        raise Conflict("A weekly review was already written in the last 6 days")
    cur.execute("""INSERT INTO agent_message (role, text, status, session_id, kind)
                   VALUES ('agent', %s, 'sent', %s, 'weekly_review') RETURNING id""", (text[:6000], session_id))
    message_id = cur.fetchone()["id"]
    for g in goals_with_progress(cur):
        cur.execute("INSERT INTO agent_goal_snapshot (goal_id, progress) VALUES (%s, %s)",
                    (g["id"], json.dumps(g["progress"], default=serialize)))
    return message_id


def ensure_proposal_capacity(cur):
    cur.execute("SELECT COUNT(*) AS n FROM agent_proposal WHERE status = 'pending'")
    if cur.fetchone()["n"] >= MAX_PENDING_PROPOSALS:
        raise Conflict(f"{MAX_PENDING_PROPOSALS} proposals are already waiting for the owner")


def propose_profile(cur, about, summary, source="brain", model=None):
    about = (about or "").strip()
    if not about or len(about) > MAX_ABOUT_CHARS:
        raise ValueError(f"about must be 1-{MAX_ABOUT_CHARS} characters")
    if about == get_about(cur)["about"].strip():
        return None
    ensure_proposal_capacity(cur)
    cur.execute("UPDATE agent_proposal SET status = 'superseded', resolved_at = NOW() "
                "WHERE kind = 'profile_update' AND status = 'pending'")
    cur.execute("""INSERT INTO agent_proposal (kind, tool, data, summary, source, model)
                   VALUES ('profile_update', 'propose_profile', %s, %s, %s, %s) RETURNING id""",
                (json.dumps({"about": about}), summary[:300], source, model))
    return cur.fetchone()["id"]


def check_links(cur, fields):
    for key, table in (("concept_ids", "knowledge_concepts"), ("project_ids", "projects"),
                       ("application_ids", "career_application")):
        ids = fields.get(key)
        if ids:
            found = safe_query(cur, f"SELECT id FROM {table} WHERE id = ANY(%s)", (ids,))
            missing = set(ids) - {r["id"] for r in (found or [])}
            if missing:
                raise ValueError(f"{key}: unknown id(s) {sorted(missing)}")


def propose_goal(cur, fields, summary, goal_id=None, source="brain", model=None):
    """New goal (goal_id None) or changes to an existing one."""
    if goal_id is None:
        fields = clean_goal(fields)
        kind, tool = "goal_create", "propose_goal"
    else:
        if not goal_row(cur, goal_id):
            raise NotFound("Goal not found")
        fields = clean_goal(fields, partial=True)
        if not fields:
            raise ValueError("nothing to change")
        kind, tool = "goal_update", "propose_goal_update"
    check_links(cur, fields)
    ensure_proposal_capacity(cur)
    if goal_id is not None:
        cur.execute("""UPDATE agent_proposal SET status = 'superseded', resolved_at = NOW()
                       WHERE kind = 'goal_update' AND status = 'pending' AND (data->>'goal_id')::int = %s""",
                    (goal_id,))
    data = {"fields": {k: serialize(v) for k, v in fields.items()}, "goal_id": goal_id}
    cur.execute("""INSERT INTO agent_proposal (kind, tool, data, summary, source, model)
                   VALUES (%s, %s, %s, %s, %s, %s) RETURNING id""",
                (kind, tool, json.dumps(data), summary[:300], source, model))
    return cur.fetchone()["id"]


def link_labels(cur, table, ids):
    if not ids:
        return []
    col = "company || ' — ' || role" if table == "career_application" else "name"
    rows = safe_query(cur, f"SELECT id, {col} AS label FROM {table} WHERE id = ANY(%s)", (list(ids),)) or []
    labels = {r["id"]: r["label"] for r in rows}
    return [labels.get(i, f"#{i}") for i in ids]


def goal_text(cur, g):
    """Readable text of a goal (for proposal diffs)."""
    if not g:
        return ""
    lines = [f"Title: {g.get('title', '')}",
             f"Area: {g.get('area', 'personal')} · Priority: {g.get('priority', 2)}"
             + (f" · Target date: {g['target_date']}" if g.get("target_date") else "")
             + (f" · Status: {g['status']}" if g.get("status") and g.get("status") != "active" else "")]
    m = g.get("metric")
    if m:
        target = f"{round(m['target'] * 100)} %" if m["type"] == "recall" else f"{m['target']:g} {METRICS[m['type']][1]}"
        lines.append(f"Metric: {METRICS[m['type']][0]} → {target}")
    for key, table, label in (("concept_ids", "knowledge_concepts", "Concepts"), ("project_ids", "projects", "Projects"),
                              ("application_ids", "career_application", "Applications")):
        if g.get(key):
            lines.append(f"{label}: " + ", ".join(link_labels(cur, table, g[key])))
    if g.get("description"):
        lines += ["", g["description"]]
    return "\n".join(lines)


def proposal_view(cur, p):
    """title/before/after for the owner's review modal."""
    data = p["data"] or {}
    if p["kind"] == "profile_update":
        return {"title": "About you", "before": get_about(cur)["about"], "after": data.get("about", "")}
    fields = data.get("fields") or {}
    if p["kind"] == "goal_create":
        return {"title": f"New goal: {fields.get('title', '')}", "before": "", "after": goal_text(cur, fields)}
    current = goal_row(cur, data.get("goal_id"))
    if not current:
        return {"title": "Goal (deleted)", "before": "", "after": ""}
    before = {k: serialize(v) for k, v in current.items()}
    return {"title": f"Goal: {current['title']}", "before": goal_text(cur, before),
            "after": goal_text(cur, {**before, **fields})}


def accept(cur, p):
    """Apply an accepted profile/goal proposal. Returns (summary, undo)."""
    data = p["data"] or {}
    if p["kind"] == "profile_update":
        before = get_about(cur)["about"]
        cur.execute("UPDATE agent_profile SET about = %s, updated_at = NOW() WHERE id = 1", (data["about"],))
        return {"type": "profile_update", "before": before}
    fields = clean_goal(data.get("fields") or {}, partial=p["kind"] == "goal_update")
    if p["kind"] == "goal_create":
        goal_id = insert_goal(cur, fields, created_by="agent")
        return {"type": "goal_create", "goal_id": goal_id}
    current = goal_row(cur, data.get("goal_id"))
    if not current:
        raise NotFound("The goal no longer exists")
    before = {k: serialize(current[k]) for k in fields}
    update_goal(cur, current["id"], fields)
    return {"type": "goal_update", "goal_id": current["id"], "before": before}


def undo(cur, u):
    if u["type"] == "profile_update":
        cur.execute("UPDATE agent_profile SET about = %s, updated_at = NOW() WHERE id = 1", (u["before"],))
    elif u["type"] == "goal_create":
        cur.execute("DELETE FROM agent_goal WHERE id = %s", (u["goal_id"],))
    elif u["type"] == "goal_update":
        update_goal(cur, u["goal_id"], clean_goal(u["before"], partial=True))


def link_options(cur):
    concepts = safe_query(cur, """
        WITH RECURSIVE t AS (
            SELECT id, name::text AS path FROM knowledge_concepts WHERE parent_concept_id IS NULL
            UNION ALL SELECT k.id, t.path || ' › ' || k.name FROM knowledge_concepts k JOIN t ON k.parent_concept_id = t.id)
        SELECT id, path AS label FROM t ORDER BY path LIMIT 1000""") or []
    projects = safe_query(cur, "SELECT id, name AS label FROM projects WHERE status = 'active' ORDER BY name") or []
    apps = safe_query(cur, """SELECT id, company || ' — ' || role AS label FROM career_application
                         ORDER BY updated_at DESC LIMIT 200""") or []
    return {"concepts": concepts, "projects": projects, "applications": apps}


def profile_view(cur):
    about = get_about(cur)
    goals = goals_with_progress(cur, include_inactive=True)
    cur.execute("""SELECT id, text, created_at FROM agent_message WHERE kind = 'weekly_review'
                   ORDER BY id DESC LIMIT 1""")
    review = cur.fetchone()
    return {
        "about": about["about"],
        "updated_at": serialize(about["updated_at"]),
        "goals": goals,
        "interview_needed": not about["about"].strip() and not goals,
        "areas": list(AREAS),
        "metrics": [{"type": k, "label": v[0], "unit": v[1], "source": v[2]} for k, v in METRICS.items()],
        "options": link_options(cur),
        "last_weekly_review": ({**review, "created_at": review["created_at"].isoformat()} if review else None),
        "weekly_review": {"weekday": WEEKLY_REVIEW_DAY, "hour": WEEKLY_REVIEW_HOUR},
    }


def set_about(cur, about):
    """Owner edit of the 'about me' text; pending profile proposals become stale."""
    if len(about) > MAX_ABOUT_CHARS:
        raise Invalid(f"At most {MAX_ABOUT_CHARS} characters")
    cur.execute("UPDATE agent_profile SET about = %s, updated_at = NOW() WHERE id = 1", (about,))
    cur.execute("UPDATE agent_proposal SET status = 'stale', resolved_at = NOW() "
                "WHERE kind = 'profile_update' AND status = 'pending'")


def owner_update_goal(cur, goal_id, payload):
    """Owner edit of a goal; pending agent proposals for it become stale."""
    fields = clean_goal(payload, partial=True)
    check_links(cur, fields)
    if fields.get("status") == "active":
        row = goal_row(cur, goal_id)
        if row and row["status"] != "active":
            cur.execute("SELECT COUNT(*) AS n FROM agent_goal WHERE status = 'active'")
            if cur.fetchone()["n"] >= MAX_ACTIVE_GOALS:
                raise Conflict(f"At most {MAX_ACTIVE_GOALS} active goals")
    update_goal(cur, goal_id, fields)
    cur.execute("""UPDATE agent_proposal SET status = 'stale', resolved_at = NOW()
                   WHERE kind = 'goal_update' AND status = 'pending' AND (data->>'goal_id')::int = %s""", (goal_id,))

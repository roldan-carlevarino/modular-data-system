"""Read models for the dashboard: overview, activity, sessions, usage and the watch."""
import re
import unicodedata
from datetime import timedelta

from agent import goals
from agent.actions import local_day_start, paused_kinds
from agent.brain import llm
from agent.config import DAILY_BUDGET_USD, LLM_MODEL, brain_enabled
from agent.db import fetch_all, fetch_one, savepoint
from agent.detectors import KIND_LABELS
from agent.proposals import pending_proposal_count
from routers.tz import LOCAL_TZ_NAME, local_today


def subject_label(cur, stype, sid):
    """(title, concept_id) of what an action/reminder is about, for links in the UI."""
    if stype == "block":
        cur.execute("""SELECT COALESCE(b.name, c.name) AS t, b.concept_id FROM knowledge_blocks b
                       JOIN knowledge_concepts c ON c.id = b.concept_id WHERE b.id = %s""", (sid,))
    elif stype == "concept":
        cur.execute("SELECT name AS t, id AS concept_id FROM knowledge_concepts WHERE id = %s", (sid,))
    elif stype == "project":
        cur.execute("SELECT name AS t, NULL::int AS concept_id FROM projects WHERE id = %s", (sid,))
    elif stype == "goal":
        cur.execute("SELECT title AS t, NULL::int AS concept_id FROM agent_goal WHERE id = %s", (sid,))
    else:
        return None, None
    r = cur.fetchone()
    return (r["t"], r["concept_id"]) if r else (None, None)


def _optional(cur, fn, default):
    """Reads from tables that may not exist yet (fresh installs, tests)."""
    result = default
    with savepoint(cur, "optional_read", swallow=True):
        result = fn()
    return result


def status(cur):
    worker = _optional(cur, lambda: fetch_one(cur, """SELECT EXISTS (SELECT 1 FROM knowledge_worker_heartbeat
                                                      WHERE last_seen > NOW() - INTERVAL '10 minutes') AS online"""),
                       {"online": False})
    running = _optional(cur, lambda: fetch_one(cur, """SELECT id, trigger, started_at FROM agent_session
                                                       WHERE status = 'running' ORDER BY id DESC LIMIT 1"""), None)
    spent = _optional(cur, lambda: llm.spent_today(cur), 0.0)
    return {
        "mode": "brain" if brain_enabled() else "rules",
        "model": LLM_MODEL,
        "worker_online": worker["online"],
        "running_session": running,
        "paused": [{"kind": k, "label": KIND_LABELS.get(k, k.replace("_", " "))} for k in sorted(paused_kinds(cur))],
        "budget": {"spent_today": round(spent, 4), "limit": DAILY_BUDGET_USD,
                   "exhausted": spent >= DAILY_BUDGET_USD},
        "timezone": LOCAL_TZ_NAME,
    }


def list_reminders(cur, status="open", limit=20):
    rows = fetch_all(cur, """SELECT id, text, status, subject_type, subject_id, created_at, resolved_at
                             FROM agent_reminder WHERE status = %s
                             ORDER BY COALESCE(resolved_at, created_at) DESC LIMIT %s""",
                     (status, max(1, min(limit, 100))))
    for r in rows:
        r["subject_title"], r["concept_id"] = subject_label(cur, r["subject_type"], r["subject_id"])
    return rows


def list_actions(cur, limit=30, before_id=None, include_reminders=False):
    """Everything the agent changed, newest first (keyset pagination on id)."""
    rows = fetch_all(cur, f"""
        SELECT id, kind, finding_kind, subject_type, subject_id, summary, source, model, status, created_at, undone_at,
               COALESCE(undo->>'type' = 'irreversible', FALSE) AS irreversible
        FROM agent_action
        WHERE (%s::int IS NULL OR id < %s) {'' if include_reminders else "AND kind <> 'reminder'"}
        ORDER BY id DESC LIMIT %s""", (before_id, before_id, max(1, min(limit, 100))))
    for r in rows:
        r["subject_title"], r["concept_id"] = subject_label(cur, r["subject_type"], r["subject_id"])
        r["undoable"] = r["status"] == "applied" and not r["irreversible"]
    return rows


def _session_costs(cur, ids):
    if not ids:
        return {}
    rows = _optional(cur, lambda: fetch_all(cur, """
        SELECT session_id, SUM(cost_usd) AS cost, SUM(prompt_tokens) AS prompt_tokens,
               SUM(completion_tokens) AS completion_tokens, COUNT(*) AS calls
        FROM agent_llm_usage WHERE session_id = ANY(%s) GROUP BY session_id""", (ids,)), [])
    return {r["session_id"]: {"cost_usd": float(r["cost"]), "prompt_tokens": int(r["prompt_tokens"]),
                              "completion_tokens": int(r["completion_tokens"]), "calls": int(r["calls"])}
            for r in rows}


def list_sessions(cur, limit=20, before_id=None, include_skipped=False):
    rows = fetch_all(cur, f"""
        SELECT id, status, trigger, model, started_at, finished_at, steps, writes, summary, error
        FROM agent_session WHERE (%s::int IS NULL OR id < %s) {'' if include_skipped else "AND status <> 'skipped'"}
        ORDER BY id DESC LIMIT %s""", (before_id, before_id, max(1, min(limit, 100))))
    costs = _session_costs(cur, [r["id"] for r in rows])
    for r in rows:
        r["usage"] = costs.get(r["id"])
    return rows


def session_detail(cur, session_id):
    s = fetch_one(cur, """SELECT id, status, trigger, model, started_at, finished_at, steps, writes, summary, error
                          FROM agent_session WHERE id = %s""", (session_id,))
    if not s:
        return None
    s["usage"] = _session_costs(cur, [session_id]).get(session_id)
    s["steps_log"] = fetch_all(cur, """SELECT n, tool, args, result, created_at FROM agent_session_step
                                       WHERE session_id = %s ORDER BY n""", (session_id,))
    return s


def usage(cur, days=14):
    days = max(1, min(days, 90))
    start = local_today() - timedelta(days=days - 1)
    rows = _optional(cur, lambda: fetch_all(cur, """
        SELECT (created_at AT TIME ZONE %s)::date AS day, SUM(cost_usd) AS cost,
               SUM(prompt_tokens) AS prompt_tokens, SUM(completion_tokens) AS completion_tokens, COUNT(*) AS calls
        FROM agent_llm_usage WHERE (created_at AT TIME ZONE %s)::date >= %s
        GROUP BY 1 ORDER BY 1""", (LOCAL_TZ_NAME, LOCAL_TZ_NAME, start)), [])
    by_day = {r["day"]: r for r in rows}
    series = []
    for i in range(days):
        d = start + timedelta(days=i)
        r = by_day.get(d)
        series.append({"date": d, "cost_usd": float(r["cost"]) if r else 0.0,
                       "prompt_tokens": int(r["prompt_tokens"]) if r else 0,
                       "completion_tokens": int(r["completion_tokens"]) if r else 0,
                       "calls": int(r["calls"]) if r else 0})
    return {"days": series, "limit_per_day": DAILY_BUDGET_USD,
            "spent_today": series[-1]["cost_usd"], "total": round(sum(d["cost_usd"] for d in series), 4)}


def overview(cur):
    """Everything the Agent tab's overview and the Home card need, in one call."""
    last_message = _optional(cur, lambda: fetch_one(cur, """
        SELECT id, text, kind, created_at FROM agent_message WHERE role = 'agent'
        ORDER BY id DESC LIMIT 1"""), None)
    last_session = _optional(cur, lambda: fetch_one(cur, """
        SELECT id, status, trigger, started_at, finished_at, steps, writes, summary, error FROM agent_session
        WHERE status <> 'skipped' ORDER BY id DESC LIMIT 1"""), None)
    goal_list = _optional(cur, lambda: goals.goals_with_progress(cur), [])
    today_actions = fetch_one(cur, """SELECT COUNT(*) AS n FROM agent_action
                                      WHERE kind <> 'reminder' AND created_at >= %s""", (local_day_start(),))["n"]
    return {
        "status": status(cur),
        "counts": {
            "pending_proposals": pending_proposal_count(cur),
            "open_reminders": fetch_one(cur, "SELECT COUNT(*) AS n FROM agent_reminder WHERE status = 'open'")["n"],
            "actions_today": today_actions,
        },
        "goals": goal_list,
        "reminders": list_reminders(cur, limit=5),
        "recent_actions": list_actions(cur, limit=5),
        "last_session": last_session,
        "last_message": last_message,
    }


# ---------- T-Watch ----------

def watch_plain(text):
    """Plain ASCII without quotes/backslashes: the watch's tiny JSON parser doesn't unescape."""
    text = (text.replace("«", "'").replace("»", "'").replace("—", "-").replace("≈", "~").replace("→", "->")
            .replace("\n", " "))
    text = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode()
    return re.sub(r"[\"\\]", "", text)


def watch_summary(cur):
    """One short line for the lock screen: newest reminder, proposals to review or today's activity."""
    reminders = [r["text"] for r in fetch_all(cur, """SELECT text FROM agent_reminder WHERE status = 'open'
                                                      ORDER BY created_at DESC""")]
    edits = fetch_one(cur, """SELECT COUNT(*) AS n FROM agent_action
                              WHERE kind <> 'reminder' AND status = 'applied' AND created_at >= %s""",
                      (local_day_start(),))["n"]
    proposals = pending_proposal_count(cur)
    if reminders:
        text = reminders[0] if len(reminders) == 1 else f"({len(reminders)}) {reminders[0]}"
    elif proposals:
        text = f"{proposals} note change(s) to review"
    elif edits:
        text = f"{edits} Intel improvement(s) today"
    else:
        text = "All good"
    return {"text": watch_plain(text)[:60], "reminders": len(reminders), "edits_today": edits}


def watch_reply(cur, after_id=0, raw=False):
    """First agent answer after a watch message (default: the latest message sent from the watch)."""
    if not after_id:
        after_id = fetch_one(cur, """SELECT MAX(id) AS id FROM agent_message
                                     WHERE role = 'owner' AND channel = 'watch'""")["id"]
        if not after_id:
            return {"status": "none", "text": ""}
    row = fetch_one(cur, "SELECT text FROM agent_message WHERE role = 'agent' AND id > %s ORDER BY id LIMIT 1",
                    (after_id,))
    if row:
        return {"status": "done", "text": row["text"] if raw else watch_plain(row["text"])[:400]}
    own = fetch_one(cur, "SELECT status FROM agent_message WHERE id = %s", (after_id,))
    if own and own["status"] == "answered":
        return {"status": "done", "text": "No answer"}
    return {"status": "thinking", "text": ""}

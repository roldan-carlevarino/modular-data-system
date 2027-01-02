"""Brain sessions: situation report, tool loop with guardrails, triggers."""
import json
import logging
import threading
import time
from datetime import datetime, timezone

import psycopg2

import intel_cards
from agent.actions import local_day_start, paused_kinds
from agent.brain import llm
from agent.brain.prompt import get_settings, system_prompt, tools_for
from agent.brain.tooling import ToolError, ctx, is_paused
from agent.brain.tools import HANDLERS, WRITE_TOOLS
from agent.config import (
    DAILY_BUDGET_USD,
    FORCE_SESSION_EVERY,
    LLM_MODEL,
    LOCK_BRAIN_SESSION,
    MAX_ACTIONS_PER_DAY,
    MAX_STEPS,
    MIN_REACTIVE_GAP,
    REACTION_DELAY,
    RESULT_CHARS,
    SESSION_TIMEOUT,
)
from agent.db import advisory_lock, connect, dict_cursor, fetch_all, fetch_one, jsonable, transaction
from agent.goals import situation_block, weekly_review_due
from agent.text import clip
from routers.tz import local_now

log = logging.getLogger("agent.session")
_session_lock = threading.Lock()  # cheap in-process guard before the advisory lock


def weekly_review_is_due(now=None):
    """Scheduler check (own connection; False if the tables are not there yet)."""
    conn = connect()
    try:
        cur = dict_cursor(conn)
        return llm.budget_left(cur) > 0 and weekly_review_due(cur, now)
    except psycopg2.Error:
        return False
    finally:
        conn.close()


def state_fingerprint(cur):
    """Cheap signature of 'has anything changed?'."""
    parts = []
    for sql in (
        "SELECT MAX(updated_at) FROM agent_goal",
        "SELECT MAX(updated_at) FROM agent_profile",
        "SELECT MAX(created_at) FROM knowledge_block_revision WHERE source = 'user'",
        "SELECT MAX(reviewed_at) FROM knowledge_review_log",
        "SELECT COUNT(*) FROM agent_finding WHERE status IN ('open', 'queued')",
        "SELECT MAX(COALESCE(resolved_at, created_at)) FROM agent_reminder",
        "SELECT MAX(COALESCE(undone_at, created_at)) FROM agent_action",
        "SELECT MAX(finished_at) FROM agent_task",
        "SELECT MAX(updated_at) FROM agent_settings",
    ):
        cur.execute("SAVEPOINT fp")
        try:
            cur.execute(sql)
            parts.append(str(list(cur.fetchone().values())[0]))
            cur.execute("RELEASE SAVEPOINT fp")
        except psycopg2.Error:
            cur.execute("ROLLBACK TO SAVEPOINT fp")
            parts.append("-")
    for sql in ("SELECT MAX(started) FROM pomodoro_focus_log", "SELECT MAX(id) FROM calendar_item"):
        cur.execute("SAVEPOINT fp")
        try:
            cur.execute(sql)
            parts.append(str(list(cur.fetchone().values())[0]))
            cur.execute("RELEASE SAVEPOINT fp")
        except psycopg2.Error:
            cur.execute("ROLLBACK TO SAVEPOINT fp")
    return intel_cards.content_hash(*parts)


def situation(cur):
    """Compact report the model starts each session with."""
    out = {"now": local_now().strftime("%A %Y-%m-%d %H:%M")}
    cur.execute("SAVEPOINT owner_block")
    try:
        out["owner"] = situation_block(cur)
        cur.execute("RELEASE SAVEPOINT owner_block")
    except Exception as e:  # goals must never break a session
        cur.execute("ROLLBACK TO SAVEPOINT owner_block")
        out["owner"] = {"error": f"could not load profile/goals: {e}"}
    out["intel"] = fetch_one(cur, """SELECT (SELECT COUNT(*) FROM knowledge_concepts) AS concepts,
                                      (SELECT COUNT(*) FROM knowledge_blocks) AS blocks""")
    out["issues_by_kind"] = {r["kind"]: r["n"] for r in fetch_all(cur, """
        SELECT kind, COUNT(*) AS n FROM agent_finding WHERE status IN ('open', 'queued', 'skipped') GROUP BY kind""")}
    out["recently_edited_by_owner"] = fetch_all(cur, """
        SELECT DISTINCT ON (r.block_id) r.block_id, COALESCE(b.name, c.name) AS title, r.created_at
        FROM knowledge_block_revision r JOIN knowledge_blocks b ON b.id = r.block_id
        JOIN knowledge_concepts c ON c.id = b.concept_id
        WHERE r.source = 'user' AND r.created_at > NOW() - INTERVAL '3 days'
        ORDER BY r.block_id, r.created_at DESC LIMIT 10""")
    out["your_actions_last_24h"] = fetch_all(cur, """
        SELECT kind, summary, status, created_at FROM agent_action
        WHERE created_at > NOW() - INTERVAL '1 day' ORDER BY created_at DESC LIMIT 15""")
    out["undone_by_owner_last_30d"] = fetch_all(cur, """
        SELECT kind, summary, undone_at FROM agent_action
        WHERE status = 'undone' AND undone_at > NOW() - INTERVAL '30 days' ORDER BY undone_at DESC LIMIT 15""")
    out["dismissed_reminders_last_30d"] = [r["text"] for r in fetch_all(cur, """
        SELECT text FROM agent_reminder WHERE status = 'dismissed' AND resolved_at > NOW() - INTERVAL '30 days'
        ORDER BY resolved_at DESC LIMIT 10""")]
    out["open_reminders"] = [r["text"] for r in fetch_all(cur, "SELECT text FROM agent_reminder WHERE status = 'open'")]
    out["proposals_waiting_for_owner"] = fetch_all(cur, """
        SELECT id, tool, block_id, concept_id, summary, created_at FROM agent_proposal
        WHERE status = 'pending' ORDER BY created_at DESC LIMIT 10""")
    out["proposals_rejected_last_30d"] = fetch_all(cur, """
        SELECT tool, block_id, concept_id, summary FROM agent_proposal
        WHERE status = 'rejected' AND resolved_at > NOW() - INTERVAL '30 days' ORDER BY resolved_at DESC LIMIT 10""")
    out["writing_queue"] = fetch_one(cur, """SELECT COUNT(*) FILTER (WHERE status = 'pending') AS pending,
                                              COUNT(*) FILTER (WHERE status = 'in_progress') AS running
                                       FROM agent_task""")
    out["local_writer_online"] = fetch_one(cur, """SELECT EXISTS (SELECT 1 FROM knowledge_worker_heartbeat
                                              WHERE last_seen > NOW() - INTERVAL '10 minutes') AS online""")["online"]
    out["paused_actions"] = sorted(paused_kinds(cur))
    out["memory"] = fetch_all(cur, "SELECT id, text FROM agent_memory ORDER BY id")
    out["recent_conversation"] = list(reversed(fetch_all(cur, """
        SELECT role, text, created_at FROM agent_message ORDER BY id DESC LIMIT 12""")))
    return out


def summarize_events(events):
    """Compact view of what the owner just did."""
    if not events:
        return None
    out = {"count": len(events), "since": min(e["created_at"] for e in events)}
    by = {}
    for e in events:
        by.setdefault(e["kind"], []).append(e["data"] or {})
    if "block_saved" in by:
        seen = {}
        for d in by["block_saved"]:
            seen[d.get("block_id")] = d.get("title")
        out["blocks_edited"] = [{"block_id": k, "title": v} for k, v in seen.items()][:15]
    if "concept_created" in by:
        out["concepts_created"] = by["concept_created"][:10]
    if "card_reviewed" in by:
        r = by["card_reviewed"]
        out["reviews"] = {"cards": len(r), "forgotten": sum(1 for d in r if d.get("rating") == 1),
                          "lapses": sum(1 for d in r if d.get("lapse")),
                          "new_leeches": [d.get("block_id") for d in r if d.get("leech")],
                          "blocks_with_forgotten_cards": sorted({d.get("block_id") for d in r if d.get("rating") == 1})[:15]}
    if "focus_finished" in by:
        out["pomodoros_finished"] = len(by["focus_finished"])
    if "calendar_changed" in by:
        out["calendar_changes"] = by["calendar_changed"][:10]
    if "task_checked" in by:
        out["tasks_completed"] = sum(1 for d in by["task_checked"] if d.get("completed"))
    known = {"block_saved", "concept_created", "card_reviewed", "focus_finished", "calendar_changed", "task_checked"}
    for kind, items in by.items():
        if kind not in known:
            out.setdefault("other_activity", {})[kind] = items[-5:]
    return out


def execute_tool(cur, name, args, budget):
    if name not in HANDLERS:
        raise ToolError(f"unknown tool {name}")
    if name in get_settings(cur)["disabled_tools"]:
        raise ToolError(f"{name} is disabled by the owner")
    if name in WRITE_TOOLS:
        today = fetch_one(cur, """SELECT COUNT(*) AS n FROM agent_action
                             WHERE source IN ('brain', 'brain_calendar') AND created_at >= %s""", (local_day_start(),))["n"]
        if today >= MAX_ACTIONS_PER_DAY:
            raise ToolError("daily action limit reached; call finish")
        if is_paused(cur, name):
            raise ToolError(f"{name} is paused: the owner undid it several times recently")
    cur.execute("SAVEPOINT tool")
    try:
        result = HANDLERS[name](cur, **args)
        cur.execute("RELEASE SAVEPOINT tool")
    except ToolError:
        cur.execute("ROLLBACK TO SAVEPOINT tool")
        raise
    except TypeError as e:
        cur.execute("ROLLBACK TO SAVEPOINT tool")
        raise ToolError(f"bad arguments: {e}")
    except ValueError as e:
        cur.execute("ROLLBACK TO SAVEPOINT tool")
        raise ToolError(str(e))
    except psycopg2.Error as e:
        cur.execute("ROLLBACK TO SAVEPOINT tool")
        raise ToolError(f"database error: {str(e).splitlines()[0]}")
    if name in WRITE_TOOLS:
        budget["writes"] += 1
    return result


def run_session(force=False, trigger="hourly"):
    """One autonomous session (hourly | events | chat | weekly). Returns a summary dict.

    Only one session runs at a time across all API processes (Postgres advisory lock);
    sessions left 'running' by a crashed process are closed as interrupted first."""
    if not _session_lock.acquire(blocking=False):
        return {"status": "busy"}
    try:
        with advisory_lock(LOCK_BRAIN_SESSION) as acquired:
            if not acquired:
                return {"status": "busy"}
            recover_interrupted_sessions()
            return _run_session(force, trigger)
    finally:
        ctx.clear()
        _session_lock.release()


def recover_interrupted_sessions():
    """Called while holding the session lock: any 'running' session belongs to a dead process."""
    with transaction() as cur:
        cur.execute("""UPDATE agent_session SET status = 'failed', finished_at = NOW(),
                              error = 'Interrupted: the API process stopped during the session'
                       WHERE status = 'running' RETURNING id""")
        ids = [r["id"] for r in cur.fetchall()]
        if ids:
            # Their unanswered chat messages go back to the queue.
            cur.execute("""UPDATE agent_message SET status = 'pending', session_id = NULL
                           WHERE role = 'owner' AND status = 'seen' AND session_id = ANY(%s)""", (ids,))
            log.warning("Recovered %d interrupted session(s): %s", len(ids), ids)


def _wake_message(trigger, events, inbox):
    wake = [f"WAKE-UP REASON: {trigger}"]
    if trigger == "weekly":
        wake.append("IT IS TIME FOR THE WEEKLY REVIEW. Use the goals tool (it includes last week's snapshot), "
                    "look at what happened this week, then post it with weekly_review (in Spanish). You may "
                    "then plan next week (tasks/events/reminders) and propose goal changes if needed.")
    ev = summarize_events(events)
    if ev:
        wake.append("WHAT THE OWNER JUST DID (data):\n" + json.dumps(ev, default=jsonable, ensure_ascii=False))
    if inbox:
        wake.append("NEW MESSAGES FROM THE OWNER (he is waiting; answer with reply):\n"
                    + "\n".join(f"- {m['text']}" + (" [from his watch: reply in max 200 chars, plain text, "
                                                     "no markdown/emoji]" if m.get("channel") == "watch" else "")
                                 for m in inbox))
    return "\n\n".join(wake)


def _claim_inputs(cur, session_id):
    cur.execute("""UPDATE agent_event SET session_id = %s WHERE session_id IS NULL
                   RETURNING kind, data, created_at""", (session_id,))
    events = cur.fetchall()
    cur.execute("""UPDATE agent_message SET status = 'seen', session_id = %s
                   WHERE role = 'owner' AND status = 'pending'
                   RETURNING id, text, channel, created_at""", (session_id,))
    return events, sorted(cur.fetchall(), key=lambda m: m["id"])


def _answer_without_model(cur, text):
    """Answer pending chat messages when the model can't run (budget spent)."""
    cur.execute("""UPDATE agent_message SET status = 'answered' WHERE role = 'owner' AND status = 'pending'
                   RETURNING id""")
    if cur.fetchall():
        cur.execute("INSERT INTO agent_message (role, text, status) VALUES ('agent', %s, 'sent')", (text,))


def _run_session(force, trigger):
    conn = connect()
    cur = dict_cursor(conn)
    try:
        if llm.budget_left(cur) <= 0:
            _answer_without_model(cur, f"I've used today's AI budget (${DAILY_BUDGET_USD:.2f}), so I'm paused "
                                       "until tomorrow. Reminders, proposals and undo keep working.")
            conn.commit()
            return {"status": "budget"}
        fp = state_fingerprint(cur)
        if trigger == "hourly" and not force:
            last = fetch_one(cur, """SELECT fingerprint, started_at FROM agent_session
                                     WHERE status IN ('done', 'skipped') ORDER BY id DESC LIMIT 1""")
            if last and last["fingerprint"] == fp and \
                    datetime.now(timezone.utc) - last["started_at"] < FORCE_SESSION_EVERY:
                cur.execute("INSERT INTO agent_session (status, fingerprint, finished_at, summary, trigger) "
                            "VALUES ('skipped', %s, NOW(), 'Nothing changed', 'hourly')", (fp,))
                conn.commit()
                return {"status": "skipped"}
        cur.execute("INSERT INTO agent_session (model, fingerprint, trigger) VALUES (%s, %s, %s) RETURNING id",
                    (LLM_MODEL, fp, trigger))
        session_id = cur.fetchone()["id"]
        events, inbox = _claim_inputs(cur, session_id)
        history = fetch_all(cur, """SELECT role, text FROM agent_message WHERE id < %s
                                    ORDER BY id DESC LIMIT 8""", (inbox[0]["id"],)) if inbox else []
        conn.commit()
        effective_trigger = "chat" if inbox else trigger
        ctx.update(session_id=session_id, trigger=effective_trigger, replies=0,
                   owner_messages=[m["text"] for m in inbox], owner_message_ids=[m["id"] for m in inbox],
                   calendar_context=list(reversed(history)))
        log.info("Session %s started (%s)", session_id, effective_trigger)

        messages = [
            {"role": "system", "content": system_prompt(cur)},
            {"role": "user", "content": "SITUATION REPORT (data):\n"
                                        + json.dumps(situation(cur), default=jsonable, ensure_ascii=False)},
            {"role": "user", "content": _wake_message(trigger, events, inbox)},
        ]
        tools = tools_for(cur)
        conn.commit()
        result = _tool_loop(conn, cur, session_id, messages, tools)
        user_message = result.pop("user_message", None)

        if inbox and not ctx.get("replies"):
            # Never leave the owner without an answer.
            fallback = user_message or result["summary"] or (
                "Sorry, something went wrong and I couldn't finish. Please try again."
                if result["error"] else "Done.")
            cur.execute("INSERT INTO agent_message (role, text, status, session_id) VALUES ('agent', %s, 'sent', %s)",
                        (fallback, session_id))
        if inbox:
            cur.execute("UPDATE agent_message SET status = 'answered' WHERE id = ANY(%s)", ([m["id"] for m in inbox],))
        cur.execute("""UPDATE agent_session SET finished_at = NOW(), status = %s, steps = %s, writes = %s,
                              summary = %s, error = %s WHERE id = %s""",
                    (result["status"], result["steps"], result["writes"], result["summary"], result["error"],
                     session_id))
        conn.commit()
        log.info("Session %s %s: %d steps, %d writes", session_id, result["status"], result["steps"], result["writes"])
        return {"session_id": session_id, **result}
    finally:
        conn.close()


def _tool_loop(conn, cur, session_id, messages, tools):
    budget = {"writes": 0}
    summary, steps, status, error, user_message = None, 0, "done", None, None
    deadline = time.monotonic() + SESSION_TIMEOUT.total_seconds()
    try:
        while steps < MAX_STEPS:
            if time.monotonic() > deadline:
                status, error = "failed", "Session time limit reached"
                break
            reply = llm.complete(messages, tools, session_id=session_id)
            calls = reply.get("tool_calls") or []
            messages.append({"role": "assistant", "content": reply.get("content"),
                             **({"tool_calls": [{"id": c["id"], "type": "function",
                                                 "function": {"name": c["name"], "arguments": c["arguments"]}}
                                                for c in calls]} if calls else {})})
            if not calls:
                summary = (reply.get("content") or "").strip()[:500] or summary
                break
            finished = False
            for c in calls:
                steps += 1
                args, result = {}, None
                try:
                    args = json.loads(c["arguments"] or "{}")
                    if not isinstance(args, dict):
                        args = {}
                        raise ToolError("arguments must be a JSON object")
                    if c["name"] == "finish":
                        summary = str(args.get("summary") or "")[:500]
                        finished = True
                        result = {"ok": True}
                    else:
                        result = execute_tool(cur, c["name"], args, budget)
                    conn.commit()
                except ToolError as e:
                    conn.rollback()
                    result = {"error": str(e)}
                except json.JSONDecodeError:
                    result = {"error": "arguments were not valid JSON"}
                text = clip(json.dumps(result, default=jsonable, ensure_ascii=False), RESULT_CHARS)
                cur.execute("""INSERT INTO agent_session_step (session_id, n, tool, args, result)
                               VALUES (%s, %s, %s, %s, %s)""",
                            (session_id, steps, c["name"], json.dumps(args, default=jsonable), text))
                conn.commit()
                messages.append({"role": "tool", "tool_call_id": c["id"], "content": text})
            if finished:
                break
    except llm.BudgetExceeded as e:
        conn.rollback()
        status, error = "budget", str(e)
    except llm.LLMError as e:
        conn.rollback()
        status, error = "failed", str(e)[:1000]
        user_message = e.user_message
        log.warning("Session %s: %s", session_id, e)
    except Exception as e:
        conn.rollback()
        status, error = "failed", f"{type(e).__name__}: {e}"[:1000]
        log.exception("Session %s crashed", session_id)
    return {"status": status, "steps": steps, "writes": budget["writes"], "summary": summary, "error": error,
            "user_message": user_message}


def maybe_react(now=None):
    """Run a session now if the owner wrote (immediately) or was active and has
    been idle for REACTION_DELAY (at most once per MIN_REACTIVE_GAP)."""
    now = now or datetime.now(timezone.utc)
    conn = connect()
    try:
        cur = dict_cursor(conn)
        chat = fetch_one(cur, "SELECT COUNT(*) AS n FROM agent_message WHERE role = 'owner' AND status = 'pending'")["n"]
        over_budget = llm.budget_left(cur) <= 0
        ev = fetch_one(cur, "SELECT COUNT(*) AS n, MAX(created_at) AS last FROM agent_event WHERE session_id IS NULL")
        last_reactive = fetch_one(cur, """SELECT MAX(started_at) AS t FROM agent_session
                                     WHERE trigger = 'events' AND status <> 'skipped'""")["t"]
    finally:
        conn.close()
    if chat:
        return run_session(trigger="chat")  # answered even over budget (with a fixed message)
    if over_budget:
        return None  # events wait until tomorrow instead of retrying every tick
    if ev["n"] and now - ev["last"] >= REACTION_DELAY and \
            (last_reactive is None or now - last_reactive >= MIN_REACTIVE_GAP):
        return run_session(trigger="events")
    return None


def last_session(cur):
    return fetch_one(cur, """SELECT id, status, started_at, finished_at, steps, writes, summary, error
                        FROM agent_session WHERE status <> 'skipped' ORDER BY id DESC LIMIT 1""")

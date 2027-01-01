"""Shared plumbing for brain tools: per-session context, ToolError and small helpers.
"""
import json
from datetime import date, datetime, timedelta, timezone

import psycopg2

from agent.actions import paused_kinds
from agent.config import LLM_MODEL
from agent.db import fetch_all
from routers import intel_review
from routers.tz import local_today

ctx = {}  # per-session context for tools (one session at a time)


class ToolError(Exception):
    pass


def concept_recall(cur, concept_id):
    rows = fetch_all(cur, """
        SELECT k.id, k.state, k.step, k.stability, k.difficulty, k.due, k.last_review, k.reps
        FROM knowledge_card k JOIN knowledge_blocks b ON b.id = k.block_id
        WHERE b.concept_id = %s AND k.status = 'active' AND k.reps > 0
    """, (concept_id,))
    if not rows:
        return None
    sched = intel_review.make_scheduler(0.9, fuzz=False)
    now = datetime.now(timezone.utc)
    return round(sum(intel_review.retrievability(sched, r, now) for r in rows) / len(rows), 2)


def clamp_limit(value, default, top):
    return max(1, min(int(value or default), top))


def safe_rows(cur, sql, args=()):
    """Read from a module whose tables may not exist in this deployment."""
    cur.execute("SAVEPOINT safe_read")
    try:
        rows = fetch_all(cur, sql, args)
        cur.execute("RELEASE SAVEPOINT safe_read")
        return rows
    except psycopg2.Error as e:
        cur.execute("ROLLBACK TO SAVEPOINT safe_read")
        return [{"unavailable": str(e).splitlines()[0]}]


def is_paused(cur, tool):
    return tool in paused_kinds(cur)


def log_brain_action(cur, tool, summary, undo, stype=None, sid=None):
    cur.execute("""
        INSERT INTO agent_action (kind, finding_kind, subject_type, subject_id, summary, undo, source, model)
        VALUES (%s, %s, %s, %s, %s, %s, 'brain', %s) RETURNING id
    """, (tool, tool, stype, sid, summary[:300], json.dumps(undo), LLM_MODEL))
    return cur.fetchone()["id"]


def as_proposal(fn, *args, **kwargs):
    try:
        pid = fn(*args, **kwargs)
    except ValueError as e:
        raise ToolError(str(e))
    if pid is None:
        raise ToolError("the proposal would not change anything")
    return {"ok": True, "proposal_id": pid, "note": "proposal created; the owner will accept or reject it"}


def goal_fields(args):
    fields = {k: v for k, v in args.items() if k not in ("reason", "metric_type", "metric_target", "goal_id")}
    if "metric_type" in args:
        fields["metric"] = {"type": args["metric_type"], "target": args.get("metric_target")}
    return fields


def parse_date(value):
    if not value:
        return local_today()
    try:
        d = date.fromisoformat(value)
    except ValueError:
        raise ToolError("date must be YYYY-MM-DD")
    if d < local_today() or d > local_today() + timedelta(days=60):
        raise ToolError("date must be between today and 60 days ahead")
    return d

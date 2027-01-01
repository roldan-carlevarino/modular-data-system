"""Owner-facing endpoints: overview, inbox (proposals, reminders), activity and control."""
from typing import Literal, Optional

from fastapi import APIRouter, HTTPException, Query

from agent import overview as views
from agent.actions import set_finding
from agent.api.common import tx
from agent.api.schemas import ReminderUpdate
from agent.config import brain_enabled
from agent.db import transaction
from agent.errors import StaleProposal
from agent.proposals import accept_proposal, list_proposals, mark_stale, reject_proposal
from agent.undo import undo_action

router = APIRouter()


@router.get("/overview")
def get_overview():
    with tx() as cur:
        return views.overview(cur)


@router.get("/status")
def get_status():
    with tx() as cur:
        return views.status(cur)


# ---------- inbox ----------

@router.get("/proposals")
def get_proposals(status: Literal["pending", "accepted", "rejected", "stale", "superseded", "resolved"] = "pending",
                  limit: int = Query(20, ge=1, le=100)):
    with tx() as cur:
        return list_proposals(cur, status, limit)


@router.post("/proposals/{proposal_id}/accept")
def accept(proposal_id: int):
    try:
        with tx() as cur:
            return {"ok": True, "action_id": accept_proposal(cur, proposal_id)}
    except HTTPException as e:
        if isinstance(e.__cause__, StaleProposal):
            with transaction() as cur:
                mark_stale(cur, proposal_id)
        raise


@router.post("/proposals/{proposal_id}/reject")
def reject(proposal_id: int):
    with tx() as cur:
        reject_proposal(cur, proposal_id)
        return {"ok": True}


@router.get("/reminders")
def get_reminders(status: Literal["open", "done", "dismissed"] = "open", limit: int = Query(20, ge=1, le=100)):
    with tx() as cur:
        return views.list_reminders(cur, status, limit)


@router.post("/reminders/{reminder_id}")
def update_reminder(reminder_id: int, body: ReminderUpdate):
    with tx() as cur:
        cur.execute("""UPDATE agent_reminder SET status = %s, resolved_at = NOW()
                       WHERE id = %s AND status = 'open' RETURNING finding_id""", (body.status, reminder_id))
        row = cur.fetchone()
        if not row:
            raise HTTPException(404, "Open reminder not found")
        if body.status == "dismissed" and row["finding_id"]:
            set_finding(cur, row["finding_id"], "dismissed")
        return {"ok": True}


# ---------- activity ----------

@router.get("/actions")
def get_actions(limit: int = Query(30, ge=1, le=100), before_id: Optional[int] = None,
                include_reminders: bool = False):
    with tx() as cur:
        return views.list_actions(cur, limit, before_id, include_reminders)


@router.post("/actions/{action_id}/undo")
def undo(action_id: int):
    with tx() as cur:
        undo_action(cur, action_id)
        return {"ok": True}


@router.get("/sessions")
def get_sessions(limit: int = Query(20, ge=1, le=100), before_id: Optional[int] = None,
                 include_skipped: bool = False):
    with tx() as cur:
        return views.list_sessions(cur, limit, before_id, include_skipped)


@router.get("/sessions/{session_id}")
def get_session(session_id: int):
    with tx() as cur:
        s = views.session_detail(cur, session_id)
        if not s:
            raise HTTPException(404, "Session not found")
        return s


@router.get("/usage")
def get_usage(days: int = Query(14, ge=1, le=90)):
    with tx() as cur:
        return views.usage(cur, days)


@router.get("/blocks/{block_id}/revisions")
def block_revisions(block_id: int, limit: int = Query(20, ge=1, le=100)):
    with tx() as cur:
        cur.execute("""SELECT id, source, agent_action_id, created_at, LEFT(content, 300) AS preview
                       FROM knowledge_block_revision WHERE block_id = %s ORDER BY created_at DESC LIMIT %s""",
                    (block_id, limit))
        return cur.fetchall()


# ---------- control ----------

@router.post("/run")
def run_now():
    """Refresh the detectors and run a session (brain) or a rule cycle right away."""
    from agent.brain.session import run_session
    from agent.rules import run_cycle
    if brain_enabled():
        detected = run_cycle(plan_actions=False)
        return {**detected, "session": run_session(force=True, trigger="manual")}
    return run_cycle()

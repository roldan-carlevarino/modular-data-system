from fastapi import APIRouter, BackgroundTasks, HTTPException, Query

from agent import conversation
from agent.api.common import tx
from agent.api.schemas import ChatIn
from agent.config import brain_enabled

router = APIRouter()


@router.post("/chat")
def send(body: ChatIn, background_tasks: BackgroundTasks):
    """Write to the agent; a session starts right away (or right after the running one)."""
    if not brain_enabled():
        raise HTTPException(409, "The AI agent is not enabled (OPENAI_API_KEY is not set)")
    with tx() as cur:
        row = conversation.post_owner_message(cur, body.text, body.channel)
    from agent.brain.session import maybe_react
    background_tasks.add_task(maybe_react)
    return row


@router.get("/chat")
def get_history(after_id: int = Query(0, ge=0), limit: int = Query(50, ge=1, le=200)):
    with tx() as cur:
        return conversation.history(cur, after_id, limit)

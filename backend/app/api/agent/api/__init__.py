"""HTTP API of the agent, mounted under /agent (authenticated in main.py)."""
from fastapi import APIRouter

from agent.api import chat, owner, settings, watch, worker

router = APIRouter(prefix="/agent", tags=["Agent"])
for module in (owner, chat, settings, worker, watch):
    router.include_router(module.router)

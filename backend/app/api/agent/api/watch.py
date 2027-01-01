"""T-Watch endpoints: responses are plain ASCII because the watch's JSON parser doesn't unescape."""
from fastapi import APIRouter, Query

from agent import overview as views
from agent.api.common import tx

router = APIRouter(prefix="/watch")


@router.get("")
def summary():
    with tx() as cur:
        return views.watch_summary(cur)


@router.get("/reply")
def reply(after_id: int = Query(0, ge=0), raw: bool = False):
    with tx() as cur:
        return views.watch_reply(cur, after_id, raw)

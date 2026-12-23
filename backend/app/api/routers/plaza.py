from fastapi import APIRouter, Body, HTTPException
import psycopg2
import os
from datetime import datetime, timedelta, timezone


router = APIRouter(prefix="/plaza", tags=["Plaza"])

DECAY_RATE = 1
MAX_LOVE = 100

EVENT_EFFECTS = {
    "feed_pando": 10,
    "pet_pando": 5,
    "play_pando": 8,
}


def _connect():
    return psycopg2.connect(os.getenv("TASKS_URL"), sslmode="require")


def _utc_now_like(reference: datetime) -> datetime:
    """UTC now, naive or aware to match the stored column type."""
    now = datetime.now(timezone.utc)
    return now if reference.tzinfo else now.replace(tzinfo=None)


def recalc_love(love_level: int, last_updated_at: datetime):
    now = _utc_now_like(last_updated_at)
    hours_passed = int((now - last_updated_at).total_seconds() / 3600)

    if hours_passed <= 0:
        return love_level, last_updated_at

    new_love = max(0, love_level - DECAY_RATE * hours_passed)
    # Advance only by whole hours so the leftover fraction still counts next time
    return new_love, last_updated_at + timedelta(hours=hours_passed)


def _mood(love: int) -> str:
    if love >= 70:
        return "happy"
    if love >= 40:
        return "neutral"
    return "sad"


def _load_pando(cur):
    cur.execute("""
        SELECT love_level, last_updated_at
        FROM pando_resources
        WHERE id = 1
        FOR UPDATE
    """)
    row = cur.fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="Pando not initialized")
    return row


def _save_pando(cur, love: int, updated_at: datetime):
    cur.execute("""
        UPDATE pando_resources
        SET love_level = %s, last_updated_at = %s
        WHERE id = 1
    """, (love, updated_at))


@router.get("/pando/love")
def get_pando_love():
    conn = cur = None
    try:
        conn = _connect()
        cur = conn.cursor()

        love_level, last_updated_at = _load_pando(cur)
        love, updated_at = recalc_love(love_level, last_updated_at)
        _save_pando(cur, love, updated_at)
        conn.commit()

        return {
            "love": love,
            "mood": _mood(love),
            "updated_at": updated_at.isoformat()
        }

    except HTTPException:
        raise
    except Exception as e:
        if conn:
            conn.rollback()
        raise HTTPException(status_code=500, detail=str(e))
    finally:
        if cur:
            cur.close()
        if conn:
            conn.close()


def feed_calc(love_level: int, last_updated_at: datetime, feed_amount: int):
    love, updated_at = recalc_love(love_level, last_updated_at)
    new_love = min(MAX_LOVE, love + feed_amount)
    return new_love, updated_at


@router.post("/pando/events")
def pando_event(payload: dict | None = Body(default=None)):
    """Apply an interaction. Body (optional): {"event": "feed_pando" | "pet_pando" | "play_pando"}."""
    event = (payload or {}).get("event") or "feed_pando"
    if event not in EVENT_EFFECTS:
        raise HTTPException(
            status_code=400,
            detail=f"Unknown event. Must be one of: {', '.join(EVENT_EFFECTS)}",
        )

    conn = cur = None
    try:
        conn = _connect()
        cur = conn.cursor()

        love_level, last_updated_at = _load_pando(cur)
        new_love, updated_at = feed_calc(love_level, last_updated_at, EVENT_EFFECTS[event])
        _save_pando(cur, new_love, updated_at)
        conn.commit()

        return {
            "event": event,
            "love": new_love,
            "mood": _mood(new_love),
            "updated_at": updated_at.isoformat(),
        }

    except HTTPException:
        raise
    except Exception as e:
        if conn:
            conn.rollback()
        raise HTTPException(status_code=500, detail=str(e))
    finally:
        if cur:
            cur.close()
        if conn:
            conn.close()

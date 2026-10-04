import os
import time
import uuid

import psycopg2
from fastapi import APIRouter, Body, Depends, HTTPException, Query

from routers.auth import get_current_user

router = APIRouter(prefix="/profiles/{profile}/notes", tags=["Notes"])

VALID_PROFILES = {"Keysight", "Study", "Personal Projects"}
VALID_COLORS = {"yellow", "pink", "blue", "green", "gray"}
EDITABLE_FIELDS = ("title", "body", "color")


def _conn():
    return psycopg2.connect(os.getenv("TASKS_URL"), sslmode="require")


def _ensure_notes_schema(cur):
    cur.execute("""
        CREATE TABLE IF NOT EXISTS app_note (
            id TEXT PRIMARY KEY,
            owner TEXT NOT NULL,
            profile TEXT NOT NULL CHECK (profile IN ('Keysight', 'Study', 'Personal Projects')),
            title TEXT NOT NULL DEFAULT '',
            body TEXT NOT NULL DEFAULT '',
            color TEXT NOT NULL DEFAULT 'yellow'
                CHECK (color IN ('yellow', 'pink', 'blue', 'green', 'gray')),
            created_ms BIGINT NOT NULL,
            updated_ms BIGINT NOT NULL
        )
    """)
    cur.execute("""
        CREATE INDEX IF NOT EXISTS app_note_owner_profile_created_idx
        ON app_note(owner, profile, created_ms DESC)
    """)


def migrate():
    conn = _conn()
    try:
        cur = conn.cursor()
        _ensure_notes_schema(cur)
        conn.commit()
        cur.close()
    finally:
        conn.close()


def _validate_profile(profile: str):
    if profile not in VALID_PROFILES:
        raise HTTPException(400, f"profile must be one of {sorted(VALID_PROFILES)}")


def _validate_fields(payload: dict, *, creating: bool):
    unknown = set(payload) - set(EDITABLE_FIELDS)
    if unknown:
        raise HTTPException(400, f"Unsupported note fields: {sorted(unknown)}")
    if not creating and not payload:
        raise HTTPException(400, "No fields to update")
    for field in EDITABLE_FIELDS:
        if field in payload and not isinstance(payload[field], str):
            raise HTTPException(400, f"{field} must be a string")
    if "color" in payload and payload["color"] not in VALID_COLORS:
        raise HTTPException(400, f"color must be one of {sorted(VALID_COLORS)}")


def _note(row):
    return {
        "id": row[0],
        "title": row[1],
        "body": row[2],
        "color": row[3],
        "created": row[4],
        "updated": row[5],
    }


@router.get("")
def list_notes(
    profile: str,
    q: str | None = Query(default=None),
    user: str = Depends(get_current_user),
):
    _validate_profile(profile)
    conn = cur = None
    try:
        conn = _conn()
        cur = conn.cursor()
        if q:
            search = q.casefold()
            cur.execute("""
                SELECT id, title, body, color, created_ms, updated_ms
                FROM app_note
                WHERE owner = %s AND profile = %s
                  AND (POSITION(%s IN LOWER(title)) > 0
                       OR POSITION(%s IN LOWER(body)) > 0)
                ORDER BY created_ms DESC, id DESC
            """, (user, profile, search, search))
        else:
            cur.execute("""
                SELECT id, title, body, color, created_ms, updated_ms
                FROM app_note
                WHERE owner = %s AND profile = %s
                ORDER BY created_ms DESC, id DESC
            """, (user, profile))
        return [_note(row) for row in cur.fetchall()]
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(500, f"Failed to list notes: {e}")
    finally:
        if cur:
            cur.close()
        if conn:
            conn.close()


@router.get("/{note_id}")
def get_note(profile: str, note_id: str, user: str = Depends(get_current_user)):
    _validate_profile(profile)
    conn = cur = None
    try:
        conn = _conn()
        cur = conn.cursor()
        cur.execute("""
            SELECT id, title, body, color, created_ms, updated_ms
            FROM app_note
            WHERE owner = %s AND profile = %s AND id = %s
        """, (user, profile, note_id))
        row = cur.fetchone()
        if not row:
            raise HTTPException(404, "Note not found")
        return _note(row)
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(500, f"Failed to load note: {e}")
    finally:
        if cur:
            cur.close()
        if conn:
            conn.close()


@router.post("")
def create_note(
    profile: str,
    payload: dict = Body(default={}),
    user: str = Depends(get_current_user),
):
    _validate_profile(profile)
    _validate_fields(payload, creating=True)
    now_ms = time.time_ns() // 1_000_000
    note_id = str(uuid.uuid4())
    title = payload.get("title", "")
    body = payload.get("body", "")
    color = payload.get("color", "yellow")
    conn = cur = None
    try:
        conn = _conn()
        cur = conn.cursor()
        cur.execute("""
            INSERT INTO app_note (id, owner, profile, title, body, color, created_ms, updated_ms)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
            RETURNING id, title, body, color, created_ms, updated_ms
        """, (note_id, user, profile, title, body, color, now_ms, now_ms))
        row = cur.fetchone()
        conn.commit()
        return _note(row)
    except HTTPException:
        if conn:
            conn.rollback()
        raise
    except Exception as e:
        if conn:
            conn.rollback()
        raise HTTPException(500, f"Failed to create note: {e}")
    finally:
        if cur:
            cur.close()
        if conn:
            conn.close()


@router.patch("/{note_id}")
def update_note(
    profile: str,
    note_id: str,
    payload: dict = Body(...),
    user: str = Depends(get_current_user),
):
    _validate_profile(profile)
    _validate_fields(payload, creating=False)
    now_ms = time.time_ns() // 1_000_000
    assignments = [f"{field} = %s" for field in EDITABLE_FIELDS if field in payload]
    values = [payload[field] for field in EDITABLE_FIELDS if field in payload]
    values.extend([now_ms, user, profile, note_id])
    conn = cur = None
    try:
        conn = _conn()
        cur = conn.cursor()
        cur.execute(f"""
            UPDATE app_note
            SET {', '.join(assignments)}, updated_ms = GREATEST(%s, updated_ms + 1)
            WHERE owner = %s AND profile = %s AND id = %s
            RETURNING id, title, body, color, created_ms, updated_ms
        """, tuple(values))
        row = cur.fetchone()
        if not row:
            raise HTTPException(404, "Note not found")
        conn.commit()
        return _note(row)
    except HTTPException:
        if conn:
            conn.rollback()
        raise
    except Exception as e:
        if conn:
            conn.rollback()
        raise HTTPException(500, f"Failed to update note: {e}")
    finally:
        if cur:
            cur.close()
        if conn:
            conn.close()


@router.delete("/{note_id}")
def delete_note(profile: str, note_id: str, user: str = Depends(get_current_user)):
    _validate_profile(profile)
    conn = cur = None
    try:
        conn = _conn()
        cur = conn.cursor()
        cur.execute("""
            DELETE FROM app_note
            WHERE owner = %s AND profile = %s AND id = %s
            RETURNING id
        """, (user, profile, note_id))
        if not cur.fetchone():
            raise HTTPException(404, "Note not found")
        conn.commit()
        return {"ok": True}
    except HTTPException:
        if conn:
            conn.rollback()
        raise
    except Exception as e:
        if conn:
            conn.rollback()
        raise HTTPException(500, f"Failed to delete note: {e}")
    finally:
        if cur:
            cur.close()
        if conn:
            conn.close()
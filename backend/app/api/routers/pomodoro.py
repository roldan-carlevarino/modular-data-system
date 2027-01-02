from fastapi import APIRouter, HTTPException
import psycopg2
import os
from datetime import datetime, timezone

from routers.tz import LOCAL_TZ_NAME, local_today

STUDY_SECONDS = 3 * 60 * 60
REST_SECONDS = 30 * 60


def _connect():
    return psycopg2.connect(os.getenv("TASKS_URL"), sslmode="require")

router = APIRouter(prefix="/pomodoro", tags=["Pomodoro"]) 

def now():
    """Returns current UTC datetime (timezone-aware) for PostgreSQL compatibility"""
    return datetime.now(timezone.utc)

@router.post("/start")
def start_pomodoro(payload: dict):
    initial_focus = payload.get("initial_focus") or {}
    ref_type = initial_focus.get("ref_type", "manual")
    ref_id = initial_focus.get("ref_id", 0)
    expectations = payload.get("expectations") or []

    conn = cur = None
    try:
        conn = _connect()
        cur = conn.cursor()

        # Close any stale active sessions before starting a new one
        cur.execute("""
            UPDATE pomodoro_log
            SET status = 'ended', end_time = %s
            WHERE status = 'active'
        """, (now(),))
        cur.execute("""
            UPDATE pomodoro_event SET finished = %s
            WHERE finished IS NULL
              AND pomodoro_id IN (
                  SELECT id FROM pomodoro_log WHERE status = 'ended'
              )
        """, (now(),))
        cur.execute("""
            UPDATE pomodoro_focus_log SET finished = %s
            WHERE finished IS NULL
              AND pomodoro_id IN (
                  SELECT id FROM pomodoro_log WHERE status = 'ended'
              )
        """, (now(),))
        cur.execute("""
            DELETE FROM pomodoro_focus_now
            WHERE pomodoro_id IN (
                SELECT id FROM pomodoro_log WHERE status = 'ended'
            )
        """)

        cur.execute("""
            INSERT INTO pomodoro_log (start_time, status)
            VALUES (%s, 'active')
            RETURNING id
        """, (now(),))
        pomodoro_id = cur.fetchone()[0]

        cur.execute("""
            INSERT INTO pomodoro_event
            (pomodoro_id, type, started, remaining_seconds)
            VALUES (%s, %s, %s, %s)
        """, (pomodoro_id, "study", now(), STUDY_SECONDS))

        # Pre-create rest event as finished so remaining_seconds is stored
        cur.execute("""
            INSERT INTO pomodoro_event
            (pomodoro_id, type, started, finished, remaining_seconds)
            VALUES (%s, 'rest', %s, %s, %s)
        """, (pomodoro_id, now(), now(), REST_SECONDS))

        for exp in expectations:
            # Savepoint so a failure here doesn't roll back the pomodoro itself
            cur.execute("SAVEPOINT exp_sp")
            try:
                cur.execute("""
                    INSERT INTO pomodoro_expectation
                    (pomodoro_id, ref_type, ref_id, weight, details)
                    VALUES (%s, %s, %s, %s, %s)
                    ON CONFLICT (pomodoro_id, ref_type, ref_id) DO UPDATE
                      SET weight = EXCLUDED.weight, details = EXCLUDED.details
                """, (
                    pomodoro_id,
                    exp.get("ref_type"),
                    exp.get("ref_id"),
                    exp.get("weight", 1),
                    exp.get("details")
                ))
            except Exception:
                cur.execute("ROLLBACK TO SAVEPOINT exp_sp")
                # Fallback: insert without details (column may not exist yet)
                cur.execute("""
                    INSERT INTO pomodoro_expectation
                    (pomodoro_id, ref_type, ref_id, weight)
                    VALUES (%s, %s, %s, %s)
                    ON CONFLICT DO NOTHING
                """, (
                    pomodoro_id,
                    exp.get("ref_type"),
                    exp.get("ref_id"),
                    exp.get("weight", 1)
                ))
            cur.execute("RELEASE SAVEPOINT exp_sp")

        cur.execute("""
            INSERT INTO pomodoro_focus_now
            (pomodoro_id, ref_type, ref_id, since)
            VALUES (%s, %s, %s, %s)
        """, (pomodoro_id, ref_type, ref_id, now()))

        cur.execute("""
            INSERT INTO pomodoro_focus_log
            (pomodoro_id, ref_type, ref_id, started)
            VALUES (%s, %s, %s, %s)
        """, (pomodoro_id, ref_type, ref_id, now()))

        conn.commit()
        return {"pomodoro_id": pomodoro_id}

    except Exception as e:
        if conn:
            conn.rollback()
        raise HTTPException(500, str(e))
    finally:
        if cur:
            cur.close()
        if conn:
            conn.close()

def _active_pomodoro_id(cur):
    cur.execute("""
        SELECT id
        FROM pomodoro_log
        WHERE status = 'active'
        ORDER BY start_time DESC
        LIMIT 1
        FOR UPDATE
    """)
    row = cur.fetchone()
    if not row:
        raise HTTPException(404, "No active pomodoro")
    return row[0]


@router.post("/change_state")
def change_state():
    conn = cur = None
    try:
        conn = _connect()
        cur = conn.cursor()
        pomodoro_id = _active_pomodoro_id(cur)

        cur.execute("""
            SELECT type, started, remaining_seconds
            FROM pomodoro_event
            WHERE pomodoro_id = %s
                AND finished IS NULL
            ORDER BY id DESC
            LIMIT 1
         """, (pomodoro_id,))
        current = cur.fetchone()

        if not current:
            raise HTTPException(400, "No active event")

        current_type, started, remaining = current

        elapsed = int((now() - started).total_seconds())
        remaining = max(0, (remaining or 0) - elapsed)

        cur.execute("""
            UPDATE pomodoro_event
            SET finished = %s,
                remaining_seconds = %s
            WHERE pomodoro_id = %s AND finished IS NULL
        """, (now(), remaining, pomodoro_id))

        next_type = "rest" if current_type == "study" else "study"

        cur.execute("""
            SELECT remaining_seconds
            FROM pomodoro_event
            WHERE pomodoro_id = %s
              AND type = %s
            ORDER BY id DESC
            LIMIT 1
        """, (pomodoro_id, next_type))
        prev = cur.fetchone()

        if prev and prev[0] is not None:
            next_remaining = prev[0]
        else:
            next_remaining = STUDY_SECONDS if next_type == "study" else REST_SECONDS

        cur.execute("""
            INSERT INTO pomodoro_event
            (pomodoro_id, type, started, remaining_seconds)
            VALUES (%s, %s, %s, %s)
        """, (pomodoro_id, next_type, now(), next_remaining))

        conn.commit()
        return {"ok": True}
    except HTTPException:
        raise
    except Exception as e:
        if conn:
            conn.rollback()
        raise HTTPException(500, f"Change state failed: {e}")
    finally:
        if cur:
            cur.close()
        if conn:
            conn.close()


@router.post("/change_focus")
def change_focus(payload: dict):
    new_focus = payload.get("focus")

    if not new_focus:
        raise HTTPException(400, "Missing focus")

    ref_type = new_focus.get("ref_type")
    ref_id   = new_focus.get("ref_id")

    if ref_type is None or ref_id is None:
        raise HTTPException(400, "Invalid focus payload")

    conn = cur = None
    try:
        conn = _connect()
        cur = conn.cursor()

        # 1️⃣ obtener pomodoro activo
        pomodoro_id = _active_pomodoro_id(cur)

        # 2️⃣ cerrar focus_log activo
        cur.execute("""
            UPDATE pomodoro_focus_log
            SET finished = %s
            WHERE pomodoro_id = %s
              AND finished IS NULL
        """, (now(), pomodoro_id))

        # 3️⃣ actualizar focus_now (cartel)
        cur.execute("""
            UPDATE pomodoro_focus_now
            SET ref_type = %s,
                ref_id   = %s,
                since    = %s
            WHERE pomodoro_id = %s
        """, (ref_type, ref_id, now(), pomodoro_id))
        if cur.rowcount == 0:
            cur.execute("""
                INSERT INTO pomodoro_focus_now
                (pomodoro_id, ref_type, ref_id, since)
                VALUES (%s, %s, %s, %s)
            """, (pomodoro_id, ref_type, ref_id, now()))

        # 4️⃣ abrir nuevo focus_log
        cur.execute("""
            INSERT INTO pomodoro_focus_log
            (pomodoro_id, ref_type, ref_id, started)
            VALUES (%s, %s, %s, %s)
        """, (pomodoro_id, ref_type, ref_id, now()))

        conn.commit()
        return {"ok": True}
    except HTTPException:
        raise
    except Exception as e:
        if conn:
            conn.rollback()
        raise HTTPException(500, f"Change focus failed: {e}")
    finally:
        if cur:
            cur.close()
        if conn:
            conn.close()


@router.post("/end")
def end_pomodoro(payload: dict):
    contents = payload.get("contents") or []

    conn = cur = None
    try:
        conn = _connect()
        cur = conn.cursor()
        pomodoro_id = _active_pomodoro_id(cur)

        cur.execute("""
            UPDATE pomodoro_log
            SET status = 'ended', end_time = %s
            WHERE id = %s
            """, (now(), pomodoro_id))

        cur.execute("""
            UPDATE pomodoro_event
            SET finished = %s
            WHERE pomodoro_id = %s
              AND finished IS NULL
            """, (now(), pomodoro_id))

        cur.execute("""
            DELETE FROM pomodoro_focus_now
            WHERE pomodoro_id = %s
        """, (pomodoro_id,))

        cur.execute("""
            UPDATE pomodoro_focus_log
            SET finished = %s
            WHERE pomodoro_id = %s
              AND finished IS NULL
        """, (now(), pomodoro_id))

        for cont in contents:
            cur.execute("""
                INSERT INTO pomodoro_content
                (pomodoro_id, ref_type, ref_id, weight)
                VALUES (%s, %s, %s, %s)
                ON CONFLICT DO NOTHING
            """, (pomodoro_id, cont.get("ref_type"), cont.get("ref_id"), cont.get("weight", 1)))

        from agent_events import emit as emit_agent_event
        emit_agent_event(cur, "focus_finished", {"pomodoro_id": pomodoro_id})
        conn.commit()
        return {"ok": True}
    except HTTPException:
        raise
    except Exception as e:
        if conn:
            conn.rollback()
        raise HTTPException(500, f"End pomodoro failed: {e}")
    finally:
        if cur:
            cur.close()
        if conn:
            conn.close()


@router.get("/current")
def current_pomodoro():
    conn = cur = None
    try:
        conn = _connect()
        cur = conn.cursor()

        cur.execute("""
            SELECT id
            FROM pomodoro_log
            WHERE status = 'active'
              AND start_time >= NOW() - INTERVAL '12 hours'
            ORDER BY start_time DESC
            LIMIT 1
        """)
        row = cur.fetchone()

        if not row:
            return None

        pomodoro_id = row[0]

        # Active event
        cur.execute("""
            SELECT type, started, remaining_seconds
            FROM pomodoro_event
            WHERE pomodoro_id = %s AND finished IS NULL
            ORDER BY id DESC
            LIMIT 1
        """, (pomodoro_id,))
        active = cur.fetchone()

        if not active:
            return None

        # Last known remaining for each type
        cur.execute("""
            SELECT type, remaining_seconds
            FROM pomodoro_event
            WHERE pomodoro_id = %s
            ORDER BY id DESC
        """, (pomodoro_id,))
        all_events = cur.fetchall()

        # Focus
        cur.execute("""
            SELECT ref_type, ref_id, since
            FROM pomodoro_focus_now
            WHERE pomodoro_id = %s
        """, (pomodoro_id,))
        focus = cur.fetchone()

        # Expectations
        cur.execute("SAVEPOINT exp_sp")
        try:
            cur.execute("""
                SELECT ref_type, ref_id, weight, details
                FROM pomodoro_expectation
                WHERE pomodoro_id = %s
                ORDER BY weight DESC
            """, (pomodoro_id,))
            expectations_rows = cur.fetchall()
        except Exception:
            # Older schema without the details column
            cur.execute("ROLLBACK TO SAVEPOINT exp_sp")
            cur.execute("""
                SELECT ref_type, ref_id, weight, NULL
                FROM pomodoro_expectation
                WHERE pomodoro_id = %s
                ORDER BY weight DESC
            """, (pomodoro_id,))
            expectations_rows = cur.fetchall()
    finally:
        if cur:
            cur.close()
        if conn:
            conn.close()

    # Build remaining map: last seen remaining per type
    remaining_map = {"study": STUDY_SECONDS, "rest": REST_SECONDS}
    seen = set()
    for ev_type, ev_remaining in all_events:
        if ev_type not in seen and ev_remaining is not None:
            remaining_map[ev_type] = ev_remaining
            seen.add(ev_type)

    active_type, active_started, active_remaining_db = active
    elapsed = int((now() - active_started).total_seconds())
    active_remaining_now = max(0, (active_remaining_db or 0) - elapsed)

    # The inactive type shows its last stored remaining
    study_remaining = active_remaining_now if active_type == "study" else remaining_map["study"]
    rest_remaining = active_remaining_now if active_type == "rest" else remaining_map["rest"]

    return {
        "pomodoro_id": pomodoro_id,
        "focus_now": {
            "ref_type": focus[0],
            "ref_id": focus[1],
            "since": focus[2]
        } if focus else None,
        "active_type": active_type,
        "study_remaining": study_remaining,
        "rest_remaining": rest_remaining,
        "active_started": active_started.isoformat(),
        "expectations": [
            {"ref_type": r[0], "ref_id": r[1], "weight": r[2], "details": r[3]}
            for r in expectations_rows
        ]
    }


@router.get("/today")
def todays_pomodoros():
    today = local_today()

    conn = cur = None
    try:
        conn = _connect()
        cur = conn.cursor()
        # start_time is stored as timestamptz; compare in the user's local day
        cur.execute("""
            SELECT
                id,
                start_time,
                end_time,
                status
            FROM pomodoro_log
            WHERE (start_time AT TIME ZONE %s)::date = %s
              AND status = 'ended'
            ORDER BY start_time DESC;
        """, (LOCAL_TZ_NAME, today))
        rows = cur.fetchall()
    finally:
        if cur:
            cur.close()
        if conn:
            conn.close()

    return [
        {
            "pomodoro_id": r[0],
            "start_time": r[1],
            "end_time": r[2],
            "status": r[3]
        }
        for r in rows
    ]

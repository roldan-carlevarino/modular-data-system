import os

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel
import psycopg2

from routers.tz import local_today


router: APIRouter = APIRouter(prefix="/weight", tags=["Weight"])


class WeightEventPayload(BaseModel):
    weight: float


def _ensure_weight_table(cur):
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS weight_log (
            id SERIAL PRIMARY KEY,
            date DATE NOT NULL,
            weight NUMERIC(5, 1) NOT NULL,
            created_at TIMESTAMPTZ DEFAULT NOW()
        )
        """
    )
    # Older deployments predate created_at (used to pick the latest entry of a day)
    cur.execute("ALTER TABLE weight_log ADD COLUMN IF NOT EXISTS created_at TIMESTAMPTZ DEFAULT NOW()")
    # Older deployments stored whole kilograms only
    cur.execute(
        """
        DO $$
        BEGIN
            IF (SELECT data_type FROM information_schema.columns
                WHERE table_name = 'weight_log' AND column_name = 'weight') = 'integer' THEN
                ALTER TABLE weight_log ALTER COLUMN weight TYPE NUMERIC(5, 1);
            END IF;
        END $$;
        """
    )


@router.get("/today")
def get_today_weight():
    today = local_today()

    conn = None
    cur = None

    try:
        conn = psycopg2.connect(os.getenv("TASKS_URL"), sslmode="require")
        cur = conn.cursor()
        _ensure_weight_table(cur)
        conn.commit()

        cur.execute(
            """
            SELECT weight
            FROM weight_log
            WHERE date = %s
            ORDER BY created_at DESC NULLS LAST
            LIMIT 1
            """,
            (today,),
        )

        row = cur.fetchone()
        current_weight = float(row[0]) if row and row[0] is not None else 0

        return {
            "date": today.isoformat(),
            "weight": current_weight,
        }
    except Exception as e:
        raise HTTPException(500, f"Failed to load weight: {str(e)}")
    finally:
        if cur:
            cur.close()
        if conn:
            conn.close()


@router.post("/new")
def add_new_weight(payload: WeightEventPayload):
    today = local_today()

    conn = None
    cur = None

    try:
        weight = round(float(payload.weight), 1)
        if not 0 < weight < 1000:
            raise HTTPException(400, "weight must be between 0 and 1000 kg")

        conn = psycopg2.connect(os.getenv("TASKS_URL"), sslmode="require")
        cur = conn.cursor()
        _ensure_weight_table(cur)

        cur.execute(
            """
            INSERT INTO weight_log (date, weight)
            VALUES (%s, %s)
            """,
            (today, weight),
        )

        from agent_events import emit as emit_agent_event
        emit_agent_event(cur, "weight_logged", {"weight": float(weight)})
        conn.commit()

        return {
            "status": "success",
            "date": today.isoformat(),
            "weight": weight,
        }
    except HTTPException:
        if conn:
            conn.rollback()
        raise
    except Exception as e:
        if conn:
            conn.rollback()
        raise HTTPException(500, f"Failed to add weight: {str(e)}")
    finally:
        if cur:
            cur.close()
        if conn:
            conn.close()


__all__ = ["router"]
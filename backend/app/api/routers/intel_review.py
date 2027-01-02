"""Spaced-repetition review for Intel (FSRS scheduling).

Cards come from three sources:
  parsed  cloze / :::card syntax inside a block (synced on every block save)
  enroll  one whole-block recall card, opt-in per block or concept subtree
  llm     generated automatically for every block by the local knowledge worker
          (Ollama) or, when it's offline, by OpenAI. Regenerated when the block
          changes (debounced); still-valid questions keep their history, the rest
          are 'retired'. Leeches are rewritten by the LLM.

Statuses: active | pending | suspended | leech | orphaned | retired (parsed card whose
syntax was removed from the block; kept for history, revived if it returns).
"""
import json
import os
import threading
import time
from datetime import datetime, timedelta, timezone
from typing import List, Optional

import psycopg2
import psycopg2.extras
from fastapi import APIRouter, BackgroundTasks, Body, HTTPException, Query
from fsrs import Card, Rating, Scheduler, State

import intel_cards
from agent_events import emit as emit_agent_event
from routers.tz import LOCAL_TZ, LOCAL_TZ_NAME, local_now

router = APIRouter(prefix="/knowledge", tags=["Knowledge Review"])

LEECH_LAPSES = 6
REQUEUE_WINDOW = timedelta(minutes=20)
JOB_LEASE_MINUTES = 15
DAY_START_HOUR = 4
MAX_LLM_CARDS = 12
AUTOGEN_DELAY = timedelta(minutes=int(os.getenv("CARDS_AUTOGEN_DELAY_MIN", "10")))
AUTOGEN_POLL_SEC = int(os.getenv("CARDS_AUTOGEN_POLL_SEC", "60"))
BACKFILL_EVERY = timedelta(hours=1)
WORKER_OFFLINE_SEC = int(os.getenv("CARDS_WORKER_OFFLINE_SEC", "300"))
OPENAI_CARDS_MODEL = os.getenv("CARDS_OPENAI_MODEL", "gpt-4o-mini")
FALLBACK_WORKER_ID = "openai"
DRAIN_MAX_JOBS = 25
_drain_lock = threading.Lock()
DEFAULT_SETTINGS = {"desired_retention": 0.9, "new_per_day": 10, "max_reviews": 200}
CARD_COLS = ("id, block_id, card_key, kind, source, status, prompt_md, answer_md, "
             "state, step, stability, difficulty, due, last_review, reps, lapses")


def _conn():
    return psycopg2.connect(os.getenv("TASKS_URL"), sslmode="require")


def _dict_cur(conn):
    return conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)


def migrate():
    conn = _conn()
    try:
        cur = conn.cursor()
        cur.execute("""
            CREATE TABLE IF NOT EXISTS knowledge_card (
                id SERIAL PRIMARY KEY,
                block_id INTEGER NOT NULL REFERENCES knowledge_blocks(id) ON DELETE CASCADE,
                card_key TEXT NOT NULL,
                kind TEXT NOT NULL,
                source TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'active',
                prompt_md TEXT NOT NULL DEFAULT '',
                answer_md TEXT NOT NULL DEFAULT '',
                content_hash TEXT,
                state SMALLINT NOT NULL DEFAULT 1,
                step SMALLINT DEFAULT 0,
                stability DOUBLE PRECISION,
                difficulty DOUBLE PRECISION,
                due TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                last_review TIMESTAMPTZ,
                first_review TIMESTAMPTZ,
                reps INTEGER NOT NULL DEFAULT 0,
                lapses INTEGER NOT NULL DEFAULT 0,
                created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                UNIQUE (block_id, card_key)
            )
        """)
        cur.execute("CREATE INDEX IF NOT EXISTS knowledge_card_due_idx ON knowledge_card(status, due)")
        cur.execute("""
            CREATE TABLE IF NOT EXISTS knowledge_review_log (
                id BIGSERIAL PRIMARY KEY,
                card_id INTEGER NOT NULL REFERENCES knowledge_card(id) ON DELETE CASCADE,
                rating SMALLINT NOT NULL,
                reviewed_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                duration_ms INTEGER,
                client TEXT,
                state_before SMALLINT,
                stability_after DOUBLE PRECISION,
                difficulty_after DOUBLE PRECISION,
                scheduled_days DOUBLE PRECISION
            )
        """)
        cur.execute("CREATE INDEX IF NOT EXISTS knowledge_review_log_ts_idx ON knowledge_review_log(reviewed_at DESC)")
        cur.execute("CREATE INDEX IF NOT EXISTS knowledge_review_log_card_idx ON knowledge_review_log(card_id)")
        cur.execute("""
            CREATE TABLE IF NOT EXISTS knowledge_card_job (
                id SERIAL PRIMARY KEY,
                block_id INTEGER NOT NULL REFERENCES knowledge_blocks(id) ON DELETE CASCADE,
                status TEXT NOT NULL DEFAULT 'pending',
                worker_id TEXT,
                attempts INTEGER NOT NULL DEFAULT 0,
                claimed_at TIMESTAMPTZ,
                finished_at TIMESTAMPTZ,
                created_count INTEGER,
                error TEXT,
                created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            )
        """)
        cur.execute("CREATE INDEX IF NOT EXISTS knowledge_card_job_status_idx ON knowledge_card_job(status, id)")
        cur.execute("""
            ALTER TABLE knowledge_card_job
                ADD COLUMN IF NOT EXISTS not_before TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                ADD COLUMN IF NOT EXISTS priority SMALLINT NOT NULL DEFAULT 0,
                ADD COLUMN IF NOT EXISTS content_hash TEXT
        """)
        # Content hash each block's AI cards were last generated from.
        cur.execute("""
            CREATE TABLE IF NOT EXISTS knowledge_card_gen (
                block_id INTEGER PRIMARY KEY REFERENCES knowledge_blocks(id) ON DELETE CASCADE,
                content_hash TEXT NOT NULL,
                generated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            )
        """)
        cur.execute("""
            CREATE TABLE IF NOT EXISTS knowledge_review_settings (
                id SMALLINT PRIMARY KEY DEFAULT 1 CHECK (id = 1),
                desired_retention DOUBLE PRECISION NOT NULL DEFAULT 0.9,
                new_per_day INTEGER NOT NULL DEFAULT 10,
                max_reviews INTEGER NOT NULL DEFAULT 200
            )
        """)
        cur.execute("INSERT INTO knowledge_review_settings (id) VALUES (1) ON CONFLICT DO NOTHING")
        cur.execute("""
            CREATE TABLE IF NOT EXISTS knowledge_worker_heartbeat (
                worker_id TEXT PRIMARY KEY,
                last_seen TIMESTAMPTZ NOT NULL DEFAULT NOW()
            )
        """)
        # AI cards no longer need approval.
        cur.execute("UPDATE knowledge_card SET status = 'active' WHERE source = 'llm' AND status = 'pending'")
        backfill_jobs(cur)
        conn.commit()
    finally:
        conn.close()


# ---------- card sync (called from intel.py on block create/update) ----------

def sync_block_cards(cur, block_id, content):
    """Upsert parsed cards for a block and refresh its whole-block card.
    Runs inside the caller's transaction; review history is preserved."""
    cur = cur.connection.cursor()  # positional rows, whatever cursor the caller uses
    parsed = intel_cards.parse_block_cards(content)
    cur.execute("SELECT card_key, status, source FROM knowledge_card WHERE block_id = %s", (block_id,))
    existing = {r[0]: (r[1], r[2]) for r in cur.fetchall()}

    for key, card in parsed.items():
        h = intel_cards.content_hash(card["prompt_md"], card["answer_md"])
        cur.execute("""
            INSERT INTO knowledge_card (block_id, card_key, kind, source, prompt_md, answer_md, content_hash)
            VALUES (%s, %s, %s, 'parsed', %s, %s, %s)
            ON CONFLICT (block_id, card_key) DO UPDATE SET
                kind = EXCLUDED.kind,
                prompt_md = EXCLUDED.prompt_md,
                answer_md = EXCLUDED.answer_md,
                content_hash = EXCLUDED.content_hash,
                status = CASE WHEN knowledge_card.status = 'orphaned' THEN 'active'
                              ELSE knowledge_card.status END,
                updated_at = NOW()
            WHERE knowledge_card.source = 'parsed'
        """, (block_id, key, card["kind"], card["prompt_md"], card["answer_md"], h))

    gone = [k for k, (status, source) in existing.items()
            if source == "parsed" and k not in parsed and status != "orphaned"]
    if gone:
        cur.execute("""
            UPDATE knowledge_card SET status = 'orphaned', updated_at = NOW()
            WHERE block_id = %s AND card_key = ANY(%s)
        """, (block_id, gone))

    if "block" in existing:
        _refresh_block_card(cur, block_id, content)
    maybe_autogen(cur, block_id, content)
    return len(parsed)


# ---------- automatic AI generation ----------

def source_hash(content):
    return intel_cards.content_hash(intel_cards.strip_notes(content or "").strip())


def _enqueue(cur, block_id, not_before=None, priority=0):
    """Queue (or re-time) a generation job. not_before=None means 'as soon as
    possible'; a later not_before debounces bursts of edits into one job."""
    if not_before is None:
        cur.execute("""
            UPDATE knowledge_card_job
            SET not_before = LEAST(not_before, NOW()), priority = GREATEST(priority, %s)
            WHERE block_id = %s AND status = 'pending'
        """, (priority, block_id))
    else:
        cur.execute("""
            UPDATE knowledge_card_job SET not_before = %s, priority = GREATEST(priority, %s)
            WHERE block_id = %s AND status = 'pending'
        """, (not_before, priority, block_id))
    if cur.rowcount:
        return 0
    cur.execute("""
        INSERT INTO knowledge_card_job (block_id, not_before, priority)
        VALUES (%s, COALESCE(%s, NOW()), %s)
    """, (block_id, not_before, priority))
    return 1


def maybe_autogen(cur, block_id, content):
    """Schedule AI cards when the block's text changed since the last generation."""
    if not intel_cards.strip_notes(content or "").strip():
        return
    cur.execute("SELECT content_hash FROM knowledge_card_gen WHERE block_id = %s", (block_id,))
    row = cur.fetchone()
    last = (row["content_hash"] if isinstance(row, dict) else row[0]) if row else None
    if last != source_hash(content):
        _enqueue(cur, block_id, datetime.now(timezone.utc) + AUTOGEN_DELAY, priority=1)


def backfill_jobs(cur):
    """Queue every block that never got AI cards (skips recent failures)."""
    cur.execute("""
        INSERT INTO knowledge_card_job (block_id)
        SELECT b.id FROM knowledge_blocks b
        WHERE COALESCE(TRIM(b.content), '') <> ''
          AND NOT EXISTS (SELECT 1 FROM knowledge_card_gen g WHERE g.block_id = b.id)
          AND NOT EXISTS (
              SELECT 1 FROM knowledge_card_job j
              WHERE j.block_id = b.id
                AND (j.status IN ('pending', 'in_progress')
                     OR (j.status = 'failed' AND j.finished_at > NOW() - INTERVAL '1 day'))
          )
        ORDER BY b.id
    """)
    return cur.rowcount


def _block_meta(cur, block_id):
    cur.execute("""
        SELECT b.content, b.name, c.name
        FROM knowledge_blocks b JOIN knowledge_concepts c ON c.id = b.concept_id
        WHERE b.id = %s
    """, (block_id,))
    return cur.fetchone()


def _refresh_block_card(cur, block_id, content=None):
    meta = _block_meta(cur, block_id)
    if not meta:
        return
    body = content if content is not None else meta[0]
    title = meta[1] or _title_of(body)
    card = intel_cards.block_card(body, title, meta[2])
    cur.execute("""
        UPDATE knowledge_card SET prompt_md = %s, answer_md = %s, content_hash = %s, updated_at = NOW()
        WHERE block_id = %s AND card_key = 'block'
    """, (card["prompt_md"], card["answer_md"],
          intel_cards.content_hash(card["prompt_md"], card["answer_md"]), block_id))


def _title_of(content):
    for line in intel_cards.strip_notes(content).splitlines():
        s = line.strip()
        if s.startswith("# ") and not s.startswith("##"):
            return s[2:].strip() or None
    return None


# ---------- FSRS glue (pure) ----------

def _aware(dt):
    if dt is None:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def to_fsrs(row):
    return Card(
        card_id=row["id"],
        state=State(row["state"] or 1),
        step=row.get("step"),
        stability=row.get("stability"),
        difficulty=row.get("difficulty"),
        due=_aware(row["due"]),
        last_review=_aware(row.get("last_review")),
    )


def make_scheduler(desired_retention=0.9, fuzz=True):
    return Scheduler(desired_retention=float(desired_retention), enable_fuzzing=fuzz)


def preview_intervals(scheduler, row, now):
    """Seconds until next due for each rating, to label the grade buttons."""
    card = to_fsrs(row)
    return {int(r): max(0, int((scheduler.review_card(card, r, now)[0].due - now).total_seconds()))
            for r in Rating}


def apply_review(scheduler, row, rating, now):
    """Return (updates dict, log dict) for grading `row` with `rating`."""
    card = to_fsrs(row)
    new, _ = scheduler.review_card(card, Rating(rating), now)
    lapse = rating == Rating.Again and card.state == State.Review
    updates = {
        "state": int(new.state), "step": new.step, "stability": new.stability,
        "difficulty": new.difficulty, "due": new.due, "last_review": new.last_review,
        "reps": (row.get("reps") or 0) + 1,
        "lapses": (row.get("lapses") or 0) + (1 if lapse else 0),
    }
    log = {
        "state_before": int(card.state), "stability_after": new.stability,
        "difficulty_after": new.difficulty,
        "scheduled_days": (new.due - now).total_seconds() / 86400,
    }
    return updates, log, lapse


def retrievability(scheduler, row, now):
    if not row.get("reps"):
        return None
    return scheduler.get_card_retrievability(to_fsrs(row), now)


def interleave(rows, key="concept_id"):
    """Round-robin across concepts, preserving each concept's order."""
    buckets, order = {}, []
    for r in rows:
        k = r.get(key)
        if k not in buckets:
            buckets[k] = []
            order.append(k)
        buckets[k].append(r)
    out = []
    while any(buckets.values()):
        for k in order:
            if buckets[k]:
                out.append(buckets[k].pop(0))
    return out


def merge_new(reviews, new_cards, every=4):
    """Spread new cards through the review list (one every `every` reviews)."""
    if not reviews:
        return list(new_cards)
    out, new_iter = [], iter(new_cards)
    for i, r in enumerate(reviews, start=1):
        out.append(r)
        if i % every == 0:
            n = next(new_iter, None)
            if n is not None:
                out.append(n)
    out.extend(new_iter)
    return out


def day_start(now_local=None):
    now_local = now_local or local_now()
    d = (now_local - timedelta(hours=DAY_START_HOUR)).date()
    return datetime(d.year, d.month, d.day, DAY_START_HOUR, tzinfo=LOCAL_TZ)


# ---------- helpers ----------

def _settings(cur):
    cur.execute("SELECT desired_retention, new_per_day, max_reviews FROM knowledge_review_settings WHERE id = 1")
    r = cur.fetchone()
    if not r:
        return dict(DEFAULT_SETTINGS)
    if isinstance(r, dict):
        return dict(r)
    return {"desired_retention": r[0], "new_per_day": r[1], "max_reviews": r[2]}


def _scope_sql(concept_id, project_id, alias="b"):
    """WHERE fragment + params restricting blocks to a concept subtree/project."""
    clauses, params = [], []
    if concept_id is not None:
        clauses.append(f"""{alias}.concept_id IN (
            WITH RECURSIVE t AS (
                SELECT id FROM knowledge_concepts WHERE id = %s
                UNION ALL
                SELECT c.id FROM knowledge_concepts c JOIN t ON c.parent_concept_id = t.id
            ) SELECT id FROM t)""")
        params.append(concept_id)
    if project_id is not None:
        clauses.append(f"""EXISTS (SELECT 1 FROM knowledge_block_projects bp
                                  WHERE bp.block_id = {alias}.id AND bp.project_id = %s)""")
        params.append(project_id)
    return (" AND " + " AND ".join(clauses)) if clauses else "", params


def _card_out(row, intervals=None):
    out = {k: row[k] for k in ("id", "block_id", "card_key", "kind", "source", "status",
                               "prompt_md", "answer_md", "state", "reps", "lapses")}
    out["due"] = row["due"].isoformat() if row.get("due") else None
    for k in ("concept_id", "concept_name", "block_title"):
        if k in row:
            out[k] = row[k]
    if intervals is not None:
        out["intervals"] = intervals
    return out


def _err(msg, e):
    return HTTPException(500, f"{msg}: {e}")


# ---------- review session ----------

@router.get("/review/queue")
def review_queue(concept_id: Optional[int] = None, project_id: Optional[int] = None,
                 limit: int = Query(100, ge=1, le=500)):
    conn = _conn()
    try:
        cur = _dict_cur(conn)
        settings = _settings(cur)
        scope, params = _scope_sql(concept_id, project_id)
        now = datetime.now(timezone.utc)
        base = f"""
            SELECT k.{CARD_COLS.replace(', ', ', k.')}, b.concept_id, c.name AS concept_name,
                   COALESCE(b.name, '') AS block_title
            FROM knowledge_card k
            JOIN knowledge_blocks b ON b.id = k.block_id
            JOIN knowledge_concepts c ON c.id = b.concept_id
            WHERE k.status = 'active' {scope}
        """
        max_reviews = min(limit, int(settings["max_reviews"]))
        cur.execute(base + " AND k.reps > 0 AND k.due <= %s ORDER BY k.due LIMIT %s",
                    params + [now, max_reviews])
        due_rows = cur.fetchall()

        cur.execute("SELECT COUNT(*) AS n FROM knowledge_card WHERE first_review >= %s", (day_start(),))
        introduced = cur.fetchone()["n"]
        new_budget = max(0, int(settings["new_per_day"]) - introduced)
        new_rows = []
        if new_budget:
            # New cards wait until the prerequisite block's cards have graduated
            # to the Review state (new, learning and relearning cards block).
            cur.execute(base + """
                AND k.reps = 0
                AND NOT EXISTS (
                    SELECT 1 FROM knowledge_card pc
                    WHERE pc.block_id = b.depends_on_block_id AND pc.status = 'active'
                      AND pc.state <> 2
                )
                ORDER BY b.concept_id, b.position NULLS LAST, b.id, k.card_key
                LIMIT %s
            """, params + [new_budget])
            new_rows = cur.fetchall()

        cur.execute(f"""
            SELECT COUNT(*) FILTER (WHERE k.reps > 0 AND k.due <= %s) AS due,
                   COUNT(*) FILTER (WHERE k.reps = 0) AS new
            FROM knowledge_card k JOIN knowledge_blocks b ON b.id = k.block_id
            WHERE k.status = 'active' {scope}
        """, [now] + params)
        totals = cur.fetchone()

        learning = [r for r in due_rows if r["state"] != State.Review]
        review = [r for r in due_rows if r["state"] == State.Review]
        ordered = learning + merge_new(interleave(review), interleave(new_rows))
        sched = make_scheduler(settings["desired_retention"], fuzz=False)
        cards = [_card_out(r, preview_intervals(sched, r, now)) for r in ordered[:limit]]
        return {
            "cards": cards,
            "due_total": totals["due"],
            "new_total": totals["new"],
            "new_today_remaining": new_budget,
            "settings": settings,
        }
    except HTTPException:
        raise
    except Exception as e:
        raise _err("Review queue failed", e)
    finally:
        conn.close()


@router.post("/review/cards/{card_id}/grade")
def grade_card(card_id: int, payload: dict = Body(...)):
    rating = payload.get("rating")
    if rating not in (1, 2, 3, 4):
        raise HTTPException(400, "rating must be 1 (again), 2 (hard), 3 (good) or 4 (easy)")
    duration = payload.get("duration_ms")
    duration = int(duration) if isinstance(duration, (int, float)) and duration >= 0 else None
    client = str(payload.get("client") or "web")[:20]
    conn = _conn()
    try:
        cur = _dict_cur(conn)
        cur.execute(f"SELECT {CARD_COLS} FROM knowledge_card WHERE id = %s FOR UPDATE", (card_id,))
        row = cur.fetchone()
        if not row:
            raise HTTPException(404, "Card not found")
        if row["status"] != "active":
            raise HTTPException(409, f"Card is {row['status']}")
        settings = _settings(cur)
        sched = make_scheduler(settings["desired_retention"])
        now = datetime.now(timezone.utc)
        upd, log, lapse = apply_review(sched, row, rating, now)
        status = "leech" if upd["lapses"] >= LEECH_LAPSES else "active"
        cur.execute("""
            UPDATE knowledge_card SET state = %s, step = %s, stability = %s, difficulty = %s,
                   due = %s, last_review = %s, reps = %s, lapses = %s, status = %s,
                   first_review = COALESCE(first_review, %s), updated_at = NOW()
            WHERE id = %s
        """, (upd["state"], upd["step"], upd["stability"], upd["difficulty"], upd["due"],
              upd["last_review"], upd["reps"], upd["lapses"], status, now, card_id))
        cur.execute("""
            INSERT INTO knowledge_review_log (card_id, rating, reviewed_at, duration_ms, client,
                state_before, stability_after, difficulty_after, scheduled_days)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
        """, (card_id, rating, now, duration, client, log["state_before"],
              log["stability_after"], log["difficulty_after"], log["scheduled_days"]))
        if status == "leech":
            # Let the LLM rewrite a card that keeps being forgotten.
            _enqueue(cur, row["block_id"], None, priority=2)
        if lapse:
            # Forgetting often means a shaky prerequisite: bring it forward.
            cur.execute("""
                UPDATE knowledge_card pc SET due = LEAST(pc.due, %s)
                FROM knowledge_blocks b
                WHERE b.id = %s AND pc.block_id = b.depends_on_block_id
                  AND pc.status = 'active' AND pc.reps > 0
            """, (now + timedelta(days=1), row["block_id"]))
        emit_agent_event(cur, "card_reviewed", {"card_id": card_id, "block_id": row["block_id"], "rating": rating,
                                                "lapse": lapse, "leech": status == "leech"})
        conn.commit()
        row.update(upd)
        row["status"] = status
        out = _card_out(row)
        out["requeue"] = status == "active" and upd["due"] - now <= REQUEUE_WINDOW
        out["leech"] = status == "leech"
        if out["requeue"]:
            out["intervals"] = preview_intervals(make_scheduler(settings["desired_retention"], False), row, now)
        return out
    except HTTPException:
        conn.rollback()
        raise
    except Exception as e:
        conn.rollback()
        raise _err("Grade failed", e)
    finally:
        conn.close()


@router.get("/review/stats")
def review_stats(background_tasks: BackgroundTasks, concept_id: Optional[int] = None,
                 project_id: Optional[int] = None):
    conn = _conn()
    try:
        cur = _dict_cur(conn)
        scope, params = _scope_sql(concept_id, project_id)
        now = datetime.now(timezone.utc)
        start = day_start()
        cur.execute(f"""
            SELECT COUNT(*) FILTER (WHERE k.status = 'active') AS active,
                   COUNT(*) FILTER (WHERE k.status = 'active' AND k.reps > 0 AND k.due <= %s) AS due_now,
                   COUNT(*) FILTER (WHERE k.status = 'active' AND k.reps = 0) AS new,
                   COUNT(*) FILTER (WHERE k.status = 'pending') AS pending,
                   COUNT(*) FILTER (WHERE k.status = 'leech') AS leeches,
                   COUNT(*) FILTER (WHERE k.status = 'suspended') AS suspended
            FROM knowledge_card k JOIN knowledge_blocks b ON b.id = k.block_id
            WHERE TRUE {scope}
        """, [now] + params)
        counts = dict(cur.fetchone())

        cur.execute(f"""
            SELECT (k.due AT TIME ZONE %s)::date AS d, COUNT(*) AS n
            FROM knowledge_card k JOIN knowledge_blocks b ON b.id = k.block_id
            WHERE k.status = 'active' AND k.reps > 0 AND k.due < %s {scope}
            GROUP BY 1 ORDER BY 1
        """, [LOCAL_TZ_NAME, now + timedelta(days=14)] + params)
        forecast = [{"date": r["d"].isoformat(), "count": r["n"]} for r in cur.fetchall()]

        cur.execute(f"""
            SELECT COUNT(*) FILTER (WHERE l.reviewed_at >= %s) AS today,
                   COALESCE(SUM(l.duration_ms) FILTER (WHERE l.reviewed_at >= %s), 0) AS today_ms,
                   COUNT(*) FILTER (WHERE l.state_before = 2) AS mature,
                   COUNT(*) FILTER (WHERE l.state_before = 2 AND l.rating > 1) AS mature_ok
            FROM knowledge_review_log l
            JOIN knowledge_card k ON k.id = l.card_id
            JOIN knowledge_blocks b ON b.id = k.block_id
            WHERE l.reviewed_at >= %s {scope}
        """, [start, start, now - timedelta(days=30)] + params)
        r = cur.fetchone()
        retention = (r["mature_ok"] / r["mature"]) if r["mature"] else None
        try:
            maybe_drain(cur, background_tasks)
        except psycopg2.Error:
            conn.rollback()
        return {
            **counts,
            "reviewed_today": r["today"],
            "minutes_today": round(r["today_ms"] / 60000, 1),
            "retention_30d": retention,
            "forecast": forecast,
            "settings": _settings(cur),
        }
    except Exception as e:
        raise _err("Stats failed", e)
    finally:
        conn.close()


@router.get("/review/mastery")
def review_mastery(project_id: Optional[int] = None):
    """Per-concept average recall probability (own cards only)."""
    conn = _conn()
    try:
        cur = _dict_cur(conn)
        scope, params = _scope_sql(None, project_id)
        cur.execute(f"""
            SELECT k.id, k.state, k.step, k.stability, k.difficulty, k.due, k.last_review,
                   k.reps, b.concept_id
            FROM knowledge_card k JOIN knowledge_blocks b ON b.id = k.block_id
            WHERE k.status = 'active' {scope}
        """, params)
        rows = cur.fetchall()
        sched = make_scheduler(_settings(cur)["desired_retention"], False)
        now = datetime.now(timezone.utc)
        agg = {}
        for row in rows:
            a = agg.setdefault(row["concept_id"], {"cards": 0, "new": 0, "due": 0, "r_sum": 0.0, "r_n": 0})
            a["cards"] += 1
            rv = retrievability(sched, row, now)
            if rv is None:
                a["new"] += 1
                continue
            a["r_sum"] += rv
            a["r_n"] += 1
            if _aware(row["due"]) <= now:
                a["due"] += 1
        return [{"concept_id": cid, "cards": a["cards"], "new": a["new"], "due": a["due"],
                 "retrievability": (a["r_sum"] / a["r_n"]) if a["r_n"] else None}
                for cid, a in agg.items()]
    except Exception as e:
        raise _err("Mastery failed", e)
    finally:
        conn.close()


@router.get("/review/settings")
def get_settings():
    conn = _conn()
    try:
        return _settings(_dict_cur(conn))
    finally:
        conn.close()


@router.put("/review/settings")
def update_settings(payload: dict = Body(...)):
    fields, values = [], []
    bounds = {"desired_retention": (0.7, 0.99, float), "new_per_day": (0, 200, int),
              "max_reviews": (10, 2000, int)}
    for key, (lo, hi, cast) in bounds.items():
        if key in payload:
            try:
                v = cast(payload[key])
            except (TypeError, ValueError):
                raise HTTPException(400, f"{key} must be a number")
            if not lo <= v <= hi:
                raise HTTPException(400, f"{key} must be between {lo} and {hi}")
            fields.append(f"{key} = %s")
            values.append(v)
    if not fields:
        raise HTTPException(400, "Nothing to update")
    conn = _conn()
    try:
        cur = _dict_cur(conn)
        cur.execute(f"UPDATE knowledge_review_settings SET {', '.join(fields)} WHERE id = 1", values)
        conn.commit()
        return _settings(cur)
    finally:
        conn.close()


# ---------- enrollment & card management ----------

def _block_ids_for(cur, block_ids, concept_id):
    if block_ids:
        return [int(b) for b in block_ids]
    if concept_id is None:
        raise HTTPException(400, "block_ids or concept_id is required")
    scope, params = _scope_sql(int(concept_id), None)
    cur.execute(f"SELECT b.id FROM knowledge_blocks b WHERE TRUE {scope}", params)
    return [r[0] for r in cur.fetchall()]


@router.post("/review/enroll")
def enroll(payload: dict = Body(...)):
    """Create (or reactivate) whole-block recall cards."""
    conn = _conn()
    try:
        cur = conn.cursor()
        ids = _block_ids_for(cur, payload.get("block_ids"), payload.get("concept_id"))
        created = 0
        for bid in ids:
            meta = _block_meta(cur, bid)
            if not meta:
                continue
            card = intel_cards.block_card(meta[0], meta[1] or _title_of(meta[0]), meta[2])
            cur.execute("""
                INSERT INTO knowledge_card (block_id, card_key, kind, source, prompt_md, answer_md, content_hash)
                VALUES (%s, 'block', 'block', 'enroll', %s, %s, %s)
                ON CONFLICT (block_id, card_key) DO UPDATE SET status = 'active', updated_at = NOW()
                WHERE knowledge_card.status = 'suspended'
                RETURNING (xmax = 0)
            """, (bid, card["prompt_md"], card["answer_md"],
                  intel_cards.content_hash(card["prompt_md"], card["answer_md"])))
            r = cur.fetchone()
            created += 1 if r else 0
        conn.commit()
        return {"ok": True, "blocks": len(ids), "enrolled": created}
    except HTTPException:
        raise
    except Exception as e:
        conn.rollback()
        raise _err("Enroll failed", e)
    finally:
        conn.close()


@router.post("/review/unenroll")
def unenroll(payload: dict = Body(...)):
    """Suspend whole-block cards (history kept; enroll again to resume)."""
    conn = _conn()
    try:
        cur = conn.cursor()
        ids = _block_ids_for(cur, payload.get("block_ids"), payload.get("concept_id"))
        cur.execute("""
            UPDATE knowledge_card SET status = 'suspended', updated_at = NOW()
            WHERE card_key = 'block' AND block_id = ANY(%s) AND status = 'active'
        """, (ids,))
        n = cur.rowcount
        conn.commit()
        return {"ok": True, "suspended": n}
    except HTTPException:
        raise
    except Exception as e:
        conn.rollback()
        raise _err("Unenroll failed", e)
    finally:
        conn.close()


@router.get("/cards")
def list_cards(block_id: Optional[int] = None, concept_id: Optional[int] = None,
               project_id: Optional[int] = None, status: Optional[str] = None,
               limit: int = Query(200, ge=1, le=1000)):
    conn = _conn()
    try:
        cur = _dict_cur(conn)
        scope, params = _scope_sql(concept_id, project_id)
        if block_id is not None:
            scope += " AND k.block_id = %s"
            params.append(block_id)
        if status:
            scope += " AND k.status = %s"
            params.append(status)
        cur.execute(f"""
            SELECT k.{CARD_COLS.replace(', ', ', k.')}, b.concept_id, c.name AS concept_name,
                   COALESCE(b.name, '') AS block_title
            FROM knowledge_card k
            JOIN knowledge_blocks b ON b.id = k.block_id
            JOIN knowledge_concepts c ON c.id = b.concept_id
            WHERE TRUE {scope}
            ORDER BY k.block_id, k.kind, k.card_key
            LIMIT %s
        """, params + [limit])
        return [_card_out(r) for r in cur.fetchall()]
    except Exception as e:
        raise _err("List cards failed", e)
    finally:
        conn.close()


@router.patch("/cards/{card_id}")
def update_card(card_id: int, payload: dict = Body(...)):
    """Approve/suspend/reactivate a card; LLM cards can also be edited."""
    conn = _conn()
    try:
        cur = _dict_cur(conn)
        cur.execute("SELECT source, status FROM knowledge_card WHERE id = %s FOR UPDATE", (card_id,))
        row = cur.fetchone()
        if not row:
            raise HTTPException(404, "Card not found")
        fields, values = [], []
        status = payload.get("status")
        if status is not None:
            if status not in ("active", "suspended"):
                raise HTTPException(400, "status must be 'active' or 'suspended'")
            if row["status"] == "orphaned":
                raise HTTPException(409, "Orphaned cards come back when their syntax returns to the block")
            fields.append("status = %s")
            values.append(status)
            if row["status"] == "leech" and status == "active":
                fields.append("lapses = 0")
        for key in ("prompt_md", "answer_md"):
            if key in payload:
                if row["source"] not in ("llm", "agent"):
                    raise HTTPException(400, "Only AI or agent cards can be edited here; edit the block instead")
                text = str(payload[key] or "").strip()
                if not text:
                    raise HTTPException(400, f"{key} cannot be empty")
                fields.append(f"{key} = %s")
                values.append(text[:4000])
        if not fields:
            raise HTTPException(400, "Nothing to update")
        cur.execute(f"UPDATE knowledge_card SET {', '.join(fields)}, updated_at = NOW() WHERE id = %s",
                    values + [card_id])
        conn.commit()
        return {"ok": True}
    except HTTPException:
        conn.rollback()
        raise
    except Exception as e:
        conn.rollback()
        raise _err("Update card failed", e)
    finally:
        conn.close()


@router.delete("/cards/{card_id}")
def delete_card(card_id: int):
    """Delete an AI or agent card (parsed/enrolled cards are suspended instead)."""
    conn = _conn()
    try:
        cur = conn.cursor()
        cur.execute("DELETE FROM knowledge_card WHERE id = %s AND source IN ('llm', 'agent')", (card_id,))
        if cur.rowcount == 0:
            raise HTTPException(404, "AI or agent card not found")
        conn.commit()
        return {"ok": True}
    except HTTPException:
        raise
    except Exception as e:
        conn.rollback()
        raise _err("Delete card failed", e)
    finally:
        conn.close()


# ---------- LLM generation ----------
# Jobs are processed by the local knowledge worker (Ollama on the Mac). When it
# hasn't polled for CARDS_WORKER_OFFLINE_SEC and OPENAI_API_KEY is set, the
# backend drains the same queue itself with OpenAI.

def _heartbeat(cur, worker_id):
    cur.execute("""
        INSERT INTO knowledge_worker_heartbeat (worker_id, last_seen) VALUES (%s, NOW())
        ON CONFLICT (worker_id) DO UPDATE SET last_seen = NOW()
    """, (worker_id,))


def _local_worker_online(cur):
    cur.execute("""
        SELECT EXISTS (SELECT 1 FROM knowledge_worker_heartbeat
                       WHERE last_seen > NOW() - make_interval(secs => %s))
    """, (WORKER_OFFLINE_SEC,))
    row = cur.fetchone()
    return bool(row[0] if not isinstance(row, dict) else list(row.values())[0])


def _use_openai_fallback(cur):
    return bool(os.getenv("OPENAI_API_KEY")) and not _local_worker_online(cur)


def _claim_job(cur, worker_id):
    """Lease the next pending (or abandoned) job and build its prompt."""
    cur.execute("""
        WITH nxt AS (
            SELECT id FROM knowledge_card_job
            WHERE (status = 'pending' AND not_before <= NOW())
               OR (status = 'in_progress' AND claimed_at < NOW() - make_interval(mins => %s))
            ORDER BY priority DESC, id
            FOR UPDATE SKIP LOCKED
            LIMIT 1
        )
        UPDATE knowledge_card_job j
        SET status = 'in_progress', worker_id = %s, attempts = j.attempts + 1, claimed_at = NOW()
        FROM nxt WHERE j.id = nxt.id
        RETURNING j.id, j.block_id
    """, (JOB_LEASE_MINUTES, worker_id))
    job = cur.fetchone()
    if not job:
        return None
    cur.execute("""
        SELECT b.content, b.name, b.block_type, c.name AS concept_name
        FROM knowledge_blocks b JOIN knowledge_concepts c ON c.id = b.concept_id
        WHERE b.id = %s
    """, (job["block_id"],))
    block = cur.fetchone()
    cur.execute("""
        SELECT source, status, prompt_md, answer_md FROM knowledge_card
        WHERE block_id = %s AND status NOT IN ('retired', 'orphaned')
        ORDER BY id
    """, (job["block_id"],))
    cards = cur.fetchall()
    cur.execute("""
        SELECT k.prompt_md, k.answer_md
        FROM knowledge_blocks current_block
        JOIN knowledge_blocks related_block ON related_block.concept_id = current_block.concept_id
                                             AND related_block.id <> current_block.id
        JOIN knowledge_card k ON k.block_id = related_block.id
        WHERE current_block.id = %s AND k.status = 'active'
        ORDER BY ABS(COALESCE(related_block.position, 0) - COALESCE(current_block.position, 0)),
                 related_block.id, k.id
        LIMIT 15
    """, (job["block_id"],))
    related_cards = cur.fetchall()
    content = intel_cards.render_cloze(intel_cards.strip_notes(block["content"] or ""))
    cur.execute("UPDATE knowledge_card_job SET content_hash = %s WHERE id = %s",
                (source_hash(block["content"]), job["id"]))
    out = {
        "id": job["id"],
        "block_id": job["block_id"],
        "concept_name": block["concept_name"],
        "block_title": block["name"] or _title_of(block["content"] or ""),
        "block_type": block["block_type"],
        "content": content,
        "current_cards": [{"question": c["prompt_md"], "answer": c["answer_md"]} for c in cards
                          if c["source"] == "llm" and c["status"] != "leech"][:MAX_LLM_CARDS],
        "failed_cards": [c["prompt_md"] for c in cards if c["source"] == "llm" and c["status"] == "leech"][:10],
        "existing_prompts": [c["prompt_md"] for c in cards if c["source"] != "llm"][:20],
        "related_cards": [{"question": c["prompt_md"], "answer": c["answer_md"]} for c in related_cards],
        "max_cards": max(2, min(MAX_LLM_CARDS, len(content) // 350 + 2)),
    }
    out["system_prompt"] = intel_cards.CARDS_SYSTEM_PROMPT
    out["prompt"] = intel_cards.build_cards_prompt(out)
    return out


def _store_result(cur, job_id, raw_cards):
    """Apply a generated card set for the job's block. Questions the LLM kept
    verbatim keep their review history; AI cards it dropped are retired."""
    cur.execute("""
        SELECT block_id, content_hash FROM knowledge_card_job
        WHERE id = %s AND status = 'in_progress' FOR UPDATE
    """, (job_id,))
    row = cur.fetchone()
    if not row:
        raise HTTPException(409, "Job is not in progress")
    block_id, gen_hash = (row["block_id"], row["content_hash"]) if isinstance(row, dict) else row
    cards = clean_llm_cards(raw_cards)
    cur.execute("""
        SELECT c.id FROM knowledge_concepts c JOIN knowledge_blocks b ON b.concept_id = c.id
        WHERE b.id = %s FOR UPDATE OF c
    """, (block_id,))
    cur.execute("""
        SELECT k.block_id, k.card_key, k.source, k.prompt_md, k.answer_md
        FROM knowledge_card k JOIN knowledge_blocks b ON b.id = k.block_id
        JOIN knowledge_blocks current_block ON current_block.concept_id = b.concept_id
        WHERE current_block.id = %s AND (k.block_id = %s OR k.status = 'active')
    """, (block_id, block_id))
    related = cur.fetchall()
    existing_keys = {c["card_key"] for c in related if c["block_id"] == block_id}
    other_content = {intel_cards.card_content_key(c["prompt_md"], c["answer_md"])
                     for c in related if c["block_id"] != block_id or c["source"] != "llm"}
    cards = [c for c in cards if c["key"] in existing_keys
             or intel_cards.card_content_key(c["question"], c["answer"]) not in other_content]
    created = kept = retired = 0
    for c in cards:
        cur.execute("""
            INSERT INTO knowledge_card (block_id, card_key, kind, source, status, prompt_md, answer_md, content_hash)
            VALUES (%s, %s, 'qa', 'llm', 'active', %s, %s, %s)
            ON CONFLICT (block_id, card_key) DO UPDATE SET
                prompt_md = EXCLUDED.prompt_md,
                answer_md = EXCLUDED.answer_md,
                content_hash = EXCLUDED.content_hash,
                status = CASE WHEN knowledge_card.status IN ('retired', 'pending') THEN 'active'
                              ELSE knowledge_card.status END,
                updated_at = NOW()
            WHERE knowledge_card.source = 'llm'
            RETURNING (xmax = 0) AS inserted
        """, (block_id, c["key"], c["question"], c["answer"],
              intel_cards.content_hash(c["question"], c["answer"])))
        r = cur.fetchone()
        if r is not None:
            inserted = r["inserted"] if isinstance(r, dict) else r[0]
            created += 1 if inserted else 0
            kept += 0 if inserted else 1
    # An empty answer may just be a bad generation: never wipe existing cards for it.
    if cards:
        cur.execute("""
            UPDATE knowledge_card SET status = 'retired', updated_at = NOW()
            WHERE block_id = %s AND source = 'llm' AND NOT (card_key = ANY(%s))
              AND status IN ('active', 'pending', 'leech')
        """, (block_id, [c["key"] for c in cards]))
        retired = cur.rowcount
    if gen_hash:
        cur.execute("""
            INSERT INTO knowledge_card_gen (block_id, content_hash, generated_at) VALUES (%s, %s, NOW())
            ON CONFLICT (block_id) DO UPDATE SET content_hash = EXCLUDED.content_hash, generated_at = NOW()
        """, (block_id, gen_hash))
    cur.execute("""
        UPDATE knowledge_card_job SET status = 'done', finished_at = NOW(), created_count = %s, error = NULL
        WHERE id = %s
    """, (created, job_id))
    return {"created": created, "kept": kept, "retired": retired}


def _fail_job(job_id, error):
    conn = _conn()
    try:
        cur = conn.cursor()
        cur.execute("""
            UPDATE knowledge_card_job SET status = 'failed', finished_at = NOW(), error = %s
            WHERE id = %s AND status = 'in_progress'
        """, (str(error or "unknown error")[:1000], job_id))
        conn.commit()
    finally:
        conn.close()


def _claimable_jobs(cur):
    cur.execute("""
        SELECT EXISTS (SELECT 1 FROM knowledge_card_job
                       WHERE (status = 'pending' AND not_before <= NOW())
                          OR (status = 'in_progress' AND claimed_at < NOW() - make_interval(mins => %s)))
    """, (JOB_LEASE_MINUTES,))
    row = cur.fetchone()
    return bool(row[0] if not isinstance(row, dict) else list(row.values())[0])


def maybe_drain(cur, background_tasks):
    """Hand ready jobs to OpenAI when the local worker is offline."""
    if _use_openai_fallback(cur) and _claimable_jobs(cur):
        background_tasks.add_task(drain_with_openai)
        return True
    return False


def openai_cards(system_prompt, prompt):
    from openai import OpenAI
    client = OpenAI(api_key=os.getenv("OPENAI_API_KEY"), timeout=90)
    response = client.chat.completions.create(
        model=OPENAI_CARDS_MODEL,
        messages=[{"role": "system", "content": system_prompt},
                  {"role": "user", "content": prompt}],
        temperature=0.2,
        response_format={"type": "json_object"},
    )
    return json.loads(response.choices[0].message.content or "{}")


def drain_with_openai(max_jobs=DRAIN_MAX_JOBS):
    """Process queued jobs with OpenAI while the local worker is offline.
    Runs as a background task; stops as soon as the Mac comes back."""
    if not _drain_lock.acquire(blocking=False):
        return 0
    done = 0
    try:
        while done < max_jobs:
            conn = _conn()
            try:
                cur = _dict_cur(conn)
                job = _claim_job(cur, FALLBACK_WORKER_ID) if _use_openai_fallback(cur) else None
                conn.commit()
            finally:
                conn.close()
            if not job:
                break
            try:
                out = openai_cards(job["system_prompt"], job["prompt"])
                cards = out.get("cards") if isinstance(out, dict) else out
                conn = _conn()
                try:
                    _store_result(_dict_cur(conn), job["id"], cards)
                    conn.commit()
                finally:
                    conn.close()
            except Exception as e:
                print(f"[intel_review] OpenAI fallback failed for job {job['id']}: {e}")
                _fail_job(job["id"], f"openai: {e}")
            done += 1
        return done
    finally:
        _drain_lock.release()


# ---------- background scheduler ----------
# The local worker polls on its own; this loop covers the Mac being off, so
# cards get generated even if nobody opens the dashboard.

_scheduler = {"started": False, "last_backfill": None}


def autogen_tick(now=None):
    """One scheduler pass: re-queue blocks missing AI cards (hourly) and hand
    ready jobs to OpenAI while the local worker is offline."""
    now = now or datetime.now(timezone.utc)
    conn = _conn()
    try:
        cur = _dict_cur(conn)
        last = _scheduler["last_backfill"]
        if last is None or now - last >= BACKFILL_EVERY:
            backfill_jobs(cur)
            _scheduler["last_backfill"] = now
        ready = _use_openai_fallback(cur) and _claimable_jobs(cur)
        conn.commit()
    finally:
        conn.close()
    return drain_with_openai() if ready else 0


def start_autogen_loop():
    if _scheduler["started"] or AUTOGEN_POLL_SEC <= 0:
        return
    _scheduler["started"] = True

    def run():
        while True:
            time.sleep(AUTOGEN_POLL_SEC)
            try:
                autogen_tick()
            except Exception as e:
                print(f"[intel_review] autogen tick failed: {e}")

    threading.Thread(target=run, name="intel-cards-autogen", daemon=True).start()


@router.post("/cards/generate")
def enqueue_generation(background_tasks: BackgroundTasks, payload: dict = Body(...)):
    """Regenerate AI cards now (normally this happens automatically)."""
    conn = _conn()
    try:
        cur = conn.cursor()
        ids = _block_ids_for(cur, payload.get("block_ids"), payload.get("concept_id"))
        for bid in ids:
            _enqueue(cur, bid, None, priority=1)
        enqueued = len(ids)
        conn.commit()
        fallback = maybe_drain(cur, background_tasks)
        return {"ok": True, "enqueued": enqueued, "blocks": len(ids),
                "provider": "openai" if fallback else "local"}
    except HTTPException:
        raise
    except Exception as e:
        conn.rollback()
        raise _err("Enqueue failed", e)
    finally:
        conn.close()


@router.get("/cards/jobs")
def generation_jobs(background_tasks: BackgroundTasks):
    conn = _conn()
    try:
        cur = _dict_cur(conn)
        cur.execute("""
            SELECT CASE WHEN status = 'pending' AND not_before > NOW() THEN 'scheduled' ELSE status END AS st,
                   COUNT(*) AS n
            FROM knowledge_card_job
            WHERE status IN ('pending', 'in_progress')
               OR finished_at >= NOW() - INTERVAL '1 day'
            GROUP BY 1
        """)
        counts = {r["st"]: r["n"] for r in cur.fetchall()}
        cur.execute("""
            SELECT j.id, j.block_id, j.status, j.error, j.created_count, j.finished_at
            FROM knowledge_card_job j
            WHERE j.status = 'failed' AND j.finished_at >= NOW() - INTERVAL '1 day'
            ORDER BY j.id DESC LIMIT 5
        """)
        failed = [{**r, "finished_at": r["finished_at"].isoformat() if r["finished_at"] else None}
                  for r in cur.fetchall()]
        online = _local_worker_online(cur)
        has_key = bool(os.getenv("OPENAI_API_KEY"))
        # Jobs left behind when the Mac went offline are picked up here.
        maybe_drain(cur, background_tasks)
        return {"counts": counts, "recent_failures": failed,
                "worker_online": online, "openai_fallback": has_key}
    except Exception as e:
        raise _err("Jobs failed", e)
    finally:
        conn.close()


@router.post("/review/worker/claim")
def worker_claim(payload: dict = Body(default={})):
    worker_id = str(payload.get("worker_id") or "worker")[:100]
    if worker_id == FALLBACK_WORKER_ID:
        raise HTTPException(400, "Reserved worker id")
    conn = _conn()
    try:
        cur = _dict_cur(conn)
        _heartbeat(cur, worker_id)
        job = _claim_job(cur, worker_id)
        conn.commit()
        return {"job": job}
    except HTTPException:
        raise
    except Exception as e:
        conn.rollback()
        raise _err("Claim failed", e)
    finally:
        conn.close()


def clean_llm_cards(raw_cards, max_cards=MAX_LLM_CARDS):
    """Validate LLM output -> [{question, answer}] (deduped, bounded)."""
    out, seen = [], set()
    for c in raw_cards if isinstance(raw_cards, list) else []:
        if not isinstance(c, dict):
            continue
        q = str(c.get("question") or c.get("front") or "").strip()
        a = str(c.get("answer") or c.get("back") or "").strip()
        if not q or not a or len(q) > 1000 or len(a) > 3000:
            continue
        key = intel_cards.llm_card_key(q)
        if key in seen:
            continue
        seen.add(key)
        out.append({"key": key, "question": q, "answer": a})
        if len(out) >= max_cards:
            break
    return out


@router.post("/review/worker/jobs/{job_id}/result")
def worker_result(job_id: int, payload: dict = Body(...)):
    conn = _conn()
    try:
        result = _store_result(_dict_cur(conn), job_id, payload.get("cards"))
        conn.commit()
        return {"ok": True, **result}
    except HTTPException:
        conn.rollback()
        raise
    except Exception as e:
        conn.rollback()
        raise _err("Result failed", e)
    finally:
        conn.close()


@router.post("/review/worker/jobs/{job_id}/fail")
def worker_fail(job_id: int, payload: dict = Body(default={})):
    _fail_job(job_id, payload.get("error"))
    return {"ok": True}


@router.post("/review/worker/jobs/{job_id}/release")
def worker_release(job_id: int):
    """Requeue a job preempted by voice mode (attempt-neutral)."""
    conn = _conn()
    try:
        cur = conn.cursor()
        cur.execute("""
            UPDATE knowledge_card_job
            SET status = 'pending', worker_id = NULL, claimed_at = NULL, attempts = GREATEST(attempts - 1, 0)
            WHERE id = %s AND status = 'in_progress'
        """, (job_id,))
        conn.commit()
        return {"ok": True}
    finally:
        conn.close()

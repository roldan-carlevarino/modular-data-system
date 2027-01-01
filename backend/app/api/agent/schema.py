"""Agent database schema. Idempotent: run at startup by every API process
(serialised with a transaction-level advisory lock)."""
import logging

from agent.db import connect

log = logging.getLogger("agent.schema")

STATEMENTS = [
    """
    CREATE TABLE IF NOT EXISTS knowledge_block_revision (
        id BIGSERIAL PRIMARY KEY,
        block_id INTEGER NOT NULL REFERENCES knowledge_blocks(id) ON DELETE CASCADE,
        content TEXT,
        name TEXT,
        source TEXT NOT NULL,          -- user | agent | undo
        agent_action_id INTEGER,
        created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
    )
    """,
    "CREATE INDEX IF NOT EXISTS knowledge_block_revision_block_idx ON knowledge_block_revision(block_id, created_at DESC)",
    """
    CREATE TABLE IF NOT EXISTS agent_finding (
        id SERIAL PRIMARY KEY,
        kind TEXT NOT NULL,
        subject_type TEXT NOT NULL,
        subject_id INTEGER NOT NULL,
        fingerprint TEXT NOT NULL UNIQUE,
        severity REAL NOT NULL DEFAULT 0.5,
        data JSONB NOT NULL DEFAULT '{}'::jsonb,
        status TEXT NOT NULL DEFAULT 'open',   -- open|queued|acted|skipped|resolved|dismissed
        first_seen TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        last_seen TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        resolved_at TIMESTAMPTZ
    )
    """,
    "CREATE INDEX IF NOT EXISTS agent_finding_status_idx ON agent_finding(status)",
    """
    CREATE TABLE IF NOT EXISTS agent_action (
        id SERIAL PRIMARY KEY,
        finding_id INTEGER REFERENCES agent_finding(id) ON DELETE SET NULL,
        kind TEXT NOT NULL,
        finding_kind TEXT,
        subject_type TEXT,
        subject_id INTEGER,
        summary TEXT NOT NULL,
        undo JSONB,
        status TEXT NOT NULL DEFAULT 'applied',  -- applied|undone
        source TEXT NOT NULL DEFAULT 'rule',     -- rule|llm
        model TEXT,
        created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        undone_at TIMESTAMPTZ
    )
    """,
    "CREATE INDEX IF NOT EXISTS agent_action_created_idx ON agent_action(created_at DESC)",
    """
    CREATE TABLE IF NOT EXISTS agent_reminder (
        id SERIAL PRIMARY KEY,
        finding_id INTEGER REFERENCES agent_finding(id) ON DELETE CASCADE,
        text TEXT NOT NULL,
        subject_type TEXT,
        subject_id INTEGER,
        status TEXT NOT NULL DEFAULT 'open',    -- open|done|dismissed
        created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        resolved_at TIMESTAMPTZ
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS agent_task (
        id SERIAL PRIMARY KEY,
        finding_id INTEGER NOT NULL REFERENCES agent_finding(id) ON DELETE CASCADE,
        kind TEXT NOT NULL,                      -- complete|create|rewrite
        status TEXT NOT NULL DEFAULT 'pending',  -- pending|in_progress|done|failed
        worker_id TEXT,
        attempts INTEGER NOT NULL DEFAULT 0,
        claimed_at TIMESTAMPTZ,
        finished_at TIMESTAMPTZ,
        error TEXT,
        created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
    )
    """,
    "CREATE INDEX IF NOT EXISTS agent_task_status_idx ON agent_task(status, id)",
    """
    CREATE TABLE IF NOT EXISTS agent_proposal (
        id SERIAL PRIMARY KEY,
        kind TEXT NOT NULL,                    -- block_edit | concept_move
        tool TEXT NOT NULL,                    -- what produced it (patch_block, rewrite, fix_link...)
        block_id INTEGER REFERENCES knowledge_blocks(id) ON DELETE CASCADE,
        concept_id INTEGER REFERENCES knowledge_concepts(id) ON DELETE CASCADE,
        finding_id INTEGER REFERENCES agent_finding(id) ON DELETE SET NULL,
        before_hash TEXT,
        new_content TEXT,
        data JSONB NOT NULL DEFAULT '{}'::jsonb,
        summary TEXT NOT NULL,
        source TEXT NOT NULL DEFAULT 'rule',
        model TEXT,
        status TEXT NOT NULL DEFAULT 'pending', -- pending|accepted|rejected|stale|superseded
        created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        resolved_at TIMESTAMPTZ
    )
    """,
    "CREATE INDEX IF NOT EXISTS agent_proposal_status_idx ON agent_proposal(status, created_at DESC)",
    "ALTER TABLE agent_task ADD COLUMN IF NOT EXISTS before_hash TEXT",
    "ALTER TABLE agent_task ADD COLUMN IF NOT EXISTS instructions TEXT",
    """
    CREATE TABLE IF NOT EXISTS agent_session (
        id SERIAL PRIMARY KEY,
        started_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        finished_at TIMESTAMPTZ,
        status TEXT NOT NULL DEFAULT 'running',   -- running|done|skipped|failed
        model TEXT,
        steps INTEGER NOT NULL DEFAULT 0,
        writes INTEGER NOT NULL DEFAULT 0,
        fingerprint TEXT,
        summary TEXT,
        error TEXT
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS agent_session_step (
        id BIGSERIAL PRIMARY KEY,
        session_id INTEGER NOT NULL REFERENCES agent_session(id) ON DELETE CASCADE,
        n INTEGER NOT NULL,
        tool TEXT NOT NULL,
        args JSONB,
        result TEXT,
        created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS agent_event (
        id BIGSERIAL PRIMARY KEY,
        kind TEXT NOT NULL,
        data JSONB NOT NULL DEFAULT '{}'::jsonb,
        created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        session_id INTEGER
    )
    """,
    "CREATE INDEX IF NOT EXISTS agent_event_pending_idx ON agent_event(created_at) WHERE session_id IS NULL",
    """
    CREATE TABLE IF NOT EXISTS agent_message (
        id SERIAL PRIMARY KEY,
        role TEXT NOT NULL,                     -- owner|agent
        text TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'pending', -- owner: pending|seen|answered; agent: sent
        session_id INTEGER,
        created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
    )
    """,
    "ALTER TABLE agent_session ADD COLUMN IF NOT EXISTS trigger TEXT",
    "ALTER TABLE agent_message ADD COLUMN IF NOT EXISTS channel TEXT NOT NULL DEFAULT 'dashboard'",
    """
    CREATE TABLE IF NOT EXISTS agent_settings (
        id SMALLINT PRIMARY KEY DEFAULT 1 CHECK (id = 1),
        guidelines TEXT,                         -- NULL = defaults
        disabled_tools TEXT[] NOT NULL DEFAULT '{}',
        updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
    )
    """,
    "INSERT INTO agent_settings (id) VALUES (1) ON CONFLICT DO NOTHING",
    """
    CREATE TABLE IF NOT EXISTS agent_guidelines_history (
        id SERIAL PRIMARY KEY,
        guidelines TEXT,
        created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS agent_memory (
        id SERIAL PRIMARY KEY,
        text TEXT NOT NULL,
        created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS agent_profile (
        id INTEGER PRIMARY KEY DEFAULT 1 CHECK (id = 1),
        about TEXT NOT NULL DEFAULT '',
        updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
    )
    """,
    "INSERT INTO agent_profile (id) VALUES (1) ON CONFLICT DO NOTHING",
    """
    CREATE TABLE IF NOT EXISTS agent_goal (
        id SERIAL PRIMARY KEY,
        title TEXT NOT NULL,
        description TEXT NOT NULL DEFAULT '',
        area TEXT NOT NULL DEFAULT 'personal',
        priority INTEGER NOT NULL DEFAULT 2 CHECK (priority BETWEEN 1 AND 3),  -- 1 = highest
        target_date DATE,
        status TEXT NOT NULL DEFAULT 'active',
        metric JSONB,                                      -- {"type": ..., "target": number}
        concept_ids INTEGER[] NOT NULL DEFAULT '{}',
        project_ids INTEGER[] NOT NULL DEFAULT '{}',
        application_ids INTEGER[] NOT NULL DEFAULT '{}',
        created_by TEXT NOT NULL DEFAULT 'owner',
        created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS agent_goal_snapshot (
        id SERIAL PRIMARY KEY,
        goal_id INTEGER NOT NULL REFERENCES agent_goal(id) ON DELETE CASCADE,
        progress JSONB NOT NULL,
        taken_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
    )
    """,
    "CREATE INDEX IF NOT EXISTS agent_goal_snapshot_idx ON agent_goal_snapshot(goal_id, taken_at DESC)",
    "ALTER TABLE agent_message ADD COLUMN IF NOT EXISTS kind TEXT NOT NULL DEFAULT 'chat'",
    """
    CREATE TABLE IF NOT EXISTS agent_llm_usage (
        id BIGSERIAL PRIMARY KEY,
        session_id INTEGER REFERENCES agent_session(id) ON DELETE SET NULL,
        purpose TEXT NOT NULL DEFAULT 'session',
        model TEXT NOT NULL,
        prompt_tokens INTEGER NOT NULL DEFAULT 0,
        cached_tokens INTEGER NOT NULL DEFAULT 0,
        completion_tokens INTEGER NOT NULL DEFAULT 0,
        cost_usd NUMERIC(12, 6) NOT NULL DEFAULT 0,
        created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
    )
    """,
    "CREATE INDEX IF NOT EXISTS agent_llm_usage_created_idx ON agent_llm_usage(created_at)",
    "CREATE INDEX IF NOT EXISTS agent_session_started_idx ON agent_session(started_at DESC)",
    "CREATE INDEX IF NOT EXISTS agent_session_step_idx ON agent_session_step(session_id, n)",
    "CREATE INDEX IF NOT EXISTS agent_reminder_status_idx ON agent_reminder(status, created_at DESC)",
    "CREATE INDEX IF NOT EXISTS agent_message_owner_pending_idx ON agent_message(status) WHERE role = 'owner'",
]


def migrate():
    conn = connect()
    try:
        cur = conn.cursor()
        cur.execute("SELECT pg_advisory_xact_lock(7400000)")
        for sql in STATEMENTS:
            cur.execute(sql)
        conn.commit()
    except Exception:
        conn.rollback()
        log.exception("Agent migration failed")
        raise
    finally:
        conn.close()

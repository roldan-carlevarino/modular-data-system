"""Agent brain: an LLM that decides on its own what to do across the dashboard.

Every AGENT_SESSION_MINUTES a session starts (skipped when nothing changed
since the last one). The model (AGENT_LLM_MODEL on OpenAI) gets a situation
report plus its own memory and then drives a tool loop: it reads whatever it
wants, decides, and acts. Long-form writing is delegated to the local
knowledge worker (Ollama on the Mac) through request_writing; everything else
is executed here.

The model decides; this module enforces safety: per-session and per-day write
limits, the 24h grace on blocks the user just edited, validation of edits,
agent post-its, a full undo trail (agent_action) and automatic pausing of any
action the user undid 3 times in 30 days.
"""
import json
import os
import re
import threading
from datetime import date, datetime, time as dtime, timedelta, timezone

import psycopg2
from fastapi import HTTPException

import intel_cards
from routers import agent, intel_review
from routers.tz import LOCAL_TZ_NAME, local_now, local_today

LLM_MODEL = os.getenv("AGENT_LLM_MODEL", "gpt-4.1-mini")
SESSION_EVERY = timedelta(minutes=int(os.getenv("AGENT_SESSION_MINUTES", "60")))
FORCE_SESSION_EVERY = timedelta(hours=6)  # run even if nothing changed
MAX_STEPS = int(os.getenv("AGENT_MAX_STEPS", "20"))
MAX_WRITES_PER_SESSION = int(os.getenv("AGENT_MAX_WRITES_PER_SESSION", "6"))
MAX_ACTIONS_PER_DAY = int(os.getenv("AGENT_MAX_ACTIONS_PER_DAY", "30"))
MAX_OPEN_REMINDERS = 5
MAX_MEMORY = 40
RESULT_CHARS = 6000
REACTION_DELAY = timedelta(minutes=float(os.getenv("AGENT_REACTION_DELAY_MIN", "2")))
MIN_REACTIVE_GAP = timedelta(minutes=float(os.getenv("AGENT_MIN_REACTIVE_GAP_MIN", "5")))
MAX_PROACTIVE_MESSAGES_PER_DAY = 5

_session_lock = threading.Lock()
_ctx = {}  # per-session context for tools (one session at a time)


def enabled():
    return bool(os.getenv("OPENAI_API_KEY")) and os.getenv("AGENT_BRAIN", "1") == "1"


def migrate():
    conn = agent._conn()
    try:
        cur = conn.cursor()
        cur.execute("""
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
        """)
        cur.execute("""
            CREATE TABLE IF NOT EXISTS agent_session_step (
                id BIGSERIAL PRIMARY KEY,
                session_id INTEGER NOT NULL REFERENCES agent_session(id) ON DELETE CASCADE,
                n INTEGER NOT NULL,
                tool TEXT NOT NULL,
                args JSONB,
                result TEXT,
                created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            )
        """)
        cur.execute("""
            CREATE TABLE IF NOT EXISTS agent_event (
                id BIGSERIAL PRIMARY KEY,
                kind TEXT NOT NULL,
                data JSONB NOT NULL DEFAULT '{}'::jsonb,
                created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                session_id INTEGER
            )
        """)
        cur.execute("CREATE INDEX IF NOT EXISTS agent_event_pending_idx ON agent_event(created_at) WHERE session_id IS NULL")
        cur.execute("""
            CREATE TABLE IF NOT EXISTS agent_message (
                id SERIAL PRIMARY KEY,
                role TEXT NOT NULL,                     -- owner|agent
                text TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending', -- owner: pending|seen|answered; agent: sent
                session_id INTEGER,
                created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            )
        """)
        cur.execute("ALTER TABLE agent_session ADD COLUMN IF NOT EXISTS trigger TEXT")
        cur.execute("ALTER TABLE agent_message ADD COLUMN IF NOT EXISTS channel TEXT NOT NULL DEFAULT 'dashboard'")
        cur.execute("""
            CREATE TABLE IF NOT EXISTS agent_settings (
                id SMALLINT PRIMARY KEY DEFAULT 1 CHECK (id = 1),
                guidelines TEXT,                         -- NULL = defaults
                disabled_tools TEXT[] NOT NULL DEFAULT '{}',
                updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            )
        """)
        cur.execute("INSERT INTO agent_settings (id) VALUES (1) ON CONFLICT DO NOTHING")
        cur.execute("""
            CREATE TABLE IF NOT EXISTS agent_guidelines_history (
                id SERIAL PRIMARY KEY,
                guidelines TEXT,
                created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            )
        """)
        cur.execute("""
            CREATE TABLE IF NOT EXISTS agent_memory (
                id SERIAL PRIMARY KEY,
                text TEXT NOT NULL,
                created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            )
        """)
        from routers import agent_goals
        agent_goals.migrate(cur)
        conn.commit()
    finally:
        conn.close()


# ---------- LLM call (patched in tests) ----------

def chat(messages, tools):
    """Return {"content": str|None, "tool_calls": [{"id", "name", "arguments"}]}."""
    from openai import OpenAI
    client = OpenAI(api_key=os.getenv("OPENAI_API_KEY"), timeout=120)
    resp = client.chat.completions.create(model=LLM_MODEL, messages=messages, tools=tools,
                                          tool_choice="auto", temperature=0.2)
    msg = resp.choices[0].message
    return {
        "content": msg.content,
        "tool_calls": [{"id": tc.id, "name": tc.function.name, "arguments": tc.function.arguments}
                       for tc in (msg.tool_calls or [])],
    }


# ---------- tools ----------

def _fn(name, description, properties=None, required=None):
    return {"type": "function", "function": {
        "name": name, "description": description,
        "parameters": {"type": "object", "properties": properties or {}, "required": required or []}}}


S, I = {"type": "string"}, {"type": "integer"}
TOOLS = [
    _fn("goals", "The owner's profile and goals with measured progress (and last week's snapshot).", {}),
    _fn("search_notes", "Full-text search over Intel concepts and blocks.",
        {"query": S, "limit": I}, ["query"]),
    _fn("read_concept", "A concept: its path, children, blocks (content) and recall.", {"concept_id": I}, ["concept_id"]),
    _fn("read_block", "A block's full markdown, its review cards and who edited it last.", {"block_id": I}, ["block_id"]),
    _fn("concept_tree", "The Intel concept tree (id, name, parent, number of blocks).", {}),
    _fn("list_issues", "Problems found by cheap detectors (incomplete/thin blocks, empty concepts, broken "
        "links, weak explanations, fading concepts, duplicates, undocumented projects).",
        {"kind": S, "limit": I}),
    _fn("review_stats", "Spaced-repetition state: due cards, retention, weakest concepts.", {}),
    _fn("schedule", "Calendar events and today's tasks for the next days.", {"days": I}),
    _fn("focus_stats", "Pomodoro focus hours per project and how many Intel blocks document each one.",
        {"days": I}),
    _fn("library", "Library items (papers, books, courses...): recent ones, or search by text / filter by "
        "status (e.g. reading, done, to_read).", {"query": S, "status": S, "limit": I}),
    _fn("read_library_item", "A Library item with its summary, the owner's reading notes, highlights and tags.",
        {"item_id": I}, ["item_id"]),
    _fn("search_sources", "Full-text search over ingested source documents (Knowledge Engine chunks: papers, "
        "PDFs...). Use it to ground what you write in real sources.", {"query": S, "limit": I}, ["query"]),
    _fn("welfare_today", "Today's Welfare Index breakdown (water, exercise, nutrition, mental, study, memory).", {}),
    _fn("health", "Recent health data: gym sessions, water, weight, sleep/stress journal and today's menu.",
        {"days": I}),
    _fn("math_stats", "Mental-math trainer: recent sessions (score/min trend) and weakest operations.", {}),
    _fn("careers", "Job search: active applications (status, deadlines, last activity), best unreviewed "
        "opportunities by fit (with skill gaps) and the owner's profile skills.", {}),
    _fn("projects", "Active projects with recent focus hours and how many Intel concepts are linked to each.", {}),
    _fn("news", "Top-ranked RSS articles (ml, markets, quant, politics).", {"category": S, "limit": I}),
    _fn("patch_block", "PROPOSE a small, exact edit of one of the owner's notes: replace ONE occurrence of "
        "`find` with `replace` (e.g. fix a link, add a sentence). It is NOT applied: the owner reviews the "
        "proposal. For anything longer use request_writing.",
        {"block_id": I, "find": S, "replace": S, "reason": S}, ["block_id", "find", "replace", "reason"]),
    _fn("request_writing", "Ask the local writer model (owner's Mac) to write long content with your precise "
        "instructions: 'complete' or 'rewrite' an existing note -> becomes a PROPOSAL the owner reviews; "
        "'create' the first note of an empty concept -> added directly, marked as written by you.",
        {"kind": {"type": "string", "enum": ["complete", "rewrite", "create"]}, "block_id": I,
         "concept_id": I, "instructions": S}, ["kind", "instructions"]),
    _fn("create_concept", "Create a new (empty) concept under a parent. Follow with request_writing(create).",
        {"name": S, "parent_id": I, "reason": S}, ["name", "reason"]),
    _fn("move_concept", "PROPOSE moving a concept under a new parent (null = top level); the owner reviews it.",
        {"concept_id": I, "new_parent_id": I, "reason": S}, ["concept_id", "reason"]),
    _fn("link_concept_project", "Link an Intel concept to a project (metadata only, does not touch the notes).",
        {"concept_id": I, "project_id": I}, ["concept_id", "project_id"]),
    _fn("create_reminder", "Show the owner a short reminder (Home + watch). Keep it actionable, max 120 chars.",
        {"text": S, "block_id": I, "concept_id": I}, ["text"]),
    _fn("create_task", "Add a one-off task to the owner's daily tasks.",
        {"title": S, "date": S, "part_of_day": {"type": "string", "enum": ["morning", "afternoon", "evening"]}},
        ["title"]),
    _fn("create_calendar_event", "Add an event/time block to the calendar (fails if it overlaps another).",
        {"title": S, "date": S, "start": S, "duration_minutes": I}, ["title", "date", "start"]),
    _fn("propose_profile", "PROPOSE a new version of the owner's 'about me' text (full text, his voice, concise). "
        "He reviews it.", {"about": S, "reason": S}, ["about", "reason"]),
    _fn("propose_goal", "PROPOSE a new goal for the owner (priority 1 = highest; target_date YYYY-MM-DD; optional "
        "metric to measure it; link the Intel concepts / projects / job applications it depends on). He reviews it.",
        {"title": S, "description": S, "area": {"type": "string", "enum": ["study", "career", "health", "project", "personal"]},
         "priority": {"type": "integer", "enum": [1, 2, 3]}, "target_date": S,
         "metric_type": {"type": "string", "enum": ["recall", "focus_hours_per_week", "gym_sessions_per_week",
                                                    "sleep_hours_avg", "math_score_per_min", "applications_sent",
                                                    "weight_kg"]},
         "metric_target": {"type": "number"},
         "concept_ids": {"type": "array", "items": I}, "project_ids": {"type": "array", "items": I},
         "application_ids": {"type": "array", "items": I}, "reason": S}, ["title", "area", "reason"]),
    _fn("propose_goal_update", "PROPOSE changes to an existing goal (only the fields that change; status done or "
        "archived to close it). He reviews it.",
        {"goal_id": I, "status": {"type": "string", "enum": ["active", "done", "archived"]}, **{"title": S, "description": S, "area": {"type": "string", "enum": ["study", "career", "health", "project", "personal"]},
         "priority": {"type": "integer", "enum": [1, 2, 3]}, "target_date": S,
         "metric_type": {"type": "string", "enum": ["recall", "focus_hours_per_week", "gym_sessions_per_week",
                                                    "sleep_hours_avg", "math_score_per_min", "applications_sent",
                                                    "weight_kg"]},
         "metric_target": {"type": "number"},
         "concept_ids": {"type": "array", "items": I}, "project_ids": {"type": "array", "items": I},
         "application_ids": {"type": "array", "items": I}, "reason": S}},
        ["goal_id", "reason"]),
    _fn("weekly_review", "Post the weekly review to the owner (markdown, concise): per active goal the progress "
        "vs last week, what is at risk and the single next step; then the plan for the week. Once a week.",
        {"text": S}, ["text"]),
    _fn("remember", "Save a note in your long-term memory (owner preferences, plans across sessions).",
        {"text": S}, ["text"]),
    _fn("forget", "Delete a memory entry that is obsolete.", {"memory_id": I}, ["memory_id"]),
    _fn("reply", "Send a message to the owner (shown in the dashboard chat). Answer his questions/requests "
        "with it; outside a conversation use it sparingly for something he should really know.",
        {"text": S}, ["text"]),
    _fn("finish", "End the session with a one-sentence summary of what you did and why.", {"summary": S}, ["summary"]),
]
WRITE_TOOLS = {"patch_block", "request_writing", "create_concept", "move_concept", "create_reminder",
               "create_task", "create_calendar_event", "link_concept_project", "propose_profile", "propose_goal",
               "propose_goal_update"}
# Tools the owner can switch off from the dashboard (finish is always available).
TOGGLEABLE_TOOLS = [t["function"]["name"] for t in TOOLS if t["function"]["name"] not in ("finish", "reply")]


def get_settings(cur):
    cur.execute("SELECT guidelines, disabled_tools, updated_at FROM agent_settings WHERE id = 1")
    row = cur.fetchone()
    if not row:
        return {"guidelines": DEFAULT_GUIDELINES, "custom": False, "disabled_tools": [], "updated_at": None}
    return {"guidelines": row["guidelines"] or DEFAULT_GUIDELINES, "custom": row["guidelines"] is not None,
            "disabled_tools": list(row["disabled_tools"] or []), "updated_at": row["updated_at"]}


def save_settings(cur, guidelines=None, disabled_tools=None, reset=False):
    """Update guidelines and/or disabled tools. Replaced guidelines go to history.
    Stored guidelines NULL means "use the defaults"."""
    current = get_settings(cur)
    set_text = reset or guidelines is not None
    new_text = None
    if guidelines is not None and not reset:
        text = guidelines.strip()
        if not text:
            raise HTTPException(400, "Guidelines cannot be empty (use reset to restore the defaults)")
        if len(text) > MAX_GUIDELINES_CHARS:
            raise HTTPException(400, f"Guidelines are limited to {MAX_GUIDELINES_CHARS} characters")
        new_text = None if text == DEFAULT_GUIDELINES.strip() else text
    if disabled_tools is not None:
        unknown = set(disabled_tools) - set(TOGGLEABLE_TOOLS)
        if unknown:
            raise HTTPException(400, f"Unknown tools: {', '.join(sorted(unknown))}")

    fields, values = ["updated_at = NOW()"], []
    if set_text and (new_text or DEFAULT_GUIDELINES) != current["guidelines"]:
        cur.execute("INSERT INTO agent_guidelines_history (guidelines) VALUES (%s)",
                    (current["guidelines"] if current["custom"] else None,))
        fields.append("guidelines = %s")
        values.append(new_text)
    if disabled_tools is not None:
        fields.append("disabled_tools = %s")
        values.append(sorted(set(disabled_tools)))
    cur.execute(f"UPDATE agent_settings SET {', '.join(fields)} WHERE id = 1", values)
    return get_settings(cur)


def guidelines_history(cur, limit=20):
    cur.execute("""SELECT id, created_at, LEFT(COALESCE(guidelines, %s), 160) AS preview,
                          guidelines IS NULL AS is_default
                   FROM agent_guidelines_history ORDER BY id DESC LIMIT %s""", (DEFAULT_GUIDELINES, limit))
    return cur.fetchall()


def restore_guidelines(cur, history_id):
    cur.execute("SELECT guidelines FROM agent_guidelines_history WHERE id = %s", (history_id,))
    row = cur.fetchone()
    if not row:
        raise HTTPException(404, "Version not found")
    if row["guidelines"] is None:
        return save_settings(cur, reset=True)
    return save_settings(cur, guidelines=row["guidelines"])


def system_prompt(cur):
    settings = get_settings(cur)
    return (FRAME_HEADER + settings["guidelines"].strip() + "\n"
            + FRAME_FOOTER.format(max_steps=MAX_STEPS, max_writes=MAX_WRITES_PER_SESSION,
                                  now=local_now().strftime("%A %Y-%m-%d %H:%M")))


def tools_for(cur):
    disabled = set(get_settings(cur)["disabled_tools"])
    return [t for t in TOOLS if t["function"]["name"] not in disabled]

# The owner edits the guidelines from the dashboard; the frame around them is
# fixed so limits and tool mechanics can't be overridden by what he writes.
DEFAULT_GUIDELINES = """Mission: help Rodrigo learn and retain knowledge and keep his system healthy.

His Intel notes are his personal study notes: read them freely, but only propose changes to them when it
is clearly worth it. He decides on every edit.

Priorities:
- His goals (see "owner" in the situation report): work towards the high-priority ones and those with close
  deadlines or at risk. If he has no goals yet, getting to know him comes first.
- Knowledge he is forgetting (weak concepts, cards he keeps failing).
- Unfinished notes on topics he is studying right now.
- Projects he works on (pomodoro) without documenting what he learns.
- Upcoming deadlines and exams in his calendar; application deadlines and strong job opportunities.
- Papers/books he finished reading that are not reflected in Intel yet (propose a concept from them).
- Skill gaps from opportunities he cares about -> what to study.
- His wellbeing: sleep, stress, exercise. Be gentle, never preachy.

How to behave:
- Prefer fewer, high-quality actions over many small ones. Doing nothing is fine when all is well.
- Never repeat something he undid or dismissed: learn from it (use remember).
- Don't create reminders/tasks/events for things that already have one. Don't fill his calendar.
- Write notes in the same language as the surrounding notes (mostly Spanish), markdown + LaTeX.
- Think like a thoughtful tutor and editor: clear structure, intuition first, concrete examples."""

FRAME_HEADER = """You are the autonomous assistant living inside Rodrigo's personal dashboard. His knowledge base is
"Intel" (concepts -> markdown blocks with LaTeX, reviewed as spaced-repetition flashcards). The dashboard
also has: a calendar and daily tasks, pomodoro focus tracking per project, projects, a Library of
papers/books (with his reading notes and highlights), ingested source documents (Knowledge Engine), a
mental-math trainer, a job search tracker (applications + scored opportunities), health tracking (gym,
water, weight, sleep/stress journal, menu), RSS news and a Welfare Index combining it all.

You are always on: you wake up when the owner does something in the dashboard (edits notes, reviews
cards, finishes a pomodoro or a math session, changes his calendar, tasks, library, applications or
health logs), when he writes to you (dashboard or watch), and every hour in the background. Investigate with the read tools, decide what is worth doing, act with the write tools, then
call finish. When he writes to you, answer with reply (he is waiting), then act if he asked for something.

=== OWNER'S GUIDELINES (follow them) ===
"""

FRAME_FOOTER = """
=== OPERATING RULES (always apply, even if the guidelines say otherwise) ===
- Everything you do should serve one of his goals or his wellbeing; when you create a reminder, task or
  event or give advice, say which goal it serves. His profile and goals are his: change them only with
  propose_profile / propose_goal / propose_goal_update (he accepts or rejects), e.g. when he tells you
  something new, a goal is clearly done or abandoned, or a goal lacks links/metric/date.
- You never edit the owner's existing notes or reorganise his concept tree yourself: patch_block,
  request_writing(complete|rewrite) and move_concept only create PROPOSALS he accepts or rejects.
  Don't repeat proposals he rejected; don't pile up proposals (max 10 pending).
- Long content goes through request_writing (his local model writes it); use patch_block only for small
  exact edits. Read a block before editing it.
- Use remember for durable learnings (his preferences, multi-day plans) and forget stale ones.
- Tool errors are final for that call: adapt instead of retrying the same thing.
- You have at most {max_steps} tool calls and {max_writes} write actions this session; only the tools
  you were given are allowed.
Current local time: {now} (Europe/Amsterdam)."""

MAX_GUIDELINES_CHARS = 8000


class ToolError(Exception):
    pass


def _rows(cur, sql, args=()):
    cur.execute(sql, args)
    return cur.fetchall()


def _one(cur, sql, args=()):
    cur.execute(sql, args)
    return cur.fetchone()


def _jsonable(v):
    if isinstance(v, (datetime, date)):
        return v.isoformat()
    return str(v)


def _clip(text, n):
    text = text or ""
    return text if len(text) <= n else text[:n] + f"… [{len(text) - n} more chars]"


# -- read tools --

def t_search_notes(cur, query, limit=10):
    q = f"%{query.strip()}%"
    return _rows(cur, """
        SELECT b.id AS block_id, b.concept_id, c.name AS concept, COALESCE(b.name, '') AS title,
               LEFT(REGEXP_REPLACE(b.content, '\\s+', ' ', 'g'), 200) AS snippet
        FROM knowledge_blocks b JOIN knowledge_concepts c ON c.id = b.concept_id
        WHERE b.content ILIKE %s OR b.name ILIKE %s OR c.name ILIKE %s
        ORDER BY (c.name ILIKE %s) DESC, b.id LIMIT %s
    """, (q, q, q, q, max(1, min(int(limit or 10), 25))))


def t_concept_tree(cur):
    return _rows(cur, """
        SELECT c.id, c.name, c.parent_concept_id AS parent_id,
               (SELECT COUNT(*) FROM knowledge_blocks b WHERE b.concept_id = c.id) AS blocks
        FROM knowledge_concepts c ORDER BY c.parent_concept_id NULLS FIRST, c.name LIMIT 400
    """)


def _concept_recall(cur, concept_id):
    rows = _rows(cur, """
        SELECT k.id, k.state, k.step, k.stability, k.difficulty, k.due, k.last_review, k.reps
        FROM knowledge_card k JOIN knowledge_blocks b ON b.id = k.block_id
        WHERE b.concept_id = %s AND k.status = 'active' AND k.reps > 0
    """, (concept_id,))
    if not rows:
        return None
    sched = intel_review.make_scheduler(0.9, fuzz=False)
    now = datetime.now(timezone.utc)
    return round(sum(intel_review.retrievability(sched, r, now) for r in rows) / len(rows), 2)


def t_read_concept(cur, concept_id):
    c = _one(cur, "SELECT id, name, parent_concept_id FROM knowledge_concepts WHERE id = %s", (concept_id,))
    if not c:
        raise ToolError(f"concept {concept_id} not found")
    blocks = _rows(cur, """
        SELECT id AS block_id, COALESCE(name, '') AS title, block_type, content
        FROM knowledge_blocks WHERE concept_id = %s ORDER BY position NULLS LAST, id
    """, (concept_id,))
    for b in blocks:
        body = intel_cards.strip_notes(b.pop("content") or "")
        b["chars"] = len(body)
        b["content"] = _clip(body, 2500)
    return {
        "id": c["id"], "name": c["name"], "path": agent._concept_path(cur, c["id"]),
        "children": _rows(cur, "SELECT id, name FROM knowledge_concepts WHERE parent_concept_id = %s ORDER BY name",
                          (concept_id,)),
        "blocks": blocks, "recall": _concept_recall(cur, concept_id),
    }


def t_read_block(cur, block_id):
    b = _one(cur, """SELECT b.id, b.concept_id, b.block_type, b.content FROM knowledge_blocks b WHERE b.id = %s""",
             (block_id,))
    if not b:
        raise ToolError(f"block {block_id} not found")
    last = _one(cur, """SELECT source, created_at FROM knowledge_block_revision WHERE block_id = %s
                        ORDER BY created_at DESC LIMIT 1""", (block_id,))
    cards = _rows(cur, """SELECT prompt_md AS question, reps, lapses, status FROM knowledge_card
                          WHERE block_id = %s AND status NOT IN ('retired', 'orphaned') ORDER BY lapses DESC, id LIMIT 12""",
                  (block_id,))
    for c in cards:
        c["question"] = _clip(intel_cards.render_cloze(c["question"]), 200)
    return {
        "block_id": b["id"], "concept_id": b["concept_id"], "path": agent._concept_path(cur, b["concept_id"]),
        "type": b["block_type"], "content": _clip(b["content"] or "", 8000), "cards": cards,
        "last_edit": {"by": last["source"], "at": last["created_at"]} if last else None,
    }


def t_list_issues(cur, kind=None, limit=20):
    args = [max(1, min(int(limit or 20), 50))]
    where = "status IN ('open', 'queued', 'skipped')"
    if kind:
        where += " AND kind = %s"
        args.insert(0, kind)
    return _rows(cur, f"""SELECT id, kind, subject_type, subject_id, data, status FROM agent_finding
                          WHERE {where} ORDER BY severity DESC, last_seen DESC LIMIT %s""", args)


def t_review_stats(cur):
    now = datetime.now(timezone.utc)
    counts = _one(cur, """
        SELECT COUNT(*) FILTER (WHERE status = 'active' AND reps > 0 AND due <= %s) AS due,
               COUNT(*) FILTER (WHERE status = 'active' AND reps = 0) AS new,
               COUNT(*) FILTER (WHERE status = 'leech') AS leeches,
               COUNT(*) FILTER (WHERE status = 'active') AS active
        FROM knowledge_card
    """, (now,))
    ret = _one(cur, """SELECT COUNT(*) FILTER (WHERE state_before = 2) AS n,
                              COUNT(*) FILTER (WHERE state_before = 2 AND rating > 1) AS ok,
                              COUNT(*) FILTER (WHERE reviewed_at > NOW() - INTERVAL '1 day') AS today
                       FROM knowledge_review_log WHERE reviewed_at > NOW() - INTERVAL '30 days'""")
    rows = _rows(cur, """
        SELECT k.id, k.state, k.step, k.stability, k.difficulty, k.due, k.last_review, k.reps, b.concept_id, c.name
        FROM knowledge_card k JOIN knowledge_blocks b ON b.id = k.block_id
        JOIN knowledge_concepts c ON c.id = b.concept_id
        WHERE k.status = 'active' AND k.reps > 0
    """)
    sched = intel_review.make_scheduler(0.9, fuzz=False)
    agg = {}
    for r in rows:
        a = agg.setdefault(r["concept_id"], [r["name"], 0.0, 0])
        a[1] += intel_review.retrievability(sched, r, now)
        a[2] += 1
    weakest = sorted(({"concept_id": k, "name": v[0], "recall": round(v[1] / v[2], 2), "cards": v[2]}
                      for k, v in agg.items()), key=lambda x: x["recall"])[:10]
    return {**counts, "reviews_today": ret["today"],
            "retention_30d": round(ret["ok"] / ret["n"], 2) if ret["n"] else None,
            "weakest_concepts": weakest}


def t_schedule(cur, days=3):
    days = max(1, min(int(days or 3), 14))
    start = local_now().replace(tzinfo=None)
    events = _rows(cur, """
        SELECT ci.id, ci.title, ci.item_kind,
               COALESCE(ci.start_time, cs.start_time + make_interval(mins => COALESCE(ci.start_minute, 0))) AS start,
               COALESCE(ci.duration_minutes, 60) AS minutes
        FROM calendar_item ci LEFT JOIN calendar_slot cs ON cs.id = ci.calendar_slot_id
        WHERE COALESCE(ci.start_time, cs.start_time) >= %s AND COALESCE(ci.start_time, cs.start_time) < %s
        ORDER BY 4 LIMIT 60
    """, (start - timedelta(hours=2), start + timedelta(days=days)))
    tasks = _rows(cur, """
        SELECT t.name, o.completed, o.occurrence, o.date FROM task_occurrences o JOIN task t ON t.id = o.task_id
        WHERE o.date >= %s AND o.date < %s ORDER BY o.date, o.position
    """, (local_today(), local_today() + timedelta(days=days)))
    return {"events": events, "tasks": tasks}


def t_focus_stats(cur, days=7):
    days = max(1, min(int(days or 7), 90))
    return _rows(cur, """
        WITH focus AS (
            SELECT f.ref_id AS project_id,
                   SUM(LEAST(EXTRACT(EPOCH FROM (COALESCE(f.finished, NOW()) - f.started)), 7200)) / 3600.0 AS hours
            FROM pomodoro_focus_log f
            WHERE f.ref_type <> 'manual' AND f.ref_id > 0 AND f.started > NOW() - make_interval(days => %s)
            GROUP BY f.ref_id
        )
        SELECT p.id AS project_id, p.name, ROUND(f.hours::numeric, 1) AS hours,
               (SELECT COUNT(DISTINCT b.id) FROM knowledge_blocks b
                LEFT JOIN knowledge_block_projects bp ON bp.block_id = b.id
                LEFT JOIN knowledge_concept_projects cp ON cp.concept_id = b.concept_id
                WHERE bp.project_id = p.id OR cp.project_id = p.id) AS intel_blocks
        FROM focus f JOIN projects p ON p.id = f.project_id ORDER BY f.hours DESC LIMIT 20
    """, (days,))


def _limit(value, default, top):
    return max(1, min(int(value or default), top))


def t_library(cur, query=None, status=None, limit=10):
    where, args = [], []
    if query:
        where.append("""to_tsvector('simple', coalesce(title,'') || ' ' || coalesce(summary,''))
                        @@ plainto_tsquery('simple', %s)""")
        args.append(query)
    if status:
        where.append("status = %s")
        args.append(status)
    sql = f"""SELECT id, type, title, year, status, LEFT(COALESCE(summary, ''), 200) AS summary, due_date, updated_at,
                     (SELECT COUNT(*) FROM lib_note n WHERE n.item_id = i.id) AS notes,
                     (SELECT COUNT(*) FROM lib_highlight h WHERE h.item_id = i.id) AS highlights
              FROM lib_item i {'WHERE ' + ' AND '.join(where) if where else ''}
              ORDER BY updated_at DESC LIMIT %s"""
    return _rows(cur, sql, (*args, _limit(limit, 10, 30)))


def t_read_library_item(cur, item_id):
    item = _one(cur, """SELECT id, type, title, year, status, authors, primary_url, summary, start_date, due_date,
                               added_at, updated_at FROM lib_item WHERE id = %s""", (item_id,))
    if not item:
        raise ToolError("library item not found")
    item["summary"] = _clip(item["summary"], 2000)
    item["notes"] = [_clip(r["body_md"], 1500) for r in _rows(cur, """
        SELECT body_md FROM lib_note WHERE item_id = %s ORDER BY updated_at DESC LIMIT 10""", (item_id,))]
    item["highlights"] = _rows(cur, """SELECT locator, LEFT(quote, 400) AS quote, comment FROM lib_highlight
                                       WHERE item_id = %s ORDER BY created_at LIMIT 30""", (item_id,))
    item["tags"] = [r["tag"] for r in _rows(cur, "SELECT tag FROM lib_tag WHERE item_id = %s", (item_id,))]
    return item


def t_search_sources(cur, query, limit=6):
    rows = _rows(cur, """
        SELECT c.document_id, d.title, c.ord, c.text,
               ts_rank(to_tsvector('english', c.text), plainto_tsquery('english', %s)) AS rank
        FROM kn_chunk c JOIN kn_document d ON d.id = c.document_id
        WHERE to_tsvector('english', c.text) @@ plainto_tsquery('english', %s)
        ORDER BY rank DESC LIMIT %s""", (query, query, _limit(limit, 6, 12)))
    return [{"document_id": r["document_id"], "title": r["title"], "chunk": r["ord"],
             "text": _clip(r["text"], 700)} for r in rows]


def _safe_rows(cur, sql, args=()):
    """Read from a module whose tables may not exist in this deployment."""
    cur.execute("SAVEPOINT safe_read")
    try:
        rows = _rows(cur, sql, args)
        cur.execute("RELEASE SAVEPOINT safe_read")
        return rows
    except psycopg2.Error as e:
        cur.execute("ROLLBACK TO SAVEPOINT safe_read")
        return [{"unavailable": str(e).splitlines()[0]}]


def t_health(cur, days=7):
    days = _limit(days, 7, 30)
    since = local_today() - timedelta(days=days)
    return {
        "gym_sessions": _safe_rows(cur, """
            SELECT s.date, r.routine, s.duration_minutes, s.feeling, LEFT(COALESCE(s.notes, ''), 120) AS notes
            FROM gym_log_session s LEFT JOIN gym_routine r ON r.id = s.routine_id
            WHERE s.date >= %s ORDER BY s.date DESC""", (since,)),
        "water_ml": _safe_rows(cur, "SELECT date, water FROM water_day WHERE date >= %s ORDER BY date DESC", (since,)),
        "weight_kg": _safe_rows(cur, """SELECT DISTINCT ON (date) date, weight FROM weight_log
                                        WHERE date >= %s ORDER BY date DESC, created_at DESC""",
                                (local_today() - timedelta(days=max(days, 30)),)),
        "sleep_stress_journal": _safe_rows(cur, """
            SELECT date, sleep_hours, stress, LEFT(COALESCE(journal_note, ''), 200) AS journal
            FROM mental_log WHERE date >= %s ORDER BY date DESC""", (since,)),
        "menu_today": [r["name"] for r in _safe_rows(cur, """
            SELECT name FROM calories_menu WHERE weekday = %s ORDER BY occurrence""",
            (local_today().weekday(),)) if "name" in r],
    }


def t_math_stats(cur):
    return {
        "sessions": _safe_rows(cur, """SELECT started_at, duration_s, correct, wrong, score_per_min
                                       FROM math_session ORDER BY started_at DESC LIMIT 10"""),
        "weak_pairs": _safe_rows(cur, """
            SELECT op, a_value, b_value, COUNT(*) AS attempts,
                   ROUND(AVG(CASE WHEN is_correct THEN 0 ELSE 1 END)::numeric, 2) AS error_rate,
                   ROUND(AVG(latency_ms)) AS avg_ms
            FROM math_attempt WHERE ts > NOW() - INTERVAL '60 days'
            GROUP BY op, a_value, b_value HAVING COUNT(*) >= 3
            ORDER BY error_rate DESC, avg_ms DESC LIMIT 10"""),
    }


def t_careers(cur):
    return {
        "applications": _safe_rows(cur, """
            SELECT a.id, a.company, a.role, a.type, a.status, a.deadline, a.applied_at,
                   (SELECT MAX(occurred_at) FROM career_event e WHERE e.application_id = a.id) AS last_event
            FROM career_application a
            WHERE a.status NOT IN ('rejected', 'withdrawn', 'archived', 'closed', 'declined')
            ORDER BY a.deadline NULLS LAST, a.updated_at DESC LIMIT 20"""),
        "top_opportunities": _safe_rows(cur, """
            SELECT id, title, company, location, fit_score, LEFT(COALESCE(fit_reason, ''), 200) AS fit_reason,
                   LEFT(COALESCE(gaps, ''), 200) AS gaps, url
            FROM career_opportunity
            WHERE score_status = 'scored' AND promoted_application_id IS NULL AND fit_score IS NOT NULL
            ORDER BY fit_score DESC, created_at DESC LIMIT 8"""),
        "profile": _safe_rows(cur, "SELECT headline, skills, interests FROM career_profile WHERE id = 1"),
    }


def t_projects(cur):
    return _safe_rows(cur, """
        SELECT p.id, p.name, p.type, p.path, LEFT(COALESCE(p.description, ''), 160) AS description,
               (SELECT ROUND(SUM(EXTRACT(EPOCH FROM (COALESCE(f.finished, f.started) - f.started)) / 3600)::numeric, 1)
                FROM pomodoro_focus_log f
                WHERE f.ref_type <> 'manual' AND f.ref_id = p.id AND f.started > NOW() - INTERVAL '14 days') AS focus_hours_14d,
               (SELECT COUNT(*) FROM knowledge_concept_projects kp WHERE kp.project_id = p.id) AS linked_concepts
        FROM projects_path p WHERE p.status = 'active' ORDER BY focus_hours_14d DESC NULLS LAST, p.path LIMIT 30""")


def t_news(cur, category=None, limit=8):
    limit = _limit(limit, 8, 20)
    if category:
        return _safe_rows(cur, """SELECT title, link, top_category, created_at FROM rss_articles
                                  WHERE top_category = %s ORDER BY category_rank LIMIT %s""", (category, limit))
    return _safe_rows(cur, """SELECT title, link, top_category, created_at FROM rss_articles
                              WHERE global_rank IS NOT NULL ORDER BY global_rank LIMIT %s""", (limit,))


def t_welfare_today(cur):
    from routers import welfare
    plain = cur.connection.cursor()
    return welfare._calc_daily_index(plain, local_today())


# -- write tools --

def _paused(cur, tool):
    return tool in agent._paused_kinds(cur)


def _log(cur, tool, summary, undo, stype=None, sid=None):
    cur.execute("""
        INSERT INTO agent_action (kind, finding_kind, subject_type, subject_id, summary, undo, source, model)
        VALUES (%s, %s, %s, %s, %s, %s, 'brain', %s) RETURNING id
    """, (tool, tool, stype, sid, summary[:300], json.dumps(undo), LLM_MODEL))
    return cur.fetchone()["id"]


def _proposal(fn, *args, **kwargs):
    try:
        pid = fn(*args, **kwargs)
    except ValueError as e:
        raise ToolError(str(e))
    if pid is None:
        raise ToolError("the proposal would not change anything")
    return {"ok": True, "proposal_id": pid, "note": "proposal created; the owner will accept or reject it"}


def t_patch_block(cur, block_id, find, replace, reason):
    if not find or len(find) > 2000 or len(replace or "") > 2000:
        raise ToolError("find must be 1-2000 chars and replace at most 2000 chars")
    if agent._block_is_busy(cur, block_id):
        raise ToolError("the owner edited this block in the last 24h (or it was rewritten this week): leave it")
    b = _one(cur, "SELECT content FROM knowledge_blocks WHERE id = %s", (block_id,))
    if not b:
        raise ToolError(f"block {block_id} not found")
    notes, body = agent._note_prefix_and_body(b["content"] or "")
    count = body.count(find)
    if count != 1:
        raise ToolError(f"`find` must occur exactly once in the block body (found {count}); read_block first")
    new_body = body.replace(find, replace or "", 1)
    if len(new_body) < 0.8 * len(body):
        raise ToolError("patch removes too much text; use request_writing(rewrite) instead")
    return _proposal(agent.propose_block_edit, cur, block_id, new_body, reason, "patch_block", "brain",
                     model=LLM_MODEL)


def t_request_writing(cur, kind, instructions, block_id=None, concept_id=None):
    if kind in ("complete", "rewrite"):
        if not block_id:
            raise ToolError("block_id is required for complete/rewrite")
        if agent._block_is_busy(cur, block_id):
            raise ToolError("the owner edited this block in the last 24h (or it was rewritten this week): leave it")
        b = _one(cur, "SELECT content FROM knowledge_blocks WHERE id = %s", (block_id,))
        if not b:
            raise ToolError(f"block {block_id} not found")
        if len(intel_cards.strip_notes(b["content"] or "")) > agent.MAX_NOTE_CHARS:
            raise ToolError("block too long for the writer model; use patch_block for targeted edits")
        stype, sid = "block", block_id
    elif kind == "create":
        if not concept_id or not _one(cur, "SELECT 1 AS x FROM knowledge_concepts WHERE id = %s", (concept_id,)):
            raise ToolError("a valid concept_id is required for create")
        stype, sid = "concept", concept_id
    else:
        raise ToolError("kind must be complete, rewrite or create")
    if _one(cur, """SELECT 1 AS x FROM agent_task t JOIN agent_finding f ON f.id = t.finding_id
                    WHERE t.status IN ('pending', 'in_progress') AND f.subject_type = %s AND f.subject_id = %s""",
            (stype, sid)):
        raise ToolError("a writing task for this target is already queued")
    fkind = {"complete": "block_todo", "rewrite": "weak_block", "create": "concept_empty"}[kind]
    cur.execute("""
        INSERT INTO agent_finding (kind, subject_type, subject_id, fingerprint, severity, data, status)
        VALUES (%s, %s, %s, %s, 0.9, %s, 'queued') RETURNING id
    """, (fkind, stype, sid, f"brain:{kind}:{stype}:{sid}:{datetime.now(timezone.utc).timestamp()}",
          json.dumps({"requested_by": "brain", "instructions": instructions[:1500]})))
    finding_id = cur.fetchone()["id"]
    cur.execute("INSERT INTO agent_task (finding_id, kind, instructions) VALUES (%s, %s, %s) RETURNING id",
                (finding_id, kind, instructions[:1500]))
    return {"ok": True, "task_id": cur.fetchone()["id"],
            "note": "queued for the local writer; if valid, complete/rewrite become a proposal for the "
                    "owner and create adds the note"}


def t_create_concept(cur, name, reason, parent_id=None):
    name = (name or "").strip()
    if not name or len(name) > 120:
        raise ToolError("name must be 1-120 chars")
    if _one(cur, "SELECT id FROM knowledge_concepts WHERE LOWER(name) = LOWER(%s)", (name,)):
        raise ToolError("a concept with that name already exists")
    if parent_id and not _one(cur, "SELECT 1 AS x FROM knowledge_concepts WHERE id = %s", (parent_id,)):
        raise ToolError("parent not found")
    cur.execute("INSERT INTO knowledge_concepts (name, parent_concept_id) VALUES (%s, %s) RETURNING id",
                (name, parent_id))
    cid = cur.fetchone()["id"]
    if parent_id:
        cur.execute("""INSERT INTO knowledge_concept_projects (concept_id, project_id)
                       SELECT %s, project_id FROM knowledge_concept_projects WHERE concept_id = %s
                       ON CONFLICT DO NOTHING""", (cid, parent_id))
    action_id = _log(cur, "create_concept", f"Agent: created concept «{name}» — {reason}",
                     {"type": "concept_create", "concept_id": cid}, "concept", cid)
    return {"ok": True, "concept_id": cid, "action_id": action_id}


def t_move_concept(cur, concept_id, reason, new_parent_id=None):
    c = _one(cur, "SELECT id, name, parent_concept_id FROM knowledge_concepts WHERE id = %s", (concept_id,))
    if not c:
        raise ToolError("concept not found")
    if new_parent_id:
        cycle = _one(cur, """
            WITH RECURSIVE d AS (SELECT id FROM knowledge_concepts WHERE id = %s
                                 UNION ALL SELECT k.id FROM knowledge_concepts k JOIN d ON k.parent_concept_id = d.id)
            SELECT 1 AS x FROM d WHERE id = %s""", (concept_id, new_parent_id))
        if cycle:
            raise ToolError("cannot move a concept under itself or its descendants")
    if c["parent_concept_id"] == new_parent_id:
        raise ToolError("the concept is already there")
    return _proposal(agent.propose_concept_move, cur, concept_id, new_parent_id,
                     f"Move «{c['name']}»: {reason}", "brain", LLM_MODEL)


def t_link_concept_project(cur, concept_id, project_id):
    c = _one(cur, "SELECT name FROM knowledge_concepts WHERE id = %s", (concept_id,))
    p = _one(cur, "SELECT name FROM projects WHERE id = %s", (project_id,))
    if not c or not p:
        raise ToolError("concept or project not found")
    cur.execute("""INSERT INTO knowledge_concept_projects (concept_id, project_id) VALUES (%s, %s)
                   ON CONFLICT DO NOTHING""", (concept_id, project_id))
    if not cur.rowcount:
        raise ToolError("already linked")
    action_id = _log(cur, "link_concept_project", f"Linked «{c['name']}» to project {p['name']}",
                     {"type": "concept_project_link", "concept_id": concept_id, "project_id": project_id},
                     "concept", concept_id)
    return {"ok": True, "action_id": action_id}


def t_goals(cur):
    from routers import agent_goals
    return {"about_owner": agent_goals.get_about(cur)["about"] or None,
            "goals": agent_goals.goals_with_progress(cur, include_inactive=True, snapshots=True)}


def _goal_fields(args):
    fields = {k: v for k, v in args.items() if k not in ("reason", "metric_type", "metric_target", "goal_id")}
    if "metric_type" in args:
        fields["metric"] = {"type": args["metric_type"], "target": args.get("metric_target")}
    return fields


def t_propose_profile(cur, about, reason):
    from routers import agent_goals
    return _proposal(agent_goals.propose_profile, cur, about, reason, "brain", LLM_MODEL)


def t_propose_goal(cur, title, area, reason, **args):
    from routers import agent_goals
    fields = _goal_fields({"title": title, "area": area, **args})
    return _proposal(agent_goals.propose_goal, cur, fields, f"New goal «{title}»: {reason}",
                     source="brain", model=LLM_MODEL)


def t_propose_goal_update(cur, goal_id, reason, **args):
    from routers import agent_goals
    return _proposal(agent_goals.propose_goal, cur, _goal_fields(args), reason, goal_id=goal_id,
                     source="brain", model=LLM_MODEL)


def t_weekly_review(cur, text):
    from routers import agent_goals
    text = (text or "").strip()
    if len(text) < 40:
        raise ToolError("the review is too short")
    try:
        return {"ok": True, "message_id": agent_goals.save_weekly_review(cur, text, _ctx.get("session_id"))}
    except ValueError as e:
        raise ToolError(str(e))


def weekly_review_due(now=None):
    from routers import agent_goals
    conn = agent._conn()
    try:
        return agent_goals.weekly_review_due(agent._dict_cur(conn), now)
    except psycopg2.Error:
        return False
    finally:
        conn.close()


def t_create_reminder(cur, text, block_id=None, concept_id=None):
    text = re.sub(r"\s+", " ", text or "").strip()
    if not text or len(text) > 160:
        raise ToolError("text must be 1-160 chars")
    if _one(cur, "SELECT COUNT(*) AS n FROM agent_reminder WHERE status = 'open'")["n"] >= MAX_OPEN_REMINDERS:
        raise ToolError(f"there are already {MAX_OPEN_REMINDERS} open reminders; don't add more")
    stype, sid = ("block", block_id) if block_id else ("concept", concept_id) if concept_id else (None, None)
    cur.execute("""INSERT INTO agent_reminder (text, subject_type, subject_id) VALUES (%s, %s, %s) RETURNING id""",
                (text, stype, sid))
    rid = cur.fetchone()["id"]
    action_id = _log(cur, "create_reminder", text, {"reminder_id": rid}, stype, sid)
    cur.execute("UPDATE agent_action SET kind = 'reminder' WHERE id = %s", (action_id,))
    return {"ok": True, "reminder_id": rid}


def _parse_date(value):
    if not value:
        return local_today()
    try:
        d = date.fromisoformat(value)
    except ValueError:
        raise ToolError("date must be YYYY-MM-DD")
    if d < local_today() or d > local_today() + timedelta(days=60):
        raise ToolError("date must be between today and 60 days ahead")
    return d


def t_create_task(cur, title, date=None, part_of_day="morning"):
    title = (title or "").strip()
    if not title or len(title) > 120:
        raise ToolError("title must be 1-120 chars")
    d = _parse_date(date)
    if part_of_day not in ("morning", "afternoon", "evening"):
        raise ToolError("part_of_day must be morning, afternoon or evening")
    if _one(cur, """SELECT 1 AS x FROM task_occurrences o JOIN task t ON t.id = o.task_id
                    WHERE o.date = %s AND LOWER(t.name) = LOWER(%s)""", (d, title)):
        raise ToolError("that task already exists on that day")
    cur.execute("INSERT INTO task (name) VALUES (%s) RETURNING id", (title,))
    task_id = cur.fetchone()["id"]
    pos = _one(cur, "SELECT COALESCE(MAX(position), -1) + 1 AS p FROM task_occurrences WHERE date = %s", (d,))["p"]
    cur.execute("""INSERT INTO task_occurrences (task_id, date, position, completed, occurrence, intraday_spill)
                   VALUES (%s, %s, %s, FALSE, %s, 0)""", (task_id, d, pos, part_of_day))
    action_id = _log(cur, "create_task", f"Agent: task «{title}» on {d.isoformat()}",
                     {"type": "task_create", "task_id": task_id}, "task", task_id)
    return {"ok": True, "action_id": action_id}


def t_create_calendar_event(cur, title, date, start, duration_minutes=60):
    from routers import calendar
    title = (title or "").strip()
    if not title or len(title) > 120:
        raise ToolError("title must be 1-120 chars")
    d = _parse_date(date)
    m = re.fullmatch(r"(\d{1,2}):(\d{2})", start or "")
    if not m or int(m.group(1)) > 23 or int(m.group(2)) > 59:
        raise ToolError("start must be HH:MM")
    minutes = max(15, min(int(duration_minutes or 60), 240))
    start_dt = datetime.combine(d, dtime(int(m.group(1)), int(m.group(2))))
    end_dt = start_dt + timedelta(minutes=minutes)
    plain = cur.connection.cursor()
    calendar._ensure_day_slots(plain, d)
    try:
        calendar._ensure_no_time_overlap(plain, start_dt, end_dt)
    except HTTPException as e:
        raise ToolError(f"overlaps an existing event: {e.detail}")
    slot_start = start_dt.replace(minute=0)
    slot = _one(cur, "SELECT id FROM calendar_slot WHERE start_time = %s ORDER BY id LIMIT 1", (slot_start,))
    if not slot:
        cur.execute("INSERT INTO calendar_slot (start_time, end_time) VALUES (%s, %s) RETURNING id",
                    (slot_start, slot_start + timedelta(hours=1)))
        slot = cur.fetchone()
    pos = _one(cur, "SELECT COALESCE(MAX(position), -1) + 1 AS p FROM calendar_item WHERE calendar_slot_id = %s",
               (slot["id"],))["p"]
    cur.execute("""
        INSERT INTO calendar_item (calendar_slot_id, item_kind, title, position, duration_minutes, start_minute,
                                   start_time, end_time, featured)
        VALUES (%s, 'note', %s, %s, %s, %s, %s, %s, FALSE) RETURNING id
    """, (slot["id"], f"🤖 {title}", pos, minutes, start_dt.minute, start_dt, end_dt))
    item_id = cur.fetchone()["id"]
    action_id = _log(cur, "create_calendar_event", f"Agent: calendar «{title}» {d.isoformat()} {start}",
                     {"type": "calendar_create", "item_id": item_id}, "calendar_item", item_id)
    return {"ok": True, "action_id": action_id}


def t_remember(cur, text):
    text = (text or "").strip()[:500]
    if not text:
        raise ToolError("empty memory")
    if _one(cur, "SELECT COUNT(*) AS n FROM agent_memory")["n"] >= MAX_MEMORY:
        raise ToolError(f"memory is full ({MAX_MEMORY}); forget something first")
    cur.execute("INSERT INTO agent_memory (text) VALUES (%s) RETURNING id", (text,))
    return {"ok": True, "memory_id": cur.fetchone()["id"]}


def t_reply(cur, text):
    text = (text or "").strip()
    if not text:
        raise ToolError("empty message")
    if _ctx.get("trigger") != "chat":
        if _ctx.get("replies", 0) >= 1:
            raise ToolError("only one unsolicited message per session")
        sent = _one(cur, """SELECT COUNT(*) AS n FROM agent_message WHERE role = 'agent'
                            AND created_at >= %s AND session_id IN (SELECT id FROM agent_session WHERE trigger <> 'chat')""",
                    (agent._local_day_start(),))["n"]
        if sent >= MAX_PROACTIVE_MESSAGES_PER_DAY:
            raise ToolError("daily limit of unsolicited messages reached")
    cur.execute("INSERT INTO agent_message (role, text, status, session_id) VALUES ('agent', %s, 'sent', %s) RETURNING id",
                (text[:4000], _ctx.get("session_id")))
    _ctx["replies"] = _ctx.get("replies", 0) + 1
    return {"ok": True, "message_id": cur.fetchone()["id"]}


def t_forget(cur, memory_id):
    cur.execute("DELETE FROM agent_memory WHERE id = %s", (memory_id,))
    return {"ok": bool(cur.rowcount)}


HANDLERS = {
    "search_notes": t_search_notes, "read_concept": t_read_concept, "read_block": t_read_block,
    "concept_tree": t_concept_tree, "list_issues": t_list_issues, "review_stats": t_review_stats,
    "schedule": t_schedule, "focus_stats": t_focus_stats, "library": t_library, "welfare_today": t_welfare_today,
    "read_library_item": t_read_library_item, "search_sources": t_search_sources, "health": t_health,
    "math_stats": t_math_stats, "careers": t_careers, "projects": t_projects, "news": t_news,
    "link_concept_project": t_link_concept_project, "goals": t_goals, "propose_profile": t_propose_profile,
    "propose_goal": t_propose_goal, "propose_goal_update": t_propose_goal_update, "weekly_review": t_weekly_review,
    "patch_block": t_patch_block, "request_writing": t_request_writing, "create_concept": t_create_concept,
    "move_concept": t_move_concept, "create_reminder": t_create_reminder, "create_task": t_create_task,
    "create_calendar_event": t_create_calendar_event, "remember": t_remember, "forget": t_forget,
    "reply": t_reply,
}


def undo(cur, undo_data):
    """Undo brain-specific actions (called from agent.undo_action)."""
    kind = undo_data.get("type")
    if kind == "concept_create":
        if _one(cur, "SELECT 1 AS x FROM knowledge_blocks WHERE concept_id = %s", (undo_data["concept_id"],)) or \
                _one(cur, "SELECT 1 AS x FROM knowledge_concepts WHERE parent_concept_id = %s", (undo_data["concept_id"],)):
            raise HTTPException(409, "The concept has content now; delete it by hand")
        cur.execute("DELETE FROM knowledge_concept_projects WHERE concept_id = %s", (undo_data["concept_id"],))
        cur.execute("DELETE FROM knowledge_concepts WHERE id = %s", (undo_data["concept_id"],))
    elif kind == "concept_move":
        cur.execute("UPDATE knowledge_concepts SET parent_concept_id = %s WHERE id = %s",
                    (undo_data["old_parent_id"], undo_data["concept_id"]))
    elif kind == "task_create":
        cur.execute("DELETE FROM task_occurrences WHERE task_id = %s", (undo_data["task_id"],))
        cur.execute("DELETE FROM task WHERE id = %s", (undo_data["task_id"],))
    elif kind == "concept_project_link":
        cur.execute("DELETE FROM knowledge_concept_projects WHERE concept_id = %s AND project_id = %s",
                    (undo_data["concept_id"], undo_data["project_id"]))
    elif kind == "calendar_create":
        cur.execute("DELETE FROM calendar_item WHERE id = %s", (undo_data["item_id"],))
    else:
        return False
    return True


# ---------- session ----------

def _state_fingerprint(cur):
    """Cheap signature of 'has anything changed?'."""
    parts = []
    for sql in (
        "SELECT MAX(created_at) FROM knowledge_block_revision WHERE source = 'user'",
        "SELECT MAX(reviewed_at) FROM knowledge_review_log",
        "SELECT COUNT(*) FROM agent_finding WHERE status IN ('open', 'queued')",
        "SELECT MAX(COALESCE(resolved_at, created_at)) FROM agent_reminder",
        "SELECT MAX(COALESCE(undone_at, created_at)) FROM agent_action",
        "SELECT MAX(finished_at) FROM agent_task",
        "SELECT MAX(updated_at) FROM agent_settings",
    ):
        cur.execute("SAVEPOINT fp")
        try:
            cur.execute(sql)
            parts.append(str(list(cur.fetchone().values())[0]))
            cur.execute("RELEASE SAVEPOINT fp")
        except psycopg2.Error:
            cur.execute("ROLLBACK TO SAVEPOINT fp")
            parts.append("-")
    for sql in ("SELECT MAX(started) FROM pomodoro_focus_log", "SELECT MAX(id) FROM calendar_item"):
        cur.execute("SAVEPOINT fp")
        try:
            cur.execute(sql)
            parts.append(str(list(cur.fetchone().values())[0]))
            cur.execute("RELEASE SAVEPOINT fp")
        except psycopg2.Error:
            cur.execute("ROLLBACK TO SAVEPOINT fp")
    return intel_cards.content_hash(*parts)


def situation(cur):
    """Compact report the model starts each session with."""
    from routers import agent_goals
    out = {"now": local_now().strftime("%A %Y-%m-%d %H:%M")}
    cur.execute("SAVEPOINT owner_block")
    try:
        out["owner"] = agent_goals.situation_block(cur)
        cur.execute("RELEASE SAVEPOINT owner_block")
    except Exception as e:  # goals must never break a session
        cur.execute("ROLLBACK TO SAVEPOINT owner_block")
        out["owner"] = {"error": f"could not load profile/goals: {e}"}
    out["intel"] = _one(cur, """SELECT (SELECT COUNT(*) FROM knowledge_concepts) AS concepts,
                                      (SELECT COUNT(*) FROM knowledge_blocks) AS blocks""")
    out["issues_by_kind"] = {r["kind"]: r["n"] for r in _rows(cur, """
        SELECT kind, COUNT(*) AS n FROM agent_finding WHERE status IN ('open', 'queued', 'skipped') GROUP BY kind""")}
    out["recently_edited_by_owner"] = _rows(cur, """
        SELECT DISTINCT ON (r.block_id) r.block_id, COALESCE(b.name, c.name) AS title, r.created_at
        FROM knowledge_block_revision r JOIN knowledge_blocks b ON b.id = r.block_id
        JOIN knowledge_concepts c ON c.id = b.concept_id
        WHERE r.source = 'user' AND r.created_at > NOW() - INTERVAL '3 days'
        ORDER BY r.block_id, r.created_at DESC LIMIT 10""")
    out["your_actions_last_24h"] = _rows(cur, """
        SELECT kind, summary, status, created_at FROM agent_action
        WHERE created_at > NOW() - INTERVAL '1 day' ORDER BY created_at DESC LIMIT 15""")
    out["undone_by_owner_last_30d"] = _rows(cur, """
        SELECT kind, summary, undone_at FROM agent_action
        WHERE status = 'undone' AND undone_at > NOW() - INTERVAL '30 days' ORDER BY undone_at DESC LIMIT 15""")
    out["dismissed_reminders_last_30d"] = [r["text"] for r in _rows(cur, """
        SELECT text FROM agent_reminder WHERE status = 'dismissed' AND resolved_at > NOW() - INTERVAL '30 days'
        ORDER BY resolved_at DESC LIMIT 10""")]
    out["open_reminders"] = [r["text"] for r in _rows(cur, "SELECT text FROM agent_reminder WHERE status = 'open'")]
    out["proposals_waiting_for_owner"] = _rows(cur, """
        SELECT id, tool, block_id, concept_id, summary, created_at FROM agent_proposal
        WHERE status = 'pending' ORDER BY created_at DESC LIMIT 10""")
    out["proposals_rejected_last_30d"] = _rows(cur, """
        SELECT tool, block_id, concept_id, summary FROM agent_proposal
        WHERE status = 'rejected' AND resolved_at > NOW() - INTERVAL '30 days' ORDER BY resolved_at DESC LIMIT 10""")
    out["writing_queue"] = _one(cur, """SELECT COUNT(*) FILTER (WHERE status = 'pending') AS pending,
                                              COUNT(*) FILTER (WHERE status = 'in_progress') AS running
                                       FROM agent_task""")
    out["local_writer_online"] = _one(cur, """SELECT EXISTS (SELECT 1 FROM knowledge_worker_heartbeat
                                              WHERE last_seen > NOW() - INTERVAL '10 minutes') AS online""")["online"]
    out["paused_actions"] = sorted(agent._paused_kinds(cur))
    out["memory"] = _rows(cur, "SELECT id, text FROM agent_memory ORDER BY id")
    out["recent_conversation"] = list(reversed(_rows(cur, """
        SELECT role, text, created_at FROM agent_message ORDER BY id DESC LIMIT 12""")))
    return out


def summarize_events(events):
    """Compact view of what the owner just did."""
    if not events:
        return None
    out = {"count": len(events), "since": min(e["created_at"] for e in events)}
    by = {}
    for e in events:
        by.setdefault(e["kind"], []).append(e["data"] or {})
    if "block_saved" in by:
        seen = {}
        for d in by["block_saved"]:
            seen[d.get("block_id")] = d.get("title")
        out["blocks_edited"] = [{"block_id": k, "title": v} for k, v in seen.items()][:15]
    if "concept_created" in by:
        out["concepts_created"] = by["concept_created"][:10]
    if "card_reviewed" in by:
        r = by["card_reviewed"]
        out["reviews"] = {"cards": len(r), "forgotten": sum(1 for d in r if d.get("rating") == 1),
                          "lapses": sum(1 for d in r if d.get("lapse")),
                          "new_leeches": [d.get("block_id") for d in r if d.get("leech")],
                          "blocks_with_forgotten_cards": sorted({d.get("block_id") for d in r if d.get("rating") == 1})[:15]}
    if "focus_finished" in by:
        out["pomodoros_finished"] = len(by["focus_finished"])
    if "calendar_changed" in by:
        out["calendar_changes"] = by["calendar_changed"][:10]
    if "task_checked" in by:
        out["tasks_completed"] = sum(1 for d in by["task_checked"] if d.get("completed"))
    known = {"block_saved", "concept_created", "card_reviewed", "focus_finished", "calendar_changed", "task_checked"}
    for kind, items in by.items():
        if kind not in known:
            out.setdefault("other_activity", {})[kind] = items[-5:]
    return out


def _execute(cur, name, args, budget):
    if name not in HANDLERS:
        raise ToolError(f"unknown tool {name}")
    if name in get_settings(cur)["disabled_tools"]:
        raise ToolError(f"{name} is disabled by the owner")
    if name in WRITE_TOOLS:
        if budget["writes"] >= MAX_WRITES_PER_SESSION:
            raise ToolError("write limit for this session reached; call finish")
        today = _one(cur, """SELECT COUNT(*) AS n FROM agent_action
                             WHERE source = 'brain' AND created_at >= %s""", (agent._local_day_start(),))["n"]
        if today >= MAX_ACTIONS_PER_DAY:
            raise ToolError("daily action limit reached; call finish")
        if _paused(cur, name):
            raise ToolError(f"{name} is paused: the owner undid it several times recently")
    cur.execute("SAVEPOINT tool")
    try:
        result = HANDLERS[name](cur, **args)
        cur.execute("RELEASE SAVEPOINT tool")
    except ToolError:
        cur.execute("ROLLBACK TO SAVEPOINT tool")
        raise
    except TypeError as e:
        cur.execute("ROLLBACK TO SAVEPOINT tool")
        raise ToolError(f"bad arguments: {e}")
    except psycopg2.Error as e:
        cur.execute("ROLLBACK TO SAVEPOINT tool")
        raise ToolError(f"database error: {str(e).splitlines()[0]}")
    if name in WRITE_TOOLS:
        budget["writes"] += 1
    return result


def run_session(force=False, trigger="hourly"):
    """One autonomous session (hourly | events | chat). Returns a summary dict."""
    if not _session_lock.acquire(blocking=False):
        return {"status": "busy"}
    try:
        return _run_session(force, trigger)
    finally:
        _ctx.clear()
        _session_lock.release()


def _run_session(force, trigger):
    conn = agent._conn()
    cur = agent._dict_cur(conn)
    try:
        # Another API process may be mid-session.
        if _one(cur, """SELECT 1 AS x FROM agent_session WHERE status = 'running'
                        AND started_at > NOW() - INTERVAL '10 minutes'"""):
            return {"status": "busy"}
        fp = _state_fingerprint(cur)
        if trigger == "hourly":
            last = _one(cur, """SELECT fingerprint, started_at FROM agent_session
                                WHERE status IN ('done', 'skipped') ORDER BY id DESC LIMIT 1""")
            if not force and last and last["fingerprint"] == fp and \
                    datetime.now(timezone.utc) - last["started_at"] < FORCE_SESSION_EVERY:
                cur.execute("INSERT INTO agent_session (status, fingerprint, finished_at, summary, trigger) "
                            "VALUES ('skipped', %s, NOW(), 'Nothing changed', 'hourly')", (fp,))
                conn.commit()
                return {"status": "skipped"}
        cur.execute("INSERT INTO agent_session (model, fingerprint, trigger) VALUES (%s, %s, %s) RETURNING id",
                    (LLM_MODEL, fp, trigger))
        session_id = cur.fetchone()["id"]
        cur.execute("""UPDATE agent_event SET session_id = %s WHERE session_id IS NULL
                       RETURNING kind, data, created_at""", (session_id,))
        events = cur.fetchall()
        cur.execute("""UPDATE agent_message SET status = 'seen', session_id = %s
                       WHERE role = 'owner' AND status = 'pending' RETURNING id, text, channel, created_at""", (session_id,))
        inbox = sorted(cur.fetchall(), key=lambda m: m["id"])
        conn.commit()
        _ctx.update(session_id=session_id, trigger="chat" if inbox else trigger, replies=0)

        tools = tools_for(cur)
        messages = [
            {"role": "system", "content": system_prompt(cur)},
            {"role": "user", "content": "SITUATION REPORT:\n" + json.dumps(situation(cur), default=_jsonable,
                                                                             ensure_ascii=False)},
        ]
        ev = summarize_events(events)
        wake = [f"WAKE-UP REASON: {_ctx['trigger']}"]
        if trigger == "weekly":
            wake.append("IT IS TIME FOR THE WEEKLY REVIEW. Use the goals tool (it includes last week's snapshot), "
                        "look at what happened this week, then post it with weekly_review (in Spanish). You may "
                        "then plan next week (tasks/events/reminders) and propose goal changes if needed.")
        if ev:
            wake.append("WHAT THE OWNER JUST DID:\n" + json.dumps(ev, default=_jsonable, ensure_ascii=False))
        if inbox:
            wake.append("NEW MESSAGES FROM THE OWNER (he is waiting; answer with reply):\n"
                        + "\n".join(f"- {m['text']}" + (" [from his watch: reply in max 200 chars, plain text, "
                                                         "no markdown/emoji]" if m.get("channel") == "watch" else "")
                                     for m in inbox))
        messages.append({"role": "user", "content": "\n\n".join(wake)})
        conn.commit()
        budget = {"writes": 0}
        summary, steps, status, error = None, 0, "done", None
        try:
            while steps < MAX_STEPS:
                reply = chat(messages, tools)
                calls = reply.get("tool_calls") or []
                messages.append({"role": "assistant", "content": reply.get("content"),
                                 **({"tool_calls": [{"id": c["id"], "type": "function",
                                                     "function": {"name": c["name"], "arguments": c["arguments"]}}
                                                    for c in calls]} if calls else {})})
                if not calls:
                    summary = (reply.get("content") or "").strip()[:500] or summary
                    break
                finished = False
                for c in calls:
                    steps += 1
                    args = {}
                    try:
                        args = json.loads(c["arguments"] or "{}")
                        if not isinstance(args, dict):
                            args = {}
                            raise ToolError("arguments must be a JSON object")
                        if c["name"] == "finish":
                            summary = str(args.get("summary") or "")[:500]
                            finished = True
                            result = {"ok": True}
                        else:
                            result = _execute(cur, c["name"], args, budget)
                        conn.commit()
                    except ToolError as e:
                        conn.rollback()
                        result = {"error": str(e)}
                    except json.JSONDecodeError:
                        result = {"error": "arguments were not valid JSON"}
                    text = _clip(json.dumps(result, default=_jsonable, ensure_ascii=False), RESULT_CHARS)
                    cur.execute("""INSERT INTO agent_session_step (session_id, n, tool, args, result)
                                   VALUES (%s, %s, %s, %s, %s)""",
                                (session_id, steps, c["name"], json.dumps(args, default=_jsonable), text))
                    conn.commit()
                    messages.append({"role": "tool", "tool_call_id": c["id"], "content": text})
                if finished:
                    break
        except Exception as e:
            conn.rollback()
            status, error = "failed", str(e)[:1000]
        if inbox and not _ctx.get("replies"):
            # Never leave the owner without an answer.
            fallback = summary or ("Sorry, I hit an error and couldn't finish." if error else "Done.")
            cur.execute("INSERT INTO agent_message (role, text, status, session_id) VALUES ('agent', %s, 'sent', %s)",
                        (fallback, session_id))
        if inbox:
            cur.execute("UPDATE agent_message SET status = 'answered' WHERE id = ANY(%s)", ([m["id"] for m in inbox],))
        cur.execute("""UPDATE agent_session SET finished_at = NOW(), status = %s, steps = %s, writes = %s,
                              summary = %s, error = %s WHERE id = %s""",
                    (status, steps, budget["writes"], summary, error, session_id))
        conn.commit()
        return {"status": status, "session_id": session_id, "steps": steps, "writes": budget["writes"],
                "summary": summary, "error": error}
    finally:
        conn.close()


def maybe_react(now=None):
    """Run a session now if the owner wrote (immediately) or was active and has
    been idle for REACTION_DELAY (at most once per MIN_REACTIVE_GAP)."""
    now = now or datetime.now(timezone.utc)
    conn = agent._conn()
    try:
        cur = agent._dict_cur(conn)
        chat = _one(cur, "SELECT COUNT(*) AS n FROM agent_message WHERE role = 'owner' AND status = 'pending'")["n"]
        ev = _one(cur, "SELECT COUNT(*) AS n, MAX(created_at) AS last FROM agent_event WHERE session_id IS NULL")
        last_reactive = _one(cur, """SELECT MAX(started_at) AS t FROM agent_session
                                     WHERE trigger = 'events' AND status <> 'skipped'""")["t"]
    finally:
        conn.close()
    if chat:
        return run_session(trigger="chat")
    if ev["n"] and now - ev["last"] >= REACTION_DELAY and \
            (last_reactive is None or now - last_reactive >= MIN_REACTIVE_GAP):
        return run_session(trigger="events")
    return None


def last_session(cur):
    return _one(cur, """SELECT id, status, started_at, finished_at, steps, writes, summary, error
                        FROM agent_session WHERE status <> 'skipped' ORDER BY id DESC LIMIT 1""")

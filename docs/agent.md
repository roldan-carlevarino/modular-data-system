# Knowledge agent

An autonomous agent that watches the dashboard and improves your knowledge base on its own.

**It never edits your notes on its own.** Changes to an existing Intel block (completions, rewrites,
link fixes, small patches) and moves in the concept tree become **proposals** you accept or reject
(Home › Agent › 📝). Everything else — reminders, tasks, calendar blocks, new concepts and the first
note of an empty concept (marked with a `🤖` post-it) — it does directly, and you can undo it.

It has two modes:

- **Brain mode** (default when `OPENAI_API_KEY` is set, `AGENT_BRAIN=1`): an LLM decides what to do.
- **Rule mode** (no OpenAI key, or `AGENT_BRAIN=0`): fixed rules decide, the LLM only writes.

## Brain mode (`routers/agent_brain.py`)

The agent is always on. A session starts when:

- **You do something** — saving/creating a block or concept, reviewing cards, finishing a pomodoro,
  changing the calendar, ticking a task, adding a Library item/note or changing its status, finishing a
  math session, changing a job application, starting a gym session, logging weight or sleep/stress. Routers call `agent_events.emit()`; once you have been idle
  for `AGENT_REACTION_DELAY_MIN` (default 2) a short *events* session runs, at most once every
  `AGENT_MIN_REACTIVE_GAP_MIN` (default 5). The model receives a summary of what you just did.
- **You write to it** — Home › Agent › 💬 opens a chat; the message starts a session right away (or
  right after the one running). It answers with the `reply` tool and can act in the same session; if
  it never replies you still get its summary. Outside a chat it may message you proactively (max 1 per
  session, 5 per day); its latest message shows in the Agent panel.
- **Every `AGENT_SESSION_MINUTES`** (default 60) in the background — skipped when nothing changed since
  the last one, but at least every 6 h. The detectors below refresh their findings first; they are only
  *information* for the model.

Only one session runs at a time (in-process lock + a `running` row check). The scheduler ticks every
20 s. API: `POST /agent/chat {text}`, `GET /agent/chat?after_id=` (`{messages, thinking}`).

The model (`AGENT_LLM_MODEL`, default `gpt-4.1-mini`) receives a situation report (issues by kind,
blocks you edited recently, its own actions in the last 24 h, **what you undid or dismissed**, open
reminders, writing queue, whether the Mac is online, paused actions, its memory) and then runs a tool
loop — up to `AGENT_MAX_STEPS` (20) tool calls — until it calls `finish`:

| Read | Write (at most `AGENT_MAX_WRITES_PER_SESSION` = 6 per session, `AGENT_MAX_ACTIONS_PER_DAY` = 30 per day) |
|---|---|
| `search_notes`, `read_concept`, `read_block`, `concept_tree` | `patch_block` — **proposes** an exact small edit (find/replace once, can't remove > 20 %) |
| `list_issues` (detector findings) | `request_writing` — complete / rewrite (→ **proposal**) / create (direct), written by the Mac with the model's instructions |
| `review_stats` (due, retention, weakest concepts) | `create_concept`; `move_concept` (→ **proposal**) |
| `schedule` (calendar + tasks), `focus_stats` (pomodoro per project), `projects` | `create_reminder` (max 5 open), `create_task`, `create_calendar_event` (no overlaps) |
| `library` (search/status), `read_library_item` (summary, your notes, highlights) | `link_concept_project` (metadata only) |
| `search_sources` (Knowledge Engine chunks, to ground what it writes) | `remember` / `forget` (its long-term memory, max 40 entries) |
| `welfare_today`, `health` (gym, water, weight, sleep/stress, menu) | `reply` (chat) |
| `math_stats` (trend + weakest operations), `careers` (applications, deadlines, top opportunities + gaps, skills), `news` (RSS) | |

Module reads degrade gracefully: if a module's tables don't exist in a deployment, the tool returns
`unavailable` instead of failing the session.

### Proposals

`agent_proposal` stores the suggested new text and a hash of the block when it was proposed. In the
review modal you see a line diff and **Accept** (applied without a post-it, logged as an action you
can still ↶ undo) or **Reject**. If you edit the block meanwhile the proposal becomes `stale` and
can't be accepted; a new proposal for the same block supersedes the old one. At most 10 are pending.
Rejected proposals are shown to the model (so it doesn't repeat them) and rejecting the same tool 3
times in 30 days pauses it, like undos. API: `GET /agent/proposals?status=pending`,
`POST /agent/proposals/{id}/accept|reject`.

### About you and your goals (Home › Agent › ⚙) — `routers/agent_goals.py`

What the agent works towards. Every session starts with an `owner` block in the situation report:

- **About you** (`agent_profile`): free text — who you are, what you study/work on, how you like to work.
- **Goals** (`agent_goal`): title, area (study/career/health/project/personal), priority 1–3, target date,
  optional **metric** and links to Intel concepts, projects and job applications. Up to 12 active.
- **Measured progress** per goal, from dashboard data: recall / notes / cards due / open issues of the
  linked concepts (and their sub-concepts), focus hours on the linked projects (7 and 30 days), status
  and deadlines of the linked applications, and the metric: `recall`, `focus_hours_per_week`,
  `gym_sessions_per_week`, `sleep_hours_avg`, `math_score_per_min`, `applications_sent`, `weight_kg`.
  Simple risk signals are added (deadline close with the metric far from target, low recall, many
  cards due, no focus time). Missing modules give `null`, never errors.
- The operating rules require every action/advice to serve a goal (or your wellbeing) and to say which.
- **The agent never edits them**: `propose_profile`, `propose_goal`, `propose_goal_update` create
  proposals (shown as a text diff in the 📝 modal); your own edits make pending goal proposals stale.
- **Interview**: with no profile and no goals, the situation report tells the agent to interview you
  the next time you write; the ⚙ modal has a *Let the agent interview me* button that opens the chat.
- **Weekly review**: on `AGENT_WEEKLY_REVIEW_DAY` (default Sunday) from `AGENT_WEEKLY_REVIEW_HOUR`
  (19) the scheduler runs a `weekly` session (only with active goals; once per week, one attempt per
  20 h). The agent posts it with `weekly_review` (chat message `kind = weekly_review`, 📅 on Home) and a
  progress snapshot per goal is stored (`agent_goal_snapshot`) so next week's review can compare.

API: `GET/PUT /agent/profile`, `POST /agent/goals`, `PATCH|DELETE /agent/goals/{id}`.

### Guidelines and allowed actions (Home › Agent › ⚙)

The system prompt is `fixed frame + your guidelines + fixed operating rules`. From the dashboard you
edit the guidelines (mission, priorities, behaviour — defaults in `agent_brain.DEFAULT_GUIDELINES`)
and switch individual tools off; disabled tools are not offered to the model and are rejected if it
calls them. The operating rules and limits can't be overridden from the guidelines. Every change
keeps the previous version (`agent_guidelines_history`, restorable) and triggers a session on the
next hourly tick. The same modal lists the last sessions step by step.
API: `GET/PUT /agent/settings` (`{guidelines, disabled_tools, reset}`), `POST /agent/settings/restore/{id}`,
`GET /agent/sessions`.

Hybrid: OpenAI thinks and decides on Railway 24/7; long writing goes to the Mac's `AGENT_MODEL` and is
validated/applied exactly like rule-mode writing. Every tool call and result is logged in
`agent_session_step`; the Home panel shows the last session's summary (🧠). Tool errors (bad ids,
guardrails) are returned to the model so it can adapt. `POST /agent/run` forces a session.

## Rule mode loop

Code: `backend/app/api/routers/agent.py`, `process_agent` in `agents/knowledge-worker/worker.py`,
Home panel `clients/dashboard-web/home/agent.js`, T-Watch lock-screen line (`refresh_lock_agent_notification`).

## Loop

A background thread in the API runs a cycle every `AGENT_DETECT_HOURS` (default 6; first run two
minutes after startup; `POST /agent/run` forces one):

1. **Detectors** (SQL/Python, no LLM) produce *findings*:

   | Finding | Rule | What the agent does |
   |---|---|---|
   | `block_todo` | `TODO`/`TBD`/`FIXME`/`PENDIENTE`/`COMPLETAR`, `???`, `...` lines, empty `##` sections | LLM completes the block |
   | `block_thin` | < 120 chars of prose (no code/diagrams/images) | LLM completes the block |
   | `concept_empty` | concept with no blocks and no children | LLM writes a first note |
   | `weak_block` | ≥ 2 cards with ≥ 3 lapses, or a leech | LLM rewrites it to be easier to remember |
   | `broken_link` | `[[X]]` to a concept that doesn't exist | fixes typos (≥ 0.85 similarity), reminder otherwise |
   | `fading_concept` | average recall < 70 % with cards due | reminder to review it |
   | `duplicate_blocks` / `duplicate_concepts` | ≥ 60 % shared 3-word shingles / same name | reminder |
   | `undocumented_project` | ≥ 3 h of pomodoro focus in 30 days and fewer than 1 block per 4 h | reminder |

2. **Rule actions** run immediately; **writing tasks** are queued (`agent_task`) for the local
   knowledge worker, which runs them with `AGENT_MODEL` on Ollama. Local only: if the Mac is off,
   writing waits (rules and reminders keep working).
3. The backend **validates** the LLM output and turns it into a proposal (a first note for an empty
   concept is added directly):
   confidence ≥ 0.6; completions must keep ≥ 70 % of the existing lines and not get shorter;
   rewrites must keep ≥ 60 % of the length and every `$$…$$` formula.

## Guardrails

- At most `AGENT_MAX_EDITS_PER_DAY` (default 10) writing tasks per day.
- Never touches a block you edited in the last 24 h, nor a block it rewrote in the last 7 days.
- Existing blocks are only changed through proposals you accept; blocks it creates get a post-it
  `🤖 Agent: …`; your own post-its are kept.
- Brain actions (concepts, moves, tasks, calendar events, reminders) are undoable too; created concepts
  can only be undone while they are still empty.
- Every change is in `agent_action` with what is needed to undo it, and block snapshots (yours and
  the agent's) go to `knowledge_block_revision` (`GET /agent/blocks/{id}/revisions`).
- **Undo** from Home: restores the block (refused if you edited it afterwards), deletes created
  blocks, and marks the finding as dismissed so it isn't redone. Undoing 3 changes of the same
  kind within 30 days pauses that kind.
- Review cards of edited blocks are regenerated automatically (see `docs/intel-review.md`).

## Where it talks to you

- **Home › Agent** panel (first slide of the bottom-left carousel, which stops while hovered):
  reminders (✓ done / ✕ dismiss) and the last 7 days of changes (↶ undo, click to open in Intel).
- **T-Watch** lock screen: one amber line `AI: …` with the newest reminder, pending proposals or
  today's edit count, refreshed every 5 min (battery saver) and lighting the screen when it changes.
- **T-Watch › Agent** (menu tile): three canned questions ("What should I do now?", "Quiz me…", "How is
  my day going?") sent as `POST /agent/chat {text, channel: "watch"}`; the model answers in ≤ 200
  plain characters and the watch polls `GET /agent/watch/reply` every 3 s (up to ~90 s).
- **Voice** (`agents/voice`, `VOICE_TARGET=agent`): spoken questions go to the agent the same way
  (`/agent/watch/reply?after_id=&raw=true`).

## API (`/agent`, authenticated)

| Method | Path | Purpose |
|---|---|---|
| GET | `/briefing` | Reminders, recent actions, queue and worker status, paused kinds |
| GET | `/watch` | `{text, reminders, edits_today}` — ASCII, no quotes (watch parser) |
| GET | `/watch/reply` | `{status: thinking\|done\|none, text}` — answer to the latest watch message |
| GET | `/proposals` | Proposed note changes with before/after |
| POST | `/proposals/{id}/accept\|reject` | Resolve a proposal |
| POST | `/actions/{id}/undo` | Undo a change |
| POST | `/reminders/{id}` | `{status: done\|dismissed}` |
| POST | `/run` | Run a cycle now |
| GET | `/blocks/{id}/revisions` | Block history |
| POST | `/worker/claim`, `/worker/tasks/{id}/result\|fail\|release` | Knowledge worker |

## Model

Writing needs a stronger model than flashcards. Set `AGENT_MODEL` on the worker (default: the
flashcard model). On an 8 GB Apple-silicon Mac Mini, `qwen3:8b` (Q4, ~5 GB) is the largest
practical choice; Ollama swaps it with the flashcard model, so only one runs at a time.
`AGENT_NUM_CTX` (default 8192) sets its context window.

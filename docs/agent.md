# Knowledge agent

An autonomous agent that watches the dashboard and improves your knowledge base on its own.

**It never edits your notes on its own.** Changes to an existing Intel block (completions, rewrites,
link fixes, small patches) and moves in the concept tree become **proposals** you accept or reject
(Agent › Inbox). Other actions — reminders, tasks, calendar events, new concepts and the first
note of an empty concept (marked with a `🤖` post-it) — it does directly. Most direct actions can
be undone; real-time Pomodoro actions cannot.

It has two modes:

- **Brain mode** (default when `OPENAI_API_KEY` is set, `AGENT_BRAIN=1`): an LLM decides what to do.
- **Rule mode** (no OpenAI key, or `AGENT_BRAIN=0`): fixed rules decide, the LLM only writes.

## Brain mode (`agent/brain/`)

The agent is always on. A session starts when:

- **You do something** — saving/creating a block or concept, reviewing cards, finishing a pomodoro,
  changing the calendar, ticking a task, adding a Library item/note or changing its status, finishing a
  math session, changing a job application, starting a gym session, logging weight or sleep/stress. Routers call `agent_events.emit()`; once you have been idle
  for `AGENT_REACTION_DELAY_MIN` (default 2) a short *events* session runs, at most once every
  `AGENT_MIN_REACTIVE_GAP_MIN` (default 5). The model receives a summary of what you just did.
- **You write to it** — Agent › Chat; the message starts a session right away (or
  right after the one running). It answers with the `reply` tool and can act in the same session; if
  it never replies you still get its summary. Outside a chat it may message you proactively (max 1 per
  session, 5 per day); its latest message shows in the Agent panel.
- **Every `AGENT_SESSION_MINUTES`** (default 60) in the background — skipped when nothing changed since
  the last one, but at least every 6 h. The detectors below refresh their findings first; they are only
  *information* for the model.

Only one session runs at a time (in-process lock + a `running` row check). The scheduler ticks every
20 s. API: `POST /agent/chat {text}`, `GET /agent/chat?after_id=` (`{messages, thinking}`).

The model (`AGENT_LLM_MODEL`, default `gpt-5.4-mini`) uses the Responses API with high reasoning effort
and no stored responses; encrypted reasoning items are carried between tool calls within a session.
Higher reasoning effort can increase latency and token costs.
Other configured models retain Chat Completions. The agent receives a situation report (issues by kind,
blocks you edited recently, its own actions in the last 24 h, **what you undid or dismissed**, open
reminders, writing queue, whether the Mac is online, paused actions, its memory) and then runs a tool
loop — up to `AGENT_MAX_STEPS` (20) tool calls — until it calls `finish`:

| Read | Write |
|---|---|
| `search_notes`, `read_concept`, `read_block`, `concept_tree` | `patch_block` — **proposes** an exact small edit (find/replace once, can't remove > 20 %) |
| `list_issues` (detector findings) | `request_writing` — complete / rewrite (→ **proposal**) / create (direct), written by the Mac with the model's instructions |
| `review_stats` (due, retention, weakest concepts) | `create_concept`; `move_concept` (→ **proposal**) |
| `list_review_cards`, `read_review_card`, `get_review_settings` | create, edit, suspend, reactivate, regenerate or delete cards; update review settings |
| `schedule` (calendar + tasks), `recurring_tasks`, `find_calendar_events`, `calendar_templates`, `calendar_series`, `focus_stats`, `current_pomodoro`, `projects` | `create_reminder`, `create_task`, calendar actions, start/adjust/switch/focus/end Pomodoro |
| `library` (search/status), `read_library_item` (summary, your notes, highlights) | `link_concept_project` (metadata only) |
| `search_sources` (Knowledge Engine chunks, to ground what it writes) | `remember` / `forget` (its long-term memory, max 40 entries) |
| `welfare_today`, `health`, `gym_exercises`, `gym_history`, `mental_today`, `health_menu`, `shopping_list` | water, weight, wellbeing, weekly menu, meal tracking, shopping and gym set actions |
| `math_stats` (trend + weakest operations), `careers` (applications, deadlines, top opportunities + gaps, skills), `news` (RSS) | |

Some module reads return `unavailable` if their tables do not exist; gym and Healthcare tools instead
report database errors explicitly. Gym sets use the existing gym log and cannot
overwrite an existing set number; undo refuses if a recorded set has since been changed.
Healthcare edits require a chat request and can be undone unless the affected record has changed since.
Pomodoro controls also require a chat request; real-time timer actions cannot be undone. The agent can
set study and rest durations when starting, and set, add or subtract remaining time on either timer
without switching it. These changes apply only to that session; defaults remain 3 hours study and
30 minutes rest. The dashboard refreshes its timer periodically to reflect changes made elsewhere.
There is no separate per-session write limit or daily brain-action limit. `AGENT_MAX_STEPS` still limits
tool calls per session, and the daily AI spending limit remains in effect. The former
`AGENT_MAX_WRITES_PER_SESSION` and `AGENT_MAX_ACTIONS_PER_DAY` environment variables are no longer used.

### Review cards

The agent can search cards with pagination, read their questions and answers, and inspect review settings and generation jobs.
On an independently verified chat request it can create cards from an Intel block, edit AI or agent cards,
suspend/reactivate cards, queue regeneration for a block, and change review settings. Card edits and settings
changes are undoable if their state has not changed. Agent-created cards are treated as separately authored
cards by the generator and are not retired by regeneration. Regeneration is asynchronous, can rewrite or
retire existing AI cards, and cannot be undone. Permanent deletion of an AI or agent card also deletes its
review history and cannot be undone; it requires an explicit request to delete both permanently. Suspend
duplicates instead when permanent deletion was not requested. No agent tool grades cards.

### Water and calendar

- Recurring tasks are separate from calendar events. The agent can inspect active task schedules and
  their occurrence templates, then stop selected task schedules after an independent intent check.
  Stopping affects only future generation: existing occurrences, including today, and history remain.
  The action is audited and undoable unless the task, schedules or templates changed afterwards.
  Task creation requested in chat is independently checked too; it cannot substitute a reminder task
  for the action requested by the owner.
- When you state a quantity of water, the agent can add that amount; when you explicitly say you
  reached the daily goal, it can record the difference up to the configured goal. It must ask if the
  amount or intent is unclear. Undo adds a compensating log entry rather than removing later entries.
  The water panel and welfare index refresh when you open Healthcare.
- Calendar events may overlap; both are kept and conflicts are reported. Events can last up to 24
  hours. Calendar writes run directly only when requested in chat and independently checked against
  the current owner message. A second model call verifies the operation and details; malformed,
  unavailable or inconclusive checks fail closed. There is also a deterministic guard against using
  creation to satisfy a removal-only request. These checks reduce errors, but an LLM can still make
  mistakes. The extra verification uses the configured model and contributes to the AI budget.
- The agent can inspect old weekly templates and stop selected templates and matching future events.
  Legacy events have no template provenance: matches use title, weekday, time, duration and kind, so
  they can include manually created events. The check must find that the owner requested all matching
  future events; otherwise the agent should ask. Specific IDs may be excluded. Past events and newer
  recurrence series are not removed. Calendar changes during verification abort the action; undo restores
  the recorded rows only if safe. The calendar API and cron must be deployed together for their shared lock.
- A requested replacement of weekly templates with a new recurring series is one independently verified,
  atomic and undoable action. It currently starts today at a future time. Removing matching events requires
  explicit acceptance that they may be manual; selected matches can instead be preserved.
- Deleting one calendar event is a separate action. Deleting a generated occurrence leaves its newer
  recurrence series active; the deleted occurrence does not reappear, and undo restores its link if unchanged.
- A paginated title search can inspect future events without generating occurrences. A separately verified
  bulk action deletes matching future events (up to 500 matches), preserving recorded series and events
  matching any known weekly template, including inactive ones. Missing provenance does not prove that an
  event was manual: events from deleted or edited templates may be indistinguishable, so deletion requires
  explicit authorization for matching events of unknown origin. The action records deleted rows for undo,
  checks for concurrent changes and refuses unsafe restoration. Past events are preserved.
- Historical undo pauses from the old unverified calendar tools no longer prevent checked calendar
  actions. Repeated undo of checked actions can still pause the corresponding tool; explicitly disabled
  tools remain disabled. Checked actions remain recorded in the audit trail.
- Recurring events support daily, weekly (one or more weekdays), monthly and yearly frequencies,
  intervals and an end date or no end date. Monthly/yearly dates that do not exist in a month/year
  (such as February 31 or February 29 in a non-leap year) are skipped. Occurrences are generated
  when calendar or schedule views request their dates; deleting or moving one affects only that
  occurrence. Undoing the original series removes its generated occurrences unless one was edited,
  in which case undo is refused. Weekly templates and these series are separate mechanisms.
- In chat, the agent can inspect series IDs and edit a series' title, start time, duration, frequency,
  interval, weekdays and end date after an independent intent check. The original start date remains the
  anchor for recurrence calculations, including monthly/yearly dates and multiweek intervals. Each edit
  takes effect from the requested future date, or from today if neither the old nor new occurrence has
  started; otherwise it begins tomorrow. Past versions are retained, and individually edited or deleted
  occurrences are preserved. Future unchanged occurrences outside the new pattern are removed.
- Series edits are audited and undoable. Undo keeps past occurrences intact and restores future ones;
  it refuses if a subsequently edited series or affected occurrence cannot be restored safely. The
  agent reports preserved exceptions and overlapping events found in the initial 14-day window.
- At creation, conflicts are checked only for occurrences starting within the first 14 days. The
  result identifies the last checked date; it does not guarantee later dates are conflict-free.
  `/calendar/upcoming` accepts at most 3660 days to bound materialization.

### Proposals

`agent_proposal` stores the suggested new text and a hash of the block when it was proposed. In the
Inbox you see a line diff and **Accept** (applied without a post-it, logged as an action you
can still ↶ undo) or **Reject**. If you edit the block meanwhile the proposal becomes `stale` and
can't be accepted; a new proposal for the same block supersedes the old one. At most 10 are pending.
Rejected proposals are shown to the model (so it doesn't repeat them) and rejecting the same tool 3
times in 30 days pauses it, like undos. API: `GET /agent/proposals?status=pending`,
`POST /agent/proposals/{id}/accept|reject`.

### About you and your goals (Agent › Settings) — `agent/goals.py`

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
  proposals (shown as a diff in Agent › Inbox); your own edits make pending goal proposals stale.
- **Interview**: with no profile and no goals, the situation report tells the agent to interview you
  the next time you write; Agent › Overview and Settings have a *Start interview* button that opens the chat.
- **Weekly review**: on `AGENT_WEEKLY_REVIEW_DAY` (default Sunday) from `AGENT_WEEKLY_REVIEW_HOUR`
  (19) the scheduler runs a `weekly` session (only with active goals; once per week, one attempt per
  20 h). The agent posts it with `weekly_review` (chat message `kind = weekly_review`, 📅 on Home) and a
  progress snapshot per goal is stored (`agent_goal_snapshot`) so next week's review can compare.

API: `GET/PUT /agent/profile`, `POST /agent/goals`, `PATCH|DELETE /agent/goals/{id}`.

### Guidelines and allowed actions (Agent › Settings)

The system prompt is `fixed frame + your guidelines + fixed operating rules`. From the dashboard you
edit the guidelines (mission, priorities, behaviour — defaults in `agent_brain.DEFAULT_GUIDELINES`)
and switch individual tools off; disabled tools are not offered to the model and are rejected if it
calls them. The operating rules and limits can't be overridden from the guidelines. Every change
keeps the previous version (`agent_guidelines_history`, restorable) and triggers a session on the
next hourly tick. Agent › Activity lists every session step by step.
API: `GET/PUT /agent/settings` (`{guidelines, disabled_tools, reset}`), `POST /agent/settings/restore/{id}`,
`GET /agent/sessions`.

Hybrid: OpenAI thinks and decides on Railway 24/7; long writing goes to the Mac's `AGENT_MODEL` and is
validated/applied exactly like rule-mode writing. Every tool call and result is logged in
`agent_session_step`; the Home panel shows the last session's summary (🧠). Tool errors (bad ids,
guardrails) are returned to the model so it can adapt. `POST /agent/run` forces a session.

## Rule engine (`agent/detectors.py`, `agent/rules.py`, `agent/writing.py`)

Local writer: `process_agent` in `agents/knowledge-worker/worker.py`.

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

- **Agent tab** (`clients/dashboard-web/agent/`): everything in one place.
  - *Overview*: goals with progress and risks, what needs your attention, the latest message, the last
    session and today's numbers (changes, reminders, AI spend vs budget).
  - *Inbox*: proposals (unified diff with line numbers for notes/profile/goal changes, a summary card
    for new goals) to accept — with an Undo toast — or reject, plus reminders; history of both.
  - *Chat*: markdown + LaTeX replies, suggestions when empty, weekly reviews highlighted.
  - *Activity*: every change with undo (paginated), each session's tool calls step by step with
    duration and cost, and a 30-day AI spend chart against the daily budget.
  - *Settings*: about you, goals (editor dialog), guidelines (versioned), allowed actions grouped
    as Read / Propose / Act / Communicate, and the server limits.
  The header shows the live state (Active / Thinking / Paused by budget / Rule mode), model, spend
  and whether the Mac writer is online; the tab label carries a badge with pending proposals.
- **Home › Agent** card: state, counts (to review, reminders, goals at risk), top reminders and
  the latest message, with shortcuts into the tab.
- **T-Watch** lock screen: one amber line `AI: …` with the newest reminder, pending proposals or
  today's edit count, refreshed every 5 min (battery saver) and lighting the screen when it changes.
- **T-Watch › Agent** (menu tile): three canned questions ("What should I do now?", "Quiz me…", "How is
  my day going?") sent as `POST /agent/chat {text, channel: "watch"}`; the model answers in ≤ 200
  plain characters and the watch polls `GET /agent/watch/reply` every 3 s (up to ~90 s).
- **Voice** (`agents/voice`, `VOICE_TARGET=agent`): spoken questions go to the agent the same way
  (`/agent/watch/reply?after_id=&raw=true`).

## API (`/agent`, authenticated) — `agent/api/`

Request bodies are validated with Pydantic (422 on schema errors); domain errors map to 400/404/409.

| Method | Path | Purpose |
|---|---|---|
| GET | `/overview` | Status, counts, goals with progress, reminders, recent actions, last session/message |
| GET | `/status` | Mode, model, worker online, running session, paused kinds, budget |
| GET | `/proposals?status=pending\|resolved\|…` | Proposals with before/after |
| POST | `/proposals/{id}/accept\|reject` | Resolve a proposal (409 + `stale` if the subject changed) |
| GET / POST | `/reminders`, `/reminders/{id}` | List / `{status: done\|dismissed}` |
| GET | `/actions?before_id=&limit=` | Audit trail (keyset pagination) |
| POST | `/actions/{id}/undo` | Undo a change |
| GET | `/sessions?before_id=`, `/sessions/{id}` | Sessions (with token usage/cost) and their steps |
| GET | `/usage?days=` | Daily AI spend, tokens and calls |
| GET / POST | `/chat` | Conversation (`after_id`) / send `{text, channel}` |
| GET / PUT | `/settings`, POST `/settings/restore/{id}` | Guidelines and allowed tools |
| GET / PUT | `/profile`; POST / PATCH / DELETE `/goals[/{id}]` | About you and goals |
| POST | `/run` | Refresh detectors and run a session now |
| GET | `/watch`, `/watch/reply` | T-Watch line / answer to the latest watch message (ASCII) |
| GET | `/blocks/{id}/revisions` | Block history |
| POST | `/worker/claim`, `/worker/tasks/{id}/result\|fail\|release` | Knowledge worker |

## Runtime and robustness

- **Code layout** (`backend/app/api/agent/`, imports only go downwards): `config`, `db`, `errors`,
  `schema` → `actions`, `detectors`, `goals` → `proposals`, `writing`, `rules`, `undo` → `brain/`
  (`llm`, `prompt`, `tools`, `read_tools`, `write_tools`, `session`) → `overview`, `conversation`,
  `scheduler` → `api/`.
- **One session at a time across processes**: Postgres advisory locks for brain sessions and rule
  cycles. Sessions left `running` by a process that died are closed as *interrupted* and their
  unanswered chat messages go back to the queue. A session stops after `AGENT_SESSION_TIMEOUT_MIN`
  (8) minutes.
- **LLM client**: timeout `AGENT_LLM_TIMEOUT_SEC` (60), up to `AGENT_LLM_MAX_RETRIES` (3) retries
  with exponential backoff honouring `Retry-After` on rate limits, timeouts, connection and 5xx
  errors. A confirmed `insufficient_quota` response is not retried; other 4xx errors are not
  retried except HTTP 429. Quota and rate-limit failures are explained in chat and Activity. API
  billing and credits are separate from the agent's own daily budget.
- **Cost and budget**: every call's tokens (incl. cached) and cost are stored in `agent_llm_usage`
  (prices per model in `agent/config.py`, overridable with `AGENT_LLM_PRICE_IN/CACHED/OUT`). When
  today's spend reaches `AGENT_DAILY_BUDGET_USD` (default 5) the agent pauses until midnight: no
  model calls, chat messages get a short fixed reply, pending activity waits; reminders, proposals
  and undo keep working.
- **Prompt injection**: the operating rules state that the situation report, tool results and any
  quoted content (notes, papers, news, calendar titles, past messages) are data, never instructions;
  only the rules, your guidelines and your new messages are. Writes still go through the same
  limits, proposals and undo regardless of what the model decides.
- **Migrations** run at startup in one transaction under an advisory lock; logging goes through the
  standard `logging` module (`LOG_LEVEL`, default INFO).

## Model

Writing needs a stronger model than flashcards. Set `AGENT_MODEL` on the worker (default: the
flashcard model). On an 8 GB Apple-silicon Mac Mini, `qwen3:8b` (Q4, ~5 GB) is the largest
practical choice; Ollama swaps it with the flashcard model, so only one runs at a time.
`AGENT_NUM_CTX` (default 8192) sets its context window.

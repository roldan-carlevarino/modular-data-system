# Knowledge agent

An autonomous agent that watches Intel (and related modules) and improves it on its own.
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
3. The backend **validates** the LLM output and applies it automatically:
   confidence ≥ 0.6; completions must keep ≥ 70 % of the existing lines and not get shorter;
   rewrites must keep ≥ 60 % of the length and every `$$…$$` formula.

## Guardrails

- At most `AGENT_MAX_EDITS_PER_DAY` (default 10) writing tasks per day.
- Never touches a block you edited in the last 24 h, nor a block it rewrote in the last 7 days.
- Every edited/created block gets a post-it `🤖 Agent: …`; your own post-its are kept.
- Every change is in `agent_action` with what is needed to undo it, and block snapshots (yours and
  the agent's) go to `knowledge_block_revision` (`GET /agent/blocks/{id}/revisions`).
- **Undo** from Home: restores the block (refused if you edited it afterwards), deletes created
  blocks, and marks the finding as dismissed so it isn't redone. Undoing 3 changes of the same
  kind within 30 days pauses that kind.
- Review cards of edited blocks are regenerated automatically (see `docs/intel-review.md`).

## Where it talks to you

- **Home › Agent** panel (first slide of the bottom-left carousel, which stops while hovered):
  reminders (✓ done / ✕ dismiss) and the last 7 days of changes (↶ undo, click to open in Intel).
- **T-Watch** lock screen: one amber line `AI: …` with the newest reminder or today's edit count,
  refreshed every 5 min (battery saver) and lighting the screen when it changes.

## API (`/agent`, authenticated)

| Method | Path | Purpose |
|---|---|---|
| GET | `/briefing` | Reminders, recent actions, queue and worker status, paused kinds |
| GET | `/watch` | `{text, reminders, edits_today}` — ASCII, no quotes (watch parser) |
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

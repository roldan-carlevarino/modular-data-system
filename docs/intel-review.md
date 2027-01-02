# Intel review (spaced repetition)

Intel blocks can be turned into flashcards that are scheduled with
[FSRS](https://github.com/open-spaced-repetition/py-fsrs) (`fsrs` package, the
algorithm used by Anki). Code: `backend/app/api/intel_cards.py` (parsing),
`backend/app/api/routers/intel_review.py` (API + scheduling),
`clients/dashboard-web/intel/intel-review.js` (UI) and `process_cards` in
`agents/knowledge-worker/worker.py` (LLM suggestions).

The review opens from **Healthcare › Memory** and from the **Memory** row in the Home welfare
card (both show how many cards are due). Inside Intel only the concept-tree mastery dots remain.
The review counts towards the Welfare Index (see below).

## Where cards come from: the AI manages them

For **every Intel block** the LLM writes and maintains a set of Q/A cards:

- **New/edited blocks:** saving a block schedules a generation job `CARDS_AUTOGEN_DELAY_MIN`
  (default 10) minutes later; further edits push it back, so a writing session produces one job.
  Post-it (`:::note`) changes don't count. The hash of the text used is stored in
  `knowledge_card_gen`, so unchanged blocks are never regenerated.
- **Keeping history:** the LLM receives the block's current AI cards and returns the complete set;
  questions it copies verbatim keep their review history (only the answer is refreshed), the ones
  it drops become `retired`. An empty answer never wipes existing cards.
- **Reducing repetition:** generation also sees up to 15 active cards from nearby blocks in the same
  concept, with their answers, and is asked to avoid testing the same fact repeatedly. The model may
  still miss paraphrased duplicates. Identical new Q/A pairs are also rejected across the concept;
  existing cards are not automatically deleted or regenerated.
- **Leeches:** a card forgotten 6 times is suspended and its block is sent back to the LLM right
  away (priority) with that question marked as failed, to be replaced by simpler cards.
- **Existing blocks:** on startup every block without AI cards is queued (`backfill_jobs`).
- Cards go live immediately (no approval). Press `S` during a review to suspend a bad one.
- On request, the dashboard agent can also create a card from an Intel block or manage existing cards.
  Agent-created cards are separate from AI-generated cards and are not retired by regeneration. The agent
  suspends duplicates to preserve their history unless permanent deletion of the card and its history is
  explicitly requested; permanent deletion and generation requests cannot be undone.

Jobs run on the local knowledge worker (Ollama) and fall back to OpenAI when it is offline (below).
Hand-written syntax is still honoured but no longer advertised in the UI:
`{{c1::text::hint}}` cloze deletions and `:::card … --- … :::` Q/A cards (synced on save).

### LLM provider: local worker first, OpenAI when the Mac is off

Every time the knowledge worker polls `/review/worker/claim` the backend records a heartbeat
(`knowledge_worker_heartbeat`). If no worker has polled for `CARDS_WORKER_OFFLINE_SEC`
(default 300 s) and `OPENAI_API_KEY` is set, the backend processes ready jobs itself with
`CARDS_OPENAI_MODEL` (default `gpt-4o-mini`). A scheduler thread inside the API checks the queue
every `CARDS_AUTOGEN_POLL_SEC` (default 60 s; `0` disables it), so this happens without anyone
opening the dashboard; it also re-queues blocks still missing AI cards once an hour. Both paths use the same prompt
(`intel_cards.CARDS_SYSTEM_PROMPT`). Block content is sent to OpenAI only in this fallback case.

## Scheduling rules

- Ratings: 1 Again · 2 Hard · 3 Good · 4 Easy (keys `1`–`4`, `Space` reveals, `S` suspends,
  `E` opens the block in Intel). The Scope selector picks everything, a project or a concept
  (with its children).
- The day starts at 04:00 Europe/Amsterdam; new cards per day, max reviews per session and target
  retention are set in **Stats › Settings** (`knowledge_review_settings`).
- New cards of a block wait until the cards of its prerequisite block (`depends_on_block_id`,
  edited in *Relations*) have been learned. Forgetting a mature card pulls the prerequisite's cards
  forward to at most one day.
- The queue interleaves concepts and spreads new cards between reviews; cards still in a learning
  step come back within the same session.
- 6 lapses ⇒ the card becomes a `leech` and the AI rewrites it (see above).
- The concept tree shows a dot per concept with the average recall probability of its cards
  (green ≥ 90 %, amber ≥ 75 %, red below, hollow = not studied yet).

## API (`/knowledge`, authenticated)

| Method | Path | Purpose |
|--------|------|---------|
| GET | `/review/queue?concept_id&project_id&limit` | Session queue with interval previews per rating |
| POST | `/review/cards/{id}/grade` | `{rating, duration_ms, client}` → new schedule (`requeue`, `leech`) |
| GET | `/review/stats?concept_id&project_id` | Counts, 30-day retention, 14-day forecast |
| GET | `/review/mastery?project_id` | Per-concept average retrievability |
| GET/PUT | `/review/settings` | `desired_retention`, `new_per_day`, `max_reviews` |
| POST | `/review/enroll`, `/review/unenroll` | Whole-block cards (API only) |
| GET | `/cards?block_id&concept_id&project_id&status` | List cards |
| PATCH | `/cards/{id}` | `{status: active\|suspended}`; LLM and agent cards also `prompt_md`/`answer_md` |
| DELETE | `/cards/{id}` | Delete an LLM or agent card and its review history |
| POST | `/cards/generate` | Regenerate now for `{concept_id}` or `{block_ids}` (normally automatic) |
| GET | `/cards/jobs` | Queue status (`pending`, `in_progress`, `scheduled`, `done`, `failed`), `worker_online`, `openai_fallback` |
| POST | `/review/worker/claim`, `/review/worker/jobs/{id}/result\|fail\|release` | Used by the knowledge worker |

## Welfare Index

`memory` is a Welfare Index component (weight 10 %, taken from `mental`, now 15 %): the share of
cards that were due on a day and got reviewed that day. Due-ness is rebuilt from
`knowledge_review_log` (last review before the day + its scheduled interval), so the 30-day chart
uses the same rule for past days. A day with nothing due scores 100.

Every review is appended to `knowledge_review_log`, which is enough to re-optimise the FSRS
parameters on your own history later (`fsrs` ships an optimizer).

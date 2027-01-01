# Intel review (spaced repetition)

Intel blocks can be turned into flashcards that are scheduled with
[FSRS](https://github.com/open-spaced-repetition/py-fsrs) (`fsrs` package, the
algorithm used by Anki). Code: `backend/app/api/intel_cards.py` (parsing),
`backend/app/api/routers/intel_review.py` (API + scheduling),
`clients/dashboard-web/intel/intel-review.js` (UI) and `process_cards` in
`agents/knowledge-worker/worker.py` (LLM suggestions).

## Where cards come from

| Source | How | Status on creation |
|--------|-----|--------------------|
| `parsed` | Syntax written inside a block (below). Synced on every block save. | `active` |
| `enroll` | "Enroll whole blocks" for a concept subtree, or per block: one "recall this block" card. | `active` |
| `llm` | "✨ Generate cards" queues a job; the local knowledge worker (Ollama) suggests Q/A cards. | `pending` until approved in **Inbox** |

### Block syntax

```markdown
La varianza es {{c1::$E[(X-\mu)^2]$}} y su raíz es la {{c2::desviación típica::σ}}.

:::card {#bayes-denominator}
¿Qué representa P(B) en Bayes?
---
La evidencia, que normaliza el posterior.
:::
```

- `{{cN::text}}` / `{{cN::text::hint}}` — one card per `N`; the rest of the block is shown as
  context. Works around or inside LaTeX (`$\sigma = {{c1::\sqrt{s^2}}}$` shows `\boxed{?}`).
- `:::card … --- … :::` — question / answer. `{#id}` is optional; without it the key is a hash of
  the question, so rewording the question starts a new card.
- Code blocks and `:::note` post-its are ignored. In the editor type `/cloze` or `/card`.

Cards keep their review history while their key (`c1`, `q-<id>`, `block`) stays the same. If the
syntax is removed the card becomes `orphaned` (history kept) and comes back if the syntax returns.

## Scheduling rules

- Ratings: 1 Again · 2 Hard · 3 Good · 4 Easy (keys `1`–`4`, `Space` reveals, `S` suspends,
  `E` opens the block, `R` opens the review from the Intel tab).
- The day starts at 04:00 Europe/Amsterdam; new cards per day, max reviews per session and target
  retention are set in **Stats › Settings** (`knowledge_review_settings`).
- New cards of a block wait until the cards of its prerequisite block (`depends_on_block_id`,
  edited in *Relations*) have been learned. Forgetting a mature card pulls the prerequisite's cards
  forward to at most one day.
- The queue interleaves concepts and spreads new cards between reviews; cards still in a learning
  step come back within the same session.
- 6 lapses ⇒ the card becomes a `leech` (suspended, listed in Inbox › Leeches) — usually a sign the
  block needs rewriting.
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
| POST | `/review/enroll`, `/review/unenroll` | `{concept_id}` (subtree) or `{block_ids}` |
| GET | `/cards?block_id&concept_id&project_id&status` | List cards |
| PATCH | `/cards/{id}` | `{status: active\|suspended}`; LLM cards also `prompt_md`/`answer_md` |
| DELETE | `/cards/{id}` | Discard an LLM suggestion |
| POST | `/cards/generate` | Queue LLM generation for `{concept_id}` or `{block_ids}` |
| GET | `/cards/jobs` | Generation queue status |
| POST | `/review/worker/claim`, `/review/worker/jobs/{id}/result\|fail\|release` | Used by the knowledge worker |

Every review is appended to `knowledge_review_log`, which is enough to re-optimise the FSRS
parameters on your own history later (`fsrs` ships an optimizer).

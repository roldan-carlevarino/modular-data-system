# Modular Data System

A personal operating system built from scratch to manage daily-powered data. This project implements a modular architecture for tracking and managing various aspects of daily life.

## Stack

- **Frontend**: Vanilla JS
- **Backend**: FastAPI (Python)
- **Database**: PostgreSQL
- **Auth**: JWT
- **Deployment**: Railway

## Project Structure

```
modular-data-system/
├── agents/                 # Devices and local workers that talk to the API
│   ├── t-watch/            # LilyGo T-Watch smartwatch firmware
│   ├── t-watch-ultra/      # LilyGo T-Watch Ultra firmware
│   ├── knowledge-worker/   # Local worker for the knowledge engine (LLM jobs, voice mode)
│   └── voice/              # Voice assistant (Whisper + knowledge chat)
├── backend/
│   ├── app/api/            # FastAPI REST API
│   │   ├── main.py         # Application entry point + startup migrations
│   │   ├── routers/        # API route modules
│   │   └── tests/          # Unit tests
│   └── crons/              # Scheduled background tasks (dispatcher.py)
├── clients/
│   └── dashboard-web/      # Web dashboard frontend (deployed to GitHub Pages)
├── dashboard_search_fund/  # Standalone search-fund dashboard prototype
└── docs/                   # Documentation (e.g. notes-api.md)
```

## Features

### API Modules

| Module | Description |
|--------|-------------|
| **Auth** | JWT-based authentication |
| **Tasks** | Task management and tracking |
| **Projects** | Project organization |
| **Calendar** | Calendar and scheduling |
| **Pomodoro** | Focus/productivity timer |
| **RSS** | RSS feed aggregation |
| **Intel** | Intelligence/notes system with spaced-repetition review (see `docs/intel-review.md`) |
| **Logs** | Activity logging |
| **Shopping** | Shopping list management |
| **Gym** | Workout tracking |
| **Water** | Water intake tracking |
| **Weight** | Weight tracking |
| **Menu** | Meal planning |
| **Media** | Media management |
| **Plaza** | Social/community features (Pando pet) |
| **Welfare** | Wellness index (water, exercise, nutrition, mental, study, Intel review memory) and mental health log |
| **Calendar Template** | Weekly recurring calendar template |
| **Math Trainer** | Mental arithmetic practice and analytics |
| **Library** | Papers, books, competitions and websites (mini-Zotero) |
| **Careers** | Applications tracker, contacts and opportunity discovery |
| **Graph** | Graph view of projects, collections and knowledge |
| **Insights** | Cross-module summaries |
| **Knowledge Engine** | Documents, concepts, embeddings and chat (`/kn`) |
| **Notes** | Profile-scoped sticky notes (see `docs/notes-api.md`) |
| **Agent** | Always-on LLM agent that reasons over the whole dashboard (Intel, reviews, calendar, tasks, focus, projects, Library, sources, math, careers, health, news) and acts on its own (reminders, tasks, calendar, new notes) with undo; changes to your existing notes are only proposed for you to accept. Its own **Agent** tab (overview, inbox with diffs, chat, activity with costs, settings), plus Home, the T-Watch and voice (see `docs/agent.md`) |

**Knowledge Map** is a read-only explorer of stored workspace connections. It starts with projects,
collections and concepts visible; enable notes, Library items or attachments in the filters, or search
for any node regardless of its visibility. Select a node to inspect its connections, focus on its direct
neighborhood (which enables connected node types), or open a concept in Intel or an item in Library.
The Force layout lets you drag nodes and watch their connections react; use the Physics button to pause
or resume it. Physics starts off when the browser requests reduced motion.
The map includes concept and collection hierarchies and note dependencies; it does not infer relationships.
A warning indicates missing optional data, and Refresh retries loading. Choose a layout or use Fit map
to reset the view.

### Scheduled Jobs (Crons)

Run through `backend/crons/dispatcher.py`:

- **Daily Tasks**: Auto-generates recurring tasks
- **Calendar Templates**: Creates daily calendar entries
- **RSS Feeds**: Processes and updates RSS feeds
- **Career Opportunities**: Fetches and scores new opportunities

Also available as standalone scripts:

- **Gym**: Gym-related scheduled tasks
- **Water**: Water intake reminders

### Hardware Agents

- **T-Watch / T-Watch Ultra**: LilyGo smartwatch integration with WiFi sync and battery saver mode. Copy `secrets.example.h` to `secrets.h` (git-ignored) and fill in your credentials.
- **Knowledge worker**: Processes knowledge-engine jobs locally (also generates Intel review cards and runs the knowledge agent's writing tasks via Ollama; set `AGENT_MODEL` for a stronger model)
- **Voice assistant**: Local speech interface to the knowledge chat

## Getting Started

### Prerequisites

- Python 3.10+
- PostgreSQL

### Backend Setup

1. Navigate to the API directory:
   ```bash
   cd backend/app/api
   ```

2. Install dependencies:
   ```bash
   pip install -r requirements.txt
   ```

3. Set up environment variables:
   ```bash
   cp .env.example .env
   # Edit .env with your configuration
   ```

4. Run the API:
   ```bash
   uvicorn main:app --reload
   ```

### Frontend Setup

1. Navigate to the dashboard:
   ```bash
   cd clients/dashboard-web
   ```

2. Open `index.html` in a browser or serve with a local server (e.g. `python3 -m http.server`).

The API base URL lives in `core/config.js` (defaults to the Railway deployment). To point the
dashboard at a local backend, open it with `?api=http://localhost:8000` (remembered in
localStorage); `?api=default` switches back to production. Only loopback hosts (`localhost`,
`127.0.0.1`, `[::1]`) are accepted, so a crafted link can't redirect your login elsewhere.

The anonymous demo login is read-only and limited to the modules listed in
`DEMO_ALLOWED_PREFIXES` (default `/rss,/math,/library`); every other module returns 403.

Intel's text editors use CodeMirror 6 (`intel/intel-editor.js`) with LaTeX / `/template` /
`[[concept]]` autocomplete. The library is vendored as a prebuilt bundle in
`vendor/codemirror/codemirror.bundle.js` (no build step needed to run the dashboard); to update
CodeMirror, bump the versions in `vendor/codemirror/package.json` and run
`vendor/codemirror/build.sh` (requires Node.js). Set `localStorage['intel.editor'] = 'plain'` to
fall back to plain textareas.

Shared helpers in `core/utils.js`: `escapeHtml`, `safeUrl`, `sanitizeHtml` (vendored DOMPurify;
use it for any rendered markdown / LLM output before `innerHTML`), the `api` request helper
(`api.get/post/put/patch/delete`), `visibleInterval` (polling paused while the tab is hidden)
and `loadScript` (on-demand loading of heavy libraries).

## API Documentation

Once the backend is running, visit:
- Swagger UI: `http://localhost:8000/docs`
- ReDoc: `http://localhost:8000/redoc`

### Tests

```bash
cd backend/app/api
python -m unittest discover tests
```

`tests/test_intel_review.py` also has an end-to-end suite that runs against a real Postgres when
`TEST_DATABASE_URL` points at a **throwaway** database (it drops and recreates the Intel tables).

## Environment Variables

| Variable | Description |
|----------|-------------|
| `TASKS_URL` | PostgreSQL connection string (used by the API and crons) |
| `JWT_SECRET` | Secret key for JWT tokens (if unset, a random per-process secret is used) |
| `AUTH_USERNAME` | Admin username |
| `AUTH_PASSWORD_HASH` | bcrypt hash of the admin password |
| `DEMO_USERNAME` | Read-only demo user (default `demo`, no password) |
| `DEMO_ALLOWED_PREFIXES` | API path prefixes the demo user may read (default `/rss,/math,/library`) |
| `B2_KEY_ID` | Backblaze B2 key ID (for media storage) |
| `B2_APPLICATION_KEY` | Backblaze B2 application key |
| `B2_BUCKET_NAME` | Backblaze B2 bucket name |
| `B2_BUCKET_ID` | Backblaze B2 bucket ID (optional, needed for restricted keys) |
| `OPENAI_API_KEY` | OpenAI API key (optional, for AI features; also Intel card generation while the local worker is offline) |
| `CARDS_WORKER_OFFLINE_SEC` / `CARDS_OPENAI_MODEL` | Intel cards: seconds without a worker poll before falling back to OpenAI (default 300) / model (default `gpt-4o-mini`) |
| `CARDS_AUTOGEN_DELAY_MIN` | Minutes after the last edit of an Intel block before its AI cards are regenerated (default 10) |
| `AGENT_ENABLED` / `AGENT_DETECT_HOURS` / `AGENT_MAX_EDITS_PER_DAY` | Knowledge agent on/off (default 1), cycle period (default 6 h), max LLM edits per day (default 10) |
| `AGENT_BRAIN` / `AGENT_LLM_MODEL` / `AGENT_SESSION_MINUTES` | LLM-driven agent on/off (default 1, needs `OPENAI_API_KEY`), model (default `gpt-5.4-mini`), session period (default 60) |
| `AGENT_MAX_STEPS` | Maximum tool calls per agent session (default 20); there is no daily brain-action limit |
| `AGENT_REACTION_DELAY_MIN` / `AGENT_MIN_REACTIVE_GAP_MIN` | Idle minutes before the agent reacts to your activity (default 2) / minimum minutes between reactive sessions (default 5) |
| `AGENT_WEEKLY_REVIEW_DAY` / `AGENT_WEEKLY_REVIEW_HOUR` | When the agent writes the weekly per-goal review (default 6 = Sunday, from 19:00 local time) |
| `AGENT_DAILY_BUDGET_USD` / `AGENT_LLM_TIMEOUT_SEC` / `AGENT_LLM_MAX_RETRIES` / `AGENT_SESSION_TIMEOUT_MIN` | Daily OpenAI budget for the agent (default 5 USD; it pauses until midnight when reached), LLM timeout (60 s), retries (3), max session length (8 min) |
| `CARDS_AUTOGEN_POLL_SEC` | How often the API's background scheduler checks the card queue for the OpenAI fallback (default 60, `0` disables) |
| `CALENDAR_DAY_START_HOUR` / `CALENDAR_DAY_END_HOUR` | Working day window (default 5 / 21) |
| `CALENDAR_AFTERNOON_HOUR` / `CALENDAR_EVENING_HOUR` | Franja cut-offs (default 12 / 17) |
| `CALENDAR_TASK_COST_MIN` | Estimated minutes per pending task (default 20) |
| `DISCOVER_MAX_COMPANIES` / `DISCOVER_BUDGET_SEC` | Limits for careers source discovery |

See `backend/app/api/.env.example` for a template.

## Deployment

- **API**: Railway (see `Procfile` / `railway.json` in `backend/app/api`).
- **Dashboard**: GitHub Pages, deployed from `clients/dashboard-web` on every push to `main` (`.github/workflows/pages.yml`).

## License

Private project.

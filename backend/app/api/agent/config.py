"""Agent configuration. Every value can be overridden with an environment variable;
invalid values fall back to the default (and are logged) instead of crashing the API."""
import logging
import os
from datetime import timedelta

log = logging.getLogger("agent.config")


def _env(name, default, cast):
    raw = os.getenv(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        return cast(raw)
    except ValueError:
        log.warning("Invalid %s=%r, using default %r", name, raw, default)
        return default


def _flag(name, default=True):
    raw = os.getenv(name)
    return default if raw is None else raw.strip().lower() in ("1", "true", "yes", "on")


# --- global switches ---
AGENT_ENABLED = _flag("AGENT_ENABLED")


def brain_enabled():
    """LLM-driven mode: needs an OpenAI key (read at call time so tests can toggle it)."""
    return bool(os.getenv("OPENAI_API_KEY")) and _flag("AGENT_BRAIN")


# --- rule engine (detectors + local writer) ---
DETECT_EVERY = timedelta(hours=_env("AGENT_DETECT_HOURS", 6.0, float))
MAX_EDITS_PER_DAY = _env("AGENT_MAX_EDITS_PER_DAY", 10, int)
USER_EDIT_GRACE = timedelta(hours=24)      # never touch a block the owner edited this recently
BLOCK_COOLDOWN = timedelta(days=7)         # nor one the agent rewrote this recently
TASK_LEASE_MINUTES = 30                    # writing task lease for the local worker
MAX_NOTE_CHARS = 7000                      # longer notes don't fit the writer's prompt
MIN_CONFIDENCE = 0.6                       # writer outputs below this are discarded

# --- owner feedback ---
MAX_PENDING_PROPOSALS = 10
PAUSE_AFTER_UNDOS = 3                      # undone/rejected this many times in 30 days -> paused

# --- brain sessions ---
LLM_MODEL = os.getenv("AGENT_LLM_MODEL", "gpt-4.1-mini")
SESSION_EVERY = timedelta(minutes=_env("AGENT_SESSION_MINUTES", 60, int))
FORCE_SESSION_EVERY = timedelta(hours=6)   # run even if nothing changed
MAX_STEPS = _env("AGENT_MAX_STEPS", 20, int)
MAX_WRITES_PER_SESSION = _env("AGENT_MAX_WRITES_PER_SESSION", 6, int)
MAX_ACTIONS_PER_DAY = _env("AGENT_MAX_ACTIONS_PER_DAY", 30, int)
MAX_OPEN_REMINDERS = 5
MAX_MEMORY = 40
RESULT_CHARS = 6000                        # tool results are clipped to this before going to the model
REACTION_DELAY = timedelta(minutes=_env("AGENT_REACTION_DELAY_MIN", 2.0, float))
MIN_REACTIVE_GAP = timedelta(minutes=_env("AGENT_MIN_REACTIVE_GAP_MIN", 5.0, float))
MAX_PROACTIVE_MESSAGES_PER_DAY = 5
SESSION_TIMEOUT = timedelta(minutes=_env("AGENT_SESSION_TIMEOUT_MIN", 8, int))  # hard stop for one session

# --- LLM client ---
LLM_TIMEOUT_SEC = _env("AGENT_LLM_TIMEOUT_SEC", 60.0, float)
LLM_MAX_RETRIES = _env("AGENT_LLM_MAX_RETRIES", 3, int)
DAILY_BUDGET_USD = _env("AGENT_DAILY_BUDGET_USD", 5.0, float)
# USD per 1M tokens (input, cached input, output). Unknown models use AGENT_LLM_PRICE_* or gpt-4.1 prices.
PRICES = {
    "gpt-4.1": (2.00, 0.50, 8.00),
    "gpt-4.1-mini": (0.40, 0.10, 1.60),
    "gpt-4.1-nano": (0.10, 0.025, 0.40),
    "gpt-4o": (2.50, 1.25, 10.00),
    "gpt-4o-mini": (0.15, 0.075, 0.60),
}
PRICE_OVERRIDE = (_env("AGENT_LLM_PRICE_IN", None, float), _env("AGENT_LLM_PRICE_CACHED", None, float),
                  _env("AGENT_LLM_PRICE_OUT", None, float))

# --- owner profile & goals ---
MAX_ACTIVE_GOALS = 12
MAX_ABOUT_CHARS = 4000
WEEKLY_REVIEW_DAY = _env("AGENT_WEEKLY_REVIEW_DAY", 6, int)    # 0 = Monday ... 6 = Sunday
WEEKLY_REVIEW_HOUR = _env("AGENT_WEEKLY_REVIEW_HOUR", 19, int)

# Postgres advisory lock keys: one brain session / rule cycle at a time across all API instances.
LOCK_BRAIN_SESSION = 7_400_001
LOCK_RULE_CYCLE = 7_400_002

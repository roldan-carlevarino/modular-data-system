"""Background loop that keeps the agent always on.

Every tick (20 s): react to the owner's chat/activity, run the weekly review when due and,
every AGENT_SESSION_MINUTES, refresh the detectors and start an hourly brain session.
Without an OpenAI key it runs the rule engine every AGENT_DETECT_HOURS instead.
Sessions and rule cycles are serialised with Postgres advisory locks, so several API
processes can run this loop safely.
"""
import logging
import random
import threading
import time
from datetime import datetime, timezone

from agent.brain.session import maybe_react, run_session, weekly_review_is_due
from agent.config import AGENT_ENABLED, DETECT_EVERY, SESSION_EVERY, brain_enabled
from agent.rules import run_cycle

log = logging.getLogger("agent.scheduler")
_state = {"started": False, "last_detect": None, "last_session": None}


def scheduler_tick(now=None):
    now = now or datetime.now(timezone.utc)
    if brain_enabled():
        reacted = maybe_react(now)
        if reacted:
            return reacted
        if weekly_review_is_due(now):
            return run_session(force=True, trigger="weekly")
        last = _state["last_session"]
        if last is not None and now - last < SESSION_EVERY:
            return None
        _state["last_session"] = _state["last_detect"] = now
        run_cycle(plan_actions=False)
        return run_session()
    last = _state["last_detect"]
    if last is not None and now - last < DETECT_EVERY:
        return None
    _state["last_detect"] = now
    return run_cycle()


def start_agent_loop(poll_sec=20, first_delay=120):
    if _state["started"] or not AGENT_ENABLED:
        return
    _state["started"] = True

    def run():
        time.sleep(first_delay + random.uniform(0, 10))  # spread instances started together
        while True:
            try:
                result = scheduler_tick()
                if result and result.get("status") not in (None, "skipped", "busy", "budget"):
                    log.info("Agent tick: %s", result.get("status"))
            except Exception:
                log.exception("Agent tick failed")
            time.sleep(poll_sec)

    threading.Thread(target=run, name="agent-scheduler", daemon=True).start()
    log.info("Agent scheduler started (%s mode)", "brain" if brain_enabled() else "rules")

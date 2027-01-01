"""Autonomous agent for the dashboard.

Layers (imports only go downwards):
    config, db, errors, text, schema     – foundations
    actions, detectors, goals            – domain primitives
    proposals, writing, rules, undo      – what the agent can change and how it is reverted
    brain/                               – LLM client, prompt, tools and sessions
    overview, conversation               – read models for the UI
    scheduler                            – background loop
    api/                                 – HTTP endpoints (/agent)

The owner's notes, concept tree, profile and goals are never changed on the agent's own:
those changes are proposals he accepts or rejects. Everything else is logged with what is
needed to undo it. See docs/agent.md.
"""
from agent.api import router
from agent.scheduler import start_agent_loop
from agent.schema import migrate

__all__ = ["router", "migrate", "start_agent_loop"]

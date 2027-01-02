"""OpenAI client for the brain: retries with backoff, token/cost accounting and a daily budget.

`chat()` is the raw model call (patched in tests). `complete()` wraps it: it refuses to
call the model once today's spend reaches AGENT_DAILY_BUDGET_USD and records the usage
of every call in agent_llm_usage (in its own transaction, so it survives rollbacks).
"""
import logging
import os
import random
import threading
import time
from decimal import Decimal

from agent.config import DAILY_BUDGET_USD, LLM_MAX_RETRIES, LLM_MODEL, LLM_TIMEOUT_SEC, PRICE_OVERRIDE, PRICES
from agent.db import connect, dict_cursor

log = logging.getLogger("agent.llm")


class LLMError(Exception):
    """The model could not be reached (after retries) or rejected the request."""

    def __init__(self, message, *, user_message=None):
        super().__init__(message)
        self.user_message = user_message


class BudgetExceeded(LLMError):
    """Today's AI budget is spent; the agent pauses until tomorrow."""


_client = None
_client_lock = threading.Lock()


def _get_client():
    global _client
    with _client_lock:
        if _client is None:
            from openai import OpenAI
            # Retries are handled here (with logging and Retry-After), not by the SDK.
            _client = OpenAI(api_key=os.getenv("OPENAI_API_KEY"), timeout=LLM_TIMEOUT_SEC, max_retries=0)
        return _client


def _retry_delay(attempt, error):
    retry_after = None
    response = getattr(error, "response", None)
    if response is not None:
        try:
            retry_after = float(response.headers.get("retry-after"))
        except (TypeError, ValueError):
            retry_after = None
    base = retry_after if retry_after is not None else 2 ** attempt
    return min(30.0, base) + random.uniform(0, 0.5)


def chat(messages, tools):
    """One model turn. Returns {"content", "tool_calls": [{"id", "name", "arguments"}], "usage", "model"}."""
    import openai
    retryable = (openai.RateLimitError, openai.APITimeoutError, openai.APIConnectionError, openai.InternalServerError)
    use_responses = LLM_MODEL.startswith("gpt-5.4-mini")
    for attempt in range(LLM_MAX_RETRIES + 1):
        try:
            if use_responses:
                response_tools = [{"type": "function", **tool["function"], "strict": False} for tool in tools]
                resp = _get_client().responses.create(
                    model=LLM_MODEL, input=messages, tools=response_tools, tool_choice="auto",
                    reasoning={"effort": "high"}, store=False, include=["reasoning.encrypted_content"])
            else:
                resp = _get_client().chat.completions.create(
                    model=LLM_MODEL, messages=messages, tools=tools, tool_choice="auto", temperature=0.2)
            break
        except retryable as e:
            if isinstance(e, openai.RateLimitError) and e.code == "insufficient_quota":
                message = ("OpenAI API quota exhausted. Check the API project's billing and credits, "
                           "then try again.")
                raise LLMError(message, user_message=message) from e
            if attempt == LLM_MAX_RETRIES:
                if isinstance(e, openai.RateLimitError):
                    message = ("OpenAI returned HTTP 429. Check the API project's rate limits and billing, "
                               "then try again.")
                    raise LLMError(message, user_message=message) from e
                raise LLMError(f"OpenAI unavailable after {attempt + 1} attempts: {type(e).__name__}") from e
            delay = _retry_delay(attempt, e)
            log.warning("OpenAI %s (attempt %d/%d), retrying in %.1fs", type(e).__name__, attempt + 1,
                        LLM_MAX_RETRIES + 1, delay)
            time.sleep(delay)
        except openai.APIStatusError as e:
            raise LLMError(f"OpenAI rejected the request ({e.status_code}): {e.message}") from e
    if use_responses:
        usage = resp.usage
        details = getattr(usage, "input_tokens_details", None) if usage else None
        result = {
            "content": resp.output_text or None,
            "tool_calls": [{"id": item.call_id, "name": item.name, "arguments": item.arguments}
                           for item in resp.output if item.type == "function_call"],
            "response_output": [item.to_dict() for item in resp.output],
            "usage": {"prompt_tokens": usage.input_tokens,
                      "cached_tokens": (getattr(details, "cached_tokens", 0) or 0) if details else 0,
                      "completion_tokens": usage.output_tokens} if usage else None,
            "model": resp.model or LLM_MODEL,
        }
        refusals = [part.refusal for item in resp.output if item.type == "message"
                    for part in item.content if part.type == "refusal"]
        if resp.status != "completed":
            result["error"] = f"Model response was {resp.status}; no further action was taken."
        elif refusals:
            result["error"] = refusals[0]
        elif not result["content"] and not result["tool_calls"]:
            result["error"] = "Model response was empty; no further action was taken."
        return result
    msg = resp.choices[0].message
    usage = resp.usage
    details = getattr(usage, "prompt_tokens_details", None) if usage else None
    cached = (getattr(details, "cached_tokens", 0) or 0) if details else 0
    return {
        "content": msg.content,
        "tool_calls": [{"id": tc.id, "name": tc.function.name, "arguments": tc.function.arguments}
                       for tc in (msg.tool_calls or [])],
        "usage": {"prompt_tokens": usage.prompt_tokens, "cached_tokens": cached,
                  "completion_tokens": usage.completion_tokens} if usage else None,
        "model": resp.model or LLM_MODEL,
    }


def price_for(model):
    """(input, cached input, output) USD per 1M tokens."""
    if all(p is not None for p in PRICE_OVERRIDE):
        return PRICE_OVERRIDE
    matches = [name for name in PRICES if (model or "").startswith(name)]
    return PRICES[max(matches, key=len)] if matches else PRICES["gpt-4.1"]


def cost_usd(model, usage):
    p_in, p_cached, p_out = price_for(model)
    cached = usage.get("cached_tokens") or 0
    fresh = max(0, (usage.get("prompt_tokens") or 0) - cached)
    return (fresh * p_in + cached * p_cached + (usage.get("completion_tokens") or 0) * p_out) / 1_000_000


def spent_today(cur):
    from agent.actions import local_day_start
    cur.execute("SELECT COALESCE(SUM(cost_usd), 0) AS usd FROM agent_llm_usage WHERE created_at >= %s",
                (local_day_start(),))
    return float(cur.fetchone()["usd"])


def budget_left(cur):
    return DAILY_BUDGET_USD - spent_today(cur)


def _record(session_id, purpose, model, usage):
    conn = connect()
    try:
        cur = conn.cursor()
        cur.execute("""INSERT INTO agent_llm_usage (session_id, purpose, model, prompt_tokens, cached_tokens,
                                                    completion_tokens, cost_usd)
                       VALUES (%s, %s, %s, %s, %s, %s, %s)""",
                    (session_id, purpose, model, usage.get("prompt_tokens") or 0, usage.get("cached_tokens") or 0,
                     usage.get("completion_tokens") or 0, Decimal(str(round(cost_usd(model, usage), 6)))))
        conn.commit()
    except Exception:
        log.exception("Could not record LLM usage")
    finally:
        conn.close()


def complete(messages, tools, session_id=None, purpose="session"):
    """Budget-checked, usage-recorded model turn."""
    conn = connect()
    try:
        left = budget_left(dict_cursor(conn))
    finally:
        conn.close()
    if left <= 0:
        raise BudgetExceeded(f"Daily AI budget of ${DAILY_BUDGET_USD:.2f} reached")
    reply = chat(messages, tools)
    if reply.get("usage"):
        _record(session_id, purpose, reply.get("model") or LLM_MODEL, reply["usage"])
    if reply.get("error"):
        raise LLMError(reply["error"], user_message=reply["error"])
    return reply

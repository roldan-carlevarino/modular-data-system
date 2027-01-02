"""Robustness of the agent runtime: LLM retries, cost accounting, daily budget, crash recovery,
cross-process locking and the activity/usage API."""
import os
import unittest
from unittest.mock import MagicMock, patch

from agent import config as agent_config
from agent.brain import llm as brain_llm
from agent.brain import session as brain_session
from agent.db import advisory_lock
from tests.agent_support import AgentDBTestCase, ScriptedLLM, call


class AgentWriteLimitTests(unittest.TestCase):
    def test_more_than_six_writes_in_one_session(self):
        cur = MagicMock()
        handler = MagicMock(return_value={"ok": True})
        budget = {"writes": 0}
        with patch.object(brain_session, "get_settings", return_value={"disabled_tools": []}), \
             patch.object(brain_session, "fetch_one", return_value={"n": 0}), \
             patch.object(brain_session, "is_paused", return_value=False), \
             patch.dict(brain_session.HANDLERS, {"create_task": handler}):
            for i in range(8):
                brain_session.execute_tool(cur, "create_task", {"title": f"Task {i}"}, budget)
        self.assertEqual(handler.call_count, 8)
        self.assertEqual(budget["writes"], 8)

    def test_writes_continue_after_previous_daily_limit(self):
        cur = MagicMock()
        handler = MagicMock(return_value={"ok": True})
        with patch.object(brain_session, "get_settings", return_value={"disabled_tools": []}), \
             patch.object(brain_session, "fetch_one", return_value={"n": 30}), \
             patch.object(brain_session, "is_paused", return_value=False), \
             patch.dict(brain_session.HANDLERS, {"create_task": handler}):
            for _ in range(35):
                brain_session.execute_tool(cur, "create_task", {"title": "Task"}, {"writes": 0})
        self.assertEqual(handler.call_count, 35)


def _openai_response(content="ok", prompt_tokens=1000, cached=200, completion_tokens=100):
    usage = MagicMock(prompt_tokens=prompt_tokens, completion_tokens=completion_tokens)
    usage.prompt_tokens_details = MagicMock(cached_tokens=cached)
    msg = MagicMock(content=content, tool_calls=None)
    return MagicMock(choices=[MagicMock(message=msg)], usage=usage, model="gpt-4.1-mini-2025-04-14")


class LLMClientTests(unittest.TestCase):
    def test_gpt_54_mini_uses_reasoning_without_temperature(self):
        client = MagicMock()
        client.chat.completions.create.return_value = _openai_response()
        with patch.object(brain_llm, "_get_client", return_value=client), \
             patch.object(brain_llm, "LLM_MODEL", "gpt-5.4-mini"):
            brain_llm.chat([{"role": "user", "content": "hi"}], [])
        args = client.chat.completions.create.call_args.kwargs
        self.assertEqual(args["reasoning_effort"], "none")
        self.assertNotIn("temperature", args)

    def test_older_models_keep_temperature(self):
        client = MagicMock()
        client.chat.completions.create.return_value = _openai_response()
        with patch.object(brain_llm, "_get_client", return_value=client), \
             patch.object(brain_llm, "LLM_MODEL", "gpt-4.1-mini"):
            brain_llm.chat([{"role": "user", "content": "hi"}], [])
        args = client.chat.completions.create.call_args.kwargs
        self.assertEqual(args["temperature"], 0.2)
        self.assertNotIn("reasoning_effort", args)

    def test_retries_transient_errors_then_succeeds(self):
        import httpx
        import openai
        request = httpx.Request("POST", "https://api.openai.com/v1/chat/completions")
        rate_limited = openai.RateLimitError("slow down", response=httpx.Response(429, request=request,
                                                                                  headers={"retry-after": "0"}),
                                             body=None)
        client = MagicMock()
        client.chat.completions.create.side_effect = [rate_limited, openai.APITimeoutError(request=request),
                                                      _openai_response("hello")]
        with patch.object(brain_llm, "_get_client", return_value=client), patch.object(brain_llm.time, "sleep") as sleep:
            reply = brain_llm.chat([{"role": "user", "content": "hi"}], [])
        self.assertEqual(reply["content"], "hello")
        self.assertEqual(reply["usage"], {"prompt_tokens": 1000, "cached_tokens": 200, "completion_tokens": 100})
        self.assertEqual(client.chat.completions.create.call_count, 3)
        self.assertEqual(sleep.call_count, 2)

    def test_gives_up_after_max_retries_and_never_retries_client_errors(self):
        import httpx
        import openai
        request = httpx.Request("POST", "https://api.openai.com/v1/chat/completions")
        client = MagicMock()
        client.chat.completions.create.side_effect = openai.APIConnectionError(request=request)
        with patch.object(brain_llm, "_get_client", return_value=client), patch.object(brain_llm.time, "sleep"):
            with self.assertRaises(brain_llm.LLMError):
                brain_llm.chat([], [])
        self.assertEqual(client.chat.completions.create.call_count, agent_config.LLM_MAX_RETRIES + 1)

        bad = openai.BadRequestError("bad", response=httpx.Response(400, request=request), body=None)
        client.chat.completions.create.reset_mock()
        client.chat.completions.create.side_effect = bad
        with patch.object(brain_llm, "_get_client", return_value=client):
            with self.assertRaises(brain_llm.LLMError):
                brain_llm.chat([], [])
        self.assertEqual(client.chat.completions.create.call_count, 1)

    def test_quota_exhaustion_is_not_retried_and_has_actionable_error(self):
        import httpx
        import openai
        request = httpx.Request("POST", "https://api.openai.com/v1/chat/completions")
        quota_error = openai.RateLimitError(
            "quota exhausted", response=httpx.Response(429, request=request), body={"code": "insufficient_quota"})
        client = MagicMock()
        client.chat.completions.create.side_effect = quota_error
        with patch.object(brain_llm, "_get_client", return_value=client), patch.object(brain_llm.time, "sleep") as sleep:
            with self.assertRaises(brain_llm.LLMError) as raised:
                brain_llm.chat([], [])
        self.assertEqual(client.chat.completions.create.call_count, 1)
        sleep.assert_not_called()
        self.assertIn("billing", str(raised.exception).lower())
        self.assertIn("billing", raised.exception.user_message.lower())

    def test_unknown_429_is_retried_and_explains_both_possible_causes(self):
        import httpx
        import openai
        request = httpx.Request("POST", "https://api.openai.com/v1/chat/completions")
        error = openai.RateLimitError("limited", response=httpx.Response(429, request=request), body=None)
        client = MagicMock()
        client.chat.completions.create.side_effect = error
        with patch.object(brain_llm, "_get_client", return_value=client), patch.object(brain_llm.time, "sleep"):
            with self.assertRaises(brain_llm.LLMError) as raised:
                brain_llm.chat([], [])
        self.assertEqual(client.chat.completions.create.call_count, agent_config.LLM_MAX_RETRIES + 1)
        self.assertIn("rate", raised.exception.user_message.lower())
        self.assertIn("billing", raised.exception.user_message.lower())

    def test_chat_receives_safe_error_from_failed_model_call(self):
        conn, cur = MagicMock(), MagicMock()
        cur.fetchone.return_value = {"id": 42}
        inbox = [{"id": 1, "text": "Hello", "channel": "dashboard"}]
        error = brain_llm.LLMError("diagnostic detail", user_message="Check OpenAI billing.")
        with (patch.object(brain_session, "connect", return_value=conn),
              patch.object(brain_session, "dict_cursor", return_value=cur),
              patch.object(brain_llm, "budget_left", return_value=1),
              patch.object(brain_session, "state_fingerprint", return_value="fingerprint"),
              patch.object(brain_session, "_claim_inputs", return_value=([], inbox)),
              patch.object(brain_session, "system_prompt", return_value="system"),
              patch.object(brain_session, "situation", return_value={}),
              patch.object(brain_session, "tools_for", return_value=[]),
              patch.object(brain_llm, "complete", side_effect=error)):
            try:
                result = brain_session._run_session(force=True, trigger="chat")
            finally:
                brain_session.ctx.clear()
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["error"], "diagnostic detail")
        messages = [c.args[1] for c in cur.execute.call_args_list
                    if "INSERT INTO agent_message" in c.args[0]]
        self.assertEqual(messages, [("Check OpenAI billing.", 42)])

    def test_cost_uses_model_prices_and_cached_tokens(self):
        usage = {"prompt_tokens": 1_000_000, "cached_tokens": 400_000, "completion_tokens": 100_000}
        # gpt-4.1-mini: 0.6M fresh * 0.40 + 0.4M cached * 0.10 + 0.1M out * 1.60
        self.assertAlmostEqual(brain_llm.cost_usd("gpt-4.1-mini-2025-04-14", usage), 0.24 + 0.04 + 0.16)
        # Longest prefix wins: gpt-4.1-mini is not priced as gpt-4.1.
        self.assertEqual(brain_llm.price_for("gpt-4.1-mini"), agent_config.PRICES["gpt-4.1-mini"])
        self.assertEqual(brain_llm.price_for("unknown-model"), agent_config.PRICES["gpt-4.1"])
        self.assertAlmostEqual(brain_llm.cost_usd("gpt-5.4-mini-2026-03-17", usage), 0.45 + 0.03 + 0.45)


class UsageLLM(ScriptedLLM):
    def __call__(self, messages, tools):
        reply = super().__call__(messages, tools)
        return {**reply, "usage": {"prompt_tokens": 2000, "cached_tokens": 0, "completion_tokens": 100},
                "model": "gpt-4.1-mini"}


@unittest.skipUnless(os.getenv("TEST_DATABASE_URL"), "set TEST_DATABASE_URL to run against Postgres")
class AgentRuntimeTests(AgentDBTestCase):
    def setUp(self):
        self.sql("DELETE FROM agent_llm_usage; DELETE FROM agent_message; DELETE FROM agent_session")

    @patch.dict(os.environ, {"OPENAI_API_KEY": "sk-test"})
    def test_usage_is_recorded_and_budget_stops_the_agent(self):
        c = self.c
        llm = UsageLLM([{"content": None, "tool_calls": [call("finish", summary="Looked around.")]}])
        with patch.object(brain_llm, "chat", llm):
            res = brain_session.run_session(force=True)
        self.assertEqual(res["status"], "done")
        [row] = self.sql("SELECT session_id, prompt_tokens, cost_usd FROM agent_llm_usage")
        self.assertEqual(row[:2], (res["session_id"], 2000))
        self.assertAlmostEqual(float(row[2]), (2000 * 0.40 + 100 * 1.60) / 1e6)
        sessions = self.ok(c.get("/agent/sessions"))
        self.assertEqual(sessions[0]["usage"]["calls"], 1)
        usage = self.ok(c.get("/agent/usage", params={"days": 7}))
        self.assertEqual(len(usage["days"]), 7)
        self.assertGreater(usage["spent_today"], 0)

        # Over budget: no model call, no session; a waiting chat message still gets an answer.
        self.sql("INSERT INTO agent_llm_usage (model, cost_usd) VALUES ('gpt-4.1-mini', %s)",
                 agent_config.DAILY_BUDGET_USD)
        quiet = ScriptedLLM([])
        with patch.object(brain_llm, "chat", quiet):
            self.ok(c.post("/agent/chat", json={"text": "¿Qué hago hoy?"}))
        self.assertEqual(quiet.seen, [])
        last = self.ok(c.get("/agent/chat"))["messages"][-1]
        self.assertEqual(last["role"], "agent")
        self.assertIn("budget", last["text"])
        status = self.ok(c.get("/agent/status"))
        self.assertTrue(status["budget"]["exhausted"])
        # Pending activity doesn't make the scheduler retry every tick while over budget.
        self.sql("INSERT INTO agent_event (kind, created_at) VALUES ('block_saved', NOW() - INTERVAL '1 hour')")
        sessions_before = self.sql("SELECT COUNT(*) FROM agent_session")[0][0]
        with patch.object(brain_llm, "chat", ScriptedLLM([])) as quiet:
            self.assertIsNone(brain_session.maybe_react())
        self.assertEqual(quiet.seen, [])
        self.assertEqual(self.sql("SELECT COUNT(*) FROM agent_session")[0][0], sessions_before)

    def test_budget_reached_mid_session_ends_it_cleanly(self):
        calls = {"n": 0}

        def spend(messages, tools):
            calls["n"] += 1
            self.sql("INSERT INTO agent_llm_usage (model, cost_usd) VALUES ('gpt-4.1-mini', %s)",
                     agent_config.DAILY_BUDGET_USD)
            return {"content": None, "tool_calls": [call("review_stats")]}
        with patch.object(brain_llm, "chat", spend):
            res = brain_session.run_session(force=True)
        self.assertEqual((res["status"], calls["n"]), ("budget", 1))
        self.assertEqual(self.sql("SELECT status FROM agent_session WHERE id = %s", res["session_id"])[0][0], "budget")

    def test_interrupted_sessions_are_recovered_and_lock_is_exclusive(self):
        # A process died mid-session: its session stays 'running' and the owner's message 'seen'.
        sid = self.sql("INSERT INTO agent_session (status, trigger) VALUES ('running', 'chat') RETURNING id")[0][0]
        self.sql("INSERT INTO agent_message (role, text, status, session_id) VALUES ('owner', 'hola', 'seen', %s)", sid)
        llm = ScriptedLLM([{"content": None, "tool_calls": [call("reply", text="¡Hola!"), call("finish", summary="x")]}])
        with patch.object(brain_llm, "chat", llm):
            res = brain_session.run_session(trigger="chat")
        self.assertEqual(res["status"], "done")
        status, error = self.sql("SELECT status, error FROM agent_session WHERE id = %s", sid)[0]
        self.assertEqual(status, "failed")
        self.assertIn("Interrupted", error)
        self.assertIn("hola", llm.seen[0][2]["content"])  # the lost message was answered by the new session
        self.assertEqual(self.sql("SELECT status FROM agent_message WHERE text = 'hola'")[0][0], "answered")

        # Another process holds the session lock: nothing runs, nothing is marked.
        with advisory_lock(agent_config.LOCK_BRAIN_SESSION) as held:
            self.assertTrue(held)
            with patch.object(brain_llm, "chat", ScriptedLLM([])) as quiet:
                self.assertEqual(brain_session.run_session(force=True), {"status": "busy"})
            self.assertEqual(quiet.seen, [])

    def test_model_outage_fails_the_session_but_answers_the_owner(self):
        self.sql("INSERT INTO agent_message (role, text) VALUES ('owner', '¿Estás ahí?')")
        with patch.object(brain_llm, "chat", side_effect=brain_llm.LLMError("OpenAI unavailable after 4 attempts")):
            res = brain_session.run_session(trigger="chat")
        self.assertEqual(res["status"], "failed")
        self.assertIn("unavailable", res["error"])
        reply = self.sql("SELECT text FROM agent_message WHERE role = 'agent' ORDER BY id DESC LIMIT 1")[0][0]
        self.assertIn("try again", reply)

    def test_quota_error_is_explained_in_chat(self):
        self.sql("INSERT INTO agent_message (role, text) VALUES ('owner', 'Hello')")
        error = brain_llm.LLMError("OpenAI quota exhausted", user_message="Check OpenAI billing.")
        with patch.object(brain_llm, "chat", side_effect=error):
            res = brain_session.run_session(trigger="chat")
        self.assertEqual(res["status"], "failed")
        reply = self.sql("SELECT text FROM agent_message WHERE role = 'agent' ORDER BY id DESC LIMIT 1")[0][0]
        self.assertEqual(reply, "Check OpenAI billing.")

    def test_activity_pagination_and_session_detail(self):
        c = self.c
        for i in range(5):
            self.sql("INSERT INTO agent_action (kind, summary) VALUES ('create_task', %s)", f"action {i}")
        first = self.ok(c.get("/agent/actions", params={"limit": 3}))
        rest = self.ok(c.get("/agent/actions", params={"limit": 3, "before_id": first[-1]["id"]}))
        ids = [a["id"] for a in first + rest]
        self.assertEqual(ids, sorted(ids, reverse=True))
        self.assertEqual(len(set(ids)), len(ids))
        self.ok(c.get("/agent/sessions/999999"), 404)
        self.ok(c.get("/agent/actions", params={"limit": 0}), 422)

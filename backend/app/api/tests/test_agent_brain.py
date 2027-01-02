import json
import os
import runpy
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, time, timedelta
from pathlib import Path
from unittest.mock import patch

from psycopg2.extras import RealDictCursor
from tests.agent_support import AgentDBTestCase, ScriptedLLM, call

from agent import actions as agent_actions
from agent import config as agent_config
from agent import rules as agent_rules
from agent.brain import llm as brain_llm
from agent.brain import prompt as brain_prompt
from agent.brain import session as brain_session
from agent.brain.tooling import ToolError, ctx
from agent import calendar_changes
from routers.tz import local_today


class RecurrenceRuleTests(unittest.TestCase):
    def test_calendar_patterns_and_missing_dates(self):
        from routers.calendar_recurrence import occurs_on

        self.assertTrue(occurs_on(date(2027, 1, 1), None, "daily", 2, [], date(2027, 1, 5)))
        self.assertFalse(occurs_on(date(2027, 1, 1), None, "daily", 2, [], date(2027, 1, 4)))
        self.assertTrue(occurs_on(date(2027, 1, 4), None, "weekly", 2, [0, 2], date(2027, 1, 20)))
        self.assertFalse(occurs_on(date(2027, 1, 4), None, "weekly", 2, [0, 2], date(2027, 1, 13)))
        self.assertFalse(occurs_on(date(2027, 1, 31), None, "monthly", 1, [], date(2027, 2, 28)))
        self.assertTrue(occurs_on(date(2027, 1, 31), None, "monthly", 1, [], date(2027, 3, 31)))
        self.assertFalse(occurs_on(date(2024, 2, 29), None, "yearly", 1, [], date(2027, 2, 28)))
        self.assertTrue(occurs_on(date(2024, 2, 29), None, "yearly", 1, [], date(2028, 2, 29)))
        self.assertFalse(occurs_on(date(2027, 1, 1), date(2027, 1, 4), "daily", 1, [], date(2027, 1, 5)))

    def test_calendar_verification_fails_closed(self):
        message = "Crea una cita mañana a las 10"
        def decision(allowed=True, operation="create_calendar_event", quote=message):
            return {"tool_calls": [{"name": "calendar_intent_decision", "arguments": json.dumps(
                {"allowed": allowed, "operation": operation, "owner_quote": quote, "reason": "unclear"})}]}
        with patch.dict(ctx, {"trigger": "chat", "owner_messages": [message]}, clear=True):
            with patch.object(brain_llm, "complete", return_value=decision()) as verifier:
                calendar_changes._verify("create_calendar_event", {}, {})
                self.assertEqual(verifier.call_args.kwargs["purpose"], "calendar_verification")
            for response in (decision(False), decision(operation="stop_weekly_templates"),
                             decision(quote="not in the message"), decision(quote="C"), {"tool_calls": []},
                             {"tool_calls": [{"name": "calendar_intent_decision", "arguments": "{"}]}):
                with self.subTest(response=response), patch.object(brain_llm, "complete", return_value=response):
                    with self.assertRaises(ToolError):
                        calendar_changes._verify("create_calendar_event", {}, {})
            with patch.object(brain_llm, "complete", side_effect=brain_llm.LLMError("unavailable")):
                with self.assertRaises(ToolError):
                    calendar_changes._verify("create_calendar_event", {}, {})
        with patch.dict(ctx, {"trigger": "hourly"}, clear=True):
            with self.assertRaises(ToolError):
                calendar_changes._verify("create_calendar_event", {}, {})
        with patch.dict(ctx, {"trigger": "chat", "owner_messages": ["Borra desayunos y no crear nada"]}, clear=True):
            with self.assertRaises(ToolError):
                calendar_changes._verify("create_calendar_event", {}, {})


@unittest.skipUnless(os.getenv("TEST_DATABASE_URL"), "set TEST_DATABASE_URL to run against Postgres")
class AgentReviewCardTests(AgentDBTestCase):
    def setUp(self):
        self.concept = self.sql("INSERT INTO knowledge_concepts (name) VALUES ('Review concept') RETURNING id")[0][0]
        self.block = self.sql("""INSERT INTO knowledge_blocks (concept_id, name, content)
                                 VALUES (%s, 'Note', 'Alpha is beta.') RETURNING id""", self.concept)[0][0]

    def card(self, question="Question?", answer="Answer", source="llm"):
        return self.sql("""INSERT INTO knowledge_card (block_id, card_key, kind, source, prompt_md, answer_md)
                           VALUES (%s, %s, 'qa', %s, %s, %s) RETURNING id""",
                        self.block, f"test-{question}", source, question, answer)[0][0]

    def run_tool(self, name, message, **args):
        cur = self.db.cursor(cursor_factory=RealDictCursor)
        try:
            with patch.dict(ctx, {"trigger": "chat", "owner_messages": [message]}, clear=True), \
                 patch("agent.review_cards._verify", return_value={"owner_quote": message}):
                result = brain_session.execute_tool(cur, name, args, {"writes": 0})
            self.db.commit()
            return result
        except Exception:
            self.db.rollback()
            raise

    def test_listing_pagination_and_long_card_text(self):
        from agent import review_cards
        from agent.db import jsonable

        for i in range(22):
            self.card(question=f"Question {i}", answer="A" * 100)
        cur = self.db.cursor(cursor_factory=RealDictCursor)
        found, after = [], 0
        while True:
            result = review_cards.list_cards(cur, concept_id=self.concept, after_id=after, limit=20)
            self.assertLess(len(json.dumps(result, default=jsonable, ensure_ascii=False)), 6000)
            found.extend(card["id"] for card in result["cards"])
            if result["next_after_id"] is None:
                break
            after = result["next_after_id"]
        self.assertEqual(len(found), 22)
        self.assertEqual(len(set(found)), 22)
        card = self.card(question="Long", answer="\\" * 4000)
        pieces, offset = [], 0
        while True:
            part = review_cards.read_card(cur, card, "answer", offset=offset)
            self.assertLess(len(json.dumps(part, ensure_ascii=False)), 6000)
            pieces.append(part["text"])
            if part["next_offset"] is None:
                break
            offset = part["next_offset"]
        self.assertEqual("".join(pieces), "\\" * 4000)

    def test_create_and_suspend_preserve_history_and_undo_safely(self):
        result = self.run_tool("create_review_card", "Crea esta tarjeta", block_id=self.block,
                               question="What is alpha?", answer="Beta")
        card = result["card_id"]
        self.assertEqual(self.sql("SELECT source, status FROM knowledge_card WHERE id = %s", card),
                         [("agent", "active")])
        with self.assertRaisesRegex(ToolError, "identical"):
            self.run_tool("create_review_card", "Crea esta tarjeta", block_id=self.block,
                          question="What is alpha?", answer="Beta")
        self.sql("INSERT INTO knowledge_review_log (card_id, rating) VALUES (%s, 3)", card)
        suspended = self.run_tool("update_review_card", "Suspende el duplicado", card_id=card, status="suspended")
        self.assertEqual(self.sql("SELECT COUNT(*) FROM knowledge_review_log WHERE card_id = %s", card), [(1,)])
        self.ok(self.c.post(f"/agent/actions/{suspended['action_id']}/undo"))
        self.assertEqual(self.sql("SELECT status FROM knowledge_card WHERE id = %s", card), [("active",)])
        self.ok(self.c.post(f"/agent/actions/{result['action_id']}/undo"), code=409)
        self.assertTrue(self.sql("SELECT id FROM knowledge_card WHERE id = %s", card))

    def test_update_undo_refuses_later_review_or_edits(self):
        card = self.card()
        result = self.run_tool("update_review_card", "Mejora la respuesta", card_id=card, answer="Better")
        self.sql("UPDATE knowledge_card SET reps = 1, updated_at = NOW() WHERE id = %s", card)
        self.ok(self.c.post(f"/agent/actions/{result['action_id']}/undo"), code=409)
        self.assertEqual(self.sql("SELECT answer_md, reps FROM knowledge_card WHERE id = %s", card), [("Better", 1)])
        other = self.card("Other question")
        result = self.run_tool("update_review_card", "Mejora la respuesta", card_id=other, answer="Better")
        self.sql("INSERT INTO knowledge_review_log (card_id, rating) VALUES (%s, 3)", other)
        self.ok(self.c.post(f"/agent/actions/{result['action_id']}/undo"), code=409)
        self.assertEqual(self.sql("SELECT answer_md FROM knowledge_card WHERE id = %s", other), [("Better",)])

    def test_permanent_delete_requires_explicit_history_consent_and_cannot_undo(self):
        card = self.card()
        self.sql("INSERT INTO knowledge_review_log (card_id, rating) VALUES (%s, 3)", card)
        with self.assertRaisesRegex(ToolError, "explicit"):
            self.run_tool("delete_review_card", "Elimina definitivamente esa tarjeta", card_id=card)
        for message in ("No elimines definitivamente la tarjeta ni su historial",
                        "Do not permanently delete the card and its history"):
            with self.assertRaisesRegex(ToolError, "explicit"):
                self.run_tool("delete_review_card", message, card_id=card)
        self.assertEqual(self.sql("SELECT COUNT(*) FROM knowledge_review_log WHERE card_id = %s", card), [(1,)])
        result = self.run_tool("delete_review_card", "Elimina definitivamente esa tarjeta y su historial", card_id=card)
        self.assertEqual(result["reviews_deleted"], 1)
        self.assertFalse(self.sql("SELECT id FROM knowledge_card WHERE id = %s", card))
        self.assertFalse(self.sql("SELECT id FROM knowledge_review_log WHERE card_id = %s", card))
        self.ok(self.c.post(f"/agent/actions/{result['action_id']}/undo"), code=409)
        actions = self.ok(self.c.get("/agent/actions"))
        row = next(a for a in actions if a["id"] == result["action_id"])
        self.assertFalse(row["undoable"])
        self.assertTrue(row["irreversible"])

    def test_delete_confirmation_requires_explicit_preceding_question(self):
        from agent import review_cards
        card = self.card()
        cur = self.db.cursor(cursor_factory=RealDictCursor)
        context = {"trigger": "chat", "owner_messages": ["sí"],
                   "calendar_context": [{"role": "agent", "text": "¿Elimino definitivamente la tarjeta y su historial?"}]}
        with patch.dict(ctx, context, clear=True), patch("agent.review_cards._verify", return_value={}) as verify:
            review_cards.delete_card(cur, card)
            verify.assert_called_once()
        self.db.rollback()
        context["calendar_context"][0]["text"] = "¿Elimino la tarjeta?"
        with patch.dict(ctx, context, clear=True), patch("agent.review_cards._verify"):
            with self.assertRaisesRegex(ToolError, "explicit"):
                review_cards.delete_card(cur, card)
        self.db.rollback()
        self.assertTrue(self.sql("SELECT id FROM knowledge_card WHERE id = %s", card))

    def test_settings_validation_and_undo(self):
        before = self.ok(self.c.get("/knowledge/review/settings"))
        result = self.run_tool("update_review_settings", "Pon 20 tarjetas nuevas al día", new_per_day=20)
        self.assertEqual(result["settings"]["new_per_day"], 20)
        self.ok(self.c.post(f"/agent/actions/{result['action_id']}/undo"))
        self.assertEqual(self.ok(self.c.get("/knowledge/review/settings")), before)
        with self.assertRaises(ToolError):
            self.run_tool("update_review_settings", "Pon 2000 tarjetas nuevas", new_per_day=2000)

    def test_regeneration_is_queued_not_claimed_complete(self):
        result = self.run_tool("regenerate_review_cards", "Regenera este bloque", block_id=self.block)
        self.assertIn("queued", result["note"])
        self.assertEqual(self.sql("SELECT status FROM knowledge_card_job WHERE block_id = %s", self.block), [("pending",)])
        self.ok(self.c.post(f"/agent/actions/{result['action_id']}/undo"), code=409)
        jobs = self.run_tool("review_generation_jobs", "Consulta el estado", block_id=self.block)
        self.assertEqual(jobs["jobs"][0]["status"], "pending")
        self.assertIn("worker_online", jobs)

    def test_card_change_during_verification_is_rejected(self):
        from agent import review_cards
        card = self.card()
        cur = self.db.cursor(cursor_factory=RealDictCursor)

        def concurrent_edit(*args):
            self.sql("UPDATE knowledge_card SET answer_md = 'External edit' WHERE id = %s", card)
            return {"owner_quote": "Cambia la respuesta"}

        with patch.dict(ctx, {"trigger": "chat", "owner_messages": ["Cambia la respuesta"]}, clear=True), \
             patch("agent.review_cards._verify", side_effect=concurrent_edit):
            with self.assertRaisesRegex(ToolError, "changed"):
                review_cards.update_card(cur, card, answer="New answer")
        self.db.rollback()
        self.assertEqual(self.sql("SELECT answer_md FROM knowledge_card WHERE id = %s", card), [("External edit",)])

    def test_real_verifier_refuses_without_current_chat_or_when_not_allowed(self):
        from agent import review_cards
        cur = self.db.cursor(cursor_factory=RealDictCursor)
        card = self.card()
        with patch.dict(ctx, {"trigger": "hourly"}, clear=True):
            with self.assertRaises(ToolError):
                review_cards.update_card(cur, card, status="suspended")
        decision = {"tool_calls": [{"name": "calendar_intent_decision", "arguments": json.dumps(
            {"allowed": False, "operation": "update_review_card", "owner_quote": "suspende",
             "reason": "not the requested card"})}]}
        with patch.dict(ctx, {"trigger": "chat", "owner_messages": ["suspende"]}, clear=True), \
             patch.object(brain_llm, "complete", return_value=decision):
            with self.assertRaises(ToolError):
                review_cards.update_card(cur, card, status="suspended")
        self.db.rollback()
        self.assertEqual(self.sql("SELECT status FROM knowledge_card WHERE id = %s", card), [("active",)])


@unittest.skipUnless(os.getenv("TEST_DATABASE_URL"), "set TEST_DATABASE_URL to run against Postgres")
class AgentSessionWriteTests(AgentDBTestCase):
    def test_eight_writes_are_committed_in_one_session(self):
        settings = self.ok(self.c.get("/agent/settings"))
        self.assertIsNone(settings["limits"]["max_writes_per_session"])
        tomorrow = (local_today() + timedelta(days=1)).isoformat()
        calls = [call("create_task", title=f"Task {i}", date=tomorrow) for i in range(8)]
        llm = ScriptedLLM([
            {"content": None, "tool_calls": calls},
            {"content": None, "tool_calls": [call("finish", summary="Tasks created")]},
        ])
        with patch.object(brain_llm, "chat", llm):
            res = brain_session.run_session(force=True)
        self.assertEqual(res["status"], "done")
        self.assertEqual(res["writes"], 8)
        self.assertEqual(self.sql("SELECT COUNT(*) FROM task")[0][0], 8)
        self.assertEqual(self.sql("SELECT COUNT(*) FROM agent_action WHERE kind = 'create_task'")[0][0], 8)


@unittest.skipUnless(os.getenv("TEST_DATABASE_URL"), "set TEST_DATABASE_URL to run against Postgres")
class AgentCalendarAndWaterTests(AgentDBTestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls._calendar_check = patch("agent.calendar_changes._verify", return_value={"reason": "test"})
        cls._calendar_check.start()

    @classmethod
    def tearDownClass(cls):
        cls._calendar_check.stop()
        super().tearDownClass()

    def test_log_water_amount_goal_and_undo(self):
        from routers.water import _ensure_water_tables

        cur = self.db.cursor()
        _ensure_water_tables(cur)
        self.db.commit()
        today = local_today()
        self.sql("DELETE FROM water_log WHERE date = %s", today)
        self.sql("DELETE FROM water_day WHERE date = %s", today)
        llm = ScriptedLLM([
            {"content": None, "tool_calls": [
                call("log_water", mode="amount", amount_ml=500),
                call("log_water", mode="goal"),
                call("log_water", mode="goal"),
                call("log_water", mode="amount", amount_ml=0),
            ]},
            {"content": None, "tool_calls": [call("finish", summary="Water recorded.")]},
        ])
        with patch.object(brain_llm, "chat", llm):
            res = brain_session.run_session(force=True)
        self.assertEqual(res["status"], "done")
        self.assertEqual(self.sql("SELECT water FROM water_day WHERE date = %s", today)[0][0], 2500)
        self.assertEqual(self.sql("SELECT water_increment FROM water_log WHERE date = %s ORDER BY id", today),
                         [(500,), (2000,)])
        actions = self.sql("SELECT id FROM agent_action WHERE kind = 'log_water' ORDER BY id")
        self.assertEqual(len(actions), 2)

        # A later manual drink must survive undoing the agent's goal adjustment.
        self.sql("UPDATE water_day SET water = water + 300 WHERE date = %s", today)
        self.sql("INSERT INTO water_log (event, date, water_increment) VALUES ('manual', %s, 300)", today)
        self.ok(self.c.post(f"/agent/actions/{actions[-1][0]}/undo"))
        self.assertEqual(self.sql("SELECT water FROM water_day WHERE date = %s", today)[0][0], 800)
        self.assertEqual(self.sql("SELECT water_increment FROM water_log WHERE date = %s ORDER BY id", today),
                         [(500,), (2000,), (300,), (-2000,)])

    def test_calendar_event_keeps_requested_duration(self):
        tomorrow = local_today() + timedelta(days=1)
        llm = ScriptedLLM([
            {"content": None, "tool_calls": [call("create_calendar_event", title="Work", date=tomorrow.isoformat(),
                                                start="09:00", duration_minutes=480)]},
            {"content": None, "tool_calls": [call("finish", summary="Work scheduled.")]},
        ])
        with patch.object(brain_llm, "chat", llm):
            res = brain_session.run_session(force=True)
        self.assertEqual(res["status"], "done")
        result = json.loads(self.sql("""SELECT result FROM agent_session_step
                                         WHERE session_id = %s AND tool = 'create_calendar_event'""",
                                      res["session_id"])[0][0])
        self.assertTrue(result["ok"])
        row = self.sql("""SELECT duration_minutes, start_time, end_time FROM calendar_item
                          WHERE title = %s AND start_time::date = %s""", "🤖 Work", tomorrow)[-1]
        self.assertEqual(row[0], 480)
        self.assertEqual(row[2] - row[1], timedelta(hours=8))

    def test_calendar_recurrence_survives_future_views_and_single_deletion(self):
        tomorrow = local_today() + timedelta(days=1)
        far_future = tomorrow + timedelta(weeks=60)
        llm = ScriptedLLM([
            {"content": None, "tool_calls": [
                call("create_calendar_event", title="Existing", date=tomorrow.isoformat(),
                     start="10:00", duration_minutes=60),
                call("create_recurring_event", title="Work", start_date=tomorrow.isoformat(), start="09:00",
                     duration_minutes=480, frequency="weekly", interval=1, weekdays=[tomorrow.weekday()],
                     repeat_forever=True),
            ]},
            {"content": None, "tool_calls": [call("finish", summary="Scheduled work.")]},
        ])
        with patch.object(brain_llm, "chat", llm):
            res = brain_session.run_session(force=True)
        self.assertEqual(res["status"], "done")
        result = json.loads(self.sql("""SELECT result FROM agent_session_step
                                         WHERE session_id = %s AND tool = 'create_recurring_event'""",
                                      res["session_id"])[0][0])
        self.assertTrue(result["ok"])
        self.assertTrue(result["conflicts"])
        day = self.ok(self.c.get("/calendar/day", params={"day": far_future.isoformat()}))
        items = [item for slot in day["slots"] for item in slot["items"] if item["title"] == "🤖 Work"]
        self.assertTrue(items)
        event = items[0]
        start_hour = int(event["start_time"][11:13])
        slot = next(s for s in day["slots"] if s["hour"] == start_hour)
        self.ok(self.c.post(f"/calendar/slot/{slot['slot_id']}/item",
                            json={"item_id": event["id"], "title": ""}))
        again = self.ok(self.c.get("/calendar/day", params={"day": far_future.isoformat()}))
        self.assertNotIn(event["id"], [item["id"] for s in again["slots"] for item in s["items"]])
        next_week = self.ok(self.c.get("/calendar/day", params={"day": (far_future + timedelta(weeks=1)).isoformat()}))
        self.assertTrue(any(item["title"] == "🤖 Work" for s in next_week["slots"] for item in s["items"]))

    def test_move_conflicting_event_only_after_request_and_undo(self):
        tomorrow = local_today() + timedelta(days=1)
        day = self.ok(self.c.get("/calendar/day", params={"day": tomorrow.isoformat()}))
        slot = next(s for s in day["slots"] if s["hour"] == 10)
        event = self.ok(self.c.post(f"/calendar/slot/{slot['slot_id']}/item",
                                   json={"title": "Appointment", "start_minute": 0, "duration_minutes": 60}))
        item_id = event["item_id"]
        action = call("reschedule_calendar_event", item_id=item_id, date=tomorrow.isoformat(), start="11:00")
        with patch.object(brain_llm, "chat", ScriptedLLM([{"content": None, "tool_calls": [action]}])):
            unprompted = brain_session.run_session(force=True)
        result = json.loads(self.sql("""SELECT result FROM agent_session_step WHERE session_id = %s
                                     AND tool = 'reschedule_calendar_event'""", unprompted["session_id"])[0][0])
        self.assertIn("owner", result["error"])
        self.sql("INSERT INTO agent_message (role, text) VALUES ('owner', 'Move my appointment to 11:00')")
        with patch.object(brain_llm, "chat", ScriptedLLM([{"content": None, "tool_calls": [action]}])):
            prompted = brain_session.run_session(trigger="chat")
        result = json.loads(self.sql("""SELECT result FROM agent_session_step WHERE session_id = %s
                                     AND tool = 'reschedule_calendar_event'""", prompted["session_id"])[0][0])
        self.assertTrue(result["ok"])
        self.assertEqual(self.sql("SELECT EXTRACT(HOUR FROM start_time) FROM calendar_item WHERE id = %s", item_id)[0][0], 11)
        self.ok(self.c.post(f"/agent/actions/{result['action_id']}/undo"))
        self.assertEqual(self.sql("SELECT EXTRACT(HOUR FROM start_time) FROM calendar_item WHERE id = %s", item_id)[0][0], 10)

    def test_overlapping_manual_events_keep_both(self):
        tomorrow = local_today() + timedelta(days=2)
        day = self.ok(self.c.get("/calendar/day", params={"day": tomorrow.isoformat()}))
        slot = next(s for s in day["slots"] if s["hour"] == 10)
        path = f"/calendar/slot/{slot['slot_id']}/item"
        first = self.ok(self.c.post(path, json={"title": "First", "start_minute": 30, "duration_minutes": 120}))
        second = self.ok(self.c.post(path, json={"title": "Second", "start_minute": 30, "duration_minutes": 60}))
        self.assertIn(first["item_id"], [c["id"] for c in second["conflicts"]])
        day = self.ok(self.c.get("/calendar/day", params={"day": tomorrow.isoformat()}))
        slot = next(s for s in day["slots"] if s["hour"] == 10)
        self.assertTrue({first["item_id"], second["item_id"]}.issubset({i["id"] for i in slot["items"]}))
        continuation = next(s for s in day["slots"] if s["hour"] == 11)
        item = next(i for i in continuation["items"] if i["id"] == first["item_id"])
        self.assertEqual((item["anchor_slot_id"], item["anchor_start_minute"]), (slot["slot_id"], 30))
        self.ok(self.c.post(f"/calendar/slot/{item['anchor_slot_id']}/item",
                            json={"item_id": item["id"], "title": "Renamed",
                                  "start_minute": item["anchor_start_minute"], "duration_minutes": 120}))
        self.assertEqual(self.sql("SELECT EXTRACT(MINUTE FROM start_time) FROM calendar_item WHERE id = %s",
                                  item["id"])[0][0], 30)

    def test_created_event_undo_preserves_later_edits(self):
        tomorrow = local_today() + timedelta(days=4)
        llm = ScriptedLLM([{"content": None, "tool_calls": [
            call("create_calendar_event", title="Work", date=tomorrow.isoformat(),
                 start="09:00", duration_minutes=480),
        ]}])
        with patch.object(brain_llm, "chat", llm):
            res = brain_session.run_session(force=True)
        result = json.loads(self.sql("""SELECT result FROM agent_session_step WHERE session_id = %s
                                     AND tool = 'create_calendar_event'""", res["session_id"])[0][0])
        self.sql("UPDATE calendar_item SET title = 'Changed' WHERE id = %s", result["item_id"])
        self.ok(self.c.post(f"/agent/actions/{result['action_id']}/undo"), 409)
        self.assertEqual(self.sql("SELECT title FROM calendar_item WHERE id = %s", result["item_id"])[0][0], "Changed")

    def test_many_conflicts_keep_the_result_parseable_and_report_omissions(self):
        tomorrow = local_today() + timedelta(days=19)
        day = self.ok(self.c.get("/calendar/day", params={"day": tomorrow.isoformat()}))
        slot = next(s for s in day["slots"] if s["hour"] == 4)
        self.sql("""INSERT INTO calendar_item
                    (calendar_slot_id, item_kind, title, position, duration_minutes, start_minute,
                     start_time, end_time, featured)
                    SELECT %s, 'note', repeat('x', 500), n, 60, 0,
                           %s::date + time '04:00', %s::date + time '05:00', FALSE
                    FROM generate_series(1, 25) n""", slot["slot_id"], tomorrow, tomorrow)
        llm = ScriptedLLM([{"content": None, "tool_calls": [
            call("create_calendar_event", title="New", date=tomorrow.isoformat(),
                 start="04:00", duration_minutes=60),
        ]}])
        with patch.object(brain_llm, "chat", llm):
            res = brain_session.run_session(force=True)
        result = json.loads(self.sql("""SELECT result FROM agent_session_step WHERE session_id = %s
                                     AND tool = 'create_calendar_event'""", res["session_id"])[0][0])
        self.assertEqual(result["conflict_count"], 25)
        self.assertEqual(result["conflicts_omitted"], 13)

    def test_series_checks_weekly_templates_and_materializes_concurrently(self):
        from routers import calendar_recurrence
        import psycopg2

        start = local_today() + timedelta(days=9)
        self.sql("""INSERT INTO calendar_weekly_template
                    (day_of_week, start_hour, start_minute, duration_minutes, title, item_kind)
                    VALUES (%s, 12, 0, 60, 'Template', 'note')""", start.weekday())
        llm = ScriptedLLM([{"content": None, "tool_calls": [
            call("create_recurring_event", title="Overlap", start_date=start.isoformat(), start="12:00",
                 duration_minutes=60, frequency="weekly", weekdays=[start.weekday()], repeat_forever=True),
        ]}])
        with patch.object(brain_llm, "chat", llm):
            res = brain_session.run_session(force=True)
        result = json.loads(self.sql("""SELECT result FROM agent_session_step WHERE session_id = %s
                                     AND tool = 'create_recurring_event'""", res["session_id"])[0][0])
        self.assertTrue(any(c["title"] == "Template" for c in result["conflicts"]))
        future = start + timedelta(weeks=60)

        def materialize():
            conn = psycopg2.connect()
            try:
                calendar_recurrence.materialize_day(conn.cursor(), future)
                conn.commit()
            finally:
                conn.close()

        with ThreadPoolExecutor(max_workers=2) as pool:
            list(pool.map(lambda _: materialize(), range(2)))
        self.assertEqual(self.sql("""SELECT COUNT(*) FROM calendar_recurrence_occurrence
                                     WHERE recurrence_id = %s AND occurrence_date = %s""",
                                  result["recurrence_id"], future)[0][0], 1)
        self.sql("UPDATE calendar_weekly_template SET active = FALSE WHERE title = 'Template'")

    def test_insights_materializes_recurring_events_in_its_window(self):
        start = local_today() + timedelta(days=1)
        llm = ScriptedLLM([{"content": None, "tool_calls": [
            call("create_recurring_event", title="FutureInsight", start_date=start.isoformat(), start="12:00",
                 duration_minutes=60, frequency="daily", repeat_forever=True),
        ]}])
        with patch.object(brain_llm, "chat", llm):
            res = brain_session.run_session(force=True)
        result = json.loads(self.sql("""SELECT result FROM agent_session_step WHERE session_id = %s
                                     AND tool = 'create_recurring_event'""", res["session_id"])[0][0])
        before = local_today() + timedelta(days=29)
        self.assertFalse(self.sql("""SELECT 1 FROM calendar_recurrence_occurrence
                                     WHERE recurrence_id = %s AND occurrence_date = %s""",
                                  result["recurrence_id"], before))
        self.ok(self.c.get("/insights/summary", params={"domain": "schedule", "period_days": 30}))
        self.assertTrue(self.sql("""SELECT 1 FROM calendar_recurrence_occurrence
                                    WHERE recurrence_id = %s AND occurrence_date = %s""",
                                 result["recurrence_id"], before))

    def test_undo_series_refuses_to_delete_an_edited_occurrence(self):
        tomorrow = local_today() + timedelta(days=3)
        llm = ScriptedLLM([{"content": None, "tool_calls": [
            call("create_recurring_event", title="Study", start_date=tomorrow.isoformat(), start="08:00",
                 duration_minutes=60, frequency="daily", repeat_forever=True),
        ]}])
        with patch.object(brain_llm, "chat", llm):
            res = brain_session.run_session(force=True)
        result = json.loads(self.sql("""SELECT result FROM agent_session_step WHERE session_id = %s
                                     AND tool = 'create_recurring_event'""", res["session_id"])[0][0])
        self.assertTrue(result["ok"])
        rid, action_id = result["recurrence_id"], result["action_id"]
        item_id = self.sql("""SELECT item_id FROM calendar_recurrence_occurrence
                              WHERE recurrence_id = %s ORDER BY occurrence_date LIMIT 1""", rid)[0][0]
        self.sql("UPDATE calendar_item SET title = 'Edited' WHERE id = %s", item_id)
        self.ok(self.c.post(f"/agent/actions/{action_id}/undo"), 409)
        self.assertEqual(self.sql("SELECT title FROM calendar_item WHERE id = %s", item_id)[0][0], "Edited")
        self.sql("UPDATE calendar_item SET title = '🤖 Study' WHERE id = %s", item_id)
        self.ok(self.c.post(f"/agent/actions/{action_id}/undo"))
        self.assertFalse(self.sql("SELECT id FROM calendar_recurrence WHERE id = %s", rid))
        self.assertFalse(self.sql("SELECT id FROM calendar_item WHERE id = %s", item_id))


@unittest.skipUnless(os.getenv("TEST_DATABASE_URL"), "set TEST_DATABASE_URL to run against Postgres")
class VerifiedCalendarTests(AgentDBTestCase):
    def run_tool(self, name, request, **args):
        def verify(messages, tools, **kwargs):
            payload = json.loads(messages[-1]["content"])
            return {"tool_calls": [{"name": "calendar_intent_decision", "arguments": json.dumps(
                {"allowed": True, "operation": payload["operation"], "owner_quote": request, "reason": ""})}]}
        cur = self.db.cursor(cursor_factory=RealDictCursor)
        try:
            with patch.dict(ctx, {"trigger": "chat", "owner_messages": [request]}, clear=True), \
                    patch.object(brain_llm, "complete", side_effect=verify):
                result = brain_session.execute_tool(cur, name, args, {"writes": 0})
            self.db.commit()
            return result
        except Exception:
            self.db.rollback()
            raise

    def test_edit_series_preserves_history_and_exceptions(self):
        from routers import calendar_recurrence

        today = local_today()
        start = today - timedelta(days=10)
        first = today + timedelta(days=1)
        series_id = self.sql("""INSERT INTO calendar_recurrence
            (title, start_date, start_minute, duration_minutes, frequency, interval_count, weekdays)
            VALUES ('Gym', %s, 300, 120, 'daily', 1, '{}') RETURNING id""", start)[0][0]
        with self.db.cursor() as cur:
            for day in (today - timedelta(days=1), first, first + timedelta(days=1), first + timedelta(days=2)):
                calendar_recurrence.materialize_day(cur, day)
        self.db.commit()
        deleted_date = first + timedelta(days=1)
        edited_date = first + timedelta(days=2)
        deleted = self.sql("""SELECT item_id FROM calendar_recurrence_occurrence
                               WHERE recurrence_id = %s AND occurrence_date = %s""", series_id, deleted_date)[0][0]
        edited = self.sql("""SELECT item_id FROM calendar_recurrence_occurrence
                              WHERE recurrence_id = %s AND occurrence_date = %s""", series_id, edited_date)[0][0]
        self.sql("DELETE FROM calendar_item WHERE id = %s", deleted)
        self.sql("UPDATE calendar_item SET title = 'Custom gym' WHERE id = %s", edited)
        result = self.run_tool("edit_recurring_event", "Cambia la duración del gimnasio a 60 minutos",
                               recurrence_id=series_id, duration_minutes=60, effective_date=first.isoformat())
        self.assertEqual((result["updated_occurrences"], result["preserved_exceptions"]), (1, 2))
        rows = self.sql("""SELECT ro.occurrence_date, ci.title, ci.duration_minutes
                           FROM calendar_recurrence_occurrence ro
                           LEFT JOIN calendar_item ci ON ci.id = ro.item_id
                           WHERE ro.recurrence_id = %s ORDER BY ro.occurrence_date""", series_id)
        self.assertEqual(rows, [(today - timedelta(days=1), "Gym", 120), (first, "Gym", 60),
                                (deleted_date, None, None), (edited_date, "Custom gym", 120)])
        with self.db.cursor() as cur:
            calendar_recurrence.materialize_day(cur, today - timedelta(days=2))
            calendar_recurrence.materialize_day(cur, deleted_date)
            calendar_recurrence.materialize_day(cur, first + timedelta(days=30))
        self.db.commit()
        self.assertEqual(self.sql("""SELECT ci.duration_minutes FROM calendar_recurrence_occurrence ro
                                      JOIN calendar_item ci ON ci.id = ro.item_id
                                      WHERE ro.recurrence_id = %s AND ro.occurrence_date = %s""",
                                  series_id, today - timedelta(days=2))[0][0], 120)
        self.assertEqual(self.sql("""SELECT ci.duration_minutes FROM calendar_recurrence_occurrence ro
                                      JOIN calendar_item ci ON ci.id = ro.item_id
                                      WHERE ro.recurrence_id = %s AND ro.occurrence_date = %s""",
                                  series_id, first + timedelta(days=30))[0][0], 60)
        self.assertIsNone(self.sql("""SELECT item_id FROM calendar_recurrence_occurrence
                                      WHERE recurrence_id = %s AND occurrence_date = %s""",
                                  series_id, deleted_date)[0][0])

    def test_edit_series_pattern_conflicts_and_undo(self):
        from routers import calendar_recurrence

        first = local_today() + timedelta(days=7)
        second = first + timedelta(days=1)
        series_id = self.sql("""INSERT INTO calendar_recurrence
            (title, start_date, start_minute, duration_minutes, frequency, interval_count, weekdays)
            VALUES ('Study', %s, 480, 60, 'daily', 1, '{}') RETURNING id""", first)[0][0]
        with self.db.cursor() as cur:
            calendar_recurrence.materialize_day(cur, first)
            calendar_recurrence.materialize_day(cur, second)
        self.db.commit()
        original = self.sql("""SELECT ro.occurrence_date, ci.id, ci.start_time, ci.duration_minutes
                               FROM calendar_recurrence_occurrence ro JOIN calendar_item ci ON ci.id = ro.item_id
                               WHERE ro.recurrence_id = %s ORDER BY ro.occurrence_date""", series_id)
        self.sql("""INSERT INTO calendar_item
            (item_kind, title, duration_minutes, start_minute, start_time, end_time, featured)
            VALUES ('note', 'Conflict', 60, 0, %s::date + time '09:00', %s::date + time '10:00', FALSE)""",
                 first, first)
        result = self.run_tool("edit_recurring_event", "Cambia Study a Study weekly, semanal a las 9 durante 90 minutos",
                               recurrence_id=series_id, title="Study weekly", start="09:00", duration_minutes=90, frequency="weekly",
                               weekdays=[first.weekday()], effective_date=first.isoformat())
        self.assertEqual((result["updated_occurrences"], result["removed_occurrences"]), (1, 1))
        self.assertTrue(any(c["title"] == "Conflict" for c in result["conflicts"]))
        self.assertEqual(self.sql("""SELECT COUNT(*) FROM calendar_recurrence_occurrence
                                      WHERE recurrence_id = %s""", series_id)[0][0], 1)
        with self.db.cursor() as cur:
            calendar_recurrence.materialize_day(cur, first + timedelta(days=7))
        self.db.commit()
        self.ok(self.c.post(f"/agent/actions/{result['action_id']}/undo"))
        self.assertEqual(self.sql("""SELECT ro.occurrence_date, ci.id, ci.start_time, ci.duration_minutes
                                      FROM calendar_recurrence_occurrence ro JOIN calendar_item ci ON ci.id = ro.item_id
                                      WHERE ro.recurrence_id = %s AND ro.occurrence_date <= %s
                                      ORDER BY ro.occurrence_date""", series_id, second), original)
        self.assertEqual(self.sql("""SELECT ci.duration_minutes, EXTRACT(HOUR FROM ci.start_time)
                                      FROM calendar_recurrence_occurrence ro JOIN calendar_item ci ON ci.id = ro.item_id
                                      WHERE ro.recurrence_id = %s AND ro.occurrence_date = %s""",
                                  series_id, first + timedelta(days=7)), [(60, 8)])
        self.assertFalse(self.sql("SELECT id FROM calendar_recurrence_revision WHERE recurrence_id = %s", series_id))

    def test_edit_preserves_exception_even_if_it_matches_fields_on_a_removed_weekday(self):
        from routers import calendar_recurrence

        first = local_today() + timedelta(days=8)
        exception_day = first + timedelta(days=1)
        series_id = self.sql("""INSERT INTO calendar_recurrence
            (title, start_date, start_minute, duration_minutes, frequency, interval_count, weekdays)
            VALUES ('Original series', %s, 480, 60, 'daily', 1, '{}') RETURNING id""", first)[0][0]
        with self.db.cursor() as cur:
            calendar_recurrence.materialize_day(cur, exception_day)
        self.db.commit()
        item_id = self.sql("SELECT item_id FROM calendar_recurrence_occurrence WHERE recurrence_id = %s",
                           series_id)[0][0]
        self.sql("UPDATE calendar_item SET title = 'Custom' WHERE id = %s", item_id)
        self.run_tool("edit_recurring_event", "Haz semanal Original series y llámala Nuevo",
                      recurrence_id=series_id, title="Nuevo", frequency="weekly", weekdays=[first.weekday()],
                      effective_date=first.isoformat())
        self.sql("UPDATE calendar_item SET title = 'Nuevo' WHERE id = %s", item_id)
        result = self.run_tool("edit_recurring_event", "Cambia la duración de Nuevo a 90 minutos",
                               recurrence_id=series_id, duration_minutes=90, effective_date=first.isoformat())
        self.assertEqual(result["preserved_exceptions"], 1)
        self.assertEqual(self.sql("SELECT title, duration_minutes FROM calendar_item WHERE id = %s", item_id),
                         [("Nuevo", 60)])

    def test_series_read_identifies_occurrences_and_latest_configuration(self):
        from agent.brain import read_tools
        from routers import calendar_recurrence

        first = local_today() + timedelta(days=3)
        series_id = self.sql("""INSERT INTO calendar_recurrence
            (title, start_date, start_minute, duration_minutes, frequency, interval_count, weekdays)
            VALUES ('Specific reading series', %s, 720, 120, 'daily', 1, '{}') RETURNING id""", first)[0][0]
        with self.db.cursor() as cur:
            calendar_recurrence.materialize_day(cur, first)
        self.db.commit()
        self.run_tool("edit_recurring_event", "Cambia Specific reading series a 60 minutos",
                      recurrence_id=series_id, duration_minutes=60, effective_date=first.isoformat())
        cur = self.db.cursor(cursor_factory=RealDictCursor)
        rows = read_tools.t_calendar_series(cur, query="Specific reading")
        series = next(row for row in rows["series"] if row["id"] == series_id)
        self.assertEqual(series["latest_edit"]["duration_minutes"], 60)
        self.assertIsNone(series["current_edit"])
        with patch("agent.brain.read_tools.local_today", return_value=first):
            current = read_tools.t_calendar_series(cur, query="Specific reading")["series"][0]
        self.assertEqual(current["current_edit"]["duration_minutes"], 60)
        schedule = read_tools.t_schedule(cur, days=4)
        event = next(event for event in schedule["events"] if event["title"] == "Specific reading series")
        self.assertEqual(event["recurrence_id"], series_id)
        self.db.rollback()

    def test_series_verifier_receives_bounded_occurrence_sample(self):
        from routers import calendar_recurrence

        first = local_today() + timedelta(days=3)
        series_id = self.sql("""INSERT INTO calendar_recurrence
            (title, start_date, start_minute, duration_minutes, frequency, interval_count, weekdays)
            VALUES ('Many occurrences', %s, 480, 120, 'daily', 1, '{}') RETURNING id""", first)[0][0]
        similar_id = self.sql("""INSERT INTO calendar_recurrence
            (title, start_date, start_minute, duration_minutes, frequency, interval_count, weekdays)
            VALUES ('Many occurrences alternative', %s, 600, 60, 'daily', 1, '{}') RETURNING id""", first)[0][0]
        with self.db.cursor() as cur:
            calendar_recurrence.materialize_range(cur, first, first + timedelta(days=15))
        self.db.commit()
        request = "Cambia a una hora Many occurrences"
        observed = []
        def verify(messages, tools, **kwargs):
            payload = json.loads(messages[-1]["content"])
            observed.append(payload["calendar_data"])
            return {"tool_calls": [{"name": "calendar_intent_decision", "arguments": json.dumps(
                {"allowed": True, "operation": "edit_recurring_event", "owner_quote": request, "reason": ""})}]}
        cur = self.db.cursor(cursor_factory=RealDictCursor)
        with patch.dict(ctx, {"trigger": "chat", "owner_messages": [request]}, clear=True), \
                patch.object(brain_llm, "complete", side_effect=verify):
            brain_session.execute_tool(cur, "edit_recurring_event", {
                "recurrence_id": series_id, "duration_minutes": 60, "effective_date": first.isoformat()},
                {"writes": 0})
        self.db.commit()
        self.assertEqual(observed[0]["before"]["occurrence_count"], 16)
        self.assertEqual(len(observed[0]["before"]["occurrence_sample"]), 12)
        self.assertEqual(observed[0]["before"]["occurrences_omitted"], 4)
        self.assertEqual(observed[0]["before"]["version_at_effective_date"]["duration_minutes"], 120)
        self.assertIn(similar_id, [row["id"] for row in observed[0]["preview"]["similar_series"]])

    def test_series_edit_invalid_input_makes_no_changes(self):
        first = local_today() + timedelta(days=10)
        series_id = self.sql("""INSERT INTO calendar_recurrence
            (title, start_date, start_minute, duration_minutes, frequency, interval_count, weekdays)
            VALUES ('Validated', %s, 480, 60, 'daily', 1, '{}') RETURNING id""", first)[0][0]
        cases = [
            {"duration_minutes": 0}, {"duration_minutes": True}, {"start": "25:00"}, {"frequency": "weekly"},
            {"frequency": "daily", "weekdays": [1]}, {"end_date": "bad-date"},
            {"end_date": (first - timedelta(days=1)).isoformat()},
            {"end_date": first.isoformat(), "repeat_forever": True}, {"repeat_forever": False},
            {"effective_date": (local_today() - timedelta(days=1)).isoformat(), "duration_minutes": 90},
        ]
        for kwargs in cases:
            with self.subTest(kwargs=kwargs), self.assertRaises(ToolError):
                self.run_tool("edit_recurring_event", "Edita la serie Validated",
                              recurrence_id=series_id, **kwargs)
        self.assertFalse(self.sql("SELECT id FROM calendar_recurrence_revision WHERE recurrence_id = %s", series_id))

    def test_undo_edit_after_occurrences_started_preserves_history(self):
        from routers import calendar_recurrence

        first = local_today() + timedelta(days=4)
        series_id = self.sql("""INSERT INTO calendar_recurrence
            (title, start_date, start_minute, duration_minutes, frequency, interval_count, weekdays)
            VALUES ('Daily study', %s, 480, 120, 'daily', 1, '{}') RETURNING id""", first)[0][0]
        with self.db.cursor() as cur:
            calendar_recurrence.materialize_day(cur, first)
            calendar_recurrence.materialize_day(cur, first + timedelta(days=5))
        self.db.commit()
        result = self.run_tool("edit_recurring_event", "Cambia a una hora la serie diaria de estudio",
                               recurrence_id=series_id, duration_minutes=60, effective_date=first.isoformat())
        with patch("agent.calendar_series.local_now", return_value=datetime.combine(first + timedelta(days=2),
                                                                                   time(hour=12))):
            self.ok(self.c.post(f"/agent/actions/{result['action_id']}/undo"))
        with self.db.cursor() as cur:
            calendar_recurrence.materialize_day(cur, first + timedelta(days=1))
            calendar_recurrence.materialize_day(cur, first + timedelta(days=6))
        self.db.commit()
        self.assertEqual(self.sql("""SELECT ro.occurrence_date, ci.duration_minutes
                                      FROM calendar_recurrence_occurrence ro JOIN calendar_item ci ON ci.id = ro.item_id
                                      WHERE ro.recurrence_id = %s ORDER BY ro.occurrence_date""", series_id),
                         [(first, 60), (first + timedelta(days=1), 60),
                          (first + timedelta(days=5), 120), (first + timedelta(days=6), 120)])

    def test_edit_series_refuses_concurrent_changes_and_undo_preserves_later_edits(self):
        import psycopg2

        first = local_today() + timedelta(days=5)
        series_id = self.sql("""INSERT INTO calendar_recurrence
            (title, start_date, start_minute, duration_minutes, frequency, interval_count, weekdays)
            VALUES ('Concurrent study', %s, 480, 120, 'daily', 1, '{}') RETURNING id""", first)[0][0]
        from routers import calendar_recurrence
        with self.db.cursor() as cur:
            calendar_recurrence.materialize_day(cur, first)
        self.db.commit()
        item_id = self.sql("""SELECT item_id FROM calendar_recurrence_occurrence WHERE recurrence_id = %s""",
                           series_id)[0][0]
        def concurrent_edit(*args):
            conn = psycopg2.connect()
            try:
                with conn.cursor() as cur:
                    cur.execute("UPDATE calendar_item SET title = 'Edited concurrently' WHERE id = %s", (item_id,))
                conn.commit()
            finally:
                conn.close()
            return {"reason": "test"}
        cur = self.db.cursor(cursor_factory=RealDictCursor)
        with patch("agent.calendar_changes._verify", side_effect=concurrent_edit):
            with self.assertRaises(ToolError):
                brain_session.execute_tool(cur, "edit_recurring_event", {
                    "recurrence_id": series_id, "duration_minutes": 60, "effective_date": first.isoformat()},
                    {"writes": 0})
        self.db.rollback()
        self.assertFalse(self.sql("SELECT id FROM calendar_recurrence_revision WHERE recurrence_id = %s", series_id))
        self.assertEqual(self.sql("SELECT title FROM calendar_item WHERE id = %s", item_id)[0][0], "Edited concurrently")
        self.sql("UPDATE calendar_item SET title = 'Concurrent study' WHERE id = %s", item_id)
        result = self.run_tool("edit_recurring_event", "Cambia la duración de la serie de estudio a una hora",
                               recurrence_id=series_id, duration_minutes=60, effective_date=first.isoformat())
        self.sql("UPDATE calendar_item SET title = 'Edited afterwards' WHERE id = %s", item_id)
        self.ok(self.c.post(f"/agent/actions/{result['action_id']}/undo"), 409)
        self.assertEqual(self.sql("SELECT title, duration_minutes FROM calendar_item WHERE id = %s", item_id),
                         [("Edited afterwards", 60)])

    def test_series_edit_changes_end_date_and_can_resume(self):
        from routers import calendar_recurrence

        first = local_today() + timedelta(days=6)
        end = first + timedelta(days=2)
        series_id = self.sql("""INSERT INTO calendar_recurrence
            (title, start_date, start_minute, duration_minutes, frequency, interval_count, weekdays)
            VALUES ('Finite', %s, 480, 60, 'daily', 1, '{}') RETURNING id""", first)[0][0]
        self.run_tool("edit_recurring_event", "Termina la serie Finite después de tres días",
                      recurrence_id=series_id, end_date=end.isoformat(), effective_date=first.isoformat())
        with self.db.cursor() as cur:
            calendar_recurrence.materialize_day(cur, end)
            calendar_recurrence.materialize_day(cur, end + timedelta(days=1))
        self.db.commit()
        self.assertTrue(self.sql("""SELECT 1 FROM calendar_recurrence_occurrence
                                     WHERE recurrence_id = %s AND occurrence_date = %s""", series_id, end))
        self.assertFalse(self.sql("""SELECT 1 FROM calendar_recurrence_occurrence
                                      WHERE recurrence_id = %s AND occurrence_date = %s""",
                                  series_id, end + timedelta(days=1)))
        self.run_tool("edit_recurring_event", "Haz indefinida la serie Finite",
                      recurrence_id=series_id, repeat_forever=True, effective_date=(end + timedelta(days=1)).isoformat())
        with self.db.cursor() as cur:
            calendar_recurrence.materialize_day(cur, end + timedelta(days=1))
        self.db.commit()
        self.assertTrue(self.sql("""SELECT 1 FROM calendar_recurrence_occurrence
                                     WHERE recurrence_id = %s AND occurrence_date = %s""",
                                 series_id, end + timedelta(days=1)))

    def test_deletion_request_never_creates_substitute_event(self):
        tomorrow = (local_today() + timedelta(days=1)).isoformat()
        self.sql("INSERT INTO agent_message (role, text) VALUES ('owner', 'Elimina todos los desayunos futuros')")
        llm = ScriptedLLM([
            {"content": None, "tool_calls": [call("create_calendar_event", title="Delete Breakfast session",
                                                   date=tomorrow, start="05:30", duration_minutes=30)]},
            {"content": None, "tool_calls": [call("finish", summary="Could not create an event.")]},
        ])
        with patch.object(brain_llm, "chat", llm):
            result = brain_session.run_session(force=True)
        step = json.loads(self.sql("""SELECT result FROM agent_session_step WHERE session_id = %s
                                      AND tool = 'create_calendar_event'""", result["session_id"])[0][0])
        self.assertIn("no event was created", step["error"])
        self.assertFalse(self.sql("SELECT id FROM calendar_item WHERE title LIKE '%%Delete Breakfast%%'"))

    def test_removal_clarification_never_creates_substitute_task(self):
        cur = self.db.cursor(cursor_factory=RealDictCursor)
        context = {"trigger": "chat", "owner_messages": ["en las tasks"],
                   "calendar_context": [{"role": "owner", "text": "desactiva las task recurrentes de clean dishes"}]}
        with patch.dict(ctx, context, clear=True), patch.object(brain_llm, "complete") as verifier:
            with self.assertRaisesRegex(ToolError, "no task was created"):
                brain_session.execute_tool(cur, "create_task",
                                           {"title": "Deactivate recurring clean dishes tasks"}, {"writes": 0})
            verifier.assert_not_called()
        self.db.rollback()
        self.assertFalse(self.sql("SELECT id FROM task WHERE name LIKE '%%Deactivate recurring%%'"))

    def test_explicit_chat_task_creation_is_verified(self):
        request = "Crea una tarea para desactivar las tareas recurrentes"
        result = self.run_tool("create_task", request, title="Desactivar tareas recurrentes")
        self.assertEqual(self.sql("SELECT source FROM agent_action WHERE id = %s", result["action_id"])[0][0],
                         "brain_task")
        self.assertTrue(self.sql("SELECT id FROM task WHERE name = %s", "Desactivar tareas recurrentes"))

    def test_recurring_tasks_paginates_without_losing_matches(self):
        from agent.brain import read_tools

        self.sql("""INSERT INTO task (name) SELECT 'Page ' || n FROM generate_series(1, 11) n""")
        self.sql("""INSERT INTO task_schedule (task_id, interval_days, start_date, active)
                    SELECT id, 1, %s, TRUE FROM task WHERE name LIKE 'Page %%'""", local_today())
        cur = self.db.cursor(cursor_factory=RealDictCursor)
        first = read_tools.t_recurring_tasks(cur, query="Page")
        second = read_tools.t_recurring_tasks(cur, query="Page", offset=first["next_offset"])
        ids = [row["id"] for row in first["tasks"] + second["tasks"]]
        self.assertEqual(len(ids), 11)
        self.assertEqual(len(set(ids)), 11)
        self.assertIsNone(second["next_offset"])

    def test_stop_recurring_tasks_preserves_existing_occurrences_and_undoes(self):
        from agent.brain import read_tools

        task = self.sql("INSERT INTO task (name) VALUES ('Dishes') RETURNING id")[0][0]
        other = self.sql("INSERT INTO task (name) VALUES ('Laundry') RETURNING id")[0][0]
        today = local_today()
        self.sql("""INSERT INTO task_schedule (task_id, interval_days, start_date, active)
                    VALUES (%s, 1, %s, TRUE), (%s, 7, %s, TRUE), (%s, 30, %s, FALSE),
                           (%s, 1, %s, TRUE)""",
                 task, today, task, today, task, today, other, today)
        self.sql("""INSERT INTO task_occurrences_template (task_id, occurrence, position)
                    VALUES (%s, 'morning', 10), (%s, 'evening', 20)""", task, task)
        self.sql("""INSERT INTO task_occurrences (task_id, date, completed, occurrence)
                    VALUES (%s, %s, FALSE, 'morning'), (%s, %s, TRUE, 'evening'),
                           (%s, %s, FALSE, 'morning')""", task, today, task, today, task, today + timedelta(days=1))
        self.sql("""INSERT INTO task_log (task_id, date, weekday, position, completed)
                    VALUES (%s, %s, 0, 10, TRUE)""", task, today - timedelta(days=1))
        cur = self.db.cursor(cursor_factory=RealDictCursor)
        found = read_tools.t_recurring_tasks(cur, query="dishes")
        self.assertEqual([r["id"] for r in found["tasks"]], [task])
        self.assertEqual(len(found["tasks"][0]["schedules"]), 2)
        before_occurrences = self.sql("SELECT id, date, completed, occurrence FROM task_occurrences "
                                      "WHERE task_id = %s ORDER BY id", task)
        result = self.run_tool("stop_recurring_tasks", "Desactiva la recurrencia de Dishes, conserva lo de hoy",
                               task_ids=[task])
        self.assertEqual(result["schedules_stopped"], 2)
        self.assertEqual(self.sql("SELECT active FROM task_schedule WHERE task_id = %s ORDER BY id", task),
                         [(False,), (False,), (False,)])
        self.assertEqual(self.sql("SELECT active FROM task_schedule WHERE task_id = %s", other), [(True,)])
        self.assertEqual(self.sql("SELECT id, date, completed, occurrence FROM task_occurrences "
                                  "WHERE task_id = %s ORDER BY id", task), before_occurrences)
        self.assertTrue(self.sql("SELECT task_id FROM task_log WHERE task_id = %s", task))
        self.ok(self.c.post(f"/agent/actions/{result['action_id']}/undo"))
        self.assertEqual(self.sql("SELECT active FROM task_schedule WHERE task_id = %s ORDER BY id", task),
                         [(True,), (True,), (False,)])
        self.assertEqual(self.sql("SELECT id, date, completed, occurrence FROM task_occurrences "
                                  "WHERE task_id = %s ORDER BY id", task), before_occurrences)

    def test_stop_recurring_tasks_rejects_concurrent_changes_and_unsafe_undo(self):
        import psycopg2

        task = self.sql("INSERT INTO task (name) VALUES ('Concurrent dishes') RETURNING id")[0][0]
        self.sql("""INSERT INTO task_schedule (task_id, interval_days, start_date, active)
                    VALUES (%s, 1, %s, TRUE)""", task, local_today())
        def concurrent_edit(*args):
            conn = psycopg2.connect()
            try:
                with conn.cursor() as cur:
                    cur.execute("UPDATE task_schedule SET interval_days = 2 WHERE task_id = %s", (task,))
                conn.commit()
            finally:
                conn.close()
        cur = self.db.cursor(cursor_factory=RealDictCursor)
        with patch("agent.task_changes._verify", side_effect=concurrent_edit):
            with self.assertRaises(ToolError):
                brain_session.execute_tool(cur, "stop_recurring_tasks", {"task_ids": [task]}, {"writes": 0})
        self.db.rollback()
        self.assertEqual(self.sql("SELECT active, interval_days FROM task_schedule WHERE task_id = %s", task),
                         [(True, 2)])
        result = self.run_tool("stop_recurring_tasks", "Desactiva Concurrent dishes", task_ids=[task])
        self.sql("UPDATE task SET name = 'Changed' WHERE id = %s", task)
        self.ok(self.c.post(f"/agent/actions/{result['action_id']}/undo"), code=409)
        self.assertEqual(self.sql("SELECT active FROM task_schedule WHERE task_id = %s", task), [(False,)])

    def test_stopped_schedule_is_not_generated_by_daily_cron(self):
        stopped = self.sql("INSERT INTO task (name) VALUES ('Stop future') RETURNING id")[0][0]
        active = self.sql("INSERT INTO task (name) VALUES ('Keep future') RETURNING id")[0][0]
        future = local_today() + timedelta(days=1)
        self.sql("""INSERT INTO task_schedule (task_id, interval_days, start_date, active)
                    VALUES (%s, 1, %s, TRUE), (%s, 1, %s, TRUE)""", stopped, future, active, future)
        self.sql("""INSERT INTO task_occurrences_template (task_id, occurrence, position)
                    VALUES (%s, 'morning', 10), (%s, 'morning', 20)""", stopped, active)
        self.run_tool("stop_recurring_tasks", "Desactiva Stop future", task_ids=[stopped])
        cron = runpy.run_path(str(Path(__file__).resolve().parents[3] / "crons" / "cron_task.py"))
        with patch.dict(cron["create_daily_tasks"].__globals__, {"_local_today": lambda: future}):
            cron["create_daily_tasks"]()
        self.assertFalse(self.sql("SELECT id FROM task_occurrences WHERE task_id = %s AND date = %s",
                                  stopped, future))
        self.assertTrue(self.sql("SELECT id FROM task_occurrences WHERE task_id = %s AND date = %s",
                                 active, future))

    def test_chat_creates_after_independent_check_without_approval(self):
        tomorrow = (local_today() + timedelta(days=1)).isoformat()
        request = "Crea una cita mañana a las 11"
        self.sql("INSERT INTO agent_message (role, text) VALUES ('owner', %s)", request)
        llm = ScriptedLLM([
            {"content": None, "tool_calls": [call("create_calendar_event", title="Cita",
                                                   date=tomorrow, start="11:00")]},
            {"content": None, "tool_calls": [call("calendar_intent_decision", allowed=True,
                                                   operation="create_calendar_event",
                                                   owner_quote=request, reason="Clear request")]},
            {"content": None, "tool_calls": [call("finish", summary="Event created.")]},
        ])
        with patch.object(brain_llm, "chat", llm):
            session = brain_session.run_session(force=True)
        self.assertEqual(session["status"], "done")
        step = json.loads(self.sql("""SELECT result FROM agent_session_step WHERE session_id = %s
                                      AND tool = 'create_calendar_event'""", session["session_id"])[0][0])
        self.assertTrue(step["ok"])
        self.assertTrue(self.sql("SELECT id FROM calendar_item WHERE id = %s", step["item_id"]))
        self.assertEqual(json.loads(llm.seen[1][-1]["content"])["current_owner_messages"], [request])

    def test_clear_request_creates_directly_and_is_undoable(self):
        tomorrow = (local_today() + timedelta(days=1)).isoformat()
        request = "Crea una cita mañana a las 10"
        result = self.run_tool("create_calendar_event", request, title="Cita", date=tomorrow, start="10:00")
        self.assertTrue(self.sql("SELECT id FROM calendar_item WHERE id = %s", result["item_id"]))
        self.assertEqual(self.sql("SELECT source FROM agent_action WHERE id = %s", result["action_id"])[0][0],
                         "brain_calendar")
        self.assertEqual(self.sql("SELECT undo->'verification'->>'owner_quote' FROM agent_action WHERE id = %s",
                                  result["action_id"])[0][0], request)
        self.assertFalse(self.sql("SELECT id FROM agent_proposal WHERE kind = 'calendar_change'"))
        self.ok(self.c.post(f"/agent/actions/{result['action_id']}/undo"))
        self.assertFalse(self.sql("SELECT id FROM calendar_item WHERE id = %s", result["item_id"]))

    def test_delete_recurring_occurrence_directly_and_undo(self):
        from routers import calendar_recurrence

        future = local_today() + timedelta(days=4)
        item = self.sql("""INSERT INTO calendar_item
            (item_kind, title, duration_minutes, start_minute, start_time, end_time, featured)
            VALUES ('note', 'Appointment', 30, 0, %s::date + time '08:00', %s::date + time '08:30', FALSE)
            RETURNING id""", future, future)[0][0]
        series = self.sql("""INSERT INTO calendar_recurrence
            (title, start_date, start_minute, duration_minutes, frequency, interval_count, weekdays)
            VALUES ('Appointment', %s, 480, 30, 'daily', 1, '{}') RETURNING id""", future)[0][0]
        self.sql("""INSERT INTO calendar_recurrence_occurrence (recurrence_id, occurrence_date, item_id)
                    VALUES (%s, %s, %s)""", series, future, item)
        result = self.run_tool("delete_calendar_event", f"Borra únicamente el evento ID {item}", item_id=item)
        self.assertFalse(self.sql("SELECT id FROM calendar_item WHERE id = %s", item))
        self.assertIsNone(self.sql("""SELECT item_id FROM calendar_recurrence_occurrence
                                      WHERE recurrence_id = %s AND occurrence_date = %s""", series, future)[0][0])
        with self.db.cursor() as cur:
            calendar_recurrence.materialize_day(cur, future)
        self.db.commit()
        self.assertFalse(self.sql("SELECT id FROM calendar_item WHERE id = %s", item))
        self.ok(self.c.post(f"/agent/actions/{result['action_id']}/undo"))
        self.assertEqual(self.sql("""SELECT item_id FROM calendar_recurrence_occurrence
                                     WHERE recurrence_id = %s AND occurrence_date = %s""", series, future)[0][0], item)
        self.assertTrue(self.sql("SELECT active FROM calendar_recurrence WHERE id = %s", series)[0][0])

    def test_batch_delete_protects_history_series_and_templates_and_undoes(self):
        from agent.brain import read_tools

        future = local_today() + timedelta(days=40)
        past = future - timedelta(days=49)
        title = "BatchExample Gym"
        def item(day, hour):
            return self.sql("""INSERT INTO calendar_item
                (item_kind, title, duration_minutes, start_minute, start_time, end_time, featured)
                VALUES ('note', %s, 60, 0, %s::date + make_interval(hours => %s),
                        %s::date + make_interval(hours => %s + 1), FALSE) RETURNING id""",
                            title, day, hour, day, hour)[0][0]
        past_id, future_id, template_id, recurring_id = item(past, 9), item(future, 9), item(future, 6), item(future, 5)
        self.sql("""INSERT INTO calendar_weekly_template
            (day_of_week, start_hour, start_minute, duration_minutes, title, item_kind, active)
            VALUES (%s, 6, 0, 60, %s, 'note', FALSE)""", future.weekday(), title)
        series_id = self.sql("""INSERT INTO calendar_recurrence
            (title, start_date, start_minute, duration_minutes, frequency, interval_count, weekdays)
            VALUES (%s, %s, 300, 60, 'daily', 1, '{}') RETURNING id""", title, future)[0][0]
        self.sql("""INSERT INTO calendar_recurrence_occurrence (recurrence_id, occurrence_date, item_id)
                    VALUES (%s, %s, %s)""", series_id, future, recurring_id)
        cur = self.db.cursor(cursor_factory=RealDictCursor)
        found = read_tools.t_find_calendar_events(cur, "BatchExample")
        self.assertEqual({e["id"] for e in found["events"]}, {future_id, template_id, recurring_id})
        result = self.run_tool("delete_matching_calendar_events",
                               "Borra todos los eventos futuros BatchExample sin serie ni plantilla, incluso si su origen es desconocido",
                               query="BatchExample")
        self.assertEqual(result["events_removed"], [future_id])
        self.assertEqual(set(result["events_preserved"]), {template_id, recurring_id})
        self.assertEqual({r[0] for r in self.sql("SELECT id FROM calendar_item WHERE id = ANY(%s)",
                                                [past_id, future_id, template_id, recurring_id])},
                         {past_id, template_id, recurring_id})
        self.ok(self.c.post(f"/agent/actions/{result['action_id']}/undo"))
        self.assertTrue(self.sql("SELECT id FROM calendar_item WHERE id = %s", future_id))

    def test_batch_delete_rejects_concurrent_changes(self):
        import psycopg2

        future = local_today() + timedelta(days=60)
        item = self.sql("""INSERT INTO calendar_item (item_kind, title, start_time, duration_minutes)
                           VALUES ('note', 'BatchConcurrency', %s::date + time '08:00', 60) RETURNING id""",
                        future)[0][0]
        def concurrent_edit(*args):
            conn = psycopg2.connect()
            try:
                with conn.cursor() as cur:
                    cur.execute("UPDATE calendar_item SET title = 'Changed' WHERE id = %s", (item,))
                conn.commit()
            finally:
                conn.close()
        cur = self.db.cursor(cursor_factory=RealDictCursor)
        with patch("agent.calendar_changes._verify", side_effect=concurrent_edit):
            with self.assertRaises(ToolError):
                brain_session.execute_tool(cur, "delete_matching_calendar_events",
                                           {"query": "BatchConcurrency"}, {"writes": 0})
        self.db.rollback()
        self.assertEqual(self.sql("SELECT title FROM calendar_item WHERE id = %s", item)[0][0], "Changed")

    def test_batch_delete_slot_event_refuses_undo_after_slot_change(self):
        future = local_today() + timedelta(days=80)
        slot = self.sql("""INSERT INTO calendar_slot (start_time, end_time)
                           VALUES (%s::date + time '08:00', %s::date + time '09:00') RETURNING id""",
                        future, future)[0][0]
        item = self.sql("""INSERT INTO calendar_item
                           (calendar_slot_id, item_kind, title, start_minute, duration_minutes)
                           VALUES (%s, 'note', 'BatchSlot', 15, 30) RETURNING id""", slot)[0][0]
        result = self.run_tool("delete_matching_calendar_events",
                               "Borra los eventos futuros BatchSlot incluyendo los de origen desconocido",
                               query="BatchSlot")
        self.assertEqual(result["events_removed"], [item])
        self.sql("UPDATE calendar_slot SET start_time = start_time + interval '1 hour' WHERE id = %s", slot)
        self.ok(self.c.post(f"/agent/actions/{result['action_id']}/undo"), code=409)
        self.assertFalse(self.sql("SELECT id FROM calendar_item WHERE id = %s", item))

    def test_batch_search_paginates_and_delete_rejects_large_selection(self):
        from agent.brain import read_tools

        self.sql("""INSERT INTO calendar_item (item_kind, title, start_time, duration_minutes)
                    SELECT 'note', 'BatchLimit', NOW() + interval '90 days', 60 FROM generate_series(1, 501)""")
        cur = self.db.cursor(cursor_factory=RealDictCursor)
        first = read_tools.t_find_calendar_events(cur, "BatchLimit")
        second = read_tools.t_find_calendar_events(cur, "BatchLimit", offset=first["next_offset"])
        self.assertGreater(len(first["events"]), 0)
        self.assertLessEqual(len(json.dumps(first, ensure_ascii=False)), 6000)
        self.assertGreater(len(second["events"]), 0)
        self.assertTrue(set(e["id"] for e in first["events"]).isdisjoint(e["id"] for e in second["events"]))
        with self.assertRaises(ToolError):
            self.run_tool("delete_matching_calendar_events", "Borra los eventos futuros BatchLimit",
                          query="BatchLimit")
        self.assertEqual(self.sql("SELECT COUNT(*) FROM calendar_item WHERE title = 'BatchLimit'")[0][0], 501)
        self.sql("""INSERT INTO calendar_item (item_kind, title, start_time, duration_minutes)
                    SELECT 'note', 'BatchLong' || repeat(chr(9), 200),
                           NOW() + interval '90 days', 60 FROM generate_series(1, 50)""")
        long_page = read_tools.t_find_calendar_events(cur, "BatchLong")
        self.assertTrue(long_page["events"][0]["title_truncated"])
        self.assertIsNotNone(long_page["next_offset"])
        self.assertLessEqual(len(json.dumps(long_page, ensure_ascii=False)), 6000)

    def test_stop_weekly_templates_keeps_past_manual_exclusions_and_new_series(self):
        future = local_today() + timedelta(days=7)
        past = future - timedelta(days=14)
        template = self.sql("""INSERT INTO calendar_weekly_template
            (day_of_week, start_hour, start_minute, duration_minutes, title, item_kind)
            VALUES (%s, 5, 30, 30, 'Breakfast', 'note') RETURNING id""", future.weekday())[0][0]
        def item(day):
            return self.sql("""INSERT INTO calendar_item
                (item_kind, title, duration_minutes, start_minute, start_time, end_time, featured)
                VALUES ('note', 'Breakfast', 30, 30, %s::date + time '05:30', %s::date + time '06:00', FALSE)
                RETURNING id""", day, day)[0][0]
        past_id, future_id, manual_id, recurring_id = item(past), item(future), item(future), item(future)
        series_id = self.sql("""INSERT INTO calendar_recurrence
            (title, start_date, start_minute, duration_minutes, frequency, interval_count, weekdays)
            VALUES ('Breakfast', %s, 330, 30, 'daily', 1, '{}') RETURNING id""", future)[0][0]
        self.sql("""INSERT INTO calendar_recurrence_occurrence (recurrence_id, occurrence_date, item_id)
                    VALUES (%s, %s, %s)""", series_id, future, recurring_id)
        result = self.run_tool("stop_weekly_templates",
                               f"Elimina todos los desayunos futuros, también los manuales, salvo el ID {manual_id}",
                               template_ids=[template], exclude_item_ids=[manual_id])
        self.assertEqual(result["events_removed"], [future_id])
        self.assertEqual(self.sql("SELECT active FROM calendar_weekly_template WHERE id = %s", template)[0][0], False)
        self.assertEqual({row[0] for row in self.sql("SELECT id FROM calendar_item WHERE id = ANY(%s)",
                                                     [past_id, future_id, manual_id, recurring_id])},
                         {past_id, manual_id, recurring_id})
        cron = runpy.run_path(str(Path(__file__).resolve().parents[3] / "crons" / "cron_calendar.py"))
        with self.db.cursor() as cur:
            cron["_apply_template_for_day"](cur, future + timedelta(days=7))
        self.db.commit()
        self.assertFalse(self.sql("""SELECT id FROM calendar_item WHERE title = 'Breakfast'
                                     AND start_time::date = %s""", future + timedelta(days=7)))
        self.ok(self.c.post(f"/agent/actions/{result['action_id']}/undo"))
        self.assertEqual(self.sql("SELECT active FROM calendar_weekly_template WHERE id = %s", template)[0][0], True)
        self.assertTrue(self.sql("SELECT id FROM calendar_item WHERE id = %s", future_id))

    def test_replace_templates_is_atomic_and_undoes_both_halves(self):
        today = local_today()
        future, past = today + timedelta(days=7), today - timedelta(days=7)
        templates = [row[0] for row in self.sql("""INSERT INTO calendar_weekly_template
            (day_of_week, start_hour, start_minute, duration_minutes, title, item_kind)
            SELECT d, 18, 0, 60, 'Replacement dinner', 'note' FROM generate_series(0, 6) d RETURNING id""")]
        def item(day):
            return self.sql("""INSERT INTO calendar_item
                (item_kind, title, duration_minutes, start_minute, start_time, end_time, featured)
                VALUES ('note', 'Replacement dinner', 60, 0, %s::date + time '18:00',
                        %s::date + time '19:00', FALSE) RETURNING id""", day, day)[0][0]
        past_id, future_id = item(past), item(future)
        request = "Sustituye Dinner, incluidos los eventos coincidentes aunque puedan ser manuales"
        with patch.object(calendar_changes, "local_now", return_value=datetime.combine(today, time(12))):
            result = self.run_tool("replace_weekly_templates", request, template_ids=templates,
                                   title="Replacement dinner", start_date=today.isoformat(), start="21:00",
                                   duration_minutes=60, frequency="daily", repeat_forever=True)
        self.assertEqual(result["events_removed"], [future_id])
        self.assertEqual(self.sql("SELECT COUNT(*) FROM calendar_weekly_template WHERE id = ANY(%s) AND active",
                                  templates), [(0,)])
        self.assertTrue(self.sql("SELECT id FROM calendar_item WHERE id = %s", past_id))
        self.assertFalse(self.sql("SELECT id FROM calendar_item WHERE id = %s", future_id))
        self.assertTrue(self.sql("SELECT id FROM calendar_recurrence WHERE id = %s", result["recurrence_id"]))
        self.assertEqual(self.sql("SELECT kind FROM agent_action WHERE id = %s", result["action_id"]),
                         [("replace_weekly_templates",)])
        occurrence = self.sql("""SELECT item_id FROM calendar_recurrence_occurrence
                                 WHERE recurrence_id = %s ORDER BY occurrence_date LIMIT 1""",
                              result["recurrence_id"])[0][0]
        self.sql("UPDATE calendar_item SET title = 'Edited' WHERE id = %s", occurrence)
        self.ok(self.c.post(f"/agent/actions/{result['action_id']}/undo"), code=409)
        self.assertEqual(self.sql("SELECT COUNT(*) FROM calendar_weekly_template WHERE id = ANY(%s) AND active",
                                  templates), [(0,)])
        self.assertFalse(self.sql("SELECT id FROM calendar_item WHERE id = %s", future_id))
        self.sql("UPDATE calendar_item SET title = '🤖 Replacement dinner' WHERE id = %s", occurrence)
        self.ok(self.c.post(f"/agent/actions/{result['action_id']}/undo"))
        self.assertEqual(self.sql("SELECT COUNT(*) FROM calendar_weekly_template WHERE id = ANY(%s) AND active",
                                  templates), [(7,)])
        self.assertTrue(self.sql("SELECT id FROM calendar_item WHERE id = %s", future_id))
        self.assertFalse(self.sql("SELECT id FROM calendar_recurrence WHERE id = %s", result["recurrence_id"]))

    def test_replacement_refusal_leaves_both_templates_and_series_unchanged(self):
        today = local_today()
        template = self.sql("""INSERT INTO calendar_weekly_template
            (day_of_week, start_hour, start_minute, duration_minutes, title, item_kind)
            VALUES (%s, 18, 0, 60, 'Refused dinner', 'note') RETURNING id""", today.weekday())[0][0]
        def refuse(messages, tools, **kwargs):
            payload = json.loads(messages[-1]["content"])
            self.assertEqual(payload["operation"], "replace_weekly_templates")
            self.assertEqual(payload["calendar_data"]["templates"][0]["id"], template)
            return {"tool_calls": [{"name": "calendar_intent_decision", "arguments": json.dumps(
                {"allowed": False, "operation": "replace_weekly_templates", "owner_quote": "sí",
                 "reason": "manual events not authorized"})}]}
        cur = self.db.cursor(cursor_factory=RealDictCursor)
        with patch.object(calendar_changes, "local_now", return_value=datetime.combine(today, time(12))), \
             patch.dict(ctx, {"trigger": "chat", "owner_messages": ["sí"]}, clear=True), \
             patch.object(brain_llm, "complete", side_effect=refuse):
            with self.assertRaises(ToolError):
                brain_session.execute_tool(cur, "replace_weekly_templates",
                    {"template_ids": [template], "title": "Refused dinner", "start_date": today.isoformat(),
                     "start": "21:00", "duration_minutes": 60, "frequency": "daily", "repeat_forever": True},
                    {"writes": 0})
        self.db.rollback()
        self.assertEqual(self.sql("SELECT active FROM calendar_weekly_template WHERE id = %s", template), [(True,)])
        self.assertFalse(self.sql("SELECT id FROM calendar_recurrence WHERE title = '🤖 Refused dinner'"))

    def test_replacement_aborts_if_templates_change_during_verification(self):
        import psycopg2

        today = local_today()
        template = self.sql("""INSERT INTO calendar_weekly_template
            (day_of_week, start_hour, start_minute, duration_minutes, title, item_kind)
            VALUES (%s, 18, 0, 60, 'Concurrent dinner', 'note') RETURNING id""", today.weekday())[0][0]
        def verify(*args, **kwargs):
            conn = psycopg2.connect()
            try:
                with conn.cursor() as cur:
                    cur.execute("UPDATE calendar_weekly_template SET title = 'Changed dinner' WHERE id = %s",
                                (template,))
                conn.commit()
            finally:
                conn.close()
            return {"reason": "authorized"}
        cur = self.db.cursor(cursor_factory=RealDictCursor)
        with patch.object(calendar_changes, "local_now", return_value=datetime.combine(today, time(12))), \
             patch.object(calendar_changes, "_verify", side_effect=verify):
            with self.assertRaisesRegex(ToolError, "changed"):
                brain_session.execute_tool(cur, "replace_weekly_templates",
                    {"template_ids": [template], "title": "Concurrent dinner", "start_date": today.isoformat(),
                     "start": "21:00", "duration_minutes": 60, "frequency": "daily", "repeat_forever": True},
                    {"writes": 0})
        self.db.rollback()
        self.assertEqual(self.sql("SELECT active, title FROM calendar_weekly_template WHERE id = %s", template),
                         [(True, "Changed dinner")])
        self.assertFalse(self.sql("SELECT id FROM calendar_recurrence WHERE title = '🤖 Concurrent dinner'"))

    def test_replacement_rolls_back_if_actual_creation_fails(self):
        from agent.brain import write_tools

        today = local_today()
        template = self.sql("""INSERT INTO calendar_weekly_template
            (day_of_week, start_hour, start_minute, duration_minutes, title, item_kind)
            VALUES (%s, 18, 0, 60, 'Failed dinner', 'note') RETURNING id""", today.weekday())[0][0]
        create = write_tools._apply_create_recurring_event
        calls = 0
        def fail_second(*args, **kwargs):
            nonlocal calls
            calls += 1
            if calls == 2:
                raise ToolError("creation failed")
            return create(*args, **kwargs)
        with patch.object(calendar_changes, "local_now", return_value=datetime.combine(today, time(12))), \
             patch.object(write_tools, "_apply_create_recurring_event", side_effect=fail_second):
            with self.assertRaisesRegex(ToolError, "creation failed"):
                self.run_tool("replace_weekly_templates", "Replace dinner including possible manual matches",
                              template_ids=[template], title="Failed dinner", start_date=today.isoformat(),
                              start="21:00", duration_minutes=60, frequency="daily", repeat_forever=True)
        self.assertEqual(self.sql("SELECT active FROM calendar_weekly_template WHERE id = %s", template), [(True,)])
        self.assertFalse(self.sql("SELECT id FROM calendar_recurrence WHERE title = '🤖 Failed dinner'"))
        self.assertFalse(self.sql("SELECT id FROM agent_action WHERE undo::text LIKE %s", "%Failed dinner%"))

    def test_changed_event_aborts_stop(self):
        import psycopg2

        future = local_today() + timedelta(days=8)
        template = self.sql("""INSERT INTO calendar_weekly_template
            (day_of_week, start_hour, start_minute, duration_minutes, title, item_kind)
            VALUES (%s, 6, 30, 30, 'Lunch', 'note') RETURNING id""", future.weekday())[0][0]
        item = self.sql("""INSERT INTO calendar_item
            (item_kind, title, duration_minutes, start_minute, start_time, end_time, featured)
            VALUES ('note', 'Lunch', 30, 30, %s::date + time '06:30', %s::date + time '07:00', FALSE)
            RETURNING id""", future, future)[0][0]
        def concurrent_edit(*args):
            conn = psycopg2.connect()
            try:
                with conn.cursor() as cur:
                    cur.execute("UPDATE calendar_item SET title = 'Edited' WHERE id = %s", (item,))
                conn.commit()
            finally:
                conn.close()
        cur = self.db.cursor(cursor_factory=RealDictCursor)
        with patch("agent.calendar_changes._verify", side_effect=concurrent_edit):
            with self.assertRaises(ToolError):
                brain_session.execute_tool(cur, "stop_weekly_templates", {"template_ids": [template]}, {"writes": 0})
        self.db.rollback()
        self.assertEqual(self.sql("SELECT active FROM calendar_weekly_template WHERE id = %s", template)[0][0], True)
        self.assertEqual(self.sql("SELECT title FROM calendar_item WHERE id = %s", item)[0][0], "Edited")

    def test_z_old_undos_do_not_pause_checked_actions_but_new_undos_do(self):
        for _ in range(3):
            self.sql("""INSERT INTO agent_action (kind, finding_kind, summary, source, status, undone_at)
                        VALUES ('create_calendar_event', 'create_calendar_event', 'old', 'brain', 'undone', NOW())""")
        cur = self.db.cursor(cursor_factory=RealDictCursor)
        self.assertNotIn("create_calendar_event", agent_actions.paused_kinds(cur))
        self.db.commit()
        for _ in range(3):
            self.sql("""INSERT INTO agent_action (kind, finding_kind, summary, source, status, undone_at)
                        VALUES ('create_calendar_event', 'create_calendar_event', 'checked',
                                'brain_calendar', 'undone', NOW())""")
        self.assertIn("create_calendar_event", agent_actions.paused_kinds(cur))
        self.db.commit()


@unittest.skipUnless(os.getenv("TEST_DATABASE_URL"), "set TEST_DATABASE_URL to run against Postgres")
class AgentBrainTests(AgentDBTestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls._calendar_check = patch("agent.calendar_changes._verify", return_value={"reason": "test"})
        cls._calendar_check.start()

    @classmethod
    def tearDownClass(cls):
        cls._calendar_check.stop()
        super().tearDownClass()

    def test_session(self):
        c = self.c
        cid = self.ok(c.post("/knowledge/concepts/new", json={"name": "Probabilidad"}))["id"]
        todo = self.ok(c.post("/knowledge/block/new", json={"concept_id": cid, "block_type": "definition",
                       "content": "# Bayes\nRelaciona probabilidades condicionadas.\nTODO: ejemplo médico"}))["id"]
        busy = self.ok(c.post("/knowledge/block/new", json={"concept_id": cid, "block_type": "definition",
                       "content": "# Borrador\nEstoy escribiendo esto ahora mismo, no tocar todavía."}))["id"]
        self.sql("UPDATE knowledge_block_revision SET created_at = NOW() - INTERVAL '2 days' WHERE block_id = %s", todo)
        agent_rules.run_cycle(plan_actions=False)
        self.assertEqual(self.sql("SELECT COUNT(*) FROM agent_task")[0][0], 0)  # brain mode: no rule planning

        tomorrow = (local_today() + timedelta(days=1)).isoformat()
        llm = ScriptedLLM([
            {"content": "Let me look around.", "tool_calls": [call("list_issues"), call("read_block", block_id=todo)]},
            {"content": None, "tool_calls": [
                call("request_writing", kind="complete", block_id=todo,
                     instructions="Añade un ejemplo médico con falsos positivos y la fórmula."),
                call("create_reminder", text="Repasa Bayes antes del examen", concept_id=cid),
                call("create_calendar_event", title="Repaso Bayes", date=tomorrow, start="10:00", duration_minutes=45),
                call("create_task", title="Hacer 5 ejercicios de Bayes", date=tomorrow, part_of_day="morning"),
                call("remember", text="Rodrigo prepara un examen de probabilidad."),
            ]},
            {"content": None, "tool_calls": [
                call("create_calendar_event", title="Otro", date=tomorrow, start="10:30"),
                call("patch_block", block_id=busy, find="ahora", replace="luego", reason="x"),
                call("read_concept", concept_id=999999),
                {"id": "bad", "name": "search_notes", "arguments": "{not json"},
                call("drop_database"),
            ]},
            {"content": None, "tool_calls": [call("finish", summary="Queued a completion and planned a review of Bayes.")]},
        ])
        with patch.object(brain_llm, "chat", llm):
            res = brain_session.run_session()
        self.assertEqual(res["status"], "done", res)
        self.assertEqual(res["writes"], 5)
        self.assertEqual(res["summary"], "Queued a completion and planned a review of Bayes.")
        first = llm.seen[0]
        self.assertIn("autonomous assistant", first[0]["content"])
        report = json.loads(first[1]["content"].split("\n", 1)[1])
        self.assertEqual(report["issues_by_kind"].get("block_todo"), 1)
        # The model sees tool results (including errors) and the session log keeps them.
        errors = {r[0]: r[1] for r in self.sql("""SELECT tool, result FROM agent_session_step
                                                   WHERE session_id = %s AND result LIKE '{"error"%%'""",
                                                res["session_id"])}
        overlap = json.loads(self.sql("""SELECT result FROM agent_session_step WHERE session_id = %s
                                      AND tool = 'create_calendar_event' ORDER BY n DESC LIMIT 1""",
                                     res["session_id"])[0][0])
        self.assertEqual(overlap["conflicts"][0]["title"], "🤖 Repaso Bayes")
        self.assertIn("24h", errors["patch_block"])
        self.assertIn("not found", errors["read_concept"])
        self.assertIn("not valid JSON", errors["search_notes"])
        self.assertIn("unknown tool", errors["drop_database"])

        # Side effects.
        self.assertEqual(self.sql("SELECT title FROM calendar_item")[0][0], "🤖 Repaso Bayes")
        self.assertEqual(self.sql("SELECT occurrence FROM task_occurrences")[0][0], "morning")
        self.assertEqual(self.sql("SELECT text FROM agent_memory")[0][0], "Rodrigo prepara un examen de probabilidad.")
        brief = self.ok(c.get("/agent/overview"))
        self.assertEqual(brief["last_session"]["summary"], "Queued a completion and planned a review of Bayes.")
        self.assertIn("Repasa Bayes antes del examen", [r["text"] for r in brief["reminders"]])

        # The Mac gets the brain's instructions; its result is a proposal for the owner.
        task = self.ok(c.post("/agent/worker/claim", json={"worker_id": "mac"}))["task"]
        self.assertIn("ejemplo médico con falsos positivos", task["prompt"])
        out = {"action": "edit", "confidence": 0.9, "summary": "Added medical example",
               "content": "# Bayes\nRelaciona probabilidades condicionadas.\n$$P(E|+) = \\frac{P(+|E)P(E)}{P(+)}$$\n"
                          "Ejemplo: test con 1% de prevalencia y 5% de falsos positivos."}
        self.assertTrue(self.ok(c.post(f"/agent/worker/tasks/{task['id']}/result", json={"output": out}))["proposed"])
        self.assertIn("TODO: ejemplo médico", self.sql("SELECT content FROM knowledge_blocks WHERE id = %s", todo)[0][0])

        # Undo of brain actions.
        acts = {r[0]: r[1] for r in self.sql("SELECT kind, id FROM agent_action WHERE source = 'brain'")}
        for action_id, in self.sql("SELECT id FROM agent_action WHERE kind = 'create_calendar_event'"):
            self.ok(c.post(f"/agent/actions/{action_id}/undo"))
        self.ok(c.post(f"/agent/actions/{acts['create_task']}/undo"))
        self.assertEqual(self.sql("SELECT COUNT(*) FROM calendar_item")[0][0], 0)
        self.assertEqual(self.sql("SELECT COUNT(*) FROM task")[0][0], 0)

        # Nothing changed since the last session -> no LLM call.
        self.sql("UPDATE agent_session SET fingerprint = NULL")
        with patch.object(brain_llm, "chat", ScriptedLLM([])) as quiet:
            brain_session.run_session()
        cur = self.db.cursor(cursor_factory=RealDictCursor)
        fp = brain_session.state_fingerprint(cur)
        self.db.commit()
        self.sql("UPDATE agent_session SET fingerprint = %s WHERE id = (SELECT MAX(id) FROM agent_session)", fp)
        with patch.object(brain_llm, "chat", ScriptedLLM([])) as quiet:
            self.assertEqual(brain_session.run_session()["status"], "skipped")
            self.assertEqual(quiet.seen, [])

        # Actions the owner keeps undoing get paused for the model.
        for _ in range(2):
            self.sql("""INSERT INTO agent_action (kind, finding_kind, summary, status, undone_at, source)
                        VALUES ('create_task', 'create_task', 'x', 'undone', NOW(), 'brain')""")
        llm = ScriptedLLM([{"content": None, "tool_calls": [call("create_task", title="Otra tarea")]},
                           {"content": None, "tool_calls": [call("finish", summary="ok")]}])
        with patch.object(brain_llm, "chat", llm):
            res = brain_session.run_session(force=True)
        step = self.sql("SELECT result FROM agent_session_step WHERE session_id = %s AND tool = 'create_task'",
                        res["session_id"])[0][0]
        self.assertIn("paused", step)

    def test_guidelines_and_tool_toggles(self):
        c = self.c
        st = self.ok(c.get("/agent/settings"))
        self.assertFalse(st["custom"])
        self.assertEqual(st["guidelines"], brain_prompt.DEFAULT_GUIDELINES)
        self.assertIn("create_calendar_event", [t["name"] for t in st["tools"]])
        # Every action the owner can toggle has a human label and belongs to a category.
        self.assertTrue(all(t["label"] != t["name"] and t["category"] in ("read", "propose", "act", "communicate")
                            for t in st["tools"]))

        custom = "Misión: prepárame el examen de Estadística del día 20. Nada de tareas nuevas."
        st = self.ok(c.put("/agent/settings", json={"guidelines": custom,
                                                     "disabled_tools": ["create_task", "create_calendar_event"]}))
        self.assertTrue(st["custom"])
        self.assertEqual(len(st["history"]), 1)
        self.assertTrue(st["history"][0]["is_default"])
        self.ok(c.put("/agent/settings", json={"guidelines": "   "}), 400)  # empty after trimming (domain rule)
        self.ok(c.put("/agent/settings", json={"disabled_tools": ["rm_rf"]}), 400)

        llm = ScriptedLLM([{"content": None, "tool_calls": [call("create_task", title="x")]},
                           {"content": None, "tool_calls": [call("finish", summary="ok")]}])
        seen_tools = []
        def spy(messages, tools):
            seen_tools.append([t["function"]["name"] for t in tools])
            return llm(messages, tools)
        with patch.object(brain_llm, "chat", spy):
            res = brain_session.run_session(force=True)
        system = llm.seen[0][0]["content"]
        self.assertIn(custom, system)
        self.assertIn("OPERATING RULES", system)  # fixed frame can't be edited away
        self.assertNotIn("create_task", seen_tools[0])
        self.assertIn("finish", seen_tools[0])
        step = self.sql("SELECT result FROM agent_session_step WHERE session_id = %s AND tool = 'create_task'",
                        res["session_id"])[0][0]
        self.assertIn("disabled by the owner", step)
        sessions = self.ok(c.get("/agent/sessions?limit=1"))
        detail = self.ok(c.get(f"/agent/sessions/{sessions[0]['id']}"))
        self.assertEqual(detail["steps_log"][0]["tool"], "create_task")

        # Restore the previous (default) version from history, then custom again via history.
        st = self.ok(c.post(f"/agent/settings/restore/{st['history'][0]['id']}"))
        self.assertFalse(st["custom"])
        self.assertTrue(any(h["preview"].startswith("Misión") for h in st["history"]))
        st = self.ok(c.put("/agent/settings", json={"reset": True, "disabled_tools": []}))
        self.assertFalse(st["custom"])
        self.assertEqual(st["disabled_tools"], [])

    def test_reacts_to_activity_after_idle_delay(self):
        from datetime import datetime, timezone
        c = self.c
        self.sql("UPDATE agent_event SET session_id = 0 WHERE session_id IS NULL")
        cid = self.ok(c.post("/knowledge/concepts/new", json={"name": "Reactivo"}))["id"]
        bid = self.ok(c.post("/knowledge/block/new", json={"concept_id": cid, "block_type": "definition",
                                                            "content": "# Markov\nCadenas sin memoria."}))["id"]
        self.ok(c.put(f"/knowledge/block/{bid}", json={"content": "# Markov\nCadenas sin memoria. TODO ejemplo"}))
        kinds = [r[0] for r in self.sql("SELECT kind FROM agent_event WHERE session_id IS NULL ORDER BY id")]
        self.assertEqual(kinds, ["concept_created", "block_saved", "block_saved"])

        llm = ScriptedLLM([{"content": None, "tool_calls": [call("finish", summary="Saw the Markov edit.")]}])
        with patch.object(brain_llm, "chat", llm):
            now = datetime.now(timezone.utc)
            self.assertIsNone(brain_session.maybe_react(now))  # still inside the idle delay
            res = brain_session.maybe_react(now + agent_config.REACTION_DELAY + timedelta(seconds=1))
        self.assertEqual(res["status"], "done")
        wake = llm.seen[0][2]["content"]
        self.assertIn("WAKE-UP REASON: events", wake)
        self.assertIn('"blocks_edited": [{"block_id": %d' % bid, wake)
        self.assertEqual(self.sql("SELECT COUNT(*) FROM agent_event WHERE session_id IS NULL")[0][0], 0)

        # New activity right away: the gap between reactive sessions is respected.
        self.ok(c.put(f"/knowledge/block/{bid}", json={"content": "# Markov\nCadenas sin memoria. Ejemplo: el tiempo."}))
        with patch.object(brain_llm, "chat", ScriptedLLM([])) as again:
            later = datetime.now(timezone.utc) + agent_config.REACTION_DELAY + timedelta(seconds=1)
            self.assertIsNone(brain_session.maybe_react(later))
            self.assertEqual(again.seen, [])

    @patch.dict(os.environ, {"OPENAI_API_KEY": "sk-test"})
    def test_chat(self):
        c = self.c
        llm = ScriptedLLM([
            {"content": None, "tool_calls": [call("reply", text="¡Hola! Te preparo un plan para Bayes.")]},
            {"content": None, "tool_calls": [call("create_reminder", text="Plan Bayes: 20 min hoy"),
                                             call("reply", text="Hecho: te he dejado un recordatorio.")]},
            {"content": None, "tool_calls": [call("finish", summary="Answered the owner and planned Bayes.")]},
        ])
        self.sql("DELETE FROM agent_reminder")
        with patch.object(brain_llm, "chat", llm):
            sent = self.ok(c.post("/agent/chat", json={"text": "Ayúdame a preparar Bayes"}))
        wake = llm.seen[0][2]["content"]
        self.assertIn("WAKE-UP REASON: chat", wake)
        self.assertIn("Ayúdame a preparar Bayes", wake)
        hist = self.ok(c.get("/agent/chat", params={"after_id": sent["id"] - 1}))
        self.assertEqual([m["role"] for m in hist["messages"]], ["owner", "agent", "agent"])
        self.assertEqual(hist["messages"][0]["status"], "answered")
        self.assertFalse(hist["thinking"])
        self.assertEqual(self.ok(c.get("/agent/overview"))["last_message"]["text"], "Hecho: te he dejado un recordatorio.")
        self.ok(c.post("/agent/chat", json={"text": "  "}), 422)

        # If the model never replies, the owner still gets an answer.
        with patch.object(brain_llm, "chat", ScriptedLLM([{"content": None, "tool_calls": [
                call("finish", summary="Nothing to do right now.")]}])):
            sent = self.ok(c.post("/agent/chat", json={"text": "¿Qué tal todo?"}))
        last = self.ok(c.get("/agent/chat", params={"after_id": sent["id"]}))["messages"]
        self.assertEqual(last[-1]["text"], "Nothing to do right now.")

        # Outside a chat, at most one unsolicited message per session.
        with patch.object(brain_llm, "chat", ScriptedLLM([{"content": None, "tool_calls": [
                call("reply", text="Aviso 1"), call("reply", text="Aviso 2"), call("finish", summary="x")]}])):
            res = brain_session.run_session(force=True)
        steps = self.sql("SELECT result FROM agent_session_step WHERE session_id = %s AND tool = 'reply' ORDER BY n",
                         res["session_id"])
        self.assertIn("only one unsolicited", steps[1][0])

    def test_open_reminder_limit(self):
        calls = [call("create_reminder", text=f"Recordatorio {i}") for i in range(8)]
        self.sql("DELETE FROM agent_reminder")
        self.addCleanup(self.sql, "DELETE FROM agent_reminder")
        llm = ScriptedLLM([{"content": None, "tool_calls": calls}, {"content": None, "tool_calls": [call("finish", summary="x")]}])
        with patch.object(brain_llm, "chat", llm):
            res = brain_session.run_session(force=True)
        self.assertLessEqual(res["writes"], agent_config.MAX_OPEN_REMINDERS)
        self.assertEqual(self.sql("SELECT COUNT(*) FROM agent_reminder WHERE status = 'open'")[0][0],
                         agent_config.MAX_OPEN_REMINDERS)


if __name__ == "__main__":
    unittest.main()


@unittest.skipUnless(os.getenv("TEST_DATABASE_URL"), "set TEST_DATABASE_URL to run against Postgres")
class AgentBrainModulesTests(AgentDBTestCase):
    """Notes are only proposed; the other modules are readable; the watch can chat."""

    def test_proposals_and_modules(self):
        c = self.c
        self.sql("""DROP TABLE IF EXISTS lib_tag, lib_highlight, lib_note, lib_item, mental_log, water_day CASCADE;
            CREATE TABLE lib_item (id SERIAL PRIMARY KEY, type TEXT, title TEXT, year INT, status TEXT,
                authors JSONB DEFAULT '[]', primary_url TEXT, summary TEXT, start_date DATE, due_date DATE,
                added_at TIMESTAMP DEFAULT NOW(), updated_at TIMESTAMP DEFAULT NOW());
            CREATE TABLE lib_note (id SERIAL PRIMARY KEY, item_id INT, body_md TEXT, created_at TIMESTAMP DEFAULT NOW(),
                updated_at TIMESTAMP DEFAULT NOW());
            CREATE TABLE lib_highlight (id SERIAL PRIMARY KEY, item_id INT, locator TEXT, quote TEXT, comment TEXT,
                created_at TIMESTAMP DEFAULT NOW());
            CREATE TABLE lib_tag (item_id INT, tag TEXT);
            CREATE TABLE mental_log (id SERIAL PRIMARY KEY, date DATE, sleep_hours NUMERIC(3,1), stress INT,
                journal_note TEXT, created_at TIMESTAMPTZ DEFAULT NOW());
            CREATE TABLE water_day (date DATE PRIMARY KEY, water INT);
            INSERT INTO lib_item (type, title, status, summary) VALUES ('paper', 'Attention Is All You Need', 'done',
                'Transformer architecture based only on attention.');
            INSERT INTO lib_note (item_id, body_md) VALUES (1, 'Self-attention: Q, K, V.');
            INSERT INTO lib_highlight (item_id, quote) VALUES (1, 'Attention weights are softmax(QK^T/sqrt(d))');
            INSERT INTO mental_log (date, sleep_hours, stress) VALUES (CURRENT_DATE, 5.5, 4);
            INSERT INTO projects (name) VALUES ('Tesis');""")
        project = self.sql("SELECT MAX(id) FROM projects")[0][0]
        root = self.ok(c.post("/knowledge/concepts/new", json={"name": "ML"}))["id"]
        other = self.ok(c.post("/knowledge/concepts/new", json={"name": "Transformers"}))["id"]
        block = self.ok(c.post("/knowledge/block/new", json={"concept_id": other, "block_type": "definition",
                        "content": "# Transformers\nUsan atencion para todo."}))["id"]
        self.sql("UPDATE knowledge_block_revision SET created_at = NOW() - INTERVAL '2 days'")
        llm = ScriptedLLM([
            {"content": None, "tool_calls": [
                call("library", query="attention"), call("read_library_item", item_id=1), call("health"),
                call("careers"), call("math_stats"), call("projects"), call("news"),
                call("search_sources", query="attention")]},
            {"content": None, "tool_calls": [
                call("patch_block", block_id=block, find="atencion", replace="atención (self-attention)", reason="acento"),
                call("move_concept", concept_id=other, new_parent_id=root, reason="Transformers es parte de ML"),
                call("link_concept_project", concept_id=other, project_id=project)]},
            {"content": None, "tool_calls": [call("finish", summary="Proposed two changes.")]},
        ])
        with patch.object(brain_llm, "chat", llm):
            res = brain_session.run_session(force=True)
        self.assertEqual(res["status"], "done", res)
        results = {r[0]: json.loads(r[1]) for r in self.sql(
            "SELECT tool, result FROM agent_session_step WHERE session_id = %s", res["session_id"])}
        self.assertEqual(results["library"][0]["title"], "Attention Is All You Need")
        self.assertIn("Q, K, V", results["read_library_item"]["notes"][0])
        self.assertEqual(results["health"]["sleep_stress_journal"][0]["stress"], 4)
        # Modules whose tables don't exist here degrade gracefully, without breaking the session.
        self.assertIn("unavailable", results["careers"]["applications"][0])
        self.assertIn("error", results["search_sources"])
        self.assertTrue(results["patch_block"]["ok"])

        # Nothing of the owner's notes/tree changed: they are proposals.
        self.assertIn("Usan atencion para todo.", self.sql("SELECT content FROM knowledge_blocks WHERE id = %s", block)[0][0])
        self.assertIsNone(self.sql("SELECT parent_concept_id FROM knowledge_concepts WHERE id = %s", other)[0][0])
        self.assertEqual(self.sql("SELECT COUNT(*) FROM knowledge_concept_projects WHERE concept_id = %s", other)[0][0], 1)
        props = {p["kind"]: p for p in self.ok(c.get("/agent/proposals"))}
        self.assertEqual(props["concept_move"]["new_parent"], "ML")
        self.ok(c.post(f"/agent/proposals/{props['concept_move']['id']}/accept"))
        self.assertEqual(self.sql("SELECT parent_concept_id FROM knowledge_concepts WHERE id = %s", other)[0][0], root)
        r = self.ok(c.post(f"/agent/proposals/{props['block_edit']['id']}/accept"))
        self.assertIn("self-attention", self.sql("SELECT content FROM knowledge_blocks WHERE id = %s", block)[0][0])
        self.ok(c.post(f"/agent/actions/{r['action_id']}/undo"))
        self.assertIn("Usan atencion para todo.", self.sql("SELECT content FROM knowledge_blocks WHERE id = %s", block)[0][0])

        # Rejections are shown to the model and pause the tool after 3.
        for _ in range(3):
            self.sql("""INSERT INTO agent_proposal (kind, tool, summary, status, resolved_at)
                        VALUES ('block_edit', 'patch_block', 'x', 'rejected', NOW())""")
        # Rejected writing the brain asked for pauses request_writing (and the finding kind).
        for _ in range(3):
            self.sql("""WITH f AS (INSERT INTO agent_finding (kind, subject_type, subject_id, fingerprint, data)
                                   VALUES ('weak_block', 'block', %s, md5(random()::text), '{"requested_by": "brain"}')
                                   RETURNING id)
                        INSERT INTO agent_proposal (kind, tool, finding_id, summary, status, resolved_at)
                        SELECT 'block_edit', 'rewrite', id, 'x', 'rejected', NOW() FROM f""", block)
        cur = self.db.cursor(cursor_factory=RealDictCursor)
        self.assertTrue({"patch_block", "request_writing", "weak_block"} <= agent_actions.paused_kinds(cur))
        self.assertEqual(len(brain_session.situation(cur)["proposals_rejected_last_30d"]), 6)
        self.db.commit()

    @patch.dict(os.environ, {"OPENAI_API_KEY": "sk-test"})
    def test_watch_chat(self):
        c = self.c
        self.assertEqual(self.ok(c.get("/agent/watch/reply"))["status"], "none")
        llm = ScriptedLLM([
            {"content": None, "tool_calls": [call("reply", text="Repasa «Bayes» 10 min — luego \"gym\".")]},
            {"content": None, "tool_calls": [call("finish", summary="Answered from the watch.")]},
        ])
        with patch.object(brain_llm, "chat", llm):
            sent = self.ok(c.post("/agent/chat", json={"text": "What should I do now?", "channel": "watch"}))
        self.assertIn("[from his watch", llm.seen[0][2]["content"])
        reply = self.ok(c.get("/agent/watch/reply"))
        self.assertEqual(reply["status"], "done")
        self.assertEqual(reply["text"], "Repasa 'Bayes' 10 min - luego gym.")
        self.assertIn("«Bayes»", self.ok(c.get("/agent/watch/reply", params={"after_id": sent["id"], "raw": True}))["text"])

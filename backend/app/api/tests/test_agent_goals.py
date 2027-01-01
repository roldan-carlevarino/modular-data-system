import json
import os
import unittest
from datetime import datetime, timedelta
from unittest.mock import patch

from psycopg2.extras import RealDictCursor

from routers import agent_brain, agent_goals
from routers.tz import local_now, local_today
from tests.test_agent_brain import AgentBrainTests, ScriptedLLM, call


@unittest.skipUnless(os.getenv("TEST_DATABASE_URL"), "set TEST_DATABASE_URL to run against Postgres")
class AgentGoalsTests(AgentBrainTests):
    """Profile + goals: owner edits, agent proposals, progress and the weekly review."""

    test_session = test_guidelines_and_tool_toggles = test_reacts_to_activity_after_idle_delay = None
    test_chat = test_write_limit_per_session = None

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        from routers import agent, intel, intel_review
        app = FastAPI()
        for r in (intel.router, intel_review.router, agent.router, agent_goals.router):
            app.include_router(r)
        cls.c = TestClient(app)

    def test_owner_goals_and_agent_proposals(self):
        c = self.c
        prof = self.ok(c.get("/agent/profile"))
        self.assertTrue(prof["interview_needed"])
        cur = self.db.cursor(cursor_factory=RealDictCursor)
        self.assertIn("interview", agent_brain.situation(cur)["owner"]["profile_missing"])
        self.db.commit()

        cid = self.ok(c.post("/knowledge/concepts/new", json={"name": "Estadística"}))["id"]
        self.ok(c.post("/knowledge/block/new", json={"concept_id": cid, "block_type": "definition",
                                                     "content": "# Varianza\n{{c1::E[(X-μ)^2]}} mide la dispersión."}))
        self.ok(c.post("/agent/goals", json={"title": "x", "area": "nope"}), 400)
        self.ok(c.post("/agent/goals", json={"title": "x", "concept_ids": [999999]}), 400)
        exam = (local_today() + timedelta(days=10)).isoformat()
        prof = self.ok(c.post("/agent/goals", json={
            "title": "Aprobar Estadística", "area": "study", "priority": 1, "target_date": exam,
            "metric": {"type": "recall", "target": 85}, "concept_ids": [cid]}))
        [goal] = prof["goals"]
        self.assertIsNone(goal["progress"]["intel"]["recall"])
        # Once a linked card is reviewed, recall is measured.
        q = self.ok(c.get("/knowledge/review/queue"))
        self.ok(c.post(f"/knowledge/review/cards/{q['cards'][0]['id']}/grade", json={"rating": 3}))
        goal = self.ok(c.get("/agent/profile"))["goals"][0]
        self.assertGreater(goal["progress"]["intel"]["recall"], 0.5)
        self.assertGreater(goal["progress"]["metric"]["progress"], 0.5)
        self.assertEqual(goal["metric"], {"type": "recall", "target": 0.85})
        self.assertEqual(goal["progress"]["days_left"], 10)
        self.assertEqual(goal["progress"]["intel"]["blocks"], 1)
        self.assertGreaterEqual(goal["progress"]["intel"]["cards"], 1)
        self.assertEqual(prof["options"]["concepts"][0]["label"], "Estadística")
        self.assertFalse(prof["interview_needed"])

        # The agent sees the goal and proposes changes; nothing is applied until accepted.
        llm = ScriptedLLM([
            {"content": None, "tool_calls": [
                call("goals"),
                call("propose_profile", about="Estudiante de matemáticas; prefiero sesiones cortas por la mañana.",
                     reason="Lo dijo en el chat"),
                call("propose_goal", title="Entrenar 3 días por semana", area="health", priority=2,
                     metric_type="gym_sessions_per_week", metric_target=3, reason="Mencionó el gimnasio"),
                call("propose_goal", title="Mal", area="study", concept_ids=[424242], reason="x"),
                call("propose_goal_update", goal_id=goal["id"], priority=2, description="Examen final",
                     reason="Ya no es urgente")]},
            {"content": None, "tool_calls": [call("finish", summary="Proposed profile and goals.")]},
        ])
        with patch.object(agent_brain, "chat", llm):
            res = agent_brain.run_session(force=True)
        self.assertEqual(res["status"], "done", res)
        situation = json.loads(llm.seen[0][1]["content"].split("\n", 1)[1])
        self.assertEqual(situation["owner"]["goals"][0]["title"], "Aprobar Estadística")
        self.assertIn("serve one of his goals", llm.seen[0][0]["content"])
        steps = {r[0]: r[1] for r in self.sql("SELECT tool, result FROM agent_session_step WHERE session_id = %s "
                                             "ORDER BY n", res["session_id"])}
        self.assertIn("unknown id", steps["propose_goal"])  # last propose_goal call (bad concept) failed
        self.assertEqual(self.ok(c.get("/agent/profile"))["about"], "")
        props = {p["kind"]: p for p in self.ok(c.get("/agent/proposals"))}
        self.assertEqual(set(props), {"profile_update", "goal_create", "goal_update"})
        self.assertIn("Priority: 1", props["goal_update"]["before"])
        self.assertIn("Priority: 2", props["goal_update"]["after"])
        self.assertIn("Gym sessions per week", props["goal_create"]["after"])

        for kind in ("profile_update", "goal_create"):
            self.ok(c.post(f"/agent/proposals/{props[kind]['id']}/accept"))
        r = self.ok(c.post(f"/agent/proposals/{props['goal_update']['id']}/accept"))
        prof = self.ok(c.get("/agent/profile"))
        self.assertIn("sesiones cortas", prof["about"])
        titles = {g["title"]: g for g in prof["goals"]}
        self.assertEqual(titles["Entrenar 3 días por semana"]["created_by"], "agent")
        self.assertEqual(titles["Aprobar Estadística"]["priority"], 2)
        self.ok(c.post(f"/agent/actions/{r['action_id']}/undo"))
        self.assertEqual(self.ok(c.get("/agent/profile"))["goals"][0]["priority"], 1)

        # Owner edits make pending goal proposals stale.
        cur = self.db.cursor(cursor_factory=RealDictCursor)
        pid = agent_goals.propose_goal(cur, {"priority": 3}, "x", goal_id=goal["id"])
        self.db.commit()
        self.ok(c.patch(f"/agent/goals/{goal['id']}", json={"status": "done"}))
        self.assertEqual(self.sql("SELECT status FROM agent_proposal WHERE id = %s", pid)[0][0], "stale")

    def test_weekly_review(self):
        c = self.c
        self.sql("DELETE FROM agent_goal")
        self.ok(c.post("/agent/goals", json={"title": "Prácticas quant", "area": "career",
                                             "metric": {"type": "applications_sent", "target": 10}}))
        tz = local_now().tzinfo
        days = (agent_goals.WEEKLY_REVIEW_DAY - local_now().weekday()) % 7
        day = (local_now() + timedelta(days=days)).date()
        before = datetime(day.year, day.month, day.day, agent_goals.WEEKLY_REVIEW_HOUR - 1, 0, tzinfo=tz)
        at = before + timedelta(hours=1, minutes=30)
        self.assertFalse(agent_brain.weekly_review_due(before))
        self.assertTrue(agent_brain.weekly_review_due(at))

        text = "## Prácticas quant\nVas 0/10 candidaturas: esta semana envía 3. Riesgo: nada enviado aún."
        llm = ScriptedLLM([
            {"content": None, "tool_calls": [call("goals"), call("weekly_review", text=text),
                                             call("weekly_review", text=text)]},
            {"content": None, "tool_calls": [call("finish", summary="Weekly review posted.")]},
        ])
        with patch.object(agent_brain, "chat", llm):
            res = agent_brain.run_session(force=True, trigger="weekly")
        self.assertIn("WEEKLY REVIEW", llm.seen[0][2]["content"])
        second = self.sql("SELECT result FROM agent_session_step WHERE session_id = %s AND tool = 'weekly_review' "
                          "ORDER BY n DESC LIMIT 1", res["session_id"])[0][0]
        self.assertIn("already written", second)
        self.assertEqual(self.sql("SELECT COUNT(*) FROM agent_goal_snapshot")[0][0], 1)
        msgs = self.ok(c.get("/agent/chat"))["messages"]
        self.assertEqual(msgs[-1]["kind"], "weekly_review")
        self.assertEqual(self.ok(c.get("/agent/profile"))["last_weekly_review"]["text"], text)
        self.assertFalse(agent_brain.weekly_review_due(at))
        # Next week the model sees last week's snapshot to compare.
        goal = agent_goals.goals_with_progress(self.db.cursor(cursor_factory=RealDictCursor), snapshots=True)[0]
        self.db.commit()
        self.assertEqual(goal["last_weekly_snapshot"]["metric"]["target"], 10)
        # career_application doesn't exist in this test DB: the metric is unknown, not an error.
        self.assertIsNone(goal["last_weekly_snapshot"]["metric"]["current"])

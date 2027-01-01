import json
import os
import unittest
from datetime import timedelta
from unittest.mock import patch

from psycopg2.extras import RealDictCursor

from routers import agent, agent_brain
from routers.tz import local_today


def call(name, **args):
    return {"id": f"c-{name}-{len(json.dumps(args))}", "name": name, "arguments": json.dumps(args)}


class ScriptedLLM:
    """Replays a list of replies and records what the model was shown."""

    def __init__(self, replies):
        self.replies = list(replies)
        self.seen = []

    def __call__(self, messages, tools):
        self.seen.append([dict(m) for m in messages])
        if not self.replies:
            return {"content": "done", "tool_calls": []}
        return self.replies.pop(0)


@unittest.skipUnless(os.getenv("TEST_DATABASE_URL"), "set TEST_DATABASE_URL to run against Postgres")
class AgentBrainTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import psycopg2
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        from routers import intel, intel_review
        from tests.test_intel_review import BASE_SCHEMA

        real_connect = psycopg2.connect
        url = os.environ["TEST_DATABASE_URL"]
        cls._patch = patch("psycopg2.connect", lambda *a, **k: real_connect(url))
        cls._patch.start()
        conn = real_connect(url)
        cur = conn.cursor()
        cur.execute("""DROP TABLE IF EXISTS agent_settings, agent_guidelines_history,
                       agent_session_step, agent_session, agent_memory, agent_task,
                       agent_reminder, agent_action, agent_finding, knowledge_block_revision, knowledge_card_gen,
                       knowledge_worker_heartbeat, pomodoro_focus_log, task_occurrences, task,
                       calendar_item, calendar_slot CASCADE""")
        cur.execute(BASE_SCHEMA)
        cur.execute("""
            CREATE TABLE task (id SERIAL PRIMARY KEY, name TEXT NOT NULL, intraday_spill INT DEFAULT 0);
            CREATE TABLE task_occurrences (id SERIAL PRIMARY KEY, task_id INT, date DATE, position INT,
                completed BOOLEAN, occurrence TEXT, intraday_spill INT, UNIQUE (task_id, date, occurrence));
            CREATE TABLE calendar_slot (id SERIAL PRIMARY KEY, start_time TIMESTAMP, end_time TIMESTAMP);
            CREATE TABLE calendar_item (id SERIAL PRIMARY KEY, calendar_slot_id INT, item_kind TEXT, item_ref_id INT,
                title TEXT, position INT, duration_minutes INT, start_minute INT, start_time TIMESTAMP,
                end_time TIMESTAMP, featured BOOLEAN DEFAULT FALSE);
        """)
        conn.commit()
        conn.close()
        intel_review.migrate()
        agent.migrate()
        agent_brain.migrate()
        app = FastAPI()
        for r in (intel.router, intel_review.router, agent.router):
            app.include_router(r)
        cls.c = TestClient(app)
        cls.db = real_connect(url)

    @classmethod
    def tearDownClass(cls):
        cls.db.close()
        cls._patch.stop()

    def ok(self, res, code=200):
        self.assertEqual(res.status_code, code, res.text)
        return res.json()

    def sql(self, q, *args):
        cur = self.db.cursor()
        cur.execute(q, args)
        rows = cur.fetchall() if cur.description else None
        self.db.commit()
        return rows

    def test_session(self):
        c = self.c
        cid = self.ok(c.post("/knowledge/concepts/new", json={"name": "Probabilidad"}))["id"]
        todo = self.ok(c.post("/knowledge/block/new", json={"concept_id": cid, "block_type": "definition",
                       "content": "# Bayes\nRelaciona probabilidades condicionadas.\nTODO: ejemplo médico"}))["id"]
        busy = self.ok(c.post("/knowledge/block/new", json={"concept_id": cid, "block_type": "definition",
                       "content": "# Borrador\nEstoy escribiendo esto ahora mismo, no tocar todavía."}))["id"]
        self.sql("UPDATE knowledge_block_revision SET created_at = NOW() - INTERVAL '2 days' WHERE block_id = %s", todo)
        agent.run_cycle(plan_actions=False)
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
        with patch.object(agent_brain, "chat", llm):
            res = agent_brain.run_session()
        self.assertEqual(res["status"], "done", res)
        self.assertEqual(res["writes"], 4)
        self.assertEqual(res["summary"], "Queued a completion and planned a review of Bayes.")
        first = llm.seen[0]
        self.assertIn("autonomous assistant", first[0]["content"])
        report = json.loads(first[1]["content"].split("\n", 1)[1])
        self.assertEqual(report["issues_by_kind"].get("block_todo"), 1)
        # The model sees tool results (including errors) and the session log keeps them.
        errors = {r[0]: r[1] for r in self.sql("""SELECT tool, result FROM agent_session_step
                                                   WHERE session_id = %s AND result LIKE '{"error"%%'""",
                                                res["session_id"])}
        self.assertIn("overlaps", errors["create_calendar_event"])
        self.assertIn("24h", errors["patch_block"])
        self.assertIn("not found", errors["read_concept"])
        self.assertIn("not valid JSON", errors["search_notes"])
        self.assertIn("unknown tool", errors["drop_database"])

        # Side effects.
        self.assertEqual(self.sql("SELECT title FROM calendar_item")[0][0], "🤖 Repaso Bayes")
        self.assertEqual(self.sql("SELECT occurrence FROM task_occurrences")[0][0], "morning")
        self.assertEqual(self.sql("SELECT text FROM agent_memory")[0][0], "Rodrigo prepara un examen de probabilidad.")
        brief = self.ok(c.get("/agent/briefing"))
        self.assertEqual(brief["last_session"]["summary"], "Queued a completion and planned a review of Bayes.")
        self.assertIn("Repasa Bayes antes del examen", [r["text"] for r in brief["reminders"]])

        # The Mac gets the brain's instructions and its result is applied as before.
        task = self.ok(c.post("/agent/worker/claim", json={"worker_id": "mac"}))["task"]
        self.assertIn("ejemplo médico con falsos positivos", task["prompt"])
        out = {"action": "edit", "confidence": 0.9, "summary": "Added medical example",
               "content": "# Bayes\nRelaciona probabilidades condicionadas.\n$$P(E|+) = \\frac{P(+|E)P(E)}{P(+)}$$\n"
                          "Ejemplo: test con 1% de prevalencia y 5% de falsos positivos."}
        self.assertTrue(self.ok(c.post(f"/agent/worker/tasks/{task['id']}/result", json={"output": out}))["applied"])

        # Undo of brain actions.
        acts = {r[0]: r[1] for r in self.sql("SELECT kind, id FROM agent_action WHERE source = 'brain'")}
        self.ok(c.post(f"/agent/actions/{acts['create_calendar_event']}/undo"))
        self.ok(c.post(f"/agent/actions/{acts['create_task']}/undo"))
        self.assertEqual(self.sql("SELECT COUNT(*) FROM calendar_item")[0][0], 0)
        self.assertEqual(self.sql("SELECT COUNT(*) FROM task")[0][0], 0)

        # Nothing changed since the last session -> no LLM call.
        self.sql("UPDATE agent_session SET fingerprint = NULL")
        with patch.object(agent_brain, "chat", ScriptedLLM([])) as quiet:
            agent_brain.run_session()
        cur = self.db.cursor(cursor_factory=RealDictCursor)
        fp = agent_brain._state_fingerprint(cur)
        self.db.commit()
        self.sql("UPDATE agent_session SET fingerprint = %s WHERE id = (SELECT MAX(id) FROM agent_session)", fp)
        with patch.object(agent_brain, "chat", ScriptedLLM([])) as quiet:
            self.assertEqual(agent_brain.run_session()["status"], "skipped")
            self.assertEqual(quiet.seen, [])

        # Actions the owner keeps undoing get paused for the model.
        for _ in range(2):
            self.sql("""INSERT INTO agent_action (kind, finding_kind, summary, status, undone_at, source)
                        VALUES ('create_task', 'create_task', 'x', 'undone', NOW(), 'brain')""")
        llm = ScriptedLLM([{"content": None, "tool_calls": [call("create_task", title="Otra tarea")]},
                           {"content": None, "tool_calls": [call("finish", summary="ok")]}])
        with patch.object(agent_brain, "chat", llm):
            res = agent_brain.run_session(force=True)
        step = self.sql("SELECT result FROM agent_session_step WHERE session_id = %s AND tool = 'create_task'",
                        res["session_id"])[0][0]
        self.assertIn("paused", step)

    def test_guidelines_and_tool_toggles(self):
        c = self.c
        st = self.ok(c.get("/agent/settings"))
        self.assertFalse(st["custom"])
        self.assertEqual(st["guidelines"], agent_brain.DEFAULT_GUIDELINES)
        self.assertIn("create_calendar_event", [t["name"] for t in st["tools"]])

        custom = "Misión: prepárame el examen de Estadística del día 20. Nada de tareas nuevas."
        st = self.ok(c.put("/agent/settings", json={"guidelines": custom,
                                                     "disabled_tools": ["create_task", "create_calendar_event"]}))
        self.assertTrue(st["custom"])
        self.assertEqual(len(st["history"]), 1)
        self.assertTrue(st["history"][0]["is_default"])
        self.ok(c.put("/agent/settings", json={"guidelines": "   "}), 400)
        self.ok(c.put("/agent/settings", json={"disabled_tools": ["rm_rf"]}), 400)

        llm = ScriptedLLM([{"content": None, "tool_calls": [call("create_task", title="x")]},
                           {"content": None, "tool_calls": [call("finish", summary="ok")]}])
        seen_tools = []
        def spy(messages, tools):
            seen_tools.append([t["function"]["name"] for t in tools])
            return llm(messages, tools)
        with patch.object(agent_brain, "chat", spy):
            res = agent_brain.run_session(force=True)
        system = llm.seen[0][0]["content"]
        self.assertIn(custom, system)
        self.assertIn("OPERATING RULES", system)  # fixed frame can't be edited away
        self.assertNotIn("create_task", seen_tools[0])
        self.assertIn("finish", seen_tools[0])
        step = self.sql("SELECT result FROM agent_session_step WHERE session_id = %s AND tool = 'create_task'",
                        res["session_id"])[0][0]
        self.assertIn("disabled by the owner", step)
        sessions = self.ok(c.get("/agent/sessions?limit=1"))
        self.assertEqual(sessions[0]["steps_log"][0]["tool"], "create_task")

        # Restore the previous (default) version from history, then custom again via history.
        st = self.ok(c.post(f"/agent/settings/restore/{st['history'][0]['id']}"))
        self.assertFalse(st["custom"])
        self.assertTrue(any(h["preview"].startswith("Misión") for h in st["history"]))
        st = self.ok(c.put("/agent/settings", json={"reset": True, "disabled_tools": []}))
        self.assertFalse(st["custom"])
        self.assertEqual(st["disabled_tools"], [])

    def test_write_limit_per_session(self):
        calls = [call("create_reminder", text=f"Recordatorio {i}") for i in range(8)]
        self.sql("DELETE FROM agent_reminder")
        llm = ScriptedLLM([{"content": None, "tool_calls": calls}, {"content": None, "tool_calls": [call("finish", summary="x")]}])
        with patch.object(agent_brain, "chat", llm):
            res = agent_brain.run_session(force=True)
        self.assertLessEqual(res["writes"], agent_brain.MAX_OPEN_REMINDERS)
        self.assertEqual(self.sql("SELECT COUNT(*) FROM agent_reminder WHERE status = 'open'")[0][0],
                         agent_brain.MAX_OPEN_REMINDERS)


if __name__ == "__main__":
    unittest.main()

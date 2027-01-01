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
        cur.execute("""DROP TABLE IF EXISTS agent_goal_snapshot, agent_goal, agent_profile, agent_proposal, agent_event, agent_message, agent_settings, agent_guidelines_history,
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
        with patch.object(agent_brain, "chat", llm):
            now = datetime.now(timezone.utc)
            self.assertIsNone(agent_brain.maybe_react(now))  # still inside the idle delay
            res = agent_brain.maybe_react(now + agent_brain.REACTION_DELAY + timedelta(seconds=1))
        self.assertEqual(res["status"], "done")
        wake = llm.seen[0][2]["content"]
        self.assertIn("WAKE-UP REASON: events", wake)
        self.assertIn('"blocks_edited": [{"block_id": %d' % bid, wake)
        self.assertEqual(self.sql("SELECT COUNT(*) FROM agent_event WHERE session_id IS NULL")[0][0], 0)

        # New activity right away: the gap between reactive sessions is respected.
        self.ok(c.put(f"/knowledge/block/{bid}", json={"content": "# Markov\nCadenas sin memoria. Ejemplo: el tiempo."}))
        with patch.object(agent_brain, "chat", ScriptedLLM([])) as again:
            later = datetime.now(timezone.utc) + agent_brain.REACTION_DELAY + timedelta(seconds=1)
            self.assertIsNone(agent_brain.maybe_react(later))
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
        with patch.object(agent_brain, "chat", llm):
            sent = self.ok(c.post("/agent/chat", json={"text": "Ayúdame a preparar Bayes"}))
        wake = llm.seen[0][2]["content"]
        self.assertIn("WAKE-UP REASON: chat", wake)
        self.assertIn("Ayúdame a preparar Bayes", wake)
        hist = self.ok(c.get("/agent/chat", params={"after_id": sent["id"] - 1}))
        self.assertEqual([m["role"] for m in hist["messages"]], ["owner", "agent", "agent"])
        self.assertEqual(hist["messages"][0]["status"], "answered")
        self.assertFalse(hist["thinking"])
        self.assertEqual(self.ok(c.get("/agent/briefing"))["last_message"]["text"], "Hecho: te he dejado un recordatorio.")
        self.ok(c.post("/agent/chat", json={"text": "  "}), 400)

        # If the model never replies, the owner still gets an answer.
        with patch.object(agent_brain, "chat", ScriptedLLM([{"content": None, "tool_calls": [
                call("finish", summary="Nothing to do right now.")]}])):
            sent = self.ok(c.post("/agent/chat", json={"text": "¿Qué tal todo?"}))
        last = self.ok(c.get("/agent/chat", params={"after_id": sent["id"]}))["messages"]
        self.assertEqual(last[-1]["text"], "Nothing to do right now.")

        # Outside a chat, at most one unsolicited message per session.
        with patch.object(agent_brain, "chat", ScriptedLLM([{"content": None, "tool_calls": [
                call("reply", text="Aviso 1"), call("reply", text="Aviso 2"), call("finish", summary="x")]}])):
            res = agent_brain.run_session(force=True)
        steps = self.sql("SELECT result FROM agent_session_step WHERE session_id = %s AND tool = 'reply' ORDER BY n",
                         res["session_id"])
        self.assertIn("only one unsolicited", steps[1][0])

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


@unittest.skipUnless(os.getenv("TEST_DATABASE_URL"), "set TEST_DATABASE_URL to run against Postgres")
class AgentBrainModulesTests(AgentBrainTests):
    """Notes are only proposed; the other modules are readable; the watch can chat."""

    # Only run the tests defined here (not the inherited ones again).
    test_session = test_guidelines_and_tool_toggles = test_reacts_to_activity_after_idle_delay = None
    test_chat = test_write_limit_per_session = None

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
        with patch.object(agent_brain, "chat", llm):
            res = agent_brain.run_session(force=True)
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
        self.assertTrue({"patch_block", "request_writing", "weak_block"} <= agent._paused_kinds(cur))
        self.assertEqual(len(agent_brain.situation(cur)["proposals_rejected_last_30d"]), 6)
        self.db.commit()

    @patch.dict(os.environ, {"OPENAI_API_KEY": "sk-test"})
    def test_watch_chat(self):
        c = self.c
        self.assertEqual(self.ok(c.get("/agent/watch/reply"))["status"], "none")
        llm = ScriptedLLM([
            {"content": None, "tool_calls": [call("reply", text="Repasa «Bayes» 10 min — luego \"gym\".")]},
            {"content": None, "tool_calls": [call("finish", summary="Answered from the watch.")]},
        ])
        with patch.object(agent_brain, "chat", llm):
            sent = self.ok(c.post("/agent/chat", json={"text": "What should I do now?", "channel": "watch"}))
        self.assertIn("[from his watch", llm.seen[0][2]["content"])
        reply = self.ok(c.get("/agent/watch/reply"))
        self.assertEqual(reply["status"], "done")
        self.assertEqual(reply["text"], "Repasa 'Bayes' 10 min - luego gym.")
        self.assertIn("«Bayes»", self.ok(c.get("/agent/watch/reply", params={"after_id": sent["id"], "raw": True}))["text"])

import os
import unittest
from unittest.mock import patch

from psycopg2.extras import RealDictCursor

from agent import api as agent_api
from agent import proposals as agent_proposals
from agent import rules as agent_rules
from agent import schema as agent_schema
from agent import text as agent_text
from agent import writing as agent_writing


class AgentUnitTests(unittest.TestCase):
    def test_todo_markers_are_case_sensitive(self):
        self.assertTrue(agent_text.TODO_RE.search("Falta TODO: la demostración"))
        self.assertTrue(agent_text.TODO_RE.search("La fórmula es ???"))
        self.assertIsNone(agent_text.TODO_RE.search("Para todo x se cumple"))  # Spanish "todo"

    def test_empty_sections(self):
        body = "# T\n## Intuición\n## Ejemplo\nTexto\n### Nota\n"
        self.assertEqual(agent_text.empty_sections(body), ["## Intuición", "### Nota"])

    def test_validate_complete_keeps_existing_text(self):
        old = "# Varianza\nMide la dispersión.\nTODO: fórmula"
        good = {"action": "edit", "confidence": 0.8, "summary": "Added formula",
                "content": "# Varianza\nMide la dispersión.\n\n$$\\sigma^2 = E[(X-\\mu)^2]$$ y un ejemplo completo."}
        self.assertTrue(agent_writing.validate_output("complete", old, good)[0])
        dropped = {**good, "content": "# Varianza\nOtra cosa totalmente distinta con mucho texto nuevo aquí, " * 2}
        self.assertEqual(agent_writing.validate_output("complete", old, dropped)[1], "completion dropped existing text")
        self.assertEqual(agent_writing.validate_output("complete", old, {**good, "confidence": 0.3})[1], "low confidence (0.30)")
        self.assertEqual(agent_writing.validate_output("complete", old, {"action": "skip"})[1], "model skipped")

    def test_validate_rewrite_keeps_display_formulas(self):
        old = "# Bayes\n$$P(A|B) = \\frac{P(B|A)P(A)}{P(B)}$$\nTexto " + "x " * 40
        new = {"action": "edit", "confidence": 0.9, "summary": "Clearer",
               "content": "# Bayes\nIntuición primero. " + "y " * 60}
        self.assertEqual(agent_writing.validate_output("rewrite", old, new)[1], "rewrite dropped a display formula")


@unittest.skipUnless(os.getenv("TEST_DATABASE_URL"), "set TEST_DATABASE_URL to run against Postgres")
class AgentIntegrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import psycopg2
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        from tests.test_intel_review import BASE_SCHEMA

        from routers import intel, intel_review

        real_connect = psycopg2.connect
        url = os.environ["TEST_DATABASE_URL"]
        cls._patch = patch("psycopg2.connect", lambda *a, **k: real_connect(url))
        cls._patch.start()
        conn = real_connect(url)
        cur = conn.cursor()
        cur.execute("""DROP TABLE IF EXISTS agent_proposal, agent_task, agent_reminder, agent_action, agent_finding,
                       knowledge_block_revision, knowledge_card_gen, knowledge_worker_heartbeat,
                       pomodoro_focus_log CASCADE""")
        cur.execute(BASE_SCHEMA)
        cur.execute("""CREATE TABLE pomodoro_focus_log (id SERIAL PRIMARY KEY, pomodoro_id INT,
                       ref_type TEXT, ref_id INT, started TIMESTAMPTZ, finished TIMESTAMPTZ)""")
        conn.commit()
        conn.close()
        intel_review.migrate()
        agent_schema.migrate()
        app = FastAPI()
        app.include_router(intel.router)
        app.include_router(intel_review.router)
        app.include_router(agent_api.router)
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

    def propose(self, block_id, content):
        cur = self.db.cursor(cursor_factory=RealDictCursor)
        pid = agent_proposals.propose_block_edit(cur, block_id, content, "test", "rewrite", "llm")
        self.db.commit()
        return pid

    def block(self, concept_id, content):
        return self.ok(self.c.post("/knowledge/block/new", json={
            "concept_id": concept_id, "block_type": "definition", "content": content}))["id"]

    def test_agent_cycle(self):
        c = self.c
        root = self.ok(c.post("/knowledge/concepts/new", json={"name": "Estadística"}))["id"]
        var = self.ok(c.post("/knowledge/concepts/new", json={"name": "Varianza", "parent_concept_id": root}))["id"]
        empty = self.ok(c.post("/knowledge/concepts/new", json={"name": "Covarianza", "parent_concept_id": root}))["id"]
        todo = self.block(var, "# Varianza\nMide la dispersión de $X$.\n## Fórmula\n## Ejemplo\nTODO: ejemplo con dados")
        links = self.block(root, "# Resumen\nVer [[Varianze]] y [[Curtosis]] para más detalle sobre momentos de la distribución.")
        project = self.sql("INSERT INTO projects (name) VALUES ('Tesis') RETURNING id")[0][0]
        self.sql("""INSERT INTO pomodoro_focus_log (ref_type, ref_id, started, finished)
                    VALUES ('project', %s, NOW() - INTERVAL '2 days', NOW() - INTERVAL '2 days' + INTERVAL '2 hours'),
                           ('project', %s, NOW() - INTERVAL '1 day', NOW() - INTERVAL '1 day' + INTERVAL '2 hours')""",
                 project, project)
        # The user is still writing the TODO block -> the agent must leave it alone for now.
        self.sql("UPDATE knowledge_block_revision SET created_at = NOW() - INTERVAL '2 days'")
        self.sql("INSERT INTO knowledge_block_revision (block_id, content, source) VALUES (%s, 'x', 'user')", todo)

        res = self.ok(c.post("/agent/run"))
        kinds = {r[0] for r in self.sql("SELECT kind FROM agent_finding")}
        self.assertTrue({"block_todo", "concept_empty", "broken_link", "undocumented_project"} <= kinds)
        self.assertGreaterEqual(res["queued"], 1)

        # Rule actions: the typo link fix is only PROPOSED (notes are never edited on the
        # agent's own), the unknown one becomes a reminder.
        self.assertIn("[[Varianze]]", self.sql("SELECT content FROM knowledge_blocks WHERE id = %s", links)[0][0])
        self.assertEqual(self.ok(c.get("/agent/overview"))["counts"]["pending_proposals"], 1)
        reminders = self.ok(c.get("/agent/reminders"))
        texts = " ".join(r["text"] for r in reminders)
        self.assertIn("[[Curtosis]]", texts)
        self.assertIn("Tesis", texts)
        [prop] = self.ok(c.get("/agent/proposals"))
        self.assertEqual((prop["tool"], prop["block_id"]), ("fix_link", links))
        self.assertIn("[[Varianze]]", prop["before"])
        self.assertIn("[[Varianza]]", prop["after"])
        self.ok(c.post(f"/agent/proposals/{prop['id']}/accept"))
        content = self.sql("SELECT content FROM knowledge_blocks WHERE id = %s", links)[0][0]
        self.assertIn("[[Varianza]]", content)
        self.assertIn("[[Curtosis]]", content)
        self.assertNotIn("🤖", content)
        self.assertEqual(self.sql("SELECT source FROM knowledge_block_revision WHERE block_id = %s ORDER BY id DESC LIMIT 1",
                                  links)[0][0], "agent")
        self.ok(c.post(f"/agent/proposals/{prop['id']}/accept"), 409)
        # Recently edited block was not queued.
        queued = {r[0] for r in self.sql("""SELECT f.kind FROM agent_task t JOIN agent_finding f ON f.id = t.finding_id""")}
        self.assertNotIn("block_todo", queued)
        self.assertIn("concept_empty", queued)

        # Worker: create the missing concept note.
        task = self.ok(c.post("/agent/worker/claim", json={"worker_id": "mac"}))["task"]
        self.assertEqual(task["kind"], "create")
        self.assertIn("Covarianza", task["prompt"])
        out = {"action": "edit", "confidence": 0.85, "summary": "Wrote a first note",
               "content": "# Covarianza\nMide cómo varían juntas dos variables: $\\mathrm{Cov}(X,Y)=E[(X-\\mu_X)(Y-\\mu_Y)]$."}
        r = self.ok(c.post(f"/agent/worker/tasks/{task['id']}/result", json={"output": out, "model": "qwen3:8b"}))
        self.assertTrue(r["applied"])
        created = self.sql("SELECT id, content FROM knowledge_blocks WHERE concept_id = %s", empty)
        self.assertEqual(len(created), 1)
        self.assertTrue(created[0][1].startswith(":::note\n🤖 Agent: Wrote a first note"))
        # New content schedules its review cards automatically.
        self.assertEqual(self.sql("SELECT COUNT(*) FROM knowledge_card_job WHERE block_id = %s", created[0][0])[0][0], 1)

        # Once the grace period is over, the TODO block is completed and can be undone.
        self.sql("UPDATE knowledge_block_revision SET created_at = NOW() - INTERVAL '2 days'")
        self.sql("UPDATE agent_task SET status = 'done' WHERE status = 'pending'")
        self.sql("UPDATE agent_finding SET status = 'open' WHERE kind = 'block_todo'")
        agent_rules.plan(self.db.cursor(cursor_factory=RealDictCursor))
        self.db.commit()
        task = self.ok(c.post("/agent/worker/claim", json={"worker_id": "mac"}))["task"]
        self.assertEqual(task["kind"], "complete")
        self.assertIn("TODO", task["prompt"])
        bad = {"action": "edit", "confidence": 0.9, "summary": "x", "content": "# Varianza\nAlgo totalmente distinto y más largo " * 3}
        r = self.ok(c.post(f"/agent/worker/tasks/{task['id']}/result", json={"output": bad}))
        self.assertEqual(r["reason"], "completion dropped existing text")
        self.assertEqual(self.sql("SELECT status FROM agent_finding WHERE kind = 'block_todo'")[0][0], "skipped")

        self.sql("UPDATE agent_finding SET status = 'open' WHERE kind = 'block_todo'")
        agent_rules.plan(self.db.cursor(cursor_factory=RealDictCursor))
        self.db.commit()
        task = self.ok(c.post("/agent/worker/claim", json={"worker_id": "mac"}))["task"]
        good = {"action": "edit", "confidence": 0.9, "summary": "Filled formula and example",
                "content": "# Varianza\nMide la dispersión de $X$.\n## Fórmula\n$$\\mathrm{Var}(X)=E[(X-\\mu)^2]$$\n"
                           "## Ejemplo\nUn dado justo: $\\mathrm{Var}=35/12$."}
        r = self.ok(c.post(f"/agent/worker/tasks/{task['id']}/result", json={"output": good}))
        self.assertFalse(r["applied"])
        self.assertTrue(r["proposed"])
        self.assertIn("TODO: ejemplo con dados", self.sql("SELECT content FROM knowledge_blocks WHERE id = %s", todo)[0][0])
        [prop] = [p for p in self.ok(c.get("/agent/proposals")) if p["block_id"] == todo]
        self.assertIn("35/12", prop["after"])
        self.assertEqual(prop["summary"], "Filled formula and example")
        r = self.ok(c.post(f"/agent/proposals/{prop['id']}/accept"))
        after = self.sql("SELECT content FROM knowledge_blocks WHERE id = %s", todo)[0][0]
        self.assertIn("35/12", after)
        self.ok(c.post(f"/agent/actions/{r['action_id']}/undo"))
        self.assertIn("TODO: ejemplo con dados", self.sql("SELECT content FROM knowledge_blocks WHERE id = %s", todo)[0][0])
        self.ok(c.post(f"/agent/actions/{r['action_id']}/undo"), 409)
        self.assertEqual(self.sql("SELECT status FROM agent_finding WHERE kind = 'block_todo'")[0][0], "dismissed")

        # Reminders can be closed; the watch gets one plain-ASCII line.
        watch = self.ok(c.get("/agent/watch"))
        self.assertTrue(watch["text"].isascii())
        rid = reminders[0]["id"]
        self.ok(c.post(f"/agent/reminders/{rid}", json={"status": "done"}))
        self.ok(c.post(f"/agent/reminders/{rid}", json={"status": "done"}), 404)

        # Undoing the same kind 3 times pauses it.
        for i in range(3):
            self.sql("""INSERT INTO agent_action (kind, finding_kind, summary, status, undone_at)
                        VALUES ('complete', 'block_thin', 'x', 'undone', NOW())""")
        paused = self.ok(c.get("/agent/overview"))["status"]["paused"]
        self.assertIn("Thin block", [p["label"] for p in paused])

        # Fixing the problem resolves the finding (and its reminder) on the next cycle.
        self.ok(c.put(f"/knowledge/block/{links}", json={"content": "# Resumen\nVer [[Varianza]] para los momentos."}))
        self.ok(c.post("/agent/run"))
        self.assertEqual(self.sql("SELECT status FROM agent_finding WHERE kind = 'broken_link'")[0][0], "resolved")

    def test_agent_safety(self):
        c = self.c
        self.sql("DELETE FROM agent_task")
        self.sql("UPDATE agent_finding SET status = 'dismissed'")
        cid = self.ok(c.post("/knowledge/concepts/new", json={"name": "Seguridad"}))["id"]
        todo = self.block(cid, "# Entropía\nMide la incertidumbre.\n## Fórmula\nTODO fórmula de Shannon")
        long_block = self.block(cid, "# Largo\nTODO revisar\n" + "Texto largo de relleno. " * 400)
        # A block that already has review cards (AI card generated earlier).
        self.sql("""INSERT INTO knowledge_card (block_id, card_key, kind, source, prompt_md, answer_md)
                    VALUES (%s, 'llm-x', 'qa', 'llm', '¿Qué mide?', 'Incertidumbre')""", todo)
        self.sql("UPDATE knowledge_block_revision SET created_at = NOW() - INTERVAL '2 days'")
        self.ok(c.post("/agent/run"))

        # Notes longer than the prompt limit are never sent to the LLM.
        status = dict(self.sql("""SELECT subject_id, status FROM agent_finding
                                  WHERE kind = 'block_todo' AND subject_id IN (%s, %s)""", todo, long_block))
        self.assertEqual(status[long_block], "skipped")
        self.assertEqual(status[todo], "queued")

        # The user edits the note while the model is writing: the stale result is dropped.
        task = self.ok(c.post("/agent/worker/claim", json={"worker_id": "mac"}))["task"]
        self.ok(c.put(f"/knowledge/block/{todo}", json={
            "content": "# Entropía\nMide la incertidumbre.\n## Fórmula\nTODO fórmula de Shannon\nNota nueva del usuario."}))
        out = {"action": "edit", "confidence": 0.9, "summary": "Added Shannon formula",
               "content": "# Entropía\nMide la incertidumbre.\n## Fórmula\n$$H(X) = -\\sum_x p(x)\\log p(x)$$ en bits."}
        r = self.ok(c.post(f"/agent/worker/tasks/{task['id']}/result", json={"output": out}))
        self.assertEqual(r["reason"], "block changed since claim")
        self.assertIn("Nota nueva del usuario.", self.sql("SELECT content FROM knowledge_blocks WHERE id = %s", todo)[0][0])

        # Later (grace over) it becomes a proposal. If the user edits the note meanwhile the
        # proposal goes stale and can't be accepted; a rejected one is remembered.
        self.sql("UPDATE knowledge_block_revision SET created_at = NOW() - INTERVAL '2 days'")
        self.ok(c.post("/agent/run"))
        task = self.ok(c.post("/agent/worker/claim", json={"worker_id": "mac"}))["task"]
        out["content"] += "\nNota nueva del usuario."
        r = self.ok(c.post(f"/agent/worker/tasks/{task['id']}/result", json={"output": out}))
        self.assertTrue(r["proposed"], r)
        current = self.sql("SELECT content FROM knowledge_blocks WHERE id = %s", todo)[0][0]
        self.ok(c.put(f"/knowledge/block/{todo}", json={"content": current + " "}))
        self.ok(c.post(f"/agent/proposals/{r['proposal_id']}/accept"), 409)
        self.assertEqual(self.sql("SELECT status FROM agent_proposal WHERE id = %s", r["proposal_id"])[0][0], "stale")
        self.ok(c.put(f"/knowledge/block/{todo}", json={"content": current}))
        self.sql("UPDATE knowledge_block_revision SET created_at = NOW() - INTERVAL '2 days'")
        self.sql("UPDATE agent_finding SET status = 'open' WHERE subject_id = %s AND kind = 'block_todo'", todo)
        self.sql("DELETE FROM agent_task")
        self.ok(c.post("/agent/run"))
        task = self.ok(c.post("/agent/worker/claim", json={"worker_id": "mac"}))["task"]
        r = self.ok(c.post(f"/agent/worker/tasks/{task['id']}/result", json={"output": out}))
        self.ok(c.post(f"/agent/proposals/{r['proposal_id']}/reject"))
        self.ok(c.post(f"/agent/proposals/{r['proposal_id']}/reject"), 404)
        self.assertEqual(self.sql("SELECT status FROM agent_finding WHERE subject_id = %s AND kind = 'block_todo'",
                                  todo)[0][0], "dismissed")
        self.assertEqual(self.ok(c.get("/agent/proposals", params={"status": "rejected"}))[0]["id"], r["proposal_id"])
        r = self.ok(c.post(f"/agent/proposals/{self.propose(todo, out['content'])}/accept"))
        self.ok(c.post(f"/agent/actions/{r['action_id']}/undo"))
        self.assertIn("TODO fórmula de Shannon", self.sql("SELECT content FROM knowledge_blocks WHERE id = %s", todo)[0][0])

        # Undoing a note the agent created is refused once the user built on it.
        empty = self.ok(c.post("/knowledge/concepts/new", json={"name": "Entropía cruzada", "parent_concept_id": cid}))["id"]
        self.sql("DELETE FROM agent_task WHERE status = 'pending'")
        self.ok(c.post("/agent/run"))
        task = self.ok(c.post("/agent/worker/claim", json={"worker_id": "mac"}))["task"]
        self.assertEqual(task["kind"], "create")
        r = self.ok(c.post(f"/agent/worker/tasks/{task['id']}/result", json={"output": {
            "action": "edit", "confidence": 0.9, "summary": "First note",
            "content": "# Entropía cruzada\n$H(p, q) = -\\sum p \\log q$, mide el coste de codificar p con q."}}))
        created = self.sql("SELECT id FROM knowledge_blocks WHERE concept_id = %s", empty)[0][0]
        self.ok(c.put(f"/knowledge/block/{created}", json={"content": "# Entropía cruzada\nMi propia versión."}))
        self.ok(c.post(f"/agent/actions/{r['action_id']}/undo"), 409)
        self.assertEqual(len(self.sql("SELECT id FROM knowledge_blocks WHERE id = %s", created)), 1)


if __name__ == "__main__":
    unittest.main()

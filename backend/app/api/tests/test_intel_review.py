import os
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import intel_cards
from routers import intel_review


class CardParserTests(unittest.TestCase):
    TEXT = (
        ":::note\npostit\n:::\n"
        "# Varianza\n"
        "La varianza es {{c1::$E[(X-\\mu)^2]$}} y su raíz es la {{c2::desviación típica::σ}}.\n"
        "En fórmula: $\\sigma = {{c3::\\sqrt{\\frac{1}{n}\\sum x_i^2}}}$.\n\n"
        ":::card {#bayes}\n¿Denominador en Bayes?\n---\nLa evidencia $P(B)$.\n:::\n\n"
        "```\n{{c5::inside code}}\n```\n"
    )

    def test_parses_clozes_and_qa_but_not_code_or_notes(self):
        cards = intel_cards.parse_block_cards(self.TEXT)
        self.assertEqual(set(cards), {"c1", "c2", "c3", "q-bayes"})
        for c in cards.values():
            self.assertNotIn("postit", c["prompt_md"] + c["answer_md"])

    def test_cloze_prompt_hides_only_target_and_shows_hint(self):
        c2 = intel_cards.parse_block_cards(self.TEXT)["c2"]
        self.assertIn('<span class="cloze-blank">[σ]</span>', c2["prompt_md"])
        self.assertNotIn("desviación típica", c2["prompt_md"])
        self.assertIn("$E[(X-\\mu)^2]$", c2["prompt_md"])  # other clozes stay visible
        self.assertIn('<span class="cloze-reveal">desviación típica</span>', c2["answer_md"])

    def test_cloze_inside_math_uses_boxed_and_keeps_nested_braces(self):
        c3 = intel_cards.parse_block_cards(self.TEXT)["c3"]
        self.assertIn("\\boxed{\\text{?}}", c3["prompt_md"])
        self.assertIn("\\boxed{\\sqrt{\\frac{1}{n}\\sum x_i^2}}", c3["answer_md"])

    def test_qa_key_is_stable_without_explicit_id(self):
        a = intel_cards.parse_block_cards(":::card\n¿Qué es  X?\n---\nY\n:::")
        b = intel_cards.parse_block_cards(":::card\n¿qué es x?\n---\nOtra respuesta\n:::")
        self.assertEqual(set(a), set(b))

    def test_cloze_in_inline_code_is_ignored(self):
        self.assertEqual(intel_cards.parse_block_cards("Usa `{{c1::x}}` para ocultar"), {})

    def test_malformed_syntax_is_ignored(self):
        self.assertEqual(intel_cards.parse_block_cards("{{c1::sin cierre\n:::card\nsin separador\n:::"), {})

    def test_block_card_uses_concept_and_title(self):
        card = intel_cards.block_card(self.TEXT, "Varianza", "Estadística")
        self.assertIn("Estadística › Varianza", card["prompt_md"])
        self.assertNotIn("{{c1::", card["answer_md"])
        self.assertIn("{{c5::inside code}}", card["answer_md"])  # code is left untouched


class SchedulingTests(unittest.TestCase):
    def setUp(self):
        self.sched = intel_review.make_scheduler(0.9, fuzz=False)
        self.now = datetime(2027, 1, 1, 12, tzinfo=timezone.utc)
        self.new = {"id": 1, "state": 1, "step": 0, "stability": None, "difficulty": None,
                    "due": self.now, "last_review": None, "reps": 0, "lapses": 0}

    def test_intervals_increase_with_rating(self):
        iv = intel_review.preview_intervals(self.sched, self.new, self.now)
        self.assertLess(iv[1], iv[3])
        self.assertLess(iv[3], iv[4])

    def test_lapse_counted_only_from_review_state(self):
        upd, _, lapse = intel_review.apply_review(self.sched, self.new, 1, self.now)
        self.assertFalse(lapse)
        review = {**self.new, "state": 2, "step": None, "stability": 10.0, "difficulty": 5.0,
                  "last_review": self.now - timedelta(days=10), "reps": 5}
        upd, log, lapse = intel_review.apply_review(self.sched, review, 1, self.now)
        self.assertTrue(lapse)
        self.assertEqual(upd["lapses"], 1)
        self.assertEqual(upd["state"], 3)  # relearning
        self.assertEqual(log["state_before"], 2)

    def test_interleave_and_merge_new(self):
        rows = [{"id": i, "concept_id": c} for i, c in enumerate("aaab")]
        self.assertEqual([r["concept_id"] for r in intel_review.interleave(rows)], list("abaa"))
        merged = intel_review.merge_new(list(range(8)), ["n1", "n2", "n3"], every=4)
        self.assertEqual(merged, [0, 1, 2, 3, "n1", 4, 5, 6, 7, "n2", "n3"])

    def test_day_starts_at_4am_local(self):
        from routers.tz import LOCAL_TZ
        late = datetime(2027, 1, 2, 2, 30, tzinfo=LOCAL_TZ)
        self.assertEqual(intel_review.day_start(late), datetime(2027, 1, 1, 4, tzinfo=LOCAL_TZ))

    def test_clean_llm_cards_validates_and_dedupes(self):
        raw = [{"question": "Q1", "answer": "A"}, {"question": " q1 ", "answer": "B"},
               {"question": "", "answer": "x"}, "junk", {"front": "Q2", "back": "A2"}]
        self.assertEqual([c["question"] for c in intel_review.clean_llm_cards(raw)], ["Q1", "Q2"])


BASE_SCHEMA = """
DROP TABLE IF EXISTS knowledge_review_log, knowledge_card_job, knowledge_card,
    knowledge_review_settings, knowledge_block_projects, knowledge_concept_projects,
    knowledge_blocks, knowledge_concepts, projects CASCADE;
CREATE TABLE projects (id SERIAL PRIMARY KEY, name TEXT, parent_id INT, status TEXT DEFAULT 'active');
CREATE TABLE knowledge_concepts (id SERIAL PRIMARY KEY, name TEXT NOT NULL,
    parent_concept_id INT REFERENCES knowledge_concepts(id));
CREATE TABLE knowledge_blocks (id SERIAL PRIMARY KEY, concept_id INT REFERENCES knowledge_concepts(id),
    block_type TEXT, content TEXT, mode TEXT, exercise_id INT, position INT,
    depends_on_block_id INT, name TEXT, reviewed BOOLEAN DEFAULT TRUE, priority INT DEFAULT 0,
    project_id INT);
CREATE TABLE knowledge_block_projects (block_id INT, project_id INT, PRIMARY KEY (block_id, project_id));
CREATE TABLE knowledge_concept_projects (concept_id INT, project_id INT, PRIMARY KEY (concept_id, project_id));
"""


@unittest.skipUnless(os.getenv("TEST_DATABASE_URL"), "set TEST_DATABASE_URL to run against Postgres")
class ReviewApiIntegrationTests(unittest.TestCase):
    """End-to-end over a throwaway Postgres database (tables are dropped!)."""

    @classmethod
    def setUpClass(cls):
        import psycopg2
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        from routers import intel

        real_connect = psycopg2.connect
        url = os.environ["TEST_DATABASE_URL"]
        cls._patch = patch("psycopg2.connect", lambda *a, **k: real_connect(url))
        cls._patch.start()
        conn = real_connect(url)
        conn.cursor().execute(BASE_SCHEMA)
        conn.commit()
        conn.close()
        intel_review.migrate()
        app = FastAPI()
        app.include_router(intel.router)
        app.include_router(intel_review.router)
        cls.c = TestClient(app)

    @classmethod
    def tearDownClass(cls):
        cls._patch.stop()

    def ok(self, res, code=200):
        self.assertEqual(res.status_code, code, res.text)
        return res.json()

    @patch.dict(os.environ, {"OPENAI_API_KEY": ""})
    def test_related_cards_are_shown_and_identical_new_cards_are_not_added(self):
        import psycopg2
        from psycopg2.extras import RealDictCursor

        conn = psycopg2.connect()
        cur = conn.cursor(cursor_factory=RealDictCursor)
        cur.execute("INSERT INTO knowledge_concepts (name) VALUES ('Related'), ('Unrelated') RETURNING id")
        concept, other_concept = [row["id"] for row in cur.fetchall()]
        blocks = []
        for cid in (concept, concept, concept, other_concept):
            cur.execute("""INSERT INTO knowledge_blocks (concept_id, content, position)
                           VALUES (%s, 'A study note', %s) RETURNING id""", (cid, len(blocks)))
            blocks.append(cur.fetchone()["id"])
        first, second, third, unrelated = blocks
        cur.execute("""INSERT INTO knowledge_card (block_id, card_key, kind, source, status, prompt_md, answer_md)
                       VALUES (%s, 'first', 'qa', 'llm', 'active', 'What is it?', 'An answer'),
                              (%s, 'suspended', 'qa', 'llm', 'suspended', 'Suspended question', 'Hidden'),
                              (%s, 'other', 'qa', 'llm', 'active', 'Other concept question', 'Other answer'),
                              (%s, %s, 'qa', 'llm', 'active', 'What is it?', 'An answer')""",
                    (first, first, unrelated, second, intel_cards.llm_card_key("What is it?")))
        for bid in (second, third):
            cur.execute("""INSERT INTO knowledge_card_job (block_id, status, not_before, priority)
                           VALUES (%s, 'pending', NOW(), 10)""", (bid,))
        first_job = intel_review._claim_job(cur, "test")
        second_job = intel_review._claim_job(cur, "test")
        self.assertEqual(first_job["block_id"], second)
        self.assertEqual(first_job["related_cards"], [{"question": "What is it?", "answer": "An answer"}])
        self.assertIn("Q: What is it?\n  A: An answer", first_job["prompt"])
        result = intel_review._store_result(cur, first_job["id"], [
            {"question": "What is it?", "answer": "An answer"},
            {"question": "A different fact?", "answer": "A different answer"},
        ])
        self.assertEqual((result["created"], result["kept"], result["retired"]), (1, 1, 0))
        result = intel_review._store_result(cur, second_job["id"], [
            {"question": "  A DIFFERENT FACT? ", "answer": " a different   answer "},
            {"question": "What is it?", "answer": "A distinct answer"},
        ])
        self.assertEqual((result["created"], result["kept"]), (1, 0))
        cur.execute("SELECT prompt_md, answer_md FROM knowledge_card WHERE block_id = %s", (third,))
        self.assertEqual([dict(row) for row in cur.fetchall()],
                         [{"prompt_md": "What is it?", "answer_md": "A distinct answer"}])
        conn.rollback()
        conn.close()

    def test_concurrent_generations_do_not_create_identical_cards(self):
        import psycopg2
        from concurrent.futures import ThreadPoolExecutor
        from psycopg2.extras import RealDictCursor

        conn = psycopg2.connect()
        cur = conn.cursor()
        cur.execute("INSERT INTO knowledge_concepts (name) VALUES ('Concurrent') RETURNING id")
        concept = cur.fetchone()[0]
        jobs = []
        for _ in range(2):
            cur.execute("INSERT INTO knowledge_blocks (concept_id, content) VALUES (%s, 'note') RETURNING id",
                        (concept,))
            block = cur.fetchone()[0]
            cur.execute("""INSERT INTO knowledge_card_job (block_id, status)
                           VALUES (%s, 'in_progress') RETURNING id""", (block,))
            jobs.append(cur.fetchone()[0])
        conn.commit()
        def finish(job_id):
            db = psycopg2.connect()
            try:
                result = intel_review._store_result(db.cursor(cursor_factory=RealDictCursor), job_id,
                                                     [{"question": "Same question?", "answer": "Same answer"}])
                db.commit()
                return result["created"]
            finally:
                db.close()
        with ThreadPoolExecutor(max_workers=2) as pool:
            self.assertEqual(sum(pool.map(finish, jobs)), 1)
        cur.execute("""SELECT count(*) FROM knowledge_card k JOIN knowledge_blocks b ON b.id = k.block_id
                       WHERE b.concept_id = %s""", (concept,))
        self.assertEqual(cur.fetchone()[0], 1)
        cur.execute("DELETE FROM knowledge_blocks WHERE concept_id = %s", (concept,))
        cur.execute("DELETE FROM knowledge_concepts WHERE id = %s", (concept,))
        conn.commit()
        conn.close()

    def test_generation_preserves_agent_cards_and_avoids_same_block_duplicates(self):
        import psycopg2
        from psycopg2.extras import RealDictCursor

        conn = psycopg2.connect()
        cur = conn.cursor(cursor_factory=RealDictCursor)
        cur.execute("INSERT INTO knowledge_concepts (name) VALUES ('Agent cards') RETURNING id")
        concept = cur.fetchone()["id"]
        cur.execute("INSERT INTO knowledge_blocks (concept_id, content) VALUES (%s, 'note') RETURNING id", (concept,))
        block = cur.fetchone()["id"]
        cur.execute("""INSERT INTO knowledge_card (block_id, card_key, kind, source, status, prompt_md, answer_md)
                       VALUES (%s, 'agent-1', 'qa', 'agent', 'active', 'Question?', 'Answer')""", (block,))
        cur.execute("INSERT INTO knowledge_card_job (block_id, status) VALUES (%s, 'in_progress') RETURNING id", (block,))
        job = cur.fetchone()["id"]
        result = intel_review._store_result(cur, job, [
            {"question": " question? ", "answer": "ANSWER"},
            {"question": "Another?", "answer": "Another answer"},
        ])
        self.assertEqual((result["created"], result["retired"]), (1, 0))
        cur.execute("SELECT source, status, prompt_md FROM knowledge_card WHERE block_id = %s ORDER BY source", (block,))
        self.assertEqual([tuple(row.values()) for row in cur.fetchall()],
                         [("agent", "active", "Question?"), ("llm", "active", "Another?")])
        conn.rollback()
        conn.close()

    @patch.dict(os.environ, {"OPENAI_API_KEY": ""})
    def test_full_review_flow(self):
        c = self.c
        root = self.ok(c.post("/knowledge/concepts/new", json={"name": "Estadística"}))["id"]
        child = self.ok(c.post("/knowledge/concepts/new", json={"name": "Varianza", "parent_concept_id": root}))["id"]
        base = self.ok(c.post("/knowledge/block/new", json={
            "concept_id": root, "block_type": "definition",
            "content": "# Media\nLa media es {{c1::$\\frac{1}{n}\\sum x_i$}}."}))["id"]
        b = self.ok(c.post("/knowledge/block/new", json={
            "concept_id": child, "block_type": "definition",
            "content": "# Varianza\nEs {{c1::la media de los cuadrados}} y {{c2::σ²}}.\n\n"
                       ":::card {#raiz}\n¿Raíz de la varianza?\n---\nDesviación típica\n:::"}))["id"]
        self.ok(c.put(f"/knowledge/block/{b}/relations", json={"depends_on_block_id": base}))

        cards = self.ok(c.get("/knowledge/cards", params={"block_id": b}))
        self.assertEqual({x["card_key"] for x in cards}, {"c1", "c2", "q-raiz"})

        # Prerequisite gating: child block's new cards wait for the base block.
        q = self.ok(c.get("/knowledge/review/queue"))
        self.assertEqual([x["block_id"] for x in q["cards"]], [base])
        self.assertEqual(set(q["cards"][0]["intervals"]), {"1", "2", "3", "4"})

        g = self.ok(c.post(f"/knowledge/review/cards/{q['cards'][0]['id']}/grade", json={"rating": 3}))
        self.assertTrue(g["requeue"])  # learning step: due again within minutes
        # Still learning: the dependent block stays gated.
        self.assertEqual(self.ok(c.get("/knowledge/review/queue"))["cards"], [])
        self.ok(c.post(f"/knowledge/review/cards/{g['id']}/grade", json={"rating": 3}))
        q = self.ok(c.get("/knowledge/review/queue"))
        self.assertEqual({x["block_id"] for x in q["cards"]}, {b})
        self.ok(c.post("/knowledge/review/cards/1/grade", json={"rating": 7}), 400)

        # Editing the block: removed cloze is orphaned, history of the rest kept.
        self.ok(c.put(f"/knowledge/block/{b}", json={"content": "# Varianza\nEs {{c1::la media de los cuadrados}}."}))
        status = {x["card_key"]: x["status"] for x in self.ok(c.get("/knowledge/cards", params={"block_id": b}))}
        self.assertEqual(status, {"c1": "active", "c2": "orphaned", "q-raiz": "orphaned"})

        # Whole-block enrollment over a concept subtree, idempotent.
        self.assertEqual(self.ok(c.post("/knowledge/review/enroll", json={"concept_id": root}))["enrolled"], 2)
        self.assertEqual(self.ok(c.post("/knowledge/review/enroll", json={"concept_id": root}))["enrolled"], 0)

        # Blocks got automatic (debounced) jobs; "generate" makes one ready now, without duplicates.
        self.assertIsNone(self.ok(c.post("/knowledge/review/worker/claim", json={}))["job"])
        self.assertEqual(self.ok(c.post("/knowledge/cards/generate", json={"block_ids": [b]}))["enqueued"], 1)
        self.assertEqual(self.ok(c.post("/knowledge/cards/generate", json={"block_ids": [b]}))["enqueued"], 1)
        job = self.ok(c.post("/knowledge/review/worker/claim", json={"worker_id": "t"}))["job"]
        self.assertEqual(job["block_id"], b)
        self.assertNotIn("{{c1::", job["content"])
        self.assertIn("OTHER CARDS", job["prompt"])
        self.assertIn("flashcards", job["system_prompt"])
        self.assertIsNone(self.ok(c.post("/knowledge/review/worker/claim", json={}))["job"])
        res = self.ok(c.post(f"/knowledge/review/worker/jobs/{job['id']}/result",
                             json={"cards": [{"question": "¿Qué mide?", "answer": "Dispersión"}]}))
        self.assertEqual(res["created"], 1)
        self.assertEqual(self.ok(c.get("/knowledge/cards", params={"status": "pending"})), [])
        ai = [x for x in self.ok(c.get("/knowledge/cards", params={"block_id": b})) if x["source"] == "llm"]
        self.assertEqual([x["status"] for x in ai], ["active"])  # no approval step

        stats = self.ok(c.get("/knowledge/review/stats"))
        self.assertEqual(stats["reviewed_today"], 2)
        self.assertEqual(stats["pending"], 0)
        mastery = {m["concept_id"]: m for m in self.ok(c.get("/knowledge/review/mastery"))}
        self.assertIsNotNone(mastery[root]["retrievability"])
        self.assertIsNone(mastery[child]["retrievability"])

        self.ok(c.put("/knowledge/review/settings", json={"new_per_day": 0}))
        self.assertEqual(self.ok(c.get("/knowledge/review/queue"))["new_today_remaining"], 0)
        self.ok(c.put("/knowledge/review/settings", json={"desired_retention": 2}), 400)

        # Deleting the concept tree cascades to cards and jobs.
        self.ok(c.delete(f"/knowledge/concepts/{root}"))
        self.assertEqual(self.ok(c.get("/knowledge/cards")), [])

    def test_welfare_memory_score(self):
        import psycopg2
        from datetime import date, timedelta
        from routers import welfare
        from routers.tz import local_today

        db = psycopg2.connect()
        cur = db.cursor()
        cur.execute("INSERT INTO knowledge_concepts (name) VALUES ('Mem') RETURNING id")
        cid = cur.fetchone()[0]
        cur.execute("INSERT INTO knowledge_blocks (concept_id, block_type, content) VALUES (%s, 'x', 'y') RETURNING id", (cid,))
        bid = cur.fetchone()[0]
        cards = []
        for key in ("m1", "m2", "m3"):
            cur.execute("INSERT INTO knowledge_card (block_id, card_key, kind, source) VALUES (%s, %s, 'qa', 'parsed') RETURNING id",
                        (bid, key))
            cards.append(cur.fetchone()[0])
        today = local_today()
        noon = lambda d: f"{d.isoformat()} 12:00 Europe/Amsterdam"
        log = "INSERT INTO knowledge_review_log (card_id, rating, reviewed_at, scheduled_days) VALUES (%s, 3, %s::timestamptz, %s)"
        cur.execute(log, (cards[0], noon(today - timedelta(days=3)), 2))   # due yesterday, never reviewed again
        cur.execute(log, (cards[1], noon(today - timedelta(days=3)), 3))   # due today
        cur.execute(log, (cards[1], noon(today), 5))                       # ...and reviewed today
        cur.execute(log, (cards[2], noon(today - timedelta(days=3)), 30))  # not due yet
        db.commit()

        score = lambda d: welfare._calc_memory_score(cur, d)
        self.assertEqual(score(today - timedelta(days=1))["details"], {"due": 1, "reviewed": 0})
        self.assertEqual(score(today - timedelta(days=1))["score"], 0)
        self.assertEqual(score(today)["details"], {"due": 2, "reviewed": 1})
        self.assertEqual(score(today)["score"], 50)
        self.assertEqual(score(today - timedelta(days=10))["score"], 100)  # nothing due
        self.assertAlmostEqual(sum(welfare.WEIGHTS.values()), 1.0)
        cur.execute("DELETE FROM knowledge_blocks WHERE id = %s", (bid,))
        cur.execute("DELETE FROM knowledge_concepts WHERE id = %s", (cid,))
        db.commit()
        db.close()

    @patch.dict(os.environ, {"OPENAI_API_KEY": ""})
    def test_ai_managed_cards(self):
        import psycopg2
        c = self.c
        db = psycopg2.connect()
        sql = lambda q, *a: (db.cursor().execute(q, a), db.commit())
        claim = lambda: self.ok(c.post("/knowledge/review/worker/claim", json={"worker_id": "mac"}))["job"]
        result = lambda job, cards: self.ok(c.post(f"/knowledge/review/worker/jobs/{job['id']}/result",
                                                   json={"cards": cards}))
        ready = lambda: sql("UPDATE knowledge_card_job SET not_before = NOW() - INTERVAL '1 minute' WHERE status = 'pending'")
        ai_cards = lambda bid: {x["prompt_md"]: x["status"] for x in self.ok(c.get("/knowledge/cards", params={"block_id": bid}))
                                if x["source"] == "llm"}

        cid = self.ok(c.post("/knowledge/concepts/new", json={"name": "Auto"}))["id"]
        bid = self.ok(c.post("/knowledge/block/new", json={
            "concept_id": cid, "block_type": "definition", "content": "# Entropía\nMide la incertidumbre."}))["id"]
        # Saving schedules a debounced job; further edits only push it back.
        self.assertEqual(self.ok(c.get("/knowledge/cards/jobs"))["counts"].get("scheduled"), 1)
        self.ok(c.put(f"/knowledge/block/{bid}", json={"content": "# Entropía\nMide la incertidumbre (bits)."}))
        self.assertEqual(self.ok(c.get("/knowledge/cards/jobs"))["counts"].get("scheduled"), 1)
        self.assertIsNone(claim())

        ready()
        job = claim()
        self.assertEqual(job["current_cards"], [])
        r = result(job, [{"question": "¿Qué mide la entropía?", "answer": "La incertidumbre"},
                         {"question": "¿En qué unidades?", "answer": "Bits"}])
        self.assertEqual((r["created"], r["kept"], r["retired"]), (2, 0, 0))

        # Post-it-only changes don't trigger a regeneration; real edits do.
        self.ok(c.put(f"/knowledge/block/{bid}", json={
            "content": ":::note\nrepasar\n:::\n# Entropía\nMide la incertidumbre (bits)."}))
        self.assertIsNone(self.ok(c.get("/knowledge/cards/jobs"))["counts"].get("scheduled"))
        self.ok(c.put(f"/knowledge/block/{bid}", json={"content": "# Entropía\nMide la incertidumbre en nats."}))
        ready()
        job = claim()
        self.assertEqual(len(job["current_cards"]), 2)
        self.assertIn("¿En qué unidades?", job["prompt"])
        r = result(job, [{"question": "¿Qué mide la entropía?", "answer": "La incertidumbre"},
                         {"question": "¿Qué unidad usa el logaritmo natural?", "answer": "Nats"}])
        self.assertEqual((r["created"], r["kept"], r["retired"]), (1, 1, 1))
        self.assertEqual(ai_cards(bid), {"¿Qué mide la entropía?": "active", "¿En qué unidades?": "retired",
                                         "¿Qué unidad usa el logaritmo natural?": "active"})

        # An empty generation never wipes the existing cards.
        self.ok(c.post("/knowledge/cards/generate", json={"block_ids": [bid]}))
        self.assertEqual(result(claim(), [])["retired"], 0)

        # A leech is sent back to the LLM right away to be rewritten.
        card = next(x for x in self.ok(c.get("/knowledge/cards", params={"block_id": bid}))
                    if x["prompt_md"] == "¿Qué mide la entropía?")
        sql("""UPDATE knowledge_card SET state = 2, step = NULL, stability = 10, difficulty = 5, reps = 8,
               lapses = 5, last_review = NOW() - INTERVAL '10 days', due = NOW() WHERE id = %s""", card["id"])
        self.assertTrue(self.ok(c.post(f"/knowledge/review/cards/{card['id']}/grade", json={"rating": 1}))["leech"])
        job = claim()
        self.assertEqual(job["failed_cards"], ["¿Qué mide la entropía?"])
        result(job, [{"question": "¿Qué cuantifica la entropía de Shannon?", "answer": "La incertidumbre media"}])
        self.assertEqual(ai_cards(bid)["¿Qué mide la entropía?"], "retired")

        # Blocks that never got AI cards are queued on startup (idempotent).
        other = self.ok(c.post("/knowledge/block/new", json={
            "concept_id": cid, "block_type": "definition", "content": "# Otro\nTexto."}))["id"]
        sql("DELETE FROM knowledge_card_job WHERE block_id = %s", other)
        cur = db.cursor()
        self.assertEqual(intel_review.backfill_jobs(cur), 1)
        self.assertEqual(intel_review.backfill_jobs(cur), 0)
        db.commit()
        sql("DELETE FROM knowledge_blocks WHERE concept_id = %s", cid)
        sql("DELETE FROM knowledge_concepts WHERE id = %s", cid)
        db.close()

    @patch.dict(os.environ, {"OPENAI_API_KEY": "sk-test"})
    def test_openai_fallback_when_local_worker_offline(self):
        import psycopg2
        c = self.c
        db = psycopg2.connect()
        db.cursor().execute("DELETE FROM knowledge_worker_heartbeat")
        db.commit()
        cid = self.ok(c.post("/knowledge/concepts/new", json={"name": "Fallback"}))["id"]
        b1, b2 = (self.ok(c.post("/knowledge/block/new", json={
            "concept_id": cid, "block_type": "definition", "content": f"# B{i}\nTexto {i}."}))["id"] for i in (1, 2))
        fake = {"cards": [{"question": "¿Pregunta?", "answer": "Respuesta"}]}

        with patch("routers.intel_review.openai_cards", return_value=fake) as llm:
            # Mac offline: the backend drains the queue itself (background task).
            r = self.ok(c.post("/knowledge/cards/generate", json={"block_ids": [b1]}))
            self.assertEqual(r["provider"], "openai")
            self.assertEqual(llm.call_count, 1)
            self.assertIn("Texto 1", llm.call_args.args[1])
            cards = self.ok(c.get("/knowledge/cards", params={"block_id": b1, "status": "active"}))
            self.assertEqual([x["source"] for x in cards], ["llm"])

            # Mac online (recent claim): jobs stay for the local worker.
            self.assertEqual(self.ok(c.post("/knowledge/review/worker/claim", json={"worker_id": "mac"}))["job"], None)
            r = self.ok(c.post("/knowledge/cards/generate", json={"block_ids": [b2]}))
            self.assertEqual(r["provider"], "local")
            jobs = self.ok(c.get("/knowledge/cards/jobs"))
            self.assertTrue(jobs["worker_online"])
            self.assertEqual(jobs["counts"].get("pending"), 1)
            self.assertEqual(llm.call_count, 1)

            # Mac goes away with work pending: the status poll hands it to OpenAI.
            db.cursor().execute("UPDATE knowledge_worker_heartbeat SET last_seen = NOW() - INTERVAL '1 hour'")
            db.commit()
            jobs = self.ok(c.get("/knowledge/cards/jobs"))
            self.assertFalse(jobs["worker_online"])
            self.assertEqual(llm.call_count, 2)
            self.assertEqual(self.ok(c.get("/knowledge/cards/jobs"))["counts"].get("pending"), None)

        with patch("routers.intel_review.openai_cards", side_effect=RuntimeError("quota")):
            db.cursor().execute("DELETE FROM knowledge_worker_heartbeat")
            db.commit()
            self.ok(c.post("/knowledge/cards/generate", json={"block_ids": [b2]}))
            failures = self.ok(c.get("/knowledge/cards/jobs"))["recent_failures"]
            self.assertIn("openai: quota", failures[0]["error"])

        self.ok(c.post("/knowledge/review/worker/claim", json={"worker_id": "openai"}), 400)

        # Background scheduler: nobody opens the dashboard and the Mac is off.
        db.cursor().execute("DELETE FROM knowledge_worker_heartbeat")
        db.commit()
        b3 = self.ok(c.post("/knowledge/block/new", json={
            "concept_id": cid, "block_type": "definition", "content": "# B3\nTexto 3."}))["id"]
        db.cursor().execute("UPDATE knowledge_card_job SET not_before = NOW() WHERE block_id = %s", (b3,))
        db.commit()
        with patch("routers.intel_review.openai_cards", return_value=fake) as llm:
            self.assertEqual(intel_review.autogen_tick(), 1)
            self.assertEqual(llm.call_count, 1)
            self.assertEqual(intel_review.autogen_tick(), 0)  # nothing ready
        with patch.dict(os.environ, {"OPENAI_API_KEY": ""}):
            db.cursor().execute("UPDATE knowledge_card_job SET status = 'pending', not_before = NOW() WHERE block_id = %s", (b3,))
            db.commit()
            self.assertEqual(intel_review.autogen_tick(), 0)  # no key: wait for the Mac
        db.close()


if __name__ == "__main__":
    unittest.main()

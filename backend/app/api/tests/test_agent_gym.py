import json
import os
import unittest
from datetime import timedelta
from unittest.mock import patch

from psycopg2.extras import RealDictCursor
from tests.agent_support import AgentDBTestCase, ScriptedLLM, call

from agent.brain import llm as brain_llm
from agent.brain import session as brain_session
from agent.brain.tooling import ToolError
from routers import gym
from routers.tz import local_today


@unittest.skipUnless(os.getenv("TEST_DATABASE_URL"), "set TEST_DATABASE_URL to run against isolated Postgres")
class AgentGymTests(AgentDBTestCase):
    """Uses a disposable database: the shared fixture and these tests drop tables."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cur = cls.db.cursor()
        cur.execute("""
            DROP TABLE IF EXISTS gym_log_set, gym_log_exercise, gym_log_session,
                                 gym_routine_exercise, gym_routine CASCADE;
            CREATE TABLE gym_routine (id SERIAL PRIMARY KEY, routine TEXT NOT NULL, status TEXT, reason TEXT);
            CREATE TABLE gym_routine_exercise (id SERIAL PRIMARY KEY, routine_id INT REFERENCES gym_routine,
                exercise TEXT NOT NULL, series TEXT, reps TEXT, position INT, weekday INT);
            CREATE TABLE gym_log_session (id SERIAL PRIMARY KEY, date DATE NOT NULL, routine_id INT REFERENCES gym_routine,
                duration_minutes INT, feeling TEXT, notes TEXT);
            CREATE TABLE gym_log_exercise (id SERIAL PRIMARY KEY, log_session_id INT REFERENCES gym_log_session,
                routine_exercise_id INT REFERENCES gym_routine_exercise, position INT, notes TEXT,
                UNIQUE (log_session_id, routine_exercise_id));
            CREATE TABLE gym_log_set (id SERIAL PRIMARY KEY, exercise_log_id INT REFERENCES gym_log_exercise,
                set_number INT, weight NUMERIC, reps INT, rir INT, notes TEXT, UNIQUE (exercise_log_id, set_number));
        """)
        cls.db.commit()

    def setUp(self):
        self.sql("""TRUNCATE gym_log_set, gym_log_exercise, gym_log_session, gym_routine_exercise,
                    gym_routine RESTART IDENTITY CASCADE""")
        self.sql("DELETE FROM agent_action")
        routine = self.sql("INSERT INTO gym_routine (routine, status) VALUES ('Pull', 'active') RETURNING id")[0][0]
        self.exercise = self.sql("""INSERT INTO gym_routine_exercise (routine_id, exercise, series, reps, position)
                                    VALUES (%s, 'Lat pulldown', '5', '10', 1) RETURNING id""", routine)[0][0]
        self.routine = routine

    def run_tool(self, name, **args):
        cur = self.db.cursor(cursor_factory=RealDictCursor)
        try:
            result = brain_session.execute_tool(cur, name, args, {"writes": 0})
            self.db.commit()
            return result
        except Exception:
            self.db.rollback()
            raise

    def test_find_exercises_and_record_sets_visible_in_gym(self):
        catalog = self.run_tool("gym_exercises", query="pulldown")
        self.assertEqual(catalog["exercises"][0]["routine_exercise_id"], self.exercise)
        self.assertEqual(self.run_tool("gym_history")["entries"], [])
        result = self.run_tool("log_gym_sets", routine_exercise_id=self.exercise,
                               sets=[{"set_number": i, "weight": 40, "reps": 10} for i in range(1, 6)])
        session = gym.get_today_session()
        self.assertEqual(session["id"], result["session_id"])
        self.assertEqual(session["exercises"][0]["routine_exercise_id"], self.exercise)
        recorded = gym.get_exercise_sets(result["exercise_log_id"])["sets"]
        self.assertEqual([(s["set_number"], s["weight"], s["reps"]) for s in recorded],
                         [(i, 40, 10) for i in range(1, 6)])
        page = self.run_tool("gym_history", date=local_today().isoformat(), limit=2)
        self.assertEqual(len(page["entries"]), 2)
        self.assertEqual(page["next_offset"], 2)
        self.assertEqual(len(self.run_tool("gym_history", date=local_today().isoformat(),
                                          limit=2, offset=2)["entries"]), 2)
        self.ok(self.c.post(f"/agent/actions/{result['action_id']}/undo"))
        self.assertEqual(self.sql("SELECT COUNT(*) FROM gym_log_session")[0][0], 0)

    def test_duplicate_set_rolls_back_whole_call_and_preserves_manual_changes(self):
        first = self.run_tool("log_gym_sets", routine_exercise_id=self.exercise,
                              sets=[{"set_number": 1, "weight": 40, "reps": 10}])
        with self.assertRaisesRegex(ToolError, "already exists"):
            self.run_tool("log_gym_sets", routine_exercise_id=self.exercise,
                          sets=[{"set_number": 2, "reps": 8}, {"set_number": 1, "reps": 10}])
        self.assertEqual(self.sql("SELECT set_number FROM gym_log_set ORDER BY set_number"), [(1,)])
        self.sql("INSERT INTO gym_log_set (exercise_log_id, set_number, reps) VALUES (%s, 2, 8)",
                 first["exercise_log_id"])
        self.ok(self.c.post(f"/agent/actions/{first['action_id']}/undo"))
        self.assertEqual(self.sql("SELECT set_number, reps FROM gym_log_set"), [(2, 8)])
        self.assertEqual(self.sql("SELECT COUNT(*) FROM gym_log_session")[0][0], 1)

    def test_undo_rejects_edited_set(self):
        result = self.run_tool("log_gym_sets", routine_exercise_id=self.exercise,
                               sets=[{"set_number": 1, "reps": 10}])
        self.sql("UPDATE gym_log_set SET reps = 9 WHERE id = %s", result["sets"][0]["id"])
        self.ok(self.c.post(f"/agent/actions/{result['action_id']}/undo"), 409)
        self.assertEqual(self.sql("SELECT reps FROM gym_log_set"), [(9,)])

    def test_undo_rejects_reassigned_exercise(self):
        result = self.run_tool("log_gym_sets", routine_exercise_id=self.exercise,
                               sets=[{"set_number": 1, "reps": 10}])
        other = self.sql("""INSERT INTO gym_routine_exercise (routine_id, exercise)
                            VALUES (%s, 'Other exercise') RETURNING id""", self.routine)[0][0]
        self.sql("UPDATE gym_log_exercise SET routine_exercise_id = %s WHERE id = %s",
                 other, result["exercise_log_id"])
        self.ok(self.c.post(f"/agent/actions/{result['action_id']}/undo"), 409)
        self.assertEqual(self.sql("SELECT reps FROM gym_log_set"), [(10,)])

    def test_chat_session_can_record_a_workout(self):
        self.sql("INSERT INTO agent_message (role, text) VALUES ('owner', %s)",
                 "I did five sets of ten reps at 40 kg on lat pulldown.")
        script = ScriptedLLM([
            {"content": None, "tool_calls": [call("gym_exercises", query="pulldown"), call("gym_history")]},
            {"content": None, "tool_calls": [call("log_gym_sets", routine_exercise_id=self.exercise,
                                                 sets=[{"set_number": i, "weight": 40, "reps": 10}
                                                       for i in range(1, 6)])]},
            {"content": None, "tool_calls": [call("reply", text="Workout recorded."),
                                            call("finish", summary="Workout recorded.")]},
        ])
        with patch.object(brain_llm, "chat", script):
            session = brain_session.run_session(force=True, trigger="chat")
        self.assertEqual(session["status"], "done")
        result = json.loads(self.sql("""SELECT result FROM agent_session_step
                                       WHERE session_id = %s AND tool = 'log_gym_sets'""",
                                    session["session_id"])[0][0])
        self.assertTrue(result["ok"])
        self.assertEqual(self.sql("SELECT COUNT(*) FROM gym_log_set")[0][0], 5)

    def test_reuses_latest_session_and_rejects_invalid_input(self):
        other = self.sql("INSERT INTO gym_routine (routine) VALUES ('Other') RETURNING id")[0][0]
        session = self.sql("INSERT INTO gym_log_session (date, routine_id) VALUES (%s, %s) RETURNING id",
                           local_today(), other)[0][0]
        result = self.run_tool("log_gym_sets", routine_exercise_id=self.exercise,
                               sets=[{"set_number": 1, "reps": 10}])
        self.assertEqual(result["session_id"], session)
        self.ok(self.c.post(f"/agent/actions/{result['action_id']}/undo"))
        self.assertEqual(self.sql("SELECT id FROM gym_log_session"), [(session,)])
        for args in ({"sets": [{"set_number": 1, "weight": -1}]},
                     {"sets": [{"set_number": 1}]},
                     {"sets": [{"set_number": 1, "reps": 3}], "date": (local_today() + timedelta(days=1)).isoformat()}):
            with self.subTest(args=args), self.assertRaises(ToolError):
                self.run_tool("log_gym_sets", routine_exercise_id=self.exercise, **args)
        self.assertEqual(self.sql("SELECT COUNT(*) FROM gym_log_set")[0][0], 0)

import os
import unittest
from unittest.mock import patch

import psycopg2
from psycopg2.extras import RealDictCursor
from tests.agent_support import AgentDBTestCase, ScriptedLLM, call

from agent.brain import llm as brain_llm
from agent.brain import session as brain_session
from agent.brain.tooling import ToolError, ctx
from routers import pomodoro
from routers.tz import local_today


@unittest.skipUnless(os.getenv("TEST_DATABASE_URL"), "set TEST_DATABASE_URL to run against isolated Postgres")
class AgentActionsTests(AgentDBTestCase):
    """Uses a disposable database; fixture setup drops and recreates tables."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cur = cls.db.cursor()
        cur.execute("""
            ALTER TABLE projects ADD COLUMN type TEXT DEFAULT 'project';
            DROP TABLE IF EXISTS pomodoro_focus_log, pomodoro_focus_now, pomodoro_expectation,
                pomodoro_event, pomodoro_log, gym_log_set, gym_log_exercise, calories_mealtrack,
                calories_menu, mental_log, weight_log, shopping_list, shopping_food, shopping_others CASCADE;
            CREATE TABLE pomodoro_log (id SERIAL PRIMARY KEY, start_time TIMESTAMPTZ, end_time TIMESTAMPTZ, status TEXT);
            CREATE TABLE pomodoro_event (id SERIAL PRIMARY KEY, pomodoro_id INT, type TEXT, started TIMESTAMPTZ,
                finished TIMESTAMPTZ, remaining_seconds INT);
            CREATE TABLE pomodoro_focus_now (pomodoro_id INT, ref_type TEXT, ref_id INT, since TIMESTAMPTZ);
            CREATE TABLE pomodoro_focus_log (id SERIAL PRIMARY KEY, pomodoro_id INT, ref_type TEXT, ref_id INT,
                started TIMESTAMPTZ, finished TIMESTAMPTZ);
            CREATE TABLE pomodoro_expectation (pomodoro_id INT, ref_type TEXT, ref_id INT, weight INT, details TEXT);
            CREATE TABLE calories_menu (id SERIAL PRIMARY KEY, name TEXT, weekday INT, occurrence TEXT,
                UNIQUE(weekday, occurrence));
            CREATE TABLE calories_mealtrack (date DATE, occurrence TEXT, completed BOOLEAN, UNIQUE(date, occurrence));
            CREATE TABLE shopping_list (item TEXT);
            CREATE TABLE shopping_food (item TEXT, active BOOLEAN);
            CREATE TABLE shopping_others (item TEXT, active BOOLEAN);
            CREATE TABLE gym_log_exercise (id SERIAL PRIMARY KEY);
            CREATE TABLE gym_log_set (id SERIAL PRIMARY KEY, exercise_log_id INT REFERENCES gym_log_exercise,
                set_number INT, weight NUMERIC, reps INT, rir INT, notes TEXT, UNIQUE(exercise_log_id, set_number));
        """)
        cls.db.commit()

    def setUp(self):
        self.sql("""TRUNCATE pomodoro_focus_log, pomodoro_focus_now, pomodoro_expectation, pomodoro_event,
                    pomodoro_log, calories_menu, calories_mealtrack, shopping_list, shopping_food, shopping_others,
                    gym_log_set, gym_log_exercise RESTART IDENTITY CASCADE""")
        self.sql("DROP TABLE IF EXISTS mental_log, weight_log")
        self.sql("DELETE FROM agent_action")

    def run_tool(self, tool, **args):
        cur = self.db.cursor(cursor_factory=RealDictCursor)
        try:
            with patch.dict(ctx, {"trigger": "chat", "owner_messages": ["Do the requested action"]}, clear=True):
                result = brain_session.execute_tool(cur, tool, args, {"writes": 0})
            self.db.commit()
            return result
        except Exception:
            self.db.rollback()
            raise

    def undo(self, result, code=200):
        return self.ok(self.c.post(f"/agent/actions/{result['action_id']}/undo"), code)

    def test_pomodoro_lifecycle_is_visible_to_existing_router(self):
        project = self.sql("INSERT INTO projects (name, type) VALUES ('Test', 'project') RETURNING id")[0][0]
        result = self.run_tool("start_pomodoro", project_id=project)
        current = pomodoro.current_pomodoro()
        self.assertEqual((current["pomodoro_id"], current["active_type"]), (result["pomodoro_id"], "study"))
        self.assertEqual(current["focus_now"]["ref_id"], project)
        with self.assertRaisesRegex(ToolError, "already active"):
            self.run_tool("start_pomodoro")
        self.run_tool("change_pomodoro_state", target="rest")
        self.assertEqual(pomodoro.current_pomodoro()["active_type"], "rest")
        self.run_tool("change_pomodoro_focus")
        self.assertEqual(pomodoro.current_pomodoro()["focus_now"]["ref_type"], "manual")
        self.run_tool("change_pomodoro_state", target="study")
        self.run_tool("end_pomodoro")
        self.assertIsNone(pomodoro.current_pomodoro())
        self.assertEqual(self.sql("SELECT status FROM pomodoro_log WHERE id = %s", result["pomodoro_id"]), [("ended",)])
        self.undo(result, 409)

    def test_pomodoro_custom_durations_and_defaults(self):
        started = self.run_tool("start_pomodoro", study_seconds=1500, rest_seconds=300)
        current = pomodoro.current_pomodoro()
        self.assertEqual((started["study_seconds"], started["rest_seconds"]), (1500, 300))
        self.assertTrue(1498 <= current["study_remaining"] <= 1500)
        self.assertEqual(current["rest_remaining"], 300)
        self.run_tool("change_pomodoro_state", target="rest")
        self.assertTrue(298 <= pomodoro.current_pomodoro()["rest_remaining"] <= 300)
        self.run_tool("end_pomodoro")
        default = self.run_tool("start_pomodoro")
        self.assertEqual((default["study_seconds"], default["rest_seconds"]), (10800, 1800))

    def test_change_remaining_time_preserves_elapsed_and_timer_state(self):
        self.run_tool("start_pomodoro", study_seconds=1500, rest_seconds=300)
        self.sql("""UPDATE pomodoro_event SET started = started - INTERVAL '100 seconds'
                    WHERE type = 'study' AND finished IS NULL""")
        original_start = self.sql("SELECT started FROM pomodoro_event WHERE type = 'study'")[0][0]
        changed = self.run_tool("change_pomodoro_time", target="study", operation="set", seconds=180)
        dashboard = pomodoro.current_pomodoro()
        self.assertTrue(178 <= dashboard["study_remaining"] <= 180)
        self.assertEqual(dashboard["rest_remaining"], 300)
        self.assertEqual(self.sql("SELECT started FROM pomodoro_event WHERE type = 'study'")[0][0], original_start)
        self.assertEqual(self.sql("SELECT COUNT(*) FROM pomodoro_event WHERE type = 'study'")[0][0], 1)
        self.undo(changed, 409)
        self.run_tool("change_pomodoro_time", target="study", operation="add", seconds=30)
        self.run_tool("change_pomodoro_time", target="study", operation="subtract", seconds=10)
        self.assertTrue(198 <= pomodoro.current_pomodoro()["study_remaining"] <= 200)
        self.run_tool("change_pomodoro_time", target="rest", operation="add", seconds=120)
        self.run_tool("change_pomodoro_time", target="rest", operation="subtract", seconds=60)
        self.assertEqual(self.run_tool("current_pomodoro")["remaining_seconds"]["rest"], 360)
        self.assertEqual(pomodoro.current_pomodoro()["active_type"], "study")
        self.run_tool("change_pomodoro_state", target="rest")
        self.assertTrue(358 <= pomodoro.current_pomodoro()["rest_remaining"] <= 360)
        self.run_tool("change_pomodoro_time", target="study", operation="set", seconds=0)
        self.assertEqual(pomodoro.current_pomodoro()["study_remaining"], 0)
        self.run_tool("change_pomodoro_time", target="study", operation="set", seconds=600)
        self.assertEqual(pomodoro.current_pomodoro()["study_remaining"], 600)
        self.run_tool("change_pomodoro_state", target="study")
        self.assertTrue(598 <= pomodoro.current_pomodoro()["study_remaining"] <= 600)

    def test_timer_duration_rejects_bad_input_without_changes(self):
        for value in (True, -1, 1.5, 2147483648):
            with self.subTest(value=value), self.assertRaises(ToolError):
                self.run_tool("start_pomodoro", study_seconds=value)
        with self.assertRaisesRegex(ToolError, "no Pomodoro"):
            self.run_tool("change_pomodoro_time", target="study", operation="set", seconds=10)
        self.run_tool("start_pomodoro", rest_seconds=300)
        for args in ({"target": "other", "operation": "set", "seconds": 1},
                     {"target": "rest", "operation": "subtract", "seconds": 301},
                     {"target": "rest", "operation": "add", "seconds": True},
                     {"target": "rest", "operation": "add", "seconds": 2147483647}):
            with self.subTest(args=args), self.assertRaises(ToolError):
                self.run_tool("change_pomodoro_time", **args)
        cur = self.db.cursor(cursor_factory=RealDictCursor)
        with patch.dict(ctx, {"trigger": "hourly"}, clear=True), self.assertRaises(ToolError):
            brain_session.execute_tool(cur, "change_pomodoro_time",
                                       {"target": "rest", "operation": "set", "seconds": 10}, {"writes": 0})
        self.db.rollback()
        self.assertEqual(pomodoro.current_pomodoro()["rest_remaining"], 300)

    def test_pomodoro_rejects_unprompted_and_missing_session(self):
        cur = self.db.cursor(cursor_factory=RealDictCursor)
        with patch.dict(ctx, {"trigger": "hourly"}, clear=True), self.assertRaises(ToolError):
            brain_session.execute_tool(cur, "start_pomodoro", {}, {"writes": 0})
        self.db.rollback()
        with self.assertRaisesRegex(ToolError, "no Pomodoro"):
            self.run_tool("end_pomodoro")
        self.assertEqual(self.sql("SELECT COUNT(*) FROM pomodoro_log")[0][0], 0)

    def test_pomodoro_current_supports_legacy_expectations(self):
        project = self.sql("INSERT INTO projects (name, type) VALUES ('Legacy', 'project') RETURNING id")[0][0]
        self.run_tool("start_pomodoro", project_id=project)
        self.sql("ALTER TABLE pomodoro_expectation DROP COLUMN details")
        try:
            current = self.run_tool("current_pomodoro")
            self.assertEqual(current["expectations"][0]["ref_id"], project)
            self.assertIsNone(current["expectations"][0]["details"])
        finally:
            self.sql("ALTER TABLE pomodoro_expectation ADD COLUMN details TEXT")

    def test_dashboard_timer_mutations_wait_for_agent_lock(self):
        self.run_tool("start_pomodoro")
        lock_cursor = self.db.cursor()
        lock_cursor.execute("SELECT id FROM pomodoro_log WHERE status = 'active' FOR UPDATE")
        other = psycopg2.connect(os.environ["TEST_DATABASE_URL"])
        try:
            cur = other.cursor()
            cur.execute("SET LOCAL lock_timeout = '200ms'")
            with self.assertRaises(psycopg2.errors.LockNotAvailable):
                pomodoro._active_pomodoro_id(cur)
        finally:
            other.rollback()
            other.close()
            self.db.rollback()

    def test_chat_session_can_start_timer_and_record_weight(self):
        self.sql("INSERT INTO agent_message (role, text) VALUES ('owner', %s)",
                 "Start a 25-minute Pomodoro with a 5-minute break and record my weight as 72 kg.")
        script = ScriptedLLM([
            {"content": None, "tool_calls": [call("current_pomodoro")]},
            {"content": None, "tool_calls": [call("start_pomodoro", study_seconds=1500, rest_seconds=300),
                                             call("log_weight", weight=72)]},
            {"content": None, "tool_calls": [call("reply", text="Done."),
                                            call("finish", summary="Started timer and recorded weight.")]},
        ])
        with patch.object(brain_llm, "chat", script):
            session = brain_session.run_session(force=True, trigger="chat")
        self.assertEqual(session["status"], "done")
        self.assertEqual(self.sql("SELECT status FROM pomodoro_log"), [("active",)])
        self.assertEqual(self.sql("SELECT remaining_seconds FROM pomodoro_event WHERE type = 'rest'"), [(300,)])
        self.assertEqual(self.sql("SELECT weight FROM weight_log"), [(72,)])

    def test_chat_session_can_adjust_a_paused_timer(self):
        self.run_tool("start_pomodoro", rest_seconds=300)
        self.sql("INSERT INTO agent_message (role, text) VALUES ('owner', %s)",
                 "Add five minutes to the break.")
        script = ScriptedLLM([
            {"content": None, "tool_calls": [call("current_pomodoro")]},
            {"content": None, "tool_calls": [call("change_pomodoro_time", target="rest",
                                                  operation="add", seconds=300)]},
            {"content": None, "tool_calls": [call("reply", text="Done."),
                                            call("finish", summary="Adjusted break.")]},
        ])
        with patch.object(brain_llm, "chat", script):
            session = brain_session.run_session(force=True, trigger="chat")
        self.assertEqual(session["status"], "done")
        current = pomodoro.current_pomodoro()
        self.assertEqual((current["active_type"], current["rest_remaining"]), ("study", 600))

    def test_weight_and_partial_wellbeing_with_safe_undo(self):
        weight = self.run_tool("log_weight", weight=72.4)
        self.assertEqual(float(self.sql("SELECT weight FROM weight_log")[0][0]), 72.4)
        self.undo(weight)
        self.assertEqual(self.sql("SELECT COUNT(*) FROM weight_log")[0][0], 0)
        first = self.run_tool("update_mental", sleep_hours=7, journal_note="Original")
        second = self.run_tool("update_mental", stress=4)
        entry = self.run_tool("mental_today")["entries"][0]
        self.assertEqual((entry["sleep_hours"], entry["stress"], entry["journal_note"]), (7, 4, "Original"))
        self.undo(second)
        self.assertIsNone(self.run_tool("mental_today")["entries"][0]["stress"])
        self.sql("UPDATE mental_log SET journal_note = 'Changed by owner'")
        self.undo(first, 409)
        self.assertEqual(self.sql("SELECT journal_note FROM mental_log"), [("Changed by owner",)])

    def test_menu_meal_and_shopping_changes_and_undo(self):
        with self.assertRaisesRegex(ToolError, "no meal is planned"):
            self.run_tool("set_meal_completion", occurrence="evening", completed=True)
        meal = self.run_tool("set_menu", weekday=0, occurrence="morning", operation="set", name="Oats")
        self.assertEqual(self.run_tool("health_menu")["menu"][0]["name"], "Oats")
        changed = self.run_tool("set_menu", weekday=0, occurrence="morning", operation="set", name="Eggs")
        self.undo(changed)
        self.assertEqual(self.sql("SELECT name FROM calories_menu"), [("Oats",)])
        planned = self.run_tool("set_menu", weekday=local_today().weekday(), occurrence="evening",
                                operation="set", name="Dinner")
        completed = self.run_tool("set_meal_completion", occurrence="evening", completed=True)
        self.assertEqual(self.sql("SELECT completed FROM calories_mealtrack WHERE date = %s", local_today()), [(True,)])
        self.undo(completed)
        self.assertEqual(self.sql("SELECT COUNT(*) FROM calories_mealtrack")[0][0], 0)
        self.undo(planned)
        self.undo(meal)
        added = self.run_tool("change_shopping", item="Milk", operation="add")
        self.assertEqual(self.run_tool("shopping_list")["list"][0]["item"], "Milk")
        removed = self.run_tool("change_shopping", item="Milk", operation="remove")
        self.undo(removed)
        self.undo(added)
        self.assertEqual(self.sql("SELECT COUNT(*) FROM shopping_list")[0][0], 0)

    def test_edit_delete_gym_set_and_conflict_protection(self):
        exercise = self.sql("INSERT INTO gym_log_exercise DEFAULT VALUES RETURNING id")[0][0]
        set_id = self.sql("""INSERT INTO gym_log_set (exercise_log_id, set_number, weight, reps)
                             VALUES (%s, 1, 40, 10) RETURNING id""", exercise)[0][0]
        changed = self.run_tool("change_gym_set", set_id=set_id, operation="update", reps=12)
        self.assertEqual(self.sql("SELECT weight, reps FROM gym_log_set WHERE id = %s", set_id), [(40, 12)])
        self.undo(changed)
        deleted = self.run_tool("change_gym_set", set_id=set_id, operation="delete")
        self.sql("INSERT INTO gym_log_set (exercise_log_id, set_number, reps) VALUES (%s, 1, 5)", exercise)
        self.undo(deleted, 409)
        self.assertEqual(self.sql("SELECT reps FROM gym_log_set"), [(5,)])

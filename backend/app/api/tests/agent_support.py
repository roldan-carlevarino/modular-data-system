"""Shared fixtures for the agent integration tests (run with TEST_DATABASE_URL)."""
import json
import os
import unittest
from unittest.mock import patch

from agent import api as agent_api
from agent import schema as agent_schema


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


class AgentDBTestCase(unittest.TestCase):
    """Fresh agent tables in TEST_DATABASE_URL, a TestClient with the Intel and agent routers,
    and a direct connection (self.db) for assertions."""

    @classmethod
    def setUpClass(cls):
        import psycopg2
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        from tests.test_intel_review import BASE_SCHEMA

        from routers import calendar, calendar_recurrence, insights, intel, intel_review

        real_connect = psycopg2.connect
        url = os.environ["TEST_DATABASE_URL"]
        cls._patch = patch("psycopg2.connect", lambda *a, **k: real_connect(url))
        cls._patch.start()
        conn = real_connect(url)
        cur = conn.cursor()
        cur.execute("""DROP TABLE IF EXISTS calendar_recurrence_revision, calendar_recurrence_occurrence,
                       calendar_recurrence, calendar_weekly_template,
                       agent_llm_usage, agent_goal_snapshot, agent_goal, agent_profile, agent_proposal, agent_event, agent_message, agent_settings, agent_guidelines_history,
                       agent_session_step, agent_session, agent_memory, agent_task,
                       agent_reminder, agent_action, agent_finding, knowledge_block_revision, knowledge_card_gen,
                       knowledge_worker_heartbeat, pomodoro_focus_log, task_occurrences, task,
                       task_schedule, task_occurrences_template, task_log, crons_log,
                       calendar_item, calendar_slot CASCADE""")
        cur.execute(BASE_SCHEMA)
        cur.execute("""
            CREATE TABLE task (id SERIAL PRIMARY KEY, name TEXT NOT NULL, intraday_spill INT DEFAULT 0);
            CREATE TABLE task_occurrences (id SERIAL PRIMARY KEY, task_id INT, date DATE, position INT,
                completed BOOLEAN, occurrence TEXT, intraday_spill INT, UNIQUE (task_id, date, occurrence));
            CREATE TABLE task_schedule (id SERIAL PRIMARY KEY, task_id INT, interval_days INT,
                start_date DATE, active BOOLEAN DEFAULT TRUE);
            CREATE TABLE task_occurrences_template (id SERIAL PRIMARY KEY, task_id INT, occurrence TEXT, position INT);
            CREATE TABLE task_log (task_id INT, date DATE, weekday INT, position INT, completed BOOLEAN,
                UNIQUE (task_id, date));
            CREATE TABLE crons_log (cron_name TEXT, status TEXT, message TEXT, error TEXT, timestamp TIMESTAMP);
            CREATE TABLE calendar_slot (id SERIAL PRIMARY KEY, start_time TIMESTAMP, end_time TIMESTAMP);
            CREATE TABLE calendar_item (id SERIAL PRIMARY KEY, calendar_slot_id INT, item_kind TEXT, item_ref_id INT,
                title TEXT, position INT, duration_minutes INT, start_minute INT, start_time TIMESTAMP,
                end_time TIMESTAMP, featured BOOLEAN DEFAULT FALSE);
            CREATE TABLE calendar_weekly_template (id SERIAL PRIMARY KEY, day_of_week INT NOT NULL,
                start_hour INT NOT NULL, start_minute INT NOT NULL DEFAULT 0, duration_minutes INT NOT NULL DEFAULT 60,
                title TEXT NOT NULL, item_kind TEXT NOT NULL DEFAULT 'note', active BOOLEAN NOT NULL DEFAULT TRUE);
        """)
        calendar_recurrence.migrate(cur)
        conn.commit()
        conn.close()
        intel_review.migrate()
        agent_schema.migrate()
        app = FastAPI()
        for r in (intel.router, intel_review.router, calendar.router, insights.router, agent_api.router):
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

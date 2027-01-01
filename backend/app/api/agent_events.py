"""Activity events the agent reacts to (see routers/agent_brain.py).

emit() is called from the routers when the owner does something (edits a block,
reviews cards, finishes a pomodoro...). It never breaks the caller: it runs in a
savepoint and swallows errors (e.g. table not migrated yet).
"""
import json


def emit(cur, kind, data=None):
    cur.execute("SAVEPOINT agent_event")
    try:
        cur.execute("INSERT INTO agent_event (kind, data) VALUES (%s, %s)",
                    (kind, json.dumps(data or {}, default=str)))
        cur.execute("RELEASE SAVEPOINT agent_event")
    except Exception as e:
        cur.execute("ROLLBACK TO SAVEPOINT agent_event")
        print(f"[agent_events] {kind} not recorded: {e}")

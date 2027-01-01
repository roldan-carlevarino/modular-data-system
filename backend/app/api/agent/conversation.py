"""Chat between the owner (dashboard, watch, voice) and the agent."""
from agent.db import fetch_one

MAX_MESSAGE_CHARS = 4000


def post_owner_message(cur, text, channel="dashboard"):
    cur.execute("""INSERT INTO agent_message (role, text, channel) VALUES ('owner', %s, %s)
                   RETURNING id, created_at""", (text[:MAX_MESSAGE_CHARS], channel))
    return cur.fetchone()


def history(cur, after_id=0, limit=50):
    """Messages after `after_id` (oldest first) and whether the agent is still working on an answer."""
    cur.execute("""SELECT id, role, text, status, kind, channel, created_at FROM agent_message
                   WHERE id > %s ORDER BY id DESC LIMIT %s""", (after_id, max(1, min(limit, 200))))
    messages = list(reversed(cur.fetchall()))
    st = fetch_one(cur, """SELECT EXISTS (SELECT 1 FROM agent_session WHERE status = 'running') AS busy,
                                  EXISTS (SELECT 1 FROM agent_message WHERE role = 'owner'
                                          AND status IN ('pending', 'seen')) AS waiting""")
    return {"messages": messages, "thinking": st["busy"] or st["waiting"]}

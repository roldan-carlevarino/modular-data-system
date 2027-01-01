"""Changes the agent may only suggest: edits to the owner's notes, concept moves and (via
agent.goals) profile/goal changes. Applied only when the owner accepts them."""
import json

import psycopg2

import intel_cards
from agent import goals
from agent.actions import apply_block_edit, log_action, set_finding
from agent.config import MAX_PENDING_PROPOSALS
from agent.errors import AgentError, Conflict, NotFound, StaleProposal
from agent.text import split_notes


def propose_block_edit(cur, block_id, new_body, summary, tool, source, finding=None, model=None):
    """Store a suggested new body for a block; the owner accepts or rejects it."""
    cur.execute("SELECT content FROM knowledge_blocks WHERE id = %s", (block_id,))
    row = cur.fetchone()
    if not row:
        raise NotFound("The note no longer exists")
    before = row["content"] or ""
    notes, body = split_notes(before)
    if new_body.strip() == body.strip():
        return None
    cur.execute("SELECT COUNT(*) AS n FROM agent_proposal WHERE status = 'pending'")
    if cur.fetchone()["n"] >= MAX_PENDING_PROPOSALS:
        raise Conflict(f"{MAX_PENDING_PROPOSALS} proposals are already waiting for the owner")
    cur.execute("UPDATE agent_proposal SET status = 'superseded', resolved_at = NOW() "
                "WHERE block_id = %s AND status = 'pending'", (block_id,))
    cur.execute("""
        INSERT INTO agent_proposal (kind, tool, block_id, finding_id, before_hash, new_content, summary, source, model)
        VALUES ('block_edit', %s, %s, %s, %s, %s, %s, %s, %s) RETURNING id
    """, (tool, block_id, finding["id"] if finding else None, intel_cards.content_hash(before),
          notes + new_body.lstrip("\n"), summary[:300], source, model))
    return cur.fetchone()["id"]


def propose_concept_move(cur, concept_id, new_parent_id, summary, source, model=None):
    cur.execute("SELECT COUNT(*) AS n FROM agent_proposal WHERE status = 'pending'")
    if cur.fetchone()["n"] >= MAX_PENDING_PROPOSALS:
        raise Conflict(f"{MAX_PENDING_PROPOSALS} proposals are already waiting for the owner")
    cur.execute("UPDATE agent_proposal SET status = 'superseded', resolved_at = NOW() "
                "WHERE kind = 'concept_move' AND concept_id = %s AND status = 'pending'", (concept_id,))
    cur.execute("""
        INSERT INTO agent_proposal (kind, tool, concept_id, data, summary, source, model)
        VALUES ('concept_move', 'move_concept', %s, %s, %s, %s, %s) RETURNING id
    """, (concept_id, json.dumps({"new_parent_id": new_parent_id}), summary[:300], source, model))
    return cur.fetchone()["id"]


def accept_proposal(cur, proposal_id):
    cur.execute("SELECT * FROM agent_proposal WHERE id = %s FOR UPDATE", (proposal_id,))
    p = cur.fetchone()
    if not p:
        raise NotFound("Proposal not found")
    if p["status"] != "pending":
        raise Conflict(f"Proposal is {p['status']}")
    if p["kind"] in ("profile_update", "goal_create", "goal_update"):
        try:
            undo = goals.accept(cur, p)
        except AgentError:
            raise
        except ValueError as e:
            raise Conflict(str(e))
        action_id = log_action(cur, {"id": None, "kind": p["tool"], "subject_type": "goal",
                                      "subject_id": undo.get("goal_id")},
                                p["kind"], f"Accepted: {p['summary']}", undo, source="proposal", model=p["model"])
        cur.execute("UPDATE agent_proposal SET status = 'accepted', resolved_at = NOW() WHERE id = %s", (proposal_id,))
        return action_id
    kind = p["tool"]
    if p["finding_id"]:
        cur.execute("SELECT kind FROM agent_finding WHERE id = %s", (p["finding_id"],))
        row = cur.fetchone()
        kind = row["kind"] if row else kind
    fake_finding = {"id": p["finding_id"], "kind": kind, "subject_type": "block", "subject_id": p["block_id"]}
    if p["kind"] == "block_edit":
        cur.execute("SELECT content FROM knowledge_blocks WHERE id = %s FOR UPDATE", (p["block_id"],))
        row = cur.fetchone()
        if not row or intel_cards.content_hash(row["content"] or "") != p["before_hash"]:
            raise StaleProposal("The note changed since this proposal was made, so it can no longer be applied")
        _, body = split_notes(p["new_content"] or "")
        action_id = apply_block_edit(cur, p["block_id"], body, None, fake_finding, kind, "proposal",
                                      p["model"], summary=f"Accepted: {p['summary']}")
    else:
        new_parent = (p["data"] or {}).get("new_parent_id")
        cur.execute("SELECT parent_concept_id, name FROM knowledge_concepts WHERE id = %s", (p["concept_id"],))
        c = cur.fetchone()
        if not c:
            raise NotFound("Concept no longer exists")
        if new_parent:
            cur.execute("""
                WITH RECURSIVE d AS (SELECT id FROM knowledge_concepts WHERE id = %s
                    UNION ALL SELECT k.id FROM knowledge_concepts k JOIN d ON k.parent_concept_id = d.id)
                SELECT 1 FROM d WHERE id = %s""", (p["concept_id"], new_parent))
            if cur.fetchone():
                raise Conflict("That move would create a cycle")
        cur.execute("UPDATE knowledge_concepts SET parent_concept_id = %s WHERE id = %s", (new_parent, p["concept_id"]))
        action_id = log_action(cur, {**fake_finding, "subject_type": "concept", "subject_id": p["concept_id"]},
                                "move_concept", f"Accepted: {p['summary']}",
                                {"type": "concept_move", "concept_id": p["concept_id"],
                                 "old_parent_id": c["parent_concept_id"]}, source="proposal", model=p["model"])
    cur.execute("UPDATE agent_proposal SET status = 'accepted', resolved_at = NOW() WHERE id = %s", (proposal_id,))
    if p["finding_id"]:
        set_finding(cur, p["finding_id"], "acted")
    return action_id


def mark_stale(cur, proposal_id):
    cur.execute("UPDATE agent_proposal SET status = 'stale', resolved_at = NOW() WHERE id = %s AND status = 'pending'",
                (proposal_id,))


def reject_proposal(cur, proposal_id):
    cur.execute("""UPDATE agent_proposal SET status = 'rejected', resolved_at = NOW()
                   WHERE id = %s AND status = 'pending' RETURNING finding_id""", (proposal_id,))
    row = cur.fetchone()
    if not row:
        raise NotFound("Pending proposal not found")
    if row["finding_id"]:
        set_finding(cur, row["finding_id"], "dismissed")


def pending_proposal_count(cur):
    cur.execute("SAVEPOINT pp")
    try:
        cur.execute("SELECT COUNT(*) AS n FROM agent_proposal WHERE status = 'pending'")
        n = cur.fetchone()["n"]
        cur.execute("RELEASE SAVEPOINT pp")
        return n
    except psycopg2.Error:
        cur.execute("ROLLBACK TO SAVEPOINT pp")
        return 0


GOAL_KINDS = ("profile_update", "goal_create", "goal_update")
RESOLVED = ("accepted", "rejected", "stale", "superseded")


def list_proposals(cur, status="pending", limit=20):
    """Proposals with what they would change (before/after text or new parent)."""
    statuses = RESOLVED if status == "resolved" else (status,)
    cur.execute("""
        SELECT p.id, p.kind, p.tool, p.block_id, p.concept_id, p.summary, p.source, p.status, p.created_at,
               p.resolved_at, p.new_content, p.data, b.content AS current_content, b.concept_id AS block_concept_id,
               COALESCE(b.name, c.name, pc.name) AS title, np.name AS new_parent_name
        FROM agent_proposal p
        LEFT JOIN knowledge_blocks b ON b.id = p.block_id
        LEFT JOIN knowledge_concepts c ON c.id = b.concept_id
        LEFT JOIN knowledge_concepts pc ON pc.id = p.concept_id
        LEFT JOIN knowledge_concepts np ON np.id = (p.data->>'new_parent_id')::int
        WHERE p.status = ANY(%s) ORDER BY COALESCE(p.resolved_at, p.created_at) DESC LIMIT %s
    """, (list(statuses), max(1, min(limit, 100))))
    out = []
    for r in cur.fetchall():
        item = {"id": r["id"], "kind": r["kind"], "tool": r["tool"], "summary": r["summary"], "source": r["source"],
                "status": r["status"], "created_at": r["created_at"], "resolved_at": r["resolved_at"],
                "block_id": r["block_id"], "concept_id": r["block_concept_id"] or r["concept_id"],
                "title": r["title"], "before": None, "after": None, "new_parent": None}
        if r["kind"] in GOAL_KINDS:
            item.update(goals.proposal_view(cur, r), concept_id=None)
        elif r["kind"] == "block_edit":
            item["before"] = intel_cards.strip_notes(r["current_content"] or "")
            item["after"] = intel_cards.strip_notes(r["new_content"] or "")
        else:
            item["new_parent"] = r["new_parent_name"]
        out.append(item)
    return out

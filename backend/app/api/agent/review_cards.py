"""Agent operations for review cards, with intent checks and guarded undo."""
import json
import os
import re
import unicodedata
from uuid import uuid4

import intel_cards
from agent.brain.tooling import ToolError, ctx, log_brain_action
from agent.calendar_changes import _mark_verified, _verify
from agent.db import jsonable
from agent.errors import Conflict
from routers import intel_review


def _positive_id(value, name):
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ToolError(f"{name} must be a positive integer")
    return value


def list_cards(cur, query=None, concept_id=None, project_id=None, block_id=None, status=None, after_id=0, limit=10):
    if isinstance(after_id, bool) or not isinstance(after_id, int) or after_id < 0:
        raise ToolError("after_id must be a non-negative integer")
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 20:
        raise ToolError("limit must be between 1 and 20")
    if concept_id is not None:
        _positive_id(concept_id, "concept_id")
    if project_id is not None:
        _positive_id(project_id, "project_id")
    if block_id is not None:
        _positive_id(block_id, "block_id")
    if status is not None and status not in ("active", "suspended", "leech", "retired", "orphaned", "pending"):
        raise ToolError("invalid card status")
    if query is not None and (not isinstance(query, str) or not query.strip() or len(query) > 200):
        raise ToolError("query must be 1-200 characters")
    scope, params = intel_review._scope_sql(concept_id, project_id)
    if block_id is not None:
        scope += " AND k.block_id = %s"
        params.append(block_id)
    if status is not None:
        scope += " AND k.status = %s"
        params.append(status)
    if query:
        scope += " AND (k.prompt_md ILIKE %s OR k.answer_md ILIKE %s OR c.name ILIKE %s OR b.name ILIKE %s)"
        params.extend([f"%{query.strip()}%"] * 4)
    cur.execute(f"""SELECT k.id, k.block_id, b.concept_id, LEFT(c.name, 120) AS concept_name, k.status, k.source,
                           LEFT(k.prompt_md, 100) AS question, LEFT(k.answer_md, 100) AS answer,
                           k.reps, k.lapses, k.due
                    FROM knowledge_card k JOIN knowledge_blocks b ON b.id = k.block_id
                    JOIN knowledge_concepts c ON c.id = b.concept_id
                    WHERE k.id > %s {scope} ORDER BY k.id LIMIT %s""", [after_id, *params, limit + 1])
    fetched = [dict(row) for row in cur.fetchall()]
    rows = []
    for row in fetched[:limit]:
        if rows and len(json.dumps(rows + [row], default=jsonable, ensure_ascii=False)) > 4500:
            break
        rows.append(row)
    more = len(fetched) > len(rows)
    return {"cards": rows, "next_after_id": rows[-1]["id"] if more else None}


def _card(cur, card_id, lock=False):
    _positive_id(card_id, "card_id")
    cur.execute("SELECT to_jsonb(k) AS card FROM knowledge_card k WHERE k.id = %s"
                + (" FOR UPDATE OF k" if lock else ""), (card_id,))
    row = cur.fetchone()
    if not row:
        raise ToolError("card not found")
    cur.execute("SELECT COUNT(*) AS review_count FROM knowledge_review_log WHERE card_id = %s", (card_id,))
    return {"card": row["card"], "review_count": cur.fetchone()["review_count"]}


def read_card(cur, card_id, field, offset=0):
    if field not in ("question", "answer"):
        raise ToolError("field must be question or answer")
    if isinstance(offset, bool) or not isinstance(offset, int) or offset < 0:
        raise ToolError("offset must be a non-negative integer")
    row = _card(cur, card_id)
    card = row["card"]
    text = card["prompt_md" if field == "question" else "answer_md"]
    if offset > len(text):
        raise ToolError("offset is beyond the end of the card")
    end = offset
    while end < len(text) and len(json.dumps(text[offset:end + 1], ensure_ascii=False)) <= 4000:
        end += 1
    return {"card_id": card_id, "block_id": card["block_id"], "source": card["source"],
            "status": card["status"], "field": field, "text": text[offset:end],
            "next_offset": end if end < len(text) else None, "reps": card["reps"],
            "lapses": card["lapses"], "review_count": row["review_count"]}


def get_settings(cur):
    return intel_review._settings(cur)


def generation_jobs(cur, block_id):
    _positive_id(block_id, "block_id")
    cur.execute("""SELECT id, block_id, status, attempts, created_at, finished_at, created_count,
                          LEFT(error, 50) AS error
                   FROM knowledge_card_job WHERE block_id = %s ORDER BY id DESC LIMIT 10""", (block_id,))
    jobs = [dict(row) for row in cur.fetchall()]
    online = intel_review._local_worker_online(cur)
    return {"jobs": jobs, "worker_online": online,
            "openai_fallback": bool(os.getenv("OPENAI_API_KEY")) and not online}


def _text(value, name):
    if not isinstance(value, str) or not value.strip() or len(value.strip()) > 4000:
        raise ToolError(f"{name} must be 1-4000 characters")
    return value.strip()


def _unchanged(cur, card_id, before):
    current = _card(cur, card_id, lock=True)
    if current != before:
        raise ToolError("card or review history changed during verification; no change was made")
    return current["card"]


def create_card(cur, block_id, question, answer):
    _positive_id(block_id, "block_id")
    question, answer = _text(question, "question"), _text(answer, "answer")
    cur.execute("SELECT id, concept_id, content FROM knowledge_blocks WHERE id = %s", (block_id,))
    block = cur.fetchone()
    if not block:
        raise ToolError("block not found")
    verification = _verify("create_review_card", {"block_id": block_id, "question": question, "answer": answer},
                           {"block_content": block["content"]})
    cur.execute("SELECT id FROM knowledge_concepts WHERE id = %s FOR UPDATE", (block["concept_id"],))
    cur.execute("SELECT id, concept_id, content FROM knowledge_blocks WHERE id = %s FOR UPDATE", (block_id,))
    if cur.fetchone() != block:
        raise ToolError("block changed during verification; no card was created")
    cur.execute("""SELECT k.prompt_md, k.answer_md FROM knowledge_card k
                   JOIN knowledge_blocks b ON b.id = k.block_id
                   WHERE b.concept_id = %s AND k.status = 'active'""", (block["concept_id"],))
    if any(intel_cards.card_content_key(row["prompt_md"], row["answer_md"])
           == intel_cards.card_content_key(question, answer) for row in cur.fetchall()):
        raise ToolError("an identical active card already exists in this concept")
    cur.execute("""INSERT INTO knowledge_card
                   (block_id, card_key, kind, source, status, prompt_md, answer_md, content_hash)
                   VALUES (%s, %s, 'qa', 'agent', 'active', %s, %s, %s) RETURNING id""",
                (block_id, "agent-" + uuid4().hex, question, answer, intel_cards.content_hash(question, answer)))
    card_id = cur.fetchone()["id"]
    after = _card(cur, card_id)["card"]
    action_id = log_brain_action(cur, "create_review_card", "Created a review card",
                                 {"type": "review_card_create", "after": after}, "block", block_id)
    _mark_verified(cur, action_id, verification, source="brain_review")
    return {"ok": True, "card_id": card_id, "action_id": action_id}


def update_card(cur, card_id, question=None, answer=None, status=None):
    before = _card(cur, card_id)
    card = before["card"]
    changes = {}
    if status is not None:
        if status not in ("active", "suspended") or card["status"] == "orphaned":
            raise ToolError("status must be active or suspended; orphaned cards cannot be changed")
        changes["status"] = status
        if card["status"] == "leech" and status == "active":
            changes["lapses"] = 0
    for key, value in (("prompt_md", question), ("answer_md", answer)):
        if value is not None:
            if card["source"] not in ("llm", "agent"):
                raise ToolError("only AI or agent cards can be edited; edit the block instead")
            changes[key] = _text(value, key)
    if not changes or all(card[k] == v for k, v in changes.items()):
        raise ToolError("no card changes requested")
    verification = _verify("update_review_card", {"card_id": card_id, "changes": changes}, before)
    _unchanged(cur, card_id, before)
    fields = ", ".join(f"{key} = %s" for key in changes)
    cur.execute(f"UPDATE knowledge_card SET {fields}, updated_at = NOW() WHERE id = %s",
                [*changes.values(), card_id])
    snapshot = _card(cur, card_id)
    after = snapshot["card"]
    action_id = log_brain_action(cur, "update_review_card", "Updated a review card",
                                 {"type": "review_card_update", "before": card, "after": after,
                                  "review_count": snapshot["review_count"]},
                                 "block", card["block_id"])
    _mark_verified(cur, action_id, verification, source="brain_review")
    return {"ok": True, "card_id": card_id, "action_id": action_id, "status": after["status"]}


def delete_card(cur, card_id):
    before = _card(cur, card_id)
    if before["card"]["source"] not in ("llm", "agent"):
        raise ToolError("only AI or agent cards can be deleted; suspend other cards instead")

    def normalized(text):
        return "".join(c for c in unicodedata.normalize("NFKD", text.lower()) if not unicodedata.combining(c))

    def explicit(text):
        return (not re.search(r"\b(?:no|nunca|jamas|sin|not|never|without|don['’]?t)\b", text)
                and re.search(r"\b(?:borr\w*|elimin\w*|delete|remove)\b", text)
                and re.search(r"\b(?:definitiv\w*|permanent\w*)\b", text)
                and re.search(r"\b(?:historial\w*|history|repasos|reviews)\b", text))

    text = normalized(" ".join(ctx.get("owner_messages") or []))
    history = ctx.get("calendar_context") or []
    confirmation = (text.strip(" .!¡") in ("si", "yes", "confirmo", "confirm")
                    and history and history[-1].get("role") == "agent"
                    and "?" in history[-1].get("text", "")
                    and explicit(normalized(history[-1]["text"])))
    if not explicit(text) and not confirmation:
        raise ToolError("permanent deletion requires an explicit request to delete the card and its review history")
    verification = _verify("delete_review_card", {"card_id": card_id}, before)
    _unchanged(cur, card_id, before)
    cur.execute("DELETE FROM knowledge_card WHERE id = %s", (card_id,))
    action_id = log_brain_action(cur, "delete_review_card", "Permanently deleted a review card and its history",
                                 {"type": "irreversible"}, "block", before["card"]["block_id"])
    _mark_verified(cur, action_id, verification, source="brain_review")
    return {"ok": True, "card_id": card_id, "reviews_deleted": before["review_count"], "action_id": action_id,
            "undoable": False}


def regenerate_cards(cur, block_id):
    _positive_id(block_id, "block_id")
    cur.execute("SELECT id, content FROM knowledge_blocks WHERE id = %s", (block_id,))
    block = cur.fetchone()
    if not block:
        raise ToolError("block not found")
    if not intel_cards.strip_notes(block["content"] or "").strip():
        raise ToolError("block has no content to generate cards from")
    verification = _verify("regenerate_review_cards", {"block_id": block_id},
                           {"warning": "Regeneration may rewrite or retire existing AI cards."})
    cur.execute("SELECT id, content FROM knowledge_blocks WHERE id = %s FOR UPDATE", (block_id,))
    if cur.fetchone() != block:
        raise ToolError("block changed during verification; no generation was queued")
    intel_review._enqueue(cur, block_id, None, priority=1)
    action_id = log_brain_action(cur, "regenerate_review_cards", "Requested review card regeneration",
                                 {"type": "irreversible"}, "block", block_id)
    _mark_verified(cur, action_id, verification, source="brain_review")
    return {"ok": True, "block_id": block_id, "action_id": action_id,
            "note": "Generation is queued, not complete; it may rewrite or retire existing AI cards."}


def review_settings(cur, desired_retention=None, new_per_day=None, max_reviews=None):
    changes = {}
    for name, value, low, high, integer in (
            ("desired_retention", desired_retention, 0.7, 0.99, False),
            ("new_per_day", new_per_day, 0, 200, True), ("max_reviews", max_reviews, 10, 2000, True)):
        if value is None:
            continue
        if (isinstance(value, bool) or not isinstance(value, (int, float))
                or (integer and not isinstance(value, int)) or not low <= value <= high):
            raise ToolError(f"{name} must be {'an integer' if integer else 'a number'} between {low} and {high}")
        changes[name] = value
    if not changes:
        raise ToolError("no settings changes requested")
    before = intel_review._settings(cur)
    if all(before[k] == v for k, v in changes.items()):
        raise ToolError("review settings are already set to those values")
    verification = _verify("update_review_settings", changes, {"before": before})
    cur.execute("SELECT desired_retention, new_per_day, max_reviews FROM knowledge_review_settings WHERE id = 1 FOR UPDATE")
    current = cur.fetchone()
    if not current or dict(current) != before:
        raise ToolError("review settings changed during verification; no change was made")
    fields = ", ".join(f"{key} = %s" for key in changes)
    cur.execute(f"UPDATE knowledge_review_settings SET {fields} WHERE id = 1", list(changes.values()))
    after = intel_review._settings(cur)
    action_id = log_brain_action(cur, "update_review_settings", "Updated review settings",
                                 {"type": "review_settings_update", "before": before, "after": after})
    _mark_verified(cur, action_id, verification, source="brain_review")
    return {"ok": True, "settings": after, "action_id": action_id}


def undo_card(cur, data):
    try:
        row = _card(cur, data["after"]["id"], lock=True)
        current = row["card"]
    except ToolError as e:
        raise Conflict("The card no longer exists") from e
    if current != data["after"]:
        raise Conflict("The card or its review state changed; restore it manually")
    if data["type"] == "review_card_update" and row["review_count"] != data["review_count"]:
        raise Conflict("The card's review history changed; restore it manually")
    if data["type"] == "review_card_create":
        if row["review_count"]:
            raise Conflict("The card has review history; remove it manually")
        cur.execute("DELETE FROM knowledge_card WHERE id = %s", (current["id"],))
    else:
        before = data["before"]
        cur.execute("""UPDATE knowledge_card SET status = %s, prompt_md = %s, answer_md = %s,
                       lapses = %s, updated_at = NOW() WHERE id = %s""",
                    (before["status"], before["prompt_md"], before["answer_md"], before["lapses"], current["id"]))


def undo_settings(cur, data):
    cur.execute("SELECT desired_retention, new_per_day, max_reviews FROM knowledge_review_settings WHERE id = 1 FOR UPDATE")
    current = cur.fetchone()
    if not current or dict(current) != data["after"]:
        raise Conflict("The review settings changed; restore them manually")
    old = data["before"]
    cur.execute("""UPDATE knowledge_review_settings SET desired_retention = %s, new_per_day = %s,
                   max_reviews = %s WHERE id = 1""",
                (old["desired_retention"], old["new_per_day"], old["max_reviews"]))

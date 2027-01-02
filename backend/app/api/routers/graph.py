"""Read-only workspace graph using explicit, stored relationships."""
import logging
import os

import psycopg2
from fastapi import APIRouter, HTTPException

router = APIRouter(prefix="/graph", tags=["Graph"])
log = logging.getLogger(__name__)


def _conn():
    return psycopg2.connect(os.getenv("TASKS_URL"), sslmode="require")


@router.get("")
def get_graph():
    nodes, edges, warnings = [], [], []
    seen_nodes, seen_edges = set(), set()

    def add_node(kind, db_id, label, **extra):
        node_id = f"{kind}:{db_id}"
        if node_id not in seen_nodes:
            seen_nodes.add(node_id)
            nodes.append({"id": node_id, "type": kind, "label": label or f"{kind} #{db_id}", **extra})

    def add_edge(source, target, kind):
        key = (source, target, kind)
        if source in seen_nodes and target in seen_nodes and key not in seen_edges:
            seen_edges.add(key)
            edges.append({"source": source, "target": target, "kind": kind})

    conn = _conn()
    cur = conn.cursor()

    def optional(query, label):
        cur.execute("SAVEPOINT graph_section")
        try:
            cur.execute(query)
            rows = cur.fetchall()
            cur.execute("RELEASE SAVEPOINT graph_section")
            return rows
        except psycopg2.errors.UndefinedTable:
            cur.execute("ROLLBACK TO SAVEPOINT graph_section")
            cur.execute("RELEASE SAVEPOINT graph_section")
            log.warning("Graph section unavailable: %s", label)
            warnings.append(f"{label} unavailable")
            return []

    try:
        cur.execute("SELECT id, name, parent_id, type, status FROM projects ORDER BY id")
        projects = cur.fetchall()
        collections = optional("SELECT id, name, project_id, parent_id FROM lib_collection ORDER BY id", "Collections")
        items = optional("SELECT id, title, type, status FROM lib_item ORDER BY id", "Library items")
        item_collections = optional("SELECT item_id, collection_id FROM lib_item_collection", "Item connections")
        attachments = optional("SELECT id, name, project_id, kind FROM project_attachment ORDER BY id", "Attachments")
        concepts = optional("SELECT id, name, parent_concept_id FROM knowledge_concepts ORDER BY id", "Concepts")
        concept_projects = optional("SELECT concept_id, project_id FROM knowledge_concept_projects", "Concept connections")
        blocks = optional("""SELECT id, COALESCE(NULLIF(name, ''), LEFT(content, 60), 'block'),
                                    concept_id, depends_on_block_id, block_type
                             FROM knowledge_blocks ORDER BY id""", "Blocks")
        block_projects = optional("SELECT block_id, project_id FROM knowledge_block_projects", "Block connections")

        for pid, name, _, project_type, status in projects:
            add_node("project", pid, name, project_type=project_type, status=status)
        for cid, name, _, _ in collections:
            add_node("collection", cid, name)
        for iid, title, item_type, status in items:
            add_node("item", iid, title, subtype=item_type, status=status)
        for aid, name, _, kind in attachments:
            add_node("attachment", aid, name, subtype=kind)
        for cid, name, _ in concepts:
            add_node("concept", cid, name)
        for bid, label, concept_id, _, block_type in blocks:
            add_node("block", bid, label, concept_id=concept_id, subtype=block_type)

        for pid, _, parent_id, _, _ in projects:
            if parent_id is not None:
                add_edge(f"project:{parent_id}", f"project:{pid}", "subproject")
        for cid, _, project_id, parent_id in collections:
            if project_id is not None:
                add_edge(f"project:{project_id}", f"collection:{cid}", "has_collection")
            if parent_id is not None:
                add_edge(f"collection:{parent_id}", f"collection:{cid}", "subcollection")
        for iid, cid in item_collections:
            add_edge(f"collection:{cid}", f"item:{iid}", "contains")
        for aid, _, project_id, _ in attachments:
            add_edge(f"project:{project_id}", f"attachment:{aid}", "has_attachment")
        for cid, _, parent_id in concepts:
            if parent_id is not None:
                add_edge(f"concept:{parent_id}", f"concept:{cid}", "subconcept")
        for cid, pid in concept_projects:
            add_edge(f"project:{pid}", f"concept:{cid}", "has_concept")
        for bid, _, concept_id, depends_on, _ in blocks:
            if concept_id is not None:
                add_edge(f"concept:{concept_id}", f"block:{bid}", "in_concept")
            if depends_on is not None:
                add_edge(f"block:{bid}", f"block:{depends_on}", "depends_on")
        for bid, pid in block_projects:
            add_edge(f"project:{pid}", f"block:{bid}", "has_block")
        return {"nodes": nodes, "edges": edges, "warnings": warnings}
    except psycopg2.Error as exc:
        log.exception("Graph build failed")
        raise HTTPException(500, "Graph could not be loaded") from exc
    finally:
        cur.close()
        conn.close()

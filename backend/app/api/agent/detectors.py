"""Cheap detectors (SQL/Python, no LLM) that turn the state of Intel into findings:
incomplete or thin blocks, empty concepts, broken [[links]], weak explanations, fading concepts,
duplicates and projects with focus time but no notes.
"""
from datetime import datetime, timezone

import psycopg2

import intel_cards
from agent.text import LINK_RE, TODO_RE, empty_sections, jaccard, normalize, prose_of, shingles
from routers import intel_review

KIND_LABELS = {
    "block_todo": "Incomplete block", "block_thin": "Thin block", "concept_empty": "Empty concept",
    "broken_link": "Broken link", "weak_block": "Hard-to-remember block",
    "fading_concept": "Fading concept", "duplicate_blocks": "Possible duplicate",
    "duplicate_concepts": "Duplicate concept", "undocumented_project": "Undocumented project",
}


def load_blocks(cur):
    cur.execute("""
        SELECT b.id, b.concept_id, b.name, b.block_type, b.content, c.name AS concept_name
        FROM knowledge_blocks b JOIN knowledge_concepts c ON c.id = b.concept_id
        ORDER BY b.id
    """)
    return cur.fetchall()


def detect(cur):
    """Return the current list of findings (dicts)."""
    blocks = load_blocks(cur)
    cur.execute("SELECT id, name, parent_concept_id FROM knowledge_concepts")
    concepts = cur.fetchall()
    names = {normalize(c["name"]): c for c in concepts}
    found = []

    def add(kind, stype, sid, severity, data, key=None):
        found.append({"kind": kind, "subject_type": stype, "subject_id": sid, "severity": severity,
                      "data": data, "fingerprint": f"{kind}:{stype}:{key or sid}"})

    for b in blocks:
        body = intel_cards.strip_notes(b["content"] or "")
        prose = prose_of(b["content"])
        title = b["name"] or b["concept_name"]
        todos = sorted({m.group(0).strip() for m in TODO_RE.finditer(prose)})
        sections = empty_sections(prose)
        if todos or sections:
            add("block_todo", "block", b["id"], 0.8,
                {"title": title, "markers": todos[:5], "empty_sections": sections[:5]})
        elif (len(prose) < 120 and "```" not in body and "![" not in body
              and (b["block_type"] or "") != "code"):
            add("block_thin", "block", b["id"], 0.5, {"title": title, "chars": len(prose)})

        missing = sorted({m.group(1).strip() for m in LINK_RE.finditer(prose)
                          if normalize(m.group(1)) not in names})
        if missing:
            add("broken_link", "block", b["id"], 0.7, {"title": title, "missing": missing[:10]})

    with_blocks = {b["concept_id"] for b in blocks}
    parents = {c["parent_concept_id"] for c in concepts if c["parent_concept_id"]}
    for c in concepts:
        if c["id"] not in with_blocks and c["id"] not in parents:
            add("concept_empty", "concept", c["id"], 0.6, {"title": c["name"]})

    seen = {}
    for c in concepts:
        k = normalize(c["name"])
        if k in seen:
            a, b2 = sorted((seen[k]["id"], c["id"]))
            add("duplicate_concepts", "concept", a, 0.7, {"title": c["name"], "other_id": b2}, key=f"{a}-{b2}")
        else:
            seen[k] = c

    # Weak explanations: several cards of the block keep being forgotten.
    cur.execute("""
        SELECT block_id, COUNT(*) FILTER (WHERE lapses >= 3) AS hard,
               COUNT(*) FILTER (WHERE status = 'leech') AS leeches
        FROM knowledge_card GROUP BY block_id
        HAVING COUNT(*) FILTER (WHERE lapses >= 3) >= 2 OR COUNT(*) FILTER (WHERE status = 'leech') >= 1
    """)
    by_id = {b["id"]: b for b in blocks}
    for r in cur.fetchall():
        b = by_id.get(r["block_id"])
        if b:
            add("weak_block", "block", b["id"], 0.9,
                {"title": b["name"] or b["concept_name"], "hard_cards": r["hard"], "leeches": r["leeches"]})

    # Fading concepts: low average recall over reviewed cards.
    cur.execute("""
        SELECT k.id, k.state, k.step, k.stability, k.difficulty, k.due, k.last_review, k.reps,
               b.concept_id
        FROM knowledge_card k JOIN knowledge_blocks b ON b.id = k.block_id
        WHERE k.status = 'active' AND k.reps > 0
    """)
    sched = intel_review.make_scheduler(0.9, fuzz=False)
    now = datetime.now(timezone.utc)
    agg = {}
    for r in cur.fetchall():
        a = agg.setdefault(r["concept_id"], [0.0, 0, 0])
        a[0] += intel_review.retrievability(sched, r, now)
        a[1] += 1
        a[2] += 1 if intel_review._aware(r["due"]) <= now else 0
    cnames = {c["id"]: c["name"] for c in concepts}
    for cid, (total, n, due) in agg.items():
        if n >= 3 and due and total / n < 0.7:
            add("fading_concept", "concept", cid, 0.6,
                {"title": cnames.get(cid, f"#{cid}"), "recall": round(total / n, 2), "due": due})

    # Near-duplicate blocks (word 3-shingles).
    sh = [(b["id"], b["name"] or b["concept_name"], shingles(prose_of(b["content"])))
          for b in blocks]
    sh = [x for x in sh if len(x[2]) >= 40]
    for i in range(len(sh)):
        for j in range(i + 1, len(sh)):
            if jaccard(sh[i][2], sh[j][2]) >= 0.6:
                add("duplicate_blocks", "block", sh[i][0], 0.5,
                    {"title": sh[i][1], "other_id": sh[j][0], "other_title": sh[j][1]},
                    key=f"{sh[i][0]}-{sh[j][0]}")

    found.extend(detect_projects(cur))
    return found


def detect_projects(cur):
    """Projects with >= 3h of focus in 30 days but few Intel blocks."""
    cur.execute("SAVEPOINT agent_projects")
    try:
        cur.execute("""
            WITH focus AS (
                SELECT f.ref_id AS project_id,
                       SUM(LEAST(EXTRACT(EPOCH FROM (COALESCE(f.finished, NOW()) - f.started)), 7200)) / 3600.0 AS hours
                FROM pomodoro_focus_log f
                WHERE f.ref_type <> 'manual' AND f.ref_id > 0 AND f.started > NOW() - INTERVAL '30 days'
                GROUP BY f.ref_id
            )
            SELECT p.id, p.name, f.hours,
                   (SELECT COUNT(DISTINCT b.id) FROM knowledge_blocks b
                    LEFT JOIN knowledge_block_projects bp ON bp.block_id = b.id
                    LEFT JOIN knowledge_concept_projects cp ON cp.concept_id = b.concept_id
                    WHERE bp.project_id = p.id OR cp.project_id = p.id) AS blocks
            FROM focus f JOIN projects p ON p.id = f.project_id
            WHERE f.hours >= 3
        """)
        rows = cur.fetchall()
        cur.execute("RELEASE SAVEPOINT agent_projects")
    except psycopg2.Error:
        cur.execute("ROLLBACK TO SAVEPOINT agent_projects")
        return []
    out = []
    for r in rows:
        hours = float(r["hours"])
        if r["blocks"] < max(1, int(hours // 4)):
            out.append({"kind": "undocumented_project", "subject_type": "project", "subject_id": r["id"],
                        "severity": 0.6, "fingerprint": f"undocumented_project:project:{r['id']}",
                        "data": {"title": r["name"], "hours": round(hours, 1), "blocks": r["blocks"]}})
    return out

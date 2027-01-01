"""Markdown helpers for Intel blocks (post-it notes, prose, sections, similarity).
"""
import re

import intel_cards

TODO_RE = re.compile(r"\b(TODO|TBD|FIXME|PENDIENTE|COMPLETAR)\b|\?\?\?|^\s*(\.\.\.|…)\s*$", re.M)
HEADING_RE = re.compile(r"^(#{1,6})\s+\S")


LINK_RE = re.compile(r"\[\[([^\]|\n]+)(?:\|[^\]\n]+)?\]\]")
FENCE_RE = re.compile(r"```[\s\S]*?```")


WORD_RE = re.compile(r"\w+", re.U)


def split_notes(content):
    content = content or ""
    m = intel_cards.NOTE_PREFIX_RE.match(content)
    return (m.group(0), content[m.end():]) if m else ("", content)


def prose_of(content):
    """Block text without post-its and fenced code/diagrams/charts."""
    return FENCE_RE.sub(" ", intel_cards.strip_notes(content or "")).strip()


def empty_sections(body):
    """Headings immediately followed by another heading of the same/higher level or EOF."""
    lines = [ln for ln in body.splitlines() if ln.strip()]
    out = []
    for i, ln in enumerate(lines):
        m = HEADING_RE.match(ln)
        if not m or len(m.group(1)) == 1:
            continue
        nxt = lines[i + 1] if i + 1 < len(lines) else None
        n = HEADING_RE.match(nxt) if nxt else None
        if nxt is None or (n and len(n.group(1)) <= len(m.group(1))):
            out.append(ln.strip())
    return out


def shingles(text, k=3):
    words = [w.lower() for w in WORD_RE.findall(text)]
    return {" ".join(words[i:i + k]) for i in range(max(0, len(words) - k + 1))}


def jaccard(a, b):
    return len(a & b) / len(a | b) if a and b else 0.0


def normalize(s):
    return re.sub(r"\s+", " ", (s or "").strip().lower())


def clip(text, n):
    text = text or ""
    return text if len(text) <= n else text[:n] + f"… [{len(text) - n} more chars]"

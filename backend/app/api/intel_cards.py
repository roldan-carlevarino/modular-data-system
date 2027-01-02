"""Flashcards derived from Intel block markdown (pure functions, no DB).

Authoring syntax inside a block:

    Cloze:   La varianza es {{c1::$E[(X-\\mu)^2]$}} y su raíz la {{c2::desviación típica::σ}}.
             -> one card per cN group; the optional last `::hint` is shown in the blank.
    Q/A:     :::card {#optional-id}
             ¿Pregunta?
             ---
             Respuesta
             :::

Every card has a stable `card_key` (c1, q-<id|hash>, block) so edits keep its
review history. The same rules are mirrored in the frontend renderer
(clients/dashboard-web/intel/intel-review.js).
"""
import hashlib
import re

NOTE_PREFIX_RE = re.compile(r"^(:::note\n[\s\S]*?\n:::\n?)+")
CLOZE_OPEN_RE = re.compile(r"\{\{c(\d+)::")
CARD_OPEN_RE = re.compile(r"^:::card(?:\s+\{#([A-Za-z0-9_-]{1,40})\})?\s*$")
MATH_RES = [
    re.compile(r"(?<!\\)\\\[[\s\S]+?\\\]"),
    re.compile(r"(?<!\\)\\\([\s\S]+?\\\)"),
    re.compile(r"\$\$[\s\S]+?\$\$"),
    re.compile(r"\$[^$\n]+?\$"),
    re.compile(r"\\begin\{([a-zA-Z*]+)\}[\s\S]*?\\end\{\1\}"),
]

BLANK_HTML = '<span class="cloze-blank">[{}]</span>'
REVEAL_HTML = '<span class="cloze-reveal">{}</span>'


def strip_notes(content):
    return NOTE_PREFIX_RE.sub("", content or "", count=1)


def content_hash(*parts):
    h = hashlib.sha1()
    for p in parts:
        h.update((p or "").encode("utf-8"))
        h.update(b"\x00")
    return h.hexdigest()


def _fenced_ranges(text):
    """[start, end) char ranges of ``` fenced code blocks."""
    ranges, pos, start = [], 0, None
    for line in text.splitlines(keepends=True):
        if line.lstrip().startswith("```"):
            if start is None:
                start = pos
            else:
                ranges.append((start, pos + len(line)))
                start = None
        pos += len(line)
    if start is not None:
        ranges.append((start, len(text)))
    return ranges


def _code_ranges(text):
    """Fenced blocks plus inline `code` spans outside them (same as the JS renderer)."""
    fences = _fenced_ranges(text)
    inline = [(m.start(), m.end()) for m in re.finditer(r"`[^`\n]*`", text)
              if not _in_ranges(m.start(), fences)]
    return fences + inline


def _in_ranges(i, ranges):
    return any(a <= i < b for a, b in ranges)


def _math_ranges(text):
    ranges = []
    for rx in MATH_RES:
        for m in rx.finditer(text):
            if not any(a <= m.start() < b for a, b in ranges):
                ranges.append((m.start(), m.end()))
    return ranges


def find_clozes(text):
    """List of dicts {num, start, end, body, hint} for every well-formed cloze
    outside fenced code. `end` is exclusive (after the closing `}}`)."""
    fences = _code_ranges(text)
    out, i = [], 0
    while True:
        m = CLOZE_OPEN_RE.search(text, i)
        if not m:
            break
        if _in_ranges(m.start(), fences):
            i = m.end()
            continue
        j, depth, seps = m.end(), 0, []
        close = None
        while j < len(text):
            ch = text[j]
            if ch == "\\" and j + 1 < len(text):
                j += 2
                continue
            if ch == "{":
                depth += 1
            elif ch == "}":
                if depth > 0:
                    depth -= 1
                elif text.startswith("}}", j):
                    close = j
                    break
            elif ch == ":" and depth == 0 and text.startswith("::", j):
                seps.append(j)
                j += 2
                continue
            j += 1
        if close is None:
            i = m.end()
            continue
        inner = text[m.end():close]
        body, hint = inner, None
        if seps:
            cut = seps[-1] - m.end()
            body, hint = inner[:cut], inner[cut + 2:].strip() or None
        out.append({"num": int(m.group(1)), "start": m.start(), "end": close + 2,
                    "body": body, "hint": hint})
        i = close + 2
    return out


def render_cloze(text, target=None, mode="plain"):
    """Replace cloze syntax. mode: 'plain' (just the body), 'prompt' (target
    group blanked), 'answer' (target group highlighted)."""
    clozes = find_clozes(text)
    if not clozes:
        return text
    maths = _math_ranges(text)
    parts, last = [], 0
    for c in clozes:
        parts.append(text[last:c["start"]])
        body = c["body"]
        in_math = _in_ranges(c["start"], maths)
        if mode != "plain" and c["num"] == target:
            if mode == "prompt":
                label = c["hint"] or "…"
                parts.append("\\boxed{\\text{" + (c["hint"] or "?") + "}}" if in_math
                             else BLANK_HTML.format(label))
            else:
                parts.append("\\boxed{" + body + "}" if in_math else REVEAL_HTML.format(body))
        else:
            parts.append(body)
        last = c["end"]
    parts.append(text[last:])
    return "".join(parts)


def find_qa_cards(text):
    """:::card fences -> list of {key, question, answer, start, end} (line based)."""
    lines = text.splitlines(keepends=True)
    fences = _fenced_ranges(text)
    out, pos, i = [], 0, 0
    offsets = []
    for ln in lines:
        offsets.append(pos)
        pos += len(ln)
    while i < len(lines):
        m = CARD_OPEN_RE.match(lines[i].rstrip("\n"))
        if not m or _in_ranges(offsets[i], fences):
            i += 1
            continue
        j = i + 1
        while j < len(lines) and lines[j].rstrip() != ":::":
            j += 1
        if j >= len(lines):
            break
        body = lines[i + 1:j]
        sep = next((k for k, ln in enumerate(body) if ln.rstrip() == "---"), None)
        if sep is not None:
            q = "".join(body[:sep]).strip()
            a = "".join(body[sep + 1:]).strip()
            if q and a:
                key = "q-" + (m.group(1) or hashlib.sha1(
                    re.sub(r"\s+", " ", q).strip().lower().encode("utf-8")).hexdigest()[:12])
                out.append({"key": key, "question": q, "answer": a,
                            "start": offsets[i], "end": offsets[j] + len(lines[j])})
        i = j + 1
    return out


def _remove_spans(text, spans):
    parts, last = [], 0
    for a, b in sorted(spans):
        parts.append(text[last:a])
        last = b
    parts.append(text[last:])
    return "".join(parts)


def parse_block_cards(content):
    """Cards authored in a block -> {card_key: {kind, prompt_md, answer_md}}."""
    body = strip_notes(content)
    qa = find_qa_cards(body)
    cards = {}
    for c in qa:
        cards[c["key"]] = {
            "kind": "qa",
            "prompt_md": render_cloze(c["question"]),
            "answer_md": render_cloze(c["answer"]),
        }
    # Clozes are rendered against the block text without its Q/A fences.
    prose = _remove_spans(body, [(c["start"], c["end"]) for c in qa]).strip()
    for num in sorted({c["num"] for c in find_clozes(prose)}):
        cards[f"c{num}"] = {
            "kind": "cloze",
            "prompt_md": render_cloze(prose, num, "prompt"),
            "answer_md": render_cloze(prose, num, "answer"),
        }
    return cards


def block_card(content, title, concept_name):
    """Whole-block recall card ("what do you know about X?")."""
    heading = " › ".join(x for x in (concept_name, title) if x) or "Block"
    body = render_cloze(strip_notes(content)).strip()
    prompt = f"**{heading}**\n\n_Recall the content of this block._"
    return {"kind": "block", "prompt_md": prompt, "answer_md": body}


def llm_card_key(question):
    norm = re.sub(r"\s+", " ", question or "").strip().lower()
    return "llm-" + hashlib.sha1(norm.encode("utf-8")).hexdigest()[:12]


def card_content_key(question, answer):
    return tuple(re.sub(r"\s+", " ", text or "").strip().casefold() for text in (question, answer))


# Prompt shared by the local worker (Ollama) and the OpenAI fallback.
CARDS_SYSTEM_PROMPT = (
    "You maintain the spaced-repetition flashcards for one study note. "
    "Return STRICT JSON only, exactly this shape:\n"
    '{"cards": [{"question": string, "answer": string}]}\n'
    "The list you return REPLACES the note's current AI cards, so return the "
    "complete set for the note as it is now.\n"
    "Rules:\n"
    "- Write in the SAME LANGUAGE as the note.\n"
    "- One atomic fact per card (minimum information principle). Prefer "
    "'why'/'how'/'when' questions, definitions and formulas over trivia.\n"
    "- The question must be answerable without seeing the note; include the "
    "needed context, but never the answer itself.\n"
    "- Answers are short: one sentence or one formula.\n"
    "- Keep math in LaTeX with $...$ (inline) or $$...$$ (display); copy "
    "formulas exactly from the note.\n"
    "- Only use information from the note. Do not invent facts.\n"
    "- If a CURRENT CARD is still correct and useful, keep it: copy its question "
    "EXACTLY, character by character (you may improve its answer). Drop current "
    "cards the note no longer supports.\n"
    "- FAILED CARDS are questions the learner keeps forgetting: do not repeat "
    "them; replace each with 1-2 simpler, more concrete cards.\n"
    "- Do not duplicate the OTHER CARDS (written by the learner).\n"
    "- RELATED CARDS come from other blocks of the same concept. Avoid creating "
    "another card that tests the same fact, even if the question is phrased differently. "
    "Keep cards that test a genuinely different aspect or require a distinct answer. "
    "Preserve useful current cards and their exact questions when possible.\n"
    "- Notes with nothing worth memorising (e.g. only a chart) get an empty list.\n"
    "- Output ONLY the JSON object."
)


def build_cards_prompt(job):
    def bullets(items, fmt):
        return "\n".join(fmt(x) for x in items) or "(none)"

    current = bullets(job.get("current_cards") or [],
                      lambda c: f"- Q: {c['question'][:300]}\n  A: {c['answer'][:300]}")
    failed = bullets(job.get("failed_cards") or [], lambda q: f"- {q[:300]}")
    other = bullets(job.get("existing_prompts") or [], lambda q: f"- {q[:200]}")
    related = bullets(job.get("related_cards") or [],
                      lambda c: f"- Q: {c['question'][:150]}\n  A: {c['answer'][:150]}")
    content = (job.get("content") or "")[:6000]
    return (
        f"CONCEPT: {job.get('concept_name') or '(unknown)'}\n"
        f"BLOCK: {job.get('block_title') or '(untitled)'} [{job.get('block_type') or 'note'}]\n\n"
        f"NOTE:\n{content}\n\n"
        f"CURRENT CARDS (keep valid ones with the exact same question):\n{current}\n\n"
        f"FAILED CARDS (rewrite, do not repeat):\n{failed}\n\n"
        f"OTHER CARDS (do not duplicate):\n{other}\n\n"
        f"RELATED CARDS FROM OTHER BLOCKS (avoid redundant facts):\n{related}\n\n"
        f"Return at most {job.get('max_cards') or 8} cards in JSON."
    )

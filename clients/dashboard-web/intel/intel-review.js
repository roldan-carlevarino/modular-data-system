// ============================================================
// INTEL REVIEW — spaced repetition (FSRS) over Intel blocks.
//
// Card syntax inside a block (mirrors backend/app/api/intel_cards.py):
//   {{c1::hidden text}}  {{c2::hidden::hint}}      cloze deletions
//   :::card {#optional-id}\nQuestion\n---\nAnswer\n:::   Q/A card
// Whole blocks can also be enrolled, and the local knowledge worker (or
// OpenAI while it is offline) can suggest Q/A cards that wait in the inbox.
// ============================================================

(function () {
  const RATINGS = [
    { value: 1, key: '1', label: 'Again', cls: 'again' },
    { value: 2, key: '2', label: 'Hard', cls: 'hard' },
    { value: 3, key: '3', label: 'Good', cls: 'good' },
    { value: 4, key: '4', label: 'Easy', cls: 'easy' },
  ];
  const KATEX_DELIMS = [
    { left: '$$', right: '$$', display: true },
    { left: '\\[', right: '\\]', display: true },
    { left: '\\(', right: '\\)', display: false },
    { left: '$', right: '$', display: false },
  ];

  // ---------------------------------------------------------------
  // Syntax rendering for the normal Intel view (called by contentToHtml
  // after math has been swapped for placeholders).
  // ---------------------------------------------------------------
  function findClozes(text) {
    const out = [];
    const open = /\{\{c(\d+)::/g;
    let m;
    while ((m = open.exec(text))) {
      let j = m.index + m[0].length, depth = 0, close = -1;
      const seps = [];
      while (j < text.length) {
        const ch = text[j];
        if (ch === '\\' && j + 1 < text.length) { j += 2; continue; }
        if (ch === '{') depth++;
        else if (ch === '}') {
          if (depth > 0) depth--;
          else if (text.startsWith('}}', j)) { close = j; break; }
        } else if (ch === ':' && depth === 0 && text.startsWith('::', j)) {
          seps.push(j); j += 2; continue;
        }
        j++;
      }
      if (close < 0) continue;
      const start = m.index + m[0].length;
      const cut = seps.length ? seps[seps.length - 1] : close;
      out.push({
        num: Number(m[1]), start: m.index, end: close + 2,
        body: text.slice(start, cut),
        hint: seps.length ? text.slice(cut + 2, close).trim() : null,
      });
      open.lastIndex = close + 2;
    }
    return out;
  }

  function replaceClozes(text, fn) {
    const list = findClozes(text);
    if (!list.length) return text;
    let out = '', last = 0;
    for (const c of list) {
      out += text.slice(last, c.start) + fn(c);
      last = c.end;
    }
    return out + text.slice(last);
  }

  function stripCloze(text) {
    return text && text.includes('{{c') ? replaceClozes(text, c => c.body) : text;
  }

  const QA_FENCE = /^:::card(?:[ \t]+\{#[A-Za-z0-9_-]{1,40}\})?[ \t]*\n([\s\S]*?)\n---[ \t]*\n([\s\S]*?)\n:::[ \t]*$/gm;

  function renderCardSyntax(text) {
    if (!text || (!text.includes('{{c') && !text.includes(':::card'))) return text;
    // Leave fenced and inline code untouched.
    return text.split(/(```[\s\S]*?```|`[^`\n]*`)/).map((part, i) => {
      if (i % 2) return part;
      part = part.replace(QA_FENCE, (_, q, a) =>
        `\n<div class="intel-qa"><div class="intel-qa__q">\n\n${q}\n\n</div><div class="intel-qa__a">\n\n${a}\n\n</div></div>\n`);
      return replaceClozes(part, c =>
        `<span class="cloze-mark" title="Cloze c${c.num}${c.hint ? ' · hint: ' + escapeHtml(c.hint) : ''}">${c.body}</span>`);
    }).join('');
  }

  window.renderIntelCardSyntax = renderCardSyntax;
  window.stripIntelCloze = stripCloze;

  // ---------------------------------------------------------------
  // Helpers
  // ---------------------------------------------------------------
  const state = {
    view: 'home',
    scope: 'all',
    queue: [],
    index: 0,
    current: null,
    revealed: false,
    shownAt: 0,
    session: null,
    busy: false,
    lastFocus: null,
  };

  let overlay = null;

  function el(tag, attrs = {}, children = []) {
    const node = document.createElement(tag);
    for (const [k, v] of Object.entries(attrs)) {
      if (v === null || v === undefined || v === false) continue;
      if (k === 'class') node.className = v;
      else if (k === 'text') node.textContent = v;
      else if (k.startsWith('on')) node.addEventListener(k.slice(2), v);
      else node.setAttribute(k, v === true ? '' : v);
    }
    (Array.isArray(children) ? children : [children]).forEach(c => {
      if (c === null || c === undefined || c === false) return;
      node.appendChild(typeof c === 'string' ? document.createTextNode(c) : c);
    });
    return node;
  }

  function formatInterval(seconds) {
    if (seconds == null) return '';
    const m = seconds / 60, h = m / 60, d = h / 24;
    if (m < 1) return '<1m';
    if (h < 1) return `${Math.round(m)}m`;
    if (d < 1) return `${Math.round(h)}h`;
    if (d < 30) return `${Math.round(d)}d`;
    if (d < 365) return `${Math.round(d / 30)}mo`;
    return `${(d / 365).toFixed(1)}y`;
  }

  function toast(msg, kind = 'info') {
    let t = document.getElementById('irToast');
    if (!t) {
      t = el('div', { id: 'irToast', class: 'ir-toast', role: 'status', 'aria-live': 'polite' });
      document.body.appendChild(t);
    }
    t.textContent = msg;
    t.dataset.kind = kind;
    t.classList.add('is-visible');
    clearTimeout(t._tid);
    t._tid = setTimeout(() => t.classList.remove('is-visible'), 3200);
  }

  function errMsg(err) {
    return (err && (err.detail || err.message)) || 'Something went wrong';
  }

  async function renderRich(target, md) {
    const text = typeof resolveB2Images === 'function' ? await resolveB2Images(md || '') : (md || '');
    target.innerHTML = contentToHtml(text);
    if (typeof renderMathInElement === 'function') {
      renderMathInElement(target, { delimiters: KATEX_DELIMS, throwOnError: false, strict: false });
    }
    target.querySelectorAll('.mermaid-render').forEach(async (div) => {
      if (typeof mermaid === 'undefined') return;
      try {
        const { svg } = await mermaid.render('ir-mermaid-' + Math.random().toString(36).slice(2), decodeDataAttr(div.dataset.mermaidCode));
        div.innerHTML = svg;
      } catch (err) {
        div.innerHTML = `<pre class="diagram-error">\u26a0 ${escapeHtml(err.message || 'Diagram error')}</pre>`;
      }
    });
    if (typeof renderCharts === 'function') renderCharts(target);
    if (typeof renderExcels === 'function') renderExcels(target);
  }

  // Same DOM shape as Intel blocks so card content gets the paper typography.
  function paper(cls) {
    const content = el('div', { class: 'block-content' });
    const wrap = el('div', { class: `knowledge-block ir-paper ${cls}` }, [content]);
    return { wrap, content };
  }

  function crumbsOf(c) {
    const parts = [c.concept_name, c.block_title].filter(Boolean);
    if (parts.length === 2 && parts[0].trim().toLowerCase() === parts[1].trim().toLowerCase()) parts.pop();
    return parts.join(' › ');
  }

  function currentScope() {
    const ks = typeof knowledgeState !== 'undefined' ? knowledgeState : {};
    const params = {};
    if (state.scope === 'concept' && ks.concept_id) params.concept_id = ks.concept_id;
    if (state.scope === 'project' && ks.project_id) params.project_id = ks.project_id;
    return params;
  }

  function conceptName(id) {
    const list = typeof cachedConcepts !== 'undefined' && Array.isArray(cachedConcepts) ? cachedConcepts : [];
    const c = list.find(x => String(x.id) === String(id));
    return c ? c.name : null;
  }

  function projectName(id) {
    const sel = document.getElementById('projectSelect');
    const opt = sel && [...sel.options].find(o => o.value === String(id));
    return opt ? opt.textContent : `#${id}`;
  }

  // ---------------------------------------------------------------
  // Overlay shell
  // ---------------------------------------------------------------
  function buildOverlay() {
    overlay = el('div', { class: 'ir-backdrop', id: 'intelReviewOverlay', onclick: (e) => { if (e.target === overlay) close(); } }, [
      el('div', { class: 'ir-panel', role: 'dialog', 'aria-modal': 'true', 'aria-labelledby': 'irTitle' }, [
        el('header', { class: 'ir-header' }, [
          el('h2', { id: 'irTitle', class: 'ir-title', text: 'Review' }),
          el('nav', { class: 'ir-tabs', role: 'tablist' }, [
            tabBtn('home', 'Review'),
            tabBtn('inbox', 'Inbox'),
            tabBtn('stats', 'Stats'),
          ]),
          el('button', { class: 'ir-close', type: 'button', 'aria-label': 'Close review', onclick: close, text: '×' }),
        ]),
        el('div', { class: 'ir-body' }),
      ]),
    ]);
    document.body.appendChild(overlay);
  }

  function tabBtn(view, label) {
    return el('button', {
      class: 'ir-tab', type: 'button', role: 'tab', 'data-view': view,
      onclick: () => show(view),
    }, [label, el('span', { class: 'ir-tab__count', 'data-count': view })]);
  }

  function body() {
    return overlay.querySelector('.ir-body');
  }

  function setTabCount(view, n) {
    const c = overlay && overlay.querySelector(`[data-count="${view}"]`);
    if (c) c.textContent = n ? String(n) : '';
  }

  function open(view = 'home', opts = {}) {
    if (!overlay) buildOverlay();
    state.lastFocus = document.activeElement;
    const ks = typeof knowledgeState !== 'undefined' ? knowledgeState : {};
    state.scope = opts.scope || (ks.concept_id ? 'concept' : ks.project_id ? 'project' : 'all');
    overlay.classList.add('is-open');
    document.body.classList.add('ir-open');
    show(view, opts);
  }

  function close() {
    if (!overlay) return;
    if (state.view === 'session' && state.session && state.session.reviewed) refreshAfterReviews();
    overlay.classList.remove('is-open');
    document.body.classList.remove('ir-open');
    state.view = 'home';
    if (state.lastFocus && state.lastFocus.focus) state.lastFocus.focus();
  }

  function show(view, opts = {}) {
    state.view = view;
    overlay.querySelectorAll('.ir-tab').forEach(t => {
      const active = t.dataset.view === view || (view === 'session' && t.dataset.view === 'home');
      t.classList.toggle('is-active', active);
      t.setAttribute('aria-selected', active ? 'true' : 'false');
    });
    const b = body();
    b.innerHTML = '';
    b.dataset.view = view;
    ({ home: renderHome, inbox: renderInbox, stats: renderStats, session: renderSession, block: renderBlockCards }[view])(b, opts);
    refreshInboxCount();
  }

  // ---------------------------------------------------------------
  // Home: scope + counts + concept tools
  // ---------------------------------------------------------------
  async function renderHome(b) {
    const ks = typeof knowledgeState !== 'undefined' ? knowledgeState : {};
    const scopeSel = el('select', { class: 'ir-select', 'aria-label': 'Review scope', onchange: (e) => { state.scope = e.target.value; show('home'); } }, [
      el('option', { value: 'all', text: 'Everything' }),
      ks.project_id ? el('option', { value: 'project', text: `Project: ${projectName(ks.project_id)}` }) : null,
      ks.concept_id ? el('option', { value: 'concept', text: `Concept: ${conceptName(ks.concept_id) || '#' + ks.concept_id} (+ children)` }) : null,
    ]);
    if (![...scopeSel.options].some(o => o.value === state.scope)) state.scope = 'all';
    scopeSel.value = state.scope;

    const counts = el('div', { class: 'ir-counts' }, [el('div', { class: 'ir-muted', text: 'Loading…' })]);
    const startBtn = el('button', { class: 'ir-btn ir-btn--primary', type: 'button', disabled: true, text: 'Start review', onclick: startSession });

    b.appendChild(el('div', { class: 'ir-home' }, [
      el('div', { class: 'ir-row' }, [el('label', { class: 'ir-label', text: 'Scope' }), scopeSel]),
      counts,
      el('div', { class: 'ir-row ir-row--actions' }, [startBtn]),
      ks.concept_id ? conceptTools(ks.concept_id) : el('p', { class: 'ir-muted ir-small', text: 'Select a concept in the sidebar to enroll its blocks or generate cards with the LLM.' }),
      syntaxHelp(),
    ]));

    try {
      const q = await api.get('/knowledge/review/queue', { query: { ...currentScope(), limit: 1 } });
      counts.innerHTML = '';
      counts.append(
        countTile(q.due_total, 'due'),
        countTile(q.new_total, 'new', q.new_total ? `${q.new_today_remaining} left today` : null),
      );
      startBtn.disabled = !(q.cards && q.cards.length);
      if (startBtn.disabled) {
        counts.appendChild(el('p', { class: 'ir-muted ir-small', text: q.due_total || q.new_total
          ? 'Nothing to study right now — new cards may be waiting for their prerequisite block or today\'s new-card limit.'
          : 'No cards yet. Add {{c1::cloze}} or :::card syntax to a block, enroll blocks, or generate cards.' }));
      } else {
        startBtn.focus();
      }
    } catch (err) {
      counts.innerHTML = '';
      counts.appendChild(el('p', { class: 'ir-error', text: errMsg(err) }));
    }
  }

  function countTile(n, label, sub) {
    return el('div', { class: 'ir-count' }, [
      el('div', { class: 'ir-count__n', text: String(n ?? 0) }),
      el('div', { class: 'ir-count__label', text: label }),
      sub ? el('div', { class: 'ir-count__sub', text: sub }) : null,
    ]);
  }

  function conceptTools(conceptId) {
    const status = el('p', { class: 'ir-muted ir-small', 'aria-live': 'polite' });
    const name = conceptName(conceptId) || `#${conceptId}`;
    const run = (fn) => async () => {
      try { status.textContent = await fn(); } catch (err) { status.textContent = errMsg(err); }
    };
    return el('div', { class: 'ir-tools' }, [
      el('div', { class: 'ir-label', text: `Concept tools · ${name} (+ children)` }),
      el('div', { class: 'ir-row ir-row--wrap' }, [
        el('button', { class: 'ir-btn', type: 'button', text: 'Enroll whole blocks', title: 'One “recall this block” card per block', onclick: run(async () => {
          const r = await api.post('/knowledge/review/enroll', { concept_id: conceptId });
          show('home');
          return `${r.enrolled} of ${r.blocks} blocks enrolled.`;
        }) }),
        el('button', { class: 'ir-btn', type: 'button', text: 'Unenroll', title: 'Suspend the whole-block cards (history is kept)', onclick: run(async () => {
          const r = await api.post('/knowledge/review/unenroll', { concept_id: conceptId });
          return `${r.suspended} block cards suspended.`;
        }) }),
        el('button', { class: 'ir-btn ir-btn--ai', type: 'button', text: '✨ Generate cards (LLM)', onclick: run(async () => {
          const r = await api.post('/knowledge/cards/generate', { concept_id: conceptId });
          return queuedMessage(r);
        }) }),
      ]),
      status,
      jobStatus(),
    ]);
  }

  function queuedMessage(r) {
    if (!r.enqueued) return 'Already queued.';
    return r.provider === 'openai'
      ? `${r.enqueued} block(s) queued. The local worker is offline, so OpenAI is generating them — suggestions will appear in the Inbox shortly.`
      : `${r.enqueued} block(s) queued. The local worker will add suggestions to the Inbox.`;
  }

  function jobStatus() {
    const p = el('p', { class: 'ir-muted ir-small' });
    api.get('/knowledge/cards/jobs').then(j => {
      const c = j.counts || {};
      const waiting = (c.pending || 0) + (c.in_progress || 0);
      const parts = [];
      if (waiting) {
        parts.push(j.worker_online
          ? `${waiting} generation job(s) waiting for the local worker`
          : j.openai_fallback
            ? `${waiting} generation job(s) running on OpenAI (local worker offline)`
            : `${waiting} generation job(s) waiting — local worker offline`);
      }
      if (j.recent_failures && j.recent_failures.length) parts.push(`${j.recent_failures.length} failed in the last 24h (${j.recent_failures[0].error || 'error'})`);
      p.textContent = parts.join(' · ');
    }).catch(() => {});
    return p;
  }

  function syntaxHelp() {
    const pre = (t) => el('pre', { class: 'ir-code', text: t });
    return el('details', { class: 'ir-help' }, [
      el('summary', { text: 'How to write cards inside a block' }),
      el('p', { text: 'Cloze deletions — one card per number, the rest of the block is context:' }),
      pre('La varianza es {{c1::$E[(X-\\mu)^2]$}} y su raíz es la {{c2::desviación típica::σ}}.'),
      el('p', { text: 'Question / answer cards (optional stable id):' }),
      pre(':::card {#bayes-denominator}\n¿Qué representa P(B) en Bayes?\n---\nLa evidencia, que normaliza el posterior.\n:::'),
      el('p', { class: 'ir-muted ir-small', text: 'Cards sync every time the block is saved and keep their history while the cloze number / card id stays the same. In the editor type /cloze or /card.' }),
    ]);
  }

  // ---------------------------------------------------------------
  // Session
  // ---------------------------------------------------------------
  async function startSession() {
    try {
      const q = await api.get('/knowledge/review/queue', { query: { ...currentScope(), limit: 200 } });
      if (!q.cards.length) { toast('Nothing to review right now'); return; }
      state.queue = q.cards;
      state.index = 0;
      state.session = { reviewed: 0, correct: 0, again: 0, startedAt: Date.now(), leeches: 0 };
      show('session');
    } catch (err) {
      toast(errMsg(err), 'error');
    }
  }

  function renderSession(b) {
    if (state.index >= state.queue.length) {
      // Keys on the summary screen must not act on the last (already graded) card.
      state.current = null;
      state.revealed = false;
      return renderSummary(b);
    }
    const card = state.current = state.queue[state.index];
    state.revealed = false;
    state.shownAt = performance.now();

    const total = state.queue.length;
    const progress = el('div', { class: 'ir-progress', role: 'progressbar', 'aria-valuemin': '0', 'aria-valuemax': String(total), 'aria-valuenow': String(state.index) }, [
      el('div', { class: 'ir-progress__bar', style: `width:${(state.index / total) * 100}%` }),
    ]);
    const crumbs = crumbsOf(card);
    const front = paper('ir-card__front');
    const back = paper('ir-card__back');
    back.wrap.hidden = true;
    const actions = el('div', { class: 'ir-actions' }, [
      el('button', { class: 'ir-btn ir-btn--primary ir-reveal', type: 'button', onclick: reveal }, ['Show answer ', el('kbd', { text: 'Space' })]),
    ]);

    b.append(
      el('div', { class: 'ir-session' }, [
        el('div', { class: 'ir-session__meta' }, [
          el('span', { class: 'ir-muted ir-small', text: `${state.index + 1} / ${total}` }),
          el('span', { class: 'ir-crumbs', text: crumbs }),
          el('span', { class: `ir-badge ir-badge--${card.kind}`, text: card.reps ? card.kind : `new · ${card.kind}` }),
        ]),
        progress,
        el('article', { class: 'ir-card', 'aria-live': 'polite' }, [front.wrap, back.wrap]),
        actions,
        el('div', { class: 'ir-secondary' }, [
          el('button', { class: 'ir-link', type: 'button', onclick: suspendCurrent }, ['Suspend ', el('kbd', { text: 'S' })]),
          el('button', { class: 'ir-link', type: 'button', onclick: () => goToBlock(card) }, ['Open block ', el('kbd', { text: 'E' })]),
        ]),
      ])
    );
    renderRich(front.content, card.prompt_md).then(() => {
      // Long blocks: bring the gap into view inside the scrollable card.
      const gap = front.content.querySelector('.cloze-blank');
      if (gap) front.wrap.scrollTop = Math.max(0, gap.offsetTop - front.wrap.clientHeight / 3);
    });
    actions.querySelector('.ir-reveal').focus();
  }

  async function reveal() {
    if (state.view !== 'session' || state.revealed || !state.current) return;
    state.revealed = true;
    const card = state.current;
    const b = body();
    const front = b.querySelector('.ir-card__front .block-content');
    const back = b.querySelector('.ir-card__back');
    if (card.kind === 'cloze') {
      // The answer is the same text with the gap filled in: replace in place.
      await renderRich(front, card.answer_md);
    } else {
      back.hidden = false;
      await renderRich(back.querySelector('.block-content'), card.answer_md);
    }
    const actions = b.querySelector('.ir-actions');
    actions.innerHTML = '';
    RATINGS.forEach(r => {
      actions.appendChild(el('button', {
        class: `ir-btn ir-grade ir-grade--${r.cls}`, type: 'button', 'data-rating': r.value,
        onclick: () => grade(r.value),
      }, [
        el('span', { class: 'ir-grade__label', text: r.label }),
        el('span', { class: 'ir-grade__ivl', text: formatInterval(card.intervals && card.intervals[r.value]) }),
        el('kbd', { text: r.key }),
      ]));
    });
    actions.querySelector('.ir-grade--good').focus();
  }

  async function grade(rating) {
    if (!state.revealed || state.busy || !state.current) return;
    state.busy = true;
    const card = state.current;
    const duration = Math.round(performance.now() - state.shownAt);
    body().querySelectorAll('.ir-grade').forEach(btn => { btn.disabled = true; });
    try {
      const res = await api.post(`/knowledge/review/cards/${card.id}/grade`, { rating, duration_ms: duration, client: 'web' });
      state.session.reviewed++;
      if (rating > 1) state.session.correct++; else state.session.again++;
      if (res.leech) {
        state.session.leeches++;
        toast('Forgotten too often — card suspended as a leech. Consider rewriting the block.', 'warn');
      }
      if (res.requeue) state.queue.push({ ...card, ...res, intervals: res.intervals || card.intervals });
      state.index++;
      show('session');
    } catch (err) {
      toast(errMsg(err), 'error');
      body().querySelectorAll('.ir-grade').forEach(btn => { btn.disabled = false; });
    } finally {
      state.busy = false;
    }
  }

  async function suspendCurrent() {
    const card = state.current;
    if (!card || state.busy) return;
    try {
      await api.patch(`/knowledge/cards/${card.id}`, { status: 'suspended' });
      state.queue = state.queue.filter((c, i) => i < state.index || c.id !== card.id);
      toast('Card suspended');
      show('session');
    } catch (err) {
      toast(errMsg(err), 'error');
    }
  }

  function renderSummary(b) {
    const s = state.session || { reviewed: 0, correct: 0, again: 0, startedAt: Date.now() };
    const mins = ((Date.now() - s.startedAt) / 60000).toFixed(1);
    const pct = s.reviewed ? Math.round((s.correct / s.reviewed) * 100) : 0;
    b.appendChild(el('div', { class: 'ir-summary' }, [
      el('h3', { text: 'Session complete' }),
      el('div', { class: 'ir-counts' }, [
        countTile(s.reviewed, 'reviews'),
        countTile(`${pct}%`, 'recalled'),
        countTile(mins, 'minutes'),
      ]),
      s.leeches ? el('p', { class: 'ir-small', text: `${s.leeches} leech card(s) suspended — see Inbox › Leeches.` }) : null,
      el('div', { class: 'ir-row ir-row--actions' }, [
        el('button', { class: 'ir-btn ir-btn--primary', type: 'button', text: 'Done', onclick: close }),
        el('button', { class: 'ir-btn', type: 'button', text: 'Back to overview', onclick: () => show('home') }),
      ]),
    ]));
    refreshAfterReviews();
    b.querySelector('.ir-btn--primary').focus();
  }

  function goToBlock(card) {
    close();
    const id = String(card.concept_id);
    const item = document.querySelector(`.concept-item[data-concept-id="${CSS.escape(id)}"]`);
    const nameEl = item && item.querySelector(':scope > .concept-name');
    if (nameEl && !item.classList.contains('active')) nameEl.click();
    else if (!nameEl && typeof knowledgeState !== 'undefined') {
      knowledgeState.concept_id = card.concept_id;
      if (typeof fetchKnowledge === 'function') fetchKnowledge();
    }
    const started = Date.now();
    const timer = setInterval(() => {
      const blockEl = document.querySelector(`.knowledge-block[data-block-id="${CSS.escape(String(card.block_id))}"]`);
      if (blockEl || Date.now() - started > 4000) {
        clearInterval(timer);
        if (blockEl) {
          blockEl.scrollIntoView({ block: 'center', behavior: 'smooth' });
          blockEl.classList.add('ir-flash');
          setTimeout(() => blockEl.classList.remove('ir-flash'), 1600);
        }
      }
    }, 100);
  }

  // ---------------------------------------------------------------
  // Inbox: LLM suggestions + leeches
  // ---------------------------------------------------------------
  async function renderInbox(b) {
    const list = el('div', { class: 'ir-list' }, [el('p', { class: 'ir-muted', text: 'Loading…' })]);
    const leechList = el('div', { class: 'ir-list' });
    const approveAll = el('button', { class: 'ir-btn', type: 'button', text: 'Approve all', hidden: true });
    b.append(
      el('div', { class: 'ir-section-head' }, [el('h3', { text: 'Suggested cards' }), approveAll]),
      el('p', { class: 'ir-muted ir-small', text: 'Generated by the local knowledge worker (or OpenAI while it is offline). Approve to add them to your reviews, edit first, or discard.' }),
      list,
      el('h3', { class: 'ir-section-title', text: 'Leeches' }),
      el('p', { class: 'ir-muted ir-small', text: 'Cards forgotten 6+ times. Rewriting the block usually helps more than repeating.' }),
      leechList,
    );
    try {
      const [pending, leeches] = await Promise.all([
        api.get('/knowledge/cards', { query: { status: 'pending' } }),
        api.get('/knowledge/cards', { query: { status: 'leech' } }),
      ]);
      list.innerHTML = '';
      if (!pending.length) list.appendChild(el('p', { class: 'ir-muted', text: 'Inbox is empty.' }));
      pending.forEach(c => list.appendChild(inboxItem(c)));
      approveAll.hidden = pending.length < 2;
      approveAll.onclick = async () => {
        approveAll.disabled = true;
        try {
          await Promise.all(pending.map(c => api.patch(`/knowledge/cards/${c.id}`, { status: 'active' })));
          toast(`${pending.length} cards approved`);
        } catch (err) { toast(errMsg(err), 'error'); }
        show('inbox');
      };
      if (!leeches.length) leechList.appendChild(el('p', { class: 'ir-muted', text: 'No leeches. 🎉' }));
      leeches.forEach(c => leechList.appendChild(leechItem(c)));
    } catch (err) {
      list.innerHTML = '';
      list.appendChild(el('p', { class: 'ir-error', text: errMsg(err) }));
    }
  }

  function cardHeader(c) {
    return el('div', { class: 'ir-item__head' }, [
      el('span', { class: 'ir-crumbs', text: crumbsOf(c) }),
      el('span', { class: `ir-badge ir-badge--${c.kind}`, text: c.kind }),
    ]);
  }

  function inboxItem(c) {
    const q = paper('ir-item__q');
    const a = paper('ir-item__a');
    renderRich(q.content, c.prompt_md);
    renderRich(a.content, c.answer_md);
    const item = el('div', { class: 'ir-item' }, [cardHeader(c), q.wrap, a.wrap]);
    const act = (label, cls, fn) => el('button', { class: `ir-btn ir-btn--sm ${cls || ''}`, type: 'button', text: label, onclick: fn });
    const actions = el('div', { class: 'ir-item__actions' }, [
      act('✔ Approve', 'ir-btn--primary', async () => {
        try { await api.patch(`/knowledge/cards/${c.id}`, { status: 'active' }); item.remove(); refreshInboxCount(); }
        catch (err) { toast(errMsg(err), 'error'); }
      }),
      act('✎ Edit', '', () => editInboxItem(c, item)),
      act('✖ Discard', 'ir-btn--danger', async () => {
        try { await api.delete(`/knowledge/cards/${c.id}`); item.remove(); refreshInboxCount(); }
        catch (err) { toast(errMsg(err), 'error'); }
      }),
    ]);
    item.appendChild(actions);
    return item;
  }

  function editInboxItem(c, item) {
    const q = el('textarea', { class: 'ir-textarea', rows: '3', 'aria-label': 'Question' });
    const a = el('textarea', { class: 'ir-textarea', rows: '4', 'aria-label': 'Answer' });
    q.value = c.prompt_md;
    a.value = c.answer_md;
    const form = el('div', { class: 'ir-item ir-item--edit' }, [
      cardHeader(c),
      el('label', { class: 'ir-label', text: 'Question' }), q,
      el('label', { class: 'ir-label', text: 'Answer' }), a,
      el('div', { class: 'ir-item__actions' }, [
        el('button', { class: 'ir-btn ir-btn--sm ir-btn--primary', type: 'button', text: 'Save & approve', onclick: async () => {
          try {
            await api.patch(`/knowledge/cards/${c.id}`, { prompt_md: q.value, answer_md: a.value, status: 'active' });
            form.remove();
            refreshInboxCount();
          } catch (err) { toast(errMsg(err), 'error'); }
        } }),
        el('button', { class: 'ir-btn ir-btn--sm', type: 'button', text: 'Cancel', onclick: () => form.replaceWith(inboxItem(c)) }),
      ]),
    ]);
    item.replaceWith(form);
    q.focus();
  }

  function leechItem(c) {
    const q = paper('ir-item__q');
    renderRich(q.content, c.prompt_md);
    const item = el('div', { class: 'ir-item' }, [cardHeader(c), q.wrap]);
    item.appendChild(el('div', { class: 'ir-item__actions' }, [
      el('button', { class: 'ir-btn ir-btn--sm', type: 'button', text: 'Open block', onclick: () => goToBlock(c) }),
      el('button', { class: 'ir-btn ir-btn--sm', type: 'button', text: 'Reactivate', onclick: async () => {
        try { await api.patch(`/knowledge/cards/${c.id}`, { status: 'active' }); item.remove(); }
        catch (err) { toast(errMsg(err), 'error'); }
      } }),
    ]));
    return item;
  }

  async function refreshInboxCount() {
    try {
      const s = await api.get('/knowledge/review/stats');
      setTabCount('inbox', s.pending + s.leeches);
      updateBadge(s.due_now);
    } catch (_) { /* badge is best-effort */ }
  }

  // ---------------------------------------------------------------
  // Stats + settings
  // ---------------------------------------------------------------
  async function renderStats(b) {
    b.appendChild(el('p', { class: 'ir-muted', text: 'Loading…' }));
    let s;
    try {
      s = await api.get('/knowledge/review/stats', { query: currentScope() });
    } catch (err) {
      b.innerHTML = '';
      b.appendChild(el('p', { class: 'ir-error', text: errMsg(err) }));
      return;
    }
    b.innerHTML = '';
    const retention = s.retention_30d == null ? '—' : `${Math.round(s.retention_30d * 100)}%`;
    b.append(
      el('div', { class: 'ir-counts ir-counts--grid' }, [
        countTile(s.due_now, 'due now'),
        countTile(s.new, 'new'),
        countTile(s.reviewed_today, 'reviewed today', `${s.minutes_today} min`),
        countTile(retention, 'retention (30d)', `target ${Math.round(s.settings.desired_retention * 100)}%`),
        countTile(s.active, 'active cards'),
        countTile(s.suspended + s.leeches, 'suspended', s.leeches ? `${s.leeches} leeches` : null),
      ]),
      el('h3', { class: 'ir-section-title', text: 'Next 14 days' }),
      forecastChart(s.forecast),
      el('h3', { class: 'ir-section-title', text: 'Settings' }),
      settingsForm(s.settings),
    );
  }

  function forecastChart(rows) {
    const byDate = Object.fromEntries((rows || []).map(r => [r.date, r.count]));
    const days = [];
    const today = new Date();
    for (let i = 0; i < 14; i++) {
      const d = new Date(today.getFullYear(), today.getMonth(), today.getDate() + i);
      const key = `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, '0')}-${String(d.getDate()).padStart(2, '0')}`;
      // Overdue cards are counted on day 0.
      const n = i === 0
        ? Object.entries(byDate).filter(([k]) => k <= key).reduce((acc, [, v]) => acc + v, 0)
        : (byDate[key] || 0);
      days.push({ label: i === 0 ? 'today' : d.toLocaleDateString(undefined, { weekday: 'short', day: 'numeric' }), n });
    }
    const max = Math.max(1, ...days.map(d => d.n));
    return el('div', { class: 'ir-forecast', role: 'img', 'aria-label': 'Cards due per day for the next 14 days' },
      days.map(d => el('div', { class: 'ir-forecast__col', title: `${d.label}: ${d.n}` }, [
        el('span', { class: 'ir-forecast__n', text: d.n ? String(d.n) : '' }),
        el('div', { class: 'ir-forecast__bar', style: `height:${(d.n / max) * 100}%` }),
        el('span', { class: 'ir-forecast__label', text: d.label }),
      ])));
  }

  function settingsForm(settings) {
    const field = (name, label, attrs, help) => el('label', { class: 'ir-field' }, [
      el('span', { class: 'ir-label', text: label }),
      el('input', { class: 'ir-input', name, type: 'number', value: String(settings[name]), ...attrs }),
      help ? el('span', { class: 'ir-muted ir-small', text: help }) : null,
    ]);
    const status = el('span', { class: 'ir-muted ir-small', 'aria-live': 'polite' });
    const form = el('form', { class: 'ir-settings', onsubmit: async (e) => {
      e.preventDefault();
      const data = Object.fromEntries(new FormData(form).entries());
      try {
        await api.put('/knowledge/review/settings', {
          desired_retention: Number(data.desired_retention),
          new_per_day: Number(data.new_per_day),
          max_reviews: Number(data.max_reviews),
        });
        status.textContent = 'Saved';
      } catch (err) { status.textContent = errMsg(err); }
    } }, [
      field('desired_retention', 'Target retention', { min: '0.7', max: '0.99', step: '0.01' }, 'Higher = more reviews. 0.9 is a good default; 0.95 before an exam.'),
      field('new_per_day', 'New cards per day', { min: '0', max: '200', step: '1' }),
      field('max_reviews', 'Max reviews per session', { min: '10', max: '2000', step: '1' }),
      el('div', { class: 'ir-row' }, [el('button', { class: 'ir-btn ir-btn--primary', type: 'submit', text: 'Save' }), status]),
    ]);
    return form;
  }

  // ---------------------------------------------------------------
  // Per-block card manager (opened from the block header in Manage mode)
  // ---------------------------------------------------------------
  async function renderBlockCards(b, { blockId, title } = {}) {
    overlay.querySelector('#irTitle').textContent = 'Review';
    const list = el('div', { class: 'ir-list' }, [el('p', { class: 'ir-muted', text: 'Loading…' })]);
    const status = el('p', { class: 'ir-muted ir-small', 'aria-live': 'polite' });
    const reload = () => show('block', { blockId, title });
    b.append(
      el('div', { class: 'ir-section-head' }, [el('h3', { text: `Cards · ${title || 'block #' + blockId}` })]),
      el('div', { class: 'ir-row ir-row--wrap' }, [
        el('button', { class: 'ir-btn', type: 'button', text: 'Enroll whole block', onclick: async () => {
          try { await api.post('/knowledge/review/enroll', { block_ids: [blockId] }); reload(); } catch (err) { status.textContent = errMsg(err); }
        } }),
        el('button', { class: 'ir-btn ir-btn--ai', type: 'button', text: '✨ Generate with LLM', onclick: async () => {
          try {
            const r = await api.post('/knowledge/cards/generate', { block_ids: [blockId] });
            status.textContent = queuedMessage(r);
          } catch (err) { status.textContent = errMsg(err); }
        } }),
      ]),
      status,
      list,
      syntaxHelp(),
    );
    try {
      const cards = await api.get('/knowledge/cards', { query: { block_id: blockId } });
      list.innerHTML = '';
      if (!cards.length) list.appendChild(el('p', { class: 'ir-muted', text: 'No cards for this block yet.' }));
      cards.forEach(c => list.appendChild(blockCardItem(c, reload)));
    } catch (err) {
      list.innerHTML = '';
      list.appendChild(el('p', { class: 'ir-error', text: errMsg(err) }));
    }
  }

  function blockCardItem(c, reload) {
    const q = paper('ir-item__q');
    renderRich(q.content, c.prompt_md);
    const due = c.due && c.reps ? new Date(c.due).toLocaleDateString() : null;
    const meta = c.status === 'active'
      ? (c.reps ? `reviewed ${c.reps}× · due ${due}${c.lapses ? ` · ${c.lapses} lapses` : ''}` : 'new')
      : c.status;
    const patch = (body) => async () => {
      try { await api.patch(`/knowledge/cards/${c.id}`, body); reload(); } catch (err) { toast(errMsg(err), 'error'); }
    };
    const actions = [];
    if (c.status === 'active') actions.push(['Suspend', patch({ status: 'suspended' })]);
    if (c.status === 'suspended' || c.status === 'leech' || c.status === 'pending') actions.push([c.status === 'pending' ? 'Approve' : 'Activate', patch({ status: 'active' })]);
    if (c.source === 'llm') actions.push(['Delete', async () => {
      try { await api.delete(`/knowledge/cards/${c.id}`); reload(); } catch (err) { toast(errMsg(err), 'error'); }
    }]);
    return el('div', { class: `ir-item ir-item--${c.status}` }, [
      el('div', { class: 'ir-item__head' }, [
        el('span', { class: `ir-badge ir-badge--${c.kind}`, text: `${c.kind} · ${c.card_key}` }),
        el('span', { class: 'ir-muted ir-small', text: `${c.source} · ${meta}` }),
      ]),
      q.wrap,
      actions.length ? el('div', { class: 'ir-item__actions' }, actions.map(([label, fn]) =>
        el('button', { class: 'ir-btn ir-btn--sm', type: 'button', text: label, onclick: fn }))) : null,
    ]);
  }

  // ---------------------------------------------------------------
  // Sidebar button badge + concept-tree mastery dots
  // ---------------------------------------------------------------
  function updateBadge(n) {
    const badge = document.querySelector('#intelReviewBtn .ir-btn-badge');
    if (badge) {
      badge.textContent = n ? String(n) : '';
      badge.hidden = !n;
    }
  }

  let masteryReq = 0;
  async function decorateTree() {
    const tree = document.getElementById('conceptTree');
    if (!tree || (typeof isDemoUser === 'function' && isDemoUser())) return;
    const seq = ++masteryReq;
    let rows;
    try {
      const ks = typeof knowledgeState !== 'undefined' ? knowledgeState : {};
      rows = await api.get('/knowledge/review/mastery', { query: ks.project_id ? { project_id: ks.project_id } : {} });
    } catch (_) { return; }
    if (seq !== masteryReq) return;
    const byId = new Map(rows.map(r => [String(r.concept_id), r]));
    tree.querySelectorAll('.concept-item[data-concept-id]').forEach(item => {
      item.querySelector(':scope > .ir-dot')?.remove();
      const m = byId.get(item.dataset.conceptId);
      if (!m) return;
      const r = m.retrievability;
      const level = r == null ? 'new' : r >= 0.9 ? 'good' : r >= 0.75 ? 'warn' : 'bad';
      const label = r == null
        ? `${m.cards} new card(s), not studied yet`
        : `Recall ≈ ${Math.round(r * 100)}% · ${m.due} due · ${m.cards} card(s)`;
      const dot = el('span', { class: `ir-dot ir-dot--${level}`, title: label, role: 'img', 'aria-label': label });
      const name = item.querySelector(':scope > .concept-name');
      if (name) name.after(dot);
    });
  }

  function refreshAfterReviews() {
    decorateTree();
    refreshInboxCount();
  }

  // ---------------------------------------------------------------
  // Wiring
  // ---------------------------------------------------------------
  function onKey(e) {
    if (!overlay || !overlay.classList.contains('is-open')) return;
    if (e.key === 'Escape') { e.preventDefault(); close(); return; }
    const t = e.target;
    if (t && (t.tagName === 'INPUT' || t.tagName === 'TEXTAREA' || t.tagName === 'SELECT' || t.isContentEditable)) return;
    if (state.view !== 'session' || !state.current || e.metaKey || e.ctrlKey || e.altKey) return;
    if (!state.revealed && (e.key === ' ' || e.key === 'Enter')) { e.preventDefault(); reveal(); return; }
    if (state.revealed && ['1', '2', '3', '4'].includes(e.key)) { e.preventDefault(); grade(Number(e.key)); return; }
    if (e.key === 's' || e.key === 'S') { e.preventDefault(); suspendCurrent(); return; }
    if (e.key === 'e' || e.key === 'E') { e.preventDefault(); goToBlock(state.current); }
  }

  document.addEventListener('keydown', onKey);
  document.addEventListener('intel:concepts-rendered', decorateTree);
  document.addEventListener('click', (e) => {
    const btn = e.target.closest && e.target.closest('.block-cards-btn');
    if (!btn) return;
    e.preventDefault();
    const blockEl = btn.closest('.knowledge-block');
    const title = blockEl && blockEl.querySelector('.block-title');
    open('block', { blockId: Number(btn.dataset.blockId), title: title ? title.textContent : '' });
  });

  document.addEventListener('DOMContentLoaded', () => {
    const btn = document.getElementById('intelReviewBtn');
    if (btn) btn.addEventListener('click', () => open('home'));
    // Keyboard shortcut: R opens the review when the Intel tab is active.
    document.addEventListener('keydown', (e) => {
      if (e.key !== 'r' && e.key !== 'R') return;
      if (e.metaKey || e.ctrlKey || e.altKey || (overlay && overlay.classList.contains('is-open'))) return;
      const tab = document.getElementById('tab4');
      if (!tab || !tab.checked) return;
      const t = e.target;
      if (t && (t.tagName === 'INPUT' || t.tagName === 'TEXTAREA' || t.tagName === 'SELECT' || t.isContentEditable)) return;
      e.preventDefault();
      open('home');
    });
    if (typeof isAuthenticated === 'function' && isAuthenticated() && !(typeof isDemoUser === 'function' && isDemoUser())) {
      refreshInboxCount();
    }
  });

  window.IntelReview = { open, close, decorateTree, findClozes };
})();

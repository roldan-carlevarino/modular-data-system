// ============================================================
// AGENT — shared UI kit: DOM builder, icons, toasts, dialogs,
// markdown, diffs, empty/error/loading states and formatting.
// Exposed as window.AgentUI; used by agent/agent.js, agent/views/*
// and the Home card (home/agent.js).
// ============================================================

(function () {
  'use strict';

  // ---------- DOM ----------

  /** h('div.a.b', {attrs}, ...children) — children may be strings, nodes, arrays or null. */
  function h(tag, attrs, ...children) {
    const [name, ...classes] = tag.split('.');
    const el = document.createElement(name || 'div');
    if (classes.length) el.className = classes.join(' ');
    if (attrs && (typeof attrs !== 'object' || attrs instanceof Node || Array.isArray(attrs))) {
      children.unshift(attrs);
      attrs = null;
    }
    for (const [k, v] of Object.entries(attrs || {})) {
      if (v == null || v === false) continue;
      if (k === 'class') el.className = [el.className, v].filter(Boolean).join(' ');
      else if (k === 'dataset') Object.assign(el.dataset, v);
      else if (k === 'style' && typeof v === 'object') Object.assign(el.style, v);
      else if (k.startsWith('on') && typeof v === 'function') el.addEventListener(k.slice(2).toLowerCase(), v);
      else if (v === true) el.setAttribute(k, '');
      else el.setAttribute(k, v);
    }
    append(el, children);
    return el;
  }

  function append(el, children) {
    for (const c of children.flat(Infinity)) {
      if (c == null || c === false) continue;
      el.append(c instanceof Node ? c : document.createTextNode(String(c)));
    }
    return el;
  }

  // ---------- icons (24x24, stroke) ----------

  const ICONS = {
    bot: '<rect x="4" y="8" width="16" height="12" rx="3"/><path d="M12 4v4M9 13h.01M15 13h.01M9.5 17h5"/>',
    spark: '<path d="M12 3l1.8 5.2L19 10l-5.2 1.8L12 17l-1.8-5.2L5 10l5.2-1.8z"/><path d="M19 17l.7 1.8L21.5 19.5l-1.8.7L19 22l-.7-1.8-1.8-.7 1.8-.7z"/>',
    check: '<path d="M5 12.5l4.5 4.5L19 7.5"/>',
    x: '<path d="M6 6l12 12M18 6L6 18"/>',
    undo: '<path d="M9 14L4 9l5-5"/><path d="M4 9h10.5a5.5 5.5 0 010 11H11"/>',
    play: '<path d="M7 5v14l11-7z"/>',
    settings: '<circle cx="12" cy="12" r="3"/><path d="M19.4 15a1.7 1.7 0 00.3 1.8l.1.1a2 2 0 11-2.8 2.8l-.1-.1a1.7 1.7 0 00-1.8-.3 1.7 1.7 0 00-1 1.5V21a2 2 0 11-4 0v-.1a1.7 1.7 0 00-1.1-1.5 1.7 1.7 0 00-1.8.3l-.1.1a2 2 0 11-2.8-2.8l.1-.1a1.7 1.7 0 00.3-1.8 1.7 1.7 0 00-1.5-1H3a2 2 0 110-4h.1a1.7 1.7 0 001.5-1.1 1.7 1.7 0 00-.3-1.8l-.1-.1a2 2 0 112.8-2.8l.1.1a1.7 1.7 0 001.8.3H9a1.7 1.7 0 001-1.5V3a2 2 0 114 0v.1a1.7 1.7 0 001 1.5 1.7 1.7 0 001.8-.3l.1-.1a2 2 0 112.8 2.8l-.1.1a1.7 1.7 0 00-.3 1.8V9a1.7 1.7 0 001.5 1H21a2 2 0 110 4h-.1a1.7 1.7 0 00-1.5 1z"/>',
    message: '<path d="M21 12a8 8 0 01-11.6 7.1L4 20l1-4.6A8 8 0 1121 12z"/>',
    inbox: '<path d="M22 12h-6l-2 3h-4l-2-3H2"/><path d="M5.5 5h13L22 12v6a2 2 0 01-2 2H4a2 2 0 01-2-2v-6z"/>',
    activity: '<path d="M22 12h-4l-3 8L9 4l-3 8H2"/>',
    target: '<circle cx="12" cy="12" r="9"/><circle cx="12" cy="12" r="5"/><circle cx="12" cy="12" r="1"/>',
    alert: '<path d="M12 3l9.5 17h-19z"/><path d="M12 10v4M12 17.5h.01"/>',
    clock: '<circle cx="12" cy="12" r="9"/><path d="M12 7v5l3 2"/>',
    chevronRight: '<path d="M9 6l6 6-6 6"/>',
    chevronDown: '<path d="M6 9l6 6 6-6"/>',
    external: '<path d="M14 4h6v6M20 4l-9 9"/><path d="M18 14v5a1 1 0 01-1 1H5a1 1 0 01-1-1V7a1 1 0 011-1h5"/>',
    refresh: '<path d="M20 11a8 8 0 00-14.3-4.9L4 8"/><path d="M4 4v4h4"/><path d="M4 13a8 8 0 0014.3 4.9L20 16"/><path d="M20 20v-4h-4"/>',
    trash: '<path d="M4 7h16M10 11v6M14 11v6"/><path d="M6 7l1 13h10l1-13M9 7V4h6v3"/>',
    edit: '<path d="M4 20h4L19 9l-4-4L4 16z"/><path d="M13.5 6.5l4 4"/>',
    plus: '<path d="M12 5v14M5 12h14"/>',
    send: '<path d="M4 12l16-8-6 16-2.5-6.5z"/><path d="M11.5 13.5L20 4"/>',
    bell: '<path d="M6 17V11a6 6 0 0112 0v6l1.5 2h-15z"/><path d="M10 21h4"/>',
    file: '<path d="M14 3H6a1 1 0 00-1 1v16a1 1 0 001 1h12a1 1 0 001-1V8z"/><path d="M14 3v5h5M9 13h6M9 17h6"/>',
    tree: '<circle cx="6" cy="6" r="2"/><circle cx="6" cy="18" r="2"/><circle cx="18" cy="12" r="2"/><path d="M6 8v8M8 6h4a4 4 0 014 4v0M8 18h4a4 4 0 004-4"/>',
    user: '<circle cx="12" cy="8" r="4"/><path d="M4 21a8 8 0 0116 0"/>',
    calendar: '<rect x="3" y="5" width="18" height="16" rx="2"/><path d="M3 10h18M8 3v4M16 3v4"/>',
    list: '<path d="M9 6h11M9 12h11M9 18h11M4 6h.01M4 12h.01M4 18h.01"/>',
    link: '<path d="M10 14a4 4 0 005.7 0l3-3a4 4 0 00-5.7-5.7l-1 1"/><path d="M14 10a4 4 0 00-5.7 0l-3 3a4 4 0 005.7 5.7l1-1"/>',
    brain: '<path d="M9 4a3 3 0 00-3 3 3 3 0 00-2 5 3 3 0 002 5 3 3 0 003 3h1V4z"/><path d="M15 4a3 3 0 013 3 3 3 0 012 5 3 3 0 01-2 5 3 3 0 01-3 3h-1V4z"/>',
    wallet: '<rect x="3" y="6" width="18" height="14" rx="2"/><path d="M3 10h18M16 15h2"/>',
    pause: '<path d="M8 5v14M16 5v14"/>',
    info: '<circle cx="12" cy="12" r="9"/><path d="M12 11v6M12 7.5h.01"/>',
  };

  function icon(name, size = 16, label) {
    const svg = document.createElementNS('http://www.w3.org/2000/svg', 'svg');
    svg.setAttribute('viewBox', '0 0 24 24');
    svg.setAttribute('width', size);
    svg.setAttribute('height', size);
    svg.setAttribute('fill', 'none');
    svg.setAttribute('stroke', 'currentColor');
    svg.setAttribute('stroke-width', '1.8');
    svg.setAttribute('stroke-linecap', 'round');
    svg.setAttribute('stroke-linejoin', 'round');
    svg.classList.add('ag-icon');
    if (label) {
      svg.setAttribute('role', 'img');
      svg.setAttribute('aria-label', label);
    } else {
      svg.setAttribute('aria-hidden', 'true');
    }
    svg.innerHTML = ICONS[name] || ICONS.info;
    return svg;
  }

  // ---------- buttons ----------

  /** button(label, {variant, icon, onClick, title, busyLabel}) — disables itself while onClick runs. */
  function button(label, opts = {}) {
    const cls = ['ag-btn', opts.variant ? `ag-btn--${opts.variant}` : '', opts.size ? `ag-btn--${opts.size}` : '',
      !label ? 'ag-btn--icon' : ''].filter(Boolean).join(' ');
    const b = h('button', { type: opts.type || 'button', class: cls, title: opts.title,
      'aria-label': opts.title && !label ? opts.title : null },
      opts.icon ? icon(opts.icon, opts.iconSize || 15) : null, label ? h('span', label) : null);
    if (opts.onClick) {
      b.addEventListener('click', async (e) => {
        e.stopPropagation();
        if (b.disabled) return;
        b.disabled = true;
        b.classList.add('is-busy');
        try { await opts.onClick(e); } finally { b.disabled = false; b.classList.remove('is-busy'); }
      });
    }
    return b;
  }

  function chip(text, variant = 'neutral', iconName) {
    return h(`span.ag-chip.ag-chip--${variant}`, iconName ? icon(iconName, 12) : null, text);
  }

  // ---------- formatting ----------

  const rtf = typeof Intl !== 'undefined' && Intl.RelativeTimeFormat
    ? new Intl.RelativeTimeFormat('en', { numeric: 'auto' }) : null;

  function timeAgo(iso) {
    if (!iso) return '';
    const s = (new Date(iso).getTime() - Date.now()) / 1000;
    const abs = Math.abs(s);
    const [v, unit] = abs < 45 ? [0, 'second'] : abs < 3600 ? [s / 60, 'minute'] : abs < 86400 ? [s / 3600, 'hour']
      : abs < 86400 * 30 ? [s / 86400, 'day'] : [s / (86400 * 30), 'month'];
    if (!rtf) return new Date(iso).toLocaleString();
    return unit === 'second' ? 'just now' : rtf.format(Math.round(v), unit);
  }

  function dateTime(iso) {
    return iso ? new Date(iso).toLocaleString(undefined, { dateStyle: 'medium', timeStyle: 'short' }) : '';
  }

  function shortDate(iso) {
    return iso ? new Date(iso.length === 10 ? iso + 'T00:00:00' : iso)
      .toLocaleDateString(undefined, { day: 'numeric', month: 'short' }) : '';
  }

  function money(v) {
    const n = Number(v || 0);
    return `$${n < 0.1 && n > 0 ? n.toFixed(3) : n.toFixed(2)}`;
  }

  function duration(startIso, endIso) {
    if (!startIso || !endIso) return '';
    const s = Math.max(0, (new Date(endIso) - new Date(startIso)) / 1000);
    return s < 60 ? `${Math.round(s)} s` : `${Math.floor(s / 60)} min ${Math.round(s % 60)} s`;
  }

  function pct(v) { return v == null ? '—' : `${Math.round(v * 100)}%`; }

  function errMessage(err) {
    if (!err) return 'Something went wrong';
    const d = err.detail ?? err.message;
    if (Array.isArray(d)) return d.map(x => `${(x.loc || []).slice(1).join('.')}: ${x.msg}`).join('; ');
    if (err.status === 0 || err.name === 'TypeError') return 'Network error — check your connection';
    return typeof d === 'string' ? d : 'Something went wrong';
  }

  // ---------- markdown (sanitized) ----------

  function markdown(text, { inline = false } = {}) {
    const el = h(inline ? 'span.ag-md' : 'div.ag-md');
    if (typeof marked === 'undefined' || typeof DOMPurify === 'undefined') {
      el.textContent = text || '';
      return el;
    }
    const html = inline ? marked.parseInline(text || '') : marked.parse(text || '', { breaks: true, gfm: true });
    el.innerHTML = DOMPurify.sanitize(html, { USE_PROFILES: { html: true } });
    el.querySelectorAll('a').forEach(a => { a.target = '_blank'; a.rel = 'noopener noreferrer'; });
    if (typeof renderMathInElement === 'function') {
      try {
        renderMathInElement(el, { delimiters: [{ left: '$$', right: '$$', display: true },
          { left: '$', right: '$', display: false }], throwOnError: false });
      } catch (_) { /* leave raw TeX */ }
    }
    return el;
  }

  // ---------- states ----------

  function skeleton(lines = 3) {
    return h('div.ag-skeleton', { 'aria-busy': 'true', 'aria-label': 'Loading' },
      Array.from({ length: lines }, (_, i) => h('div.ag-skeleton__line', { style: { width: `${92 - i * 17}%` } })));
  }

  function emptyState({ icon: iconName = 'info', title, text, actions = [] }) {
    return h('div.ag-empty', h('div.ag-empty__icon', icon(iconName, 22)), title ? h('p.ag-empty__title', title) : null,
      text ? h('p.ag-empty__text', text) : null, actions.length ? h('div.ag-empty__actions', actions) : null);
  }

  function errorState(err, retry) {
    return h('div.ag-empty.ag-empty--error', h('div.ag-empty__icon', icon('alert', 22)),
      h('p.ag-empty__title', 'Could not load this'), h('p.ag-empty__text', errMessage(err)),
      retry ? h('div.ag-empty__actions', button('Try again', { icon: 'refresh', onClick: retry })) : null);
  }

  const loadSeq = new WeakMap();

  /** Render the result of an async loader into `root` with loading and error states.
   *  Only the latest call for a given root renders (older, slower responses are dropped). */
  async function load(root, loader, render, { lines = 3, keep = false } = {}) {
    const seq = (loadSeq.get(root) || 0) + 1;
    loadSeq.set(root, seq);
    if (!keep) root.replaceChildren(skeleton(lines));
    try {
      const data = await loader();
      if (loadSeq.get(root) !== seq) return null;
      root.replaceChildren(...[].concat(render(data) || []));
      return data;
    } catch (err) {
      if (loadSeq.get(root) !== seq) return null;
      root.replaceChildren(errorState(err, () => load(root, loader, render, { lines })));
      return null;
    }
  }

  /** Stable signature of API data, to skip re-rendering when nothing changed. */
  function signature(data) {
    try { return JSON.stringify(data); } catch (_) { return String(Math.random()); }
  }

  // ---------- toasts ----------

  function toastHost() {
    let host = document.getElementById('agToasts');
    if (!host) {
      host = h('div.ag-toasts', { id: 'agToasts', role: 'status', 'aria-live': 'polite' });
      document.body.append(host);
    }
    return host;
  }

  /** toast('Saved', {kind: 'success'|'error'|'info', action: {label, onClick}, timeout}) */
  function toast(message, { kind = 'info', action, timeout = 4500 } = {}) {
    const iconName = { success: 'check', error: 'alert', info: 'info' }[kind] || 'info';
    const el = h(`div.ag-toast.ag-toast--${kind}`, icon(iconName, 16), h('span.ag-toast__msg', message));
    const close = () => { el.classList.add('is-leaving'); setTimeout(() => el.remove(), 180); };
    if (action) {
      el.append(h('button.ag-toast__action', { type: 'button', onClick: async () => { close(); await action.onClick(); } },
        action.label));
    }
    el.append(h('button.ag-toast__close', { type: 'button', 'aria-label': 'Dismiss', onClick: close }, icon('x', 14)));
    toastHost().append(el);
    if (timeout) setTimeout(close, timeout);
    return close;
  }

  // ---------- dialogs (native <dialog>: focus trap, Esc, backdrop) ----------

  function dialog({ title, body, actions = [], wide = false, onClose }) {
    const dlg = h(`dialog.ag-dialog${wide ? '.ag-dialog--wide' : ''}`, { 'aria-labelledby': 'agDialogTitle' });
    const close = (value) => { dlg.returnValue = value ?? ''; dlg.close(); };
    dlg.append(
      h('header.ag-dialog__header', h('h3.ag-dialog__title', { id: 'agDialogTitle' }, title),
        button('', { icon: 'x', variant: 'ghost', title: 'Close', onClick: () => close('') })),
      h('div.ag-dialog__body', body),
      actions.length ? h('footer.ag-dialog__footer', actions.map(a => typeof a === 'function' ? a(close) : a)) : null);
    dlg.addEventListener('click', (e) => { if (e.target === dlg) close(''); });
    dlg.addEventListener('close', () => { onClose?.(dlg.returnValue); dlg.remove(); });
    document.body.append(dlg);
    dlg.showModal();
    return { el: dlg, close };
  }

  function confirmDialog({ title, text, confirmLabel = 'Confirm', danger = false }) {
    return new Promise(resolve => {
      dialog({
        title,
        body: h('p.ag-dialog__text', text),
        actions: [
          (close) => button('Cancel', { variant: 'ghost', onClick: () => close('cancel') }),
          (close) => button(confirmLabel, { variant: danger ? 'danger' : 'primary', onClick: () => close('ok') }),
        ],
        onClose: (v) => resolve(v === 'ok'),
      });
    });
  }

  // ---------- diff ----------

  function lineDiff(a, b) {
    const x = a ? a.split('\n') : [], y = b ? b.split('\n') : [];
    const n = x.length, m = y.length;
    if (n * m > 400000) return [...x.map(t => ['-', t]), ...y.map(t => ['+', t])];
    const dp = Array.from({ length: n + 1 }, () => new Uint32Array(m + 1));
    for (let i = n - 1; i >= 0; i--) {
      for (let j = m - 1; j >= 0; j--) {
        dp[i][j] = x[i] === y[j] ? dp[i + 1][j + 1] + 1 : Math.max(dp[i + 1][j], dp[i][j + 1]);
      }
    }
    const out = [];
    let i = 0, j = 0;
    while (i < n && j < m) {
      if (x[i] === y[j]) out.push([' ', x[i++], j++]);
      else if (dp[i + 1][j] >= dp[i][j + 1]) out.push(['-', x[i++]]);
      else out.push(['+', y[j++]]);
    }
    while (i < n) out.push(['-', x[i++]]);
    while (j < m) out.push(['+', y[j++]]);
    return out;
  }

  /** Unified diff with old/new line numbers; long unchanged runs collapse (click to expand). */
  function diffView(before, after, { context = 2 } = {}) {
    const rows = [];
    let oldNo = 0, newNo = 0;
    for (const [op, text] of lineDiff((before || '').replace(/\s+$/, ''), (after || '').replace(/\s+$/, ''))) {
      if (op !== '+') oldNo++;
      if (op !== '-') newNo++;
      rows.push({ op, text, oldNo: op === '+' ? '' : oldNo, newNo: op === '-' ? '' : newNo });
    }
    const keep = rows.map((r, k) => r.op !== ' ' ||
      rows.slice(Math.max(0, k - context), k + context + 1).some(o => o.op !== ' '));
    const table = h('div.ag-diff', { role: 'table', 'aria-label': 'Proposed change' });
    const stats = { add: rows.filter(r => r.op === '+').length, del: rows.filter(r => r.op === '-').length };
    const renderRow = r => h(`div.ag-diff__row${r.op === '+' ? '.is-add' : r.op === '-' ? '.is-del' : ''}`, { role: 'row' },
      h('span.ag-diff__no', r.oldNo), h('span.ag-diff__no', r.newNo),
      h('span.ag-diff__sign', r.op === ' ' ? '' : r.op), h('span.ag-diff__text', r.text || ' '));
    let hidden = [];
    const flush = () => {
      if (!hidden.length) return;
      const group = hidden;
      const fold = h('button.ag-diff__fold', { type: 'button' }, icon('chevronDown', 12),
        `${group.length} unchanged line${group.length > 1 ? 's' : ''}`);
      fold.addEventListener('click', () => fold.replaceWith(...group.map(renderRow)));
      table.append(fold);
      hidden = [];
    };
    rows.forEach((r, k) => {
      if (keep[k]) { flush(); table.append(renderRow(r)); } else hidden.push(r);
    });
    flush();
    return { el: table, stats };
  }

  // ---------- navigation ----------

  function openTab(id) {
    const tab = document.getElementById(id);
    if (tab && !tab.checked) {
      tab.checked = true;
      tab.dispatchEvent(new Event('change', { bubbles: true }));
    }
    window.scrollTo({ top: 0, behavior: 'smooth' });
  }

  /** Jump to a concept in Intel. */
  async function openConcept(conceptId) {
    if (!conceptId) return;
    openTab('tab4');
    const findItem = () => document.querySelector(`.concept-item[data-concept-id="${CSS.escape(String(conceptId))}"]`);
    let item = findItem();
    if (!item && typeof knowledgeState !== 'undefined' && knowledgeState.project_id
        && typeof loadConcepts === 'function') {
      knowledgeState.project_id = null;
      const projectSelect = document.getElementById('projectSelect');
      if (projectSelect) projectSelect.value = '';
      localStorage.removeItem('intel.selectedProjectId');
      if (typeof syncProjectExcelBtn === 'function') syncProjectExcelBtn([]);
      await loadConcepts();
      item = findItem();
    }
    const name = item && item.querySelector(':scope > .concept-name');
    if (name && !item.classList.contains('active')) name.click();
    else if (!name && typeof knowledgeState !== 'undefined' && typeof fetchKnowledge === 'function') {
      knowledgeState.concept_id = conceptId;
      fetchKnowledge();
    }
  }

  window.AgentUI = {
    h, append, icon, button, chip, timeAgo, dateTime, shortDate, money, duration, pct, errMessage, markdown,
    skeleton, emptyState, errorState, load, signature, toast, dialog, confirmDialog, diffView, openTab, openConcept,
  };
})();

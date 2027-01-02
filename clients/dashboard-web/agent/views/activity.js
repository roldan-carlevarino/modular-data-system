// AGENT › Activity — audit trail of changes, session transcripts and AI usage.
(function () {
  'use strict';
  const UI = window.AgentUI;
  const C = window.AgentComponents;
  const { h, icon, button, chip, timeAgo, dateTime, duration, money, shortDate } = UI;

  const PAGE = 30;

  function segmented(options, value, onChange) {
    return h('div.ag-segmented', { role: 'radiogroup', 'aria-label': 'Activity view' }, options.map(([v, text]) =>
      h('button.ag-segmented__opt', { type: 'button', role: 'radio', 'aria-checked': String(v === value),
        class: v === value ? 'is-active' : '', onClick: () => onChange(v) }, text)));
  }

  // ---------- changes ----------

  function changes(root, ctx) {
    const list = h('ul.ag-list');
    const more = h('div.ag-more');
    const cardEl = h('section.ag-card', list, more);
    let lastId = null;
    const reset = () => { lastId = null; list.replaceChildren(); page(); ctx.refresh(); };
    async function page() {
      more.replaceChildren(UI.skeleton(2));
      try {
        const items = await api.get('/agent/actions', { query: { limit: PAGE, ...(lastId ? { before_id: lastId } : {}) } });
        if (!items.length && !lastId) {
          cardEl.replaceWith(UI.emptyState({ icon: 'activity', title: 'No changes yet',
            text: 'Agent changes appear here. Some real-time or irreversible actions cannot be undone.' }));
          return;
        }
        items.forEach(a => list.append(C.actionRow(a, reset)));
        if (items.length) lastId = items[items.length - 1].id;
        more.replaceChildren(items.length === PAGE ? button('Load more', { onClick: page }) : h('p.ag-muted.ag-small', 'End of history'));
      } catch (err) {
        more.replaceChildren(UI.errorState(err, page));
      }
    }
    root.replaceChildren(cardEl);
    page();
  }

  // ---------- sessions ----------

  function stepEl(step) {
    let result = step.result || '';
    let isError = false;
    try { isError = 'error' in JSON.parse(result); } catch (_) { /* clipped JSON */ }
    const args = step.args && Object.keys(step.args).length ? JSON.stringify(step.args, null, 2) : '';
    const details = h('details.ag-step__details',
      h('summary', 'Details'),
      args ? [h('p.ag-step__label', 'Arguments'), h('pre.ag-code', args)] : null,
      h('p.ag-step__label', 'Result'), h('pre.ag-code', result));
    return h(`li.ag-step${isError ? '.is-error' : ''}`,
      h('span.ag-step__n', step.n),
      h('div.ag-step__body',
        h('div.ag-step__head', h('code.ag-step__tool', step.tool), isError ? chip('Error', 'danger') : null),
        details));
  }

  function sessionRow(s, open) {
    const row = h('details.ag-session', { open: !!open });
    const body = h('div.ag-session__body');
    const cost = s.usage ? money(s.usage.cost_usd) : null;
    row.append(h('summary.ag-session__summary',
      h('div.ag-session__line',
        C.sessionStatusChip(s.status),
        h('span.ag-session__trigger', C.TRIGGER[s.trigger] || s.trigger || '—'),
        h('time', { datetime: s.started_at, title: dateTime(s.started_at) }, timeAgo(s.started_at)),
        h('span.ag-session__stats',
          `${s.steps} steps · ${s.writes} actions`, s.finished_at ? ` · ${duration(s.started_at, s.finished_at)}` : '',
          cost ? ` · ${cost}` : '')),
      h('p.ag-session__text', s.status === 'failed' || s.status === 'budget' ? (s.error || '') : (s.summary || ''))),
    body);
    let loaded = false;
    const loadDetail = () => {
      if (loaded || !row.open) return;
      loaded = true;
      UI.load(body, () => api.get(`/agent/sessions/${s.id}`), d => d.steps_log.length
        ? h('ol.ag-steps', d.steps_log.map(stepEl))
        : h('p.ag-muted', 'No tool calls in this session.'), { lines: 4 });
    };
    row.addEventListener('toggle', loadDetail);
    if (open) setTimeout(loadDetail);
    return row;
  }

  function sessions(root, opts) {
    const list = h('div.ag-sessions');
    const more = h('div.ag-more');
    let lastId = null;
    async function page() {
      more.replaceChildren(UI.skeleton(2));
      try {
        const items = await api.get('/agent/sessions', { query: { limit: 20, ...(lastId ? { before_id: lastId } : {}) } });
        if (!items.length && !lastId) {
          root.replaceChildren(UI.emptyState({ icon: 'brain', title: 'No sessions yet',
            text: 'Each time the agent wakes up (your activity, a chat message, every hour) its reasoning is logged here.' }));
          return;
        }
        items.forEach(s => list.append(sessionRow(s, opts.session === s.id)));
        if (items.length) lastId = items[items.length - 1].id;
        if (items.length === 20) more.replaceChildren(button('Load more', { onClick: page }));
        else more.replaceChildren();
      } catch (err) {
        more.replaceChildren(UI.errorState(err, page));
      }
    }
    root.replaceChildren(list, more);
    page();
  }

  // ---------- usage ----------

  function usageChart(days, limit) {
    const W = 640, H = 160, pad = { l: 36, r: 8, t: 10, b: 22 };
    const max = Math.max(limit, ...days.map(d => d.cost_usd)) || 1;
    const bw = (W - pad.l - pad.r) / days.length;
    const y = v => pad.t + (H - pad.t - pad.b) * (1 - v / max);
    const ns = 'http://www.w3.org/2000/svg';
    const el = (tag, attrs, text) => {
      const n = document.createElementNS(ns, tag);
      Object.entries(attrs).forEach(([k, v]) => n.setAttribute(k, v));
      if (text != null) n.textContent = text;
      return n;
    };
    const svg = el('svg', { viewBox: `0 0 ${W} ${H}`, class: 'ag-chart', role: 'img',
      'aria-label': `AI spend over the last ${days.length} days` });
    [0, 0.5, 1].forEach(f => {
      const v = max * f;
      svg.append(el('line', { x1: pad.l, x2: W - pad.r, y1: y(v), y2: y(v), class: 'ag-chart__grid' }));
      svg.append(el('text', { x: pad.l - 6, y: y(v) + 3, class: 'ag-chart__axis', 'text-anchor': 'end' }, `$${v.toFixed(v < 1 ? 2 : 1)}`));
    });
    svg.append(el('line', { x1: pad.l, x2: W - pad.r, y1: y(limit), y2: y(limit), class: 'ag-chart__limit' }));
    days.forEach((d, i) => {
      const x = pad.l + i * bw + bw * 0.18;
      const top = y(d.cost_usd);
      const bar = el('rect', { x, y: top, width: bw * 0.64, height: Math.max(0, H - pad.b - top), rx: 2,
        class: `ag-chart__bar${d.cost_usd >= limit ? ' is-over' : ''}` });
      bar.append(el('title', {}, `${shortDate(d.date)}: ${money(d.cost_usd)} · ${d.calls} calls`));
      svg.append(bar);
      if (i % Math.ceil(days.length / 7) === 0 || i === days.length - 1) {
        svg.append(el('text', { x: x + bw * 0.32, y: H - 6, class: 'ag-chart__axis', 'text-anchor': 'middle' }, shortDate(d.date)));
      }
    });
    return svg;
  }

  function usage(root) {
    UI.load(root, () => api.get('/agent/usage', { query: { days: 30 } }), u => {
      const tokens = u.days.reduce((s, d) => s + d.prompt_tokens + d.completion_tokens, 0);
      const calls = u.days.reduce((s, d) => s + d.calls, 0);
      return h('section.ag-card',
        h('header.ag-card__head', h('h3.ag-card__title', icon('wallet', 15), 'AI usage · last 30 days')),
        h('div.ag-card__body',
          h('dl.ag-stats',
            h('div', h('dt', 'Today'), h('dd', `${money(u.spent_today)} / ${money(u.limit_per_day)}`)),
            h('div', h('dt', '30 days'), h('dd', money(u.total))),
            h('div', h('dt', 'Model calls'), h('dd', calls.toLocaleString())),
            h('div', h('dt', 'Tokens'), h('dd', tokens.toLocaleString()))),
          usageChart(u.days, u.limit_per_day),
          h('p.ag-muted.ag-small', 'The dashed line is the daily budget. When it is reached the agent pauses until midnight; reminders, proposals and undo keep working.')));
    }, { lines: 6 });
  }

  function mount(root, ctx, opts = {}) {
    let tab = opts.tab || 'changes';
    const toolbar = h('div.ag-toolbar');
    const body = h('div.ag-activity__body');
    root.replaceChildren(h('div.ag-activity', toolbar, body));
    const show = (t, o = {}) => {
      tab = t;
      toolbar.replaceChildren(segmented([['changes', 'Changes'], ['sessions', 'Sessions'], ['usage', 'Usage']], tab, v => show(v)));
      // A fresh pane per tab: late responses for a previous tab land in a detached node.
      const pane = h('div.ag-activity__pane');
      body.replaceChildren(pane);
      if (tab === 'changes') changes(pane, ctx);
      else if (tab === 'sessions') sessions(pane, o);
      else usage(pane);
    };
    show(tab, opts);
  }

  window.AgentViews = Object.assign(window.AgentViews || {}, { activity: { mount } });
})();

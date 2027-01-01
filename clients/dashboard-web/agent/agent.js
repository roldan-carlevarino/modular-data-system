// ============================================================
// AGENT tab — shell: header with live status, section navigation,
// polling and the badge on the tab label. Sections live in
// agent/views/*.js and register themselves in window.AgentViews.
// Backend: backend/app/api/agent (GET /agent/overview, ...).
// ============================================================

(function () {
  'use strict';
  const { h, icon, button, toast, money, errMessage } = window.AgentUI;

  const SECTIONS = [
    { id: 'overview', label: 'Overview', icon: 'target' },
    { id: 'inbox', label: 'Inbox', icon: 'inbox' },
    { id: 'chat', label: 'Chat', icon: 'message' },
    { id: 'activity', label: 'Activity', icon: 'activity' },
    { id: 'settings', label: 'Settings', icon: 'settings' },
  ];
  const STORE_KEY = 'agent.section';
  const POLL_MS = 30000;

  const state = {
    built: false,
    section: localStorage.getItem(STORE_KEY) || 'overview',
    overview: null,
    unmount: null,
    listeners: new Set(),
  };
  let els = {};

  // ---------- shared context for sections ----------

  const ctx = {
    get overview() { return state.overview; },
    navigate,
    refresh: refreshOverview,
    /** Subscribe to overview updates; returns an unsubscribe function. */
    onOverview(fn) { state.listeners.add(fn); return () => state.listeners.delete(fn); },
  };

  // ---------- status ----------

  function statusInfo(st) {
    if (!st) return { tone: 'muted', text: 'Connecting…' };
    if (st.mode !== 'brain') return { tone: 'muted', text: 'Rule mode — set OPENAI_API_KEY to enable the AI' };
    if (st.budget.exhausted) return { tone: 'danger', text: 'Paused until tomorrow — daily budget reached' };
    if (st.running_session) return { tone: 'busy', text: 'Thinking…' };
    return { tone: 'ok', text: 'Active' };
  }

  function renderStatus() {
    const o = state.overview;
    const st = o && o.status;
    const info = statusInfo(st);
    const meta = [];
    if (st) {
      if (st.mode === 'brain') {
        meta.push(h('span', st.model));
        meta.push(h('span.ag-header__spend', { title: 'AI spend today / daily budget' },
          `${money(st.budget.spent_today)} / ${money(st.budget.limit)} today`));
      }
      meta.push(h('span', { title: 'The local model on your Mac writes long notes' },
        st.worker_online ? 'Mac writer online' : 'Mac writer offline'));
    }
    els.status.replaceChildren(
      h(`span.ag-dot.ag-dot--${info.tone}`, { 'aria-hidden': 'true' }),
      h('span.ag-header__state', info.text),
      ...meta.flatMap(m => [h('span.ag-header__sep', { 'aria-hidden': 'true' }, '·'), m]));
    const pending = o ? o.counts.pending_proposals + o.counts.open_reminders : 0;
    const badge = els.nav.querySelector('[data-section="inbox"] .ag-nav__badge');
    badge.textContent = pending || '';
    badge.hidden = !pending;
    const tabBadge = document.getElementById('agentTabBadge');
    if (tabBadge) {
      tabBadge.textContent = o ? o.counts.pending_proposals || '' : '';
      tabBadge.hidden = !(o && o.counts.pending_proposals);
      tabBadge.title = 'Proposals waiting for your review';
    }
  }

  async function refreshOverview() {
    try {
      state.overview = await api.get('/agent/overview');
    } catch (err) {
      if (!state.overview) els.status && els.status.replaceChildren(h('span.ag-dot.ag-dot--danger'),
        h('span.ag-header__state', `Unavailable — ${errMessage(err)}`));
      return null;
    }
    if (state.built) renderStatus();
    else updateTabBadge();
    state.listeners.forEach(fn => { try { fn(state.overview); } catch (e) { console.error(e); } });
    return state.overview;
  }

  function updateTabBadge() {
    const tabBadge = document.getElementById('agentTabBadge');
    const n = state.overview ? state.overview.counts.pending_proposals : 0;
    if (tabBadge) { tabBadge.textContent = n || ''; tabBadge.hidden = !n; }
  }

  // ---------- navigation ----------

  function navigate(section, opts = {}) {
    const def = SECTIONS.find(s => s.id === section) ? section : 'overview';
    state.section = def;
    localStorage.setItem(STORE_KEY, def);
    els.nav.querySelectorAll('[role="tab"]').forEach(b => {
      const on = b.dataset.section === def;
      b.setAttribute('aria-selected', String(on));
      b.tabIndex = on ? 0 : -1;
      b.classList.toggle('is-active', on);
    });
    if (typeof state.unmount === 'function') {
      try { state.unmount(); } catch (e) { console.error(e); }
    }
    state.unmount = null;
    els.main.replaceChildren();
    els.main.setAttribute('aria-labelledby', `agentNav-${def}`);
    const view = window.AgentViews && window.AgentViews[def];
    if (!view) {
      els.main.append(window.AgentUI.errorState(new Error(`Section "${def}" is not available`)));
      return;
    }
    state.unmount = view.mount(els.main, ctx, opts) || null;
  }

  function onNavKey(e) {
    const tabs = [...els.nav.querySelectorAll('[role="tab"]')];
    const i = tabs.indexOf(document.activeElement);
    if (i < 0) return;
    const next = e.key === 'ArrowRight' ? tabs[(i + 1) % tabs.length]
      : e.key === 'ArrowLeft' ? tabs[(i - 1 + tabs.length) % tabs.length]
        : e.key === 'Home' ? tabs[0] : e.key === 'End' ? tabs[tabs.length - 1] : null;
    if (next) {
      e.preventDefault();
      next.focus();
      navigate(next.dataset.section);
    }
  }

  // ---------- shell ----------

  function build(root, initial = {}) {
    els.status = h('p.ag-header__status', { 'aria-live': 'polite' });
    els.nav = h('nav.ag-nav', { role: 'tablist', 'aria-label': 'Agent sections', onKeydown: onNavKey },
      SECTIONS.map(s => h('button.ag-nav__tab', {
        type: 'button', role: 'tab', id: `agentNav-${s.id}`, 'aria-controls': 'agentMain',
        dataset: { section: s.id }, onClick: () => navigate(s.id),
      }, icon(s.icon, 15), h('span', s.label), h('span.ag-nav__badge', { hidden: true }))));
    els.main = h('div.ag-main', { id: 'agentMain', role: 'tabpanel', tabindex: '-1' });
    const run = button('Run now', {
      icon: 'play', title: 'Refresh the detectors and let the agent think now',
      onClick: async () => {
        try {
          const res = await api.post('/agent/run');
          const s = res.session || res;
          const msg = s.status === 'done' ? (s.summary || 'Session finished')
            : s.status === 'busy' ? 'The agent is already working' : s.status === 'budget' ? 'Daily budget reached'
              : s.status === 'skipped' ? 'Nothing new to do' : s.error || `Session ${s.status}`;
          toast(msg, { kind: s.status === 'failed' ? 'error' : 'success' });
        } catch (err) {
          toast(errMessage(err), { kind: 'error' });
        }
        await refreshOverview();
      },
    });
    root.replaceChildren(
      h('header.ag-header',
        h('div.ag-header__text', h('h2.ag-header__title', 'Agent'), els.status),
        h('div.ag-header__actions', run)),
      els.nav, els.main);
    state.built = true;
    renderStatus();
    navigate(initial.section || state.section, initial.opts);
  }

  function init() {
    const root = document.getElementById('agentApp');
    if (!root || typeof isAuthenticated !== 'function' || !isAuthenticated()) return;
    if (typeof isDemoUser === 'function' && isDemoUser()) {
      root.replaceChildren(window.AgentUI.emptyState({
        icon: 'bot', title: 'Not available in the demo account',
        text: 'The agent works on private data (notes, goals, calendar).',
      }));
      return;
    }
    const tab = document.getElementById('tab16');
    const ensureBuilt = () => { if (tab.checked && !state.built) build(root); };
    tab.addEventListener('change', ensureBuilt);
    refreshOverview().then(ensureBuilt);
    if (typeof visibleInterval === 'function') visibleInterval(refreshOverview, POLL_MS);
  }

  document.addEventListener('DOMContentLoaded', init);

  window.AgentApp = {
    /** Open the Agent tab at a section, e.g. AgentApp.open('chat', {prefill: '…'}). */
    open(section = 'overview', opts = {}) {
      window.AgentUI.openTab('tab16');
      const root = document.getElementById('agentApp');
      if (!state.built && root) build(root, { section, opts });
      else navigate(section, opts);
    },
    refresh: refreshOverview,
    get overview() { return state.overview; },
    onOverview: ctx.onOverview,
  };
})();

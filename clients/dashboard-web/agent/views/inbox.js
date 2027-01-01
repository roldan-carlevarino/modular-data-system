// AGENT › Inbox — proposed changes to review (with diffs) and reminders.
(function () {
  'use strict';
  const UI = window.AgentUI;
  const C = window.AgentComponents;
  const { h, button } = UI;

  function segmented(options, value, onChange, label) {
    const group = h('div.ag-segmented', { role: 'radiogroup', 'aria-label': label });
    options.forEach(([v, text]) => {
      group.append(h('button.ag-segmented__opt', {
        type: 'button', role: 'radio', 'aria-checked': String(v === value), class: v === value ? 'is-active' : '',
        onClick: () => onChange(v),
      }, text));
    });
    return group;
  }

  function mount(root, ctx, opts = {}) {
    const state = { tab: opts.tab || 'proposals', proposals: 'pending', reminders: 'open' };
    const toolbar = h('div.ag-toolbar');
    const list = h('div.ag-inbox__list');
    root.replaceChildren(h('div.ag-inbox', toolbar, list));

    const counts = () => ctx.overview ? ctx.overview.counts : { pending_proposals: 0, open_reminders: 0 };

    function renderToolbar() {
      const c = counts();
      toolbar.replaceChildren(
        segmented([['proposals', `Proposals${c.pending_proposals ? ` · ${c.pending_proposals}` : ''}`],
          ['reminders', `Reminders${c.open_reminders ? ` · ${c.open_reminders}` : ''}`]], state.tab, (v) => {
          state.tab = v;
          renderToolbar();
          reload();
        }, 'Inbox section'),
        h('div.ag-toolbar__spacer'),
        state.tab === 'proposals'
          ? segmented([['pending', 'Pending'], ['resolved', 'History']], state.proposals, (v) => {
            state.proposals = v; renderToolbar(); reload();
          }, 'Proposal status')
          : segmented([['open', 'Open'], ['done', 'Done'], ['dismissed', 'Dismissed']], state.reminders, (v) => {
            state.reminders = v; renderToolbar(); reload();
          }, 'Reminder status'));
    }

    const changed = () => { reload(); ctx.refresh(); };

    function reload() {
      if (state.tab === 'proposals') {
        return UI.load(list, () => api.get('/agent/proposals', { query: { status: state.proposals, limit: 50 } }), items => {
          if (!items.length) {
            return UI.emptyState(state.proposals === 'pending'
              ? { icon: 'check', title: 'All caught up', text: 'When the agent wants to change one of your notes, goals or your profile, the proposal shows up here for you to accept or reject.' }
              : { icon: 'clock', title: 'No history yet' });
          }
          return items.map(p => C.proposalCard(p, changed));
        }, { lines: 8 });
      }
      return UI.load(list, () => api.get('/agent/reminders', { query: { status: state.reminders, limit: 50 } }), items => {
        if (!items.length) {
          return UI.emptyState(state.reminders === 'open'
            ? { icon: 'bell', title: 'No open reminders', text: 'Reminders the agent raises appear here, on Home and on your watch.' }
            : { icon: 'clock', title: 'Nothing here yet' });
        }
        return h('section.ag-card', h('ul.ag-list', items.map(r => C.reminderRow(r, changed))));
      }, { lines: 5 });
    }

    renderToolbar();
    reload();
    let lastCounts = UI.signature(counts());
    return ctx.onOverview(() => {
      const sig = UI.signature(counts());
      if (sig !== lastCounts) { lastCounts = sig; renderToolbar(); }
    });
  }

  window.AgentViews = Object.assign(window.AgentViews || {}, { inbox: { mount } });
})();

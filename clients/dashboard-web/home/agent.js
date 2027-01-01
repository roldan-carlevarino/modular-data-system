// ============================================================
// HOME — compact Agent card: status, what needs attention and the
// latest message. The full UI is the Agent tab (agent/agent.js),
// whose overview polling also feeds this card.
// ============================================================

(function () {
  'use strict';

  function render(o) {
    const root = document.getElementById('homeAgent');
    if (!root || !window.AgentUI) return;
    const { h, icon, button, markdown } = window.AgentUI;
    const C = window.AgentComponents;
    const open = (section, opts) => window.AgentApp.open(section, opts);
    const st = o.status;
    const state = st.mode !== 'brain' ? ['muted', 'Rule mode']
      : st.budget.exhausted ? ['danger', 'Paused · daily budget reached']
        : st.running_session ? ['busy', 'Thinking…'] : ['ok', 'Active'];
    const counts = [];
    if (o.counts.pending_proposals) {
      counts.push(h('button.home-agent__count', { type: 'button', onClick: () => open('inbox') },
        icon('file', 14), h('strong', o.counts.pending_proposals), ' to review'));
    }
    if (o.counts.open_reminders) {
      counts.push(h('button.home-agent__count', { type: 'button', onClick: () => open('inbox', { tab: 'reminders' }) },
        icon('bell', 14), h('strong', o.counts.open_reminders), ` reminder${o.counts.open_reminders === 1 ? '' : 's'}`));
    }
    const atRisk = (o.goals || []).filter(g => (g.progress?.risks || []).length).length;
    if (atRisk) {
      counts.push(h('button.home-agent__count', { type: 'button', onClick: () => open('overview') },
        icon('alert', 14), h('strong', atRisk), ` goal${atRisk === 1 ? '' : 's'} at risk`));
    }
    const msg = o.last_message;
    root.replaceChildren(
      h('div.home-agent__status', h(`span.ag-dot.ag-dot--${state[0]}`), state[1]),
      counts.length ? h('div.home-agent__counts', counts) : h('p.ag-muted', icon('check', 14), ' Nothing needs your attention.'),
      o.reminders.length ? h('ul.ag-list.ag-list--compact', o.reminders.slice(0, 3).map(r => C.reminderRow(r, window.AgentApp.refresh))) : null,
      msg ? h('div.home-agent__message', { role: 'button', tabindex: '0', title: 'Open the conversation',
        onClick: () => open('chat'), onKeydown: (e) => { if (e.key === 'Enter') open('chat'); } },
      markdown(msg.text.length > 280 ? `${msg.text.slice(0, 280)}…` : msg.text)) : null,
      h('div.home-agent__footer',
        button('Open agent', { size: 'sm', icon: 'bot', onClick: () => open('overview') }),
        button('Chat', { size: 'sm', variant: 'ghost', icon: 'message', onClick: () => open('chat') })));
  }

  document.addEventListener('DOMContentLoaded', () => {
    const root = document.getElementById('homeAgent');
    if (!root || typeof isAuthenticated !== 'function' || !isAuthenticated()) return;
    if (typeof isDemoUser === 'function' && isDemoUser()) {
      root.textContent = 'Not available in the demo account.';
      return;
    }
    if (!window.AgentApp) return;
    root.replaceChildren(window.AgentUI.skeleton(3));
    let last = null;
    const update = (o) => {
      const sig = window.AgentUI.signature(o);
      if (sig !== last) { last = sig; render(o); }
    };
    window.AgentApp.onOverview(update);
    if (window.AgentApp.overview) update(window.AgentApp.overview);
  });
})();

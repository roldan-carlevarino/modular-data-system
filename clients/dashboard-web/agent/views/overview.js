// AGENT › Overview — goals, what needs attention, the agent's latest output and today's numbers.
(function () {
  'use strict';
  const UI = window.AgentUI;
  const C = window.AgentComponents;
  const { h, icon, button, chip, timeAgo, dateTime, money, markdown } = UI;

  const INTERVIEW = 'Interview me so you understand who I am and can set up my goals.';

  function card(title, { icon: iconName, actions = [], cls = '' } = {}, ...body) {
    return h(`section.ag-card${cls}`,
      h('header.ag-card__head', h('h3.ag-card__title', iconName ? icon(iconName, 15) : null, title),
        actions.length ? h('div.ag-card__actions', actions) : null),
      h('div.ag-card__body', body));
  }

  function goalsCard(o, ctx) {
    const goals = o.goals || [];
    const add = async () => {
      const profile = await api.get('/agent/profile');
      if (await C.goalDialog(profile)) ctx.refresh();
    };
    const body = goals.length
      ? h('div.ag-goals', goals.map(g => C.goalCard(g)))
      : UI.emptyState({
        icon: 'target', title: 'No goals yet',
        text: 'Goals tell the agent what to work towards. Add them yourself or let it interview you.',
        actions: [button('Start interview', { variant: 'primary', icon: 'message',
          onClick: () => ctx.navigate('chat', { prefill: INTERVIEW }) }),
        button('Add goal', { icon: 'plus', onClick: add })],
      });
    return card('Goals', {
      icon: 'target',
      actions: goals.length ? [button('Add goal', { icon: 'plus', size: 'sm', onClick: add }),
        button('Manage', { size: 'sm', variant: 'ghost', onClick: () => ctx.navigate('settings', { focus: 'goals' }) })] : [],
    }, body);
  }

  function attentionCard(o, ctx) {
    const n = o.counts.pending_proposals;
    const items = [];
    if (n) {
      items.push(h('button.ag-callout', { type: 'button', onClick: () => ctx.navigate('inbox') },
        icon('file', 16),
        h('span', h('strong', `${n} proposed change${n === 1 ? '' : 's'}`), ' waiting for your review'),
        icon('chevronRight', 14)));
    }
    if (o.reminders.length) {
      items.push(h('ul.ag-list', o.reminders.map(r => C.reminderRow(r, ctx.refresh))));
    }
    if (!items.length) items.push(h('p.ag-muted', icon('check', 14), 'Nothing needs your attention.'));
    return card('Needs your attention', { icon: 'inbox' }, items);
  }

  function messageCard(o, ctx) {
    const m = o.last_message;
    const body = m
      ? [h('p.ag-card__eyebrow', m.kind === 'weekly_review' ? chip('Weekly review', 'accent', 'calendar') : null,
        h('time', { datetime: m.created_at, title: dateTime(m.created_at) }, timeAgo(m.created_at))),
      h('div.ag-clamp', markdown(m.text))]
      : [h('p.ag-muted', 'No messages yet.')];
    return card('Latest from the agent', {
      icon: 'message', actions: [button('Open chat', { size: 'sm', variant: 'ghost', onClick: () => ctx.navigate('chat') })],
    }, body);
  }

  function sessionCard(o, ctx) {
    const s = o.last_session;
    if (!s) return card('Last session', { icon: 'brain' }, h('p.ag-muted', 'The agent has not run yet.'));
    return card('Last session', {
      icon: 'brain',
      actions: [button('Details', { size: 'sm', variant: 'ghost',
        onClick: () => ctx.navigate('activity', { tab: 'sessions', session: s.id }) })],
    },
    h('p.ag-card__eyebrow', C.sessionStatusChip(s.status), h('span', C.TRIGGER[s.trigger] || s.trigger || ''),
      h('time', { datetime: s.started_at, title: dateTime(s.started_at) }, timeAgo(s.started_at))),
    h('p.ag-card__text', s.status === 'failed' ? (s.error || 'Unknown error') : (s.summary || '—')),
    h('p.ag-muted.ag-small', `${s.steps} step${s.steps === 1 ? '' : 's'} · ${s.writes} action${s.writes === 1 ? '' : 's'}`));
  }

  function todayCard(o) {
    const b = o.status.budget;
    const ratio = b.limit ? Math.min(1, b.spent_today / b.limit) : 0;
    return card('Today', { icon: 'wallet' },
      h('dl.ag-stats',
        h('div', h('dt', 'Changes made'), h('dd', o.counts.actions_today)),
        h('div', h('dt', 'Open reminders'), h('dd', o.counts.open_reminders)),
        h('div', h('dt', 'AI spend'), h('dd', money(b.spent_today)))),
      h('div.ag-budget', { title: `${money(b.spent_today)} of ${money(b.limit)} daily budget` },
        h('div.ag-progress.ag-progress--thin', { role: 'progressbar', 'aria-label': 'Daily AI budget used',
          'aria-valuemin': 0, 'aria-valuemax': 100, 'aria-valuenow': Math.round(ratio * 100) },
        h(`div.ag-progress__fill${ratio >= 0.8 ? '.is-warning' : ''}`, { style: { width: `${Math.round(ratio * 100)}%` } })),
        h('span.ag-small.ag-muted', `Daily budget ${money(b.limit)}`)));
  }

  function activityCard(o, ctx) {
    return card('Recent changes', {
      icon: 'activity',
      actions: [button('View all', { size: 'sm', variant: 'ghost', onClick: () => ctx.navigate('activity') })],
    }, o.recent_actions.length ? h('ul.ag-list', o.recent_actions.map(a => C.actionRow(a, ctx.refresh)))
      : h('p.ag-muted', 'No changes yet.'));
  }

  function render(root, o, ctx) {
    root.replaceChildren(h('div.ag-overview',
      h('div.ag-overview__main', goalsCard(o, ctx), activityCard(o, ctx)),
      h('div.ag-overview__side', attentionCard(o, ctx), messageCard(o, ctx), sessionCard(o, ctx), todayCard(o))));
  }

  function mount(root, ctx) {
    let last = null;
    const update = (o) => {
      const sig = UI.signature(o);
      if (sig === last) return;  // polling: don't rebuild (and lose focus) when nothing changed
      last = sig;
      render(root, o, ctx);
    };
    if (ctx.overview) update(ctx.overview);
    else root.replaceChildren(UI.skeleton(6));
    const off = ctx.onOverview(update);
    ctx.refresh();
    return off;
  }

  window.AgentViews = Object.assign(window.AgentViews || {}, { overview: { mount } });
})();

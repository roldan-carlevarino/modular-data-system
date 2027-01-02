// AGENT › Settings — who you are, your goals, the agent's guidelines, allowed actions and limits.
(function () {
  'use strict';
  const UI = window.AgentUI;
  const C = window.AgentComponents;
  const { h, icon, button, toast, timeAgo, money, errMessage } = UI;

  const WEEKDAYS = ['Monday', 'Tuesday', 'Wednesday', 'Thursday', 'Friday', 'Saturday', 'Sunday'];
  const CATEGORIES = [
    ['read', 'Read', 'Look at your dashboard. No side effects.'],
    ['propose', 'Propose', 'Suggest changes to your notes, concept tree, profile and goals — applied only if you accept.'],
    ['act', 'Act', 'Change things directly (reminders, tasks, calendar, new concepts). Every change can be undone.'],
    ['communicate', 'Communicate & remember', 'Weekly review and the agent\'s own long-term memory. Replying in chat is always allowed.'],
  ];

  function section(id, title, description, ...body) {
    return h('section.ag-card.ag-settings__section', { id },
      h('header.ag-card__head', h('div', h('h3.ag-card__title', title), description ? h('p.ag-card__desc', description) : null)),
      h('div.ag-card__body', body));
  }

  // ---------- about + goals ----------

  function aboutSection(profile, ctx, onSaved) {
    const about = h('textarea.ag-input.ag-textarea', { rows: 6, maxlength: 4000, 'aria-label': 'About you',
      placeholder: 'Who you are, what you study or work on, what matters to you and how you like to work…' }, profile.about);
    const saved = h('span.ag-muted.ag-small', profile.updated_at && profile.about ? `Saved ${timeAgo(profile.updated_at)}` : '');
    const save = button('Save', { variant: 'primary', onClick: async () => {
      try {
        const p = await api.put('/agent/profile', { about: about.value });
        saved.textContent = 'Saved just now';
        toast('Profile saved', { kind: 'success' });
        onSaved(p);
      } catch (err) { toast(errMessage(err), { kind: 'error' }); }
    } });
    const interview = profile.interview_needed
      ? h('div.ag-callout.ag-callout--static', icon('spark', 16),
        h('span', 'The agent doesn\'t know you yet. It can interview you and propose your profile and goals.'),
        button('Start interview', { size: 'sm', variant: 'primary',
          onClick: () => ctx.navigate('chat', { prefill: 'Interview me so you understand who I am and can set up my goals.' }) }))
      : null;

    return section('agentAbout', 'About you', 'The agent reads this at the start of every session.',
      interview, about, h('div.ag-row-actions', save, saved));
  }

  function goalsSection(profile, ctx, rerender) {
    const goalActions = (g) => {
      const patch = (body, msg) => async () => {
        try { rerender(await api.patch(`/agent/goals/${g.id}`, body)); toast(msg, { kind: 'success' }); ctx.refresh(); }
        catch (err) { toast(errMessage(err), { kind: 'error' }); }
      };
      const edit = button('Edit', { size: 'sm', icon: 'edit', onClick: async () => {
        const p = await C.goalDialog(profile, g);
        if (p) { rerender(p); ctx.refresh(); }
      } });
      if (g.status === 'active') {
        return [edit, button('Achieved', { size: 'sm', icon: 'check', onClick: patch({ status: 'done' }, 'Goal marked as achieved') }),
          button('Archive', { size: 'sm', variant: 'ghost', onClick: patch({ status: 'archived' }, 'Goal archived') })];
      }
      return [button('Reactivate', { size: 'sm', onClick: patch({ status: 'active' }, 'Goal reactivated') }),
        button('Delete', { size: 'sm', variant: 'danger', icon: 'trash', onClick: async () => {
          if (!await UI.confirmDialog({ title: 'Delete goal?', text: `«${g.title}» and its history will be deleted.`,
            confirmLabel: 'Delete', danger: true })) return;
          try { rerender(await api.delete(`/agent/goals/${g.id}`)); toast('Goal deleted'); }
          catch (err) { toast(errMessage(err), { kind: 'error' }); }
        } })];
    };
    const active = profile.goals.filter(g => g.status === 'active');
    const closed = profile.goals.filter(g => g.status !== 'active');
    const w = profile.weekly_review;
    const goalsBody = [
      active.length ? h('div.ag-goals', active.map(g => C.goalCard(g, { actions: goalActions(g) })))
        : h('p.ag-muted', 'No active goals.'),
      h('div.ag-row-actions',
        button('Add goal', { icon: 'plus', variant: 'primary', onClick: async () => {
          const p = await C.goalDialog(profile);
          if (p) { rerender(p); ctx.refresh(); }
        } }),
        h('span.ag-muted.ag-small', icon('calendar', 13),
          ` Weekly review every ${WEEKDAYS[w.weekday]} from ${String(w.hour).padStart(2, '0')}:00`,
          profile.last_weekly_review ? ` · last ${timeAgo(profile.last_weekly_review.created_at)}` : '')),
      closed.length ? h('details.ag-closed', h('summary', `Achieved & archived (${closed.length})`),
        h('div.ag-goals', closed.map(g => C.goalCard(g, { compact: true, actions: goalActions(g) })))) : null,
    ];
    return section('agentGoals', 'Goals', 'What the agent works towards. Progress is measured from your dashboard data; the agent can only propose changes.',
      goalsBody);
  }

  // ---------- guidelines + tools + limits ----------

  function guidelinesSection(st, rerender) {
    const text = h('textarea.ag-input.ag-textarea.ag-textarea--code', { rows: 16, spellcheck: 'false',
      maxlength: st.max_guidelines_chars, 'aria-label': 'Guidelines' }, st.guidelines);
    const counter = h('span.ag-muted.ag-small');
    const dirty = h('span.ag-chip.ag-chip--warning', { hidden: true }, 'Unsaved changes');
    const update = () => {
      counter.textContent = `${text.value.length.toLocaleString()} / ${st.max_guidelines_chars.toLocaleString()}`;
      dirty.hidden = text.value === st.guidelines;
    };
    text.addEventListener('input', update);
    update();
    const history = h('select.ag-input', { 'aria-label': 'Previous versions' },
      h('option', { value: '' }, st.history.length ? 'Previous versions…' : 'No previous versions'),
      st.history.map(v => h('option', { value: v.id }, `${new Date(v.created_at).toLocaleString()} — ${v.is_default ? 'default' : v.preview}`)));
    const save = async (body, msg) => {
      try { rerender(await api.put('/agent/settings', body)); toast(msg, { kind: 'success' }); }
      catch (err) { toast(errMessage(err), { kind: 'error' }); }
    };
    return section('agentGuidelines', 'Guidelines',
      'Mission, priorities and tone. Safety rules and limits always apply on top and can\'t be overridden here.',
      text,
      h('div.ag-row-actions',
        button('Save', { variant: 'primary', onClick: () => save({ guidelines: text.value }, 'Guidelines saved — used from the next session') }),
        button('Reset to default', { variant: 'ghost', onClick: async () => {
          if (await UI.confirmDialog({ title: 'Reset guidelines?', text: 'The current version stays in the history.',
            confirmLabel: 'Reset' })) save({ reset: true }, 'Default guidelines restored');
        } }),
        dirty, h('span.ag-toolbar__spacer'), counter),
      h('div.ag-row-actions', history, button('Restore', { icon: 'undo', onClick: async () => {
        if (!history.value) return;
        try { rerender(await api.post(`/agent/settings/restore/${history.value}`)); toast('Version restored', { kind: 'success' }); }
        catch (err) { toast(errMessage(err), { kind: 'error' }); }
      } })));
  }

  function toolsSection(st) {
    const disabled = new Set(st.disabled_tools);
    let inputs = [];
    // The list sent is always the current state of every switch; all switches are locked while saving.
    const toggle = (tool, input) => async () => {
      const next = inputs.filter(i => !i.checked).map(i => i.value);
      inputs.forEach(i => { i.disabled = true; });
      try {
        await api.put('/agent/settings', { disabled_tools: next });
        toast(`${tool.label} ${input.checked ? 'enabled' : 'disabled'}`, { kind: 'success' });
      } catch (err) {
        input.checked = !input.checked;
        toast(errMessage(err), { kind: 'error' });
      } finally {
        inputs.forEach(i => { i.disabled = false; });
      }
    };
    const groups = CATEGORIES.map(([cat, label, desc]) => {
      const tools = st.tools.filter(t => t.category === cat);
      if (!tools.length) return null;
      return h('section.ag-perm', { 'aria-label': label },
        h('h4.ag-perm__legend', label), h('p.ag-perm__desc', desc),
        h('ul.ag-perm__list', tools.map(t => {
          const input = h('input.ag-switch__input', { type: 'checkbox', role: 'switch', value: t.name,
            checked: !disabled.has(t.name) });
          inputs.push(input);
          input.addEventListener('change', toggle(t, input));
          return h('li', h('label.ag-switch', input, h('span.ag-switch__track', { 'aria-hidden': 'true' }),
            h('span.ag-switch__text', h('span.ag-switch__label', t.label), h('span.ag-small.ag-switch__desc', t.description))));
        })));
    });
    return section('agentTools', 'Allowed actions', 'Disabled actions are not offered to the model.', groups);
  }

  function limitsSection(st) {
    const l = st.limits;
    const rows = [
      ['Mode', st.mode === 'brain' ? 'AI agent' : 'Rules only (no OpenAI key)'],
      ['Model', l.model],
      ['Daily budget', money(l.daily_budget_usd)],
      ['Scheduled session', `every ${l.session_minutes} min (plus on your activity and chat)`],
      ['Per session', l.max_writes_per_session == null ? `${l.max_steps} tool calls` :
        `${l.max_steps} tool calls · ${l.max_writes_per_session} actions`],
      ['Per day', l.max_actions_per_day == null ? 'No action limit' : `${l.max_actions_per_day} actions`],
    ];
    return section('agentLimits', 'Limits', 'Configured on the server (environment variables).',
      h('dl.ag-kv', rows.map(([k, v]) => [h('dt', k), h('dd', v)])));
  }

  function mount(root, ctx, opts = {}) {
    const boxes = { about: h('div'), goals: h('div'), guidelines: h('div'), tools: h('div'), limits: h('div') };
    const nav = h('nav.ag-settings__nav', { 'aria-label': 'Settings sections' },
      [['agentAbout', 'About you'], ['agentGoals', 'Goals'], ['agentGuidelines', 'Guidelines'],
        ['agentTools', 'Allowed actions'], ['agentLimits', 'Limits']].map(([id, label]) =>
        h('a.ag-settings__link', { href: `#${id}`, onClick: (e) => {
          e.preventDefault();
          document.getElementById(id)?.scrollIntoView({ behavior: 'smooth', block: 'start' });
        } }, label)));
    root.replaceChildren(h('div.ag-settings', nav, h('div.ag-settings__content', ...Object.values(boxes))));

    // Each card re-renders on its own, so saving one never discards unsaved edits in another.
    const renderGoals = (p) => boxes.goals.replaceChildren(goalsSection(p, ctx, renderGoals));
    const renderAbout = (p) => boxes.about.replaceChildren(aboutSection(p, ctx, renderAbout));
    const renderGuidelines = (st) => boxes.guidelines.replaceChildren(guidelinesSection(st, renderGuidelines));

    UI.load(boxes.about, () => api.get('/agent/profile'), p => {
      renderGoals(p);
      return aboutSection(p, ctx, renderAbout);
    }, { lines: 5 }).then(() => {
      if (opts.focus) document.getElementById(opts.focus === 'goals' ? 'agentGoals' : opts.focus)?.scrollIntoView({ block: 'start' });
    });
    UI.load(boxes.guidelines, () => api.get('/agent/settings'), st => {
      boxes.tools.replaceChildren(toolsSection(st));
      boxes.limits.replaceChildren(limitsSection(st));
      return guidelinesSection(st, renderGuidelines);
    }, { lines: 8 });
  }

  window.AgentViews = Object.assign(window.AgentViews || {}, { settings: { mount } });
})();

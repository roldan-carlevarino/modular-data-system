// ============================================================
// AGENT — domain components shared by the sections and the Home card:
// goals, proposals, reminders, actions and the goal editor.
// Exposed as window.AgentComponents.
// ============================================================

(function () {
  'use strict';
  const UI = window.AgentUI;
  const { h, icon, button, chip, toast, timeAgo, dateTime, shortDate, pct, errMessage } = UI;

  // ---------- labels ----------

  const SOURCE = {
    rule: ['Rules', 'neutral'], llm: ['Mac writer', 'neutral'], brain: ['AI', 'accent'],
    brain_calendar: ['AI · checked', 'accent'], proposal: ['Approved by you', 'success'],
  };
  const ACTION_ICON = {
    reminder: 'bell', create: 'file', complete: 'file', rewrite: 'file', fix_link: 'link', patch_block: 'edit',
    block_todo: 'file', block_thin: 'file', weak_block: 'file', broken_link: 'link', move_concept: 'tree',
    create_concept: 'tree', link_concept_project: 'link', create_task: 'list', create_calendar_event: 'calendar',
    profile_update: 'user', goal_create: 'target', goal_update: 'target',
  };
  const PROPOSAL_KIND = {
    block_edit: ['Note edit', 'file'], concept_move: ['Concept move', 'tree'], profile_update: ['Profile', 'user'],
    goal_create: ['New goal', 'target'], goal_update: ['Goal change', 'target'],
  };
  const METRIC_SHORT = {
    recall: 'Recall', focus_hours_per_week: 'Focus per week', gym_sessions_per_week: 'Gym per week',
    sleep_hours_avg: 'Average sleep', math_score_per_min: 'Math score', applications_sent: 'Applications sent',
    weight_kg: 'Weight',
  };
  const plural = (n, word) => `${n} ${word}${n === 1 ? '' : 's'}`;
  const AREA_LABEL = { study: 'Study', career: 'Career', health: 'Health', project: 'Project', personal: 'Personal' };

  function sourceChip(source) {
    const [label, variant] = SOURCE[source] || [source, 'neutral'];
    return chip(label, variant);
  }

  function subjectLink(title, conceptId) {
    if (!title) return null;
    if (!conceptId) return h('span.ag-subject', title);
    return h('button.ag-subject.ag-link', {
      type: 'button', title: 'Open in Intel', onClick: () => UI.openConcept(conceptId),
    }, title, icon('external', 12));
  }

  // ---------- goals ----------

  function goalProgress(goal) {
    const p = goal.progress || {};
    if (p.metric && p.metric.progress != null) return { value: p.metric.progress, label: 'Metric progress' };
    if (p.intel && p.intel.recall != null) return { value: p.intel.recall, label: 'Recall of linked concepts' };
    return null;
  }

  function goalFacts(goal) {
    const p = goal.progress || {};
    const facts = [];
    if (p.metric) {
      const isPct = p.metric.type === 'recall';
      const tgt = isPct ? pct(p.metric.target) : `${p.metric.target} ${p.metric.unit}`;
      const label = METRIC_SHORT[p.metric.type] || p.metric.label;
      facts.push([label, p.metric.current == null ? `No data yet · target ${tgt}`
        : `${isPct ? pct(p.metric.current) : p.metric.current} of ${tgt}`]);
    }
    if (p.intel) {
      const parts = [plural(p.intel.concepts, 'concept'), plural(p.intel.blocks ?? 0, 'note')];
      parts.push(p.intel.recall == null ? 'not reviewed yet' : `recall ${pct(p.intel.recall)}`);
      if (p.intel.cards_due) parts.push(`${p.intel.cards_due} due`);
      facts.push(['Intel', parts.join(' · ')]);
    }
    if (p.projects) facts.push(['Focus', `${p.focus_hours_7d ?? 0} h this week · ${p.focus_hours_30d ?? 0} h in 30 days`]);
    if (p.applications && p.applications.length) {
      facts.push(['Applications', p.applications.map(a => `${a.company} (${a.status})`).join(', ')]);
    }
    return facts;
  }

  function dueLabel(goal) {
    const dl = goal.progress ? goal.progress.days_left : null;
    if (!goal.target_date) return null;
    if (dl == null) return shortDate(goal.target_date);
    if (dl < 0) return `Due ${shortDate(goal.target_date)} · overdue`;
    if (dl === 0) return 'Due today';
    return `Due ${shortDate(goal.target_date)} · ${dl} day${dl === 1 ? '' : 's'} left`;
  }

  /** Goal card. opts.actions: extra nodes in the footer; opts.compact hides facts. */
  function goalCard(goal, opts = {}) {
    const p = goal.progress || {};
    const risks = p.risks || [];
    const prog = goalProgress(goal);
    const inactive = goal.status !== 'active';
    const card = h(`article.ag-goal${inactive ? '.is-inactive' : ''}${risks.length ? '.is-risk' : ''}`);
    card.append(h('header.ag-goal__head',
      h('div.ag-goal__titles',
        h('h4.ag-goal__title', goal.title),
        h('div.ag-goal__meta',
          chip(`P${goal.priority}`, goal.priority === 1 ? 'accent' : 'neutral'),
          h('span', AREA_LABEL[goal.area] || goal.area),
          dueLabel(goal) ? h('span', dueLabel(goal)) : null,
          inactive ? chip(goal.status === 'done' ? 'Achieved' : 'Archived', goal.status === 'done' ? 'success' : 'neutral') : null,
          goal.created_by === 'agent' ? chip('Suggested by AI', 'neutral', 'spark') : null)),
      prog ? h('div.ag-goal__pct', { title: prog.label }, pct(prog.value)) : null));
    if (prog) {
      card.append(h('div.ag-progress', { role: 'progressbar', 'aria-valuemin': 0, 'aria-valuemax': 100,
        'aria-valuenow': Math.round(prog.value * 100), 'aria-label': prog.label },
      h('div.ag-progress__fill', { style: { width: `${Math.round(prog.value * 100)}%` } })));
    }
    if (!opts.compact) {
      const facts = goalFacts(goal);
      if (facts.length) {
        card.append(h('dl.ag-goal__facts', facts.map(([k, v]) => [h('dt', k), h('dd', v)])));
      }
      if (goal.description) card.append(h('p.ag-goal__desc', goal.description));
    }
    if (risks.length) {
      card.append(h('ul.ag-goal__risks', risks.map(r => h('li', icon('alert', 13), r))));
    }
    if (opts.actions && opts.actions.length) card.append(h('footer.ag-goal__actions', opts.actions));
    return card;
  }

  // ---------- goal editor ----------

  function field(label, control, hint) {
    const id = `agf-${Math.random().toString(36).slice(2, 8)}`;
    control.id = id;
    return h('div.ag-field', h('label.ag-field__label', { for: id }, label), control,
      hint ? h('p.ag-field__hint', hint) : null);
  }

  function fieldset(label, control, hint) {
    return h('fieldset.ag-field.ag-field--group', h('legend.ag-field__label', label), control,
      hint ? h('p.ag-field__hint', hint) : null);
  }

  function select(name, options, value, attrs = {}) {
    return h('select.ag-input', { name, ...attrs }, options.map(([v, l]) =>
      h('option', { value: v, selected: String(v) === String(value ?? '') }, l)));
  }

  /** Searchable checkbox list (values read with form.querySelectorAll(`[name=…]:checked`)). */
  function checklist(name, options, selected, { empty = 'Nothing to choose from yet' } = {}) {
    const count = h('span.ag-checklist__count');
    const list = h('ul.ag-checklist__list', { role: 'group' });
    const items = options.map(o => {
      const input = h('input', { type: 'checkbox', name, value: o.id, checked: selected.includes(o.id) });
      const li = h('li', h('label.ag-checklist__item', input, h('span', o.label)));
      li.dataset.search = o.label.toLowerCase();
      return li;
    });
    const update = () => {
      const n = list.querySelectorAll('input:checked').length;
      count.textContent = n ? `${n} selected` : '';
    };
    list.append(...(items.length ? items : [h('li.ag-muted.ag-small', empty)]));
    list.addEventListener('change', update);
    update();
    const search = options.length > 8 ? h('input.ag-input.ag-checklist__search', {
      type: 'search', placeholder: 'Filter…', 'aria-label': 'Filter',
      onInput: (e) => {
        const q = e.target.value.trim().toLowerCase();
        items.forEach(li => { li.hidden = q && !li.dataset.search.includes(q); });
      },
    }) : null;
    return h('div.ag-checklist', search, list, count);
  }

  /** Create/edit a goal in a dialog. Resolves with the updated profile, or null if cancelled. */
  function goalDialog(profile, goal = null) {
    return new Promise(resolve => {
      const o = profile.options;
      const metric = (goal && goal.metric) || {};
      const form = h('form.ag-form', { novalidate: true });
      const title = h('input.ag-input', { name: 'title', required: true, maxlength: 160, value: goal ? goal.title : '',
        placeholder: 'e.g. Pass the Statistics final' });
      const metricTarget = h('input.ag-input', { name: 'metric_target', type: 'number', min: '0', step: 'any',
        value: metric.type === 'recall' && metric.target ? Math.round(metric.target * 100) : (metric.target ?? '') });
      const metricType = select('metric_type', [['', 'No metric'], ...profile.metrics.map(m => [m.type, m.label])],
        metric.type);
      const syncMetric = () => {
        metricTarget.disabled = !metricType.value;
        const m = profile.metrics.find(x => x.type === metricType.value);
        metricTarget.placeholder = m ? (m.type === 'recall' ? 'e.g. 85 (%)' : `Target (${m.unit})`) : '';
      };
      metricType.addEventListener('change', syncMetric);
      const error = h('p.ag-form__error', { role: 'alert', hidden: true });
      form.append(
        field('Title', title),
        h('div.ag-form__row',
          field('Area', select('area', profile.areas.map(a => [a, AREA_LABEL[a] || a]), goal ? goal.area : 'study')),
          field('Priority', select('priority', [[1, '1 · High'], [2, '2 · Medium'], [3, '3 · Low']], goal ? goal.priority : 2)),
          field('Target date', h('input.ag-input', { name: 'target_date', type: 'date', value: goal ? goal.target_date || '' : '' }))),
        h('div.ag-form__row',
          field('Measure it with', metricType, 'Optional. Measured from your dashboard data.'),
          field('Target value', metricTarget)),
        fieldset('Intel concepts', checklist('concept_ids', o.concepts, goal ? goal.concept_ids : [],
          { empty: 'No concepts in Intel yet' }), 'Their recall, notes and due cards count towards this goal.'),
        h('div.ag-form__row',
          fieldset('Projects', checklist('project_ids', o.projects, goal ? goal.project_ids : [],
            { empty: 'No active projects' })),
          fieldset('Job applications', checklist('application_ids', o.applications, goal ? goal.application_ids : [],
            { empty: 'No applications yet' }))),
        field('Why it matters', h('textarea.ag-input', { name: 'description', rows: 3, maxlength: 2000 },
          goal ? goal.description : '')),
        error);
      syncMetric();
      const submit = async (close) => {
        error.hidden = true;
        if (!title.value.trim()) {
          error.textContent = 'Give the goal a title.';
          error.hidden = false;
          title.focus();
          return;
        }
        const fd = new FormData(form);
        const ids = n => [...form.querySelectorAll(`input[name="${n}"]:checked`)].map(op => Number(op.value));
        const target = Number(fd.get('metric_target'));
        if (fd.get('metric_type') && !(target > 0)) {
          error.textContent = 'Set a positive target for the metric.';
          error.hidden = false;
          return;
        }
        const body = {
          title: title.value.trim(), description: fd.get('description') || '', area: fd.get('area'),
          priority: Number(fd.get('priority')), target_date: fd.get('target_date') || null,
          metric: fd.get('metric_type') ? { type: fd.get('metric_type'), target } : null,
          concept_ids: ids('concept_ids'), project_ids: ids('project_ids'), application_ids: ids('application_ids'),
        };
        try {
          const updated = goal ? await api.patch(`/agent/goals/${goal.id}`, body) : await api.post('/agent/goals', body);
          toast(goal ? 'Goal updated' : 'Goal added', { kind: 'success' });
          resolve(updated);
          close('saved');
        } catch (err) {
          error.textContent = errMessage(err);
          error.hidden = false;
        }
      };
      const dlg = UI.dialog({
        title: goal ? 'Edit goal' : 'New goal', body: form, wide: true,
        actions: [
          (close) => button('Cancel', { variant: 'ghost', onClick: () => close('') }),
          (close) => button(goal ? 'Save changes' : 'Add goal', { variant: 'primary', onClick: () => submit(close) }),
        ],
        onClose: (v) => { if (v !== 'saved') resolve(null); },
      });
      form.addEventListener('submit', (e) => { e.preventDefault(); submit(dlg.close); });
      title.focus();
    });
  }

  // ---------- reminders ----------

  function reminderRow(r, onChange) {
    const act = (status, msg) => async () => {
      try {
        await api.post(`/agent/reminders/${r.id}`, { status });
        toast(msg, { kind: 'success' });
        onChange && onChange();
      } catch (err) {
        toast(errMessage(err), { kind: 'error' });
      }
    };
    return h('li.ag-row',
      h('span.ag-row__icon', icon('bell', 15)),
      h('div.ag-row__body', h('p.ag-row__text', r.text),
        h('p.ag-row__meta', timeAgo(r.created_at), r.subject_title ? ' · ' : null, subjectLink(r.subject_title, r.concept_id))),
      r.status === 'open' ? h('div.ag-row__actions',
        button('', { icon: 'check', variant: 'ghost', title: 'Done', onClick: act('done', 'Marked as done') }),
        button('', { icon: 'x', variant: 'ghost', title: "Dismiss — the agent won't raise it again",
          onClick: act('dismissed', 'Dismissed') }))
        : chip(r.status === 'done' ? 'Done' : 'Dismissed', 'neutral'));
  }

  // ---------- actions (audit trail) ----------

  function actionRow(a, onChange) {
    const undo = async () => {
      const ok = await UI.confirmDialog({
        title: 'Undo this change?', text: a.summary, confirmLabel: 'Undo change',
      });
      if (!ok) return;
      try {
        await api.post(`/agent/actions/${a.id}/undo`);
        toast('Change undone', { kind: 'success' });
        onChange && onChange();
      } catch (err) {
        toast(errMessage(err), { kind: 'error' });
      }
    };
    return h(`li.ag-row${a.undoable ? '' : '.is-undone'}`,
      h('span.ag-row__icon', icon(ACTION_ICON[a.kind] || ACTION_ICON[a.finding_kind] || 'spark', 15)),
      h('div.ag-row__body',
        h('p.ag-row__text', a.summary),
        h('p.ag-row__meta', h('time', { datetime: a.created_at, title: dateTime(a.created_at) }, timeAgo(a.created_at)),
          a.subject_title ? ' · ' : null, subjectLink(a.subject_title, a.concept_id))),
      h('div.ag-row__actions', sourceChip(a.source),
        a.undoable ? button('', { icon: 'undo', variant: 'ghost', title: 'Undo', onClick: undo })
          : chip(a.irreversible && a.status === 'applied' ? 'Cannot undo' : 'Undone', 'neutral')));
  }

  // ---------- proposals ----------

  /** "Key: value" lines (server-rendered goal text) as a definition list. */
  function goalSpec(text) {
    const [head, ...rest] = (text || '').split('\n\n');
    const rows = head.split('\n').flatMap(line => line.split(' · ')).map(part => {
      const i = part.indexOf(': ');
      return i > 0 ? [part.slice(0, i), part.slice(i + 2)] : [null, part];
    }).filter(([k]) => k && k !== 'Title');
    return h('div.ag-spec', h('dl.ag-kv', rows.map(([k, v]) => [h('dt', k), h('dd', v)])),
      rest.length ? h('p.ag-goal__desc', rest.join('\n\n')) : null);
  }

  function proposalCard(p, onResolved) {
    const [kindLabel, kindIcon] = PROPOSAL_KIND[p.kind] || [p.kind, 'spark'];
    const pending = p.status === 'pending';
    const card = h(`article.ag-proposal${pending ? '' : '.is-resolved'}`);
    let diff = null;
    if (p.kind !== 'concept_move' && p.kind !== 'goal_create') diff = UI.diffView(p.before || '', p.after || '');
    card.append(h('header.ag-proposal__head',
      h('div.ag-proposal__titles',
        h('div.ag-proposal__kind', icon(kindIcon, 14), kindLabel),
        h('h4.ag-proposal__title', p.concept_id ? subjectLink(p.title || 'Note', p.concept_id) : (p.title || kindLabel))),
      h('div.ag-proposal__meta',
        diff ? h('span.ag-diffstat', h('span.is-add', `+${diff.stats.add}`), h('span.is-del', `−${diff.stats.del}`)) : null,
        h('time', { datetime: p.created_at, title: dateTime(p.created_at) }, timeAgo(p.created_at)),
        pending ? null : chip(p.status[0].toUpperCase() + p.status.slice(1),
          p.status === 'accepted' ? 'success' : 'neutral'))));
    card.append(h('p.ag-proposal__summary', icon('spark', 13), p.summary));
    if (diff) card.append(diff.el);
    else if (p.kind === 'goal_create') card.append(goalSpec(p.after));
    else card.append(h('p.ag-proposal__move', 'Move under ', h('strong', p.new_parent || 'the top level')));
    if (pending) {
      const resolve = (verb) => async () => {
        try {
          const res = await api.post(`/agent/proposals/${p.id}/${verb}`);
          if (verb === 'accept') {
            toast('Change applied', {
              kind: 'success',
              action: res.action_id ? { label: 'Undo', onClick: async () => {
                try { await api.post(`/agent/actions/${res.action_id}/undo`); toast('Change undone'); onResolved && onResolved(); }
                catch (err) { toast(errMessage(err), { kind: 'error' }); }
              } } : null,
            });
          } else {
            toast('Proposal rejected — the agent learns from this');
          }
          onResolved && onResolved();
        } catch (err) {
          toast(errMessage(err), { kind: 'error' });
          onResolved && onResolved();
        }
      };
      card.append(h('footer.ag-proposal__actions',
        button('Reject', { variant: 'ghost', icon: 'x', onClick: resolve('reject') }),
        button('Accept', { variant: 'primary', icon: 'check', onClick: resolve('accept') })));
    }
    return card;
  }

  // ---------- sessions ----------

  const SESSION_STATUS = {
    done: ['Done', 'success'], failed: ['Failed', 'danger'], running: ['Running', 'accent'], skipped: ['Skipped', 'neutral'],
    budget: ['Budget reached', 'warning'],
  };
  const TRIGGER = {
    hourly: 'Scheduled', events: 'Your activity', chat: 'Chat', weekly: 'Weekly review', manual: 'Run now',
  };

  function sessionStatusChip(status) {
    const [label, variant] = SESSION_STATUS[status] || [status, 'neutral'];
    return chip(label, variant);
  }

  window.AgentComponents = {
    goalCard, goalDialog, reminderRow, actionRow, proposalCard, sessionStatusChip, sourceChip, subjectLink,
    TRIGGER, AREA_LABEL,
  };
})();

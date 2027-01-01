// ============================================================
// HOME — Knowledge agent panel: what the agent did to Intel on its own
// (with undo) and the reminders it raised. Backend: routers/agent.py.
// ============================================================

(function () {
  const REFRESH_MS = 5 * 60 * 1000;

  function timeAgo(iso) {
    const s = (Date.now() - new Date(iso).getTime()) / 1000;
    if (s < 3600) return `${Math.max(1, Math.round(s / 60))}m ago`;
    if (s < 86400) return `${Math.round(s / 3600)}h ago`;
    return `${Math.round(s / 86400)}d ago`;
  }

  function node(tag, cls, text) {
    const el = document.createElement(tag);
    if (cls) el.className = cls;
    if (text != null) el.textContent = text;
    return el;
  }

  function button(label, title, onClick) {
    const b = node('button', 'home-agent__btn', label);
    b.type = 'button';
    b.title = title;
    b.setAttribute('aria-label', title);
    b.addEventListener('click', async (e) => {
      e.stopPropagation();
      b.disabled = true;
      try { await onClick(); } finally { b.disabled = false; }
    });
    return b;
  }

  // Jump to a concept in Intel.
  function openConcept(conceptId) {
    if (!conceptId) return;
    const tab = document.getElementById('tab4');
    if (tab && !tab.checked) {
      tab.checked = true;
      tab.dispatchEvent(new Event('change', { bubbles: true }));
    }
    const item = document.querySelector(`.concept-item[data-concept-id="${CSS.escape(String(conceptId))}"]`);
    const name = item && item.querySelector(':scope > .concept-name');
    if (name && !item.classList.contains('active')) name.click();
    else if (!name && typeof knowledgeState !== 'undefined' && typeof fetchKnowledge === 'function') {
      knowledgeState.concept_id = conceptId;
      fetchKnowledge();
    }
  }

  function status(b) {
    const parts = [];
    parts.push(b.worker_online ? 'Mac online' : 'Mac offline — long writing waits for it');
    if (b.queued_edits) parts.push(`${b.queued_edits} improvement(s) queued`);
    if (b.paused_kinds && b.paused_kinds.length) parts.push(`paused: ${b.paused_kinds.join(', ')}`);
    return parts.join(' · ');
  }

  async function render() {
    const root = document.getElementById('homeAgent');
    if (!root) return;
    let b;
    try {
      b = await api.get('/agent/briefing');
    } catch (err) {
      root.replaceChildren(node('div', 'home-info-item', 'Agent unavailable.'));
      return;
    }
    const items = [];

    b.reminders.forEach(r => {
      const row = node('div', 'home-agent__item home-agent__item--reminder');
      const text = node('span', 'home-agent__text', r.text);
      if (r.concept_id) {
        text.classList.add('is-link');
        text.addEventListener('click', () => openConcept(r.concept_id));
      }
      row.append(node('span', 'home-agent__icon', '🔔'), text,
        button('✓', 'Mark as done', async () => {
          await api.post(`/agent/reminders/${r.id}`, { status: 'done' });
          render();
        }),
        button('✕', 'Dismiss (the agent will not raise it again)', async () => {
          await api.post(`/agent/reminders/${r.id}`, { status: 'dismissed' });
          render();
        }));
      items.push(row);
    });

    b.actions.forEach(a => {
      const row = node('div', `home-agent__item${a.undoable ? '' : ' is-undone'}`);
      const text = node('span', 'home-agent__text',
        `${a.summary}${a.subject_title ? ` — «${a.subject_title}»` : ''}`);
      if (a.concept_id) {
        text.classList.add('is-link');
        text.addEventListener('click', () => openConcept(a.concept_id));
      }
      row.append(node('span', 'home-agent__icon', '🤖'), text, node('span', 'home-agent__time', timeAgo(a.created_at)));
      if (a.undoable) {
        row.append(button('↶', 'Undo this change', async () => {
          try {
            await api.post(`/agent/actions/${a.id}/undo`);
          } catch (err) {
            alert(err.message || 'Undo failed');
          }
          render();
        }));
      }
      items.push(row);
    });

    if (!items.length) items.push(node('div', 'home-info-item', 'Nothing to report — Intel looks healthy.'));
    const head = [node('div', 'home-agent__status', status(b))];
    const s = b.last_session;
    if (s && (s.summary || s.error)) {
      const when = s.finished_at || s.started_at;
      const text = s.status === 'failed' ? `Last session failed: ${s.error || 'unknown error'}` : s.summary;
      const row = node('div', 'home-agent__thought', `🧠 ${text}`);
      row.title = `${s.steps} step(s), ${s.writes} action(s) · ${timeAgo(when)}`;
      head.push(row);
    }
    root.replaceChildren(...head, ...items);
  }

  document.addEventListener('DOMContentLoaded', () => {
    if (typeof isAuthenticated !== 'function' || !isAuthenticated()) return;
    if (typeof isDemoUser === 'function' && isDemoUser()) {
      const root = document.getElementById('homeAgent');
      if (root) root.replaceChildren(node('div', 'home-info-item', 'Not available in the demo account.'));
      return;
    }
    render();
    if (typeof visibleInterval === 'function') visibleInterval(render, REFRESH_MS);
  });

  window.homeAgent = { refresh: render };
})();

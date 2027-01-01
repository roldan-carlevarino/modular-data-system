// ============================================================
// HOME — Knowledge agent panel: what the agent did (with undo), the
// reminders it raised and the changes to your notes it proposes (it never
// edits them on its own). Backend: routers/agent.py.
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

  // ---------------------------------------------------------------
  // Guidelines editor: what the agent should aim for and which actions it may use.
  // The safety frame (limits, tool mechanics) is fixed on the server.
  // ---------------------------------------------------------------
  let modal = null;

  function closeModal() {
    if (modal) modal.style.display = 'none';
    document.body.style.overflow = '';
  }

  function buildModal() {
    modal = node('div', 'rel-overlay agent-settings');
    modal.id = 'agentSettingsPanel';
    modal.style.display = 'none';
    modal.innerHTML = `
      <div class="rel-modal healthcare-modal healthcare-modal--large agent-settings__modal" role="dialog"
           aria-modal="true" aria-labelledby="agentSettingsTitle">
        <div class="rel-header">
          <span class="rel-title" id="agentSettingsTitle">Agent guidelines</span>
          <button class="rel-close" type="button" aria-label="Close">&#x2715;</button>
        </div>
        <div class="healthcare-modal-body agent-settings__body">
          <p class="agent-settings__meta" data-role="meta"></p>
          <label class="agent-settings__label" for="agentGuidelines">What the agent should aim for and how to behave</label>
          <textarea id="agentGuidelines" class="agent-settings__text" rows="14" spellcheck="false"></textarea>
          <p class="agent-settings__hint">Limits, undo and safety rules always apply on top of these guidelines.</p>
          <fieldset class="agent-settings__tools">
            <legend class="agent-settings__label">Allowed actions</legend>
            <div data-role="tools"></div>
          </fieldset>
          <div class="agent-settings__row">
            <button type="button" class="btn-primary" data-action="save">Save</button>
            <button type="button" class="btn-secondary" data-action="reset">Reset to default</button>
            <span class="agent-settings__status" data-role="status" aria-live="polite"></span>
          </div>
          <div class="agent-settings__row">
            <select class="agent-settings__select" data-role="history" aria-label="Previous versions"></select>
            <button type="button" class="btn-secondary" data-action="restore">Restore version</button>
          </div>
          <h4 class="agent-settings__label">Recent sessions</h4>
          <div data-role="sessions" class="agent-settings__sessions"></div>
        </div>
      </div>`;
    document.body.appendChild(modal);
    modal.addEventListener('click', (e) => { if (e.target === modal) closeModal(); });
    modal.querySelector('.rel-close').addEventListener('click', closeModal);
    document.addEventListener('keydown', (e) => {
      if (e.key === 'Escape' && modal.style.display !== 'none') closeModal();
    });
    modal.querySelector('[data-action="save"]').addEventListener('click', () => save());
    modal.querySelector('[data-action="reset"]').addEventListener('click', () => {
      if (confirm('Restore the default guidelines? The current ones stay in the version history.')) save({ reset: true });
    });
    modal.querySelector('[data-action="restore"]').addEventListener('click', async () => {
      const id = modal.querySelector('[data-role="history"]').value;
      if (!id) return;
      try { fill(await api.post(`/agent/settings/restore/${id}`)); setStatus('Restored'); }
      catch (err) { setStatus(err.message || 'Restore failed'); }
    });
  }

  function setStatus(text) {
    modal.querySelector('[data-role="status"]').textContent = text;
  }

  function fill(st) {
    const l = st.limits;
    modal.querySelector('[data-role="meta"]').textContent = st.mode === 'brain'
      ? `LLM-driven · ${l.model} · every ${l.session_minutes} min · up to ${l.max_writes_per_session} actions per session, ${l.max_actions_per_day} per day`
      : 'Rule mode (no OpenAI key): guidelines and toggles apply once the LLM brain is enabled';
    modal.querySelector('#agentGuidelines').value = st.guidelines;
    const tools = modal.querySelector('[data-role="tools"]');
    tools.replaceChildren(...[...st.tools].sort((a, b) => b.write - a.write).map(t => {
      const label = node('label', `agent-settings__tool${t.write ? ' is-write' : ''}`);
      label.title = t.description;
      const cb = document.createElement('input');
      cb.type = 'checkbox';
      cb.value = t.name;
      cb.checked = !st.disabled_tools.includes(t.name);
      label.append(cb, node('span', '', t.name.replace(/_/g, ' ')));
      return label;
    }));
    const hist = modal.querySelector('[data-role="history"]');
    hist.replaceChildren(node('option', '', st.history.length ? 'Previous versions…' : 'No previous versions'),
      ...st.history.map(h => {
        const o = node('option', '', `${new Date(h.created_at).toLocaleString()} — ${h.is_default ? 'default' : h.preview}`);
        o.value = h.id;
        return o;
      }));
    hist.firstChild.value = '';
  }

  async function save(extra = {}) {
    const disabled = [...modal.querySelectorAll('[data-role="tools"] input')].filter(cb => !cb.checked).map(cb => cb.value);
    const body = extra.reset ? { reset: true, disabled_tools: disabled }
      : { guidelines: modal.querySelector('#agentGuidelines').value, disabled_tools: disabled };
    try {
      fill(await api.put('/agent/settings', body));
      setStatus('Saved — applies from the next session');
    } catch (err) {
      setStatus(err.message || 'Save failed');
    }
  }

  async function loadSessions() {
    const box = modal.querySelector('[data-role="sessions"]');
    try {
      const sessions = await api.get('/agent/sessions', { query: { limit: 5 } });
      if (!sessions.length) { box.replaceChildren(node('p', 'agent-settings__hint', 'No sessions yet.')); return; }
      box.replaceChildren(...sessions.map(s => {
        const d = document.createElement('details');
        const sum = node('summary', '', `${timeAgo(s.started_at)} · ${s.status} · ${s.steps} steps · ${s.summary || s.error || ''}`);
        d.append(sum, ...s.steps_log.map(st => node('div', 'agent-settings__step',
          `${st.n}. ${st.tool}(${JSON.stringify(st.args || {})}) → ${st.result || ''}`)));
        return d;
      }));
    } catch (err) {
      box.replaceChildren(node('p', 'agent-settings__hint', 'Could not load sessions.'));
    }
  }

  async function openSettings() {
    if (!modal) buildModal();
    setStatus('');
    modal.style.display = 'flex';
    document.body.style.overflow = 'hidden';
    try {
      fill(await api.get('/agent/settings'));
    } catch (err) {
      setStatus(err.message || 'Could not load settings');
    }
    loadSessions();
    modal.querySelector('#agentGuidelines').focus();
  }

  // ---------------------------------------------------------------
  // Chat with the agent: it answers (and acts) in a session started right away.
  // ---------------------------------------------------------------
  // ---------------------------------------------------------------
  // Proposals: suggested edits to Intel notes, shown as a line diff.
  // ---------------------------------------------------------------
  let review = null;

  function lineDiff(a, b) {
    const x = a.split('\n'), y = b.split('\n');
    const n = x.length, m = y.length;
    if (n * m > 400000) {
      return [...x.map(t => ['-', t]), ...y.map(t => ['+', t])];
    }
    const dp = Array.from({ length: n + 1 }, () => new Uint32Array(m + 1));
    for (let i = n - 1; i >= 0; i--) {
      for (let j = m - 1; j >= 0; j--) {
        dp[i][j] = x[i] === y[j] ? dp[i + 1][j + 1] + 1 : Math.max(dp[i + 1][j], dp[i][j + 1]);
      }
    }
    const out = [];
    let i = 0, j = 0;
    while (i < n && j < m) {
      if (x[i] === y[j]) { out.push([' ', x[i]]); i++; j++; }
      else if (dp[i + 1][j] >= dp[i][j + 1]) out.push(['-', x[i++]]);
      else out.push(['+', y[j++]]);
    }
    while (i < n) out.push(['-', x[i++]]);
    while (j < m) out.push(['+', y[j++]]);
    return out;
  }

  function renderDiff(before, after) {
    const box = node('div', 'agent-proposal__diff');
    const lines = lineDiff(before || '', after || '');
    // Collapse long unchanged stretches, keeping 2 lines of context.
    const keep = lines.map((l, k) => l[0] !== ' ' ||
      lines.slice(Math.max(0, k - 2), k + 3).some(o => o[0] !== ' '));
    let skipped = 0;
    lines.forEach((l, k) => {
      if (!keep[k]) { skipped++; return; }
      if (skipped) { box.append(node('div', 'agent-proposal__line is-skip', `… ${skipped} unchanged line(s)`)); skipped = 0; }
      const cls = l[0] === '+' ? ' is-add' : l[0] === '-' ? ' is-del' : '';
      box.append(node('div', `agent-proposal__line${cls}`, `${l[0]} ${l[1]}`));
    });
    if (skipped) box.append(node('div', 'agent-proposal__line is-skip', `… ${skipped} unchanged line(s)`));
    return box;
  }

  function closeReview() {
    if (review) review.style.display = 'none';
    document.body.style.overflow = '';
  }

  function buildReview() {
    review = node('div', 'rel-overlay agent-proposals');
    review.style.display = 'none';
    review.innerHTML = `
      <div class="rel-modal healthcare-modal healthcare-modal--large agent-settings__modal" role="dialog"
           aria-modal="true" aria-labelledby="agentProposalsTitle">
        <div class="rel-header">
          <span class="rel-title" id="agentProposalsTitle">Proposed changes to your notes</span>
          <button class="rel-close" type="button" aria-label="Close">&#x2715;</button>
        </div>
        <div class="healthcare-modal-body agent-settings__body" data-role="list"></div>
      </div>`;
    document.body.appendChild(review);
    review.addEventListener('click', (e) => { if (e.target === review) closeReview(); });
    review.querySelector('.rel-close').addEventListener('click', closeReview);
    document.addEventListener('keydown', (e) => {
      if (e.key === 'Escape' && review.style.display !== 'none') closeReview();
    });
  }

  async function loadProposals() {
    const list = review.querySelector('[data-role="list"]');
    let items;
    try {
      items = await api.get('/agent/proposals');
    } catch (err) {
      list.replaceChildren(node('p', 'agent-settings__hint', err.message || 'Could not load proposals'));
      return;
    }
    if (!items.length) {
      list.replaceChildren(node('p', 'agent-settings__hint', 'No pending proposals.'));
      return;
    }
    list.replaceChildren(...items.map(p => {
      const card = node('div', 'agent-proposal');
      const head = node('div', 'agent-proposal__head');
      const title = node('span', 'agent-proposal__title', p.title ? `«${p.title}»` : (p.kind === 'concept_move' ? 'Concept tree' : 'Note'));
      if (p.concept_id) {
        title.classList.add('is-link');
        title.addEventListener('click', () => { closeReview(); openConcept(p.concept_id); });
      }
      head.append(title, node('span', 'home-agent__time', `${p.tool} · ${timeAgo(p.created_at)}`));
      card.append(head, node('div', 'agent-proposal__summary', p.summary));
      if (p.kind === 'block_edit') card.append(renderDiff(p.before, p.after));
      else card.append(node('div', 'agent-proposal__summary', `New parent: ${p.new_parent || '(top level)'}`));
      const actions = node('div', 'agent-proposal__actions');
      const act = (verb) => async () => {
        try {
          await api.post(`/agent/proposals/${p.id}/${verb}`);
        } catch (err) {
          alert(err.message || 'Failed');
        }
        await loadProposals();
        render();
      };
      const accept = button('Accept', 'Apply this change to the note', act('accept'));
      accept.className = 'btn-primary';
      const reject = button('Reject', 'Discard it (rejecting often teaches the agent to stop)', act('reject'));
      reject.className = 'btn-secondary';
      actions.append(reject, accept);
      card.append(actions);
      return card;
    }));
  }

  async function openProposals() {
    if (!review) buildReview();
    review.style.display = 'flex';
    document.body.style.overflow = 'hidden';
    await loadProposals();
  }

  let chat = null;
  let chatLastId = 0;
  let chatPoll = null;

  function closeChat() {
    if (chat) chat.style.display = 'none';
    document.body.style.overflow = '';
    clearInterval(chatPoll);
    chatPoll = null;
  }

  function buildChat() {
    chat = node('div', 'rel-overlay agent-chat');
    chat.style.display = 'none';
    chat.innerHTML = `
      <div class="rel-modal healthcare-modal healthcare-modal--large agent-chat__modal" role="dialog"
           aria-modal="true" aria-labelledby="agentChatTitle">
        <div class="rel-header">
          <span class="rel-title" id="agentChatTitle">Agent</span>
          <button class="rel-close" type="button" aria-label="Close">&#x2715;</button>
        </div>
        <div class="agent-chat__log" data-role="log" aria-live="polite"></div>
        <div class="agent-chat__thinking" data-role="thinking" hidden>🧠 thinking…</div>
        <form class="agent-chat__form">
          <textarea rows="2" placeholder="Ask or tell the agent something… (Enter to send)" aria-label="Message"></textarea>
          <button type="submit" class="btn-primary">Send</button>
        </form>
      </div>`;
    document.body.appendChild(chat);
    chat.addEventListener('click', (e) => { if (e.target === chat) closeChat(); });
    chat.querySelector('.rel-close').addEventListener('click', closeChat);
    document.addEventListener('keydown', (e) => {
      if (e.key === 'Escape' && chat.style.display !== 'none') closeChat();
    });
    const form = chat.querySelector('form');
    const input = form.querySelector('textarea');
    input.addEventListener('keydown', (e) => {
      if (e.key === 'Enter' && !e.shiftKey) { e.preventDefault(); form.requestSubmit(); }
    });
    form.addEventListener('submit', async (e) => {
      e.preventDefault();
      const text = input.value.trim();
      if (!text) return;
      input.value = '';
      try {
        await api.post('/agent/chat', { text });
      } catch (err) {
        appendMessages([{ id: 0, role: 'agent', text: `⚠ ${err.message || 'Could not send'}` }]);
        return;
      }
      await pollChat();
      startChatPoll();
    });
  }

  function appendMessages(msgs) {
    const log = chat.querySelector('[data-role="log"]');
    msgs.forEach(m => {
      const row = node('div', `agent-chat__msg agent-chat__msg--${m.role}`, m.text);
      if (m.created_at) row.title = new Date(m.created_at).toLocaleString();
      log.appendChild(row);
      if (m.id) chatLastId = Math.max(chatLastId, m.id);
    });
    log.scrollTop = log.scrollHeight;
  }

  async function pollChat() {
    try {
      const res = await api.get('/agent/chat', { query: { after_id: chatLastId } });
      const hadAgentReply = res.messages.some(m => m.role === 'agent');
      appendMessages(res.messages);
      chat.querySelector('[data-role="thinking"]').hidden = !res.thinking;
      if (hadAgentReply) render();  // it may have acted: refresh the panel
      if (!res.thinking && chatPoll) { clearInterval(chatPoll); chatPoll = null; }
    } catch (_) { /* keep polling */ }
  }

  function startChatPoll() {
    if (!chatPoll) chatPoll = setInterval(pollChat, 2500);
  }

  async function openChat() {
    if (!chat) buildChat();
    chat.style.display = 'flex';
    document.body.style.overflow = 'hidden';
    if (!chatLastId) {
      chat.querySelector('[data-role="log"]').replaceChildren();
      try {
        const res = await api.get('/agent/chat', { query: { limit: 30 } });
        appendMessages(res.messages);
        if (!res.messages.length) {
          appendMessages([{ role: 'agent', text: 'Hi! Ask me anything about your notes, reviews or plans, or tell me what to do.' }]);
        }
        chat.querySelector('[data-role="thinking"]').hidden = !res.thinking;
        if (res.thinking) startChatPoll();
      } catch (err) {
        appendMessages([{ role: 'agent', text: `⚠ ${err.message || 'Could not load the conversation'}` }]);
      }
    } else {
      await pollChat();
    }
    chat.querySelector('textarea').focus();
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

    if (b.pending_proposals) {
      const row = node('div', 'home-agent__item home-agent__item--proposal');
      const text = node('span', 'home-agent__text is-link',
        `${b.pending_proposals} proposed change(s) to your notes — review`);
      text.addEventListener('click', openProposals);
      row.append(node('span', 'home-agent__icon', '📝'), text);
      items.push(row);
    }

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
    const statusRow = node('div', 'home-agent__status', status(b));
    const talk = button('💬', 'Talk to the agent', openChat);
    talk.classList.add('home-agent__gear');
    const gear = button('⚙', 'Agent guidelines and allowed actions', openSettings);
    statusRow.append(talk, gear);
    const head = [statusRow];
    const s = b.last_session;
    if (s && (s.summary || s.error)) {
      const when = s.finished_at || s.started_at;
      const text = s.status === 'failed' ? `Last session failed: ${s.error || 'unknown error'}` : s.summary;
      const row = node('div', 'home-agent__thought', `🧠 ${text}`);
      row.title = `${s.steps} step(s), ${s.writes} action(s) · ${timeAgo(when)}`;
      head.push(row);
    }
    if (b.last_message) {
      const msg = node('div', 'home-agent__message is-link', `💬 ${b.last_message.text}`);
      msg.title = `${timeAgo(b.last_message.created_at)} — open the conversation`;
      msg.addEventListener('click', openChat);
      head.push(msg);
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

  window.homeAgent = { refresh: render, openSettings, openChat, openProposals };
})();

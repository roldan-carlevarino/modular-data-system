// AGENT › Chat — talk to the agent; it answers and can act in the same session.
(function () {
  'use strict';
  const UI = window.AgentUI;
  const { h, icon, button, toast, dateTime, markdown, errMessage } = UI;

  const SUGGESTIONS = [
    'What should I focus on today?',
    'How are my goals going?',
    'Quiz me on something I am forgetting.',
    'Interview me so you understand who I am and can set up my goals.',
  ];
  const MAX_CHARS = 4000;

  function dayLabel(iso) {
    const d = new Date(iso);
    const today = new Date();
    const yesterday = new Date(Date.now() - 86400000);
    if (d.toDateString() === today.toDateString()) return 'Today';
    if (d.toDateString() === yesterday.toDateString()) return 'Yesterday';
    return d.toLocaleDateString(undefined, { weekday: 'long', day: 'numeric', month: 'long' });
  }

  function messageEl(m) {
    const time = h('time.ag-msg__time', { datetime: m.created_at, title: dateTime(m.created_at) },
      new Date(m.created_at).toLocaleTimeString(undefined, { hour: '2-digit', minute: '2-digit' }));
    if (m.role === 'owner') {
      return h(`div.ag-msg.ag-msg--owner${m.pending ? '.is-pending' : ''}`,
        h('div.ag-msg__bubble', h('p.ag-msg__plain', m.text)),
        h('div.ag-msg__meta', m.channel === 'watch' ? [icon('clock', 11), 'from watch · '] : null, time));
    }
    const weekly = m.kind === 'weekly_review';
    return h(`div.ag-msg.ag-msg--agent${weekly ? '.is-weekly' : ''}`,
      h('span.ag-msg__avatar', icon('bot', 16)),
      h('div.ag-msg__content',
        weekly ? h('div.ag-msg__label', icon('calendar', 13), 'Weekly review') : null,
        h('div.ag-msg__bubble', markdown(m.text)),
        h('div.ag-msg__meta', time)));
  }

  function mount(root, ctx, opts = {}) {
    const state = { lastId: 0, seen: new Set(), thinking: false, sending: false, lastDay: null, timer: null, alive: true,
      polling: null };
    const log = h('div.ag-chat__log', { role: 'log', 'aria-live': 'polite', 'aria-label': 'Conversation' });
    const thinking = h('div.ag-chat__thinking', { hidden: true, role: 'status' },
      h('span.ag-typing', h('span'), h('span'), h('span')), 'The agent is thinking — this can take up to a minute');
    const input = h('textarea.ag-chat__input', {
      rows: 1, maxlength: MAX_CHARS, placeholder: 'Message the agent…', 'aria-label': 'Message',
    });
    const counter = h('span.ag-chat__counter', { 'aria-live': 'polite' });
    const send = button('', { icon: 'send', variant: 'primary', title: 'Send (Enter)', type: 'submit' });
    const form = h('form.ag-chat__composer', input, h('div.ag-chat__composer-side', counter, send));
    const notice = h('p.ag-chat__notice', { hidden: true });
    root.replaceChildren(h('div.ag-chat', log, thinking, notice, form,
      h('p.ag-chat__hint', 'Enter to send · Shift+Enter for a new line · It can read your whole dashboard and act on it.')));

    function scrollToEnd(force) {
      const near = log.scrollHeight - log.scrollTop - log.clientHeight < 120;
      if (force || near) log.scrollTop = log.scrollHeight;
    }

    function appendMessages(msgs) {
      for (const m of msgs) {
        if (m.id) {
          if (state.seen.has(m.id)) continue;
          state.seen.add(m.id);
        }
        const day = new Date(m.created_at).toDateString();
        if (day !== state.lastDay) {
          log.append(h('div.ag-chat__day', h('span', dayLabel(m.created_at))));
          state.lastDay = day;
        }
        log.append(messageEl(m));
        if (m.id) state.lastId = Math.max(state.lastId, m.id);
      }
    }

    function renderEmpty() {
      log.replaceChildren(UI.emptyState({
        icon: 'bot', title: 'Ask anything about your dashboard',
        text: 'It knows your notes, reviews, goals, calendar, tasks, library, careers and health data.',
        actions: SUGGESTIONS.map(s => button(s, { size: 'sm', onClick: () => submit(s) })),
      }));
    }

    function setThinking(on) {
      state.thinking = on;
      thinking.hidden = !on;
      schedule();
    }

    function schedule() {
      clearTimeout(state.timer);
      if (!state.alive) return;
      state.timer = setTimeout(poll, state.thinking ? 2500 : 15000);
    }

    /** One poll at a time: concurrent callers share the in-flight request. */
    function poll() {
      if (!state.polling) state.polling = doPoll().finally(() => { state.polling = null; });
      return state.polling;
    }

    async function doPoll() {
      if (!state.alive || document.hidden) { schedule(); return; }
      try {
        const res = await api.get('/agent/chat', { query: { after_id: state.lastId } });
        if (!state.alive) return;
        if (res.messages.some(m => m.role === 'owner')) {
          log.querySelectorAll('.ag-msg.is-pending').forEach(el => el.remove());
        }
        if (res.messages.length) {
          if (!state.lastId && !log.querySelector('.ag-msg')) log.replaceChildren();
          const agentReplied = res.messages.some(m => m.role === 'agent');
          appendMessages(res.messages);
          scrollToEnd(agentReplied);
          if (agentReplied) ctx.refresh();
        }
        setThinking(res.thinking);
      } catch (_) {
        schedule();
      }
    }

    async function submit(text) {
      text = (text ?? input.value).trim();
      if (!text || state.sending) return;
      state.sending = true;
      send.disabled = true;
      if (!log.querySelector('.ag-msg')) log.replaceChildren();
      appendMessages([]);
      log.append(messageEl({ role: 'owner', text, created_at: new Date().toISOString(), pending: true }));
      scrollToEnd(true);
      input.value = '';
      autosize();
      try {
        await api.post('/agent/chat', { text });
        setThinking(true);
        await poll();
      } catch (err) {
        log.querySelectorAll('.ag-msg.is-pending').forEach(el => el.remove());
        input.value = text;
        autosize();
        toast(errMessage(err), { kind: 'error' });
      } finally {
        state.sending = false;
        send.disabled = false;
        input.focus();
      }
    }

    function autosize() {
      input.style.height = 'auto';
      input.style.height = `${Math.min(input.scrollHeight, 200)}px`;
      const left = MAX_CHARS - input.value.length;
      counter.textContent = left < 300 ? `${left}` : '';
    }

    input.addEventListener('input', autosize);
    input.addEventListener('keydown', (e) => {
      if (e.key === 'Enter' && !e.shiftKey && !e.isComposing) { e.preventDefault(); submit(); }
    });
    form.addEventListener('submit', (e) => { e.preventDefault(); submit(); });

    function applyMode(o) {
      const off = o && o.status.mode !== 'brain';
      notice.hidden = !off;
      notice.textContent = off ? 'Chat needs the AI agent: set OPENAI_API_KEY on the server.' : '';
      input.disabled = !!off;
      send.disabled = !!off || state.sending;
    }

    (async () => {
      log.replaceChildren(UI.skeleton(4));
      try {
        const res = await api.get('/agent/chat', { query: { limit: 100 } });
        log.replaceChildren();
        if (res.messages.length) appendMessages(res.messages);
        else renderEmpty();
        scrollToEnd(true);
        setThinking(res.thinking);
      } catch (err) {
        log.replaceChildren(UI.errorState(err));
        schedule();
      }
      applyMode(ctx.overview);
      if (opts.prefill) submit(opts.prefill);
      else input.focus();
    })();

    const off = ctx.onOverview(applyMode);
    return () => { state.alive = false; clearTimeout(state.timer); off(); };
  }

  window.AgentViews = Object.assign(window.AgentViews || {}, { chat: { mount } });
})();

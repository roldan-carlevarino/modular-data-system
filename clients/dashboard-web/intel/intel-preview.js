/* =====================================================================
   intel-preview.js — Live preview + Save shortcuts for the block editor.

   Shortcuts (when the block editor textarea is focused):
     Ctrl/Cmd + Enter  → toggle / refresh live preview pane.
     Ctrl/Cmd + S      → click the Save button for this block.
     Esc               → close the live preview pane (if open).

   The preview opens automatically (side by side) when a block enters edit
   mode; closing it remembers the choice (localStorage intel.autoPreview)
   until it is opened again.

   Implementation: a MutationObserver attaches the listener directly to
   each `.block-editor` textarea as soon as it is inserted into the
   DOM. Visible Preview / Save buttons are also injected into the
   existing block editor toolbar as a fallback.
   ===================================================================== */
(function () {
  'use strict';

  const DEBOUNCE_MS = 250;
  const HINT_TEXT   = 'Ctrl+Enter preview · Ctrl+S save · Esc close';
  const ATTACHED    = 'data-preview-bound';
  const AUTO_KEY    = 'intel.autoPreview';

  function autoPreviewEnabled() {
    try { return localStorage.getItem(AUTO_KEY) !== '0'; } catch { return true; }
  }
  function rememberAutoPreview(on) {
    try { localStorage.setItem(AUTO_KEY, on ? '1' : '0'); } catch { /* noop */ }
  }

  // ────────────────────────────── Preview rendering ─────────────────
  function findOrCreatePreview(textarea) {
    const block = textarea.closest('.knowledge-block');
    if (!block) return null;
    let preview = block.querySelector(':scope > .block-live-preview');
    if (preview) return preview;

    preview = document.createElement('div');
    preview.className = 'block-live-preview';
    preview.innerHTML = `
      <div class="block-live-preview-header">
        <span class="block-live-preview-title">Preview</span>
        <span class="block-live-preview-hint">${HINT_TEXT}</span>
        <button type="button" class="block-live-preview-close" title="Close preview (Esc)">&times;</button>
      </div>
      <div class="block-live-preview-body block-content"></div>
    `;
    block.appendChild(preview);
    preview.querySelector('.block-live-preview-close')
      .addEventListener('click', () => {
        rememberAutoPreview(false);
        closePreview(textarea);
      });
    return preview;
  }

  function closePreview(textarea) {
    const block = textarea && textarea.closest && textarea.closest('.knowledge-block');
    if (!block) return;
    block.classList.remove('has-live-preview');
    const preview = block.querySelector(':scope > .block-live-preview');
    if (preview) preview.remove();
    delete textarea.dataset.previewOpen;
  }


  const renderSeq = new WeakMap();

  async function renderPreview(textarea) {
    // The editor may have been saved/cancelled while a debounced render was pending
    if (!textarea.isConnected || !textarea.dataset.previewOpen) return;
    const preview = findOrCreatePreview(textarea);
    if (!preview) return;
    const body = preview.querySelector('.block-live-preview-body');
    if (!body) return;

    // b2:// image refs need signed URLs (cached for 55 min by resolveB2Images)
    const seq = (renderSeq.get(textarea) || 0) + 1;
    renderSeq.set(textarea, seq);
    let raw = textarea.value || '';
    if (typeof window.resolveB2Images === 'function' && raw.includes('b2://')) {
      try { raw = await window.resolveB2Images(raw); } catch (_) { /* keep raw */ }
      if (renderSeq.get(textarea) !== seq) return; // a newer render started meanwhile
    }
    let html;
    try {
      if (typeof window.contentToHtml === 'function')      html = window.contentToHtml(raw);
      else if (typeof contentToHtml === 'function')        html = contentToHtml(raw);
      else                                                 html = raw.replace(/\n/g, '<br>');
    } catch (err) {
      body.innerHTML = `<pre class="block-live-preview-error">Preview error: ${escapeHtml((err && err.message) || String(err))}</pre>`;
      return;
    }
    body.innerHTML = html;

    if (typeof renderMathInElement === 'function') {
      try {
        renderMathInElement(body, {
          delimiters: [
            { left: '$$', right: '$$', display: true },
            { left: '$',  right: '$',  display: false }
          ],
          throwOnError: false, strict: false
        });
      } catch (_) { /* ignore */ }
    }

    if (typeof window.mermaid !== 'undefined') {
      const nodes = body.querySelectorAll('.mermaid-render');
      let i = 0;
      for (const div of nodes) {
        const code = decodeDataAttr(div.dataset.mermaidCode);
        if (!code) continue;
        try {
          const id = 'mermaid-preview-' + Date.now() + '-' + (i++);
          const { svg } = await window.mermaid.render(id, code);
          div.innerHTML = svg;
        } catch (err) {
          div.innerHTML = `<pre class="diagram-error">\u26a0 ${escapeHtml((err && err.message) || 'Diagram error')}</pre>`;
        }
      }
    }

    if (typeof window.renderCharts === 'function') {
      try { window.renderCharts(body); } catch (_) {}
    }
  }

  const timers = new WeakMap();
  function schedulePreview(textarea) {
    if (!textarea.dataset.previewOpen) return;
    const prev = timers.get(textarea);
    if (prev) clearTimeout(prev);
    timers.set(textarea, setTimeout(() => renderPreview(textarea), DEBOUNCE_MS));
  }

  function togglePreview(textarea, forceOpen) {
    const block = textarea.closest('.knowledge-block');
    if (!block) return;
    const isOpen = !!textarea.dataset.previewOpen;
    if (isOpen && !forceOpen) {
      rememberAutoPreview(false);
      closePreview(textarea);
    } else {
      rememberAutoPreview(true);
      textarea.dataset.previewOpen = '1';
      block.classList.add('has-live-preview');
      renderPreview(textarea);
    }
  }

  function clickSave(textarea) {
    const block = textarea.closest('.knowledge-block');
    if (!block) return;
    // Both the header Edit button and the hidden hover-edit button
    // (intel-edit-mode.js) may exist; click whichever is in "Save" state.
    const editBtn = Array.from(block.querySelectorAll('.edit-btn'))
      .find(b => /save/i.test(b.textContent || ''));
    if (editBtn) editBtn.click();
  }

  // ────────────────────────────── Per-textarea binding ──────────────
  function handleKey(textarea, e) {
    if (e.key === 'Enter' && (e.ctrlKey || e.metaKey)) {
      e.preventDefault(); e.stopPropagation();
      if (textarea.dataset.previewOpen) renderPreview(textarea);
      else togglePreview(textarea, true);
      return true;
    }
    if ((e.ctrlKey || e.metaKey) && (e.key === 's' || e.key === 'S')) {
      e.preventDefault(); e.stopPropagation();
      clickSave(textarea);
      return true;
    }
    if (e.key === 'Escape' && textarea.dataset.previewOpen) {
      e.preventDefault(); e.stopPropagation();
      closePreview(textarea);
      return true;
    }
    return false;
  }

  function bindTextarea(textarea) {
    if (!textarea || textarea.getAttribute(ATTACHED) === '1') return;
    textarea.setAttribute(ATTACHED, '1');

    textarea.addEventListener('keydown', (e) => handleKey(textarea, e));
    textarea.addEventListener('input',   () => schedulePreview(textarea));

    // Inject Preview / Save buttons into toolbar
    const toolbar = textarea.parentElement &&
                    textarea.parentElement.querySelector('.block-editor-toolbar');
    if (toolbar && !toolbar.querySelector('.btn-toggle-preview')) {
      const previewBtn = document.createElement('button');
      previewBtn.type = 'button';
      previewBtn.className = 'btn-toggle-preview';
      previewBtn.title = 'Toggle live preview (Ctrl+Enter)';
      previewBtn.textContent = 'Preview';
      previewBtn.addEventListener('click', (ev) => {
        ev.preventDefault();
        togglePreview(textarea);
        textarea.focus();
      });

      const saveBtn = document.createElement('button');
      saveBtn.type = 'button';
      saveBtn.className = 'btn-quick-save';
      saveBtn.title = 'Save block (Ctrl+S)';
      saveBtn.textContent = 'Save';
      saveBtn.addEventListener('click', (ev) => {
        ev.preventDefault();
        clickSave(textarea);
      });

      toolbar.appendChild(previewBtn);
      toolbar.appendChild(saveBtn);
    }

    if (autoPreviewEnabled()) {
      textarea.dataset.previewOpen = '1';
      const block = textarea.closest('.knowledge-block');
      if (block) block.classList.add('has-live-preview');
      renderPreview(textarea);
    }
  }

  // Drop preview panes whose block has left edit mode (saved / cancelled)
  function cleanupStalePreviews() {
    document.querySelectorAll('.knowledge-block.has-live-preview').forEach((block) => {
      if (block.querySelector('textarea.block-editor')) return;
      block.classList.remove('has-live-preview');
      const preview = block.querySelector(':scope > .block-live-preview');
      if (preview) preview.remove();
    });
  }

  function scanAndBind(root) {
    const scope = root && root.querySelectorAll ? root : document;
    scope.querySelectorAll('textarea.block-editor').forEach(bindTextarea);
  }

  // ────────────────────────────── Boot ──────────────────────────────
  function init() {
    scanAndBind(document);

    const obs = new MutationObserver((mutations) => {
      let removed = false;
      for (const m of mutations) {
        if (m.removedNodes.length) removed = true;
        for (const node of m.addedNodes) {
          if (node.nodeType !== 1) continue;
          if (node.matches && node.matches('textarea.block-editor')) bindTextarea(node);
          else if (node.querySelectorAll) scanAndBind(node);
        }
      }
      if (removed) cleanupStalePreviews();
    });
    obs.observe(document.body, { childList: true, subtree: true });

    // Capture-phase fallback (in case another handler stops propagation later).
    document.addEventListener('keydown', (e) => {
      const ta = e.target;
      if (!ta || !ta.classList || !ta.classList.contains('block-editor')) return;
      handleKey(ta, e);
    }, true);

    console.info('[intel-preview] ready — Ctrl+Enter preview · Ctrl+S save · Esc close');
  }

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', init);
  } else {
    init();
  }
})();

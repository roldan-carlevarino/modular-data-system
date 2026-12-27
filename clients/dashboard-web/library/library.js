/* Library tab — papers, books, competitions */
(function () {
    'use strict';

    const API = API_BASE;
    const $ = (id) => document.getElementById(id);

    // ---- Status options per type ----
    const STATUS_OPTIONS = {
        paper: ['wishlist', 'reading', 'done', 'archived'],
        book: ['wishlist', 'reading', 'done', 'archived'],
        competition: ['wishlist', 'upcoming', 'active', 'submitted', 'done', 'abandoned'],
        website: ['active', 'reading', 'done', 'archived'],
    };

    // ---- State ----
    const state = {
        items: [],
        collections: [],
        collectionsReady: false,
        collectionsError: null,
        projects: [],
        projectsReady: false,
        tags: [],
        filters: { type: '', status: '', q: '', collection_id: null, tag: null },
        selectedId: null,
        editing: null,        // null = new, otherwise existing id
        editingAuthors: [],
        editingCollection: null, // null = new, otherwise collection object
        importDraft: null,
        importPdf: null,      // File object when importing from a PDF
        importValue: null,
        importRequest: 0,
        itemsRequest: 0,
        collectionsRequest: 0,
        itemsError: null,
        totalItems: null,
        collapsedCollections: new Set(), // collection ids that are collapsed in the tree
        showArchived: false,  // whether archived collections are shown in the tree
        detailItem: null,     // full item currently shown in the detail pane
    };

    // ---- API helpers ----
    async function api(path, opts = {}) {
        const res = await fetch(`${API}${path}`, opts);
        if (!res.ok) {
            let msg = res.statusText;
            try { msg = (await res.json()).detail || msg; } catch (_) {}
            throw new Error(msg);
        }
        if (res.status === 204) return null;
        return res.json();
    }
    const apiJson = (path, method, body) => api(path, {
        method,
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(body),
    });

    // ---- Init ----
    function init() {
        if (!$('library')) return;

        // Top buttons
        $('libNewBtn').addEventListener('click', () => openItemModal(null));
        $('libImportBtn').addEventListener('click', openImportModal);
        $('libNewCollectionBtn').addEventListener('click', () => openCollectionModal(null));
        $('libToggleArchivedBtn').addEventListener('click', toggleShowArchived);

        // Collection modal
        $('libColModalClose').addEventListener('click', closeCollectionModal);
        $('libColModalCancel').addEventListener('click', closeCollectionModal);
        $('libColModalSave').addEventListener('click', saveCollectionModal);
        $('libColModalDelete').addEventListener('click', deleteCollectionFromModal);
        $('libColModalArchive').addEventListener('click', toggleArchiveFromModal);

        // Search (debounced)
        let searchTimer = null;
        $('libSearch').addEventListener('input', (e) => {
            clearTimeout(searchTimer);
            state.filters.q = e.target.value.trim();
            state.itemsRequest++;
            searchTimer = setTimeout(() => {
                loadItems();
            }, 250);
        });

        // Filter chips
        document.querySelectorAll('[data-group="lib-type"] .library__chip').forEach(btn => {
            btn.addEventListener('click', () => {
                document.querySelectorAll('[data-group="lib-type"] .library__chip').forEach(b => b.classList.remove('is-active'));
                btn.classList.add('is-active');
                state.filters.type = btn.dataset.value;
                loadItems();
            });
        });
        document.querySelectorAll('[data-group="lib-status"] .library__chip').forEach(btn => {
            btn.addEventListener('click', () => {
                document.querySelectorAll('[data-group="lib-status"] .library__chip').forEach(b => b.classList.remove('is-active'));
                btn.classList.add('is-active');
                state.filters.status = btn.dataset.value;
                loadItems();
            });
        });

        // Item modal
        $('libModalClose').addEventListener('click', closeItemModal);
        $('libModalCancel').addEventListener('click', closeItemModal);
        $('libModalSave').addEventListener('click', saveItemModal);
        document.querySelectorAll('[data-group="lib-modal-type"] .library__chip').forEach(btn => {
            btn.addEventListener('click', () => {
                document.querySelectorAll('[data-group="lib-modal-type"] .library__chip').forEach(b => b.classList.remove('is-active'));
                btn.classList.add('is-active');
                refreshStatusOptions(btn.dataset.value);
                toggleDateFields(btn.dataset.value);
            });
        });

        // Import modal
        $('libImportClose').addEventListener('click', closeImportModal);
        $('libImportCancel').addEventListener('click', closeImportModal);
        $('libImportFetch').addEventListener('click', fetchImport);
        $('libImportSave').addEventListener('click', saveImport);
        $('libImportInput').addEventListener('keydown', (e) => {
            if (e.key === 'Enter') { e.preventDefault(); fetchImport(); }
        });
        $('libImportInput').addEventListener('input', invalidateImport);
        $('libImportPdf').addEventListener('change', fetchImportPdf);

        // Lazy load when the tab becomes active
        const tab = $('tab12');
        if (tab) {
            tab.addEventListener('change', () => { if (tab.checked) refreshAll(); });
            if (tab.checked) refreshAll();
        } else {
            refreshAll();
        }
    }

    async function refreshAll() {
        await Promise.all([loadProjects(), loadCollections(), loadTags(), loadStats(), loadItems()]);
    }

    // ---- Loaders ----
    async function loadItems() {
        const request = ++state.itemsRequest;
        const params = new URLSearchParams();
        if (state.filters.type) params.set('type', state.filters.type);
        if (state.filters.status) params.set('status', state.filters.status);
        if (state.filters.q) params.set('q', state.filters.q);
        if (state.filters.tag) params.set('tag', state.filters.tag);
        if (state.filters.collection_id) {
            params.set('collection_id', state.filters.collection_id);
            params.set('include_sub', 'true');
        }
        try {
            const items = [];
            const pageSize = 500;
            params.set('limit', pageSize);
            let page;
            do {
                params.set('offset', items.length);
                page = await api(`/library/items?${params}`);
                if (request !== state.itemsRequest) return;
                items.push(...page);
            } while (page.length === pageSize);
            state.items = items;
            state.itemsError = null;
        } catch (e) {
            if (request !== state.itemsRequest) return;
            state.itemsError = e.message;
        }
        renderList();
    }

    async function loadCollections() {
        const request = ++state.collectionsRequest;
        state.collectionsReady = false;
        try {
            const collections = await api('/library/collections?include_archived=true');
            if (request !== state.collectionsRequest) return;
            state.collections = collections;
            state.collectionsReady = true;
            state.collectionsError = null;
        } catch (e) {
            if (request !== state.collectionsRequest) return;
            state.collectionsError = e.message;
        }
        renderCollections();
    }

    function toggleShowArchived() {
        state.showArchived = !state.showArchived;
        const btn = $('libToggleArchivedBtn');
        if (btn) {
            btn.setAttribute('aria-pressed', state.showArchived ? 'true' : 'false');
            btn.classList.toggle('is-active', state.showArchived);
            btn.title = state.showArchived ? 'Hide archived collections' : 'Show archived collections';
        }
        if (!state.showArchived && state.collections.find(c => c.id === state.filters.collection_id)?.archived) {
            state.filters.collection_id = null;
            loadItems();
        }
        renderCollections();
    }

    async function loadProjects() {
        state.projectsReady = false;
        try {
            state.projects = await api('/library/projects');
            state.projectsReady = true;
        } catch (e) {
            console.warn('library/projects failed:', e);
        }
    }

    async function loadTags() {
        try { state.tags = await api('/library/tags'); }
        catch (e) { state.tags = []; }
        renderTags();
    }

    async function loadStats() {
        try {
            const s = await api('/library/stats');
            state.totalItems = s.total;
            $('libStats').innerHTML = `
                <div><strong>${s.total}</strong> items</div>
                <div><strong>${s.with_files}</strong> with PDF</div>
            `;
            renderCollections();
        } catch (e) {
            state.totalItems = null;
            $('libStats').textContent = '—';
            renderCollections();
        }
    }

    // ---- Renderers ----
    function collectionsByParent(collections) {
        const ids = new Set(collections.map(c => c.id));
        const byParent = new Map();
        collections.forEach(c => {
            const parent = ids.has(c.parent_id) ? c.parent_id : null;
            if (!byParent.has(parent)) byParent.set(parent, []);
            byParent.get(parent).push(c);
        });
        return byParent;
    }

    function renderList() {
        const list = $('libList');
        const empty = $('libEmpty');
        if (state.itemsError) {
            list.innerHTML = '';
            empty.textContent = `Could not load items: ${state.itemsError}`;
            empty.style.display = 'block';
            return;
        }
        if (!state.items.length) {
            list.innerHTML = '';
            empty.innerHTML = 'No items yet. Click <strong>New item</strong> or <strong>Import</strong> by DOI/arXiv/ISBN.';
            empty.style.display = 'block';
            return;
        }
        empty.style.display = 'none';
        list.innerHTML = state.items.map(it => `
            <article class="library__card ${state.selectedId === it.id ? 'is-selected' : ''}" data-id="${it.id}">
                <div class="library__card-head">
                    <span class="library__card-type library__card-type--${it.type}">${typeLabel(it.type)}</span>
                    <span class="library__card-status library__card-status--${it.status}">${it.status}</span>
                    ${it.year ? `<span class="library__card-year">${it.year}</span>` : ''}
                    ${dueBadge(it)}
                </div>
                <h3 class="library__card-title">${escapeHtml(it.title || '(untitled)')}</h3>
                ${it.authors && it.authors.length
                    ? `<div class="library__card-authors">${it.authors.slice(0, 3).map(a => escapeHtml(a.name || a)).join(', ')}${it.authors.length > 3 ? ' et al.' : ''}</div>`
                    : ''}
                <div class="library__card-meta">
                    ${it.tags && it.tags.length ? `<span>🏷 ${it.tags.slice(0, 3).map(escapeHtml).join(', ')}</span>` : ''}
                    ${it.notes_count ? `<span>📝 ${it.notes_count}</span>` : ''}
                    ${it.highlights_count ? `<span>✎ ${it.highlights_count}</span>` : ''}
                    ${it.file_path ? `<span title="Has PDF">📄</span>` : ''}
                    ${it.links && it.links.length ? `<span>🔗 ${it.links.length}</span>` : ''}
                </div>
            </article>
        `).join('');

        list.querySelectorAll('.library__card').forEach(card => {
            card.addEventListener('click', () => {
                const id = parseInt(card.dataset.id, 10);
                state.selectedId = id;
                renderList();
                renderDetail(id);
            });
        });
    }

    function renderCollections() {
        const ul = $('libCollectionList');
        if (state.collectionsError) {
            ul.innerHTML = `<li class="library__error">Could not load collections: ${escapeHtml(state.collectionsError)} <button type="button" class="library__btn library__btn--ghost" id="libRetryCollections">Retry</button></li>`;
            $('libRetryCollections').addEventListener('click', loadCollections);
            return;
        }

        // Build parent -> children index (Zotero-style nested tree)
        const visible = state.collections.filter(c => state.showArchived || !c.archived);
        const byParent = collectionsByParent(visible);

        const rowHtml = (c, depth) => {
            const children = byParent.get(c.id) || [];
            const hasChildren = children.length > 0;
            const collapsed = state.collapsedCollections.has(c.id);
            const caret = hasChildren
                ? `<button type="button" class="library__col-caret" data-toggle-id="${c.id}">${collapsed ? '▸' : '▾'}</button>`
                : '<span class="library__col-caret library__col-caret--empty"></span>';
            let html = `
                <li class="library__col-item ${state.filters.collection_id === c.id ? 'is-active' : ''}${c.archived ? ' is-archived' : ''}"
                    data-id="${c.id}" style="padding-left:${0.4 + depth * 0.9}rem">
                    ${caret}
                    <span class="library__col-name">${escapeHtml(c.name)}${c.archived ? ' <span class="library__col-arch" title="Archived">🗄</span>' : ''}${c.project_name ? `<span class="library__col-proj" title="Linked to project">· ${escapeHtml(c.project_name)}</span>` : ''}</span>
                    <span class="library__col-right">
                        <em>${c.item_count}</em>
                        <button type="button" class="library__col-edit" data-edit-id="${c.id}" title="Edit collection">⚙</button>
                    </span>
                </li>`;
            if (hasChildren && !collapsed) {
                html += children.map(ch => rowHtml(ch, depth + 1)).join('');
            }
            return html;
        };

        const roots = byParent.get(null) || [];
        const all = `<li class="library__col-item ${state.filters.collection_id === null ? 'is-active' : ''}" data-id=""><span class="library__col-caret library__col-caret--empty"></span><span>All items</span><em>${state.totalItems ?? '—'}</em></li>`;
        ul.innerHTML = all + roots.map(c => rowHtml(c, 0)).join('');

        ul.querySelectorAll('.library__col-caret[data-toggle-id]').forEach(btn => {
            btn.addEventListener('click', (e) => {
                e.stopPropagation();
                const id = parseInt(btn.dataset.toggleId, 10);
                if (state.collapsedCollections.has(id)) state.collapsedCollections.delete(id);
                else state.collapsedCollections.add(id);
                renderCollections();
            });
        });
        ul.querySelectorAll('.library__col-item').forEach(li => {
            li.addEventListener('click', (e) => {
                if (e.target.closest('.library__col-edit')) return; // handled below
                if (e.target.closest('.library__col-caret')) return; // toggle handled above
                const v = li.dataset.id;
                state.filters.collection_id = v ? parseInt(v, 10) : null;
                renderCollections();
                loadItems();
            });
        });
        ul.querySelectorAll('.library__col-edit').forEach(btn => {
            btn.addEventListener('click', (e) => {
                e.stopPropagation();
                const id = parseInt(btn.dataset.editId, 10);
                const col = state.collections.find(c => c.id === id);
                if (col) openCollectionModal(col);
            });
        });
    }

    function renderTags() {
        const el = $('libTagCloud');
        if (!state.tags.length) { el.innerHTML = '<span class="library__hint">No tags yet.</span>'; return; }
        el.innerHTML = state.tags.slice(0, 30).map(t => `
            <button class="library__tag ${state.filters.tag === t.tag ? 'is-active' : ''}" data-tag="${escapeHtml(t.tag)}">
                ${escapeHtml(t.tag)} <em>${t.count}</em>
            </button>
        `).join('');
        el.querySelectorAll('.library__tag').forEach(b => {
            b.addEventListener('click', () => {
                state.filters.tag = (state.filters.tag === b.dataset.tag) ? null : b.dataset.tag;
                renderTags();
                loadItems();
            });
        });
    }

    async function renderDetail(id) {
        const det = $('libDetail');
        det.innerHTML = '<div class="library__detail-empty">Loading…</div>';
        let item, notes = [], highlights = [];
        try {
            [item, notes, highlights] = await Promise.all([
                api(`/library/items/${id}`),
                api(`/library/items/${id}/notes`),
                api(`/library/items/${id}/highlights`),
            ]);
        } catch (e) {
            if (state.selectedId !== id) return;
            det.innerHTML = `<div class="library__detail-empty">Error: ${escapeHtml(e.message)}</div>`;
            return;
        }
        if (state.selectedId !== id) return; // another item was selected meanwhile
        state.detailItem = item;
        const authorsStr = (item.authors || []).map(a => escapeHtml(a.name || a)).join(', ');
        // HTML parsing removes the first newline immediately after a textarea tag.
        det.innerHTML = `
            <div class="library__detail-head">
                <span class="library__card-type library__card-type--${item.type}">${typeLabel(item.type)}</span>
                <div class="library__detail-actions">
                    <button class="library__icon-btn" id="libDetIngest" title="Ingest into knowledge base (Ask)">🧠</button>
                    <button class="library__icon-btn" id="libDetEdit" title="Edit">✎</button>
                    <button class="library__icon-btn" id="libDetDelete" title="Delete">🗑</button>
                </div>
            </div>
            <h3 class="library__detail-title">${escapeHtml(item.title || '(untitled)')}</h3>
            <div class="library__detail-meta">
                ${authorsStr ? `<div>${authorsStr}</div>` : ''}
                ${item.year ? `<div>${item.year}</div>` : ''}
                <div>Status:
                    <select id="libDetStatus" class="library__inline-select">
                        ${(STATUS_OPTIONS[item.type] || []).map(s =>
                            `<option value="${s}" ${s === item.status ? 'selected' : ''}>${s}</option>`).join('')}
                    </select>
                </div>
                ${item.external_id ? `<div class="library__hint">${escapeHtml(item.external_id)}</div>` : ''}
                ${item.primary_url
                    ? `<div><a href="${safeUrl(item.primary_url)}" target="_blank" rel="noopener">Open primary URL ↗</a></div>`
                    : ''}
                ${(item.start_date || item.due_date)
                    ? `<div>${item.start_date ? `Start: <strong>${item.start_date}</strong>` : ''}${item.start_date && item.due_date ? ' · ' : ''}${item.due_date ? `Due: <strong>${item.due_date}</strong> ${dueBadge(item)}` : ''}</div>`
                    : ''}
            </div>
            ${item.summary
                ? `<details class="library__detail-summary"><summary>Summary</summary><p>${escapeHtml(item.summary)}</p></details>`
                : ''}
            ${item.tags && item.tags.length
                ? `<div class="library__detail-tags">${item.tags.map(t => `<span class="library__tag">${escapeHtml(t)}</span>`).join('')}</div>`
                : ''}

            <section class="library__sect">
                <h4>Links <button class="library__icon-btn" id="libAddLinkBtn">+</button></h4>
                <ul class="library__links">
                    ${(item.links || []).map(l => `
                        <li>
                            <a href="${safeUrl(l.url)}" target="_blank" rel="noopener">${escapeHtml(l.label)}</a>
                            <span class="library__link-kind">${escapeHtml(l.kind)}</span>
                            <button class="library__icon-btn library__link-del" data-id="${l.id}" title="Remove">×</button>
                        </li>
                    `).join('') || '<li class="library__hint">No links yet.</li>'}
                </ul>
            </section>

            <section class="library__sect">
                <h4>PDF</h4>
                <div class="library__file">
                    ${item.file_path
                        ? `<button class="library__btn library__btn--ghost" id="libOpenPdf">Open PDF ↗</button>
                           <button class="library__btn library__btn--ghost" id="libDeletePdf">Remove</button>
                           <div class="library__hint">${escapeHtml(item.file_path)}</div>`
                        : `<input type="file" id="libUploadPdf" accept="application/pdf">
                           <span class="library__hint">No PDF attached.</span>`}
                </div>
            </section>

            <section class="library__sect">
                <h4>Notes <button class="library__icon-btn" id="libAddNoteBtn">+</button></h4>
                <div id="libNotes" class="library__notes">
                    ${notes.map(n => `
                        <div class="library__note" data-id="${n.id}">
                            <textarea class="library__note-body">
${escapeHtml(n.body_md)}</textarea>
                            <div class="library__note-foot">
                                <span class="library__hint">${formatTime(n.updated_at)}</span>
                                <button class="library__btn library__btn--ghost library__note-save">Save</button>
                                <button class="library__icon-btn library__note-del">🗑</button>
                            </div>
                        </div>
                    `).join('') || '<div class="library__hint">No notes yet.</div>'}
                </div>
            </section>

            <section class="library__sect">
                <h4>Highlights <button class="library__icon-btn" id="libAddHlBtn">+</button></h4>
                <div id="libHighlights" class="library__highlights">
                    ${highlights.map(h => `
                        <blockquote class="library__hl" data-id="${h.id}">
                            ${h.locator ? `<div class="library__hl-loc">${escapeHtml(h.locator)}</div>` : ''}
                            <p>${escapeHtml(h.quote)}</p>
                            ${h.comment ? `<div class="library__hl-comment">${escapeHtml(h.comment)}</div>` : ''}
                            <button class="library__icon-btn library__hl-del">×</button>
                        </blockquote>
                    `).join('') || '<div class="library__hint">No highlights yet.</div>'}
                </div>
            </section>
        `;

        wireDetail(item, notes, highlights);
    }

    function wireDetail(item) {
        $('libDetEdit').addEventListener('click', () => openItemModal(item.id));
        const ingestBtn = $('libDetIngest');
        if (ingestBtn) {
            ingestBtn.addEventListener('click', async () => {
                if (ingestBtn.disabled) return;
                ingestBtn.disabled = true;
                const prev = ingestBtn.textContent;
                ingestBtn.textContent = '⏳';
                try {
                    const r = await apiJson('/kn/documents/from-library', 'POST',
                        { library_item_id: item.id });
                    if (r.duplicate) {
                        alert('Already in the knowledge base (linked). You can ask about it in the Ask tab.');
                    } else {
                        alert(`Ingested "${r.title}" into the knowledge base (${r.chunks} chunks). ` +
                              `Extraction will run on the worker; then ask about it in the Ask tab.`);
                    }
                } catch (e) {
                    alert(`Ingest failed: ${e.message}`);
                } finally {
                    ingestBtn.disabled = false;
                    ingestBtn.textContent = prev;
                }
            });
        }
        $('libDetDelete').addEventListener('click', async () => {
            if (!confirm(`Delete "${item.title}"?`)) return;
            try {
                await api(`/library/items/${item.id}`, { method: 'DELETE' });
                state.selectedId = null;
                $('libDetail').innerHTML = '<div class="library__detail-empty">Select an item to see details.</div>';
                await refreshAll();
            } catch (e) { alert(`Delete failed: ${e.message}`); }
        });
        $('libDetStatus').addEventListener('change', async (e) => {
            try {
                await apiJson(`/library/items/${item.id}`, 'PATCH', { status: e.target.value });
                await loadItems();
            } catch (err) { alert(err.message); }
        });

        $('libAddLinkBtn').addEventListener('click', async () => {
            const url = prompt('URL?');
            if (!url) return;
            const label = prompt('Label?', url) || url;
            const kind = prompt('Kind (main, docs, leaderboard, github, discord, writeup, video, pdf):', 'main') || 'main';
            try {
                await apiJson(`/library/items/${item.id}/links`, 'POST', { url, label, kind });
                renderDetail(item.id);
            } catch (e) { alert(e.message); }
        });
        document.querySelectorAll('.library__link-del').forEach(b => {
            b.addEventListener('click', async () => {
                if (!confirm('Remove this link?')) return;
                try {
                    await api(`/library/links/${b.dataset.id}`, { method: 'DELETE' });
                    renderDetail(item.id);
                } catch (e) { alert(e.message); }
            });
        });

        // PDF
        const upl = $('libUploadPdf');
        if (upl) {
            upl.addEventListener('change', async (e) => {
                const f = e.target.files[0];
                if (!f) return;
                const fd = new FormData();
                fd.append('file', f);
                try {
                    await api(`/library/items/${item.id}/file`, { method: 'POST', body: fd });
                    await Promise.all([loadItems(), loadStats()]);
                    renderDetail(item.id);
                } catch (err) { alert(err.message); }
            });
        }
        const openPdf = $('libOpenPdf');
        if (openPdf) {
            openPdf.addEventListener('click', async () => {
                try {
                    const r = await api(`/library/items/${item.id}/file-url`);
                    window.open(r.url, '_blank');
                } catch (e) { alert(e.message); }
            });
        }
        const delPdf = $('libDeletePdf');
        if (delPdf) {
            delPdf.addEventListener('click', async () => {
                if (!confirm('Remove the PDF from storage?')) return;
                try {
                    await api(`/library/items/${item.id}/file`, { method: 'DELETE' });
                    await Promise.all([loadItems(), loadStats()]);
                    renderDetail(item.id);
                } catch (e) { alert(e.message); }
            });
        }

        // Notes
        $('libAddNoteBtn').addEventListener('click', async () => {
            try {
                await apiJson(`/library/items/${item.id}/notes`, 'POST', { body_md: '' });
                renderDetail(item.id);
            } catch (e) { alert(e.message); }
        });
        document.querySelectorAll('.library__note-save').forEach(btn => {
            btn.addEventListener('click', async () => {
                const note = btn.closest('.library__note');
                const body = note.querySelector('.library__note-body').value;
                try {
                    await apiJson(`/library/notes/${note.dataset.id}`, 'PATCH', { body_md: body });
                    btn.textContent = 'Saved ✓';
                    setTimeout(() => { btn.textContent = 'Save'; }, 1200);
                } catch (e) { alert(e.message); }
            });
        });
        document.querySelectorAll('.library__note-del').forEach(btn => {
            btn.addEventListener('click', async () => {
                const note = btn.closest('.library__note');
                if (!confirm('Delete this note?')) return;
                try {
                    await api(`/library/notes/${note.dataset.id}`, { method: 'DELETE' });
                    renderDetail(item.id);
                } catch (e) { alert(e.message); }
            });
        });

        // Highlights
        $('libAddHlBtn').addEventListener('click', async () => {
            const quote = prompt('Quote?');
            if (!quote) return;
            const locator = prompt('Locator (page, section, timestamp)?') || null;
            const comment = prompt('Comment?') || null;
            try {
                await apiJson(`/library/items/${item.id}/highlights`, 'POST', { quote, locator, comment });
                renderDetail(item.id);
            } catch (e) { alert(e.message); }
        });
        document.querySelectorAll('.library__hl-del').forEach(btn => {
            btn.addEventListener('click', async () => {
                const hl = btn.closest('.library__hl');
                if (!confirm('Delete this highlight?')) return;
                try {
                    await api(`/library/highlights/${hl.dataset.id}`, { method: 'DELETE' });
                    renderDetail(item.id);
                } catch (e) { alert(e.message); }
            });
        });
    }

    // ---- Item modal ----
    function openItemModal(id) {
        if (!state.collectionsReady) {
            alert('Collections are unavailable. Retry loading them before editing an item.');
            return;
        }
        state.editing = id;
        state.editingAuthors = [];
        const modal = $('libModal');
        $('libModalTitle').textContent = id ? 'Edit item' : 'New item';
        if (id) {
            // Fall back to the open detail item: it may be hidden by the current list filters.
            const it = state.items.find(x => x.id === id)
                || (state.detailItem && state.detailItem.id === id ? state.detailItem : null);
            if (!it) return;
            state.editingAuthors = it.authors || [];
            setActiveChip('lib-modal-type', it.type);
            refreshStatusOptions(it.type, it.status);
            toggleDateFields(it.type);
            $('libFTitle').value = it.title || '';
            $('libFYear').value = it.year || '';
            $('libFAuthors').value = (it.authors || []).map(a => a.name || a).join(', ');
            $('libFUrl').value = it.primary_url || '';
            $('libFTags').value = (it.tags || []).join(', ');
            $('libFSummary').value = it.summary || '';
            $('libFStart').value = it.start_date || '';
            $('libFDue').value = it.due_date || '';
            renderCollectionsChecklist((it.collections || []).map(c => c.id));
        } else {
            setActiveChip('lib-modal-type', 'paper');
            refreshStatusOptions('paper');
            toggleDateFields('paper');
            ['libFTitle', 'libFYear', 'libFAuthors', 'libFUrl', 'libFTags', 'libFSummary', 'libFStart', 'libFDue']
                .forEach(k => $(k).value = '');
            renderCollectionsChecklist([]);
        }
        modal.style.display = 'flex';
        $('libFTitle').focus();
    }
    function closeItemModal() { $('libModal').style.display = 'none'; }

    function renderCollectionsChecklist(selectedIds) {
        const el = $('libFCollections');
        if (!el) return;
        const sel = new Set((selectedIds || []).map(Number));
        const visible = state.collections.filter(c => state.showArchived || !c.archived || sel.has(c.id));
        if (!visible.length) {
            el.innerHTML = '<em class="library__hint">No collections yet. Create one from the sidebar.</em>';
            return;
        }
        // Nested tree, mirroring the sidebar order.
        const byParent = collectionsByParent(visible);
        const rowHtml = (c, depth) => {
            let html = `
                <label class="library__chk" style="padding-left:${depth * 1.1}rem">
                    <input type="checkbox" value="${c.id}" ${sel.has(c.id) ? 'checked' : ''}>
                    <span>${escapeHtml(c.name)}${c.archived ? ' (archived)' : ''}</span>
                </label>`;
            (byParent.get(c.id) || []).forEach(ch => { html += rowHtml(ch, depth + 1); });
            return html;
        };
        el.innerHTML = (byParent.get(null) || []).map(c => rowHtml(c, 0)).join('');
    }

    function getSelectedCollectionIds() {
        return Array.from(document.querySelectorAll('#libFCollections input[type=checkbox]:checked'))
            .map(i => parseInt(i.value, 10));
    }

    function refreshStatusOptions(type, current) {
        const sel = $('libFStatus');
        sel.innerHTML = (STATUS_OPTIONS[type] || []).map(s =>
            `<option value="${s}" ${s === current ? 'selected' : ''}>${s}</option>`).join('');
    }

    function toggleDateFields(type) {
        const el = $('libFDates');
        if (el) el.style.display = (type === 'competition') ? 'flex' : 'none';
        // Websites are bookmarks: Year / Authors don't apply, hide them.
        const isWeb = (type === 'website');
        const yearField = $('libFYearField');
        const authorsField = $('libFAuthorsField');
        if (yearField) yearField.style.display = isWeb ? 'none' : '';
        if (authorsField) authorsField.style.display = isWeb ? 'none' : '';
    }

    function setActiveChip(group, value) {
        document.querySelectorAll(`[data-group="${group}"] .library__chip`).forEach(b => {
            b.classList.toggle('is-active', b.dataset.value === value);
        });
    }

    function parseAuthors(text, existing) {
        const remaining = existing.slice();
        if (text === remaining.map(a => a.name || a).join(', ')) return remaining;
        const authors = [];
        let rest = text.trim();
        while (rest) {
            let match = -1;
            remaining.forEach((author, index) => {
                const name = author.name || author;
                const suffix = typeof name === 'string' && rest.startsWith(name)
                    ? rest.slice(name.length).trimStart() : null;
                if (suffix !== null && (!suffix || suffix.startsWith(',')) &&
                    (match < 0 || name.length > (remaining[match].name || remaining[match]).length)) {
                    match = index;
                }
            });
            if (match >= 0) {
                const author = remaining.splice(match, 1)[0];
                rest = rest.slice((author.name || author).length).trimStart();
                authors.push(author);
            } else {
                const comma = rest.indexOf(',');
                const name = (comma < 0 ? rest : rest.slice(0, comma)).trim();
                if (name) authors.push({ name });
                rest = comma < 0 ? '' : rest.slice(comma);
            }
            if (rest.startsWith(',')) rest = rest.slice(1).trimStart();
        }
        return authors;
    }

    async function saveItemModal() {
        if (!state.collectionsReady) {
            alert('Collections are unavailable. Retry loading them before saving.');
            return;
        }
        const type = document.querySelector('[data-group="lib-modal-type"] .library__chip.is-active')?.dataset.value || 'paper';
        const title = $('libFTitle').value.trim();
        if (!title) { alert('Title is required'); return; }
        const yearVal = $('libFYear').value.trim();
        const payload = {
            type,
            title,
            year: yearVal ? parseInt(yearVal, 10) : null,
            status: $('libFStatus').value,
            authors: parseAuthors($('libFAuthors').value, state.editingAuthors),
            primary_url: $('libFUrl').value.trim() || null,
            summary: $('libFSummary').value.trim() || null,
            tags: $('libFTags').value.split(',').map(s => s.trim()).filter(Boolean),
            collection_ids: getSelectedCollectionIds(),
            start_date: (type === 'competition' ? ($('libFStart').value || null) : null),
            due_date: (type === 'competition' ? ($('libFDue').value || null) : null),
        };
        try {
            if (state.editing) {
                await apiJson(`/library/items/${state.editing}`, 'PATCH', payload);
            } else {
                const r = await apiJson('/library/items', 'POST', payload);
                state.selectedId = r.id;
            }
            closeItemModal();
            await refreshAll();
            if (state.selectedId) renderDetail(state.selectedId);
        } catch (e) { alert(`Save failed: ${e.message}`); }
    }

    // ---- Import modal ----
    function invalidateImport() {
        state.importRequest++;
        state.importDraft = null;
        state.importPdf = null;
        state.importValue = null;
        $('libImportPdf').value = '';
        $('libImportPdfName').textContent = '';
        $('libImportPreview').innerHTML = '';
        $('libImportSave').disabled = true;
    }

    function openImportModal() {
        invalidateImport();
        $('libImportInput').value = '';
        $('libImportModal').style.display = 'flex';
        $('libImportInput').focus();
    }
    function closeImportModal() {
        invalidateImport();
        $('libImportModal').style.display = 'none';
    }

    function renderImportPreview(d) {
        $('libImportPreview').innerHTML = `
            <div class="library__import-card">
                <div class="library__card-type library__card-type--${d.type}">${typeLabel(d.type)}</div>
                <h4>${escapeHtml(d.title || '(untitled)')}</h4>
                <div class="library__hint">${(d.authors || []).map(a => escapeHtml(a.name)).join(', ')}${d.year ? ` · ${d.year}` : ''}</div>
                ${d.summary ? `<p class="library__import-summary">${escapeHtml(d.summary).slice(0, 400)}${d.summary.length > 400 ? '…' : ''}</p>` : ''}
                <div class="library__hint">${escapeHtml(d.external_id || '')}</div>
            </div>
        `;
    }

    async function fetchImport() {
        const value = $('libImportInput').value.trim();
        if (!value) return;
        invalidateImport();
        const request = state.importRequest;
        $('libImportPreview').innerHTML = '<div class="library__hint">Fetching…</div>';
        try {
            const r = await apiJson('/library/import', 'POST', { value, save: false });
            if (request !== state.importRequest) return;
            state.importDraft = r.draft;
            state.importValue = value;
            renderImportPreview(r.draft);
            $('libImportSave').disabled = false;
        } catch (e) {
            if (request !== state.importRequest) return;
            $('libImportPreview').innerHTML = `<div class="library__error">${escapeHtml(e.message)}</div>`;
        }
    }

    async function fetchImportPdf(e) {
        const f = e.target.files[0];
        if (!f) return;
        invalidateImport();
        const request = state.importRequest;
        state.importPdf = f;
        $('libImportInput').value = '';
        $('libImportPdfName').textContent = f.name;
        $('libImportPreview').innerHTML = '<div class="library__hint">Reading PDF…</div>';
        $('libImportSave').disabled = true;
        try {
            const fd = new FormData();
            fd.append('file', f);
            fd.append('save', 'false');
            const r = await api('/library/import-pdf', { method: 'POST', body: fd });
            if (request !== state.importRequest) return;
            state.importDraft = r.draft;
            renderImportPreview(r.draft);
            $('libImportSave').disabled = false;
        } catch (err) {
            if (request !== state.importRequest) return;
            state.importPdf = null;
            $('libImportPreview').innerHTML = `<div class="library__error">${escapeHtml(err.message)}</div>`;
        }
    }

    async function saveImport() {
        if (!state.importDraft || $('libImportSave').disabled) return;
        if (!state.importPdf && $('libImportInput').value.trim() !== state.importValue) {
            invalidateImport();
            return;
        }
        const request = state.importRequest;
        const pdf = state.importPdf;
        const value = state.importValue;
        $('libImportSave').disabled = true;
        try {
            let newId;
            if (pdf) {
                const fd = new FormData();
                fd.append('file', pdf);
                fd.append('save', 'true');
                const r = await api('/library/import-pdf', { method: 'POST', body: fd });
                newId = r.id;
            } else {
                const r = await apiJson('/library/import', 'POST', { value, save: true });
                newId = r.id;
            }
            if (request !== state.importRequest) {
                await refreshAll();
                return;
            }
            state.selectedId = newId;
            closeImportModal();
            await refreshAll();
            renderDetail(newId);
        } catch (e) {
            alert(`Save failed: ${e.message}`);
            if (request === state.importRequest && state.importDraft) $('libImportSave').disabled = false;
        }
    }

    // ---- Collections ----
    function collectionDescendants(id) {
        // Returns a Set with id and all its descendant collection ids.
        const out = new Set([id]);
        let added = true;
        while (added) {
            added = false;
            state.collections.forEach(c => {
                if (c.parent_id != null && out.has(c.parent_id) && !out.has(c.id)) {
                    out.add(c.id);
                    added = true;
                }
            });
        }
        return out;
    }

    function openCollectionModal(col) {
        if (!state.collectionsReady || !state.projectsReady) {
            alert('Collections or projects are unavailable. Reload Library before editing collections.');
            return;
        }
        state.editingCollection = col || null;
        $('libColModalTitle').textContent = col ? 'Edit collection' : 'New collection';
        $('libColName').value = col ? (col.name || '') : '';

        // Parent selector — exclude self and descendants to avoid cycles.
        const forbidden = col ? collectionDescendants(col.id) : new Set();
        const parentSel = $('libColParent');
        parentSel.innerHTML = '<option value="">— Top level —</option>' +
            state.collections
                .filter(c => !forbidden.has(c.id))
                .map(c => `<option value="${c.id}">${escapeHtml(c.name)}</option>`).join('');
        parentSel.value = (col && col.parent_id != null) ? String(col.parent_id) : '';

        const sel = $('libColProject');
        sel.innerHTML = '<option value="">— Not linked to a project —</option>' +
            state.projects.map(p => `<option value="${p.id}">${escapeHtml(p.name)}</option>`).join('');
        if (col && col.project_id != null && !state.projects.some(p => p.id === col.project_id)) {
            sel.insertAdjacentHTML('beforeend', `<option value="${col.project_id}">${escapeHtml(col.project_name || `Project #${col.project_id}`)} (inactive)</option>`);
        }
        sel.value = (col && col.project_id != null) ? String(col.project_id) : '';
        $('libColModalDelete').style.display = col ? 'inline-block' : 'none';
        const archiveBtn = $('libColModalArchive');
        archiveBtn.style.display = col ? 'inline-block' : 'none';
        archiveBtn.textContent = (col && col.archived) ? 'Unarchive' : 'Archive';
        $('libColModal').style.display = 'flex';
        setTimeout(() => $('libColName').focus(), 0);
    }
    function closeCollectionModal() { $('libColModal').style.display = 'none'; }

    async function saveCollectionModal() {
        if (!state.collectionsReady || !state.projectsReady) {
            alert('Collections or projects are unavailable. Reload Library before saving.');
            return;
        }
        const name = $('libColName').value.trim();
        if (!name) { alert('Name is required'); return; }
        const projVal = $('libColProject').value;
        const project_id = projVal ? parseInt(projVal, 10) : null;
        const parentVal = $('libColParent').value;
        const parent_id = parentVal ? parseInt(parentVal, 10) : null;
        try {
            if (state.editingCollection) {
                await apiJson(`/library/collections/${state.editingCollection.id}`, 'PATCH',
                    { name, project_id, parent_id });
            } else {
                await apiJson('/library/collections', 'POST', { name, project_id, parent_id });
            }
            closeCollectionModal();
            await loadCollections();
        } catch (e) { alert(e.message); }
    }

    async function deleteCollectionFromModal() {
        if (!state.editingCollection) return;
        if (!confirm(`Delete collection "${state.editingCollection.name}"? Items are kept; only the collection link is removed.`)) return;
        try {
            await api(`/library/collections/${state.editingCollection.id}`, { method: 'DELETE' });
            closeCollectionModal();
            if (state.filters.collection_id === state.editingCollection.id) {
                state.filters.collection_id = null;
            }
            await loadCollections();
            await loadItems();
        } catch (e) { alert(e.message); }
    }

    async function toggleArchiveFromModal() {
        if (!state.editingCollection) return;
        const willArchive = !state.editingCollection.archived;
        try {
            await apiJson(`/library/collections/${state.editingCollection.id}`, 'PATCH', { archived: willArchive });
            closeCollectionModal();
            // If we archived the collection currently filtered on, clear the filter.
            if (willArchive && state.filters.collection_id === state.editingCollection.id) {
                state.filters.collection_id = null;
                await loadItems();
            }
            await loadCollections();
        } catch (e) { alert(e.message); }
    }

    // ---- Utils ----
    function typeLabel(t) {
        return { paper: 'Paper', book: 'Book', competition: 'Competition', website: 'Website' }[t] || t;
    }
    function dueBadge(it) {
        if (!it.due_date) return '';
        const today = new Date(); today.setHours(0, 0, 0, 0);
        const due = new Date(it.due_date + 'T00:00:00');
        const days = Math.round((due - today) / 86400000);
        let cls = 'far', label;
        if (days < 0) { cls = 'over'; label = `${-days}d ago`; }
        else if (days === 0) { cls = 'soon'; label = 'today'; }
        else if (days <= 7) { cls = 'soon'; label = `${days}d`; }
        else if (days <= 30) { cls = 'mid'; label = `${days}d`; }
        else { label = `${days}d`; }
        return `<span class="library__card-due library__card-due--${cls}" title="Due ${it.due_date}">⏳ ${label}</span>`;
    }
    function formatTime(iso) {
        if (!iso) return '';
        const d = new Date(iso);
        const diff = (Date.now() - d.getTime()) / 1000;
        if (diff < 60) return 'just now';
        if (diff < 3600) return `${Math.floor(diff / 60)}m ago`;
        if (diff < 86400) return `${Math.floor(diff / 3600)}h ago`;
        return d.toISOString().slice(0, 10);
    }

    // Exposed so other sections (e.g. Ask chat citations) can jump straight to
    // a library item. Switches to the Library tab, loads data if needed, and
    // opens the item's detail pane.
    window.openLibraryItem = async function (id) {
        if (id == null) return;
        const numId = Number(id);
        const tab = $('tab12');
        if (tab) tab.checked = true;
        state.selectedId = numId;
        if (!state.items.length) {
            try { await refreshAll(); } catch (_) { /* ignore */ }
        } else {
            renderList();
        }
        renderDetail(numId);
        const section = document.getElementById('library');
        if (section && section.scrollIntoView) {
            section.scrollIntoView({ behavior: 'smooth', block: 'start' });
        }
    };

    if (document.readyState === 'loading') {
        document.addEventListener('DOMContentLoaded', init);
    } else {
        init();
    }
})();

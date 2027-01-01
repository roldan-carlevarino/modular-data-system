/* =====================================================================
   intel-editor.js — CodeMirror 6 editor for Intel text areas.

   Upgrades these textareas in place, as soon as they appear in the DOM:
     textarea.block-editor          → Markdown + LaTeX (main block editor)
     textarea.postit-note-editor    → Markdown + LaTeX (compact)
     textarea.add-modal__textarea   → Markdown + LaTeX ("+ Add" modal)
     textarea.diagram-code          → Mermaid source

   The original <textarea> stays in the DOM (hidden) as a façade: its
   value / selectionStart / selectionEnd / setSelectionRange / focus are
   redirected to the editor, edits fire its `input` event, toggling its
   style.display shows/hides the editor, and Ctrl+Enter / Ctrl+S / Esc are
   forwarded to it. So the rest of Intel keeps working with `textarea.*`.

   Autocomplete: \latex commands (with tab-stop snippets), "/" templates,
   and [[concept]] links. If the bundle fails to load, the plain textarea
   simply stays. Opt out with localStorage['intel.editor'] = 'plain'.
   ===================================================================== */
(function () {
  'use strict';

  // Bump BUNDLE_VERSION whenever vendor/codemirror/build.sh regenerates the bundle,
  // so browsers don't pair this file with a stale cached bundle.
  const BUNDLE_VERSION = '3';
  const BUNDLE_SRC = `vendor/codemirror/codemirror.bundle.js?v=${BUNDLE_VERSION}`;
  const TARGETS = [
    { selector: 'textarea.block-editor', mode: 'markdown' },
    { selector: 'textarea.postit-note-editor', mode: 'markdown', variant: 'postit' },
    { selector: 'textarea.add-modal__textarea', mode: 'markdown', variant: 'modal' },
    { selector: 'textarea.diagram-code', mode: 'mermaid', variant: 'code' },
  ];
  const TARGET_SELECTOR = TARGETS.map(t => t.selector).join(',');
  const FORWARDED_KEYS = (e) =>
    ((e.ctrlKey || e.metaKey) && (e.key === 'Enter' || e.key === 's' || e.key === 'S')) ||
    e.key === 'Escape';

  const nativeValue = Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, 'value');
  const views = new Set();
  let cmPromise = null;

  function disabled() {
    try { return localStorage.getItem('intel.editor') === 'plain'; } catch { return false; }
  }

  function ensureCM() {
    if (window.IntelCM) return Promise.resolve(window.IntelCM);
    if (!cmPromise) {
      cmPromise = loadScript(BUNDLE_SRC)
        .then(() => window.IntelCM)
        .catch((err) => {
          cmPromise = null;
          console.warn('[intel-editor] CodeMirror failed to load, keeping plain textareas', err);
          throw err;
        });
    }
    return cmPromise;
  }

  // ───────────────────────────── Completion data ─────────────────────────────

  // [label, snippet (CodeMirror template: ${name} = tab stop) or null, detail]
  const LATEX = [
    // Structures
    ['\\frac', '\\frac{${num}}{${den}}', 'fraction'],
    ['\\dfrac', '\\dfrac{${num}}{${den}}', 'display fraction'],
    ['\\sqrt', '\\sqrt{${x}}', 'square root'],
    ['\\sqrt[n]', '\\sqrt[${n}]{${x}}', 'n-th root'],
    ['\\sum', '\\sum_{${i=1}}^{${n}} ${}', 'sum'],
    ['\\prod', '\\prod_{${i=1}}^{${n}} ${}', 'product'],
    ['\\int', '\\int_{${a}}^{${b}} ${f(x)} \\, dx', 'integral'],
    ['\\iint', '\\iint_{${D}} ${} \\, dA', 'double integral'],
    ['\\oint', '\\oint_{${C}} ${}', 'contour integral'],
    ['\\lim', '\\lim_{${x \\to \\infty}} ${}', 'limit'],
    ['\\binom', '\\binom{${n}}{${k}}', 'binomial'],
    ['\\left(', '\\left( ${} \\right)', 'auto-size ( )'],
    ['\\left[', '\\left[ ${} \\right]', 'auto-size [ ]'],
    ['\\left\\{', '\\left\\\\{ ${} \\right\\\\}', 'auto-size { }'], // \\{ = literal \{ in a CM snippet
    ['\\left|', '\\left| ${} \\right|', 'auto-size | |'],
    ['\\langle', '\\langle ${} \\rangle', '⟨ ⟩'],
    ['\\lfloor', '\\lfloor ${} \\rfloor', 'floor'],
    ['\\lceil', '\\lceil ${} \\rceil', 'ceiling'],
    ['\\text', '\\text{${}}', 'text'],
    ['\\operatorname', '\\operatorname{${name}}', 'operator'],
    ['\\underbrace', '\\underbrace{${}}_{${label}}', 'underbrace'],
    ['\\overbrace', '\\overbrace{${}}^{${label}}', 'overbrace'],
    ['\\overline', '\\overline{${}}', 'overline'],
    ['\\boxed', '\\boxed{${}}', 'box'],
    ['\\stackrel', '\\stackrel{${top}}{${}}', 'stack'],
    // Accents and fonts
    ['\\hat', '\\hat{${}}', 'x̂'], ['\\bar', '\\bar{${}}', 'x̄'], ['\\vec', '\\vec{${}}', 'vector'],
    ['\\tilde', '\\tilde{${}}', 'x̃'], ['\\dot', '\\dot{${}}', 'ẋ'], ['\\ddot', '\\ddot{${}}', 'ẍ'],
    ['\\mathbb', '\\mathbb{${R}}', 'ℝ ℕ ℤ'], ['\\mathcal', '\\mathcal{${}}', 'calligraphic'],
    ['\\mathbf', '\\mathbf{${}}', 'bold'], ['\\boldsymbol', '\\boldsymbol{${}}', 'bold symbol'],
    ['\\mathrm', '\\mathrm{${}}', 'roman'], ['\\mathit', '\\mathit{${}}', 'italic'],
    ['\\mathfrak', '\\mathfrak{${}}', 'fraktur'],
    // Environments
    ['\\begin{aligned}', '\\begin{aligned}\n  ${} &= ${} \\\\\n  &= ${}\n\\end{aligned}', 'aligned equations'],
    ['\\begin{align}', '\\begin{align}\n  ${} &= ${} \\\\\n  &= ${}\n\\end{align}', 'align'],
    ['\\begin{cases}', '\\begin{cases}\n  ${} & \\text{if } ${} \\\\\n  ${} & \\text{otherwise}\n\\end{cases}', 'piecewise'],
    ['\\begin{pmatrix}', '\\begin{pmatrix}\n  ${a} & ${b} \\\\\n  ${c} & ${d}\n\\end{pmatrix}', '( matrix )'],
    ['\\begin{bmatrix}', '\\begin{bmatrix}\n  ${a} & ${b} \\\\\n  ${c} & ${d}\n\\end{bmatrix}', '[ matrix ]'],
    ['\\begin{vmatrix}', '\\begin{vmatrix}\n  ${a} & ${b} \\\\\n  ${c} & ${d}\n\\end{vmatrix}', 'determinant'],
    ['\\begin{matrix}', '\\begin{matrix}\n  ${a} & ${b} \\\\\n  ${c} & ${d}\n\\end{matrix}', 'matrix'],
    ['\\begin{array}', '\\begin{array}{${cc}}\n  ${} & ${} \\\\\n  ${} & ${}\n\\end{array}', 'array'],
    ['\\begin{gather}', '\\begin{gather}\n  ${} \\\\\n  ${}\n\\end{gather}', 'gather'],
    // Greek
    ...['alpha', 'beta', 'gamma', 'delta', 'epsilon', 'varepsilon', 'zeta', 'eta', 'theta', 'vartheta',
      'iota', 'kappa', 'lambda', 'mu', 'nu', 'xi', 'pi', 'rho', 'sigma', 'tau', 'upsilon', 'phi',
      'varphi', 'chi', 'psi', 'omega', 'Gamma', 'Delta', 'Theta', 'Lambda', 'Xi', 'Pi', 'Sigma',
      'Upsilon', 'Phi', 'Psi', 'Omega'].map(g => ['\\' + g, null, 'greek']),
    // Operators, relations, arrows, misc symbols
    ...[
      ['cdot', '·'], ['times', '×'], ['div', '÷'], ['pm', '±'], ['mp', '∓'], ['ast', '∗'], ['circ', '∘'],
      ['leq', '≤'], ['geq', '≥'], ['neq', '≠'], ['approx', '≈'], ['equiv', '≡'], ['sim', '∼'],
      ['simeq', '≃'], ['cong', '≅'], ['propto', '∝'], ['ll', '≪'], ['gg', '≫'],
      ['in', '∈'], ['notin', '∉'], ['ni', '∋'], ['subset', '⊂'], ['subseteq', '⊆'], ['supset', '⊃'],
      ['supseteq', '⊇'], ['cup', '∪'], ['cap', '∩'], ['setminus', '∖'], ['emptyset', '∅'],
      ['varnothing', '∅'], ['forall', '∀'], ['exists', '∃'], ['nexists', '∄'], ['neg', '¬'],
      ['land', '∧'], ['lor', '∨'], ['implies', '⟹'], ['iff', '⟺'],
      ['to', '→'], ['gets', '←'], ['mapsto', '↦'], ['rightarrow', '→'], ['leftarrow', '←'],
      ['Rightarrow', '⇒'], ['Leftarrow', '⇐'], ['Leftrightarrow', '⇔'], ['leftrightarrow', '↔'],
      ['uparrow', '↑'], ['downarrow', '↓'], ['longrightarrow', '⟶'],
      ['infty', '∞'], ['partial', '∂'], ['nabla', '∇'], ['hbar', 'ℏ'], ['ell', 'ℓ'], ['Re', 'ℜ'],
      ['Im', 'ℑ'], ['aleph', 'ℵ'], ['top', '⊤'], ['bot', '⊥'], ['perp', '⊥'], ['parallel', '∥'],
      ['angle', '∠'], ['degree', '°'], ['prime', '′'], ['ldots', '…'], ['cdots', '⋯'],
      ['vdots', '⋮'], ['ddots', '⋱'], ['quad', 'space'], ['qquad', 'wide space'], ['oplus', '⊕'],
      ['otimes', '⊗'], ['star', '⋆'], ['dagger', '†'], ['|', '‖'],
    ].map(([n, d]) => ['\\' + n, null, d]),
    // Named functions
    ...['log', 'ln', 'exp', 'sin', 'cos', 'tan', 'sec', 'csc', 'cot', 'arcsin', 'arccos', 'arctan',
      'sinh', 'cosh', 'tanh', 'max', 'min', 'sup', 'inf', 'arg', 'det', 'dim', 'ker', 'deg', 'gcd',
      'Pr', 'limsup', 'liminf'].map(f => ['\\' + f, null, 'function']),
    ['\\arg\\max', '\\arg\\max_{${x}} ${}', 'argmax'],
    ['\\arg\\min', '\\arg\\min_{${x}} ${}', 'argmin'],
    ['\\mathbb{E}', '\\mathbb{E}\\left[ ${} \\right]', 'expectation'],
    ['\\operatorname{Var}', '\\operatorname{Var}\\left( ${} \\right)', 'variance'],
    ['\\operatorname{Cov}', '\\operatorname{Cov}\\left( ${}, ${} \\right)', 'covariance'],
    ['\\mid', null, 'such that |'],
    ['\\,', null, 'thin space'],
  ];

  const CHART_TEMPLATE = [
    '```chart',
    '{',
    '  "data": [',
    '    { "x": [0, 1, 2, 3], "y": [0, 1, 4, 9], "name": "Series", "type": "scatter", "mode": "lines" }',
    '  ],',
    '  "layout": { "title": "Title", "xaxis": { "title": "x" }, "yaxis": { "title": "y" } }',
    '}',
    '```',
  ].join('\n');

  // [label, detail, snippet|null, plainText|fn]
  function slashItems() {
    const mermaid = (typeof DIAGRAM_TEMPLATES !== 'undefined' && DIAGRAM_TEMPLATES.flowchart) ||
      'graph TD\n    A[Start] --> B[End]';
    const excel = (typeof wrapExcelData === 'function' && typeof DEFAULT_EXCEL_DATA !== 'undefined')
      ? wrapExcelData(DEFAULT_EXCEL_DATA) : '```excel\n{}\n```';
    return [
      ['/h1', 'Heading 1 (block title)', '# ${Title}', null],
      ['/h2', 'Heading 2', '## ${Heading}', null],
      ['/h3', 'Heading 3', '### ${Heading}', null],
      ['/math', 'Display math block', '$$\n${}\n$$', null],
      ['/align', 'Aligned equations', '$$\n\\begin{aligned}\n  ${} &= ${} \\\\\n  &= ${}\n\\end{aligned}\n$$', null],
      ['/matrix', 'Matrix', '$$\n\\begin{pmatrix}\n  ${a} & ${b} \\\\\n  ${c} & ${d}\n\\end{pmatrix}\n$$', null],
      ['/cases', 'Piecewise function', '$$\n${f(x)} = \\begin{cases}\n  ${} & \\text{if } ${} \\\\\n  ${} & \\text{otherwise}\n\\end{cases}\n$$', null],
      ['/table', 'Markdown table', '| ${Column} | ${Column} |\n| --- | --- |\n| ${} | ${} |', null],
      ['/code', 'Code block', '```${python}\n${}\n```', null],
      ['/quote', 'Quote', '> ${}', null],
      ['/list', 'Bullet list', '- ${}\n- ${}', null],
      ['/todo', 'Checklist', '- [ ] ${}\n- [ ] ${}', null],
      ['/link', 'Link', '[${text}](${https://})', null],
      ['/concept', 'Link to a concept', '[[${}]]', null],
      ['/cloze', 'Review cloze (hidden on the card)', '{{c${1:1}::${2:text}}}', null],
      ['/card', 'Review question / answer card', ':::card\n${Question}\n---\n${Answer}\n:::', null],
      ['/mermaid', 'Mermaid diagram', null, '```mermaid\n' + mermaid.trim() + '\n```\n'],
      ['/chart', 'Plotly chart', null, CHART_TEMPLATE + '\n'],
      ['/excel', 'Excel sheet (formulas)', null, excel + '\n'],
    ];
  }

  const MERMAID_WORDS = [
    'graph TD', 'graph LR', 'flowchart TD', 'flowchart LR', 'sequenceDiagram', 'classDiagram',
    'stateDiagram-v2', 'erDiagram', 'gantt', 'pie', 'mindmap', 'timeline', 'subgraph', 'end',
    'participant', 'actor', 'Note right of', 'Note left of', 'loop', 'alt', 'else', 'opt',
    'activate', 'deactivate', 'classDef', 'class', 'style', 'linkStyle', 'click', 'direction TB',
    'direction LR', 'title', 'section', 'dateFormat YYYY-MM-DD',
  ];

  // ───────────────────────────── Completion sources ──────────────────────────

  function latexSource(CM) {
    const options = LATEX.map(([label, snippet, detail]) => snippet
      ? trackedSnippet(CM, snippet, { label, detail, type: 'function', boost: label.startsWith('\\begin') ? -1 : 0 })
      : { label, detail, type: 'constant' });
    // Chained commands count as one word: \left\{, \arg\max, \mathbb{E}, \begin{cases}
    const WORD = /(?:\\[a-zA-Z]+)*\\[a-zA-Z]*[{([|]?[a-zA-Z*]*$|(?:\\[a-zA-Z]+)+\\[{|]$/;
    return (ctx) => {
      const word = ctx.matchBefore(WORD);
      if (!word || !word.text.startsWith('\\') || (word.from === word.to && !ctx.explicit)) return null;
      return { from: word.from, options, validFor: /^(?:\\[a-zA-Z]+)*\\?[a-zA-Z{([|*]*$/ };
    };
  }

  function slashSource(CM) {
    return (ctx) => {
      const m = ctx.matchBefore(/(?:^|\s)\/[a-z0-9]*$/);
      if (!m) return null;
      const from = m.from + m.text.indexOf('/');
      const options = slashItems().map(([label, detail, snippet, text]) => {
        if (snippet) return trackedSnippet(CM, snippet, { label, detail, type: 'keyword' });
        return {
          label, detail, type: 'keyword',
          apply: (view, _c, f, t) => view.dispatch({
            changes: { from: f, to: t, insert: text },
            selection: { anchor: f + text.length },
          }),
        };
      });
      return { from, options, validFor: /^\/[a-z0-9]*$/ };
    };
  }

  function conceptSource() {
    return (ctx) => {
      const m = ctx.matchBefore(/\[\[[^\]\n|]*$/);
      if (!m) return null;
      const concepts = (typeof cachedConcepts !== 'undefined' && Array.isArray(cachedConcepts)) ? cachedConcepts : [];
      if (!concepts.length) return null;
      // Substring match (not prefix): "[[alg" should find "Linear Algebra"
      const query = m.text.slice(2).trim().toLowerCase();
      const options = concepts.filter(c => String(c.name).toLowerCase().includes(query)).map(c => ({
        label: c.name,
        type: 'class',
        detail: 'concept',
        apply: (view, _c, from, to) => {
          const after = view.state.sliceDoc(to, to + 2);
          const end = after === ']]' ? to + 2 : to;
          const insert = c.name + ']]';
          view.dispatch({ changes: { from, to: end, insert }, selection: { anchor: from + insert.length } });
        },
      }));
      return { from: m.from + 2, options, filter: false };
    };
  }

  function mermaidSource() {
    const options = MERMAID_WORDS.map(w => ({ label: w, type: 'keyword' }));
    return (ctx) => {
      const word = ctx.matchBefore(/[A-Za-z][\w-]*$/);
      if (!word || (word.from === word.to && !ctx.explicit)) return null;
      return { from: word.from, options, validFor: /^[\w-]*$/ };
    };
  }

  // ───────────────────────────── Math highlighting ───────────────────────────

  const MATH_RE = /\$\$[\s\S]+?\$\$|(?<!\\)\\\[[\s\S]+?\\\]|(?<!\\)\\\([\s\S]+?\\\)|\\begin\{([a-zA-Z*]+)\}[\s\S]*?\\end\{\1\}|\$[^$\n]+?\$/g;
  const CODE_RE = /```[\s\S]*?(?:```|$)|`[^`\n]+`/g;
  const CMD_RE = /\\(?:[a-zA-Z]+|.)/g;

  function mathHighlighter(CM) {
    // No spellcheck squiggles under LaTeX commands
    const mathMark = CM.Decoration.mark({ class: 'cm-math', attributes: { spellcheck: 'false' } });
    const cmdMark = CM.Decoration.mark({ class: 'cm-math-cmd' });
    const delimMark = CM.Decoration.mark({ class: 'cm-math-delim' });

    function build(state) {
      const text = state.doc.toString();
      const code = [];
      for (const m of text.matchAll(CODE_RE)) code.push([m.index, m.index + m[0].length]);
      const inCode = (pos) => code.some(([a, b]) => pos >= a && pos < b);

      const decos = [];
      for (const m of text.matchAll(MATH_RE)) {
        const from = m.index;
        const to = from + m[0].length;
        if (inCode(from)) continue;
        decos.push(mathMark.range(from, to));
        const open = m[0].startsWith('$$') ? 2 : m[0].startsWith('$') ? 1 : m[0].startsWith('\\begin') ? 0 : 2;
        if (open) {
          decos.push(delimMark.range(from, from + open));
          decos.push(delimMark.range(to - open, to));
        }
        for (const c of m[0].matchAll(CMD_RE)) {
          const s = from + c.index;
          if (s >= from + open && s + c[0].length <= to - open) decos.push(cmdMark.range(s, s + c[0].length));
        }
      }
      return CM.Decoration.set(decos, true);
    }

    return CM.ViewPlugin.fromClass(class {
      constructor(view) { this.decorations = build(view.state); }
      update(u) { if (u.docChanged) this.decorations = build(u.state); }
    }, { decorations: (v) => v.decorations });
  }

  // `$` pairing tuned for math: wraps selections, `$|$` + `$` → `$$|$$`,
  // steps over a closing `$`, and Backspace on `$|$` removes both.
  function dollarHandling(CM) {
    const input = CM.EditorView.inputHandler.of((view, from, to, text) => {
      if (text !== '$' || view.state.readOnly) return false;
      const { state } = view;
      const sel = state.selection.main;
      const before = state.sliceDoc(from - 1, from);
      const after = state.sliceDoc(to, to + 1);
      if (!sel.empty) {
        view.dispatch({
          changes: [{ from: sel.from, insert: '$' }, { from: sel.to, insert: '$' }],
          selection: { anchor: sel.from + 1, head: sel.to + 1 },
        });
        return true;
      }
      if (before === '$' && after === '$' && state.sliceDoc(from - 2, from - 1) !== '$') {
        view.dispatch({ changes: { from, to, insert: '$$' }, selection: { anchor: from + 1 } });
        return true;
      }
      if (after === '$') {
        view.dispatch({ selection: { anchor: to + 1 } });
        return true;
      }
      if (/[\w\\]/.test(before)) return false;
      view.dispatch({ changes: { from, to, insert: '$$' }, selection: { anchor: from + 1 } });
      return true;
    });
    const backspace = CM.keymap.of([{
      key: 'Backspace',
      run: (view) => {
        const sel = view.state.selection.main;
        if (!sel.empty) return false;
        if (view.state.sliceDoc(sel.from - 1, sel.from + 1) !== '$$') return false;
        view.dispatch({ changes: { from: sel.from - 1, to: sel.from + 1 }, selection: { anchor: sel.from - 1 } });
        return true;
      },
    }]);
    return [CM.Prec.high(input), CM.Prec.high(backspace)];
  }

  // Snippet navigation with Enter (e.g. \frac{num}{den}): Enter jumps to the next
  // placeholder and, after the last one, out of the template. CodeMirror ends a
  // snippet on its last field, never starts one for single-field templates
  // (\sqrt{x}) and drops the outer snippet when one is nested inside another, so
  // inserted templates are tracked here as a stack of ranges; inside one, Enter
  // moves to the next {…} group (selecting its placeholder) or past the template.
  // Tab keeps CodeMirror's behaviour; Shift+Enter inserts a newline.
  let snippetTracker = null;

  function getSnippetTracker(CM) {
    if (snippetTracker || !CM.StateField) return snippetTracker;
    const push = CM.StateEffect.define();
    const drop = CM.StateEffect.define(); // drop ranges from this index (inclusive)
    const field = CM.StateField.define({
      create: () => [],
      update(stack, tr) {
        if (tr.docChanged) {
          stack = stack.map(r => ({ from: tr.changes.mapPos(r.from, -1), to: tr.changes.mapPos(r.to, 1) }));
        }
        for (const e of tr.effects) {
          if (e.is(push)) stack = [...stack, e.value];
          if (e.is(drop)) stack = stack.slice(0, e.value);
        }
        const head = tr.state.selection.main.head;
        return stack.filter(r => head >= r.from && head <= r.to);
      },
    });
    snippetTracker = { push, drop, field };
    return snippetTracker;
  }

  // Wrap a snippet completion so the inserted template's range is remembered
  function trackedSnippet(CM, template, opts) {
    const completion = CM.snippetCompletion(template, opts);
    const tracker = getSnippetTracker(CM);
    // Multi-line templates (code, lists, align…) keep Enter = newline after their last field
    if (!tracker || template.includes('\n')) return completion;
    const apply = completion.apply;
    completion.apply = (view, c, from, to) => {
      const before = view.state.doc.length;
      apply(view, c, from, to);
      const end = from + (view.state.doc.length - before) + (to - from);
      view.dispatch({ effects: tracker.push.of({ from, to: end }) });
    };
    return completion;
  }

  // From `pos` inside a {…} group, find the next sibling group ("}{", "}^{",
  // "}_{") before `limit`: returns its inner range, or null if there is none.
  function nextBraceGroup(text, pos, limit) {
    let depth = 0;
    let close = -1;
    for (let i = pos; i < limit; i++) {
      const ch = text[i];
      if (ch === '\\') { i++; continue; }
      if (ch === '{') depth++;
      else if (ch === '}') { if (depth === 0) { close = i; break; } depth--; }
    }
    if (close < 0) return null;
    let j = close + 1;
    if (text[j] === '^' || text[j] === '_') j++;
    if (text[j] !== '{') return null;
    depth = 0;
    for (let k = j + 1; k < limit; k++) {
      const ch = text[k];
      if (ch === '\\') { k++; continue; }
      if (ch === '{') depth++;
      else if (ch === '}') { if (depth === 0) return { from: j + 1, to: k }; depth--; }
    }
    return null;
  }

  function snippetEnter(CM) {
    const tracker = getSnippetTracker(CM);
    if (!tracker || !CM.hasNextSnippetField || !CM.clearSnippet) return []; // older bundle
    const run = (view) => {
      const { state } = view;
      if (CM.completionStatus(state) === 'active') return false; // Enter accepts the completion
      if (CM.hasNextSnippetField(state)) return CM.nextSnippetField(view);
      const stack = state.field(tracker.field, false) || [];
      const head = state.selection.main.to;
      // innermost tracked template that still has content after the cursor
      let idx = stack.length - 1;
      while (idx >= 0 && head >= stack[idx].to) idx--;
      if (idx < 0) return false;
      CM.clearSnippet(view);
      const text = state.doc.toString();
      let pos = head;
      // Leaving a nested template that closes its parent's group (\frac{\frac{1}{2}|}{…})
      // continues straight to the parent's next group.
      for (; idx >= 0; idx--) {
        const range = stack[idx];
        const group = nextBraceGroup(text, pos, range.to);
        if (group) {
          view.dispatch({ selection: { anchor: group.from, head: group.to }, effects: tracker.drop.of(idx + 1), scrollIntoView: true });
          return true;
        }
        pos = range.to;
        if (idx === 0 || text[pos] !== '}') break;
      }
      view.dispatch({ selection: { anchor: pos }, effects: tracker.drop.of(Math.max(idx, 0)), scrollIntoView: true });
      return true;
    };
    return [tracker.field, CM.Prec.highest(CM.keymap.of([{ key: 'Enter', run }]))];
  }

  // ───────────────────────────── Editor setup ────────────────────────────────

  function codeLanguages(CM) {
    return (info) => {
      const lang = (info || '').trim().toLowerCase();
      if (['js', 'javascript', 'ts', 'typescript'].includes(lang)) return CM.javascript({ typescript: lang.startsWith('t') }).language;
      if (['py', 'python'].includes(lang)) return CM.python().language;
      if (['json', 'chart', 'excel'].includes(lang)) return CM.json().language;
      return null;
    };
  }

  function buildExtensions(CM, textarea, target, editableCompartment) {
    const isMarkdown = target.mode === 'markdown';
    // Ctrl/Cmd+Enter is left to the host (preview toggle / modal submit), not "insert blank line"
    const baseKeys = CM.defaultKeymap.filter(b => b.key !== 'Mod-Enter');

    const sources = isMarkdown
      ? [latexSource(CM), slashSource(CM), conceptSource()]
      : [mermaidSource()];

    const ext = [
      CM.history(),
      CM.drawSelection(),
      CM.dropCursor(),
      CM.indentOnInput(),
      CM.bracketMatching(),
      CM.closeBrackets(),
      CM.highlightSelectionMatches(),
      CM.search({ top: true }),
      CM.EditorView.lineWrapping,
      CM.syntaxHighlighting(CM.classHighlighter),
      // classHighlighter has no class for inline code / blockquotes
      CM.syntaxHighlighting(CM.HighlightStyle.define([
        { tag: CM.tags.monospace, class: 'tok-monospace' },
        { tag: CM.tags.quote, class: 'tok-quote' },
      ])),
      // Prefix matching for \commands and /templates (fuzzy matching surfaced e.g. \begin{…} for \int)
      CM.autocompletion({ override: sources, filterStrict: true, activateOnTyping: true, icons: false, maxRenderedOptions: 60 }),
      CM.keymap.of([
        ...CM.closeBracketsKeymap, ...CM.completionKeymap, ...CM.searchKeymap,
        ...CM.historyKeymap, CM.indentWithTab, ...baseKeys,
      ]),
      editableCompartment.of(editableState(CM, textarea)),
      CM.EditorView.contentAttributes.of({ spellcheck: isMarkdown ? 'true' : 'false', 'aria-label': textarea.getAttribute('aria-label') || 'Editor' }),
      CM.EditorView.updateListener.of((u) => {
        if (u.docChanged && !u.transactions.some(tr => tr.annotation(External))) {
          textarea.dispatchEvent(new Event('input', { bubbles: true }));
        }
      }),
      CM.EditorView.domEventHandlers({
        keydown: (e, view) => {
          if (!FORWARDED_KEYS(e)) return false;
          // Escape closes the completion popup first; only forward it otherwise
          if (e.key === 'Escape' && CM.completionStatus(view.state)) return false;
          const fwd = new KeyboardEvent('keydown', {
            key: e.key, code: e.code, ctrlKey: e.ctrlKey, metaKey: e.metaKey,
            shiftKey: e.shiftKey, altKey: e.altKey, bubbles: true, cancelable: true,
          });
          textarea.dispatchEvent(fwd);
          if (fwd.defaultPrevented) {
            e.preventDefault();
            e.stopPropagation();
            return true;
          }
          return false;
        },
      }),
    ];
    if (isMarkdown) {
      ext.push(CM.markdown({ base: CM.markdownLanguage, codeLanguages: codeLanguages(CM) }));
      ext.push(mathHighlighter(CM));
      ext.push(dollarHandling(CM));
      ext.push(snippetEnter(CM));
    }
    if (textarea.placeholder) ext.push(CM.placeholder(textarea.placeholder));
    return ext;
  }

  function editableState(CM, textarea) {
    return [CM.EditorView.editable.of(!textarea.disabled), CM.EditorState.readOnly.of(textarea.disabled || textarea.readOnly)];
  }

  let External = null; // annotation marking programmatic `textarea.value = …` writes

  function attach(textarea, target) {
    const CM = window.IntelCM;
    if (!CM || textarea._cmView || !textarea.isConnected) return;
    if (!External) External = CM.Annotation ? CM.Annotation.define() : null;

    const doc = nativeValue.get.call(textarea);
    const hadFocus = document.activeElement === textarea;
    const anchor = Math.min(textarea.selectionStart ?? doc.length, doc.length);
    const head = Math.min(textarea.selectionEnd ?? doc.length, doc.length);

    const wrapper = document.createElement('div');
    wrapper.className = `intel-cm intel-cm--${target.variant || 'block'}`;
    wrapper._cmSource = textarea;
    if (textarea.style.display === 'none') wrapper.style.display = 'none';
    textarea.insertAdjacentElement('afterend', wrapper);

    const editable = new CM.Compartment();
    const view = new CM.EditorView({
      parent: wrapper,
      state: CM.EditorState.create({
        doc,
        selection: { anchor, head },
        extensions: buildExtensions(CM, textarea, target, editable),
      }),
    });
    view._cmSource = textarea;
    textarea._cmView = view;
    textarea.classList.add('intel-cm-source');
    views.add(view);

    const setSelection = (from, to) => {
      const len = view.state.doc.length;
      const a = Math.max(0, Math.min(from, len));
      const b = Math.max(0, Math.min(to ?? a, len));
      view.dispatch({ selection: { anchor: a, head: b }, scrollIntoView: true });
    };

    Object.defineProperties(textarea, {
      value: {
        configurable: true,
        get: () => view.state.doc.toString(),
        set: (v) => {
          const next = v == null ? '' : String(v);
          const cur = view.state.doc.toString();
          if (next === cur) return;
          view.dispatch({ changes: { from: 0, to: cur.length, insert: next }, annotations: External ? External.of(true) : [] });
        },
      },
      selectionStart: {
        configurable: true,
        get: () => view.state.selection.main.from,
        set: (n) => setSelection(n, Math.max(n, view.state.selection.main.to)),
      },
      selectionEnd: {
        configurable: true,
        get: () => view.state.selection.main.to,
        set: (n) => setSelection(Math.min(view.state.selection.main.from, n), n),
      },
      setSelectionRange: { configurable: true, value: (a, b) => setSelection(a, b) },
      focus: { configurable: true, value: () => view.focus() },
      blur: { configurable: true, value: () => view.contentDOM.blur() },
      scrollHeight: { configurable: true, get: () => wrapper.scrollHeight },
    });

    // Mirror visibility (style.display) and disabled/readonly from the façade textarea
    const mo = new MutationObserver(() => {
      wrapper.style.display = textarea.style.display === 'none' ? 'none' : '';
      view.dispatch({ effects: editable.reconfigure(editableState(CM, textarea)) });
    });
    mo.observe(textarea, { attributes: true, attributeFilter: ['style', 'disabled', 'readonly'] });
    view._cmObserver = mo;

    if (hadFocus) view.focus();
  }

  function destroyDetached() {
    for (const view of views) {
      if (view.dom.isConnected) continue;
      try { view._cmObserver && view._cmObserver.disconnect(); view.destroy(); } catch (_) { /* noop */ }
      views.delete(view);
    }
  }

  function upgrade(textarea) {
    if (disabled() || textarea._cmView || textarea.dataset.cmPending) return;
    const target = TARGETS.find(t => textarea.matches(t.selector));
    if (!target) return;
    textarea.dataset.cmPending = '1';
    ensureCM()
      .then(() => attach(textarea, target))
      .catch(() => {})
      .finally(() => { delete textarea.dataset.cmPending; });
  }

  function scan(root) {
    if (root.matches && root.matches(TARGET_SELECTOR)) upgrade(root);
    if (root.querySelectorAll) root.querySelectorAll(TARGET_SELECTOR).forEach(upgrade);
  }

  function init() {
    if (disabled()) {
      console.info('[intel-editor] disabled (localStorage intel.editor = "plain")');
      return;
    }
    scan(document);
    new MutationObserver((mutations) => {
      let removed = false;
      for (const m of mutations) {
        for (const node of m.addedNodes) if (node.nodeType === 1) scan(node);
        if (m.removedNodes.length) removed = true;
      }
      if (removed && views.size) destroyDetached();
    }).observe(document.body, { childList: true, subtree: true });
  }

  window.IntelEditor = { upgrade, ensureCM };

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', init);
  } else {
    init();
  }
})();

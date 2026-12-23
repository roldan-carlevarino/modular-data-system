// Re-exports the CodeMirror 6 APIs used by intel/intel-editor.js as one global (IntelCM).
// Rebuild with ./build.sh after changing versions in package.json.
export { EditorState, EditorSelection, Compartment, Prec, RangeSetBuilder, Annotation, StateField, StateEffect } from "@codemirror/state";
export {
  EditorView, keymap, placeholder, drawSelection, highlightActiveLine, dropCursor,
  rectangularSelection, crosshairCursor, ViewPlugin, Decoration, MatchDecorator,
} from "@codemirror/view";
export { defaultKeymap, history, historyKeymap, indentWithTab } from "@codemirror/commands";
export {
  syntaxHighlighting, HighlightStyle, indentOnInput, bracketMatching, LanguageDescription,
} from "@codemirror/language";
export {
  autocompletion, completionKeymap, closeBrackets, closeBracketsKeymap,
  snippetCompletion, completionStatus, startCompletion, acceptCompletion,
  hasNextSnippetField, hasPrevSnippetField, nextSnippetField, clearSnippet,
} from "@codemirror/autocomplete";
export { search, searchKeymap, highlightSelectionMatches } from "@codemirror/search";
export { markdown, markdownLanguage } from "@codemirror/lang-markdown";
export { javascript } from "@codemirror/lang-javascript";
export { python } from "@codemirror/lang-python";
export { json } from "@codemirror/lang-json";
export { tags, classHighlighter } from "@lezer/highlight";

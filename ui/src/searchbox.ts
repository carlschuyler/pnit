// The search box (Stories, Clusters): one editable line of terms (searchquery.ts). A typed term
// turns into a pill once it's recognised (a space after it, Enter, or leaving the box); words
// stay text. Each pill is one uneditable piece of the line, so the caret, Backspace, Delete and
// selection treat it as a single character; copy, cut and paste carry it as its term's text.
import { el } from "./common.js";
import { parseTerm, parseTerms, termText, tokens } from "./searchquery.js";
import type { Term } from "./searchquery.js";

const box = () => document.getElementById("search");
const isBox = (b: HTMLElement | null): b is HTMLElement => Boolean(b && b.isContentEditable);
const pillsIn = (root: ParentNode) => [...root.querySelectorAll<HTMLElement>("span.pill")];
export const hasBox = () => isBox(box());

// The Search Language feature: typed terms (lang:fr, mood:Normal) become pills, with suggestions.
// Off: what's typed is words (and #labels); pills come from the panel and the URL only, and a
// pasted entity: or like: token still becomes its pill.
// Off, the box shows only words, #labels and the entity, as it did before: the clause terms (the
// mood and the rest, set from the panel or the URL) are kept here instead, ahead of the box's own.
let language = false;
let held: Term[] = [];
const shows = (t: Term) => language || (t.type !== "clause" && t.type !== "or");
export const searchLanguage = () => language;
export function setSearchLanguage(on: boolean) {
  if (on === language) return;
  const terms = boxTerms();
  language = on;
  setBoxTerms(terms, false);
}
const parseText = (text: string): Term[] => (language ? parseTerms(text)
  : tokens(text).map((t): Term => { const term = parseTerm(t.token); return term.type === "tag" || term.type === "entity" || term.type === "like" ? term : { type: "word", text: term.type === "word" ? term.text : t.token }; }));

// How a pill reads ("lang: French"), set by the page (it knows the moods' and languages' names).
let describe: (t: Term) => { text: string; title?: string; error?: boolean } = (t) => ({ text: termText(t) });
export function describePills(f: typeof describe) { describe = f; refreshPills(); }

// Completions for a term being typed (`label:te`): the values of a kind, set by the page.
let completions: (kind: string) => { value: string; text: string }[] = () => [];
export function completeWith(f: typeof completions) { completions = f; }

// The list under the caret: the values fitting what's typed after `kind:` (after its last |).
const menu = el("div", { className: "complete", hidden: true, role: "listbox" });
let choices: { value: string; text: string }[] = [], chosen = 0, typed: { node: Text; start: number; end: number } | null = null;
const KIND_OF: Record<string, string> = { label: "label", lang: "language", language: "language", source: "source", mood: "mood" };
function complete() {
  const b = box(), sel = getSelection();
  typed = null;
  if (language && isBox(b) && sel && sel.isCollapsed && sel.anchorNode?.nodeType === Node.TEXT_NODE && b.contains(sel.anchorNode)) {
    const node = sel.anchorNode as Text, before = node.textContent!.slice(0, sel.anchorOffset);
    const m = /(?:^|\s)-?([a-z]+):((?:[^\s"|]*\|)*)("?)([^\s"|]*)$/.exec(before);
    if (m && KIND_OF[m[1]]) {
      const part = m[4].toLowerCase();
      choices = completions(KIND_OF[m[1]]).filter((c) => c.value.toLowerCase().includes(part) || c.text.toLowerCase().includes(part))
        .sort((a, c) => Number(!a.text.toLowerCase().startsWith(part)) - Number(!c.text.toLowerCase().startsWith(part))).slice(0, 50);
      typed = { node, start: sel.anchorOffset - m[4].length - m[3].length, end: sel.anchorOffset };
    }
  }
  if (!typed || !choices.length) { menu.hidden = true; return; }
  chosen = Math.min(chosen, choices.length - 1);
  menu.replaceChildren(...choices.map((c, i) => {
    const item = el("div", { className: `complete-item${i === chosen ? " on" : ""}`, role: "option", textContent: c.text });
    item.addEventListener("mousedown", (e) => { e.preventDefault(); pick(i); });
    return item;
  }));
  const at = sel!.getRangeAt(0).getBoundingClientRect();
  if (!menu.isConnected) document.body.append(menu);
  Object.assign(menu.style, { left: `${at.left + scrollX}px`, top: `${at.bottom + scrollY + 4}px` });
  menu.hidden = false;
  menu.children[chosen]?.scrollIntoView({ block: "nearest" });
}
// The chosen value in place of what was typed of it, then a space: the term becomes a pill.
function pick(i: number) {
  if (!typed) return;
  const v = choices[i].value, { node, start, end } = typed;
  const text = /[\s|"]/.test(v) ? `"${v.replace(/"/g, '\\"')}"` : v;
  node.replaceData(start, end - start, `${text} `);
  const r = document.createRange();
  r.setStart(node, start + text.length + 1);
  r.collapse(true);
  getSelection()?.removeAllRanges();
  getSelection()?.addRange(r);
  menu.hidden = true;
  typed = null;
  recognise();
  tidy();
  changed();
}

// The box's terms in order: its pills', and its text's (typed terms not yet pills count too).
export function boxTerms(): Term[] {
  const b = box();
  if (!isBox(b)) return [];
  const terms: Term[] = language ? [] : [...held];
  for (const n of b.childNodes) {
    if (n.nodeType === Node.TEXT_NODE) terms.push(...parseText(n.textContent!.replace(/\u200b/g, "")));
    else if ((n as HTMLElement).matches?.("span.pill")) terms.push(parseTerm((n as HTMLElement).dataset.term!));
  }
  return terms;
}
export const boxWords = () => boxTerms().filter((t) => t.type === "word").map((t) => (t as { text: string }).text).join(" ");
export function boxEntity(): { id: string; label: string } | null {
  const e = boxTerms().find((t) => t.type === "entity");
  return e && e.type === "entity" ? { id: e.id, label: e.label } : null;
}
// The story the box's stories are most like (a like: pill), if any.
export function boxLike(): { id: string; label: string } | null {
  const l = boxTerms().find((t) => t.type === "like");
  return l && l.type === "like" ? { id: l.id, label: l.label } : null;
}
// Every entity in the box (several: stories with any of them, as several words).
export const boxEntities = (): { id: string; label: string }[] =>
  boxTerms().flatMap((t) => (t.type === "entity" ? [{ id: t.id, label: t.label }] : []));

function pillElement(t: Term): HTMLElement {
  const { text, title, error } = describe(t);
  const x = el("button", { type: "button", textContent: "×", ariaLabel: `Remove ${t.type === "like" ? `like ${t.label}` : text}`, tabIndex: -1 });
  const span = t.type === "entity"
    ? el("span", { className: "pill entity-pill", title: title ?? "Stories with this entity, under any of its names" },
      el("i", { textContent: "n.", title: "Entity (a name, not text to match)" }), el("b", { textContent: t.label }), x)
    : t.type === "like"
    ? el("span", { className: "pill entity-pill like-pill", title: `Stories most like this one (sharing its entities): ${t.label}` },
      el("i", { textContent: "like" }), el("b", { textContent: t.label }), x)
    : t.type === "or" ? el("span", { className: "pill or-pill", title: "Or: the moods either side, any of them" }, "OR", x)
    : el("span", { className: `pill ${t.type === "tag" ? "label-pill" : "clause-pill"}${error ? " error" : ""}`, title: title ?? text },
      ...(t.type === "tag" ? [el("i", { textContent: "#" }), t.label] : [text]), x);
  span.contentEditable = "false";
  span.dataset.term = termText(t);
  span.dataset.kind = t.type === "clause" ? t.clause.kind : t.type; // its colour (common.css)
  if (t.type === "clause" && t.clause.negated) span.dataset.negated = "1";
  x.addEventListener("mousedown", (e) => e.preventDefault()); // keep the caret where it is
  x.addEventListener("click", () => { span.remove(); tidy(); changed(); });
  return span;
}
function refreshPills() {
  const b = box();
  if (isBox(b)) for (const p of pillsIn(b)) p.replaceWith(pillElement(parseTerm(p.dataset.term!)));
}

// The selection (or nodes) as text, pills as their terms, for the clipboard.
function textOf(nodes: ChildNode[]): string {
  return nodes.map((n) => {
    if (n.nodeType === Node.TEXT_NODE) return n.textContent!.replace(/\u200b/g, "");
    const e = n as HTMLElement;
    return e.matches?.("span.pill") ? ` ${e.dataset.term} ` : textOf([...e.childNodes]);
  }).join("").replace(/\s+/g, " ").trim();
}

// Typed terms into pills: in each text node, every recognised term followed by a space (with
// all, also one at the end of the node). The caret stays where it was in the text.
function recognise(all = false) {
  const b = box();
  if (!isBox(b)) return;
  const sel = getSelection();
  const caret = sel && sel.rangeCount && sel.isCollapsed ? { node: sel.anchorNode, at: sel.anchorOffset } : null;
  for (const n of [...b.childNodes]) {
    if (n.nodeType !== Node.TEXT_NODE) continue;
    const text = n.textContent!;
    const found = tokens(text).filter((t) => (all || (t.end < text.length && /\s/.test(text[t.end])))
      && (language ? parseTerm(t.token).type !== "word" : ["entity", "like"].includes(parseTerm(t.token).type))
      && (t.token.match(/"/g) ?? []).length % 2 === 0); // not inside an open quote
    if (!found.length) continue;
    const frag = document.createDocumentFragment();
    let from = 0, caretNode: Text | null = null, caretAt = 0;
    for (const t of found) {
      const before = document.createTextNode(text.slice(from, t.start));
      frag.append(before, pillElement(parseTerm(t.token)));
      if (caret?.node === n && caret.at >= from && caret.at <= t.start) { caretNode = before; caretAt = caret.at - from; }
      from = t.end;
    }
    const rest = document.createTextNode(text.slice(from) || " ");
    frag.append(rest);
    if (caret?.node === n && (caret.at >= from || !caretNode)) { caretNode = rest; caretAt = Math.max(0, Math.min(rest.length, caret.at - from)); }
    n.replaceWith(frag);
    if (caretNode && sel) { const r = document.createRange(); r.setStart(caretNode, caretAt); r.collapse(true); sel.removeAllRanges(); sel.addRange(r); }
  }
}

// Keeps the box one line of text and pills: no line breaks, no other markup; empty when it has
// nothing (so its placeholder shows).
function tidy() {
  const b = box();
  if (!isBox(b)) return;
  for (const n of [...b.childNodes]) {
    if (n.nodeType === Node.TEXT_NODE || (n as HTMLElement).matches?.("span.pill")) continue;
    n.replaceWith(document.createTextNode((n as HTMLElement).tagName === "BR" ? " " : ` ${n.textContent ?? ""} `));
  }
  if (!pillsIn(b).length && !b.textContent!.replace(/\u200b/g, "").trim()) b.replaceChildren();
}

// An edit the browser doesn't report itself (a pill's ×, a paste, a change from the panel): told
// as the box's input event, which the page listens to.
function changed() { box()?.dispatchEvent(new Event("input", { bubbles: true })); }

// The terms, replacing what's there: pills, and words as text. notify: tell it as an edit of the box.
export function setBoxTerms(terms: Term[], notify = true) {
  const b = box();
  if (!isBox(b)) return;
  held = terms.filter((t) => !shows(t));
  const shown = terms.filter(shows);
  b.replaceChildren();
  shown.forEach((t, i) => b.append(...(i ? [" "] : []), t.type === "word" ? termText(t) : pillElement(t)));
  if (shown.length) b.append(" ");
  tidy();
  if (notify) changed();
}
// The × in the box: what it shows goes (off, the held clauses stay: the panel's to change).
export function clearBox() { setBoxTerms(language ? [] : held); }

export function wireBox() {
  const b = box();
  if (!isBox(b) || b.dataset.wired) return;
  b.dataset.wired = "1";
  // A click on the field around the box (its padding, the glass) puts the caret at the end.
  b.parentElement?.addEventListener("mousedown", (e) => {
    if (b.contains(e.target as Node) || (e.target as HTMLElement).closest("button")) return;
    e.preventDefault();
    b.focus();
    const r = document.createRange();
    r.selectNodeContents(b);
    r.collapse(false);
    getSelection()?.removeAllRanges();
    getSelection()?.addRange(r);
  });
  b.addEventListener("keydown", (e) => { // one line; Enter finishes the term being typed
    if (!menu.hidden) { // the completions: arrows move, Enter or Tab picks, Escape closes
      if (e.key === "ArrowDown" || e.key === "ArrowUp") {
        e.preventDefault();
        chosen = (chosen + (e.key === "ArrowDown" ? 1 : choices.length - 1)) % choices.length;
        complete();
        return;
      }
      if (e.key === "Enter" || e.key === "Tab") { e.preventDefault(); pick(chosen); return; }
      if (e.key === "Escape") { e.preventDefault(); e.stopPropagation(); menu.hidden = true; return; }
    }
    if (e.key === "Enter") { e.preventDefault(); recognise(true); tidy(); changed(); }
  });
  b.addEventListener("input", (e) => { if (!(e as InputEvent).isComposing) { recognise(); tidy(); chosen = 0; complete(); } });
  b.addEventListener("blur", () => {
    menu.hidden = true;
    const before = textOf([...b.childNodes]);
    recognise(true);
    tidy();
    if (pillsIn(b).length && textOf([...b.childNodes]) !== before) changed();
  });
  b.addEventListener("beforeinput", (e) => {
    if (["insertParagraph", "insertLineBreak", "insertFromDrop", "formatBold", "formatItalic", "formatUnderline"].includes(e.inputType)) e.preventDefault();
  });
  b.addEventListener("paste", (e) => { // as typed text, its terms then made pills
    e.preventDefault();
    const text = (e.clipboardData?.getData("text/plain") ?? "").replace(/\s+/g, " ").trim();
    if (!text) return;
    const sel = getSelection();
    let range = sel && sel.rangeCount && b.contains(sel.getRangeAt(0).commonAncestorContainer) ? sel.getRangeAt(0) : null;
    if (!range) { range = document.createRange(); range.selectNodeContents(b); range.collapse(false); }
    range.deleteContents();
    const node = document.createTextNode(` ${text} `);
    range.insertNode(node);
    range.setStart(node, node.length);
    range.collapse(true);
    sel?.removeAllRanges();
    sel?.addRange(range);
    b.normalize();
    recognise(true);
    tidy();
    changed();
  });
  const copy = (e: ClipboardEvent, cut: boolean) => {
    const sel = getSelection();
    if (!sel || !sel.rangeCount || sel.isCollapsed) return;
    e.preventDefault();
    const range = sel.getRangeAt(0);
    e.clipboardData?.setData("text/plain", textOf([...range.cloneContents().childNodes]));
    if (cut) { range.deleteContents(); tidy(); changed(); }
  };
  b.addEventListener("copy", (e) => copy(e, false));
  b.addEventListener("cut", (e) => copy(e, true));
  // A pill in the selection looks selected (its own text can't show it: it's uneditable).
  document.addEventListener("selectionchange", () => {
    const sel = getSelection();
    for (const p of pillsIn(b)) p.classList.toggle("selected", Boolean(sel && !sel.isCollapsed && sel.containsNode(p, true)));
  });
}

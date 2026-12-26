// The search as typed: terms, all of which must hold (see searchbox.ts, where they are pills).
//   mood:Tech|Science  source:"Le Monde"|RFI  lang:fr  label:tech  text:climate|"sea level"
//                    a clause (any of its values); `-` in front: not
//   #tech            a label among the words (the text clause: any of the words and #labels)
//   climate "sea level"   words and phrases (the text clause)
//   entity:<id>:<label>   an entity (the label URI-encoded)
//   like:<id>:<title>     the stories most like a story (both URI-encoded): of those, the ones the rest holds for
//   OR               between moods: the search is any of them (each the terms up to the next OR),
//                    the free text and entity holding for all
import type { ClauseInfo } from "./api.js";

export type Term =
  | { type: "clause"; clause: ClauseInfo }
  | { type: "entity"; id: string; label: string }
  | { type: "like"; id: string; label: string }
  | { type: "tag"; label: string }
  | { type: "word"; text: string }
  | { type: "or" };

// What each kind is typed as, and back.
const KINDS: Record<string, string> = { mood: "mood", source: "source", lang: "language", language: "language", label: "label", text: "text" };
const TYPED: Record<string, string> = { mood: "mood", source: "source", language: "lang", label: "label", text: "text" };

// Quoted when it has a space, | or ": `"Le Monde"`.
const quote = (v: string) => (/[\s|"]/.test(v) || !v ? `"${v.replace(/"/g, '\\"')}"` : v);
const unquote = (v: string) => (v.startsWith('"') && v.endsWith('"') && v.length > 1 ? v.slice(1, -1).replace(/\\"/g, '"') : v);

// The text's terms, each with where it ends in the text (for turning typed terms into pills).
export function tokens(text: string): { token: string; start: number; end: number }[] {
  const found: { token: string; start: number; end: number }[] = [];
  const re = /(?:[^\s"]|"(?:[^"\\]|\\.)*"?)+/g;
  for (let m; (m = re.exec(text));) found.push({ token: m[0], start: m.index, end: m.index + m[0].length });
  return found;
}

// One token as a term: a clause if it's kind:values with a value, else what it otherwise is.
export function parseTerm(token: string): Term {
  const c = /^(-?)([a-z]+):(.+)$/s.exec(token);
  if (c && KINDS[c[2]]) {
    const values = (c[3].match(/"(?:[^"\\]|\\.)*"?|[^|]+/g) ?? []).map((v) => unquote(v.trim())).filter(Boolean);
    if (values.length) return { type: "clause", clause: { kind: KINDS[c[2]], values, negated: c[1] === "-" } };
  }
  const e = /^(entity|like):([^:]+)(?::(.*))?$/.exec(token);
  if (e) {
    const decoded = (v: string) => { try { return decodeURIComponent(v); } catch { return v; } };
    const id = e[1] === "like" ? decoded(e[2]) : e[2];
    return { type: e[1] as "entity" | "like", id, label: e[3] ? decoded(e[3]) : id };
  }
  if (token === "OR") return { type: "or" };
  if (/^#./.test(token)) return { type: "tag", label: token.slice(1) };
  return { type: "word", text: unquote(token) };
}
export const parseTerms = (text: string): Term[] => tokens(text).map((t) => parseTerm(t.token));

export function termText(t: Term): string {
  if (t.type === "clause") return `${t.clause.negated ? "-" : ""}${TYPED[t.clause.kind] ?? t.clause.kind}:${t.clause.values.map(quote).join("|")}`;
  if (t.type === "entity") return `entity:${t.id}:${encodeURIComponent(t.label)}`;
  if (t.type === "like") return `like:${encodeURIComponent(t.id)}:${encodeURIComponent(t.label)}`;
  if (t.type === "tag") return `#${t.label}`;
  if (t.type === "or") return "OR";
  return /^-?[a-z]+:./.test(t.text) || t.text === "OR" ? `"${t.text.replace(/"/g, '\\"')}"` : quote(t.text); // quoted, a word that reads as a clause stays a word
}
export const termsText = (terms: Term[]) => terms.map(termText).join(" ");

// The text clause's terms as the API takes them (q): the words, then the #labels as label:X.
export function textOf(terms: Term[]): string {
  return [...terms.filter((t) => t.type === "word").map((t) => quote((t as { text: string }).text)),
    ...terms.filter((t) => t.type === "tag").map((t) => `label:${(t as { label: string }).label}`)].join(" ");
}

// The moods a search is any of: its terms split at each OR (clauses only: the free text and the
// entity hold for all), each with where its terms are. One, without an OR.
export function alternatives(terms: Term[]): { from: number; to: number }[] {
  const alts: { from: number; to: number }[] = [];
  let from = 0;
  terms.forEach((t, i) => { if (t.type === "or") { alts.push({ from, to: i }); from = i + 1; } });
  alts.push({ from, to: terms.length });
  return alts;
}

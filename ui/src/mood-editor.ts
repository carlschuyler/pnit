// The mood editor, shared by Preferences > Moods (a user's own moods) and Admin > Public moods: a
// list of moods, each with Edit (or View), and the form editing one, its clauses built with pickers.
import type { MoodInfo, MoodList, SourceInfo, Watches } from "./api.js";
import { $, el, EYE_ICON, languageName, countOf, nearCopies, nearMoods, nearText, notToggle, openSourceEditor, someValues, updateText, postReply, showWatchNews } from "./common.js";

const KINDS = ["language", "source", "label", "text"] as const;
type Kind = typeof KINDS[number];
const KIND_LABEL: Record<Kind, string> = {
  language: "Language", source: "Source", label: "Label", text: "Text",
};

export interface MoodEditorOptions {
  api: "/api/moods" | "/api/admin/public-moods"; // save, check and delete go here; it answers a MoodList
  // The user's own moods (Preferences): public ones are only viewed, and there are watching, the
  // default, copies, near moods and the moods a save also changes. Otherwise (Admin, the public
  // moods) every mood listed is edited as it is, and none of those.
  personal: boolean;
  onWatches?: (w: Watches) => void; // a mood watched or no longer, from its eye
}
let opts: MoodEditorOptions = { api: "/api/moods", personal: true };

const MARKUP = `
<div class="rules-layout">
  <div>
    <button id="rule-new" class="btn" type="button">+ Add a Mood</button>
    <div id="rule-list" class="picker-list"></div>
  </div>
  <form id="rule-form" class="rule-form" hidden>
    <p id="rule-public" class="stat" hidden>A public mood: the same for everyone, and not changeable. Copy
      it to your moods to change it.</p>
    <input name="name" required maxlength="40" placeholder="Name" aria-label="Name">
    <div id="rule-clauses" class="clause-builder" aria-label="Clauses"></div>
    <button id="clause-add" class="btn" type="button">Add clause</button>
    <p id="rule-check" class="stat"></p>
    <div id="rule-follow" class="follow" hidden></div>
    <div class="rule-buttons">
      <button id="rule-save" class="btn" type="submit">Save</button>
      <button id="rule-cancel" class="btn" type="button">Cancel</button>
      <button id="rule-copy" class="btn" type="button" hidden>Copy to my moods</button>
      <button id="rule-default" class="btn" type="button">Make it my default</button>
      <button id="rule-delete" class="btn danger" type="button">Delete</button>
    </div>
  </form>
</div>`;

// ---------- clause text (same shape as pnit.parse_clause / format_clause) ----------
// A clause is one kind and its values, any of which lets a story in; `not` negates it.
interface Lit { kind: Kind; values: string[]; negated: boolean }

function quoteValue(value: string): string {
  return /[|"]/.test(value) || value !== value.trim().split(/\s+/).join(" ") || !value
    ? `"${value.replace(/\\/g, "\\\\").replace(/"/g, '\\"')}"` : value;
}

function formatClause(lit: Lit): string {
  return `${lit.negated ? "not " : ""}${lit.kind} ${lit.values.map(quoteValue).join(" | ")}`;
}

function tokenize(text: string): string[] {
  const out: string[] = [];
  let cur = "", i = 0, inQuote = false;
  while (i < text.length) {
    const c = text[i];
    if (inQuote) {
      if (c === "\\" && i + 1 < text.length) { cur += text[i + 1]; i += 2; continue; }
      if (c === '"') { inQuote = false; out.push(cur); cur = ""; i++; continue; }
      cur += c; i++; continue;
    }
    if (c === '"') { inQuote = true; i++; continue; }
    if (/\s/.test(c)) { if (cur) { out.push(cur); cur = ""; } i++; continue; }
    cur += c; i++;
  }
  if (cur) out.push(cur);
  return out;
}

function parseClauseLine(text: string): Lit {
  const tokens = tokenize(text.trim());
  let negated = false, rest = tokens;
  if (rest[0] === "not") { negated = true; rest = rest.slice(1); }
  const kind = rest[0] as Kind;
  if (!KINDS.includes(kind)) throw new Error(`${text}: a clause starts with one of ${KINDS.join(", ")}`);
  const values: string[] = [];
  let buf: string[] = [];
  for (const t of rest.slice(1)) {
    if (t === "|") { values.push(buf.join(" ")); buf = []; }
    else buf.push(t);
  }
  values.push(buf.join(" "));
  return { kind, values: values.map((v) => v.trim()).filter(Boolean), negated };
}

// ---------- catalogs for value pickers ----------
interface Catalog {
  languages: { code: string; name: string }[];
  sources: string[];
  labels: string[];
}

let catalog: Catalog = { languages: [], sources: [], labels: [] };
// The value pickers' choices: from /api/languages, /api/sources and /api/labels.
export function setCatalog(languages: string[], sources: SourceInfo[], labels: string[]) {
  catalog = {
    languages: languages.map((c) => ({ code: c, name: languageName(c) })).sort((a, b) => a.name.localeCompare(b.name)),
    sources: sources.map((s) => s.source).sort((a, b) => a.localeCompare(b)),
    labels: [...labels].sort((a, b) => a.localeCompare(b)),
  };
}

function choicesFor(kind: Kind): { value: string; label: string }[] {
  if (kind === "language") return catalog.languages.map((l) => ({ value: l.code, label: l.name }));
  if (kind === "source") return catalog.sources.map((s) => ({ value: s, label: s }));
  if (kind === "label") return catalog.labels.map((l) => ({ value: l, label: l }));
  return [];
}

// ---------- moods ----------
// A mood is a saved search: clauses, all of which must hold.
let form: HTMLFormElement; // set by mountMoodEditor
const field = <T extends HTMLElement>(name: string) => form.elements.namedItem(name) as unknown as T;
let rules: MoodList, editing: MoodInfo | null = null;
let draft: Lit[] = []; // clauses the builder is editing
let readOnly = false;
const blank = (): Lit => ({ kind: "language", values: [], negated: false });

function ruleFields(): URLSearchParams {
  const body = new URLSearchParams({ name: field<HTMLInputElement>("name").value, old: editing && (!editing.public || !opts.personal) ? editing.name : "" });
  for (const clause of draft) if (clause.values.length) body.append("clause", formatClause(clause));
  for (const line of kept) body.append("clause", line);
  // Moods using this one (used_by) whose box is unticked keep what it was.
  for (const box of $("rule-follow").querySelectorAll<HTMLInputElement>("input:not(:checked)")) body.append("keep", box.value);
  for (const [name, lit] of alsoUpdate) if (draft.includes(lit) && lit.values.length && !lit.negated) body.append("also", `${name}\n${formatClause(lit)}`);
  for (const k of adoptFrom) body.append("adopt", k);
  return body;
}

async function ruleAction(action: string, fields: URLSearchParams): Promise<MoodList | null> {
  fields.set("action", action);
  const resp = await fetch(opts.api, { method: "POST", body: fields });
  const check = $("rule-check");
  check.className = resp.ok ? "stat" : "stat error";
  if (!resp.ok) { check.textContent = (await resp.text()).trim(); return null; }
  // A check means an edit not yet saved.
  if (action === "check") check.className = "stat unsaved";
  check.textContent = action === "check" ? "CHANGES ARE NOT YET SAVED" : "Saved.";
  return postReply(opts.api, resp);
}

// Only viewed: a public mood, among a user's own.
const viewOnly = (r: MoodInfo | null) => opts.personal && Boolean(r?.public);

export function showRules(list: MoodList, select: string | null) {
  // The default mood leads; the rest stay in the order the API sent (name, public last).
  list.moods = [...list.moods].sort((a, b) => Number(b.key === list.default) - Number(a.key === list.default));
  rules = list;
  const row = (r: MoodInfo) => {
    const meta = opts.personal ? [r.public ? "public" : "", r.key === list.default ? "default" : ""]
      .filter(Boolean).join(" · ") : "";
    const editBtn = el("button", { className: "btn", type: "button", textContent: viewOnly(r) ? "View" : "Edit" });
    editBtn.addEventListener("click", () => edit(r));
    // An eye: watch it (blue while watched), as on the filter panel's mood line.
    const eye = el("button", { className: "btn watch", type: "button", ariaPressed: String(r.watched),
      title: r.watched ? `Watching ${r.name}: new stories are announced. Click to stop` : `Watch ${r.name}: announce new stories it lets in` });
    eye.innerHTML = EYE_ICON;
    eye.addEventListener("click", async () => {
      const resp = await fetch("/api/watches", { method: "POST", body: new URLSearchParams({ action: r.watched ? "unwatch" : "watch", key: r.key }) }).catch(() => null);
      if (!resp?.ok) return;
      r.watched = !r.watched;
      const next = await postReply("/api/watches", resp);
      showRules(rules, editing?.key ?? null);
      opts.onWatches?.(next);
      showWatchNews(next);
    });
    // Auburn: a near match to look at (Edit shows it under the clause).
    const near = r.public || !opts.personal ? "" : nearNote(r);
    const nearBtn = near ? el("button", { className: "btn near-toggle near-note", type: "button", textContent: near, title: "Edit to see how they differ" }) : "";
    if (nearBtn) nearBtn.addEventListener("click", () => edit(r));
    const item = el("div", { className: "mood-row" },
      el("div", {},
        el("div", { className: "mood-name" }, el("b", { textContent: r.name }), meta ? el("small", { textContent: meta }) : ""),
        el("div", { className: "mood-summary" }, ...moodSummary(r)), nearBtn),
      el("div", { className: "mood-actions" }, ...(opts.personal ? [eye] : []), editBtn));
    if (!form.hidden && editing && r.key === editing.key) item.setAttribute("aria-current", "true");
    return item;
  };
  // Yours, then, under a divider and a note on what they are, the public ones (for everyone). Not
  // personal: all of them, as they come.
  const mine = list.moods.filter((m) => !opts.personal || !m.public);
  const everyone = list.moods.filter((m) => m.public);
  $("rule-list").replaceChildren(...mine.map(row), ...(opts.personal && everyone.length ? [
    el("hr", { className: "mood-divider" }),
    el("h3", { className: "mood-group", textContent: "Public" }),
    el("p", { className: "stat", textContent: "Ready-made moods anyone can use, from the topic each source is labelled with "
      + "(Label: news: stories from news sources). You can't change or delete them: View shows one, and \"Copy to my moods\" makes it one of yours to change." }),
    ...everyone.map(row)] : []));
  if (select === null) {
    editing = null;
    form.hidden = true;
    return;
  }
  if (!form.hidden) edit(list.moods.find((r) => r.key === select || r.name === select) ?? null);
}

// Clauses the builder can't edit (`mood Tech | Science`, any of some moods): kept as they are, shown apart.
let kept: string[] = [];
// On Save: moods of one clause updated to a clause of this one ("Update My Sources to this list"),
// and moods whose clause this one (of one clause) took the list of, which then follow it.
const alsoUpdate = new Map<string, Lit>();
const adoptFrom = new Set<string>();
function loadClauses(lines: string[]): Lit[] {
  kept = [];
  const lits = lines.flatMap((line): Lit[] => {
    // A clause pointing at a mood of one clause (`mood My Sources`) shows as that clause: saving the
    // same values points at it again, other values are this mood's own.
    const ref = /^mood (.+)$/.exec(line);
    if (ref) {
      const m = rules.moods.find((x) => !x.public && x.name === ref[1]);
      const c = m && m.parts.length === 1 ? m.parts[0] : null;
      if (c && !c.negated && (KINDS as readonly string[]).includes(c.kind)) return [{ kind: c.kind as Kind, values: [...c.values], negated: false }];
      kept.push(line);
      return [];
    }
    try { return [parseClauseLine(line)]; }
    catch { kept.push(line); return []; }
  });
  return lits.length ? lits : [blank()];
}

function edit(rule: MoodInfo | null) {
  editing = rule;
  form.hidden = false;
  readOnly = viewOnly(rule);
  field<HTMLInputElement>("name").value = rule?.name ?? "";
  draft = loadClauses(rule?.clauses ?? []);
  alsoUpdate.clear();
  adoptFrom.clear();
  // Saving changes the moods using this one too: each can keep what it was instead (untick it).
  const users = rule && !rule.public ? rule.used_by : [];
  $("rule-follow").hidden = !users.length;
  $("rule-follow").replaceChildren(el("span", { textContent: "Saving also changes these moods, which use it:" }),
    ...users.map((k) => el("label", {}, el("input", { type: "checkbox", value: k, checked: true }), ` ${rules.moods.find((m) => m.key === k)?.name ?? k}`)));
  field<HTMLInputElement>("name").disabled = readOnly;
  $("clause-add").hidden = readOnly;
  $("rule-public").hidden = !opts.personal || !rule?.public;
  $("rule-save").hidden = readOnly;
  $("rule-copy").hidden = !readOnly;
  $("rule-delete").hidden = !rule || readOnly;
  $("rule-default").hidden = !opts.personal || !rule || rule.key === rules.default;
  $("rule-check").textContent = "";
  for (const item of $("rule-list").querySelectorAll(".mood-row")) item.removeAttribute("aria-current");
  if (rule) $("rule-list").querySelectorAll(".mood-row")[rules.moods.indexOf(rule)]?.setAttribute("aria-current", "true");
  renderClauses();
  saved = ruleFields().toString();
  markPending();
}
// The mood as last loaded or saved: Save is enabled only when the form differs from it.
let saved = "";
const pending = () => ruleFields().toString() !== saved;
function markPending() {
  $<HTMLButtonElement>("rule-save").disabled = !pending();
}

function valueLabel(kind: string, value: string): string {
  if (kind === "language") return languageName(value);
  if (kind === "label") return `#${value}`;
  if (kind === "mood") return rules?.moods.find((m) => m.key === value || m.name === value)?.name ?? value;
  return value;
}

// For the list: what a mood is near, "Near Normal's list" (a mood of one clause) or "Sources near
// My Sources" (a clause no mood is exactly); "" if nothing.
function nearNote(mood: MoodInfo): string {
  const key = (values: string[]) => [...values].sort().join("\n");
  if (mood.parts.length === 1 && !mood.parts[0].negated) {
    const c = nearCopies(mood.parts[0].kind, mood.parts[0].values, rules.moods, mood.key)[0];
    return c ? `Near ${c.mood.name}'s list` : "";
  }
  for (const p of mood.parts) {
    if (p.negated || rules.moods.some((m) => m.key !== mood.key && m.parts.length === 1 && m.parts[0].kind === p.kind
      && !m.parts[0].negated && key(m.parts[0].values) === key(p.values))) continue;
    const n = nearMoods(p.kind, p.values, rules.moods, mood.key)[0];
    if (n) return `${KIND_LABEL[p.kind as Kind] ?? p.kind}s near ${n.mood.name}`;
  }
  return "";
}

// For the list, a line per clause, "Languages: a, b". A clause that is exactly another mood (My Languages)
// shows that name; otherwise its values, by their names.
function moodSummary(mood: MoodInfo): HTMLElement[] {
  const key = (values: string[]) => [...values].sort().join("\n");
  return mood.parts.filter((part) => part.values.length).map((part) => {
    const same = rules.moods.find((m) => m.key !== mood.key && m.parts.length === 1 && m.parts[0].kind === part.kind
      && !m.parts[0].negated && key(m.parts[0].values) === key(part.values));
    const noun = KIND_LABEL[part.kind as Kind] ?? part.kind;
    // Labels as plain words after "Label:", not #news.
    const text = same ? same.name : part.values.map((v) => part.kind === "label" ? v : valueLabel(part.kind, v)).join(", ");
    return el("div", {}, el("b", { textContent: `${part.values.length > 1 ? `${noun}s` : noun}:` }),
      ` ${part.negated ? `not ${text}` : text}`);
  });
}

function chooseLabel(lit: Lit): string {
  const noun = KIND_LABEL[lit.kind].toLowerCase();
  if (!lit.values.length) return `Choose ${noun}…`;
  // The values of another mood that is just this one clause (My Sources, My Languages): its name.
  const key = (values: string[]) => [...values].sort().join("\n");
  const same = rules?.moods.find((m) => m !== editing && m.parts.length === 1 && m.parts[0].kind === lit.kind
    && !m.parts[0].negated && key(m.parts[0].values) === key(lit.values));
  if (same) return same.name;
  if (lit.values.length <= 2) return lit.values.map((v) => valueLabel(lit.kind, v)).join(" · ");
  return `${lit.values.length} ${noun}s`;
}

function valuePicker(lit: Lit, onChange: () => void): { picker: HTMLElement; near: HTMLElement; renderNear: () => void } {
  const chosen = new Set(lit.values);
  const button = el("button", { className: "btn value-btn", type: "button", disabled: readOnly,
    ariaHasPopup: "true", ariaExpanded: "false" },
    el("span", { textContent: chooseLabel(lit) }),
    el("small", { textContent: "⌄" }));
  const filter = el("input", { type: "search", placeholder: "Filter", ariaLabel: `Filter ${KIND_LABEL[lit.kind].toLowerCase()}s` });
  const list = el("div", { className: "picker-list value-list" });
  // Show all, only the chosen, or only the others.
  let show: "all" | "in" | "out" = "all";
  let showNear = false; // the nearest moods listed
  const shows = ([["all", "All"], ["in", "Selected"], ["out", "Not selected"]] as const).map(([value, text]) => {
    const b = el("button", { className: "btn", type: "button", textContent: text });
    b.addEventListener("click", (e) => { e.stopPropagation(); show = value; renderList(); });
    return [value, b] as const;
  });
  // Sources: the full editor (grouped by language or country) in a new tab, kept in step with this one.
  const newTab = el("button", { className: "btn", type: "button", textContent: "Edit in detail tab", title: "Edit these sources in a new tab",
    hidden: lit.kind !== "source" || readOnly });
  newTab.addEventListener("click", (e) => {
    e.stopPropagation();
    openSourceEditor([...chosen], (values) => {
      chosen.clear(); for (const v of values) chosen.add(v);
      lit.values = [...chosen];
      syncButton(); renderList(); onChange();
    });
  });
  const pop = el("div", { className: "picker-pop value-pop", hidden: true }, el("div", { className: "picker-top" }, filter, newTab),
    el("div", { className: "show-bar" }, ...shows.map(([, b]) => b)), list);
  const root = el("div", { className: "picker value-picker" }, button, pop);

  function syncButton() {
    button.querySelector("span")!.textContent = chooseLabel(lit);
    renderNear();
  }
  // Choosing exactly another mood's values: saved, the clause points at it (it follows that mood).
  const chooseValues = (values: string[]) => {
    chosen.clear(); for (const v of values) chosen.add(v);
    lit.values = [...chosen];
    syncButton(); renderList(); onChange();
  };
  const chooseMood = (m: MoodInfo) => (e: Event) => { e.preventDefault(); e.stopPropagation(); chooseValues(m.parts[0].values); };
  // Below the dropdown: the moods of one clause near these values (no mood has exactly these), each
  // to use instead, or to update to these on Save; and, for a mood of just this clause (My Sources),
  // the other moods' clauses near it, each list to use (that mood then follows it, on Save).
  const near = el("div", { className: "near-pick" });
  function renderNear() {
    const moods = rules?.moods ?? [], key = (values: string[]) => [...values].sort().join("\n");
    const off = !opts.personal || lit.negated || readOnly || !lit.values.length;
    const named = moods.some((m) => m !== editing && m.parts.length === 1 && m.parts[0].kind === lit.kind
      && !m.parts[0].negated && key(m.parts[0].values) === key(lit.values));
    const found = off || named ? [] : nearMoods(lit.kind, lit.values, moods, editing?.key);
    const alone = draft.length === 1 && !kept.length; // this clause is the whole mood
    const copies = off || !alone ? [] : nearCopies(lit.kind, lit.values, moods, editing?.key);
    const pending = [...alsoUpdate].filter(([, l]) => l === lit).map(([name]) => name);
    const followers = alone ? [...adoptFrom] : [];
    const notes = [...pending.map((name) => `On Save, ${name} becomes this list.`),
      ...followers.map((k) => `On Save, ${moods.find((m) => m.key === k)?.name ?? k} follows this mood.`)].map((t) => el("div", { textContent: t }));
    if (!found.length && !copies.length) { near.replaceChildren(...notes); return; }
    const toggle = el("button", { className: "btn near-toggle", type: "button", textContent: showNear ? "Hide nearest moods" : "Nearest moods",
      title: "The moods closest to these, and how they differ", ariaExpanded: String(showNear) });
    toggle.addEventListener("click", () => { showNear = !showNear; renderNear(); });
    const button = (text: string, title: string, act: () => void) => {
      const b = el("button", { className: "btn near-toggle", type: "button", textContent: text, title });
      b.addEventListener("click", act);
      return b;
    };
    const rows = [...found.map((n) => el("div", { className: "near-row" }, el("span", { textContent: nearText(n) }),
      button(`Use ${n.mood.name}`, `Choose exactly ${n.mood.name}`, () => chooseValues(n.mood.parts[0].values)),
      button(`Update ${n.mood.name} to this list`, `On Save, ${n.mood.name} becomes this list (${updateText(n)}), and this clause follows it`,
        () => { alsoUpdate.set(n.mood.name, lit); renderNear(); onChange(); }))),
    ...copies.map((c) => el("div", { className: "near-row" },
      el("span", { textContent: `${c.mood.name}'s list (${countOf(lit.kind, c.values.length)})`
        + [c.lacks.length ? ` has besides: ${someValues(lit.kind, c.lacks)}` : "", c.extra.length ? ` lacks: ${someValues(lit.kind, c.extra)}` : ""].filter(Boolean).join(";") }),
      button(`Use ${c.mood.name}'s list`, `Choose exactly ${c.mood.name}'s list; on Save, ${c.mood.name} follows this mood`,
        () => { adoptFrom.add(c.mood.key); chooseValues(c.values); })))];
    near.replaceChildren(toggle, ...(showNear ? [el("div", { className: "near-list" }, ...rows)] : []), ...notes);
  }
  renderNear();

  function renderList() {
    const f = filter.value.trim().toLowerCase();
    const options = choicesFor(lit.kind);
    const extras = lit.values.filter((v) => !options.some((o) => o.value === v)).map((v) => ({ value: v, label: valueLabel(lit.kind, v) }));
    for (const [value, b] of shows) b.setAttribute("aria-pressed", String(show === value));
    const shown = [...extras, ...options].filter((o) => (!f || o.label.toLowerCase().includes(f) || o.value.toLowerCase().includes(f))
      && (show === "all" || (show === "in") === chosen.has(o.value)));
    // Shortcuts first: the other moods that are just one clause of this kind (My Languages), by name.
    const presets = (rules?.moods ?? []).filter((m) => m !== editing && m.parts.length === 1 && m.parts[0].kind === lit.kind
      && !m.parts[0].negated).map((m) => {
      const pick = el("button", { className: "preset", type: "button", textContent: m.name, title: `Choose exactly ${m.name}`, disabled: readOnly });
      pick.addEventListener("click", chooseMood(m));
      return pick;
    });
    list.replaceChildren(...presets, ...(shown.length ? shown.map((o) => {
      const box = el("input", { type: "checkbox", checked: chosen.has(o.value), disabled: readOnly });
      box.addEventListener("change", () => {
        box.checked ? chosen.add(o.value) : chosen.delete(o.value);
        lit.values = [...chosen];
        syncButton();
        onChange();
      });
      return el("label", {}, box, el("span", { textContent: o.label }),
        o.value !== o.label ? el("small", { textContent: o.value }) : "");
    }) : [el("p", { className: "empty", textContent: "None yet. Fetch stories first, or pick another kind." })]));
  }

  function open(show: boolean) {
    pop.hidden = !show;
    button.ariaExpanded = String(show);
    if (show) { renderList(); filter.focus(); }
  }
  button.addEventListener("click", (e) => {
    e.stopPropagation();
    open(Boolean(pop.hidden));
  });
  filter.addEventListener("input", renderList);
  pop.addEventListener("click", (e) => e.stopPropagation());
  return { picker: root, near, renderNear };
}

// Each clause: not, its kind, its values (a picker; for text, its words, | between alternatives).
function renderClauses() {
  const root = $("rule-clauses");
  root.replaceChildren(...draft.map((lit, ci) => {
    const kind = el("select", { disabled: readOnly, ariaLabel: "Kind" },
      ...KINDS.map((k) => el("option", { value: k, selected: lit.kind === k, textContent: KIND_LABEL[k] }))) as HTMLSelectElement;
    kind.addEventListener("change", () => {
      lit.kind = kind.value as Kind;
      lit.values = [];
      scheduleCheck();
      renderClauses();
    });
    const not = notToggle(lit.negated, "None of these", (on) => { lit.negated = on; picked?.renderNear(); scheduleCheck(); }, readOnly);
    const remove = el("button", { className: "btn", type: "button", textContent: "Remove", disabled: readOnly || draft.length < 2 });
    remove.addEventListener("click", () => {
      draft.splice(ci, 1);
      if (!draft.length) draft.push(blank());
      scheduleCheck();
      renderClauses();
    });
    let values: HTMLElement, picked: ReturnType<typeof valuePicker> | null = null;
    if (lit.kind === "text") {
      const words = el("input", { value: lit.values.join(" | "), disabled: readOnly, placeholder: "words | label:tech | …",
        ariaLabel: "Words, any of them" });
      words.addEventListener("input", () => { lit.values = words.value.split("|").map((v) => v.trim()).filter(Boolean); scheduleCheck(); });
      values = words;
    } else {
      picked = valuePicker(lit, scheduleCheck);
      values = picked.picker;
    }
    return el("div", { className: "clause" },
      el("h3", { textContent: draft.length > 1 ? `Clause ${ci + 1} (and)` : "Clause" }),
      el("div", { className: "condition" }, not, kind, remove, values), ...(picked ? [picked.near] : []));
  }));
  root.append(...kept.map((line) => el("div", { className: "condition kept" }, el("span", { className: "stat", textContent: `Also: ${line}` }))));
}

let checkTimer: number | undefined;
function scheduleCheck() {
  clearTimeout(checkTimer);
  markPending();
  checkTimer = setTimeout(() => {
    markPending();
    if (!pending()) $("rule-check").textContent = "";
    else if (draft.some((c) => c.values.length)) ruleAction("check", ruleFields());
  }, 500);
}

// Back to the summary list, dropping any unsaved edit.
function closeEditor() {
  clearTimeout(checkTimer);
  editing = null;
  form.hidden = true;
  $("rule-check").textContent = "";
  for (const item of $("rule-list").querySelectorAll(".mood-row")) item.removeAttribute("aria-current");
}

// Draw the editor into root, for opts' moods; then showRules(list, null) shows them.
export function mountMoodEditor(root: HTMLElement, options: MoodEditorOptions) {
  opts = options;
  root.innerHTML = MARKUP;
  form = $<HTMLFormElement>("rule-form");
  document.addEventListener("click", () => {
    for (const picker of document.querySelectorAll<HTMLElement>(".value-picker")) {
      const pop = picker.querySelector<HTMLElement>(".value-pop");
      const button = picker.querySelector<HTMLButtonElement>(".value-btn");
      if (pop) pop.hidden = true;
      if (button) button.ariaExpanded = "false";
    }
  });
  form.addEventListener("input", (e) => {
    if ((e.target as HTMLElement).closest("#rule-clauses")) return; // builder schedules its own check
    scheduleCheck();
  });
  form.addEventListener("submit", async (e) => {
    e.preventDefault();
    const list = await ruleAction("save", ruleFields());
    if (list) showRules(list, null); // back to the summary list
  });
  $("rule-new").addEventListener("click", () => edit(null));
  $("rule-cancel").addEventListener("click", closeEditor);
  // Escape: an open value list closes first; otherwise it leaves the editor, but only with nothing changed.
  document.addEventListener("keydown", (e) => {
    if (e.key !== "Escape" || form.hidden) return;
    const open = [...document.querySelectorAll<HTMLElement>(".value-pop")].find((pop) => !pop.hidden);
    if (open) {
      open.hidden = true;
      open.closest(".value-picker")?.querySelector(".value-btn")?.setAttribute("aria-expanded", "false");
      return;
    }
    if (!pending()) closeEditor();
  });
  $("clause-add").addEventListener("click", () => {
    draft.push(blank());
    renderClauses();
  });
  $("rule-copy").addEventListener("click", () => {
    if (!editing) return;
    const copy = { ...editing, key: "", name: `${editing.name} (mine)`, public: false };
    edit(null);
    field<HTMLInputElement>("name").value = copy.name;
    draft = loadClauses(copy.clauses);
    renderClauses();
  });
  $("rule-delete").addEventListener("click", async () => {
    if (!editing || !confirm(`Delete ${editing.name}?`)) return;
    const list = await ruleAction("delete", new URLSearchParams({ key: editing.key }));
    if (list) showRules(list, null);
  });
  $("rule-default").addEventListener("click", async () => {
    if (!editing) return;
    const list = await ruleAction("default", new URLSearchParams({ key: editing.key }));
    if (list) showRules(list, editing.key);
  });
}

// A mood no longer watched (from elsewhere on the page): its eye is redrawn.
export function markUnwatched(key: string) {
  const m = rules?.moods.find((y) => y.key === key);
  if (m) { m.watched = false; showRules(rules, editing?.key ?? null); }
}

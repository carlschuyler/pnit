// Shared by every PNIT page: DOM helper, date formatting, the search (moods, dropdowns, text clauses), story tiles, fetch button.
import type { ClauseInfo, GetApi, NewsItem, PostApi, Story, TileTranslation, TranslationRequest, Watches } from "./api.js";
import type { MoodInfo, PipelineStage } from "./api.js";
import { boxEntities, boxTerms, boxWords, clearBox, completeWith, describePills, hasBox, searchLanguage, setBoxTerms, setSearchLanguage, wireBox } from "./searchbox.js";
import { alternatives, parseTerms, termText, termsText, textOf } from "./searchquery.js";
import type { Term } from "./searchquery.js";
import { cachedGet } from "./cache.js";

// The element with this id; a page asks only for elements its HTML has, so a missing one is a bug.
export function $<T extends HTMLElement = HTMLElement>(id: string): T {
  const node = document.getElementById(id);
  if (!node) throw new Error(`No element #${id}`);
  return node as T;
}

type Child = Node | string;

export function el<K extends keyof HTMLElementTagNameMap>(
  tag: K, props?: Partial<HTMLElementTagNameMap[K]> | null, ...children: Child[]
): HTMLElementTagNameMap[K] {
  const node = Object.assign(document.createElement(tag), props);
  node.append(...children);
  return node;
}

// GET a JSON endpoint; its type comes from the API shapes in pnit.py (see api.ts).
export async function getJson<P extends keyof GetApi>(path: P, query: URLSearchParams | string = ""): Promise<GetApi[P]> {
  const q = String(query);
  return (await fetch(q ? `${path}?${q}` : path)).json();
}

// The JSON body of a POST endpoint's response.
export const postReply = <P extends keyof PostApi>(_path: P, resp: Response): Promise<PostApi[P]> => resp.json();

export function fmtDate(iso: string | null | undefined): string {
  if (!iso) return "";
  const d = new Date(iso);
  return isNaN(d.getTime()) ? iso : d.toLocaleString(undefined, { dateStyle: "medium", timeStyle: "short" });
}

// Comparator on published_at (ISO 8601, so lexical == chronological). Undated stories sort last.
export const byDate = (oldestFirst: boolean) => (a: { published_at: string }, b: { published_at: string }): number => {
  const x = a.published_at || "", y = b.published_at || "";
  return (Number(!x) - Number(!y)) || (oldestFirst ? 1 : -1) * x.localeCompare(y);
};

// A link that opens Stories on just that source (no mood).
// Each source's summary, read once, for the tiles' tooltips: its language and country ("Spanish · Mexico"),
// then its first sentence (SourceInfo.short); each left out when not known.
let sourceSummaries: Promise<Map<string, string>> | null = null;
const summaries = () => (sourceSummaries ??= getJson("/api/sources").then((l) => new Map(l.map((x) => [x.source,
  [[x.language ? languageName(x.language) : "", x.country ? countryName(x.country) : ""].filter(Boolean).join(" · "), x.short]
    .filter(Boolean).join("\n")])))
  .catch(() => new Map<string, string>()));

// A tile's source: its summary as the tooltip (once known), and a click shows only it.
function sourceLink(source: string): HTMLAnchorElement {
  const a = el("a", {
    href: `/?${new URLSearchParams([["mood", ""], ["source", source]])}`, className: "source-link",
    textContent: source, title: `Show only ${source}`,
  });
  void summaries().then((m) => { const summary = m.get(source); if (summary) a.title = `${summary}\n\nClick to show only ${source}`; });
  return a;
}

// A story as tiles show it; the heart changes liked. A translation (asked for with to=readerLanguage()) is shown instead.
export type LikedStory = Story & { liked: boolean; translation?: TileTranslation | null; translations?: string[]; pending?: boolean; language?: string; error?: string;
  original?: boolean }; // original: the tile shows the story's own text though it has a translation

// The reader's language: the browser's, primary subtag (e.g. "en").
export const readerLanguage = (): string => (navigator.language || "en").split("-")[0].toLowerCase();

// The heart in a tile's top-right corner: likes the story or takes it back, at once, then
// tells the server (and undoes it if that fails).
// ⋮ beside the heart: a menu of what else to do with the story (its text as stored, in a new tab).
// A language's English name alone ("Ukrainian"), else its code.
const englishName = (code: string) => displayName("en", code) || code;
// The "opens in a new tab" icon after a menu item's text.
function popout(): HTMLElement {
  const i = el("span", { className: "popout", ariaHidden: "true" });
  i.innerHTML = '<svg viewBox="0 0 24 24" width="12" height="12" fill="none" stroke="currentColor" stroke-width="2"><path d="M14 4h6v6M20 4l-9 9M18 14v5a1 1 0 0 1-1 1H5a1 1 0 0 1-1-1V7a1 1 0 0 1 1-1h5"/></svg>';
  return i;
}

// The user's My Sources and My Languages (the moods of one clause sign-up gives them; see PART_MOODS
// in pnitlib/moods.py), read once, when a tile's ⋮ menu first opens.
const PART_MOODS = [{ name: "My Sources", kind: "source" }, { name: "My Languages", kind: "language" }] as const;
let partMoods: Promise<MoodInfo[]> | null = null;
const myParts = () => (partMoods ??= getJson("/api/moods", "mood=").then((l) => l.moods.filter((m) => !m.public)).catch(() => []));

// "Add … to My Sources" / "to My Languages", for a story whose source or language that mood lacks; else
// "Remove … from" it, in red (not its last one: a mood needs one). Saving it (its one clause with the
// value added or taken out) also reaches the moods pointing at it, as Normal does.
async function addToPartMoods(s: LikedStory, menu: HTMLElement, close: () => void): Promise<void> {
  const own = (s.language || "").split("-")[0].toLowerCase();
  const moods = await myParts();
  for (const { name, kind } of PART_MOODS) {
    const value = kind === "source" ? s.source : own;
    const m = moods.find((x) => x.name === name);
    const c = m && m.parts.length === 1 && m.parts[0].kind === kind && !m.parts[0].negated ? m.parts[0] : null;
    if (!value || !c || menu.querySelector(`[data-part="${kind}"]`)) continue;
    const has = c.values.includes(value), what = kind === "source" ? value : englishName(value);
    if (has && c.values.length < 2) continue;
    const values = has ? c.values.filter((v) => v !== value) : [...c.values, value];
    const a = el("a", { href: "#", className: has ? "danger" : "", textContent: has ? `Remove ${what} from ${name}` : `Add ${what} to ${name}` });
    a.dataset.part = kind;
    a.addEventListener("click", async (e) => {
      e.preventDefault();
      close();
      const body = new URLSearchParams({ action: "save", old: name, name, clause: clauseText({ ...c, values }) });
      const resp = await fetch("/api/moods", { method: "POST", body }).catch(() => null);
      if (!resp?.ok) return;
      c.values = values; // as saved; every menu's item of this kind is made again when it next opens
      for (const item of document.querySelectorAll(`.story-menu [data-part="${kind}"]`)) item.remove();
    });
    menu.prepend(a);
  }
}

function storyMenu(s: LikedStory, translating: () => void, submit: () => Promise<void>, flip: () => void): HTMLElement {
  const button = el("button", { className: "story-menu-btn", type: "button", textContent: "⋮", title: "More", ariaHasPopup: "true" });
  const own = (s.language || "").split("-")[0].toLowerCase();
  // The search's words and entities go along, to be marked in the text.
  const show = el("a", { className: "story-menu-sub", href: "#", target: "_blank", rel: "noopener",
    title: "The article's text as stored, its entities marked (in a new tab)" }, own ? `In ${englishName(own)}` : "In its own language", popout());
  show.addEventListener("pointerdown", () => {
    const q = new URLSearchParams({ id: s.id, q: boxWords() });
    for (const e of boxEntities()) q.append("entity", e.id);
    show.href = `/article?${q}`;
  });
  // Under the heading "Article "Raw" Text:": the original, then a translation into the reader's language
  // (made or asked for there), then each other language it has been translated into, never the story's
  // own; each in a new tab.
  const languages = [...new Set([readerLanguage(), ...(s.translations ?? [])])].filter((lang) => lang !== own);
  const link = (lang: string, text: string, className = "") => {
    const a = el("a", { className, href: "#", target: "_blank", rel: "noopener" }, text, popout());
    const point = () => { // the search's entities go along, to be marked yellow
      const q = new URLSearchParams({ id: s.id, to: lang });
      for (const e of boxEntities()) q.append("entity", e.id);
      a.href = `/article-translated?${q}`;
    };
    a.addEventListener("pointerdown", point);
    a.addEventListener("focus", point); // from the keyboard too
    a.addEventListener("click", () => { menu.hidden = true; translating(); });
    return a;
  };
  const head = el("span", { className: "story-menu-head", textContent: "Article \"Raw\" Text:" });
  head.addEventListener("click", (e) => e.stopPropagation()); // a heading: the menu stays open
  const translated = translateOn ? languages.map((lang) => link(lang, `In ${englishName(lang)}`, "story-menu-sub")) : [];
  // A translated tile: show its own language on it instead, or back.
  const flipper = s.translation ? el("a", { href: "#", textContent: s.original ? `Show ${englishName(readerLanguage())} on tile`
    : `Show ${own ? englishName(own) : "the original"} on tile` }) : null;
  flipper?.addEventListener("click", (e) => { e.preventDefault(); menu.hidden = true; flip(); });
  // First, when it can be: put it in the translator's queue for the reader's language (again, if that failed).
  const eligible = translateOn && Boolean(own) && own !== readerLanguage() && !s.translation && !s.pending;
  const queue = el("a", { href: "#", textContent: "Submit for translation", title: `Queue it for translation into ${languageName(readerLanguage())}`, hidden: !eligible });
  queue.addEventListener("click", (e) => { e.preventDefault(); menu.hidden = true; void submit(); });
  // Articles like this: Stories searching for that story and those most like it, the most alike first (a like:
  // pill in the box, under the title the tile shows), in place of the search (which Back goes back to).
  const alike = el("a", { href: "#", textContent: "Show articles with similar entities and topics", title: "The stories that share the most with this one (their entities)" });
  const likeUrl = () => {
    const q = urlState();
    for (const key of [...OLD_KEYS, "q", "entity", "entity-label", "add-source", "add-language", "cluster", "cluster-label"]) q.delete(key);
    q.set("q", termText({ type: "like", id: s.id, label: (s.original ? null : s.translation)?.title || s.title }));
    q.set("sort", "alike");
    alike.href = `/?${q}`;
  };
  alike.addEventListener("pointerdown", likeUrl);
  alike.addEventListener("focus", likeUrl);
  const menu = el("div", { className: "story-menu", hidden: true, role: "menu" }, ...(eligible ? [queue] : []), ...(flipper ? [flipper] : []),
    head, show, ...translated, ...(alikeKnown.get(s.id) === false ? [] : [alike]));
  button.addEventListener("click", (e) => {
    e.preventDefault();
    e.stopPropagation();
    menu.hidden = !menu.hidden;
    if (!menu.hidden) document.addEventListener("click", () => { menu.hidden = true; }, { once: true });
    if (!menu.hidden && alikeKnown.get(s.id) === false) alike.remove(); // found out since the tile was drawn

    if (!menu.hidden) void addToPartMoods(s, menu, () => { menu.hidden = true; });
  });
  show.addEventListener("click", () => { menu.hidden = true; });
  return el("span", { className: "story-more" }, button, menu);
}

// Escape closes a tile's open ⋮ menu (as a click elsewhere does).
document.addEventListener("keydown", (e) => {
  if (e.key === "Escape") for (const m of document.querySelectorAll<HTMLElement>(".story-menu:not([hidden])")) m.hidden = true;
});

// A NOT toggle: a switch and "not" in small caps; pressed, it's in the text colour, otherwise dimmed.
export function notToggle(on: boolean, title: string, change: (on: boolean) => void, disabled = false): HTMLButtonElement {
  const button = el("button", { className: "btn toggle not", type: "button", title, disabled },
    el("span", { className: "switch", ariaHidden: "true" }), "not");
  button.setAttribute("aria-pressed", String(on));
  button.addEventListener("click", () => {
    on = !on;
    button.setAttribute("aria-pressed", String(on));
    change(on);
  });
  return button;
}

function heart(s: LikedStory): HTMLButtonElement {
  const button = el("button", { className: "heart", type: "button" });
  const show = (liked: boolean) => {
    button.textContent = liked ? "♥" : "♡";
    button.title = liked ? "Unlike" : "Like";
    button.setAttribute("aria-pressed", String(liked));
  };
  show(Boolean(s.liked));
  button.addEventListener("click", async (e) => {
    e.preventDefault();
    e.stopPropagation();
    s.liked = !s.liked;
    show(s.liked);
    const body = new URLSearchParams({ story: s.id, liked: s.liked ? "1" : "0" });
    const resp = await fetch("/api/likes", { method: "POST", body }).catch(() => null);
    if (!resp || !resp.ok) { s.liked = !s.liked; show(s.liked); }
  });
  return button;
}

// A tile drawn again for s in place of tile, hidden if it was.
export function redrawTile(tile: Element, s: LikedStory): HTMLElement {
  const fresh = storyTile(s);
  fresh.hidden = (tile as HTMLElement).hidden;
  tile.replaceWith(fresh);
  return fresh;
}

// Which stories have similar ones (Show articles with similar entities and topics), by id: asked in the
// background once the tiles are drawn (checkAlike), so the stories don't wait for it; a tile's menu goes by it.
const alikeKnown = new Map<string, boolean>();
const ALIKE_BATCH = 40; // ids per request: a URL of a few kilobytes
export async function checkAlike(ids: string[]): Promise<void> {
  const unknown = ids.filter((id) => !alikeKnown.has(id));
  for (let i = 0; i < unknown.length; i += ALIKE_BATCH) {
    const batch = unknown.slice(i, i + ALIKE_BATCH);
    const q = new URLSearchParams();
    for (const id of batch) q.append("id", id);
    let found: Set<string>;
    try { found = new Set((await getJson("/api/stories/alike", q)).alike); } catch { return; } // then the link stays
    for (const id of batch) alikeKnown.set(id, found.has(id));
  }
}

export function storyTile(s: LikedStory): HTMLElement {
  const date = fmtDate(s.published_at);
  const img = s.image ? el("img", { src: s.image, alt: "", loading: "lazy", referrerPolicy: "no-referrer" }) : "";
  if (img) img.onerror = () => img.remove();
  const t = s.original ? null : s.translation;
  const title = t?.title || s.title, summary = t ? t.summary : s.summary;
  // Green "Translated" when it is; yellow "Translating" while it waits in the server's queue; red
  // "Error Translating" when the translator gave up on it.
  const waiting = Boolean(s.pending) && !t;
  // Translated: a second line says from what (its English name only: the sash is narrow).
  const from = t?.language ? displayName("en", t.language.split("-")[0]) || t.language : "";
  const sash = t ? el("div", { className: "sash-clip" }, el("span", { className: from ? "sash two" : "sash", textContent: from ? `Translated\nfrom ${from}` : "Translated",
    title: t.language ? `Translated from ${languageName(t.language)}` : "Translated" }))
    : waiting ? el("div", { className: "sash-clip" }, el("span", { className: "sash pending", textContent: "Translating",
      title: `Waiting to be translated into ${languageName(readerLanguage())}` }))
    : s.error ? el("div", { className: "sash-clip" }, el("span", { className: "sash failed", textContent: "Error Translating",
      title: `Couldn't translate: ${s.error}` }))
    // Showing its own language though it's translated (⋮ > Show … on tile): cyan, the translation is a click away.
    : s.original && s.translation ? el("div", { className: "sash-clip" }, el("span", { className: "sash available two", textContent: "Translation\nAvailable",
      title: `Translated into ${languageName(readerLanguage())}: ⋮ shows it on the tile` })) : "";
  // Back from the translated page (its tab closed or left): the tile shows the translation made there.
  const translating = () => document.addEventListener("visibilitychange", async function back() {
    if (document.hidden) return;
    document.removeEventListener("visibilitychange", back);
    const found = await getJson("/api/tile-translation", new URLSearchParams({ id: s.id, to: readerLanguage() }).toString()).catch(() => null);
    // and its menu lists the translations there are now (others may have been made there too).
    const story = await getJson("/api/article", new URLSearchParams({ id: s.id, to: readerLanguage() }).toString()).catch(() => null);
    if (tile.isConnected && (found || story)) {
      // not translated yet but in the server's queue: "Translating", and watched (watchPending)
      redrawTile(tile, { ...s, translation: found ?? s.translation, translations: story?.translations ?? s.translations,
        pending: !found && Boolean(story?.request && !story.request.error) });
    }
  });
  // Submit for translation (the ⋮ menu): queued, the tile says Translating.
  const submit = async () => {
    const resp = await fetch("/api/translations/queue", { method: "POST", body: new URLSearchParams({ story: s.id, language: readerLanguage() }) }).catch(() => null);
    const request = resp?.ok ? await resp.json().catch(() => null) as TranslationRequest | null : null;
    if (request?.queued && !request.error && tile.isConnected) redrawTile(tile, { ...s, pending: true, error: "" });
  };
  const tile = el("article", { className: t || waiting || s.error || (s.original && s.translation) ? "translated" : "" }, heart(s), storyMenu(s, translating, submit, () => redrawTile(tile, { ...s, original: !s.original })), img, sash,
    el("h2", {}, s.url ? el("a", { href: s.url, target: "_blank", rel: "noopener", textContent: title }) : title),
    el("div", { className: "meta" }, s.source ? sourceLink(s.source) : "", s.source && date ? " · " : "", date),
    summary ? el("p", { className: "summary", textContent: summary }) : "",
  );
  tile.dataset.story = s.id;
  if (waiting) watchPending(s, tile);
  return tile;
}

// Tiles waiting for the server's translation: while any is on screen, once every PENDING_POLL ms one
// request asks the server about all of them at once; each done one is redrawn translated, and one no
// longer waiting (failed, or not asked for after all) stops being watched and is redrawn (Error Translating, or no sash).
const PENDING_POLL = 3000;
const pending = new Map<Element, LikedStory>();
const onScreen = new Set<Element>();
let pendingTimer: number | undefined;
const seen = new IntersectionObserver((entries) => {
  for (const e of entries) {
    if (e.isIntersecting) onScreen.add(e.target);
    else onScreen.delete(e.target);
  }
  pollPending();
});

function watchPending(s: LikedStory, tile: HTMLElement) {
  pending.set(tile, s);
  seen.observe(tile);
}

function unwatch(tile: Element) {
  pending.delete(tile);
  onScreen.delete(tile);
  seen.unobserve(tile);
}

function pollPending() {
  for (const tile of [...pending.keys()]) if (!tile.isConnected) unwatch(tile);
  if (!onScreen.size) { clearTimeout(pendingTimer); pendingTimer = undefined; return; }
  pendingTimer ??= window.setTimeout(async () => {
    pendingTimer = undefined;
    const tiles = [...pending.keys()].filter((tile) => tile.isConnected);
    const q = new URLSearchParams({ to: readerLanguage() });
    for (const tile of tiles) q.append("id", pending.get(tile)!.id);
    const got = await getJson("/api/tile-translations", q).catch(() => null);
    for (const tile of tiles) {
      const s = pending.get(tile)!;
      const done = got?.translated[s.id];
      if (done || (got && !got.pending.includes(s.id))) {
        unwatch(tile);
        if (done && tile.isConnected) {
          redrawTile(tile, { ...s, pending: false, translation: done, translations: [...new Set([...(s.translations ?? []), readerLanguage()])] });
        } else if (tile.isConnected) redrawTile(tile, { ...s, pending: false, error: got?.failed[s.id] ?? "" }); // failed: Error Translating
      }
    }
    pollPending();
  }, PENDING_POLL);
}

// ---------- the search ----------
// A page's search is its search box's terms (searchquery.ts), all of which must hold: clauses
// (`lang:fr`, `mood:Tech`, …), the words and #labels (the text clause) and an entity. The URL keeps
// them as ?q= (the entity apart, as ?entity=): none when the search is just the user's default
// mood, `mood=` alone for every story. The filter panel shows the terms as rows; editing a row
// edits its term. Old URLs (?mood=, ?clause=, ?source=, …) are read once into terms.

let defaultKey = ""; // the user's default mood, once searchControls knows it
const OLD_KEYS = ["mood", "source", "language", "label", "clause", "set-language", "set-source", "set-label", "from"];
const isEntity = (t: Term) => t.type === "entity";
const moodTerm = (key: string): Term => ({ type: "clause", clause: { kind: "mood", values: [key], negated: false } });

// The URL's terms; null when it names no search (the default mood).
function termsOfUrl(q: URLSearchParams): Term[] | null {
  let terms: Term[] | null = null;
  if (q.has("q")) terms = parseTerms(q.get("q") || "");
  else if (OLD_KEYS.some((k) => q.has(k))) {
    terms = [];
    const moods = q.getAll("mood").filter(Boolean);
    moods.forEach((m, i) => terms!.push(...(i ? [{ type: "or" } as Term] : []), moodTerm(m))); // several: any of them
    for (const kind of ["source", "language", "label"]) {
      const values = [...q.getAll(kind), ...q.getAll(`set-${kind}`)].filter(Boolean);
      if (values.length) terms.push({ type: "clause", clause: { kind, values, negated: false } });
    }
    for (const c of q.getAll("clause").filter(Boolean)) terms.push({ type: "clause", clause: parseClause(c) });
  }
  // From the Sources tab's +: one clause each, added to the search.
  for (const kind of ["source", "language"]) {
    const values = q.getAll(`add-${kind}`).filter(Boolean);
    if (values.length) (terms ??= defaultKey ? [moodTerm(defaultKey)] : []).push({ type: "clause", clause: { kind, values, negated: false } });
  }
  return terms;
}
// The page's terms now: the box's, or (no box: Entities) the URL's.
export function currentTerms(): Term[] {
  return hasBox() ? boxTerms() : termsOfUrl(urlState()) ?? (defaultKey ? [moodTerm(defaultKey)] : []);
}
// The search box's text clause as the API takes it (q): its words, then its #labels as `label:X`.
export const boxText = () => textOf(currentTerms());
// Clears the search box (its × control).
export const clearSearchBox = clearBox;

// Adds the page's search to API params. Nothing when it's the default mood; else mood= (not the
// default), a clause= per clause term, with box, q= for the text clause, and like= for a like term.
export function addSearch(params: URLSearchParams, box = true, q = urlState()): URLSearchParams {
  const terms = hasBox() ? boxTerms() : termsOfUrl(q);
  if (terms === null || (defaultKey && isDefault(terms))) return params;
  params.append("mood", "");
  const alts = alternatives(terms);
  if (alts.length > 1) { // several moods, any of them: alt=N:clause
    alts.forEach((a, n) => { for (const t of terms.slice(a.from, a.to)) if (t.type === "clause") params.append("alt", `${n + 1}:${clauseText(t.clause)}`); });
  } else for (const t of terms) if (t.type === "clause") params.append("clause", clauseText(t.clause));
  if (box && hasBox() && textOf(terms)) params.set("q", textOf(terms));
  const like = terms.find((t) => t.type === "like");
  if (like?.type === "like") params.set("like", like.id); // holds for all, as the entity does
  return params;
}
const isDefault = (terms: Term[]) => {
  const rest = terms.filter((t) => !isEntity(t));
  return rest.length === 1 && rest[0].type === "clause" && !rest[0].clause.negated && rest[0].clause.kind === "mood"
    && rest[0].clause.values.length === 1 && rest[0].clause.values[0] === defaultKey;
};
// Writes the terms into the URL (see above).
function writeSearchUrl(terms: Term[]) {
  const next = urlState();
  for (const key of [...OLD_KEYS, "q", "add-source", "add-language"]) next.delete(key);
  const rest = terms.filter((t) => !isEntity(t));
  if (!rest.length) next.set("mood", "");
  else if (!isDefault(terms)) next.set("q", termsText(rest));
  const query = next.toString();
  history.replaceState(null, "", `${location.pathname}${query ? `?${query}` : ""}${location.hash}`);
  carryState();
}

const quoteValue = (v: string) => (/[|"]/.test(v) || v !== v.trim().split(/\s+/).join(" ") ? `"${v.replace(/"/g, '\\"')}"` : v);
export const clauseText = (c: ClauseInfo) => `${c.negated ? "not " : ""}${c.kind} ${c.values.map(quoteValue).join(" | ")}`;
// A clause as a chip shows it: "not label opinion", "climate or #tech".
function clauseChipText(text: string): string {
  const any = /^(not )?mood (.*)$/.exec(text);
  if (any) return `${any[1] ? "not " : ""}any of: ${any[2].split(" | ").map((k) => k.replace(/^public:/, "")).join(" or ")}`;
  const m = /^(not )?text (.*)$/.exec(text);
  if (!m) return text;
  return (m[1] || "") + m[2].split(" | ").map((t) => (t.startsWith("label:") ? `#${t.slice(6)}` : t.replace(/^"|"$/g, ""))).join(" or ");
}

// Entities in moods' entity clauses by their labels (from the mood list), else their ids.
const entityNames = new Map<string, string>();
const entitiesText = (c: ClauseInfo) => `${c.negated ? "Not " : ""}Entities: ${c.values.map((v) => entityNames.get(v) || v).join(", ")}`;

// A clause in a few words, for a mood's chip: "Labels: Sports", "not label opinion", "My Sources".
function clauseBrief(c: ClauseInfo): string {
  if (c.kind === "mood") return c.values.map((v) => v.replace(/^public:/, "")).join(" or ");
  if (c.kind === "entity") return entitiesText(c);
  const name = SECTION[c.kind];
  const values = c.values.map((v) => (c.kind === "language" ? languageName(v) : v));
  return name && (!c.negated || c.kind === "language") ? `${c.negated ? "Not " : ""}${name}: ${values.slice(0, 2).join(", ")}${values.length > 2 ? `, +${values.length - 2}` : ""}` : clauseChipText(clauseText(c));
}

export interface SearchControls {
  refresh: () => Promise<void>; // tell whether the search is a saved mood, after the box changed
  addSource: (source: string) => void; // allow one more source (in the search's source clause, or a new one)
  matching: () => string; // the key of the saved mood the search is exactly, "" if none
  // ts with values let in by its kind clause (a mood in the way put in its place as its clauses), or a new one
  widen: (ts: Term[], kind: string, values: string[]) => Term[];
  summary: () => string; // e.g. "Mood: Normal" or "Not a saved mood"
}

const SECTION: Record<string, string> = { language: "Languages", source: "Sources", label: "Labels" };
const TYPED: Record<string, string> = { mood: "mood", source: "source", language: "lang", label: "label", text: "text" };

// A near match for a clause: one of your moods of one clause of its kind (My Sources), with what the
// clause has that it lacks, and what it has besides.
export interface NearMood { mood: MoodInfo; lacks: string[]; extra: string[] }
// The other way: a clause of another mood (Normal's sources) near a mood of one clause (My Sources),
// with its values, what it has that the one-clause mood lacks, and what that mood has besides.
export interface NearCopy { mood: MoodInfo; part: number; values: string[]; lacks: string[]; extra: string[] }

// How near values are to theirs: null when the same, or when less than half of what either has is in
// both (Jaccard); else what values have that theirs lack, and what theirs have besides.
function nearness(values: string[], theirs: string[]): { lacks: string[]; extra: string[] } | null {
  const have = new Set(values), them = new Set(theirs);
  const lacks = [...have].filter((v) => !them.has(v)), extra = [...them].filter((v) => !have.has(v));
  const both = have.size - lacks.length;
  return lacks.length + extra.length > 0 && both / (both + lacks.length + extra.length) >= 0.5 ? { lacks, extra } : null;
}
const fewestFirst = <T extends { mood: MoodInfo; lacks: string[]; extra: string[] }>(xs: T[]): T[] =>
  xs.sort((a, b) => a.lacks.length + a.extra.length - b.lacks.length - b.extra.length || a.mood.name.localeCompare(b.mood.name)).slice(0, 3);
const oneOfKind = (m: MoodInfo, kind: string) => m.parts.length === 1 && m.parts[0].kind === kind && !m.parts[0].negated;

// Your moods of one (not negated) language, source or label clause nearest to values, not the same
// (nearness); fewest differences first, at most 3.
export function nearMoods(kind: string, values: string[], moods: MoodInfo[], skipKey = ""): NearMood[] {
  if (!SECTION[kind]) return [];
  return fewestFirst(moods.filter((m) => !m.public && m.key !== skipKey && oneOfKind(m, kind)).flatMap((m) => {
    const n = nearness(values, m.parts[0].values);
    return n ? [{ mood: m, ...n }] : [];
  }));
}

// The clauses of your other moods (not of one clause) near values, a mood of one clause's: fewest
// differences first, at most 3. lacks: what the clause has that values lack.
export function nearCopies(kind: string, values: string[], moods: MoodInfo[], skipKey = ""): NearCopy[] {
  if (!SECTION[kind]) return [];
  return fewestFirst(moods.filter((m) => !m.public && m.key !== skipKey && m.parts.length > 1).flatMap((m) => m.parts.flatMap((p, part) => {
    const n = p.kind === kind && !p.negated ? nearness(p.values, values) : null;
    return n ? [{ mood: m, part, values: p.values, ...n }] : [];
  })));
}

// Up to 8 values by their names, then "+N more".
export function someValues(kind: string, vs: string[]): string {
  const names = vs.map((v) => (kind === "language" ? languageName(v) : v));
  return names.slice(0, 8).join(", ") + (names.length > 8 ? `, +${names.length - 8} more` : "");
}
export const countOf = (kind: string, n: number) => `${n} ${kind}${n === 1 ? "" : "s"}`;

// How updating a near mood to the clause changes it: "adding Reuters and removing AP".
export const updateText = (n: NearMood) => [n.lacks.length ? `adding ${someValues(n.mood.parts[0].kind, n.lacks)}` : "",
  n.extra.length ? `removing ${someValues(n.mood.parts[0].kind, n.extra)}` : ""].filter(Boolean).join(" and ");

// "My Sources (46 sources) lacks: Reuters1, Reuters2; also has: AP".
export function nearText(n: NearMood): string {
  const kind = n.mood.parts[0].kind;
  return `${n.mood.name} (${countOf(kind, n.mood.parts[0].values.length)})`
    + [n.lacks.length ? ` lacks: ${someValues(kind, n.lacks)}` : "", n.extra.length ? ` also has: ${someValues(kind, n.extra)}` : ""].filter(Boolean).join(";");
}

// A watch button's eye, in the text colour (24×24, even-odd fill: lids, iris, highlight), traced from a stock eye icon.
export const EYE_ICON = `<svg viewBox="0 0 24 24" width="16" height="16" fill="currentColor" fill-rule="evenodd" aria-hidden="true"><path d="M1 12C4.5 8.3 8.3 6.2 12.4 6.2 16.5 6.2 20 8.6 23 12.2 20 15.6 16.2 17.8 12.3 17.8 8.3 17.8 4.6 15.8 1 12ZM3 12C6 14.8 9 16.4 12.3 16.4 15.5 16.4 18.6 14.8 21.1 12.2 18.6 9.4 15.8 7.6 12.4 7.6 9 7.6 5.8 9.4 3 12ZM8.1 12A4.35 4.35 0 1 0 16.8 12 4.35 4.35 0 1 0 8.1 12ZM12.44 10.26A1.84 1.84 0 1 1 16.12 10.26 1.84 1.84 0 1 1 12.44 10.26Z"/></svg>`;

// The filter panel's search rows in #mood: which saved mood the search is (or that it's none) and
// Save, then a row per clause term of the box, in order: a mood as a dropdown of the saved ones
// (with what it is, and Expand: its clauses in its place), a language, source or label clause as
// that kind's dropdown, others as text; × removes the term. "+" adds a term. With box, "And…"
// beside the box makes its words a clause. onChange() runs after a change with no box (Entities:
// its search lives in the URL); with a box, the box's own input event tells the page.
// silent: no "Loading your moods…" of its own (the page shows one indicator for all it loads).
export async function searchControls(onChange: () => void, { box = true, silent = false }: { box?: boolean; silent?: boolean } = {}): Promise<SearchControls> {
  // From the browser's cache when it has them all (then the server's, once here, replace them quietly).
  const none = new URLSearchParams();
  const gets = await Promise.all([cachedGet("lists", "/api/moods", addSearch(new URLSearchParams(), false)),
    cachedGet("lists", "/api/sources", none), cachedGet("lists", "/api/languages", none), cachedGet("lists", "/api/labels", none)]);
  const [moodsGot, sourcesGot, languagesGot, labelsGot] = gets;
  const cachedAll = gets.every((g) => g.cached);
  const lists = cachedAll ? Promise.resolve([moodsGot.cached!.data, sourcesGot.cached!.data, languagesGot.cached!.data, labelsGot.cached!.data] as const)
    : Promise.all([moodsGot.fresh.then((f) => f.data), sourcesGot.fresh.then((f) => f.data), languagesGot.fresh.then((f) => f.data),
      labelsGot.fresh.then((f) => f.data)]);
  const [list, firstSources, firstLanguages, firstLabels] = await (silent ? lists : loading("Loading your moods…", lists));
  let sourceList = firstSources, languageList = firstLanguages, labelList = firstLabels;
  ensureFeatures();
  defaultKey = list.default;
  for (const [id, label] of Object.entries(list.entity_labels)) entityNames.set(id, label);
  const names = new Map(list.moods.map((m) => [m.key, m.name]));
  let matching = list.matching;
  let expanded = ""; // the mood last expanded (Update offers it)
  const inBox = box && hasBox();

  // A mood term's value (a name, or a public:… key) as the mood it is.
  const moodOf = (v: string) => list.moods.find((m) => m.key === v) ?? list.moods.find((m) => !m.public && m.name === v)
    ?? list.moods.find((m) => m.public && m.name === v);
  // How a mood is typed: its name, unless a mood of yours shares a public one's.
  const typedMood = (m: MoodInfo) => (m.public && list.moods.some((x) => !x.public && x.name === m.name) ? m.key : m.name);
  describePills((t) => {
    if (t.type !== "clause") return { text: termText(t) };
    const c = t.clause, unknown = c.kind === "mood" ? c.values.filter((v) => !moodOf(v)) : [];
    const values = c.values.map((v) => (c.kind === "language" ? languageName(v) : c.kind === "mood" ? moodOf(v)?.name ?? v : v));
    return { text: `${c.negated ? "not " : ""}${TYPED[c.kind] ?? c.kind}: ${values.join(" | ")}`,
      title: unknown.length ? `No mood ${unknown.join(", ")}` : `${termText(t)}`, error: unknown.length > 0 };
  });
  // Typing `label:` and so on offers the values there are.
  completeWith((kind) => kind === "label" ? labelList.map((l) => ({ value: l, text: l }))
    : kind === "language" ? languageList.map((c) => ({ value: c, text: `${languageName(c)} (${c})` })).sort((a, b) => a.text.localeCompare(b.text))
      : kind === "source" ? sourceList.map((x) => ({ value: x.source, text: x.source }))
        : list.moods.map((m) => ({ value: typedMood(m), text: `${m.name}${m.public ? " (public)" : ""}` })));
  const start = termsOfUrl(urlState()) ?? (list.default ? [moodTerm(list.default)] : []);
  if (inBox) setBoxTerms([...boxTerms().filter(isEntity), ...start], false);
  let urlTerms = start; // no box: the search
  const terms = (): Term[] => (inBox ? boxTerms() : urlTerms);
  // The terms changed (here, or in the box): the URL, the rows, whether it's a saved mood.
  let quiet = false; // a dropdown's own change: leave the rows (redrawing would close it)
  function changed() {
    writeSearchUrl(terms());
    if (quiet) { quiet = false; renderTop(); } else render();
    refresh();
  }
  function setTerms(next: Term[], redraw = true) {
    quiet = !redraw;
    if (inBox) setBoxTerms(next); // the box's input event → changed(), and the page reloads
    else { urlTerms = next; changed(); onChange(); }
  }
  if (inBox) {
    let timer: number | undefined;
    $("search").addEventListener("input", () => { clearTimeout(timer); timer = setTimeout(changed, 150); });
  }
  writeSearchUrl(terms()); // old parameters as terms

  // ---- the rows
  const top = el("div", { className: "mood-line" });
  // Topmost, always: back to the default mood (the box's words and entity stay, as when picking one);
  // dimmed when the search is it already, gone when there's none.
  const backButton = el("button", { className: "btn", type: "button" });
  const backRow = el("div", { className: "mood-line" }, backButton);
  backButton.addEventListener("click", () => {
    const fallback = list.moods.find((x) => x.key === list.default);
    if (!fallback) return;
    expanded = "";
    setTerms([moodTerm(typedMood(fallback)), ...terms().filter((t) => t.type !== "clause")]);
  });
  function renderBack() {
    const fallback = list.moods.find((x) => x.key === list.default);
    backRow.hidden = !fallback;
    if (!fallback) return;
    backButton.textContent = `Back to ${fallback.name} (default)`;
    backButton.disabled = matching === fallback.key;
    backButton.title = backButton.disabled ? `The search is ${fallback.name}, your default mood` : `Show ${fallback.name}, your default mood`;
  }
  const sections = el("div", { className: "mood-sections" });
  const naming = el("input", { placeholder: "type new mood name", ariaLabel: "The new mood's name", maxLength: 40 });
  const newMood = el("label", { className: "new-mood", hidden: true }, "New Mood: ", naming);
  const saveButton = el("button", { className: "btn", type: "button", textContent: "Save new Mood" });
  const updateItem = el("button", { className: "btn update-item", type: "button", textContent: "Update" });
  const updatePick = el("select", { className: "mood-pick", ariaLabel: "The mood to update" });
  const updateRow = el("label", { className: "update-existing", hidden: true }, "Update existing: ", updatePick, " ", updateItem);
  const cancelButton = el("button", { className: "btn", type: "button", textContent: "Cancel", hidden: true });
  const status = el("span", { className: "mood-status" });
  // "+ OR…": a saved mood (or an empty one) added as one more (OR: stories in any of them).
  const another = el("select", { className: "another-mood", ariaLabel: "Add another mood" });
  const saveOptions = el("div", { className: "save-options", hidden: true });
  $("mood").replaceChildren(backRow, top, saveOptions, sections, el("div", { className: "mood-line" }, another, status));

  const setKey = (values: Iterable<string>) => [...values].sort().join("\n");
  const named = (kind: string) => (values: Set<string>) => list.moods.find((m) => m.parts.length === 1 && m.parts[0].kind === kind
    && !m.parts[0].negated && setKey(m.parts[0].values) === setKey(values))?.name ?? null;
  // A dropdown's shortcuts: the moods that are one clause of its kind (My Languages, My Sources), by name.
  const presets = (kind: string) => list.moods.filter((m) => m.parts.length === 1 && m.parts[0].kind === kind && !m.parts[0].negated)
    .map((m) => ({ name: m.name, values: m.parts[0].values }));
  // A clause pointing at a mood of one language, source or label clause (`mood:My Sources`): that
  // clause, shown as its kind's dropdown; null for any other clause.
  const pointsAt = (c: ClauseInfo): ClauseInfo | null => {
    if (c.kind !== "mood" || c.negated || c.values.length !== 1) return null;
    const m = moodOf(c.values[0]);
    const one = m && m.parts.length === 1 ? m.parts[0] : null;
    return one && !one.negated && SECTION[one.kind] ? one : null;
  };
  const choicesFor = (kind: string) => kind === "source"
    ? sourceList.map((x) => ({ value: x.source, name: x.source, group: x.language ? languageName(x.language) : "Language not declared" }))
    : kind === "language" ? languageList.map((c) => ({ value: c, name: languageName(c), group: "" })).sort((a, b) => a.name.localeCompare(b.name))
      : labelList.map((l) => ({ value: l, name: l, group: "" }));
  const withClause = (ts: Term[], i: number, c: ClauseInfo | null) =>
    c && c.values.length ? ts.map((t, j) => (j === i ? { type: "clause", clause: c } as Term : t)) : ts.filter((_t, j) => j !== i);

  function render() {
    renderBack();
    renderTop();
    renderSections();
  }
  // The box's one mood term (not one pointing at a mood of one clause, which shows as that clause), if any.
  const moodIndex = (ts: Term[]) => {
    const is = ts.flatMap((t, i) => (t.type === "clause" && t.clause.kind === "mood" && !t.clause.negated && !pointsAt(t.clause) ? [i] : []));
    return is.length === 1 ? is[0] : -1;
  };
  // The mood line, as before the box held the search: × (drop the mood, keep its clauses), "Mood:",
  // a dropdown of the saved moods showing the one the search is (else "Normal, changed", or that it
  // is none), and Save. Several moods: their names, "or" between.
  function renderTop() {
    const ts = terms(), rest = ts.filter((t) => t.type === "clause"); // the mood: the clauses, not the box's free text
    const i = moodIndex(ts), c = i >= 0 ? (ts[i] as { clause: ClauseInfo }).clause : null;
    if (!rest.length) {
      top.replaceChildren(el("span", { className: "stat", textContent: ts.length ? "No mood: just the search." : "Showing every story. Filter by searching, or choose a mood with +." }));
      renderStatus();
      return;
    }
    const alts = alternatives(ts);
    if (alts.length > 1) { // several moods (OR between): each by its name, else what it is, with ×
      const items: (HTMLElement | string)[] = [];
      alts.forEach((a, n) => {
        const own = ts.slice(a.from, a.to).filter((t) => t.type === "clause") as { clause: ClauseInfo }[];
        const one = own.length === 1 && own[0].clause.kind === "mood" && own[0].clause.values.length === 1 ? moodOf(own[0].clause.values[0]) : null;
        const name = one ? one.name : `(${own.map((t) => clauseBrief(t.clause)).join(" and ") || "empty"})`;
        const x = el("button", { className: "remove", type: "button", textContent: "×", title: `Remove ${name}` });
        x.addEventListener("click", () => { // the mood and the OR before it (the first: the one after it)
          const cut = n ? { from: a.from - 1, to: a.to } : { from: a.from, to: a.to + 1 };
          setTerms([...ts.slice(0, cut.from), ...ts.slice(cut.to)].filter((t, k, all) => !(t.type === "or" && (k === 0 || k === all.length - 1))));
        });
        if (n) items.push(el("span", { className: "or", textContent: " or " }));
        items.push(el("span", { className: "chip", title: name }, x, name.length > 40 ? `${name.slice(0, 39)}…` : name));
      });
      top.replaceChildren(el("span", { className: "field-label", textContent: "Moods:" }), ...items, saveButton);
      renderStatus();
      return;
    }
    if (c && c.values.length > 1) { // several moods: any of them
      const items: (HTMLElement | string)[] = [];
      c.values.forEach((v, j) => {
        const x = el("button", { className: "remove", type: "button", textContent: "×", title: `Remove ${moodOf(v)?.name ?? v}` });
        x.addEventListener("click", () => setTerms(withClause(ts, i, { ...c, values: c.values.filter((_v, k) => k !== j) })));
        if (j) items.push(el("span", { className: "or", textContent: " or " }));
        items.push(el("span", { className: "chip" }, x, moodOf(v)?.name ?? v));
      });
      const clearAll = el("button", { className: "remove", type: "button", textContent: "×", title: "Clear the moods" });
      clearAll.addEventListener("click", () => setTerms(withClause(ts, i, null)));
      top.replaceChildren(clearAll, el("span", { className: "field-label", textContent: "Moods:" }), ...items, saveButton);
      renderStatus();
      return;
    }
    const m = matching ? list.moods.find((x) => x.key === matching) : null;
    const base = c ? moodOf(c.values[0]) : expanded ? list.moods.find((x) => x.key === expanded) : null;
    const pick = el("select", { className: "mood-pick", ariaLabel: "Mood" },
      ...(m ? [] : [el("option", { value: "", textContent: base ? `${base.name}, changed` : "Changed", selected: true, disabled: true })]),
      ...[...list.moods].sort((a, b) => Number(b.key === list.default) - Number(a.key === list.default)).map((x) =>
        el("option", { value: x.key, selected: m?.key === x.key,
          textContent: `${x.watched ? "👁 " : ""}${x.name}${x.public ? " (public)" : ""}${x.key === list.default ? " (default)" : ""}` })),
      el("option", { value: "*", textContent: "Every story (no mood)" }));
    pick.addEventListener("change", () => { // the search becomes that mood (the box's words and entity stay)
      const keep = terms().filter((t) => t.type !== "clause");
      expanded = "";
      const next = list.moods.find((x) => x.key === pick.value);
      setTerms(next ? [moodTerm(typedMood(next)), ...keep] : keep);
    });
    const moodless = !m && !base;
    // A saved mood: an eye to watch it (blue while watched): new stories it lets in are announced.
    const eye = m ? el("button", { className: "btn watch", type: "button", ariaPressed: String(m.watched),
      title: m.watched ? `Watching ${m.name}: new stories are announced. Click to stop` : `Watch ${m.name}: announce new stories it lets in` }) : null;
    if (eye) eye.innerHTML = EYE_ICON;
    eye?.addEventListener("click", async () => {
      const resp = await fetch("/api/watches", { method: "POST", body: new URLSearchParams({ action: m!.watched ? "unwatch" : "watch", key: m!.key }) }).catch(() => null);
      if (!resp?.ok) return;
      m!.watched = !m!.watched;
      render();
      showWatchNews(await postReply("/api/watches", resp));
    });
    top.replaceChildren(el("span", { className: "field-label", textContent: "Mood:" }),
      moodless ? el("span", { className: "stat", textContent: "(currently moodless, alas)" }) : pick, ...(eye ? [eye] : []), saveButton);
    renderStatus();
  }
  // The terms with the mood term at i as that mood's clauses.
  const expandAt = (ts: Term[], i: number): Term[] => {
    const m = moodOf((ts[i] as { clause: ClauseInfo }).clause.values[0]);
    return m ? [...ts.slice(0, i), ...m.parts.map((p): Term => ({ type: "clause", clause: { ...p, values: [...p.values] } })), ...ts.slice(i + 1)] : ts;
  };
  // The sections: the mood's clauses (as it is saved), then the box's other clauses, each a row:
  // a language, source or label clause as that kind's dropdown, others as text; × removes it.
  // Changing one of the mood's puts its clauses in the box in its place (it's "changed" now).
  function renderSections() {
    const ts = terms(), mi = moodIndex(ts);
    const mood = mi >= 0 && (ts[mi] as { clause: ClauseInfo }).clause.values.length === 1 ? moodOf((ts[mi] as { clause: ClauseInfo }).clause.values[0]) : null;
    const row = (c: ClauseInfo, edit: (next: ClauseInfo | null) => void): HTMLElement => {
      const remove = el("button", { className: "remove", type: "button", textContent: "×", title: "Remove this clause" });
      remove.addEventListener("click", () => edit(null));
      const shown = pointsAt(c) ?? c; // a clause pointing at My Sources shows as the Sources dropdown
      // Languages and sources may be negated: none of them (a "not" toggle beside the dropdown).
      const negatable = shown.kind === "language" || shown.kind === "source";
      if (SECTION[shown.kind] && (!shown.negated || negatable)) {
        const picker = el("div");
        let values = shown.values, negated = shown.negated;
        // The values of a mood of one clause (My Sources): that mood, so it follows it (not when negated).
        const next = (): ClauseInfo | null => {
          const p = presets(shown.kind).find((x) => setKey(x.values) === setKey(values));
          const own = !negated && p && list.moods.find((m) => m.name === p.name && m.parts.length === 1);
          return !values.length ? null : own ? { kind: "mood", values: [typedMood(own)], negated: false } : { kind: shown.kind, values, negated };
        };
        multiPicker(picker, () => {}, choicesFor(shown.kind), shown.values, `Any ${shown.kind}`, shown.kind, named(shown.kind), presets(shown.kind), (chosen) => {
          values = chosen;
          quiet = values.length > 0;
          edit(next());
        });
        // not: a toggle before the dropdown.
        const not = notToggle(negated, `None of these ${shown.kind}s`, (on) => { negated = on; if (values.length) edit(next()); });
        const holder = negatable ? el("div", { className: "negatable" }, not, picker) : picker;
        return el("div", { className: "mood-section" }, remove, el("span", { className: "field-label", textContent: SECTION[shown.kind] }), holder);
      }
      if (c.kind === "entity") return el("div", { className: "mood-section" }, remove, el("span", { className: "field-label", textContent: c.negated ? "Not entities:" : "Entities:" }),
        el("span", { className: "chip", textContent: c.values.map((v) => entityNames.get(v) || v).join(" or ") }));
      return el("div", { className: "mood-section" }, remove, el("span", { className: "field-label", textContent: c.kind === "text" ? "Must contain:" : "Also" }),
        el("span", { className: "chip", textContent: clauseChipText(clauseText(c)) }));
    };
    // Several moods (OR between): each one's rows in turn, "or" between them.
    const alts = alternatives(ts), single = alts.length === 1;
    const termRows = (t: Term, i: number): HTMLElement[] => {
      if (t.type !== "clause") return [];
      const c = t.clause, isMood = c.kind === "mood" && !c.negated && !pointsAt(c);
      const m = isMood && c.values.length === 1 ? moodOf(c.values[0]) : null;
      if (single ? i === mi : m) { // a mood: its clauses; changing one puts them in its place, changed
        const shown = single ? mood : m;
        if (!shown) return [];
        return shown.parts.map((p, j) => row(p, (next) => {
          if (!shown.public) expanded = shown.key;
          const now = terms();
          const parts = shown.parts.flatMap((q, k): Term[] => (k !== j ? [{ type: "clause", clause: { ...q, values: [...q.values] } }] : next ? [{ type: "clause", clause: next }] : []));
          setTerms([...now.slice(0, i), ...parts, ...now.slice(i + 1)]); // redrawn: its rows are the box's clauses now
        }));
      }
      if (single && isMood) return []; // several moods in one: on the mood line
      return [row(c, (next) => { const keepQuiet = quiet; setTerms(withClause(terms(), i, next), !keepQuiet); })];
    };
    // Each mood's rows under its name (several: so it's clear whose they are).
    // Each mood's heading: its name, Edit (or "Editing" for the one being edited: one at a time) and,
    // if it isn't saved, Save (names and saves just this one).
    const editing = current(ts);
    const heading = (a: { from: number; to: number }, n: number) => {
      const own = ts.slice(a.from, a.to).filter((t) => t.type === "clause") as { clause: ClauseInfo }[];
      const one = own.length === 1 && own[0].clause.kind === "mood" && own[0].clause.values.length === 1 ? moodOf(own[0].clause.values[0]) : null;
      const now = !single && a.from === editing.from && a.to === editing.to;
      // Saved as it is: its name. Else (a mood changed, or none): unsaved, in red, with Save.
      const savedAs = one ?? (single && matching ? list.moods.find((x) => x.key === matching) ?? null : null);
      const base = single && !savedAs && expanded ? list.moods.find((x) => x.key === expanded) : null;
      const none = !own.length && single; // no mood at all: every story, Edit to add one
      const name = savedAs ? savedAs.name : base ? `${base.name}, changed` : none ? "No mood" : "Unsaved mood";
      const save = savedAs || none ? "" : el("button", { className: "btn", type: "button", textContent: "Save", disabled: !own.length,
        title: own.length ? "Save this mood under a name" : "Nothing in it to save yet" });
      if (save) save.addEventListener("click", () => openSaving(single ? null : a));
      // ×: the mood out of the search (its clauses, and the OR before it; the first: the one after).
      const x = el("button", { className: "remove", type: "button", textContent: "×", title: `Remove ${name} from the search`, hidden: none });
      x.addEventListener("click", () => {
        const cut = n ? { from: a.from - 1, to: a.to } : { from: a.from, to: alts.length > 1 ? a.to + 1 : a.to };
        const keep = ts.slice(cut.from, cut.to).filter((t) => t.type !== "clause" && t.type !== "or"); // its words and entity stay
        if (n <= Math.min(editingMood, alts.length - 1) && editingMood > 0) editingMood = Math.min(editingMood, alts.length - 1) - (n < Math.min(editingMood, alts.length - 1) ? 1 : 0);
        setTerms([...ts.slice(0, cut.from), ...keep, ...ts.slice(cut.to)]);
      });
      return el("div", { className: `mood-section mood-head${now ? " editing" : ""}` }, x,
        el("span", { className: "mood-head-name" }, el("b", { className: savedAs || none ? "" : "unsaved", textContent: name }), editPicker(ts, n), save));
    };
    // A mood not being edited: its rows as text.
    const readRows = (a: { from: number; to: number }): HTMLElement[] => ts.slice(a.from, a.to).flatMap((t): HTMLElement[] => {
      if (t.type !== "clause") return [];
      const c = t.clause, m = c.kind === "mood" && !c.negated && c.values.length === 1 && !pointsAt(c) ? moodOf(c.values[0]) : null;
      return (m ? m.parts : [c]).map((p) => el("div", { className: "mood-section read" }, el("span"),
        el("span", { className: "stat mood-read", textContent: clauseBrief(pointsAt(p) ? { ...p } : p) })));
    });
    sections.replaceChildren(...alts.flatMap((a, n) => [
      ...(n ? [el("div", { className: "mood-section mood-or" }, el("span"), el("span", { className: "field-label", textContent: "or" }))] : []),
      heading(a, n),
      ...(single || (a.from === editing.from && a.to === editing.to) ? ts.slice(a.from, a.to).flatMap((t, k) => termRows(t, a.from + k)) : readRows(a)),
      ...(!single && !ts.slice(a.from, a.to).some((t) => t.type === "clause")
        ? [emptyMoodRow()] : []),
    ]));
    const option = (value: string, text: string, title = "") => el("option", { value, textContent: text, title });
    const group = (label: string, options: HTMLOptionElement[]) => Object.assign(el("optgroup", {}, ...options), { label });
    another.replaceChildren(option("", "+ OR…"), option("*", "New Empty Mood", "A mood with nothing in it yet: + adds to it"),
      ...[...list.moods].sort((a, b) => Number(b.key === list.default) - Number(a.key === list.default)).map((m) =>
        option(m.key, `${m.name}${m.public ? " (public)" : ""}${m.key === list.default ? " (default)" : ""}`, m.clauses.join("\nand "))));
    void group;
  }
  // A mood's Edit: a picker of moods, labels, languages and sources, what the mood has ticked;
  // opening another mood's makes that one the mood being edited (one at a time).
  function editPicker(ts: Term[], n: number): HTMLElement {
    const root = el("div", { className: "mood-edit" });
    const had = currentValues(ts, alternatives(ts)[n]);
    multiPicker(root, () => {}, [
      ...[...list.moods].sort((a, b) => Number(b.key === list.default) - Number(a.key === list.default))
        .map((m) => ({ value: `mood:${m.key}`, name: `${m.name}${m.public ? " (public)" : ""}${m.key === list.default ? " (default)" : ""}`, group: "Moods" })),
      ...labelList.map((l) => ({ value: `label:${l}`, name: l, group: "Labels" })),
      ...choicesFor("language").map((x) => ({ value: `language:${x.value}`, name: x.name, group: "Languages" })),
      ...sourceList.map((x) => ({ value: `source:${x.source}`, name: x.source, group: "Sources" })),
    ], [...had], "Edit", "item", () => "Edit", [], (values) => editCurrent(had, new Set(values)));
    root.addEventListener("click", (e) => { // another mood's: it's the one being edited now, its picker open
      if (alternatives(terms()).length < 2 || Math.min(editingMood, alternatives(terms()).length - 1) === n) return;
      e.stopPropagation();
      editingMood = n;
      render();
      sections.querySelectorAll<HTMLElement>(".mood-edit")[n]?.querySelector<HTMLButtonElement>(":scope > .btn")?.click();
    }, true);
    return root;
  }
  // An empty mood (New Empty Mood) says so; "+ Edit this Mood" edits it (the current, last, mood).
  const emptyMoodRow = (): HTMLElement =>
    el("div", { className: "mood-section" }, el("span"), el("div", { className: "mood-empty" }, el("span", { className: "stat", textContent: "This mood is empty." })));
  // "+ Edit this Mood" (and the Sources tab's +): ticking a label, language or source the current
  // (last) mood has no clause of puts one in it; a language it has (itself or through its moods)
  // widens the search's languages there; a label or source it has would only widen that clause, so
  // it starts a new mood after the last (OR: stories in either), once asked. A mood of one clause
  // (My Sources) goes as that clause would; another mood, as a new mood once asked. Unticking takes
  // the value out of the current mood. Moods in the way are put in the box as their clauses
  // ("Normal, changed"): no saved mood changes.
  // The mood being edited (several moods: one at a time, chosen with its Edit; at first and after
  // adding one, the last).
  let editingMood = Infinity;
  const current = (ts: Term[]) => { const alts = alternatives(ts); return alts[Math.min(editingMood, alts.length - 1)]; };
  // The terms with term put at the end of the mood being edited.
  const intoCurrent = (ts: Term[], term: Term): Term[] => { const a = current(ts); return [...ts.slice(0, a.to), term, ...ts.slice(a.to)]; };
  function lastMood(ts: Term[]): ClauseInfo[] {
    const a = current(ts);
    return ts.slice(a.from, a.to).flatMap((t) => (t.type === "clause" && !t.clause.negated ? [t.clause] : []));
  }
  // The kinds a clause holds, through the moods it names (Normal → My Languages → language).
  const kindsOf = (c: ClauseInfo, depth = 0): string[] => {
    const one = pointsAt(c);
    if (one) return [one.kind];
    if (c.kind === "mood" && depth < 8) return c.values.flatMap((v) => moodOf(v)?.parts.filter((p) => !p.negated).flatMap((p) => kindsOf(p, depth + 1)) ?? []);
    return [c.kind];
  };
  // A clause's values of a kind, through the moods it names.
  const valuesOf = (c: ClauseInfo, kind: string, depth = 0): string[] => {
    if (c.negated) return [];
    if (c.kind === kind) return c.values;
    if (c.kind === "mood" && depth < 8) return c.values.flatMap((v) => moodOf(v)?.parts.flatMap((p) => valuesOf(p, kind, depth + 1)) ?? []);
    return [];
  };
  // What the current mood has, as the picker's values: its moods (named in it), labels, languages, sources.
  function currentValues(ts: Term[], a = current(ts)): Set<string> {
    const out = new Set<string>();
    for (const c of ts.slice(a.from, a.to).flatMap((t) => (t.type === "clause" && !t.clause.negated ? [t.clause] : []))) {
      if (c.kind === "mood") for (const v of c.values) { const m = moodOf(v); if (m) out.add(`mood:${m.key}`); }
      for (const kind of ["label", "language", "source"]) for (const v of valuesOf(c, kind)) out.add(`${kind}:${v}`);
    }
    return out;
  }
  // The terms with the current mood's clause of kind holding value (where), changed by change(values);
  // a mood in the way is put in its place as its clauses first. null: no such clause.
  function editKind(ts: Term[], kind: string, where: (c: ClauseInfo) => boolean, change: (values: string[]) => string[]): Term[] | null {
    for (let step = 0; step < 8; step++) {
      const a = current(ts);
      const i = ts.findIndex((t, k) => k >= a.from && k < a.to && t.type === "clause" && !t.clause.negated && kindsOf(t.clause).includes(kind) && where(t.clause));
      if (i < 0) return null;
      const c = (ts[i] as { clause: ClauseInfo }).clause, one = pointsAt(c);
      if (c.kind === kind || one) {
        const values = change((one ?? c).values);
        return withClause(ts, i, values.length ? { kind, values, negated: false } : null);
      }
      const m = c.values.length === 1 ? moodOf(c.values[0]) : null;
      if (!m) return null;
      if (!m.public && !expanded) expanded = m.key;
      ts = expandAt(ts, i);
    }
    return null;
  }
  const asNewMood = (ts: Term[], term: Term, what: string): Term[] => {
    if (!ts.some((t) => t.type === "clause")) return [...ts, term];
    if (!confirm(`${what}: add it as a new mood? The search would then show stories in your current mood or in ${what}.`)) return ts;
    editingMood = Infinity; // the new one, last
    return [...ts, { type: "or" }, term];
  };
  function addValue(ts: Term[], kind: string, value: string): Term[] {
    if (kind === "mood") {
      const m = list.moods.find((x) => x.key === value);
      if (!m) return ts;
      const term = moodTerm(typedMood(m)), one = pointsAt((term as { clause: ClauseInfo }).clause);
      if (one && !lastMood(ts).some((c) => kindsOf(c).includes(one.kind))) return intoCurrent(ts, term);
      return asNewMood(ts, term, `the mood ${m.name}`);
    }
    const term: Term = { type: "clause", clause: { kind, values: [value], negated: false } };
    if (!lastMood(ts).some((c) => kindsOf(c).includes(kind))) return intoCurrent(ts, term);
    if (kind === "language") return editKind(ts, kind, () => true, (v) => (v.includes(value) ? v : [...v, value])) ?? intoCurrent(ts, term);
    return asNewMood(ts, term, `${SECTION[kind] ?? kind}: ${value}`);
  }
  function removeValue(ts: Term[], kind: string, value: string): Term[] {
    if (kind === "mood") { // the current mood's term naming it
      const a = current(ts);
      const i = ts.findIndex((t, k) => k >= a.from && k < a.to && t.type === "clause" && t.clause.kind === "mood" && t.clause.values.some((v) => moodOf(v)?.key === value));
      if (i < 0) return ts;
      const c = (ts[i] as { clause: ClauseInfo }).clause;
      return withClause(ts, i, { ...c, values: c.values.filter((v) => moodOf(v)?.key !== value) });
    }
    return editKind(ts, kind, (c) => valuesOf(c, kind).includes(value), (v) => v.filter((x) => x !== value)) ?? ts;
  }
  // The picker's ticks against what the current mood had: each added and taken out, in one change.
  function editCurrent(had: Set<string>, now: Set<string>) {
    let ts = terms();
    for (const v of had) if (!now.has(v)) { const [kind, ...rest] = v.split(":"); ts = removeValue(ts, kind, rest.join(":")); }
    for (const v of now) if (!had.has(v)) { const [kind, ...rest] = v.split(":"); ts = addValue(ts, kind, rest.join(":")); }
    setTerms(ts);
  }
  function addClause(kind: string, values: string[]) {
    let ts = terms();
    for (const v of values) ts = addValue(ts, kind, v);
    setTerms(ts);
  }
  another.addEventListener("change", () => {
    const m = list.moods.find((x) => x.key === another.value), empty = another.value === "*";
    another.value = "";
    const ts = terms();
    // An empty one: an OR with nothing after it yet (it counts once + gives it a clause).
    editingMood = Infinity; // the one added, last
    if (empty) return setTerms(ts.some((t) => t.type === "clause") ? [...ts, { type: "or" }] : ts);
    if (!m) return;
    setTerms(ts.some((t) => t.type === "clause") ? [...ts, { type: "or" }, moodTerm(typedMood(m))] : [...ts, moodTerm(typedMood(m))]);
  });

  function renderStatus() {
    const isSaved = Boolean(matching) || !terms().some((t) => t.type === "clause");
    if (isSaved && saving()) closeSaving();
    saveButton.hidden = isSaved || saving();
    saveButton.title = "Save this search as a mood of yours";
    if (!status.classList.contains("flash")) status.textContent = "";
    // The box's hint: the mood the search is, or that it's an unsaved one (that part in dim red).
    const unsaved = !isSaved && !searchLanguage();
    if (inBox) $("search").dataset.placeholder = searchLanguage() ? "Search: words, or lang:fr, source:…, mood:…, #label"
      : matching ? `Search; Mood: ${names.get(matching) ?? matching}` : unsaved ? "Search; " : "Search";
    if (inBox) $("search").dataset.placeholderNote = unsaved ? "Unsaved mood" : "";
  }
  // Whether the search's mood (its clauses: the box's free text is search, not mood) is a saved
  // one (the stories are the same either way, so no onChange).
  async function refresh() {
    applyMoods(await getJson("/api/moods", addSearch(new URLSearchParams(), false)));
  }
  function applyMoods(next: GetApi["/api/moods"]) {
    matching = next.matching;
    list.moods = next.moods;
    for (const [id, label] of Object.entries(next.entity_labels)) entityNames.set(id, label);
    list.default = defaultKey = next.default;
    list.available_features = next.available_features;
    for (const m of next.moods) names.set(m.key, m.name);
    renderBack();
    renderTop();
  }

  // Saving: Update existing: [one of your moods] (the closest to the search chosen at first), New
  // Mood: [name] (Enter saves it), Cancel (or Escape).
  const saving = () => !cancelButton.hidden;
  // Updating: the moods using it (keep), the moods holding a copy of it (adopt), and the moods its
  // clauses are near (also: such a mood updated to the clause, which then points at it).
  const keepBox = el("div", { className: "follow" }), adoptBox = el("div", { className: "follow" }), nearBox = el("div", { className: "follow near-moods" });
  const follow = el("div", { hidden: true }, keepBox, adoptBox, nearBox);
  saveOptions.append(updateRow, follow, newMood, cancelButton);
  const kept = () => [...keepBox.querySelectorAll<HTMLInputElement>("input:not(:checked)")].map((b) => b.value);
  const adopted = () => [...adoptBox.querySelectorAll<HTMLInputElement>("input:checked")].map((b) => b.value);
  // What clauses let in, as kind:value literals through the moods they name (for closeness).
  const literals = (clauses: ClauseInfo[]): Set<string> => new Set(clauses.flatMap((c) =>
    ["label", "language", "source", "text"].flatMap((kind) => valuesOf(c, kind).map((v) => `${c.negated ? "-" : ""}${kind}:${v}`))));
  // Your moods, the closest to the search first: most literals shared over all either has (Jaccard);
  // a tie goes to the mood last expanded.
  const closest = (): MoodInfo[] => {
    const want = literals(lastMood(terms()));
    const score = (m: MoodInfo) => {
      const have = literals(m.parts);
      const both = [...want].filter((x) => have.has(x)).length, either = new Set([...want, ...have]).size;
      return either ? both / either : 0;
    };
    return list.moods.filter((m) => !m.public).map((m) => ({ m, s: score(m) + (m.key === expanded ? 1e-6 : 0) }))
      .sort((a, b) => b.s - a.s || a.m.name.localeCompare(b.m.name)).map((x) => x.m);
  };
  const target = (): MoodInfo | null => (alternatives(terms()).length > 1 ? null // several moods: save each first
    : list.moods.find((m) => m.key === updatePick.value) ?? null);
  const tick = (value: string, checked: boolean, text: string) => el("label", {}, el("input", { type: "checkbox", value, checked }), ` ${text}`);
  // A mood of one language, source or label clause (My Sources): its clause; else null.
  const oneClause = (m: MoodInfo) => (m.parts.length === 1 && !m.parts[0].negated && SECTION[m.parts[0].kind] ? m.parts[0] : null);
  // The search's clauses near another mood (none naming one exactly), each with the nearest: by index in asSaved(m).
  const nearOf = (m: MoodInfo) => (oneClause(m) ? [] : asSaved(m).flatMap((t, i) => {
    if (t.type !== "clause" || t.clause.negated || named(t.clause.kind)(new Set(t.clause.values))) return [];
    const near = nearMoods(t.clause.kind, t.clause.values, list.moods, m.key)[0];
    return near ? [{ i, near }] : [];
  }));
  // Updating a mood: the moods using it, which follow (ticked) or keep what it was; the moods holding
  // a copy of it (My Sources' sources as their own), offered to follow it too; and the moods its
  // clauses are near, offered updated to them (ticked).
  function showFollow() {
    const m = target(), users = m?.used_by ?? [], one = m ? oneClause(m) : null;
    const copies = one ? list.moods.filter((x) => !x.public && x.key !== m!.key && x.parts.some((p) => !p.negated && p.kind === one.kind
      && setKey(p.values) === setKey(one.values))) : [];
    const near = m ? nearOf(m) : [];
    keepBox.replaceChildren(...(users.length ? [el("span", { textContent: `Also change, as they use "${m?.name}":` }),
      ...users.map((k) => tick(k, true, names.get(k) ?? k))] : []));
    adoptBox.replaceChildren(...(copies.length ? [el("span", { textContent: `Also update, as their ${SECTION[one!.kind]} were the same as "${m?.name}":` }),
      ...copies.map((x) => tick(x.key, true, x.name))] : []));
    nearBox.replaceChildren(...near.map(({ i, near: n }) => {
      return tick(`${i}\n${n.mood.key}`, true, `Also update ${n.mood.name} (currently ${countOf(n.mood.parts[0].kind, n.mood.parts[0].values.length)}) by ${updateText(n)}`);
    }));
    follow.hidden = updateRow.hidden || !(users.length || copies.length || near.length);
  }
  // The ticked near moods, each "KEY\nCLAUSE": updated to the clause (still near, in case the search changed).
  const alsoUpdated = (m: MoodInfo): string[] => {
    const ts = asSaved(m), still = nearOf(m);
    return [...nearBox.querySelectorAll<HTMLInputElement>("input:checked")].flatMap((b) => {
      const [i, key] = b.value.split("\n"), n = still.find((x) => x.i === Number(i) && x.near.mood.key === key), t = n && ts[n.i];
      return t && t.type === "clause" ? [`${key}\n${clauseText(t.clause)}`] : [];
    });
  };
  updatePick.addEventListener("change", showFollow);
  // The search to save as `m`: its mood term naming m (if any) as m's clauses.
  const asSaved = (m: MoodInfo): Term[] => terms().flatMap((t): Term[] => (t.type === "clause" && t.clause.kind === "mood" && !t.clause.negated
    && t.clause.values.length === 1 && moodOf(t.clause.values[0])?.key === m.key ? m.parts.map((p) => ({ type: "clause", clause: p })) : [t]));
  const params = (ts: Term[], extra: Record<string, string>) => {
    const p = new URLSearchParams({ ...extra, mood: "" });
    for (const t of ts) {
      if (t.type === "clause") p.append("clause", clauseText(t.clause));
      else if (t.type === "entity") p.append("entity", t.id); // a saved mood keeps them (an entity clause)
    }
    return p;
  };
  let savingAlt: { from: number; to: number } | null = null; // saving one mood of several: its terms
  function openSaving(alt: { from: number; to: number } | null = null) {
    savingAlt = alt;
    const own = alt || alternatives(terms()).length > 1 ? [] : closest();
    updatePick.replaceChildren(...own.map((m) => el("option", { value: m.key, textContent: m.name })));
    updateRow.hidden = !own.length;
    showFollow();
    saveOptions.hidden = false;
    saveButton.hidden = true;
    newMood.hidden = false;
    cancelButton.hidden = false;
    naming.focus();
  }
  const mood_name = (n: string) => n.split(/\s+/).filter(Boolean).join(" "); // as the server stores it
  function closeSaving() {
    savingAlt = null;
    updateRow.hidden = newMood.hidden = cancelButton.hidden = saveOptions.hidden = follow.hidden = true;
    naming.value = "";
    renderStatus();
  }
  async function saved(resp: Response) {
    if (!resp.ok) { status.textContent = (await resp.text()).trim(); return; }
    const reply = await postReply("/api/moods", resp);
    list.moods = reply.moods;
    for (const [id, label] of Object.entries(reply.entity_labels)) entityNames.set(id, label);
    list.default = defaultKey = reply.default;
    list.available_features = reply.available_features;
    for (const m of reply.moods) names.set(m.key, m.name);
    matching = reply.matching;
    expanded = "";
    closeSaving();
    const m = list.moods.find((x) => x.key === matching); // the search is now that mood
    // The search is now that mood; its entities stay in the box unless the mood holds them now.
    if (m) setTerms([...(m.parts.some((p) => p.kind === "entity") ? [] : terms().filter(isEntity)), moodTerm(typedMood(m))]);
    else render();
  }
  saveButton.addEventListener("click", () => openSaving());
  naming.addEventListener("keydown", async (e) => {
    if (e.key !== "Enter" || !naming.value.trim()) return;
    if (savingAlt) { // just that mood: saved, then named in its place
      const alt = savingAlt, ts = terms(), name = naming.value;
      const resp = await fetch("/api/moods", { method: "POST", body: params(ts.slice(alt.from, alt.to), { action: "save-search", name }) });
      if (!resp.ok) { status.textContent = (await resp.text()).trim(); return; }
      const reply = await postReply("/api/moods", resp);
      list.moods = reply.moods;
      for (const [id, label] of Object.entries(reply.entity_labels)) entityNames.set(id, label);
      for (const m of reply.moods) names.set(m.key, m.name);
      closeSaving();
      const m = list.moods.find((x) => !x.public && x.name === mood_name(name));
      setTerms([...ts.slice(0, alt.from), ...ts.slice(alt.from, alt.to).filter((t) => t.type !== "clause"), ...(m ? [moodTerm(typedMood(m))] : []), ...ts.slice(alt.to)]);
      return;
    }
    await saved(await fetch("/api/moods", { method: "POST", body: params(terms(), { action: "save-search", name: naming.value }) }));
  });
  updateItem.addEventListener("click", async () => {
    const m = target();
    if (!m) return;
    const body = params(asSaved(m), { action: "update-search", key: m.key });
    for (const x of alsoUpdated(m)) body.append("also", x);
    for (const k of kept()) body.append("keep", k);
    for (const k of adopted()) body.append("adopt", k);
    await saved(await fetch("/api/moods", { method: "POST", body }));
  });
  cancelButton.addEventListener("click", closeSaving);
  // Escape while saving ends just that, before the filter box sees it (it would close).
  document.addEventListener("keydown", (e) => {
    if (e.key === "Escape" && saving()) { e.stopPropagation(); closeSaving(); }
  }, true);

  // "And…" beside the box: its words and #labels become a clause of their own.
  if (inBox) {
    const and = el("button", { className: "btn and-button", type: "button", textContent: "And…",
      title: "Make the box's words a clause of their own (every clause must hold)" });
    const syncAnd = () => { and.disabled = !textOf(terms()); };
    and.addEventListener("click", () => {
      const ts = terms(), words = ts.filter((t) => t.type === "word" || t.type === "tag");
      if (!words.length) return;
      const values = words.map((t) => (t.type === "word" ? t.text : `label:${(t as { label: string }).label}`));
      setTerms([...ts.filter((t) => t.type !== "word" && t.type !== "tag"), { type: "clause", clause: { kind: "text", values, negated: false } }]);
    });
    $("search").addEventListener("input", syncAnd);
    syncAnd();
    $("search").parentElement!.after(and);
    wireBox();
  }

  render();
  if (inBox) refresh(); // the first ask went out before the box held the URL's search
  if (cachedAll) { // the server's lists, once here, quietly in place of the cached ones (with a box, refresh asks anew)
    const quiet = () => { /* offline or signed out: the cached lists stay */ };
    moodsGot.fresh.then((f) => { if (!inBox && f.raw !== moodsGot.cached!.raw) applyMoods(f.data); }, quiet);
    sourcesGot.fresh.then((f) => { sourceList = f.data; }, quiet);
    languagesGot.fresh.then((f) => { languageList = f.data; }, quiet);
    labelsGot.fresh.then((f) => { labelList = f.data; }, quiet);
  }
  return {
    refresh,
    widen: (ts: Term[], kind: string, values: string[]): Term[] =>
      editKind(ts, kind, () => true, (vs) => [...new Set([...vs, ...values])]) ?? [...ts, { type: "clause", clause: { kind, values, negated: false } }],
    addSource: (source: string) => {
      const ts = terms();
      const i = ts.findIndex((t) => t.type === "clause" && t.clause.kind === "source" && !t.clause.negated);
      if (i < 0) return addClause("source", [source]);
      const c = (ts[i] as { clause: ClauseInfo }).clause;
      setTerms(withClause(ts, i, { ...c, values: [...new Set([...c.values, source])] }));
    },
    summary: () => (matching ? `Mood: ${names.get(matching) ?? matching}` : "Not a saved mood"),
    matching: () => matching,
  };
}

// A clause from its text (as format_clause writes it): `not`, its kind, its values (| between, "quoted").
function parseClause(text: string): ClauseInfo {
  const m = /^(not )?(\w+) (.*)$/.exec(text.trim());
  if (!m) return { kind: "text", values: [text], negated: false };
  const values = (m[3].match(/"(?:[^"\\]|\\.)*"|[^|]+/g) ?? []).map((v) => v.trim()).filter((v) => v && v !== "|")
    .map((v) => (v.startsWith('"') ? v.slice(1, -1).replace(/\\"/g, '"') : v));
  return { kind: m[2], values, negated: Boolean(m[1]) };
}

export interface Picker { selected: () => string[]; add: (value: string) => void; set: (values: string[]) => void }

// Open multi-pickers, last on top. Escape (capture) closes only the top one so the filter box
// does not also shrink on the same keypress; the filter panel dims everything but the open picker.
const openPickers: { root: HTMLElement; close: () => void }[] = [];

function syncFilterPicking() {
  for (const panel of document.querySelectorAll(".filter-panel")) {
    panel.classList.toggle("picking", Boolean(panel.querySelector(".picker.open")));
  }
}

function setPickerOpen(root: HTMLElement, close: () => void, want: boolean) {
  const i = openPickers.findIndex((p) => p.root === root);
  if (want) {
    if (i < 0) openPickers.push({ root, close });
    else openPickers[i] = { root, close };
    root.classList.add("open");
  } else {
    if (i >= 0) openPickers.splice(i, 1);
    root.classList.remove("open");
  }
  syncFilterPicking();
}

document.addEventListener("keydown", (e) => {
  if (e.key !== "Escape" || !openPickers.length) return;
  e.preventDefault();
  e.stopImmediatePropagation();
  openPickers[openPickers.length - 1].close();
}, true);

// A multi-select dropdown inside `root` over `choices` (grouped under `group` headings when given),
// with a filter and "Only this", and a group chosen as a whole by a box before its name (ticked, mixed or
// not). Nothing chosen: `everything`; a choice `named` names (a mood's): that name. onChange() after the
// user stops toggling. inline: the list always open in root, no button.
// A choice's rank, when given, orders it within its group before its name does. off: listed last, below a
// rule, dimmed and not choosable. tip: a choice's tooltip. groupings: ways to group the choices, chosen
// by a select beside the filter (the first is the one at first): each a choice's group by its value, "" for none.
export function multiPicker(root: HTMLElement, onChange: () => void, choices: { value: string; name: string; group: string; rank?: number; off?: boolean; tip?: string }[],
  initial: string[], everything: string, noun: string, named: (values: Set<string>) => string | null = () => null,
  presets: { name: string; values: string[] }[] = [], onValues: (values: string[]) => void = () => {}, inline = false,
  groupings: { value: string; label: string; group: (value: string) => string }[] = []): Picker {
  // Chosen values the list lacks (a source with no stories now, say) stay chosen, listed apart.
  const listed = new Set(choices.map((c) => c.value));
  choices = [...choices.map((c) => ({ ...c })), ...initial.filter((v) => !listed.has(v)).map((v) => ({ value: v, name: v, group: "Not in the list" }))];
  const known = new Set(choices.map((c) => c.value));
  let selected = new Set(initial.filter((v) => known.has(v)));
  const label = el("span");
  const button = el("button", { className: "btn", type: "button", ariaHasPopup: "true", ariaExpanded: "false" }, label, el("small", { textContent: "⌄" }));
  const nouns = noun.endsWith("y") ? `${noun.slice(0, -1)}ies` : `${noun}s`; // entity: entities
  const filter = el("input", { type: "search", placeholder: `Filter ${nouns}`, ariaLabel: `Filter ${nouns}` });
  const clear = el("button", { className: "btn", type: "button", textContent: "Clear", title: `Clear (none chosen: ${everything.toLowerCase()})` });
  // Show all, only the chosen, or only the others.
  let show: "all" | "in" | "out" = "all";
  const shows = ([["all", "All"], ["in", "Selected"], ["out", "Not selected"]] as const).map(([value, text]) => {
    const b = el("button", { className: "btn", type: "button", textContent: text });
    b.addEventListener("click", () => { show = value; render(); });
    return [value, b] as const;
  });
  const showBar = el("div", { className: "show-bar" }, ...shows.map(([, b]) => b));
  const list = el("div", { className: "picker-list" });
  // Sources: the full editor (grouped by language or country) in a new tab, kept in step with this one.
  const newTab = el("button", { className: "btn", type: "button", textContent: "Edit in detail tab", title: "Edit these sources in a new tab", hidden: noun !== "source" || inline });
  newTab.addEventListener("click", () => openSourceEditor([...selected], (values) => { selected = new Set(values); changed(); }));
  // Grouped choices: each group collapsible, and icons to collapse or expand them all.
  const collapsed = new Set<string>(); // groups closed, while the picker lasts
  const iconButton = (d: string, title: string) => {
    const b = el("button", { className: "btn icon", type: "button", title, ariaLabel: title, hidden: !choices.some((c) => c.group) });
    b.innerHTML = `<svg viewBox="0 0 24 24" width="16" height="16" fill="currentColor" aria-hidden="true"><path d="${d}"/></svg>`;
    return b;
  };
  const collapseAll = iconButton("M7.1 2 6 3.1l6 6 6-6L16.9 2 12 6.9ZM12 14.9l-6 6L7.1 22l4.9-4.9 4.9 4.9 1.1-1.1Z", "Collapse all groups");
  const expandAll = iconButton("M12 22 6 16l1.1-1.1 4.9 4.9 4.9-4.9L18 16Zm-4.9-12.9L6 8l6-6 6 6-1.1 1.1L12 4.2Z", "Expand all groups");
  collapseAll.addEventListener("click", () => { for (const c of choices) if (c.group) collapsed.add(c.group); render(); });
  expandAll.addEventListener("click", () => { collapsed.clear(); render(); });
  const groupBy = el("select", { ariaLabel: `Group ${nouns} by`, hidden: !groupings.length },
    ...groupings.map((g) => el("option", { value: g.value, textContent: g.label })));
  groupBy.addEventListener("change", () => {
    const by = groupings.find((g) => g.value === groupBy.value)!;
    for (const c of choices) if (listed.has(c.value)) c.group = by.group(c.value);
    collapsed.clear();
    collapseAll.hidden = expandAll.hidden = !choices.some((c) => c.group);
    render();
  });
  const pop = el("div", { className: inline ? "picker-pop inline" : "picker-pop", hidden: !inline },
    el("div", { className: "picker-top" }, filter, groupBy, collapseAll, expandAll, clear, newTab), showBar, list);
  root.classList.add("picker");
  root.replaceChildren(...(inline ? [] : [button]), pop);
  let timer: number | undefined;
  const changed = () => { render(); clearTimeout(timer); timer = setTimeout(() => { onValues([...selected]); onChange(); }, 400); };
  function paint(filterText: string, showMode: typeof show) {
    const rows: HTMLElement[] = presets.map((p) => { // shortcuts first: choose exactly a mood's values
      const pick = el("button", { className: "preset", type: "button", textContent: p.name, title: `Choose exactly ${p.name}` });
      pick.addEventListener("click", (e) => { e.preventDefault(); e.stopPropagation(); selected = new Set(p.values); changed(); });
      return pick;
    });
    let group: string | null = null, holder: HTMLElement | null = null;
    for (const c of choices.filter((c) => (!filterText || c.name.toLowerCase().includes(filterText) || c.value.toLowerCase().includes(filterText)
      || c.group.toLowerCase().includes(filterText)) // a group's name finds all of it
      && (showMode === "all" || (showMode === "in") === selected.has(c.value)))
      .sort((a, b) => Number(Boolean(a.off)) - Number(Boolean(b.off)) || a.group.localeCompare(b.group)
        || (a.rank ?? 0) - (b.rank ?? 0) || a.name.localeCompare(b.name))) {
      if (c.off) { // the first one off: a rule above them
        if (!rows.some((r) => r.tagName === "HR")) rows.push(el("hr"));
        rows.push(el("label", { className: "off", title: c.tip ?? "" }, el("input", { type: "checkbox", disabled: true }), el("span", { textContent: c.name })));
        continue;
      }
      if (c.group && c.group !== group) { // a collapsible group, open unless closed (all open while filtering)
        const name = (group = c.group);
        const summary = el("summary", { textContent: name });
        // The whole group chosen or not at once, by a box before its name.
        const all = choices.filter((x) => x.group === name && !x.off).map((x) => x.value);
        const some = all.filter((v) => selected.has(v)).length;
        const box = el("input", { type: "checkbox", checked: some === all.length && some > 0, title: `All of ${name}` });
        box.indeterminate = some > 0 && some < all.length;
        box.addEventListener("change", () => { for (const v of all) box.checked ? selected.add(v) : selected.delete(v); changed(); });
        summary.prepend(box);
        const d = el("details", { className: "group", open: Boolean(filterText) || !collapsed.has(name) }, summary);
        d.addEventListener("toggle", () => { if (!filterText) d.open ? collapsed.delete(name) : collapsed.add(name); });
        rows.push(holder = d);
      }
      const box = el("input", { type: "checkbox", checked: selected.has(c.value) });
      box.addEventListener("change", () => { box.checked ? selected.add(c.value) : selected.delete(c.value); changed(); });
      const only = el("button", { className: "only", type: "button", textContent: "Only this", title: `Only ${c.name}` });
      only.addEventListener("click", (e) => { e.preventDefault(); selected = new Set([c.value]); changed(); });
      const row = el("label", { title: c.tip ?? "" }, box, el("span", { textContent: c.name }), only);
      if (holder && c.group) holder.append(row); else rows.push(row);
    }
    list.replaceChildren(...rows);
  }
  // All / Selected / Not selected is only useful when the full list scrolls; hide it when every
  // choice fits in the box (e.g. the Entities type picker).
  function syncShowBar() {
    if (pop.hidden) return;
    showBar.hidden = true;
    paint("", "all");
    const fits = list.scrollHeight <= list.clientHeight + 1;
    showBar.hidden = fits;
    if (fits) show = "all";
  }
  function render() {
    label.textContent = selected.size === 0 ? everything : named(selected)
      ?? (selected.size === 1 ? choices.find((c) => selected.has(c.value))!.name : `${selected.size} ${nouns}`);
    clear.disabled = selected.size === 0;
    for (const [value, b] of shows) b.setAttribute("aria-pressed", String(show === value));
    if (!pop.hidden) syncShowBar();
    paint(filter.value.trim().toLowerCase(), show);
  }
  // Kept on the screen: moved left if it would run off the right, its list shorter if off the bottom.
  function fit() {
    pop.style.left = "";
    list.style.maxHeight = "";
    const margin = 8, box = pop.getBoundingClientRect();
    if (box.right > innerWidth - margin) pop.style.left = `${Math.min(0, innerWidth - margin - box.right) + pop.offsetLeft}px`;
    const room = innerHeight - margin - list.getBoundingClientRect().top;
    if (list.getBoundingClientRect().bottom > innerHeight - margin) list.style.maxHeight = `${Math.max(120, room)}px`;
  }
  const open = (want: boolean) => {
    if (want === !pop.hidden) return;
    pop.hidden = !want;
    button.ariaExpanded = String(want);
    setPickerOpen(root, () => open(false), want);
    if (want) { render(); fit(); filter.focus(); }
  };
  button.addEventListener("click", () => open(Boolean(pop.hidden)));
  filter.addEventListener("input", render);
  clear.addEventListener("click", () => { selected = new Set(); changed(); });
  if (!inline) document.addEventListener("click", (e) => { if (!root.contains(e.target as Node)) open(false); });
  render();
  return {
    selected: () => [...selected],
    add: (value: string) => { if (known.has(value)) { selected.add(value); render(); } },
    set: (values: string[]) => { selected = new Set(values.filter((v) => known.has(v))); render(); },
  };
}

// A language by its English name, then its own name when that differs: "Korean (한국어)",
// "Spanish (Español)", "English". LANGUAGE_NAMES covers codes browsers don't name well (a
// collective code like "ber" comes back as the code); the code itself if nothing names it.
// ber: Tamazight and Amazigh, then both in Tifinagh.
const LANGUAGE_NAMES: Record<string, string> = { ber: "Berber (Tamazight, Amazigh, ⵜⴰⵎⴰⵣⵉⵖⵜ, ⴰⵎⴰⵣⵉⵖ)" };

function displayName(locale: string, code: string): string {
  try {
    const n = new Intl.DisplayNames([locale], { type: "language", fallback: "none" }).of(code);
    return n ? n[0].toLocaleUpperCase(locale) + n.slice(1) : "";
  } catch { return ""; }
}

// A country by its English name (de: Germany), or its code if nothing names it.
export function countryName(code: string): string {
  try { return new Intl.DisplayNames(["en"], { type: "region", fallback: "none" }).of(code.toUpperCase()) || code; }
  catch { return code; }
}

export function languageName(code: string): string {
  if (LANGUAGE_NAMES[code]) return LANGUAGE_NAMES[code];
  const english = displayName("en", code), own = displayName(code, code);
  if (!english) return own || code;
  return own && own.toLocaleLowerCase() !== english.toLocaleLowerCase() ? `${english} (${own})` : english;
}

// The sources editor in a new tab, starting on `values`; its Done comes back as onValues, once
// (onValues belongs to the rows drawn now: a second call would act on a search changed since).
export function openSourceEditor(values: string[], onValues: (values: string[]) => void): void {
  const token = Math.random().toString(36).slice(2);
  const q = new URLSearchParams({ pick: token });
  for (const v of values) q.append("source", v);
  const listen = (e: MessageEvent) => {
    if (e.origin !== location.origin || e.data?.pick !== token || !e.data.done || !Array.isArray(e.data.values)) return;
    window.removeEventListener("message", listen);
    onValues(e.data.values);
    window.focus();
  };
  window.addEventListener("message", listen);
  window.open(`/sources?${q}`, "_blank");
}

export interface Group<T> { c: string; heading: string; sources: T[] }

// Groups sources (objects with .language) under their language's name, sorted, with
// sources whose feed declares no language last: [{ heading, sources }].
export function byLanguage<T extends { language: string }>(sources: T[]): Group<T>[] {
  const groups = new Map<string, T[]>();
  for (const s of sources) {
    if (!groups.has(s.language)) groups.set(s.language, []);
    groups.get(s.language)!.push(s);
  }
  return [...groups].map(([c, list]) => ({ c, heading: c ? languageName(c) : "Language not declared", sources: list }))
    .sort((a, b) => (Number(!a.c) - Number(!b.c)) || a.heading.localeCompare(b.heading));
}

// Collapse all and expand all, for grouped lists: small icon buttons; the tooltip says what each
// does. Icons: Material Symbols collapse_all and expand_all (sharp), via Streamline, in the text colour.
export function collapseExpandButtons(): [HTMLButtonElement, HTMLButtonElement] {
  const iconButton = (d: string, title: string) => {
    const b = el("button", { className: "btn icon", type: "button", title, ariaLabel: title });
    b.innerHTML = `<svg viewBox="0 0 24 24" width="16" height="16" fill="currentColor" aria-hidden="true"><path d="${d}"/></svg>`;
    return b;
  };
  return [iconButton("M7.1 2 6 3.1l6 6 6-6L16.9 2 12 6.9ZM12 14.9l-6 6L7.1 22l4.9-4.9 4.9 4.9 1.1-1.1Z", "Collapse all groups"),
    iconButton("M12 22 6 16l1.1-1.1 4.9 4.9 4.9-4.9L18 16Zm-4.9-12.9L6 8l6-6 6 6-1.1 1.1L12 4.2Z", "Expand all groups")];
}

// Preferences > Optional Features (see FEATURES in pnitlib/moods.py). Anything marked data-feature="name"
// shows only with that feature on: the server marks the page so (hide_disabled_features), this keeps it so.
let translateOn = false; // the Optional Feature translate: tiles' ⋮ menu offers the translated page
export function applyFeatures(on: Iterable<string>): void {
  const enabled = new Set(on);
  translateOn = enabled.has("translate");
  setSearchLanguage(enabled.has("search-language"));
  for (const e of document.querySelectorAll<HTMLElement>("[data-feature]")) e.hidden = !enabled.has(e.dataset.feature!);
}

// Who is signed in and their Optional Features, as the server wrote them into the page (<meta name="viewer">),
// else asked of /api/me.
const viewer = document.querySelector<HTMLMetaElement>('meta[name="viewer"]');
let featuresLoaded: Promise<void> | undefined, meLoaded: Promise<GetApi["/api/me"]> | undefined;
const me = () => meLoaded ??= getJson("/api/me");
export function ensureFeatures(features?: Iterable<string>): Promise<void> {
  if (features) { applyFeatures(features); return Promise.resolve(); }
  if (viewer) return featuresLoaded ??= Promise.resolve(applyFeatures((viewer.dataset.features ?? "").split(" ").filter(Boolean)));
  return featuresLoaded ??= me().then((m) => { applyFeatures(m.features); });
}

// Who is signed in ("" when that can't be told).
export const currentUser = (): Promise<string> => viewer ? Promise.resolve(viewer.content) : me().then((m) => m.username, () => "");

// "Fetch" button plus last-fetched time inside `root`. The button asks the fetcher for a fetch. While one
// runs, a link to the progress page shows below the button, which can still ask for another (the pipeline fetches
// for good: every feed once an hour, and one asked for goes ahead); while one is asked for and waits, the button is
// disabled. onDone() is called when new stories reach the site.
// button: the Fetch button (Admin > Fetch). feeds: those to fetch (FetchChoice keys); none, every feed.
// What the pipeline is doing after its fetch, in words: enriching the new stories, or copying them to the site.
export function stageText(stage: PipelineStage): string {
  const of = stage.total > 0 ? stage.done / stage.total : null;
  if (stage.name === "enrich") {
    return stage.total > 0 ? `Enriching the new stories: ${stage.done} of ${stage.total}` : "Enriching the new stories";
  }
  return of != null ? `Copying to the site: ${Math.floor(of * 100)}%` : "Copying to the site";
}

// Returns a function that checks now (a page that shows the control later, e.g. on a tab, calls it then).
export function fetchControl(root: HTMLElement, onDone: () => void, button: HTMLButtonElement, feeds: () => string[] = () => []): () => void {
  // While a fetch runs, an indicator box below the button fills up with the progress; except on the
  // progress page itself, clicking it opens that page.
  const onProgressPage = location.pathname === "/fetch";
  const indicator: HTMLElement = onProgressPage
    ? el("span", { className: "fetch-indicator", hidden: true })
    : el("a", { className: "fetch-indicator", hidden: true, href: "/fetch", title: "View the fetch's progress" });
  const flare = el("span", { className: "flare", hidden: true });
  const lastLine = el("span", { className: "stat" }); // when the last fetch was, while none runs
  const below = el("span", { className: "fetch-break", hidden: true }); // puts the indicator on a line of its own
  root.append(below, indicator, flare, lastLine);
  const when = (t: number) => fmtDate(new Date(t * 1000).toISOString());

  // text, then that another fetch was asked for, if one was; the bar filled to percent.
  function showIndicator(text: string, percent: number, requested: number | null) {
    const next = requested == null ? "" : ` Another fetch requested ${when(requested)}.`;
    indicator.textContent = onProgressPage ? `${text}${next}` : `${text}${next} Click to view`;
    indicator.style.setProperty("--progress", `${percent}%`);
  }

  // When the last fetch was is the button's tooltip.
  function show(running: boolean, continuous: boolean, last: number | null, percent: number | null,
                requested: number | null, stage: PipelineStage | null) {
    const shown = running || requested != null || stage != null;
    button.disabled = requested != null;
    indicator.hidden = below.hidden = !shown;
    button.title = last ? `Fetched ${when(last)}` : "Never fetched";
    lastLine.hidden = shown && !continuous;
    lastLine.textContent = last ? `Last fetch ${when(last)}` : "No fetch yet";
    if (continuous) {
      showIndicator(`Fetching every feed once an hour: ${percent || 0}% of this hour's round.`, percent || 0, requested);
    } else if (running) showIndicator(percent == null ? "Fetching…" : `Fetching ${percent}%.`, percent || 0, requested);
    else if (stage != null) {
      showIndicator(`${stageText(stage)}.`, stage.total > 0 ? Math.floor((100 * stage.done) / stage.total) : 0, requested);
    } else if (requested != null) {
      indicator.textContent = `Fetch requested ${when(requested)}, waiting for the fetcher.${onProgressPage ? "" : " Click to view"}`;
      indicator.style.setProperty("--progress", "0%");
    }
  }

  // Checks every 2s while a fetch waits or runs (not the pipeline's, which never ends) and every 30s otherwise, so
  // one started anywhere (another page or user, `pnit fetch`) shows up; and again whenever the page is shown,
  // including when the browser restores it from its back/forward cache.
  let lastSeen: number | null | undefined, flareTimer: number | undefined, pollTimer: number | undefined;
  async function poll() {
    clearTimeout(pollTimer);
    try {
      const s = await getJson("/api/fetch");
      const busy = (s.running && !s.continuous) || s.requested != null || s.stage != null;
      show(s.running, s.continuous, s.last, s.percent, s.requested, s.stage);
      if (lastSeen !== undefined && s.last !== lastSeen) { onDone(); void checkWatches(); } // new stories on the site
      lastSeen = s.last;
      pollTimer = setTimeout(poll, busy ? 2000 : 30000);
    } catch {
      pollTimer = setTimeout(poll, 30000); // server restarting or offline: try again later
    }
  }
  window.addEventListener("pageshow", (e) => { if (e.persisted) poll(); });
  document.addEventListener("visibilitychange", () => { if (!document.hidden) poll(); });

  button.addEventListener("click", async () => {
    button.closest("details")?.removeAttribute("open");
    const chosen = feeds();
    if (!confirm(`Fetch ${chosen.length ? `${chosen.length} feed${chosen.length > 1 ? "s" : ""}` : "every feed"} now? Are you sure?`)) return;
    button.disabled = true; // till poll() says whether the request is waiting
    const body = new URLSearchParams();
    for (const f of chosen) body.append("feed", f);
    const resp = await fetch("/api/fetch", { method: "POST", body });
    if (!resp.ok) {
      const reply = await postReply("/api/fetch", resp).catch(() => null);
      flare.textContent = (reply && "error" in reply && reply.error) || "Couldn't ask for a fetch.";
      flare.hidden = false;
      flare.classList.remove("flaring"); void flare.offsetWidth; flare.classList.add("flaring");
      clearTimeout(flareTimer);
      flareTimer = setTimeout(() => { flare.hidden = true; }, 4000);
    }
    poll();
  });

  poll();
  return () => void poll();
}

// Under run-dev.sh (reload mode) the page reloads itself when a UI file changes or the
// server restarts after a pnit.py change, and its title ends in DEV. Elsewhere /api/dev/reload
// is 404 and this stops.
(async function liveReload() {
  let token: string;
  try {
    const resp = await fetch("/api/dev/reload");
    if (!resp.ok) return;
    token = ((await resp.json()) as GetApi["/api/dev/reload"]).token;
  } catch { return; }
  document.title += " DEV";
  setInterval(async () => {
    try {
      const now = (await getJson("/api/dev/reload")).token;
      if (now !== token) location.reload();
    } catch { /* restarting: try again */ }
  }, 1000);
})();

// Page state in the URL, so a reload, a bookmark or a shared link shows the same view, and
// going to another tab and back keeps it: every page keeps the other pages' keys and the
// header links carry them along. Dropdowns are stored by id when they differ from their
// default; `extra` adds other values (e.g. q) when set. Mood is owned by the Mood picker
// (?mood=, ?not=). Pages share a key only where it means the same (mood, not, limit,
// minsize, sort newest/oldest, q).
export const urlState = () => new URLSearchParams(location.search);

export function restoreSelects(ids: string[], q = urlState()): void {
  for (const id of ids) {
    const v = q.get(id);
    const select = $<HTMLSelectElement>(id);
    if (v != null && [...select.options].some((o) => o.value === v)) select.value = v;
  }
}

export function saveState({ selects = [], extra = {} }: {
  selects?: string[]; extra?: Record<string, string>;
} = {}): void {
  const q = urlState();
  for (const k of [...selects, ...Object.keys(extra)]) q.delete(k);
  for (const id of selects) {
    const select = $<HTMLSelectElement>(id), fallback = [...select.options].find((o) => o.defaultSelected) || select.options[0];
    if (select.value !== fallback.value) q.set(id, select.value);
  }
  for (const [k, v] of Object.entries(extra)) if (v) q.set(k, v);
  const query = q.toString();
  history.replaceState(null, "", `${location.pathname}${query ? `?${query}` : ""}${location.hash}`);
  carryState();
}

// Header links (tabs, logo, About, Account) carry the current state to the next page; a
// cluster opened on Stories (?cluster=…) stays behind.
function carryState() {
  const q = urlState();
  q.delete("cluster");
  q.delete("label");
  const query = q.toString();
  for (const a of document.querySelectorAll<HTMLAnchorElement>("header a[href^='/']")) {
    a.href = `${new URL(a.href).pathname}${query ? `?${query}` : ""}`;
  }
}
carryState();

// The filter box (Stories, Clusters): the search shows, the filter icon opens the rest (Escape
// shrinks it back; an open picker's Escape handler runs in capture and closes that picker first),
// and hovering the icon summarises what's in effect. onSearch runs a moment after typing stops,
// or on clearing. summary() returns the summary's parts; falsy ones are left out. Returns { summarise }.
export function filterBox({ onSearch, summary }: { onSearch: () => void; summary: () => unknown[] }): { summarise: () => void } {
  const box = $("filters"), toggle = $("filter-toggle"), search = $<HTMLInputElement>("search");
  const open = (on: boolean) => { box.classList.toggle("open", on); toggle.setAttribute("aria-expanded", String(on)); };
  toggle.addEventListener("click", () => open(!box.classList.contains("open")));
  document.addEventListener("keydown", (e) => {
    if (e.key !== "Escape" || !box.classList.contains("open")) return;
    // A picker's capture handler already closed the open list and stopped this event; if we still
    // see a pop (e.g. preferences value picker), leave the filter open for a further Escape.
    if ([...box.querySelectorAll<HTMLElement>(".picker-pop")].some((pop) => !pop.hidden)) return;
    open(false);
  });
  let timer: number | undefined;
  $("search-clear").addEventListener("click", () => {
    clearSearchBox();
    search.focus();
    clearTimeout(timer);
    onSearch();
  });
  search.addEventListener("input", () => { clearTimeout(timer); timer = setTimeout(onSearch, 300); });
  return { summarise: () => { toggle.title = summary().filter(Boolean).join(" · "); } };
}
// "Loading …" in the middle of the dimmed page while work runs, once it has taken delayMs (150 ms
// unless given; quicker work shows nothing). With several at once, the latest says what's loading; it goes when all are done.
const LOADING_DELAY_MS = 700;
const loadingPill = el("div", { className: "loading-pill stat loading", role: "status" });
const loadingScreen = el("div", { className: "loading-screen", hidden: true }, loadingPill);
let loadingCount = 0;
// Work done in steps (loadingSteps): the pill says which step of how many, and how long it has taken,
// with one bar along its foot for all the steps; the steps' own loading() calls don't change its text meanwhile.
let steps: { at: number; of: number; text: string; since: number } | null = null;
let stepTicker: number | undefined;
function showStep() {
  if (!steps) return;
  const secs = Math.floor((performance.now() - steps.since) / 1000);
  loadingPill.textContent = `Step ${steps.at} of ${steps.of}: ${steps.text}${secs ? ` ${secs} s` : ""}`;
}
// Towards most of the way through the current step: the bar's slow transition (common.css) carries it on from
// wherever it is, never back, slowing down until the next step moves the goal on.
function stepGoal() {
  if (steps) loadingPill.style.setProperty("--progress", `${((steps.at - 0.1) / steps.of) * 100}%`);
}
export function loadingSteps(of: number): { step: (text: string) => void; done: () => void } {
  return {
    step: (text) => {
      steps = { at: (steps?.at ?? 0) + 1, of, text, since: performance.now() };
      loadingPill.classList.add("steps");
      showStep();
      stepGoal();
      stepTicker ??= window.setInterval(showStep, 1000);
    },
    done: () => {
      steps = null;
      clearInterval(stepTicker);
      stepTicker = undefined;
      loadingPill.classList.remove("steps");
      loadingPill.style.removeProperty("--progress");
    },
  };
}
export async function loading<T>(text: string, work: Promise<T>, delayMs = LOADING_DELAY_MS): Promise<T> {
  loadingCount++;
  const timer = setTimeout(() => {
    if (steps) showStep(); else loadingPill.textContent = text;
    if (!loadingScreen.isConnected) document.body.append(loadingScreen);
    if (loadingScreen.hidden && steps) { // just shown: the bar starts from nothing (a hidden one has no width to move from)
      loadingScreen.hidden = false;
      loadingPill.style.setProperty("--progress", "0%");
      void loadingPill.offsetWidth;
      stepGoal();
    }
    loadingScreen.hidden = false;
  }, delayMs);
  try {
    return await work;
  } finally {
    clearTimeout(timer);
    if (--loadingCount === 0) loadingScreen.hidden = true;
  }
}

// A picker's current label (e.g. Mood), for a filter box summary.
export const pickerLabel = (id: string) => $(id).querySelector("button span")?.textContent || "";

// Watching: under the header, "New: 3 in Tech · 1 in Ones" while watched moods have stories fetched since
// they were last looked at (a name opens Stories for that mood, which marks it seen). Checked on load, every
// WATCH_POLL_MS, and when a fetch finishes; × hides it until there's more. Nothing is kept in the browser.
const WATCH_POLL_MS = 60_000;
const watchBanner = el("div", { className: "watch-news", role: "status", hidden: true });
let watchDismissed = -1; // the total new when × was clicked: hidden until it grows
let watchNews: Watches["watches"] = []; // as last heard
export function showWatchNews(w: Watches): void {
  watchNews = w.watches;
  const fresh = w.watches.filter((x) => x.new > 0), total = fresh.reduce((n, x) => n + x.new, 0);
  if (!watchBanner.isConnected) document.querySelector("header")?.after(watchBanner);
  const close = el("button", { className: "close", type: "button", textContent: "×", title: "Hide until there's more", ariaLabel: "Hide" });
  close.addEventListener("click", () => { watchDismissed = total; watchBanner.hidden = true; });
  watchBanner.replaceChildren(el("span", { textContent: "New: " }),
    ...fresh.flatMap((x, i) => [...(i ? [" · "] : []), el("a", { href: `/?${new URLSearchParams({ mood: x.key })}`, textContent: `${x.new} in ${x.name}` })]), close);
  watchBanner.hidden = !fresh.length || total <= watchDismissed;
}
// Stories showing exactly a watched mood with something new: it has been looked at now.
export async function markWatchSeen(key: string): Promise<void> {
  await watchesHeard; // the first check, on load
  if (!watchNews.some((x) => x.key === key && x.new > 0)) return;
  const resp = await fetch("/api/watches", { method: "POST", body: new URLSearchParams({ action: "seen", key }) }).catch(() => null);
  if (resp?.ok) showWatchNews(await postReply("/api/watches", resp));
}

export async function checkWatches(): Promise<void> {
  const w = await getJson("/api/watches").catch(() => null);
  if (w) showWatchNews(w);
}
const watchesHeard = document.querySelector("header") ? checkWatches() : Promise.resolve();
if (document.querySelector("header")) {
  setInterval(() => { if (!document.hidden) void checkWatches(); }, WATCH_POLL_MS);
}

// The sticky header's height as --header-h, for what sticks below it (the interactive search bar).
const pageHeader = document.querySelector("header");
if (pageHeader) new ResizeObserver(() => document.documentElement.style.setProperty("--header-h", `${pageHeader.offsetHeight}px`)).observe(pageHeader);

// The server labels the Account menu's button with who is signed in (show_username in web.py).
if (document.querySelector("details.account")) {
  fetch("/api/me").then((r) => (r.ok ? r.json() as Promise<GetApi["/api/me"]> : null)).then((me) => {
    if (me?.new_sources.length) newSourcesNotice(me.new_sources);
    if (me?.news.length) newsPopup(me.news);
  }).catch(() => {});
}

// Sources added to the user's My Sources for them (new starter sources), shown until they dismiss it.
// What's new since the user last looked: a popup over the page until they Dismiss it (not Escape, not a
// click outside: they're to see it); Dismiss records it, so it shows once.
function newsPopup(news: NewsItem[]): void {
  const dismiss = el("button", { className: "btn", type: "button", textContent: "Dismiss" });
  const box = el("div", { className: "news-box", role: "dialog", ariaModal: "true", ariaLabel: "What's new" },
    el("h2", { textContent: "What's new" }),
    ...news.map((n) => el("section", {}, el("h3", { textContent: n.title }), el("p", { textContent: n.text }))), dismiss);
  const screen = el("div", { className: "news-screen" }, box);
  dismiss.addEventListener("click", async () => {
    screen.remove();
    await fetch("/api/news/seen", { method: "POST", body: new URLSearchParams({ id: String(Math.max(...news.map((n) => n.id))) }) }).catch(() => null);
  });
  document.body.append(screen);
  dismiss.focus();
}

function newSourcesNotice(sources: string[]): void {
  const ok = el("button", { className: "btn", type: "button", textContent: "OK" });
  const notice = el("div", { className: "notice", role: "status" },
    el("span", { textContent: `New sources were added to My Sources: ${sources.join(", ")}.` }), ok);
  ok.addEventListener("click", async () => {
    const resp = await fetch("/api/starters/seen", { method: "POST" }).catch(() => null);
    if (resp?.ok) notice.remove();
  });
  document.querySelector("header")?.after(notice);
}

// Theme colours from the CSS variables (see common.css), for drawing on a canvas: `series`
// colours, then the rest. Read again when the colour scheme changes.
export function themeColors(series = 8) {
  const css = getComputedStyle(document.documentElement);
  const v = (name: string) => css.getPropertyValue(name).trim();
  return {
    series: Array.from({ length: series }, (_, i) => v(`--series-${i + 1}`)),
    other: v("--series-other"), surface: v("--surface"), text: v("--text"), text2: v("--text-2"), muted: v("--muted"),
    border: v("--border"), accent: v("--accent"),
  };
}
// A #rrggbb colour with alpha a, for a canvas.
export function rgba(hex: string, a: number): string {
  const n = parseInt(hex.slice(1), 16);
  return `rgba(${n >> 16}, ${(n >> 8) & 255}, ${n & 255}, ${a})`;
}

// The header's menus close on a click elsewhere or Escape.
document.addEventListener("click", (e) => {
  for (const d of document.querySelectorAll<HTMLDetailsElement>("details.account[open]")) if (!d.contains(e.target as Node)) d.open = false;
});
document.addEventListener("keydown", (e) => {
  if (e.key === "Escape") for (const d of document.querySelectorAll<HTMLDetailsElement>("details.account[open]")) d.open = false;
});

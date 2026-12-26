import type { Graph, GraphNode, SourceInfo, TranslationRequest } from "./api.js";
import { loading, loadingSteps, $, el, countryName, languageName, markWatchSeen, addSearch, boxText, clauseText, searchControls, storyTile, redrawTile, checkAlike, multiPicker, byDate, ensureFeatures, restoreSelects, saveState, filterBox,
  getJson, readerLanguage } from "./common.js";
import { cachedGet, compareStories, diffText, newLoad, revalidate } from "./cache.js";
import type { LikedStory, SearchControls } from "./common.js";
import { boxEntities, boxEntity, boxLike, boxTerms, boxWords, setBoxTerms, wireBox } from "./searchbox.js";
import type { Term } from "./searchquery.js";
import { parseTerms } from "./searchquery.js";
let controls: SearchControls;

const select = (id: string) => $<HTMLSelectElement>(id);

// /?cluster=<id>&cluster-label=…&limit=…&<search> (opened from the Clusters page) shows only that
// cluster's stories. Clustering is deterministic, so the same params rebuild the same graph.
const page = new URLSearchParams(location.search);
const cluster = page.has("cluster") ? { id: Number(page.get("cluster")), label: page.get("cluster-label") || "" } : null;
// The view is kept in the URL (the search, sort, …), so a reload or a link shows the same; the
// search controls fill the search box from it.
if (cluster) setBoxTerms(parseTerms(page.get("q") || ""), false);
// An entity from the Entities page (?entity=<Wikidata id>&entity-label=…) is a pill in the search
// box: stories with it under any of its names, not a literal match. It edits as one character of
// the box (see searchbox.ts); the URL follows the box.
// Several (?entity= repeated, ?entity-label= in step): stories with any of them, as several words.
if (!cluster && page.get("entity")) {
  const labels = page.getAll("entity-label");
  setBoxTerms([...boxTerms(), ...page.getAll("entity").filter(Boolean).map((id, i): Term => ({ type: "entity", id, label: labels[i] || id }))], false);
}
wireBox();
const entity = () => boxEntity();
// The box's entities as API params (entity= repeated: any of them).
const withEntities = (params: URLSearchParams) => { params.delete("entity"); for (const e of boxEntities()) params.append("entity", e.id); return params; };
// Toggle buttons (Only Liked, Only Outliers): on when aria-pressed.
const pressed = (id: string) => $(id).getAttribute("aria-pressed") === "true";
const press = (id: string, on: boolean) => $(id).setAttribute("aria-pressed", String(on));
press("liked", page.get("liked") === "1");
restoreSelects(["sort", "shown", "minsize"], page);
const COLORED = 8; // same as the Clusters page: clusters with a color slot
let onlyOutliers = false;
function setOutliers(on: boolean) {
  onlyOutliers = on;
  press("outliers", on);
  $("minsize").hidden = !on;
}
setOutliers(page.get("outliers") === "1");

// Search, filters and sort share one box.
const { summarise } = filterBox({ onSearch: () => { loadStories(); controls?.refresh(); }, summary: () => {
  const q = boxText();
  return [
    entity() && `Entity: ${boxEntities().map((e) => e.label).join(" or ")}`,
    q && `Search: ${q}`,
    boxLike() && `Like: ${boxLike()!.label}`,
    !cluster && controls?.summary(),
    select("sort").selectedOptions[0].textContent,
    !cluster && `Show ${select("shown").value}`,
    pressed("liked") && "Only Liked",
    !cluster && onlyOutliers && `Only Outliers (${select("minsize").selectedOptions[0].textContent!.toLowerCase()})`,
  ];
} });

// The graph Clusters drew, as its request's params.
function clusterParams(): URLSearchParams {
  const span: Record<string, string> = page.has("since") ? { since: page.get("since")! } : { limit: page.get("limit") || "400" };
  span.to = readerLanguage();
  for (const k of ["sort", "liked"]) if (page.get(k)) span[k] = page.get(k)!; // as Clusters drew it (Shown stories)
  return addSearch(new URLSearchParams(span));
}

// The cluster's stories in the graph, in the chosen order; null when the graph no longer has it.
function clusterOf(graph: Graph): GraphNode[] | null {
  const c = graph.clusters.find((x) => x.id === cluster!.id);
  if (!c || c.label !== cluster!.label) return null; // stories changed since the graph was drawn
  return graph.nodes.filter((n) => n.cluster === cluster!.id).sort(byDate(select("sort").value === "old"));
}

function drawCluster(found: GraphNode[] | null): Promise<void> | void {
  if (found) return draw(found);
  $("tiles").replaceChildren(el("p", { className: "empty", textContent: "This cluster has changed since the graph was drawn. Reopen it from Clusters." }));
  $("count").textContent = "";
}

// Outliers: the stories the Clusters page (same search, sources, languages and number of stories)
// draws without a color, i.e. not in a colored cluster of at least minsize, or unlinked.
// The graph from the cache when there (the server's, if it colors other stories, offered as "Regrouped").
async function outliersOf(stories: LikedStory[]): Promise<LikedStory[]> {
  const params = withPicks(withEntities(addSearch(new URLSearchParams({ limit: select("shown").value }))));
  const min = Number(select("minsize").value);
  const inColored = (graph: Graph) => {
    const colored = new Set(graph.clusters.filter((c) => c.id < COLORED && c.size >= min).map((c) => c.id));
    return new Set(graph.nodes.filter((n) => colored.has(n.cluster)).map((n) => n.id));
  };
  const got = await cachedGet("graph", "/api/graph", params);
  const graph = got.cached ? got.cached.data : (await loading("Clustering the stories…", got.fresh)).data;
  if (got.cached) {
    const ids = (g: Graph) => [...inColored(g)].sort().join("\n");
    revalidate(got, current, $("count"), (old, fresh) => (ids(old) === ids(fresh) ? null : "Regrouped"), () => void loadStories());
  }
  const colored = inColored(graph);
  return stories.filter((s) => !colored.has(s.id));
}

// An entity search found nothing: say which sources (and languages) it does occur in, outside the
// chosen ones, with the search text and Only Liked still applied.
async function entityHint(): Promise<HTMLElement> {
  const { id, label } = entity()!;
  const params = new URLSearchParams({ entity: id, q: boxWords(), liked: pressed("liked") ? "1" : "" });
  const where = await getJson("/api/stories/where", params);
  if (!where.length) return el("p", { className: "empty", textContent: `No stories with ${label}.` });
  return el("div", { className: "empty" },
    el("p", { textContent: `No stories with ${label} in this search. It occurs in:` }),
    el("ul", { className: "where" }, ...where.map((w) => {
      const selectButton = el("button", { className: "btn", type: "button", textContent: "Add",
        title: `Add ${w.source} to the sources chosen` });
      selectButton.addEventListener("click", () => controls.addSource(w.source));
      return el("li", {}, el("span", { textContent: `${w.source}${w.language ? ` (${languageName(w.language)})` : ""} · ${w.stories}` }), selectButton);
    })));
}

let shown: [LikedStory, HTMLElement][] = []; // each story the tiles show, with its tile, for Translate All

// The page's search as a stories request's params (without the interactive search bar's Narrow picks).
const searchParams = () => withEntities(addSearch(new URLSearchParams({ sort: select("sort").value, liked: pressed("liked") ? "1" : "",
  limit: select("shown").value, to: readerLanguage() })));

let startup: ReturnType<typeof loadingSteps> | null = null; // the page's first load, in steps

// What a server's result differing from the cached stories drawn means: new, changed, gone or reordered stories (or
// the cluster gone) are offered, not drawn under the reader; tiles whose reader fields alone changed (liked,
// translation, …) are redrawn in place, with nothing to offer.
function storiesChange(old: LikedStory[] | null, fresh: LikedStory[] | null): string | null {
  if (!old || !fresh) return "Cluster changed";
  const diff = compareStories(old, fresh);
  if (diff.material) return diffText(diff);
  const byId = new Map(fresh.map((s) => [s.id, s]));
  shown = shown.map(([s, tile]) => {
    const f = byId.get(s.id);
    return f && diff.extras.has(s.id) ? [f, redrawTile(tile, f)] : [s, tile];
  });
  return null;
}

let current: () => boolean = () => true; // whether the load under way is still the latest (newLoad)

// The stories (or the cluster's), drawn from the browser's cache at once when it has them, then compared with the
// server's (storiesChange).
async function loadStories() {
  const load = current = newLoad();
  await ensureFeatures();
  fitSort();
  if (cluster) {
    const got = await cachedGet("graph", "/api/graph", clusterParams());
    if (got.cached) {
      revalidate(got, load, $("count"), (old, fresh) => storiesChange(clusterOf(old), clusterOf(fresh)), (fresh) => void drawCluster(clusterOf(fresh)));
      return drawCluster(clusterOf(got.cached.data));
    }
    const graph = (await loading("Clustering the stories…", got.fresh)).data;
    if (load()) return drawCluster(clusterOf(graph));
  } else {
    const liked = pressed("liked") ? "1" : "";
    const outliers = onlyOutliers ? "1" : "";
    const sort = sortBackedOff || select("sort").value === "relevance" ? "" : select("sort").value; // the choice, not the stand-in
    { // the box's entities in the URL, repeated (saveState then carries the URL to the tabs)
      const q = new URLSearchParams(location.search);
      q.delete("entity");
      q.delete("entity-label");
      for (const e of boxEntities()) { q.append("entity", e.id); q.append("entity-label", e.label); }
      history.replaceState(null, "", `${location.pathname}${q.toString() ? `?${q}` : ""}${location.hash}`);
    }
    saveState({ selects: ["shown", ...(onlyOutliers ? ["minsize"] : [])], extra: { sort, liked, outliers } });
    const params = withPicks(searchParams());
    startup?.step("Loading the stories…");
    const got = await cachedGet("stories", "/api/stories", params);
    if (got.cached) {
      revalidate(got, load, $("count"), storiesChange, (fresh) => void draw(fresh));
      return draw(got.cached.data);
    }
    const fresh = (await loading("Loading stories…", got.fresh)).data;
    if (load()) return draw(fresh);
  }
}

// Draws the stories (Only Outliers: those of them not in a colored cluster) and says how many.
async function draw(all: LikedStory[]) {
  let stories = all;
  const total = all.length;
  if (!cluster && onlyOutliers) stories = await outliersOf(all);
  summarise();
  if (startup) { // let the pill say so before the page is busy drawing
    startup.step(`Drawing ${stories.length} stories…`);
    await new Promise(requestAnimationFrame);
  }
  const tiles = stories.map(storyTile);
  shown = stories.map((s, i) => [s, tiles[i]]);
  const none = boxText() ? "No matching stories." : "No stories.";
  $("tiles").replaceChildren(...(tiles.length ? tiles : [!cluster && entity() ? await entityHint() : el("p", { className: "empty", textContent: none })]));
  void checkAlike(stories.map((s) => s.id));
  if (!cluster && controls?.matching()) void markWatchSeen(controls.matching()); // a watched mood looked at
  $("count").textContent = cluster ? `${stories.length} in cluster · ${cluster.label}`
    : onlyOutliers ? `${stories.length} of ${total} not in a colored cluster` : `${stories.length} shown`;
}

// The interactive search bar (↙ in the filter panel): beside the tiles, a tab each for entities and sources (Sources and Languages),
// each an open picker; sources grouped by language (or not), a whole language picked by its group's box.
// Narrow: those the stories shown when it opened have, with how many have each; picks join the search (a
// source clause, the entities as any of them). Broaden (sources): those the search keeps out, with how many
// stories each would add, then below a rule, dimmed, those that would add none; picks are let in by the
// search's own source clause (a mood in the way put in its place as its clauses), or a new one. Either way
// the stories load again, as for any search. ↗ keeps it all in the search as terms; × goes back to the
// search as it was (Escape doesn't close it).
type Tab = "entity" | "source";
type Mode = "narrow" | "broaden";
const TABS: Tab[] = ["entity", "source"];
const picked: Record<Tab, Set<string>> = { entity: new Set(), source: new Set() }; // Narrow
let widened = new Set<string>(); // Broaden: sources
let mode: Mode = "narrow";
let base: LikedStory[] = []; // the stories shown when the bar opened: its Narrow lists and counts
let opened: Term[] = []; // the search's terms when it opened: what Broaden widens, and × goes back to
let entitiesOf = new Map<string, string[]>(), entityLabels: Record<string, string> = {};
let broadening: Map<string, number> | null = null; // fetched when first shown
let sourceLanguage = new Map<string, string>(); // every source there is, with its language
let sourceSummary = new Map<string, string>(); // and its tooltip (sourceTip)
const primary = (lang = "") => lang.split("-")[0].toLowerCase();
const valuesOf = (s: LikedStory, tab: Tab): string[] => tab === "entity" ? entitiesOf.get(s.id) ?? [] : [s.source];

// The Narrow picks as search terms: a source clause, then entities.
function pickedTerms(): Term[] {
  const terms: Term[] = picked.source.size ? [{ type: "clause", clause: { kind: "source", values: [...picked.source], negated: false } }] : [];
  for (const id of picked.entity) terms.push({ type: "entity", id, label: entityLabels[id] || id });
  return terms;
}

// A stories request's params with the Narrow picks added.
function withPicks(params: URLSearchParams): URLSearchParams {
  for (const t of pickedTerms()) {
    if (t.type === "clause") params.append("clause", clauseText(t.clause));
    else if (t.type === "entity") params.append("entity", t.id);
  }
  return params;
}

// The search as it was when the bar opened, with the Broaden picks let in; the stories load again.
const applyWidened = () => setBoxTerms(widened.size ? controls.widen(opened, "source", [...widened]) : opened);

const tray = $("filter-tray");
// ↗ (keep) is dimmed until something is picked: there's nothing to keep yet.
const syncKeep = () => { $<HTMLButtonElement>("tray-keep").disabled = !picked.entity.size && !picked.source.size && !widened.size; };
const grouped: Record<Mode, boolean> = { narrow: true, broaden: false }; // By language, per mode
const grouping = () => grouped[mode];
// A source's group: its language's name (from the sources list, else its stories'), when grouping.
function groupOf(source: string): string {
  if (!grouping()) return "";
  const lang = primary(sourceLanguage.get(source) || base.find((s) => s.source === source)?.language);
  return lang ? languageName(lang) : "Language not known";
}

async function fillTray() {
  const popular = select("tray-sort").value === "popular"; // most stories first, else by name
  const rank = (n: number) => (popular ? -n : 0);
  const entities = new Map<string, number>(), sources = new Map<string, number>();
  for (const s of base) {
    for (const e of new Set(valuesOf(s, "entity"))) entities.set(e, (entities.get(e) ?? 0) + 1);
    sources.set(s.source, (sources.get(s.source) ?? 0) + 1);
  }
  multiPicker(tray.querySelector<HTMLElement>('[data-picker="entity"]')!, () => void loadStories(),
    [...entities].map(([value, n]) => ({ value, name: `${entityLabels[value] || value} (${n})`, group: "", rank: rank(n) })),
    [...picked.entity], "Any entity", "entity", () => null, [], (values) => { picked.entity = new Set(values); syncKeep(); }, true);
  const host = tray.querySelector<HTMLElement>('[data-picker="source"]')!;
  if (mode === "narrow") {
    multiPicker(host, () => void loadStories(),
      [...sources].map(([value, n]) => ({ value, name: `${value} (${n})`, group: groupOf(value), rank: rank(n), tip: sourceSummary.get(value) })),
      [...picked.source], "Any source", "source", () => null, [], (values) => { picked.source = new Set(values); syncKeep(); }, true);
    return;
  }
  if (!broadening) {
    const q = searchParams();
    q.set("kind", "source");
    broadening = new Map(Object.entries((await getJson("/api/stories/broaden", q).catch(() => null))?.counts ?? {}));
  }
  const adding = broadening;
  const none = [...sourceLanguage.keys()].filter((v) => !adding.has(v) && !sources.has(v));
  multiPicker(host, applyWidened, [
    ...[...adding].map(([value, n]) => ({ value, name: `${value} (${n})`, group: groupOf(value), rank: rank(n), tip: sourceSummary.get(value) })),
    ...none.map((value) => ({ value, name: value, group: "", off: true, tip: "Adding this wouldn't match any additional articles" })),
  ], [...widened], "Any source", "source", () => null, [], (values) => { widened = new Set(values); syncKeep(); }, true);
}

// A source's tooltip: a "Label: value" line each (the labels padded so the values line up) for its name,
// what it says about itself, its language and country, site, labels and stories, and its feed's last error.
function sourceTip(x: SourceInfo): string {
  const lines: [string, string][] = [
    ["Source", x.source],
    ["Summary", x.short || x.description],
    ["Language", x.language ? languageName(primary(x.language)) : ""],
    ["Country", x.country ? countryName(x.country) : ""],
    ["Site", x.site],
    ["Labels", x.labels.join(", ")],
    ["Stories", String(x.count)],
    ["Last error", x.error],
  ];
  const shown = lines.filter(([, v]) => v);
  const width = Math.max(...shown.map(([k]) => k.length)) + 1;
  return shown.map(([k, v]) => `${`${k}:`.padEnd(width)}  ${v}`).join("\n");
}

async function openTray() {
  base = shown.map(([s]) => s);
  opened = boxTerms();
  broadening = null;
  const q = new URLSearchParams();
  for (const s of base) q.append("id", s.id);
  const [got, list] = await loading("Opening the interactive search…", Promise.all([
    base.length ? getJson("/api/stories/entities", q).catch(() => null) : null,
    getJson("/api/sources").catch(() => []),
  ]));
  entitiesOf = new Map(Object.entries(got?.stories ?? {}));
  entityLabels = got?.labels ?? {};
  sourceLanguage = new Map(list.map((x) => [x.source, x.language]));
  sourceSummary = new Map(list.map((x) => [x.source, sourceTip(x)]));
  await fillTray();
  syncKeep();
  if ($("filters").classList.contains("open")) $("filter-toggle").click(); // the filter panel gives way (its ↙ flashed meanwhile)
  tray.hidden = false;
  document.body.classList.add("isb-on");
  saveState({ extra: { isb: "1" } }); // open again when back from another tab
}

function closeTray(keep: boolean) {
  if (tray.hidden) return;
  tray.hidden = true;
  document.body.classList.remove("isb-on");
  saveState({ extra: { isb: "" } });
  const terms = pickedTerms(), wide = widened.size > 0;
  for (const t of TABS) picked[t].clear();
  widened = new Set();
  if (keep && terms.length) setBoxTerms([...boxTerms(), ...terms]); // now part of the search itself: the stories load again
  else if (!keep && wide) setBoxTerms(opened); // the search as it was
  else if (!keep && terms.length) void loadStories();
}

// The blue arrows flash when clicked, so the click shows even before the bar opens or closes.
for (const id of ["isb-open", "isb-quick", "tray-keep"]) {
  const b = $(id);
  b.addEventListener("click", () => { b.classList.remove("flash"); void b.offsetWidth; b.classList.add("flash"); });
  b.addEventListener("animationend", () => b.classList.remove("flash"));
}
$("isb-open").addEventListener("click", () => void openTray());
$("isb-quick").addEventListener("click", () => void openTray());
$("tray-keep").addEventListener("click", () => setTimeout(() => closeTray(true), 250)); // after its flash
$("tray-close").addEventListener("click", () => closeTray(false));
$("tray-sort").addEventListener("change", () => void fillTray());
$("tray-group").addEventListener("click", () => {
  grouped[mode] = !grouped[mode];
  $("tray-group").setAttribute("aria-pressed", String(grouped[mode]));
  void fillTray();
});
for (const b of tray.querySelectorAll<HTMLButtonElement>("[data-tab]")) {
  b.addEventListener("click", () => {
    for (const x of tray.querySelectorAll<HTMLButtonElement>("[data-tab]")) x.setAttribute("aria-pressed", String(x === b));
    for (const p of tray.querySelectorAll<HTMLElement>("[data-pane]")) p.hidden = p.dataset.pane !== b.dataset.tab;
  });
}
for (const b of tray.querySelectorAll<HTMLButtonElement>("[data-mode]")) {
  b.addEventListener("click", () => {
    mode = b.dataset.mode as Mode;
    for (const x of tray.querySelectorAll<HTMLButtonElement>("[data-mode]")) x.setAttribute("aria-pressed", String(x === b));
    $("tray-group").setAttribute("aria-pressed", String(grouped[mode]));
    void fillTray();
  });
}

// Most relevant first needs full text on (else hidden) and words to rank by (else dimmed). Chosen
// without them, Newest first stands in until they're back. Most alike first is there only with a like
// pill; without one, Newest first.
let sortBackedOff = false;
function fitSort() {
  const sort = select("sort"), relevance = sort.querySelector<HTMLOptionElement>('option[value="relevance"]')!;
  const alike = sort.querySelector<HTMLOptionElement>('option[value="alike"]')!;
  alike.hidden = alike.disabled = !boxLike();
  if (alike.disabled && sort.value === "alike") sort.value = "new";
  relevance.disabled = relevance.hidden === true || !boxWords().trim();
  if (relevance.disabled && sort.value === "relevance") { sort.value = "new"; sortBackedOff = true; }
  else if (!relevance.disabled && sortBackedOff) { sort.value = "relevance"; sortBackedOff = false; }
}

// ⋮ > Translate All: queue every shown story in another (known) language, not yet translated into the
// reader's, waiting or failed (a tile's translated page asks again for those), for the translator,
// TRANSLATE_ALL_AT_ONCE requests at a time; as each is queued its tile is redrawn (Translating), unless it
// has been redrawn since. The count says how far it has got. The item says how many are left; dimmed at none.
const TRANSLATE_ALL_AT_ONCE = 4;
const untranslated = (s: LikedStory) => Boolean(s.language) && s.language!.split("-")[0].toLowerCase() !== readerLanguage()
  && !s.translation && !s.pending && !s.error;
const translateAll = $<HTMLButtonElement>("translate-all");
translateAll.closest("details")!.addEventListener("toggle", () => {
  const left = shown.filter(([s]) => untranslated(s)).length;
  translateAll.textContent = `Translate All (${left})`;
  translateAll.disabled = !left;
});
translateAll.addEventListener("click", async () => {
  translateAll.closest("details")!.open = false;
  const to = readerLanguage();
  const todo = shown.filter(([s]) => untranslated(s));
  const count = $("count"), before = count.textContent;
  let next = 0, done = 0;
  const say = () => { count.textContent = `Queued ${done} of ${todo.length} for translation`; };
  const worker = async () => {
    while (next < todo.length) {
      const entry = todo[next++], [s, tile] = entry;
      const resp = await fetch("/api/translations/queue", { method: "POST", body: new URLSearchParams({ story: s.id, language: to }) }).catch(() => null);
      const request = resp?.ok ? await resp.json().catch(() => null) as TranslationRequest | null : null;
      if (request?.queued && !request.error) {
        entry[0] = { ...s, pending: true }; // waiting now: not left to do
        if (tile.isConnected) entry[1] = redrawTile(tile, entry[0]);
      }
      done++;
      say();
    }
  };
  say();
  await Promise.all(Array.from({ length: TRANSLATE_ALL_AT_ONCE }, worker));
  if (count.textContent === `Queued ${done} of ${todo.length} for translation`) count.textContent = before;
});

$("sort").addEventListener("change", () => { sortBackedOff = false; loadStories(); });
$("shown").addEventListener("change", loadStories);
$("liked").addEventListener("click", () => { press("liked", !pressed("liked")); loadStories(); });
$("outliers").addEventListener("click", () => { setOutliers(!onlyOutliers); loadStories(); });
$("minsize").addEventListener("change", loadStories);
if (cluster) { for (const id of ["mood", "liked", "shown", "outliers"]) $(id).closest<HTMLElement>(".field")!.hidden = true;
  $("search").parentElement!.hidden = true; document.title = `Snooooze · ${cluster.label}`;
  document.body.classList.remove("starting"); ensureFeatures(); loadStories(); }
// At first, one "Loading stories…" for the moods and the stories alike, not one after the other, in steps
// (the moods, the stories, drawing them), each saying how long it has taken.
else {
  startup = loadingSteps(3);
  startup.step("Loading your moods…");
  void loading("Loading stories…", searchControls(loadStories, { silent: true }).then(async (c) => {
    controls = c;
    await loadStories();
  })).finally(() => { startup?.done(); startup = null; document.body.classList.remove("starting"); })
    .then(() => { if (page.get("isb")) void openTray(); }); // it was open on the page before (?isb=1, carried by the tabs)
}

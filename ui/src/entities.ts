import type { CoveragePoint, DistributionPoint, Entity, EntityGroup, GetApi } from "./api.js";
import { ensureFeatures, loading, $, el, urlState, restoreSelects, saveState, addSearch, filterBox, themeColors, rgba, searchControls,
  multiPicker, collapseExpandButtons } from "./common.js";
import type { SearchControls } from "./common.js";
import { cachedLoad } from "./cache.js";
import { parseTerms, textOf } from "./searchquery.js";
let controls: SearchControls | undefined;
// Sources and languages are kept in the URL as on the other tabs. The search (entity-q), sort,
// scope, page size, page (entity-page) and types (entity-kind) are too, under keys of their own:
// header links carry every key, and q (Stories) or find (Preferences) mean other searches.
const page = urlState();
const SELECTS = ["entity-sort", "entity-scope", "page-size"];
restoreSelects(SELECTS, page);
const search = () => $<HTMLInputElement>("search");
const select = (id: string) => $<HTMLSelectElement>(id);
search().value = page.get("entity-q") || "";
let pageNo = Math.max(1, parseInt(page.get("entity-page") ?? "", 10) || 1);
// The view: the list, the coverage map, or the distribution chart (kept in the URL as entity-view).
const VIEWS = ["list", "coverage", "distribution", "relationships"];
let view = VIEWS.includes(page.get("entity-view") ?? "") ? page.get("entity-view")! : "list";
const LIST_ONLY = ["entity-sort", "entity-scope", "page-size"]; // the coverage map has no use for them
// spaCy WikiNER labels; "unknown" is entities with no kind yet (stored as "").
const KIND_CHOICES = [
  { value: "PER", name: "Person", group: "" },
  { value: "LOC", name: "Place", group: "" },
  { value: "ORG", name: "Organisation", group: "" },
  { value: "MISC", name: "Other", group: "" },
  { value: "unknown", name: "Unknown", group: "" },
];
const KIND_VALUES = new Set(KIND_CHOICES.map((c) => c.value));
const kindPicker = multiPicker($("entity-kind"), () => fromStart(), KIND_CHOICES,
  page.getAll("entity-kind").filter((k) => KIND_VALUES.has(k)), "Any type", "type");
// Same Tukey fence as the distribution chart; shared by List and Distribution.
const listOutliers = $<HTMLInputElement>("list-outliers");
let dropOutliers = page.get("entity-outliers") === "1";
listOutliers.checked = dropOutliers;

// People, places and organisations `pnit enrich` found, in the chosen order. A name opens
// Stories with that entity; Wikipedia opens in a new tab.
// Stories with the entity (a pill in its search box), keeping the rest of the view (sources, languages, sort).
function storiesFor(e: { entity: string; label: string }): string {
  const q = urlState();
  q.delete("q");
  q.set("entity", e.entity);
  q.set("entity-label", e.label);
  return `/?${q}`;
}

// Search and filters share one box, as on Stories and Clusters. The current filter is the sources
// and languages chosen there; each entity also counts its stories in it.
const { summarise } = filterBox({ onSearch: () => fromStart(), summary: () => {
  const q = search().value.trim(), kinds = kindPicker.selected();
  const typeSummary = !kinds.length ? "Any type"
    : kinds.length === 1 ? KIND_CHOICES.find((c) => c.value === kinds[0])!.name : `${kinds.length} types`;
  return [q && `Search: ${q}`, controls?.summary(),
    select("entity-sort").selectedOptions[0].textContent, `Show: ${select("entity-scope").selectedOptions[0].textContent}`,
    typeSummary, `${select("page-size").value} per page`];
} });

function saveEntityKinds(q = urlState()) {
  q.delete("entity-kind");
  for (const k of kindPicker.selected()) q.append("entity-kind", k);
  const query = q.toString();
  history.replaceState(null, "", `${location.pathname}${query ? `?${query}` : ""}${location.hash}`);
}

async function load(): Promise<void> {
  // A view whose feature is off (Show Beta Charts): the list instead.
  if (document.querySelector<HTMLElement>(`#views button[data-view="${view}"]`)?.hidden) showView("list");
  const find = search().value.trim(), size = Number(select("page-size").value);
  saveState({ selects: SELECTS,
    extra: { "entity-q": find, "entity-page": pageNo > 1 ? String(pageNo) : "", "entity-view": view === "list" ? "" : view,
      "entity-outliers": dropOutliers ? "1" : "" } });
  saveEntityKinds();
  summarise();
  if (view === "coverage") return loadCoverage(find);
  if (view === "distribution") return loadDistribution(find);
  if (view === "relationships") return loadRelationships(find);
  const params = shownStories(addSearch(new URLSearchParams({ sort: select("entity-sort").value, scope: select("entity-scope").value, q: find,
    size: String(size), page: String(pageNo) })));
  for (const k of kindPicker.selected()) params.append("kind", k);
  if (dropOutliers) params.set("outliers", "1");
  if (groupBy.value) params.set("group", groupBy.value);
  for (const k of collapsed) params.append("collapsed", k || "unknown");
  return cachedLoad("entities", "/api/entities", params, "Loading entities…", $("view-count"), (got) => showList(got, size));
}

// A page of the list (got), at size entities a page.
function showList({ total, matched, entities, groups }: GetApi["/api/entities"], size: number): Promise<void> | void {
  // Grouped, pages hold only the open groups' entities, and every group's heading takes an entity's place.
  const paged = groupBy.value ? groups.reduce((n, g) => n + (collapsed.has(g.kind) ? 0 : g.entities), 0) : matched;
  const pages = Math.max(1, Math.ceil(paged / Math.max(1, size - groups.length)));
  if (pageNo > pages) { pageNo = pages; return load(); } // e.g. a narrower search
  setViewCount(listCountText(matched, total));
  markListSort();
  $("pager").hidden = pages < 2;
  $("page-of").textContent = `Page ${pageNo} of ${pages}`;
  $<HTMLButtonElement>("prev").disabled = pageNo <= 1;
  $<HTMLButtonElement>("next").disabled = pageNo >= pages;
  listPage = { entities, total, groups };
  renderTable();
}

// The list, ungrouped or grouped by type: every type's heading with its totals, and under the
// open ones this page's entities, in the chosen order. Grouped, there is no Type column.
let listPage: { entities: Entity[]; total: number; groups: EntityGroup[] } = { entities: [], total: 0, groups: [] };
const groupBy = select("entity-group");
restoreSelects(["entity-group"], page);
const [collapseAll, expandAll] = collapseExpandButtons();
// Ticked entities (kept across pages and sorts), and the button putting them in Stories' search.
const listPicked = new Map<string, Entity>(); // entity -> it, as listed when ticked
const listAdd = el("button", { className: "btn", type: "button", textContent: "Add selected to search", disabled: true,
  title: "Open Stories with the ticked entities in the search (stories with any of them)" });
listAdd.addEventListener("click", () => addToSearch([...listPicked.values()]));
// Show all, only the ticked (from any page, ungrouped), or the page without them.
let listShow: "all" | "in" | "out" = "all";
const listShows = ([["all", "All"], ["in", "Selected"], ["out", "Not selected"]] as const).map(([value, text]) => {
  const b = el("button", { className: "btn", type: "button", textContent: text });
  b.addEventListener("click", () => { listShow = value; renderTable(); });
  return [value, b] as const;
});
$("list-tools").prepend(el("div", { className: "show-bar" }, ...listShows.map(([, b]) => b)));
const syncListAdd = () => { listAdd.disabled = !listPicked.size; listAdd.textContent = listPicked.size ? `Add selected to search (${listPicked.size})` : "Add selected to search"; };
$("list-tools").append(collapseAll, expandAll, listAdd);
const collapsed = new Set<string>(); // groups closed, for this page only
const GROUP_ORDER = ["PER", "LOC", "ORG", "MISC"];
const comma = (x: number) => x.toLocaleString("en-US"); // 8,205
function renderTable() {
  for (const [value, b] of listShows) b.setAttribute("aria-pressed", String(listShow === value));
  const grouped = Boolean(groupBy.value) && listShow !== "in", { total, groups } = listPage;
  const entities = listShow === "in" ? [...listPicked.values()] : listShow === "out" ? listPage.entities.filter((e) => !listPicked.has(e.entity)) : listPage.entities;
  collapseAll.hidden = expandAll.hidden = !grouped;
  $("kind-head").hidden = grouped;
  $("entities").classList.toggle("grouped", grouped);
  const tick = (e: Entity) => {
    const box = el("input", { type: "checkbox", checked: listPicked.has(e.entity), ariaLabel: `Select ${e.label}` });
    box.addEventListener("change", () => { box.checked ? listPicked.set(e.entity, e) : listPicked.delete(e.entity); syncListAdd(); });
    return el("td", { className: "pick" }, box);
  };
  const row = (e: Entity) => el("tr", { className: e.filtered ? "in-filter" : "" }, tick(e),
    el("td", {}, el("a", { href: storiesFor(e), textContent: e.label, title: e.names.join(", ") })),
    ...(grouped ? [] : [el("td", { textContent: KIND_LABEL[e.kind] || e.kind || "—", title: e.kind || "Unknown type" })]),
    el("td", {}, e.wikipedia ? el("a", { className: "wiki", href: e.wikipedia, target: "_blank", rel: "noopener", textContent: "Wikipedia ↗" }) : ""),
    el("td", { className: "num", textContent: comma(e.stories), title: "In all stories" }),
    el("td", { className: "num", textContent: comma(e.filtered), title: "In shown stories" }));
  if (grouped ? !groups.length : !entities.length) return $("entities").replaceChildren(el("tr", {}, el("td", { className: "empty",
    colSpan: grouped ? 5 : 6, textContent: listShow === "in" ? "None selected." : total ? "No matching entities." : "No entities yet." })));
  if (!grouped) return $("entities").replaceChildren(...entities.map(row));
  const rank = (k: string) => (GROUP_ORDER.includes(k) ? GROUP_ORDER.indexOf(k) : k ? GROUP_ORDER.length : GROUP_ORDER.length + 1);
  $("entities").replaceChildren(...[...groups].sort((a, b) => rank(a.kind) - rank(b.kind) || a.kind.localeCompare(b.kind)).flatMap((g) => {
    const open = !collapsed.has(g.kind);
    const toggle = el("button", { type: "button", ariaExpanded: String(open) },
      el("span", { className: "arrow", ariaHidden: "true" }), `${KIND_LABEL[g.kind] || g.kind || "Unknown type"} (${comma(g.entities)})`);
    toggle.addEventListener("click", () => { open ? collapsed.add(g.kind) : collapsed.delete(g.kind); load(); });
    return [el("tr", { className: "group-row" }, el("th", { colSpan: 3 }, toggle),
      el("td", { className: "num", textContent: comma(g.stories), title: "In all stories" }),
      el("td", { className: "num", textContent: comma(g.filtered), title: "In shown stories" })),
    ...(open ? entities.filter((e) => e.kind === g.kind).map(row) : [])];
  }));
}
function setAllOpen(open: boolean) {
  for (const g of listPage.groups) open ? collapsed.delete(g.kind) : collapsed.add(g.kind);
  load();
}
groupBy.addEventListener("change", () => { saveState({ selects: ["entity-group"] }); fromStart(); });
collapseAll.addEventListener("click", () => setAllOpen(false));
expandAll.addEventListener("click", () => setAllOpen(true));

function setViewCount(text: string) { $("view-count").textContent = text; }

// "Shown stories" are those Stories shows for this search: how many (Show), in its order, only
// the liked ones (Only Liked), its search text; from the URL, which carries them between pages.
function shownStories(params: URLSearchParams): URLSearchParams {
  const q = urlState();
  params.set("stories-shown", q.get("shown") || "200");
  params.set("stories-sort", q.get("sort") || "relevance");
  if (q.get("liked") === "1") params.set("stories-liked", "1");
  const text = textOf(parseTerms(q.get("q") || ""));
  if (text) params.set("stories-q", text);
  return params;
}

function kindNames(values: string[]): string[] {
  return values.map((k) => KIND_CHOICES.find((c) => c.value === k)!.name);
}

function listCountText(matched: number, total: number): string {
  const n = (x: number) => x.toLocaleString("en-US"); // 8,205
  const head = matched < total ? `Showing ${n(matched)} of ${n(total)} entities` : `Showing ${n(total)} entities`;
  const bits: string[] = [];
  const kinds = kindPicker.selected(), names = kindNames(kinds);
  if (names.length === 1) bits.push(`Only type "${names[0]}"`);
  else if (names.length === 2) bits.push(`Only types "${names[0]}" and "${names[1]}"`);
  else if (names.length > 2) bits.push(`Only types ${names.slice(0, -1).map((n) => `"${n}"`).join(", ")}, and "${names.at(-1)}"`);
  const scope = select("entity-scope").value;
  if (scope === "in") bits.push("i.e., only entities in the shown stories");
  else if (scope === "out") bits.push("i.e., only entities in no shown story");
  if (dropOutliers) bits.push("excluding outliers");
  const find = search().value.trim();
  if (find) bits.push(`search "${find}"`);
  return bits.length ? `${head} (${bits.join(", ")})` : head;
}

// Column headers drive the same sort as the filter panel's Sort select; a second click on
// In All Stories or In Shown Stories flips most ↔ least.
const SORT_FLIP: Record<string, string> = {
  most: "least", least: "most", "most-filtered": "least-filtered", "least-filtered": "most-filtered",
};
const SORT_ARIA: Record<string, string> = {
  most: "descending", least: "ascending", "most-filtered": "descending", "least-filtered": "ascending",
  alpha: "ascending", kind: "ascending", wiki: "ascending",
};
// spaCy WikiNER labels as short words for the Type column.
const KIND_LABEL: Record<string, string> = { PER: "Person", LOC: "Place", ORG: "Organisation", MISC: "Other" };

function markListSort() {
  const sort = select("entity-sort").value;
  for (const b of document.querySelectorAll<HTMLButtonElement>(".entity-table thead button[data-sort]")) {
    const key = b.dataset.sort!, active = sort === key || SORT_FLIP[key] === sort;
    if (active) b.setAttribute("aria-sort", SORT_ARIA[sort] || "ascending");
    else b.removeAttribute("aria-sort");
  }
}
for (const b of document.querySelectorAll<HTMLButtonElement>(".entity-table thead button[data-sort]")) {
  b.addEventListener("click", () => {
    const key = b.dataset.sort!, cur = select("entity-sort").value;
    select("entity-sort").value = cur === key && SORT_FLIP[key] ? SORT_FLIP[key] : key;
    fromStart();
  });
}

function showView(v: string) {
  view = v;
  for (const b of $("views").querySelectorAll("button")) b.setAttribute("aria-pressed", String(b.dataset.view === view));
  for (const name of VIEWS) $(`view-${name}`).hidden = name !== view;
  $("list-tools").hidden = view !== "list";
  for (const id of LIST_ONLY) select(id).disabled = view !== "list";
  listOutliers.disabled = view !== "list";
  const kindBtn = $("entity-kind").querySelector("button");
  if (kindBtn instanceof HTMLButtonElement) kindBtn.disabled = view !== "list";
  document.querySelector("main")!.classList.toggle("wide", view !== "list");
}
for (const b of $("views").querySelectorAll("button")) b.addEventListener("click", () => { showView(b.dataset.view!); load(); });
showView(view);

// ---------- coverage map ----------
// The most-mentioned entities, by their stories in the selection (x) and in all (y), both on log
// scales: the diagonal is "you see all of them", above it what the selection hides. Entities
// with the same counts share a bubble, sized by how many they are.
type Point = CoveragePoint & { hidden: number };
interface Cell { filtered: number; stories: number; items: Point[] }
interface Frame { w: number; h: number; top: number; x: (v: number) => number; y: (v: number) => number }
interface Box { x0: number; y0: number; x1: number; y1: number }
const canvas = $<HTMLCanvasElement>("coverage"), ctx = canvas.getContext("2d")!, tip = $("cov-tip");
const PAD = { left: 52, right: 14, top: 14, bottom: 40 };
let points: Point[] = [], cells: Cell[] = [], hover: Cell | null = null, lit: Cell | null = null, box: Box | null = null,
  picked: Point[] | null = null, colors = themeColors();
const log = (v: number) => Math.log10(v + 1);
const kind = (p: Point) => (!p.filtered ? "unseen" : p.hidden ? "partly" : "seen");

async function loadCoverage(find: string) {
  const params = shownStories(addSearch(new URLSearchParams({ q: find }), false));
  return cachedLoad("entities", "/api/entities/coverage", params, "Loading the coverage map…", $("view-count"), showCoverage);
}

function showCoverage({ points: pts, matched }: GetApi["/api/entities/coverage"]) {
  points = pts.map((p) => ({ ...p, hidden: p.stories - p.filtered }));
  const byCounts = new Map<string, Cell>();
  for (const p of points) {
    const key = `${p.filtered},${p.stories}`;
    if (!byCounts.has(key)) byCounts.set(key, { filtered: p.filtered, stories: p.stories, items: [] });
    byCounts.get(key)!.items.push(p);
  }
  cells = [...byCounts.values()];
  for (const c of cells) c.items.sort((a, b) => a.label.localeCompare(b.label));
  setViewCount(pts.length < matched ? `${pts.length} most-mentioned of ${matched} entities` : `${matched} entities`);
  picked = null;
  renderList();
  draw();
}

function frame(): Frame {
  const dpr = window.devicePixelRatio || 1, w = canvas.clientWidth, h = canvas.clientHeight;
  if (canvas.width !== Math.round(w * dpr) || canvas.height !== Math.round(h * dpr)) {
    canvas.width = Math.round(w * dpr);
    canvas.height = Math.round(h * dpr);
  }
  ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
  const top = Math.max(1, ...points.map((p) => p.stories));
  const pw = w - PAD.left - PAD.right, ph = h - PAD.top - PAD.bottom, span = log(top);
  return { w, h, top, x: (v) => PAD.left + (log(v) / span) * pw, y: (v) => PAD.top + ph - (log(v) / span) * ph };
}
const radius = (c: Cell) => Math.min(24, 3 + 2.2 * Math.sqrt(c.items.length - 1)); // area grows with the count
const at = (f: Frame, c: Cell) => ({ x: f.x(c.filtered), y: f.y(c.stories) });

function draw() {
  const f = frame();
  ctx.clearRect(0, 0, f.w, f.h);
  // What the selection hides: above the diagonal.
  ctx.fillStyle = rgba(colors.series[1], 0.06);
  ctx.beginPath();
  ctx.moveTo(f.x(0), f.y(0));
  ctx.lineTo(f.x(0), f.y(f.top));
  ctx.lineTo(f.x(f.top), f.y(f.top));
  ctx.closePath();
  ctx.fill();
  // Grid, ticks at 0, 1, 10, 100, ...
  ctx.font = "11px system-ui, sans-serif";
  ctx.fillStyle = colors.muted;
  ctx.strokeStyle = rgba(colors.muted, 0.18);
  ctx.lineWidth = 1;
  for (let t = 0; t <= f.top; t = t ? t * 10 : 1) {
    const x = f.x(t), y = f.y(t);
    ctx.beginPath(); ctx.moveTo(x, PAD.top); ctx.lineTo(x, f.h - PAD.bottom); ctx.moveTo(PAD.left, y); ctx.lineTo(f.w - PAD.right, y); ctx.stroke();
    ctx.textAlign = "center"; ctx.textBaseline = "top"; ctx.fillText(String(t), x, f.h - PAD.bottom + 4);
    ctx.textAlign = "right"; ctx.textBaseline = "middle"; ctx.fillText(String(t), PAD.left - 6, y);
  }
  ctx.textAlign = "center"; ctx.textBaseline = "bottom";
  ctx.fillText("stories in your selection →", PAD.left + (f.w - PAD.left - PAD.right) / 2, f.h - 4);
  ctx.save(); ctx.translate(12, PAD.top + (f.h - PAD.top - PAD.bottom) / 2); ctx.rotate(-Math.PI / 2);
  ctx.textBaseline = "top"; ctx.fillText("stories in all →", 0, 0); ctx.restore();
  // The diagonal: everything seen.
  ctx.strokeStyle = rgba(colors.muted, 0.6);
  ctx.setLineDash([4, 4]);
  ctx.beginPath(); ctx.moveTo(f.x(0), f.y(0)); ctx.lineTo(f.x(f.top), f.y(f.top)); ctx.stroke();
  ctx.setLineDash([]);
  // Bubbles, the biggest first so small ones stay on top: blue if you see some stories, orange if none.
  const inList = new Set(listed().map((p) => p.entity));
  for (const c of [...cells].sort((a, b) => b.items.length - a.items.length)) {
    const { x, y } = at(f, c), on = c === hover || c === lit, shown = c.items.some((p) => inList.has(p.entity));
    const color = c.filtered ? colors.series[0] : colors.series[1];
    ctx.fillStyle = rgba(color, on ? 0.9 : shown ? 0.5 : 0.12);
    ctx.beginPath(); ctx.arc(x, y, radius(c) + (on ? 2 : 0), 0, 2 * Math.PI); ctx.fill();
    if (on) { ctx.strokeStyle = color; ctx.lineWidth = 2; ctx.stroke(); ctx.lineWidth = 1; }
  }
  if (box) {
    ctx.strokeStyle = colors.accent;
    ctx.fillStyle = rgba(colors.accent, 0.08);
    ctx.fillRect(box.x0, box.y0, box.x1 - box.x0, box.y1 - box.y0);
    ctx.strokeRect(box.x0, box.y0, box.x1 - box.x0, box.y1 - box.y0);
  }
}

function cellAt(sx: number, sy: number): Cell | null {
  const f = frame();
  let best: Cell | null = null, bestD = Infinity;
  for (const c of cells) {
    const { x, y } = at(f, c), d = Math.hypot(x - sx, y - sy);
    if (d <= Math.max(6, radius(c)) && d < bestD) { best = c; bestD = d; }
  }
  return best;
}

function showTip(c: Cell | null, sx = 0, sy = 0) {
  if (!c) { tip.hidden = true; return; }
  const n = c.items.length, names = c.items.slice(0, 8).map((p) => p.label).join(", ");
  tip.replaceChildren(el("b", { textContent: n === 1 ? c.items[0].label : `${n} entities` }),
    el("small", { textContent: `${c.stories} stories in all, ${c.filtered} in your selection` }),
    n > 1 ? el("div", { textContent: names + (n > 8 ? `, and ${n - 8} more` : "") }) : "");
  tip.hidden = false;
  const tw = tip.offsetWidth, th = tip.offsetHeight, w = canvas.clientWidth, h = canvas.clientHeight;
  tip.style.left = `${Math.min(sx + 14, w - tw - 8)}px`;
  tip.style.top = `${sy + 14 + th > h ? sy - th - 10 : sy + 14}px`;
}

// The list beside the map: the bubbles clicked or boxed (picked), else them all; narrowed by its
// own search and show filter; most hidden first.
function listed(): Point[] {
  const find = $<HTMLInputElement>("cov-find").value.trim().toLocaleLowerCase(), show = select("cov-show").value;
  return (picked || points)
    .filter((p) => (show === "all" || kind(p) === show) && (!find || p.label.toLocaleLowerCase().includes(find)))
    .sort((a, b) => b.hidden - a.hidden || b.stories - a.stories || a.label.localeCompare(b.label));
}
function renderList() {
  const rows = listed();
  $("cov-count").textContent = `${rows.length} ${picked ? "picked" : "entities"}`;
  $("cov-clear").hidden = !picked;
  $("cov-list").replaceChildren(...rows.map((e) => {
    const li = el("li", { className: kind(e) === "unseen" ? "unseen" : e.hidden ? "" : "in-filter" },
      el("a", { href: storiesFor(e), textContent: e.label, title: kind(e) === "unseen" ? "None of its stories are in your selection" : "" }),
      e.wikipedia ? el("a", { className: "wiki", href: e.wikipedia, target: "_blank", rel: "noopener", textContent: "Wikipedia ↗" }) : "",
      el("small", { textContent: String(e.stories), title: "Stories" }),
      el("small", { textContent: String(e.filtered), title: "Stories in the current filter (your sources and languages)" }));
    li.addEventListener("mouseenter", () => { lit = cells.find((c) => c.items.includes(e)) || null; draw(); });
    li.addEventListener("mouseleave", () => { lit = null; draw(); });
    return li;
  }));
}
$("cov-find").addEventListener("input", () => { renderList(); draw(); });
$("cov-show").addEventListener("change", () => { renderList(); draw(); });
$("cov-clear").addEventListener("click", () => { picked = null; renderList(); draw(); });

const local = (e: PointerEvent) => { const r = canvas.getBoundingClientRect(); return { x: e.clientX - r.left, y: e.clientY - r.top }; };
let down: { x: number; y: number } | null = null;
canvas.addEventListener("pointerdown", (e) => { down = local(e); canvas.setPointerCapture(e.pointerId); });
canvas.addEventListener("pointermove", (e) => {
  const m = local(e);
  if (down && Math.hypot(m.x - down.x, m.y - down.y) > 4) {
    box = { x0: Math.min(down.x, m.x), y0: Math.min(down.y, m.y), x1: Math.max(down.x, m.x), y1: Math.max(down.y, m.y) };
    showTip(null);
  } else if (!down) {
    hover = cellAt(m.x, m.y);
    canvas.style.cursor = hover ? "pointer" : "crosshair";
    showTip(hover, m.x, m.y);
  }
  draw();
});
canvas.addEventListener("pointerup", (e) => {
  const m = local(e);
  if (box) {
    const f = frame(), b = box;
    picked = cells.filter((c) => { const { x, y } = at(f, c); return x >= b.x0 && x <= b.x1 && y >= b.y0 && y <= b.y1; })
      .flatMap((c) => c.items);
    box = null;
    renderList();
  } else if (down) {
    const c = cellAt(m.x, m.y);
    if (c) { picked = c.items; renderList(); }
  }
  down = null;
  draw();
});
canvas.addEventListener("pointerleave", () => { if (!down) { hover = null; showTip(null); draw(); } });
new ResizeObserver(() => { if (view === "coverage") draw(); }).observe(canvas);
matchMedia("(prefers-color-scheme: dark)").addEventListener("change", () => { colors = themeColors(); draw(); drawDist(); if (view === "relationships") drawRel(); });

// ---------- distribution ----------
// Entities along the bottom, commonest first. Two counts share the left axis (stories in the
// whole collection, and in the current sources and languages). Inverse document frequency is
// log(collection size / stories); it stays on the right axis so a small logarithm is still visible.
// Discard outliers removes entities above the Tukey fence on story count. The strip under the
// labels is the whole series; drag its band to zoom the chart to that span.
const distCanvas = $<HTMLCanvasElement>("distribution"), distCtx = distCanvas.getContext("2d")!, distTip = $("dist-tip");
const distOutliers = $<HTMLInputElement>("dist-outliers");
const distReset = $<HTMLButtonElement>("dist-reset");
const DPAD = { left: 72, right: 76, top: 14 };
const DIST_LABEL = 100, DIST_OVERVIEW = 48, DIST_GAP = 10, DIST_HANDLE = 7;
let distRaw: DistributionPoint[] = [], distBase: DistributionPoint[] = [], distVisible: DistributionPoint[] = [];
let distMatched = 0, distStart = 0, distEnd = 0, distHover = -1, distEmpty = ""; // nothing to say until the first load answers
distOutliers.checked = dropOutliers;
type DistBrush = { kind: "move" | "left" | "right" | "create"; x0: number; start: number; end: number; moved: boolean } | null;
let distBrush: DistBrush = null, distSkipClick = false;

function axisMax(max: number, integer: boolean): { top: number; step: number } {
  if (max <= 0) return { top: 1, step: 1 };
  const rough = max / 4, pow = 10 ** Math.floor(Math.log10(rough));
  let step = [1, 2, 5, 10].map((m) => m * pow).find((s) => rough <= s)!;
  if (integer) step = Math.max(1, step);
  return { top: Math.max(step, Math.ceil((max - 1e-9) / step) * step), step };
}
const axisNum = (v: number) => Math.abs(v) >= 10 || Number.isInteger(v) ? String(Math.round(v))
  : v.toFixed(2).replace(/0+$/, "").replace(/\.$/, "");

// Entities whose story count is above Q3 + 1.5×IQR (Tukey's upper fence). Kept when there are
// too few points for quartiles, or when none would remain.
function withoutOutliers(points: DistributionPoint[]): DistributionPoint[] {
  if (points.length < 8) return points;
  const sorted = points.map((p) => p.stories).sort((a, b) => a - b);
  const q = (p: number) => {
    const i = (sorted.length - 1) * p, lo = Math.floor(i), hi = Math.ceil(i);
    return sorted[lo] + (sorted[hi] - sorted[lo]) * (i - lo);
  };
  const fence = q(0.75) + 1.5 * (q(0.75) - q(0.25));
  const kept = points.filter((p) => p.stories <= fence);
  return kept.length >= 4 && kept.length < points.length ? kept : points;
}

function setDistBase(resetRange: boolean) {
  distBase = dropOutliers ? withoutOutliers(distRaw) : distRaw.slice();
  if (resetRange || distEnd <= distStart || distStart < 0 || distEnd > distBase.length) {
    distStart = 0;
    distEnd = distBase.length;
  } else {
    distEnd = Math.min(distEnd, distBase.length);
    distStart = Math.min(distStart, Math.max(0, distEnd - 1));
  }
  distVisible = distBase.slice(distStart, distEnd);
  distReset.hidden = !(distBase.length && (distStart > 0 || distEnd < distBase.length));
}

function distCountText(): string {
  const shown = distVisible.length, base = distBase.length, raw = distRaw.length;
  const of = distMatched > raw ? `${raw} most-mentioned of ${distMatched}` : `${distMatched}`;
  if (!raw) return `${distMatched} entities`;
  if (shown < base) return `${shown} of ${base} entities` + (base < raw ? ` (${raw - base} outliers discarded)` : "");
  if (base < raw) return `${base} of ${of} entities (${raw - base} outliers discarded)`;
  return raw < distMatched ? `${raw} most-mentioned of ${distMatched} entities` : `${distMatched} entities`;
}

interface DistGeom {
  w: number; h: number; n: number; nBase: number; pw: number; ph: number;
  leftTop: number; leftStep: number; rightTop: number; rightStep: number;
  labelTop: number; ovTop: number; ovH: number; ovStories: number;
  x: (i: number) => number; yL: (v: number) => number; yR: (v: number) => number;
  ox: (i: number) => number; oy: (v: number) => number;
  brush: { x0: number; x1: number };
}
function distGeom(): DistGeom | null {
  const w = distCanvas.clientWidth, h = distCanvas.clientHeight;
  if (!w || !h) return null;
  const nBase = distBase.length, n = distVisible.length;
  const bottom = DIST_LABEL + DIST_GAP + DIST_OVERVIEW;
  const pw = w - DPAD.left - DPAD.right, ph = h - DPAD.top - bottom;
  const left = axisMax(Math.max(0, ...distVisible.map((p) => Math.max(p.stories, p.filtered))), true);
  const right = axisMax(Math.max(0, ...distVisible.map((p) => p.idf)), false);
  const ovStories = Math.max(1, ...distBase.map((p) => p.stories), 1);
  const labelTop = DPAD.top + ph + 8, ovTop = h - DIST_OVERVIEW - 8, ovH = DIST_OVERVIEW;
  const ox = (i: number) => DPAD.left + (nBase <= 1 ? pw / 2 : (i / Math.max(1, nBase - 1)) * pw);
  const x0 = nBase ? ox(distStart) : DPAD.left, x1 = nBase ? ox(Math.max(distStart, distEnd - 1)) : DPAD.left + pw;
  return {
    w, h, n, nBase, pw, ph, leftTop: left.top, leftStep: left.step, rightTop: right.top, rightStep: right.step,
    labelTop, ovTop, ovH, ovStories,
    x: (i) => DPAD.left + (n <= 1 ? pw / 2 : (i + 0.5) * (pw / n)),
    yL: (v) => DPAD.top + ph - (v / left.top) * ph,
    yR: (v) => DPAD.top + ph - (v / right.top) * ph,
    ox, oy: (v) => ovTop + ovH - (v / ovStories) * ovH,
    brush: { x0: Math.min(x0, x1), x1: Math.max(x0, x1) },
  };
}

function strokeSeries(
  values: number[], xAt: (i: number) => number, y: (v: number) => number, color: string, width: number, dots: boolean,
) {
  if (!values.length) return;
  distCtx.strokeStyle = color;
  distCtx.lineWidth = width;
  distCtx.lineJoin = "round";
  distCtx.beginPath();
  values.forEach((v, i) => { const x = xAt(i), yy = y(v); if (i) distCtx.lineTo(x, yy); else distCtx.moveTo(x, yy); });
  distCtx.stroke();
  if (dots) {
    distCtx.fillStyle = color;
    values.forEach((v, i) => { distCtx.beginPath(); distCtx.arc(xAt(i), y(v), 3, 0, 2 * Math.PI); distCtx.fill(); });
  }
}

async function loadDistribution(find: string) {
  const params = shownStories(addSearch(new URLSearchParams({ q: find }), false));
  return cachedLoad("entities", "/api/entities/distribution", params, "Loading the distribution…", $("view-count"),
    (got) => showDistribution(got, find));
}

function showDistribution({ points, matched }: GetApi["/api/entities/distribution"], find: string) {
  distRaw = points;
  distMatched = matched;
  distHover = -1;
  distBrush = null;
  distEmpty = find ? "No matching entities." : "No entities in any story yet.";
  distTip.hidden = true;
  setDistBase(true);
  setViewCount(distCountText());
  drawDist();
}

function drawDist() {
  const g = distGeom();
  if (!g) return;
  const dpr = window.devicePixelRatio || 1, bw = Math.round(g.w * dpr), bh = Math.round(g.h * dpr);
  if (distCanvas.width !== bw || distCanvas.height !== bh) { distCanvas.width = bw; distCanvas.height = bh; }
  distCtx.setTransform(dpr, 0, 0, dpr, 0, 0);
  distCtx.setLineDash([]);
  distCtx.clearRect(0, 0, g.w, g.h);
  if (!g.nBase) {
    distCtx.fillStyle = colors.muted;
    distCtx.font = "14px system-ui, sans-serif";
    distCtx.textAlign = "center";
    distCtx.textBaseline = "middle";
    distCtx.fillText(distEmpty, g.w / 2, g.h / 2);
    return;
  }
  distCtx.font = "11px system-ui, sans-serif";
  distCtx.lineWidth = 1;
  distCtx.textAlign = "right";
  distCtx.textBaseline = "middle";
  for (let v = 0; v <= g.leftTop + g.leftStep * 0.01; v += g.leftStep) {
    const y = g.yL(v);
    distCtx.strokeStyle = rgba(colors.muted, 0.18);
    distCtx.beginPath();
    distCtx.moveTo(DPAD.left, y);
    distCtx.lineTo(g.w - DPAD.right, y);
    distCtx.stroke();
    distCtx.fillStyle = colors.muted;
    distCtx.fillText(axisNum(v), DPAD.left - 6, y);
  }
  distCtx.textAlign = "left";
  distCtx.fillStyle = colors.series[2];
  for (let v = 0; v <= g.rightTop + g.rightStep * 0.01; v += g.rightStep)
    distCtx.fillText(axisNum(v), g.w - DPAD.right + 6, g.yR(v));
  distCtx.fillStyle = colors.muted;
  distCtx.textAlign = "center";
  distCtx.save();
  distCtx.translate(16, DPAD.top + g.ph / 2);
  distCtx.rotate(-Math.PI / 2);
  distCtx.textBaseline = "top";
  distCtx.fillText("occurrences →", 0, 0);
  distCtx.restore();
  distCtx.save();
  distCtx.translate(g.w - 16, DPAD.top + g.ph / 2);
  distCtx.rotate(Math.PI / 2);
  distCtx.textBaseline = "top";
  distCtx.fillStyle = colors.series[2];
  distCtx.fillText("inverse document frequency →", 0, 0);
  distCtx.restore();
  if (distHover >= 0) {
    const x = g.x(distHover);
    distCtx.strokeStyle = rgba(colors.muted, 0.45);
    distCtx.beginPath();
    distCtx.moveTo(x, DPAD.top);
    distCtx.lineTo(x, DPAD.top + g.ph);
    distCtx.stroke();
  }
  strokeSeries(distVisible.map((p) => p.stories), g.x, g.yL, colors.series[0], 2.5, g.n <= 80);
  distCtx.setLineDash([6, 4]);
  strokeSeries(distVisible.map((p) => p.filtered), g.x, g.yL, colors.series[1], 2, g.n <= 80);
  distCtx.setLineDash([]);
  strokeSeries(distVisible.map((p) => p.idf), g.x, g.yR, colors.series[2], 2, g.n <= 80);
  const step = Math.max(1, Math.ceil(22 / (g.pw / Math.max(1, g.n))));
  const labeled = new Set<number>();
  for (let i = 0; i < g.n; i += step) labeled.add(i);
  if (g.n) labeled.add(g.n - 1);
  const prev = [...labeled].filter((i) => i < g.n - 1).at(-1);
  if (prev !== undefined && g.x(g.n - 1) - g.x(prev) < 18) labeled.delete(prev);
  distCtx.font = "11px system-ui, sans-serif";
  distCtx.textAlign = "left";
  distCtx.textBaseline = "middle";
  for (const i of labeled) {
    const name = distVisible[i].label, shown = name.length > 18 ? `${name.slice(0, 17)}…` : name;
    distCtx.fillStyle = i === distHover ? colors.text : colors.muted;
    distCtx.save();
    distCtx.translate(g.x(i), g.labelTop);
    distCtx.rotate(Math.PI / 2);
    distCtx.fillText(shown, 0, 0);
    distCtx.restore();
  }
  if (distHover >= 0) {
    const p = distVisible[distHover], x = g.x(distHover);
    for (const [y, color] of [[g.yL(p.stories), colors.series[0]], [g.yL(p.filtered), colors.series[1]], [g.yR(p.idf), colors.series[2]]] as const) {
      distCtx.fillStyle = color;
      distCtx.beginPath();
      distCtx.arc(x, y, 4.5, 0, 2 * Math.PI);
      distCtx.fill();
    }
  }
  // Overview: the whole series, with a draggable band for the zoomed span.
  distCtx.fillStyle = rgba(colors.muted, 0.08);
  distCtx.fillRect(DPAD.left, g.ovTop, g.pw, g.ovH);
  strokeSeries(distBase.map((p) => p.stories), g.ox, g.oy, rgba(colors.series[0], 0.7), 1.25, false);
  distCtx.setLineDash([4, 3]);
  strokeSeries(distBase.map((p) => p.filtered), g.ox, g.oy, rgba(colors.series[1], 0.7), 1, false);
  distCtx.setLineDash([]);
  const idfTop = Math.max(1e-6, ...distBase.map((p) => p.idf));
  strokeSeries(distBase.map((p) => p.idf), g.ox, (v) => g.ovTop + g.ovH - (v / idfTop) * g.ovH, rgba(colors.series[2], 0.7), 1, false);
  distCtx.fillStyle = rgba(colors.muted, 0.28);
  distCtx.fillRect(DPAD.left, g.ovTop, g.brush.x0 - DPAD.left, g.ovH);
  distCtx.fillRect(g.brush.x1, g.ovTop, DPAD.left + g.pw - g.brush.x1, g.ovH);
  distCtx.strokeStyle = colors.accent;
  distCtx.lineWidth = 1.5;
  distCtx.strokeRect(g.brush.x0, g.ovTop, Math.max(2, g.brush.x1 - g.brush.x0), g.ovH);
  distCtx.fillStyle = colors.accent;
  for (const x of [g.brush.x0, g.brush.x1]) {
    distCtx.fillRect(x - 2, g.ovTop + 6, 4, g.ovH - 12);
  }
  distCtx.fillStyle = colors.muted;
  distCtx.font = "11px system-ui, sans-serif";
  distCtx.textAlign = "left";
  distCtx.textBaseline = "bottom";
  distCtx.fillText("Drag to zoom", DPAD.left, g.ovTop - 2);
}

function distIndex(sx: number, sy: number): number {
  const g = distGeom();
  if (!g?.n || sx < DPAD.left || sx > g.w - DPAD.right || sy < DPAD.top || sy > DPAD.top + g.ph) return -1;
  if (g.n === 1) return 0;
  const i = Math.floor((sx - DPAD.left) / (g.pw / g.n));
  return i >= 0 && i < g.n ? i : -1;
}

function distBaseIndex(sx: number, g: DistGeom): number {
  if (!g.nBase) return 0;
  if (g.nBase === 1) return 0;
  const t = (sx - DPAD.left) / g.pw;
  return Math.max(0, Math.min(g.nBase - 1, Math.round(t * (g.nBase - 1))));
}

function showDistTip(i: number, sx: number, sy: number) {
  if (i < 0) { distTip.hidden = true; return; }
  const p = distVisible[i];
  distTip.replaceChildren(
    el("b", { textContent: p.label }),
    el("div", { textContent: `Total corpus: ${p.stories}` }),
    el("div", { textContent: `Shown stories: ${p.filtered}` }),
    el("div", { textContent: `Inverse document frequency: ${p.idf >= 10 ? p.idf.toFixed(1) : p.idf.toFixed(3)}` }));
  distTip.hidden = false;
  const tw = distTip.offsetWidth, th = distTip.offsetHeight, w = distCanvas.clientWidth, h = distCanvas.clientHeight;
  distTip.style.left = `${Math.min(sx + 14, w - tw - 8)}px`;
  distTip.style.top = `${sy + 14 + th > h ? sy - th - 10 : sy + 14}px`;
}

function brushCursor(sx: number, g: DistGeom): string {
  if (Math.abs(sx - g.brush.x0) <= DIST_HANDLE || Math.abs(sx - g.brush.x1) <= DIST_HANDLE) return "ew-resize";
  if (sx >= g.brush.x0 && sx <= g.brush.x1) return "grab";
  return "crosshair";
}

function applyBrush(sx: number) {
  const g = distGeom();
  if (!g || !distBrush) return;
  const i = distBaseIndex(sx, g);
  if (distBrush.kind === "create") {
    const a = distBaseIndex(distBrush.x0, g), lo = Math.min(a, i), hi = Math.max(a, i);
    distStart = lo;
    distEnd = hi + 1;
  } else if (distBrush.kind === "left") {
    distStart = Math.min(i, distBrush.end - 1);
    distEnd = distBrush.end;
  } else if (distBrush.kind === "right") {
    distStart = distBrush.start;
    distEnd = Math.max(i + 1, distBrush.start + 1);
  } else {
    const width = distBrush.end - distBrush.start;
    const delta = i - distBaseIndex(distBrush.x0, g);
    distStart = Math.max(0, Math.min(g.nBase - width, distBrush.start + delta));
    distEnd = distStart + width;
  }
  if (Math.abs(sx - distBrush.x0) > 3) distBrush.moved = true;
  distVisible = distBase.slice(distStart, distEnd);
  distReset.hidden = !(distBase.length && (distStart > 0 || distEnd < distBase.length));
  distHover = -1;
  showDistTip(-1, 0, 0);
  setViewCount(distCountText());
  drawDist();
}

const distLocal = (e: PointerEvent) => { const r = distCanvas.getBoundingClientRect(); return { x: e.clientX - r.left, y: e.clientY - r.top }; };
distCanvas.addEventListener("pointerdown", (e) => {
  const m = distLocal(e), g = distGeom();
  if (!g?.nBase || m.y < g.ovTop || m.y > g.ovTop + g.ovH || m.x < DPAD.left - DIST_HANDLE || m.x > g.w - DPAD.right + DIST_HANDLE) return;
  const kind = Math.abs(m.x - g.brush.x0) <= DIST_HANDLE ? "left"
    : Math.abs(m.x - g.brush.x1) <= DIST_HANDLE ? "right"
      : m.x >= g.brush.x0 && m.x <= g.brush.x1 ? "move" : "create";
  distBrush = { kind, x0: m.x, start: distStart, end: distEnd, moved: false };
  try { distCanvas.setPointerCapture(e.pointerId); } catch { /* synthetic events may lack a capture target */ }
  if (kind === "create") applyBrush(m.x);
  e.preventDefault();
});
distCanvas.addEventListener("pointermove", (e) => {
  const m = distLocal(e), g = distGeom();
  if (distBrush) { applyBrush(m.x); distCanvas.style.cursor = distBrush.kind === "move" ? "grabbing" : "ew-resize"; return; }
  if (g && m.y >= g.ovTop && m.y <= g.ovTop + g.ovH) {
    distCanvas.style.cursor = brushCursor(m.x, g);
    if (distHover !== -1) { distHover = -1; drawDist(); }
    showDistTip(-1, 0, 0);
    return;
  }
  const i = distIndex(m.x, m.y);
  distCanvas.style.cursor = i < 0 ? "crosshair" : "pointer";
  if (i !== distHover) { distHover = i; drawDist(); }
  showDistTip(i, m.x, m.y);
});
distCanvas.addEventListener("pointerup", () => {
  if (!distBrush) return;
  distSkipClick = true; // the click that follows a brush must not open Stories
  distBrush = null;
  setViewCount(distCountText());
  drawDist();
});
distCanvas.addEventListener("pointercancel", () => { distBrush = null; });
distCanvas.addEventListener("pointerleave", () => {
  if (distBrush) return;
  distHover = -1;
  showDistTip(-1, 0, 0);
  drawDist();
});
distCanvas.addEventListener("click", (e) => {
  if (distSkipClick) { distSkipClick = false; return; }
  const m = distLocal(e), g = distGeom();
  if (g && m.y >= g.ovTop) return;
  const i = distIndex(m.x, m.y);
  if (i >= 0) location.href = storiesFor(distVisible[i]);
});
function setDropOutliers(on: boolean) {
  dropOutliers = on;
  listOutliers.checked = on;
  distOutliers.checked = on;
}

listOutliers.addEventListener("change", () => { setDropOutliers(listOutliers.checked); fromStart(); });
distOutliers.addEventListener("change", () => {
  setDropOutliers(distOutliers.checked);
  setDistBase(true);
  setViewCount(distCountText());
  saveState({ selects: SELECTS, extra: { "entity-q": search().value.trim(), "entity-page": pageNo > 1 ? String(pageNo) : "",
    "entity-view": "distribution", "entity-outliers": dropOutliers ? "1" : "" } });
  drawDist();
});
distReset.addEventListener("click", () => {
  distStart = 0;
  distEnd = distBase.length;
  setDistBase(false);
  setViewCount(distCountText());
  drawDist();
});
new ResizeObserver(() => { if (view === "distribution") drawDist(); }).observe(distCanvas);

// A new search, filter, sort, scope or page size starts again at page 1.
function fromStart() { pageNo = 1; load(); }
for (const id of SELECTS) $(id).addEventListener("change", fromStart);
$("prev").addEventListener("click", () => { pageNo -= 1; load(); window.scrollTo(0, 0); });
$("next").addEventListener("click", () => { pageNo += 1; load(); window.scrollTo(0, 0); });
// Its search box finds entities, not stories: no label pills or text clauses here.
// After the features: whether the beta charts' views are there decides which view this is.
// At first, one "Loading entities…" for the moods and the entities alike, not one after the other.
void loading("Loading entities…", Promise.all([searchControls(fromStart, { box: false, silent: true }), ensureFeatures()])
  .then(async ([c]) => { controls = c; await load(); }));

// ---------- relationships ----------
// The entities in the most shown stories around a circle, a coloured wedge per type (people,
// organisations, places, other), each a dot; a curve through the middle joins two that share
// stories, thicker and stronger the more they share. Hover: an entity's links, the rest faded.
const relCanvas = $<HTMLCanvasElement>("relationships"), relCtx = relCanvas.getContext("2d")!, relTip = $("rel-tip");
const REL_KINDS = ["PER", "ORG", "LOC", "MISC", ""]; // the wedges, in this order round the circle
const REL_NAMES: Record<string, string> = { PER: "People", ORG: "Organisations", LOC: "Places", MISC: "Other", "": "Unknown type" };
interface RelNode { entity: string; label: string; kind: string; stories: number; angle: number; x: number; y: number; labelW: number }
let rel: { nodes: RelNode[]; links: { source: number; target: number; stories: number }[]; stories: number; matched: number } = { nodes: [], links: [], stories: 0, matched: 0 };
let relHover = -1, relLoaded = false;
const relPicked = new Set<string>(); // selected entities (by id): only their links show

async function loadRelationships(find: string) {
  const params = shownStories(addSearch(new URLSearchParams({ q: find, limit: select("rel-limit").value }), false));
  for (const k of kindPicker.selected()) params.append("kind", k);
  return cachedLoad("entities", "/api/entities/relationships", params, "Loading the relationships…", $("view-count"), showRelationships);
}

function showRelationships(got: GetApi["/api/entities/relationships"]) {
  relLoaded = true;
  // Round the circle by type, then by stories within each.
  const order = (k: string) => REL_KINDS.indexOf(REL_KINDS.includes(k) ? k : "");
  const nodes = got.nodes.map((n, i) => ({ ...n, i })).sort((a, b) => order(a.kind) - order(b.kind) || b.stories - a.stories);
  const at = new Map(nodes.map((n, j) => [n.i, j]));
  rel = { nodes: nodes.map((n) => ({ ...n, angle: 0, x: 0, y: 0, labelW: 0 })),
    links: got.links.map((l) => ({ source: at.get(l.source)!, target: at.get(l.target)!, stories: l.stories })), stories: got.stories, matched: got.matched };
  relHover = -1;
  relTip.hidden = true;
  for (const id of [...relPicked]) if (!rel.nodes.some((x) => x.entity === id)) relPicked.delete(id); // gone from the diagram
  syncRelClear();
  const n = (x: number) => x.toLocaleString("en-US");
  setViewCount(`${n(rel.nodes.length)} of ${n(rel.matched)} entities from ${n(rel.stories)} shown stories`);
  // How many to show: steps up to all there are in the shown stories.
  const pick = select("rel-limit"), chosen = pick.value;
  const steps = [30, 60, 100, 150, 250, 400, 600, 1000].filter((x) => x < rel.matched);
  pick.replaceChildren(...steps.map((x) => el("option", { value: String(x), textContent: comma(x) })),
    el("option", { value: "0", textContent: `All (${n(rel.matched)})` }));
  pick.value = [...pick.options].some((o) => o.value === chosen) ? chosen : rel.nodes.length >= rel.matched ? "0" : String(steps.at(-1) ?? 0);
  drawRel();
}

const LABEL_GAP = 20; // from the circle to where a name starts
function relGeom() {
  const w = relCanvas.clientWidth, h = relCanvas.clientHeight;
  return { w, h, cx: w / 2, cy: h / 2, r: Math.max(60, Math.min(w, h) / 2 - 150) };
}

function drawRel() {
  const { w, h, cx, cy, r } = relGeom();
  if (!w) return;
  const dpr = window.devicePixelRatio || 1;
  if (relCanvas.width !== Math.round(w * dpr) || relCanvas.height !== Math.round(h * dpr)) { relCanvas.width = Math.round(w * dpr); relCanvas.height = Math.round(h * dpr); }
  relCtx.setTransform(dpr, 0, 0, dpr, 0, 0);
  relCtx.clearRect(0, 0, w, h);
  const n = rel.nodes.length;
  if (!n) {
    if (!relLoaded) return; // nothing to say until the first load
    relCtx.fillStyle = colors.muted;
    relCtx.font = "14px system-ui, sans-serif";
    relCtx.textAlign = "center";
    relCtx.textBaseline = "middle";
    relCtx.fillText("No entities in the shown stories.", cx, cy);
    return;
  }
  // Places round the circle: a gap between wedges, the rest shared out evenly by entity.
  const kinds = REL_KINDS.filter((k) => rel.nodes.some((x) => (REL_KINDS.includes(x.kind) ? x.kind : "") === k));
  const gap = kinds.length > 1 ? 0.06 : 0, step = (2 * Math.PI - gap * kinds.length) / n;
  let a = -Math.PI / 2;
  const wedges: { kind: string; from: number; to: number }[] = [];
  for (const k of kinds) {
    const from = a;
    for (const node of rel.nodes) if ((REL_KINDS.includes(node.kind) ? node.kind : "") === k) {
      node.angle = a + step / 2;
      node.x = cx + r * Math.cos(node.angle);
      node.y = cy + r * Math.sin(node.angle);
      a += step;
    }
    wedges.push({ kind: k, from, to: a });
    a += gap;
  }
  const color = (k: string) => colors.series[REL_KINDS.indexOf(REL_KINDS.includes(k) ? k : "")];
  // Colour by type (the wedge's), or by popularity: a blue from light to dark by percentile, each
  // entity's place among them all by stories (equal ones share the middle of theirs), so the
  // shades spread evenly over the entities (most have few stories: by count, nearly all were
  // pale); the darkest the most popular. The wedges stay by type (grey by popularity).
  const byPopularity = select("rel-color").value === "popularity";
  const mostStories = Math.max(1, ...rel.nodes.map((x) => x.stories));
  const sorted = rel.nodes.map((x) => x.stories).sort((a, b) => a - b);
  const levels = [...new Set(sorted)];
  const rank = new Map(levels.map((v) => [v, sorted.length > 1 ? (sorted.indexOf(v) + sorted.lastIndexOf(v)) / 2 / (sorted.length - 1) : 1]));
  const nodeColor = (x: RelNode) => (byPopularity ? popularityBlue(rank.get(x.stories) ?? 0) : color(x.kind));
  const wedgeColor = (k: string) => (byPopularity ? colors.muted : color(k));
  // The wedges: a coloured band outside the dots, named.
  for (const wdg of wedges) {
    relCtx.strokeStyle = rgba(wedgeColor(wdg.kind), 0.85);
    relCtx.lineWidth = 10;
    relCtx.beginPath();
    relCtx.arc(cx, cy, r + 10, wdg.from, wdg.to);
    relCtx.stroke();
  }
  // The links: a curve through the middle, under the dots.
  const max = Math.max(1, ...rel.links.map((l) => l.stories)), min = Number(select("rel-min").value);
  const picked = new Set(rel.nodes.flatMap((x, i) => (relPicked.has(x.entity) ? [i] : [])));
  const shows = (l: { source: number; target: number; stories: number }) => l.stories >= min && (!picked.size || picked.has(l.source) || picked.has(l.target));
  for (const l of rel.links) {
    if (!shows(l)) continue;
    const s = rel.nodes[l.source], t = rel.nodes[l.target];
    const on = relHover < 0 || l.source === relHover || l.target === relHover;
    relCtx.strokeStyle = rgba(nodeColor(s), on ? 0.15 + 0.6 * (l.stories / max) : 0.04);
    relCtx.lineWidth = 0.6 + 4 * Math.sqrt(l.stories / max);
    relCtx.beginPath();
    relCtx.moveTo(s.x, s.y);
    relCtx.quadraticCurveTo(cx, cy, t.x, t.y);
    relCtx.stroke();
  }
  // The dots, sized by stories, and the names, outward.
  const most = Math.max(1, ...rel.nodes.map((x) => x.stories));
  // Bright: with a hover, it and its partners; else with a selection, the selected and theirs; else all.
  const focus = relHover >= 0 ? new Set([relHover]) : picked;
  const linked = new Set(rel.links.filter((l) => shows(l) && (focus.has(l.source) || focus.has(l.target))).flatMap((l) => [l.source, l.target]));
  relCtx.font = "11px system-ui, sans-serif";
  relCtx.textBaseline = "middle";
  rel.nodes.forEach((node, i) => {
    const on = !focus.size || focus.has(i) || linked.has(i);
    const size = 2.5 + 4 * Math.sqrt(node.stories / most);
    relCtx.fillStyle = rgba(nodeColor(node), on ? 1 : 0.25);
    relCtx.beginPath();
    relCtx.arc(node.x, node.y, size, 0, 2 * Math.PI);
    relCtx.fill();
    if (picked.has(i)) { // selected: ringed
      relCtx.strokeStyle = colors.text;
      relCtx.lineWidth = 2;
      relCtx.beginPath();
      relCtx.arc(node.x, node.y, size + 3, 0, 2 * Math.PI);
      relCtx.stroke();
    }
    const flip = Math.cos(node.angle) < 0, name = node.label.length > 22 ? `${node.label.slice(0, 21)}…` : node.label;
    relCtx.save();
    relCtx.translate(cx + (r + LABEL_GAP) * Math.cos(node.angle), cy + (r + LABEL_GAP) * Math.sin(node.angle));
    relCtx.rotate(flip ? node.angle + Math.PI : node.angle);
    relCtx.textAlign = flip ? "right" : "left";
    relCtx.fillStyle = rgba(nodeColor(node), on ? 1 : 0.3); // as its dot
    if (i === relHover || picked.has(i)) relCtx.font = "bold 11px system-ui, sans-serif";
    relCtx.fillText(name, 0, 0);
    node.labelW = relCtx.measureText(name).width; // for relAt
    relCtx.font = "11px system-ui, sans-serif";
    relCtx.restore();
  });
  // A key, top left: each wedge's colour and name, or the blues from fewest stories to most.
  relCtx.textAlign = "left";
  if (byPopularity) {
    for (let k = 0; k < 100; k++) { relCtx.fillStyle = popularityBlue(k / 99); relCtx.fillRect(12 + k * 1.4, 14, 1.5, 10); }
    relCtx.fillStyle = colors.muted;
    relCtx.fillText(`${levels[0] ?? 1} ${levels[0] === 1 ? "story" : "stories"}`, 12, 34);
    relCtx.textAlign = "right";
    relCtx.fillText(`${mostStories} stories`, 152, 34);
    relCtx.textAlign = "left";
    relCtx.fillText("(by percentile)", 12, 50);
    return;
  }
  wedges.forEach((wdg, i) => {
    relCtx.fillStyle = color(wdg.kind);
    relCtx.fillRect(12, 14 + i * 18, 10, 10);
    relCtx.fillStyle = colors.muted;
    relCtx.fillText(REL_NAMES[wdg.kind], 28, 19 + i * 18);
  });
}

// A blue for t from 0 (least) to 1 (most popular), the most standing out from the background:
// two gradients: light to dark (#c6dbef to #08306b) on a light one, mid to near-white blue
// (#3d78c4 to #e6f6ff) on a dark one.
function isDarkBackground(): boolean {
  const n = parseInt((colors.surface || "#ffffff").slice(1), 16);
  return 0.299 * (n >> 16) + 0.587 * ((n >> 8) & 255) + 0.114 * (n & 255) < 128;
}
function popularityBlue(t: number): string {
  const dark = isDarkBackground();
  const a = dark ? [0x3d, 0x78, 0xc4] : [0xc6, 0xdb, 0xef], b = dark ? [0xe6, 0xf6, 0xff] : [0x08, 0x30, 0x6b], u = Math.min(1, Math.max(0, t));
  return `#${a.map((v, i) => Math.round(v + (b[i] - v) * u).toString(16).padStart(2, "0")).join("")}`;
}

function relAt(e: MouseEvent): number {
  const box = relCanvas.getBoundingClientRect(), x = e.clientX - box.left, y = e.clientY - box.top;
  let best = -1, dist = 12;
  rel.nodes.forEach((n, i) => { const d = Math.hypot(n.x - x, n.y - y); if (d < dist) { dist = d; best = i; } });
  if (best >= 0) return best;
  // Its name: drawn along its spoke from LABEL_GAP outside the circle, outwards, about 11px high.
  const { cx, cy, r } = relGeom(), dx = x - cx, dy = y - cy, from = r + LABEL_GAP;
  rel.nodes.forEach((n, i) => {
    const along = dx * Math.cos(n.angle) + dy * Math.sin(n.angle), across = Math.abs(dy * Math.cos(n.angle) - dx * Math.sin(n.angle));
    if (along >= from && along <= from + n.labelW && across < dist / 2) { dist = across * 2; best = i; }
  });
  return best;
}
relCanvas.addEventListener("mousemove", (e) => {
  const i = relAt(e);
  if (i !== relHover) { relHover = i; drawRel(); }
  relCanvas.style.cursor = i >= 0 ? "pointer" : "";
  if (i < 0) { relTip.hidden = true; return; }
  const node = rel.nodes[i], min = Number(select("rel-min").value);
  const partners = rel.links.filter((l) => l.stories >= min && (l.source === i || l.target === i))
    .map((l) => ({ n: rel.nodes[l.source === i ? l.target : l.source], s: l.stories })).sort((a, b) => b.s - a.s);
  relTip.replaceChildren(el("b", { textContent: node.label }), el("small", { textContent: `${comma(node.stories)} shown stories · ${REL_NAMES[REL_KINDS.includes(node.kind) ? node.kind : ""]}` }),
    ...partners.slice(0, 8).map((p) => el("div", { textContent: `${p.n.label}: ${comma(p.s)}` })),
    ...(partners.length > 8 ? [el("small", { textContent: `and ${comma(partners.length - 8)} more` })] : []));
  const box = relCanvas.getBoundingClientRect();
  relTip.style.left = `${Math.min(e.clientX - box.left + 14, box.width - 330)}px`;
  relTip.style.top = `${e.clientY - box.top + 14}px`;
  relTip.hidden = false;
});
relCanvas.addEventListener("mouseleave", () => { relHover = -1; relTip.hidden = true; drawRel(); });
// Click: select or deselect it (only the selected ones' links show); double-click, or ⌘/Ctrl-click: its stories.
relCanvas.addEventListener("click", (e) => {
  const i = relAt(e);
  if (i < 0) return;
  if (e.metaKey || e.ctrlKey) { location.href = storiesFor(rel.nodes[i]); return; }
  const id = rel.nodes[i].entity;
  if (!relPicked.delete(id)) relPicked.add(id);
  syncRelClear();
  drawRel();
});
relCanvas.addEventListener("dblclick", (e) => { const i = relAt(e); if (i >= 0) location.href = storiesFor(rel.nodes[i]); });
function syncRelClear() {
  $<HTMLButtonElement>("rel-add").disabled = !relPicked.size;
  $("rel-clear").hidden = !relPicked.size;
  $("rel-clear").textContent = `Clear selection (${relPicked.size})`;
}
$("rel-clear").addEventListener("click", () => { relPicked.clear(); syncRelClear(); drawRel(); });
// The selected entities as n. pills in Stories' search box (with any there already): stories with any of them.
$("rel-add").addEventListener("click", () => addToSearch(rel.nodes.filter((n) => relPicked.has(n.entity))));
$("rel-limit").addEventListener("change", () => load());
$("rel-min").addEventListener("change", drawRel);
$("rel-color").addEventListener("change", drawRel);
new ResizeObserver(() => { if (view === "relationships") drawRel(); }).observe(relCanvas);

// Stories with these entities as n. pills in its search box, with any there already (any of them).
function addToSearch(entities: { entity: string; label: string }[]) {
  const q = urlState(), have = new Set(q.getAll("entity"));
  for (const e of entities) if (!have.has(e.entity)) { q.append("entity", e.entity); q.append("entity-label", e.label); }
  location.href = `/?${q}`;
}

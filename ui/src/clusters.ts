import type { Cluster, Graph, GraphNode } from "./api.js";
import { loading, $, el, fmtDate, addSearch, boxText, searchControls, urlState, restoreSelects, saveState, filterBox, themeColors,
  rgba } from "./common.js";
import type { SearchControls } from "./common.js";
import { cachedLoad, graphChange } from "./cache.js";

// A story as drawn: its place and velocity in the simulation, its links, its size.
interface SimNode extends GraphNode { x: number; y: number; vx: number; vy: number; degree: number; r: number; fx?: number | null; fy?: number | null }
interface Link { s: SimNode; t: SimNode; w: number }
interface ClusterView extends Cluster { members: SimNode[]; cx?: number; cy?: number }

const choice = (id: string) => $<HTMLSelectElement>(id);
const page = urlState(); // the view is kept in the URL
restoreSelects(["limit", "minsize"], page);
let controls: SearchControls | undefined;
const remember = () => saveState({ selects: ["limit", "minsize"] }); // the search writes ?q= itself
// Search and filters share one box, as on Stories; the search narrows the stories clustered.
const { summarise } = filterBox({ onSearch: () => { load(); controls?.refresh(); }, summary: () => {
  const q = boxText();
  return [q && `Search: ${q}`, controls?.summary(),
    choice("limit").selectedOptions[0].textContent, choice("minsize").selectedOptions[0].textContent];
} });
const canvas = $<HTMLCanvasElement>("canvas"), ctx = canvas.getContext("2d")!, stage = $("stage"), tip = $("tip");
const COLORED = 8; // categorical slots; smaller clusters fold into "other"

let graph: Graph | null = null, nodes: SimNode[] = [], links: Link[] = [],
  clusters: ClusterView[] = [], adj = new Map<SimNode, [SimNode, number][]>();
let view = { k: 1, x: 0, y: 0 }, autoFit = true, alpha = 0;
let hover: SimNode | null = null, selected: SimNode | null = null, focusCluster: number | null = null;
let colors!: ReturnType<typeof themeColors>;
const LEGEND_PAGE = 15; // clusters per page of the side list
let legendPage = 0;

// ---------- theme ----------
function readColors() { colors = themeColors(COLORED); }
const clusterColor = (c: number) => (c < COLORED ? colors.series[c] : colors.other);

// ---------- data ----------
// The stories to cluster: those Stories shows for the search (its Show count, order and Only
// Liked, from the URL), the latest N ({limit}), or those published since a time ({since}, at most
// the newest 2000), matching the search (q). Kept from the last load, so a cluster opened on
// Stories rebuilds the same graph.
let span: Record<string, string> = {};
function storySpan(): Record<string, string> {
  const v = choice("limit").value;
  if (v === "shown") {
    const q = urlState();
    return { limit: q.get("shown") || "200", ...(q.get("sort") ? { sort: q.get("sort")! } : {}), ...(q.get("liked") === "1" ? { liked: "1" } : {}) };
  }
  if (/^\d+$/.test(v)) return { limit: v };
  const since = new Date();
  if (v === "today") since.setHours(0, 0, 0, 0);
  else since.setTime(since.getTime() - (v === "4h" ? 4 : 24 * parseInt(v, 10)) * 3600e3);
  return { since: since.toISOString() };
}

async function load() {
  remember();
  span = storySpan();
  summarise();
  const params = addSearch(new URLSearchParams(span));
  await cachedLoad("graph", "/api/graph", params, "Clustering the stories…", $("stat"), (g) => { graph = g; build(); }, graphChange);
}

function build() {
  const graph_ = graph!;
  const min = Number(choice("minsize").value);
  const keep = new Set(graph_.clusters.filter((c) => c.size >= min).map((c) => c.id));
  const index = new Map<number, number>();
  // Deterministic start: clusters on a golden-angle spiral, members jittered around their center.
  let seed = 7;
  const rand = () => ((seed = (seed * 16807) % 2147483647) / 2147483647);
  nodes = [];
  graph_.nodes.forEach((n, i) => {
    if (!keep.has(n.cluster)) return;
    const a = n.cluster * 2.39996, r = 70 * Math.sqrt(n.cluster + 0.5);
    index.set(i, nodes.length);
    nodes.push({ ...n, x: Math.cos(a) * r + (rand() - 0.5) * 40, y: Math.sin(a) * r + (rand() - 0.5) * 40, vx: 0, vy: 0, degree: 0, r: 0 });
  });
  links = graph_.links.filter((l) => index.has(l.source) && index.has(l.target))
    .map((l) => ({ s: nodes[index.get(l.source)!], t: nodes[index.get(l.target)!], w: l.weight }));
  adj = new Map(nodes.map((n) => [n, [] as [SimNode, number][]]));
  for (const l of links) {
    l.s.degree++; l.t.degree++;
    adj.get(l.s)!.push([l.t, l.w]); adj.get(l.t)!.push([l.s, l.w]);
  }
  for (const n of nodes) n.r = 3.5 + 1.7 * Math.sqrt(n.degree);
  clusters = graph_.clusters.filter((c) => keep.has(c.id)).map((c) => ({ ...c, members: nodes.filter((n) => n.cluster === c.id) }));

  hover = selected = focusCluster = null;
  autoFit = true;
  alpha = 1;
  const all = graph_.nodes.length + graph_.unlinked, hidden = all - nodes.length;
  const stat = $("stat");
  stat.textContent = stat.title = `${all} stories: ${nodes.length} in ${clusters.length} clusters${hidden ? `, ${hidden} in smaller clusters or none` : ""}`;
  legendPage = 0;
  renderLegend();
  renderDetail();
  kick();
}

// ---------- force simulation (d3-style velocity Verlet) ----------
function tick() {
  const n = nodes.length;
  for (let i = 0; i < n; i++) {
    const a = nodes[i];
    for (let j = i + 1; j < n; j++) {
      const b = nodes[j];
      let dx = b.x - a.x, dy = b.y - a.y, d2 = dx * dx + dy * dy;
      if (d2 > 90000) continue;
      if (d2 < 1) { dx = 0.5; dy = 0.5; d2 = 0.5; }
      // Stories in different clusters push apart harder, so clusters separate cleanly.
      const f = ((a.cluster === b.cluster ? -45 : -140) * alpha) / d2;
      a.vx += dx * f; a.vy += dy * f; b.vx -= dx * f; b.vy -= dy * f;
    }
  }
  for (const l of links) {
    const dx = l.t.x - l.s.x, dy = l.t.y - l.s.y, d = Math.hypot(dx, dy) || 1;
    const same = l.s.cluster === l.t.cluster;
    const rest = same ? 14 + 30 * (1 - l.w) : 90;
    const f = ((d - rest) / d) * alpha * ((same ? 0.7 : 0.08) / Math.min(l.s.degree, l.t.degree));
    l.t.vx -= dx * f; l.t.vy -= dy * f; l.s.vx += dx * f; l.s.vy += dy * f;
  }
  for (const c of clusters) {
    let cx = 0, cy = 0;
    for (const m of c.members) { cx += m.x; cy += m.y; }
    cx /= c.members.length; cy /= c.members.length;
    c.cx = cx; c.cy = cy;
    for (const m of c.members) { m.vx += (cx - m.x) * 0.06 * alpha; m.vy += (cy - m.y) * 0.06 * alpha; }
  }
  for (const m of nodes) {
    m.vx += -m.x * 0.012 * alpha; m.vy += -m.y * 0.012 * alpha;
    if (m.fx != null) { m.x = m.fx; m.y = m.fy!; m.vx = m.vy = 0; continue; }
    m.vx *= 0.6; m.vy *= 0.6;
    m.x += m.vx; m.y += m.vy;
  }
  alpha *= 0.985;
}

let running = false;
function kick() {
  if (running) return;
  running = true;
  requestAnimationFrame(frame);
}
function frame() {
  if (alpha > 0.004) { tick(); tick(); }
  if (autoFit) fit(nodes, false);
  draw();
  if (alpha > 0.004 || dragNode) requestAnimationFrame(frame);
  else running = false;
}

// ---------- view ----------
function size() {
  const dpr = window.devicePixelRatio || 1, r = stage.getBoundingClientRect();
  canvas.width = Math.round(r.width * dpr); canvas.height = Math.round(r.height * dpr);
  return { w: r.width, h: r.height, dpr };
}
let dims = size();
const toWorld = (sx: number, sy: number): [number, number] => [(sx - view.x) / view.k, (sy - view.y) / view.k];

function fit(members: SimNode[], animate = true) {
  if (!members.length) return;
  let x0 = Infinity, y0 = Infinity, x1 = -Infinity, y1 = -Infinity;
  for (const n of members) { x0 = Math.min(x0, n.x); y0 = Math.min(y0, n.y); x1 = Math.max(x1, n.x); y1 = Math.max(y1, n.y); }
  const pad = 60, k = Math.min(4, (dims.w - pad * 2) / Math.max(x1 - x0, 1), (dims.h - pad * 2) / Math.max(y1 - y0, 1));
  const target = { k, x: dims.w / 2 - ((x0 + x1) / 2) * k, y: dims.h / 2 - ((y0 + y1) / 2) * k };
  if (!animate) { view = target; return; }
  const from = { ...view }, t0 = performance.now();
  (function step(now: number) {
    const t = Math.min(1, (now - t0) / 350), e = 1 - Math.pow(1 - t, 3);
    view = { k: from.k + (target.k - from.k) * e, x: from.x + (target.x - from.x) * e, y: from.y + (target.y - from.y) * e };
    draw();
    if (t < 1) requestAnimationFrame(step);
  })(t0);
}

function zoomAt(sx: number, sy: number, factor: number) {
  const k = Math.max(0.15, Math.min(8, view.k * factor));
  view.x = sx - ((sx - view.x) * k) / view.k;
  view.y = sy - ((sy - view.y) * k) / view.k;
  view.k = k;
  autoFit = false;
  draw();
}

// ---------- drawing ----------
type Point = [number, number];
function hull(points: Point[]): Point[] {
  if (points.length < 3) return points;
  const p = points.slice().sort((a, b) => a[0] - b[0] || a[1] - b[1]);
  const cross = (o: Point, a: Point, b: Point) => (a[0] - o[0]) * (b[1] - o[1]) - (a[1] - o[1]) * (b[0] - o[0]);
  const lower: Point[] = [], upper: Point[] = [];
  for (const q of p) { while (lower.length >= 2 && cross(lower.at(-2)!, lower.at(-1)!, q) <= 0) lower.pop(); lower.push(q); }
  for (const q of p.reverse()) { while (upper.length >= 2 && cross(upper.at(-2)!, upper.at(-1)!, q) <= 0) upper.pop(); upper.push(q); }
  return lower.slice(0, -1).concat(upper.slice(0, -1));
}

function highlighted(): Set<SimNode> | null {
  if (selected || hover) {
    const center = (hover || selected)!;
    return new Set([center, ...adj.get(center)!.map(([m]) => m)]);
  }
  if (focusCluster != null) return new Set(nodes.filter((n) => n.cluster === focusCluster));
  return null;
}

function draw() {
  const { w, h, dpr } = dims;
  ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
  ctx.fillStyle = colors.surface;
  ctx.fillRect(0, 0, w, h);
  ctx.setTransform(dpr * view.k, 0, 0, dpr * view.k, dpr * view.x, dpr * view.y);
  const lit = highlighted();
  const px = 1 / view.k;

  // Cluster hulls: translucent rounded regions behind the colored clusters.
  ctx.lineJoin = "round";
  for (const c of clusters) {
    if (c.id >= COLORED || c.members.length < 3) continue;
    const pts = hull(c.members.map((m): Point => [m.x, m.y]));
    const faded = lit && focusCluster != null && c.id !== focusCluster;
    ctx.beginPath();
    pts.forEach(([x, y], i) => (i ? ctx.lineTo(x, y) : ctx.moveTo(x, y)));
    ctx.closePath();
    ctx.fillStyle = ctx.strokeStyle = rgba(clusterColor(c.id), faded ? 0.03 : 0.1);
    ctx.lineWidth = 28;
    ctx.fill(); ctx.stroke();
  }

  // Links.
  for (const l of links) {
    const on = !lit || (lit.has(l.s) && lit.has(l.t));
    const same = l.s.cluster === l.t.cluster;
    ctx.strokeStyle = rgba(same ? clusterColor(l.s.cluster) : colors.muted, on ? (lit ? 0.85 : 0.2 + 0.5 * l.w) : 0.05);
    ctx.lineWidth = (on && lit ? 1.8 : 1) * px;
    ctx.beginPath(); ctx.moveTo(l.s.x, l.s.y); ctx.lineTo(l.t.x, l.t.y); ctx.stroke();
  }

  // Nodes, each with a surface ring so overlaps stay legible.
  for (const n of nodes) {
    const on = !lit || lit.has(n);
    ctx.globalAlpha = on ? 1 : 0.18;
    ctx.beginPath(); ctx.arc(n.x, n.y, n.r, 0, Math.PI * 2);
    ctx.fillStyle = clusterColor(n.cluster); ctx.fill();
    ctx.lineWidth = 1.5 * px; ctx.strokeStyle = colors.surface; ctx.stroke();
    if (n === selected || n === hover) {
      ctx.beginPath(); ctx.arc(n.x, n.y, n.r + 3 * px, 0, Math.PI * 2);
      ctx.lineWidth = 2 * px; ctx.strokeStyle = colors.text; ctx.stroke();
    }
  }
  ctx.globalAlpha = 1;

  // Text in screen space so it stays crisp at any zoom.
  ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
  const halo = (text: string, x: number, y: number) => { ctx.strokeText(text, x, y); ctx.fillText(text, x, y); };
  ctx.lineJoin = "round"; ctx.strokeStyle = colors.surface; ctx.lineWidth = 4;
  // Story titles once zoomed in (or for the lit neighbourhood).
  if (view.k > 1.6 || (lit && (hover || selected))) {
    ctx.font = "11px -apple-system, BlinkMacSystemFont, sans-serif"; ctx.fillStyle = colors.text2; ctx.textAlign = "left"; ctx.textBaseline = "middle";
    for (const n of nodes) {
      if (lit ? !lit.has(n) : view.k <= 1.6) continue;
      const sx = n.x * view.k + view.x, sy = n.y * view.k + view.y;
      if (sx < -200 || sx > w || sy < 0 || sy > h) continue;
      const t = n.title.length > 48 ? n.title.slice(0, 46) + "…" : n.title;
      halo(t, sx + n.r * view.k + 5, sy);
    }
  }
  // Cluster labels above each colored cluster, nudged upward until they don't collide.
  ctx.font = "600 13px -apple-system, BlinkMacSystemFont, sans-serif"; ctx.fillStyle = colors.text; ctx.textAlign = "center"; ctx.textBaseline = "bottom";
  const placed: { x0: number; x1: number; y0: number; y1: number }[] = [];
  for (const c of clusters) {
    if (c.id >= COLORED && focusCluster !== c.id) continue;
    if (lit && focusCluster != null && c.id !== focusCluster) continue;
    let top = Infinity, cx = 0;
    for (const m of c.members) { top = Math.min(top, m.y - m.r); cx += m.x; }
    cx /= c.members.length;
    const x = cx * view.k + view.x, half = ctx.measureText(c.label).width / 2 + 4;
    let y = top * view.k + view.y - 16;
    const hits = (b: { x0: number; x1: number; y0: number; y1: number }) => x - half < b.x1 && x + half > b.x0 && y - 17 < b.y1 && y > b.y0;
    for (let guard = 0; guard < 20 && placed.some(hits); guard++) y -= 18;
    placed.push({ x0: x - half, x1: x + half, y0: y - 17, y1: y });
    halo(c.label, x, y);
  }
}

// ---------- side panel ----------
function swatch(color: string): HTMLSpanElement {
  const span = el("span", { className: "swatch" });
  span.style.background = color;
  return span;
}

// One page of the cluster list, with "< Page n of m >" when there's more than one.
function renderLegend() {
  const pages = Math.max(1, Math.ceil(clusters.length / LEGEND_PAGE));
  legendPage = Math.min(Math.max(legendPage, 0), pages - 1);
  const shown = clusters.slice(legendPage * LEGEND_PAGE, (legendPage + 1) * LEGEND_PAGE);
  $("pager").hidden = pages < 2;
  $("page").textContent = `Page ${legendPage + 1} of ${pages}`;
  $<HTMLButtonElement>("prev").disabled = legendPage === 0;
  $<HTMLButtonElement>("next").disabled = legendPage === pages - 1;
  $("legend").replaceChildren(...shown.map((c) => {
    const li = el("li", { className: [focusCluster === c.id && "active", focusCluster != null && focusCluster !== c.id && "dim"].filter(Boolean).join(" ") },
      swatch(clusterColor(c.id)),
      el("span", { className: "name", textContent: c.label, title: c.label }),
      el("small", { textContent: String(c.size) }));
    li.addEventListener("click", () => focus(focusCluster === c.id ? null : c.id));
    return li;
  }));
  if (!clusters.length) $("legend").replaceChildren(el("li", { className: "more", textContent: "No clusters. Try more stories or a smaller minimum size." }));
}

$("prev").addEventListener("click", () => { legendPage--; renderLegend(); });
$("next").addEventListener("click", () => { legendPage++; renderLegend(); });

function focus(id: number | null) {
  focusCluster = id;
  const at = clusters.findIndex((c) => c.id === id); // show the focused cluster's page
  if (at >= 0) legendPage = Math.floor(at / LEGEND_PAGE);
  selected = null;
  renderLegend(); renderDetail();
  autoFit = false;
  fit(id == null ? nodes : clusters.find((c) => c.id === id)!.members);
}

function select(n: SimNode | null) {
  selected = n;
  if (n) focusCluster = null;
  renderLegend(); renderDetail(); draw();
}

function renderDetail() {
  const d = $("detail");
  if (!selected) {
    $("detail-h").textContent = "Story";
    d.replaceChildren(el("p", { className: "hint", textContent: "Click a story to see it and its closest matches. ⌘/Ctrl-click a story to open its cluster's stories in a new tab. Drag to pan, scroll to zoom, click a cluster to focus it." }));
    return;
  }
  const s = selected, c = clusters.find((x) => x.id === s.cluster);
  $("detail-h").textContent = c ? `Story · ${c.label}` : "Story";
  const related = adj.get(s)!.slice().sort((a, b) => b[1] - a[1]);
  const img = s.image ? el("img", { src: s.image, alt: "", referrerPolicy: "no-referrer" }) : "";
  if (img) img.onerror = () => img.remove();
  d.replaceChildren(el("div", { className: "card" },
    img,
    el("h3", {}, s.url ? el("a", { href: s.url, target: "_blank", rel: "noopener", textContent: s.title }) : s.title),
    el("div", { className: "meta", textContent: [s.source, fmtDate(s.published_at)].filter(Boolean).join(" · ") }),
    s.summary ? el("p", { textContent: s.summary }) : "",
    el("h2", { textContent: `Closest matches (${related.length})` }),
    el("ul", { className: "related" }, ...related.map(([m, w]) => {
      const li = el("li", {}, swatch(clusterColor(m.cluster)),
        el("span", { textContent: m.title }), el("small", { textContent: `${Math.round(w * 100)}%` }));
      li.addEventListener("click", () => select(m));
      return li;
    }))));
}

// ---------- interaction ----------
// Stories page in a new tab, limited to one cluster. It rebuilds the graph from the same params.
function openCluster(id: number) {
  const c = clusters.find((x) => x.id === id)!;
  const params = addSearch(new URLSearchParams({ cluster: String(id), "cluster-label": c.label, ...span }));
  window.open(`/?${params}`, "_blank", "noopener");
}

function nodeAt(sx: number, sy: number): SimNode | null {
  const [x, y] = toWorld(sx, sy);
  let best: SimNode | null = null, bestD = Infinity;
  for (const n of nodes) {
    const d = Math.hypot(n.x - x, n.y - y), hit = n.r + 6 / view.k; // hit target larger than the mark
    if (d < hit && d < bestD) { best = n; bestD = d; }
  }
  return best;
}

let dragNode: SimNode | null = null, panning: { x: number; y: number } | null = null, moved = false;
canvas.addEventListener("pointerdown", (e) => {
  canvas.setPointerCapture(e.pointerId);
  moved = false;
  const n = nodeAt(e.offsetX, e.offsetY);
  if (n) { dragNode = n; [n.fx, n.fy] = [n.x, n.y]; }
  else panning = { x: e.offsetX, y: e.offsetY };
  canvas.classList.add("dragging");
});
canvas.addEventListener("pointermove", (e) => {
  if (dragNode) {
    moved = true;
    [dragNode.fx, dragNode.fy] = toWorld(e.offsetX, e.offsetY);
    alpha = Math.max(alpha, 0.25); autoFit = false; kick();
  } else if (panning) {
    if (Math.abs(e.offsetX - panning.x) + Math.abs(e.offsetY - panning.y) > 2) moved = true;
    view.x += e.offsetX - panning.x; view.y += e.offsetY - panning.y;
    panning = { x: e.offsetX, y: e.offsetY };
    autoFit = false; draw();
  } else {
    const n = nodeAt(e.offsetX, e.offsetY);
    canvas.classList.toggle("over-node", !!n);
    if (n !== hover) { hover = n; draw(); }
    showTip(n, e.offsetX, e.offsetY);
  }
});
canvas.addEventListener("pointerup", (e) => {
  if (dragNode) {
    const n = dragNode; n.fx = n.fy = null; dragNode = null;
    if (!moved) (e.metaKey || e.ctrlKey ? openCluster(n.cluster) : select(n));
  }
  else if (panning && !moved) { if (selected || focusCluster != null) focus(null); }
  panning = null;
  canvas.classList.remove("dragging");
});
canvas.addEventListener("pointerleave", () => { if (hover) { hover = null; draw(); } tip.hidden = true; });
canvas.addEventListener("wheel", (e) => { e.preventDefault(); zoomAt(e.offsetX, e.offsetY, Math.exp(-e.deltaY * 0.0015)); }, { passive: false });
$("zin").addEventListener("click", () => zoomAt(dims.w / 2, dims.h / 2, 1.4));
$("zout").addEventListener("click", () => zoomAt(dims.w / 2, dims.h / 2, 1 / 1.4));
$("zfit").addEventListener("click", () => { autoFit = false; fit(focusCluster == null ? nodes : clusters.find((c) => c.id === focusCluster)!.members); });

function showTip(n: SimNode | null, sx: number, sy: number) {
  if (!n) { tip.hidden = true; return; }
  const c = clusters.find((x) => x.id === n.cluster);
  tip.replaceChildren(el("b", { textContent: n.title }),
    el("small", { textContent: [n.source, fmtDate(n.published_at), c && c.label].filter(Boolean).join(" · ") }));
  tip.hidden = false;
  const tw = tip.offsetWidth, th = tip.offsetHeight;
  tip.style.left = `${Math.min(sx + 14, dims.w - tw - 8)}px`;
  tip.style.top = `${sy + 14 + th > dims.h ? sy - th - 10 : sy + 14}px`;
}

new ResizeObserver(() => { dims = size(); draw(); }).observe(stage);
matchMedia("(prefers-color-scheme: dark)").addEventListener("change", () => { readColors(); renderLegend(); renderDetail(); draw(); });
$("limit").addEventListener("change", load);
$("minsize").addEventListener("change", () => { remember(); summarise(); if (graph) build(); });

readColors();
// At first, one "Clustering the stories…" for the moods and the graph alike, not one after the other.
void loading("Clustering the stories…", searchControls(load, { silent: true }).then(async (c) => {
  controls = c;
  await load();
}));

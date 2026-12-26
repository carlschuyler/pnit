import type { ArticleStats, LengthBucket } from "./api.js";
import { $, el, getJson, languageName, loading, multiPicker, rgba, saveState, themeColors, urlState } from "./common.js";

const canvas = $<HTMLCanvasElement>("chart");
const ctx = canvas.getContext("2d")!;
const tip = $("tip");
const PAD = { left: 64, right: 16, top: 16, bottom: 108 };
let colors = themeColors();
let stats: ArticleStats = { stories: 0, empty: 0, median: 0, p90: 0, longest: 0, buckets: [] };
let hover = -1;
let ticket = 0;
let loaded = false;

const sources = await getJson("/api/sources");
const picker = multiPicker($("sources"), () => void load(), sources.map((s) => ({
  value: s.source, name: s.source, group: s.language ? languageName(s.language) : "Language not declared",
})), urlState().getAll("source"), "Every source", "source", () => null, [], remember);

function remember(chosen: string[]) {
  const q = urlState();
  q.delete("source");
  for (const s of chosen) q.append("source", s);
  const query = q.toString();
  history.replaceState(null, "", `${location.pathname}${query ? `?${query}` : ""}${location.hash}`);
  saveState(); // header links carry source= along
}

const n = (x: number) => x.toLocaleString();
const range = (b: LengthBucket) => b.high == null ? `${n(b.low)}+` : b.low === b.high ? n(b.low) : `${n(b.low)}–${n(b.high)}`;

function summaryText(s: ArticleStats): string {
  if (!s.stories) return "No stories.";
  const empty = s.empty ? ` · ${n(s.empty)} with no words` : "";
  return `${n(s.stories)} stories · median ${n(s.median)} words · 90th percentile ${n(s.p90)} · longest ${n(s.longest)}${empty}`;
}

async function load() {
  const mine = ++ticket;
  const params = new URLSearchParams();
  for (const s of picker.selected()) params.append("source", s);
  let got: ArticleStats;
  try {
    got = await loading("Loading…", getJson("/api/article-stats", params));
  } catch (e) {
    if (mine === ticket) $("summary").textContent = `Couldn't load the stats: ${e instanceof Error ? e.message : String(e)}`;
    return;
  }
  if (mine !== ticket) return;
  loaded = true;
  stats = got;
  hover = -1;
  tip.hidden = true;
  $("summary").textContent = summaryText(got);
  draw();
}

// Story counts on a log scale (log of count + 1, so an empty bucket stays on the baseline and
// one story is still visible). Ticks at 0, 1, 10, 100, …
const logCount = (v: number) => Math.log10(v + 1);

interface Geom {
  w: number; h: number; n: number; left: number; top: number; pw: number; ph: number;
  yTop: number; slot: number;
  x: (i: number) => number; y: (v: number) => number;
}
function geom(): Geom | null {
  const w = canvas.clientWidth, h = canvas.clientHeight;
  if (!w || !h) return null;
  const count = stats.buckets.length;
  const pw = w - PAD.left - PAD.right, ph = h - PAD.top - PAD.bottom;
  const yTop = Math.max(1, ...stats.buckets.map((b) => b.stories));
  const span = logCount(yTop);
  const slot = count ? pw / count : pw;
  return {
    w, h, n: count, left: PAD.left, top: PAD.top, pw, ph, yTop, slot,
    x: (i) => PAD.left + i * slot, y: (v) => PAD.top + ph - (logCount(v) / span) * ph,
  };
}

function draw() {
  const g = geom();
  if (!g) return;
  const dpr = window.devicePixelRatio || 1, bw = Math.round(g.w * dpr), bh = Math.round(g.h * dpr);
  if (canvas.width !== bw || canvas.height !== bh) { canvas.width = bw; canvas.height = bh; }
  ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
  ctx.clearRect(0, 0, g.w, g.h);
  ctx.font = "14px system-ui, sans-serif";
  ctx.textAlign = "center";
  ctx.textBaseline = "middle";
  if (!g.n) {
    if (!loaded) return; // nothing to say until the first load
    ctx.fillStyle = colors.muted;
    ctx.fillText(stats.stories ? "No lengths to chart." : "No stories.", g.w / 2, g.h / 2);
    return;
  }
  ctx.font = "11px system-ui, sans-serif";
  ctx.lineWidth = 1;
  ctx.textAlign = "right";
  ctx.textBaseline = "middle";
  for (let v = 0; v <= g.yTop; v = v ? v * 10 : 1) {
    const y = g.y(v);
    ctx.strokeStyle = rgba(colors.muted, 0.18);
    ctx.beginPath();
    ctx.moveTo(g.left, y);
    ctx.lineTo(g.left + g.pw, y);
    ctx.stroke();
    ctx.fillStyle = colors.muted;
    ctx.fillText(n(v), g.left - 8, y);
  }
  const gap = Math.min(4, g.slot * 0.25);
  stats.buckets.forEach((b, i) => {
    const y = g.y(b.stories);
    ctx.fillStyle = i === hover ? colors.series[0] : rgba(colors.series[0], 0.8);
    ctx.fillRect(g.x(i) + gap / 2, y, Math.max(1, g.slot - gap), g.top + g.ph - y);
  });
  const step = Math.max(1, Math.ceil(14 / g.slot));
  const labeled = new Set<number>();
  for (let i = 0; i < g.n; i += step) labeled.add(i);
  labeled.add(g.n - 1);
  const prev = [...labeled].filter((i) => i < g.n - 1).at(-1);
  if (prev !== undefined && (g.n - 1 - prev) * g.slot < 14) labeled.delete(prev);
  ctx.fillStyle = colors.muted;
  for (const i of labeled) {
    ctx.save();
    ctx.translate(g.x(i) + g.slot / 2, g.top + g.ph + 8);
    ctx.rotate(Math.PI / 2);
    ctx.textAlign = "left";
    ctx.textBaseline = "middle";
    ctx.fillText(range(stats.buckets[i]), 0, 0);
    ctx.restore();
  }
  ctx.save();
  ctx.translate(16, g.top + g.ph / 2);
  ctx.rotate(-Math.PI / 2);
  ctx.textAlign = "center";
  ctx.textBaseline = "top";
  ctx.fillText("stories", 0, 0);
  ctx.restore();
  ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
  ctx.font = "11px system-ui, sans-serif";
  ctx.fillStyle = colors.muted;
  ctx.textAlign = "center";
  ctx.textBaseline = "bottom";
  ctx.fillText("words", g.left + g.pw / 2, g.h - 6);
}

function indexAt(x: number, y: number): number {
  const g = geom();
  if (!g?.n || x < g.left || x > g.left + g.pw || y < g.top || y > g.top + g.ph) return -1;
  const i = Math.floor((x - g.left) / g.slot);
  return i >= 0 && i < g.n ? i : -1;
}

function showTip(i: number, x: number, y: number) {
  if (i < 0) { tip.hidden = true; return; }
  const b = stats.buckets[i];
  tip.replaceChildren(
    el("b", { textContent: `${range(b)} words` }),
    el("small", { textContent: `${n(b.stories)} stories` }),
    ...b.sources.map((s) => el("div", { textContent: `${s.source}: ${n(s.stories)}` })));
  tip.hidden = false;
  const tw = tip.offsetWidth, th = tip.offsetHeight, w = canvas.clientWidth, h = canvas.clientHeight;
  tip.style.left = `${Math.min(x + 14, w - tw - 8)}px`;
  tip.style.top = `${y + 14 + th > h ? Math.max(8, y - th - 10) : y + 14}px`;
}

canvas.addEventListener("pointermove", (e) => {
  const i = indexAt(e.offsetX, e.offsetY);
  if (i !== hover) { hover = i; draw(); }
  showTip(i, e.offsetX, e.offsetY);
});
canvas.addEventListener("pointerleave", () => { hover = -1; tip.hidden = true; draw(); });
new ResizeObserver(() => draw()).observe(canvas);
matchMedia("(prefers-color-scheme: dark)").addEventListener("change", () => { colors = themeColors(); draw(); });

void load();

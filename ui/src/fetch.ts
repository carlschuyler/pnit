import type { FetchItem, PipelineStats, VacuumWindow } from "./api.js";
import { $, el, fmtDate, getJson, stageText } from "./common.js";

const ICONS: Record<string, string> = { pending: "○", running: "◐", done: "✓", error: "✕", skipped: "–" };
const when = (t: number | null) => fmtDate(t == null ? null : new Date(t * 1000).toISOString());

function duration(seconds: number): string {
  if (seconds < 10) return `${seconds.toFixed(1)}s`;
  const s = Math.round(seconds);
  if (s < 60) return `${s}s`;
  if (s < 3600) return `${Math.floor(s / 60)}m ${s % 60}s`;
  return `${Math.floor(s / 3600)}h ${Math.floor((s % 3600) / 60)}m`;
}
const n = (x: number) => x.toLocaleString("en-US");
const plural = (x: number, one: string, many: string) => `${n(x)} ${x === 1 ? one : many}`;

// The last hour's work per stage, on average: a feed fetched, an enrich pass, a copy.
function hourText(stats: PipelineStats): string {
  const parts = stats.hour.map((s) => {
    const rate = s.busy > 0 && s.stories > 0 ? `, ${(s.stories / s.busy).toFixed(1)} stories a second` : "";
    if (s.name === "fetch") {
      return `fetched ${plural(s.count, "feed", "feeds")}, ${duration(s.average)} each (${plural(s.stories, "new story", "new stories")})`;
    }
    if (s.name === "enrich") {
      return `enriched ${plural(s.stories, "story", "stories")} in ${plural(s.count, "pass", "passes")}, ${duration(s.average)} each${rate}`;
    }
    return `copied ${plural(s.stories, "story", "stories")} to the site in ${plural(s.count, "copy", "copies")}, ${duration(s.average)} each`;
  });
  return parts.length ? `Last hour: ${parts.join(" · ")}.` : "";
}

// The database's clean-up (vacuum): the last one, and those of the last day and week.
function vacuumText(stats: PipelineStats): string {
  const v = stats.vacuum;
  if (!v) return "";
  const window = (label: string, w: VacuumWindow | null) => w
    ? `${label}: ${plural(w.count, "vacuum", "vacuums")}, ${duration(w.average)} on average (${duration(w.min)} to ${duration(w.max)})`
    : `${label}: none`;
  return `Last database vacuum ${when(v.last_at)}, ${duration(v.last_seconds)}. ${window("Last day", v.day)}; `
    + `${window("last week", v.week)}.`;
}

function detail(item: FetchItem): string {
  if (item.status === "done") return `${item.added} new · ${item.seen} seen`;
  if (item.status === "running") return "in progress";
  return item.detail;
}

// Shows the feeds of the latest fetch, or of this hour's round while the pipeline fetches for good, and their
// status. Keeps polling, so a fetch started anywhere (asked for on the Admin page, `pnit fetch`) shows up.
async function load() {
  const p = await getJson("/api/fetch/progress");
  const going = p.running || p.stage != null; // a run: fetching, or copying what it fetched
  const items = going || p.requested == null ? p.items : []; // while one waits, the last one's are no news
  const by = (s: string) => items.filter((i) => i.status === s).length;
  if (p.continuous) {
    $("summary").textContent = `Fetching every feed once an hour: ${by("done") + by("error") + by("skipped")} of`
      + ` ${items.length} this round. New stories last reached the site ${when(p.last)}.`
      + (p.requested != null ? ` A fetch requested ${when(p.requested)} goes ahead of the round.` : "");
  } else $("summary").textContent = (p.running
    ? `Fetching${p.started_by ? ` (started by ${p.started_by} ${when(p.started_at)})` : ""}`
    : p.stage != null ? `Fetched; ${stageText(p.stage).replace(/^./, (c) => c.toLowerCase())}`
    : p.requested != null ? `Fetch requested ${when(p.requested)}, waiting for the fetcher`
    : p.last ? `Last fetch finished ${when(p.last)}` : "No fetch yet")
    // asked for while a run is going: the fetcher takes it once that run is done
    + (going && p.requested != null ? ". Additional Fetch already requested. It will run after the current run finishes." : "");
  $("stats").textContent = hourText(p.stats);
  $("vacuum").textContent = vacuumText(p.stats);
  $("counts").textContent = items.length
    ? `${by("done")} done · ${by("running")} in progress · ${by("pending")} pending · ${by("error")} failed`
      + (by("skipped") ? ` · ${by("skipped")} skipped` : "")
    : "";
  $("items").replaceChildren(...items.map((item) => el("li", { className: item.status, title: item.status },
    el("span", { className: "icon", textContent: ICONS[item.status] || "?" }),
    el("span", { className: "name", textContent: item.name }),
    el("span", { className: "detail", textContent: detail(item) }))));
  setTimeout(load, (p.running && !p.continuous) || p.requested != null || p.stage != null ? 2000 : 5000);
}

// Back where it was opened from (the Admin page's Fetch, say); not there when opened on its own.
$("back").hidden = history.length < 2;
$("back").addEventListener("click", () => history.back());

load();

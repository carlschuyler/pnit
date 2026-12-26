// Pages' last results per query, kept in the browser so a repeat load draws at once; the page then asks the server
// again and offers what changed ("… · Show"). Transitory and per browser: every page works the same without it.
// One localStorage entry per query, as the server sent it, plus an index (kind, bytes, last used) so a load reads only
// its own. Capped by size per kind (LIMITS): least recently used evicted past the budget; a result over the kind's
// largest isn't kept; an entry unused for MAX_AGE_MS goes. Stories, graphs and entities saved over DRAW_WITHIN ago aren't
// drawn (they'd show stories long gone, with the newer only offered): those loads wait for the server like a first one.
// Storage that's off, full or broken is a miss, never an error.
import type { GetApi, Graph, Story } from "./api.js";
import { currentUser, loading } from "./common.js";

const PREFIX = "snooooze:";
const INDEX = `${PREFIX}index`;
// Characters of JSON (about 1 KB a story or graph node): in all, and in one result.
export const LIMITS = {
  stories: { budget: 1024 * 1024, largest: 768 * 1024 }, // 500 stories are about 600 KB
  graph: { budget: 768 * 1024, largest: 768 * 1024 }, // a 400-story graph fits; a big time window doesn't
  entities: { budget: 256 * 1024, largest: 128 * 1024 }, // entity pages and charts are small
  lists: { budget: 384 * 1024, largest: 288 * 1024 }, // moods, sources, languages, labels (sources: about 130 KB)
};
export type Kind = keyof typeof LIMITS;
export const MAX_AGE_MS = 7 * 24 * 60 * 60 * 1000;
// Of the kinds whose results go stale fast, how old (since saved) a stored one may be and still be drawn.
const DRAW_WITHIN: Partial<Record<Kind, number>> = { stories: 10 * 60 * 1000, graph: 10 * 60 * 1000, entities: 10 * 60 * 1000 };

// saved: when the result was stored (missing in entries from before it: as if long ago).
type Index = Record<string, { kind: Kind; bytes: number; used: number; saved?: number }>;

// A query's key: its kind, the user (sign-ins share a browser), the endpoint and its params, grouped by name (each
// name's values in their own order).
export function cacheKey(kind: Kind, user: string, path: string, params: URLSearchParams): string {
  const q = new URLSearchParams([...params].sort(([a], [b]) => (a < b ? -1 : a > b ? 1 : 0)));
  return `${PREFIX}${kind}:${user}:${path}?${q}`;
}

// Results written this page's lifetime, until the idle write stores them: a load meanwhile sees them.
const pending = new Map<string, string>();

function readIndex(): Index {
  try {
    const parsed: unknown = JSON.parse(localStorage.getItem(INDEX) || "{}");
    return parsed && typeof parsed === "object" ? (parsed as Index) : {};
  } catch { return {}; }
}

function remove(key: string): void {
  try { localStorage.removeItem(key); } catch { /* storage off */ }
}

// Drops entries too old or of no kind there is, and any of ours the index has lost track of.
function prune(index: Index, now: number): void {
  for (const [k, e] of Object.entries(index)) {
    if (now - e.used > MAX_AGE_MS || !(e.kind in LIMITS)) { delete index[k]; remove(k); }
  }
  try {
    for (let i = localStorage.length - 1; i >= 0; i--) {
      const k = localStorage.key(i);
      if (k?.startsWith(PREFIX) && k !== INDEX && !(k in index)) remove(k);
    }
  } catch { /* storage off */ }
}

function saveIndex(index: Index): void {
  try { localStorage.setItem(INDEX, JSON.stringify(index)); } catch { /* storage off or full: next time */ }
}

// Removes the least recently used entries (of kind, or of any kind when null; never keep) till those left fit in
// budget; false when there was nothing to remove.
function evict(index: Index, kind: Kind | null, keep: string, budget: number): boolean {
  const mine = Object.entries(index).filter(([, e]) => kind == null || e.kind === kind);
  let total = mine.reduce((n, [, e]) => n + e.bytes, 0), evicted = false;
  for (const [k, e] of mine.filter(([k]) => k !== keep).sort(([, a], [, b]) => a.used - b.used)) {
    if (total <= budget) break;
    total -= e.bytes;
    delete index[k];
    remove(k);
    evicted = true;
  }
  return evicted;
}

// The query's stored result as the server sent it, or null (none, or too old to draw: see DRAW_WITHIN).
export function readCache(key: string): string | null {
  const waiting = pending.get(key);
  if (waiting != null) return waiting;
  try {
    const index = readIndex(), now = Date.now();
    prune(index, now);
    const entry = index[key], within = entry && DRAW_WITHIN[entry.kind];
    if (within != null && now - (entry.saved ?? 0) > within) { saveIndex(index); return null; }
    const raw = key in index ? localStorage.getItem(key) : null;
    if (raw == null) delete index[key];
    else index[key].used = now;
    saveIndex(index);
    return raw;
  } catch { return null; }
}

// Keeps the query's result (raw: the server's JSON), stored when the page is next idle.
export function writeCache(key: string, kind: Kind, raw: string): void {
  pending.set(key, raw);
  const idle = (f: () => void) => ("requestIdleCallback" in window ? requestIdleCallback(() => f()) : setTimeout(f, 0));
  idle(() => {
    if (pending.get(key) !== raw) return; // a newer one will be stored instead
    pending.delete(key);
    const index = readIndex();
    prune(index, Date.now());
    if (raw.length > LIMITS[kind].largest) {
      delete index[key];
      remove(key);
      return saveIndex(index);
    }
    index[key] = { kind, bytes: raw.length, used: Date.now(), saved: Date.now() };
    evict(index, kind, key, LIMITS[kind].budget);
    for (let tries = 0; tries < 2; tries++) {
      try {
        localStorage.setItem(key, raw);
        return saveIndex(index);
      } catch {
        if (tries === 0 && evict(index, null, key, 0)) continue; // storage full: make room by dropping every other result
        break;
      }
    }
    delete index[key];
    saveIndex(index);
  });
}

export interface Got<T> { raw: string; data: T }
export interface Cached<T> { cached: Got<T> | null; fresh: Promise<Got<T>> }

// GET path?params: the stored result (null: none, or no one signed in), and the server's (stored when it comes).
export async function cachedGet<P extends keyof GetApi>(kind: Kind, path: P, params: URLSearchParams): Promise<Cached<GetApi[P]>> {
  const user = await currentUser();
  const key = user ? cacheKey(kind, user, path, params) : "";
  const fresh = fetch(`${path}?${params}`).then(async (resp) => {
    if (!resp.ok) throw new Error(`${path}: ${resp.status}`);
    const raw = await resp.text();
    const data = JSON.parse(raw) as GetApi[P];
    if (key) writeCache(key, kind, raw);
    return { raw, data };
  });
  const raw = key ? readCache(key) : null;
  let cached: Got<GetApi[P]> | null = null;
  try { if (raw != null) cached = { raw, data: JSON.parse(raw) as GetApi[P] }; } catch { /* not ours: as if none */ }
  return { cached, fresh };
}

// The notice offering the server's newer result, beside the page's count (anchor); one at a time.
let notice: HTMLButtonElement | null = null, onShow: (() => void) | null = null;
export function hideFresh(): void {
  if (notice) notice.hidden = true;
  onShow = null;
}
function offerFresh(anchor: HTMLElement, text: string, show: () => void): void {
  if (!notice) {
    notice = document.createElement("button");
    notice.type = "button";
    notice.className = "stat fresh";
    notice.addEventListener("click", () => { const f = onShow; hideFresh(); f?.(); });
  }
  if (notice.previousElementSibling !== anchor) anchor.after(notice);
  notice.textContent = `${text} · Show`;
  onShow = show;
  notice.hidden = false;
}

// Each load's number: a result for an older load than the latest is ignored. A new load takes back the notice.
let loads = 0;
export function newLoad(): () => boolean {
  const mine = ++loads;
  hideFresh();
  return () => mine === loads;
}

// Once the server's result comes, if it differs from the cached one this load drew: change(old, fresh) says what to
// offer (null: nothing; it dealt with the difference itself), and show draws the fresh one when asked to.
export function revalidate<T>(got: Cached<T>, current: () => boolean, anchor: HTMLElement,
  change: (old: T, fresh: T) => string | null, show: (fresh: T) => void): void {
  const old = got.cached!;
  got.fresh.then((f) => {
    if (!current() || f.raw === old.raw) return;
    const text = change(old.data, f.data);
    if (text != null) offerFresh(anchor, text, () => show(f.data));
  }).catch(() => { /* offline or signed out: the cached result stays */ });
}

// A page's usual load: path?params drawn by show, from the cache at once if there, else from the server under the
// loading pill; then offered as revalidate does.
export async function cachedLoad<P extends keyof GetApi>(kind: Kind, path: P, params: URLSearchParams, pill: string, anchor: HTMLElement,
  show: (data: GetApi[P]) => void | Promise<void>, change: (old: GetApi[P], fresh: GetApi[P]) => string | null = () => "Updated"): Promise<void> {
  const current = newLoad();
  const got = await cachedGet(kind, path, params);
  if (!got.cached) {
    const f = await loading(pill, got.fresh);
    if (current()) await show(f.data);
    return;
  }
  revalidate(got, current, anchor, change, (fresh) => void show(fresh));
  await show(got.cached.data);
}

// The fields a tile shows of the story itself; the rest (liked, translation, cluster, …) are about the reader or
// the clustering.
const CORE = ["id", "title", "url", "source", "published_at", "summary", "image"] as const;
const core = (s: Story) => JSON.stringify(CORE.map((f) => s[f]));

export interface StoriesDiff {
  added: number; removed: number; changed: number;
  reordered: boolean;
  material: boolean; // any of the above: the reader should be offered the fresh list
  extras: Set<string>; // stories in both whose other fields alone differ
}

// What a graph differing from the one drawn means: stories new, changed, gone or reordered, or the same stories
// clustered otherwise ("Regrouped"); null when only reader fields (liked, translation, …) differ.
export function graphChange(old: Graph, fresh: Graph): string | null {
  const diff = compareStories(old.nodes, fresh.nodes);
  if (diff.material) return diffText(diff);
  const shape = (g: Graph) => JSON.stringify([g.clusters, g.links, g.nodes.map((n) => [n.id, n.cluster])]);
  return shape(old) === shape(fresh) ? null : "Regrouped";
}

export function compareStories(old: Story[], fresh: Story[]): StoriesDiff {
  const before = new Map(old.map((s) => [s.id, s]));
  const now = new Set(fresh.map((s) => s.id));
  let added = 0, changed = 0;
  const extras = new Set<string>();
  for (const s of fresh) {
    const was = before.get(s.id);
    if (!was) added++;
    else if (core(was) !== core(s)) changed++;
    else if (JSON.stringify(was) !== JSON.stringify(s)) extras.add(s.id);
  }
  const removed = old.filter((s) => !now.has(s.id)).length;
  const kept = (list: Story[], other: Set<string>) => list.filter((s) => other.has(s.id)).map((s) => s.id).join("\n");
  const reordered = kept(old, now) !== kept(fresh, new Set(before.keys()));
  return { added, removed, changed, reordered, material: added + removed + changed > 0 || reordered, extras };
}

// The notice's words for a material difference, e.g. "3 new, 1 changed".
export function diffText(d: StoriesDiff): string {
  const parts = [d.added && `${d.added} new`, d.changed && `${d.changed} changed`, d.removed && `${d.removed} gone`].filter(Boolean);
  return parts.length ? parts.join(", ") : "Reordered";
}

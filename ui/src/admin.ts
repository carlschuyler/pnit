import type { DataStats, FetchChoice, GuestLogin, MonthStats, MoodList, SourceInfo, UserRole } from "./api.js";
import { $, el, countryName, fetchControl, getJson, languageName, multiPicker, type Picker } from "./common.js";
import { mountMoodEditor, setCatalog, showRules } from "./mood-editor.js";

const TABS = ["users", "guests", "moods", "fetch", "stats"];
const ROLES: Record<string, string> = { admin: "Admin", user: "User", guest: "Guest" };

// The tab is in the URL hash, so it lasts only for this view.
let statsLoaded = false, moodsLoaded = false, feedsLoaded = false;
function showTab() {
  const tab = TABS.includes(location.hash.slice(1)) ? location.hash.slice(1) : TABS[0];
  for (const t of TABS) $(`panel-${t}`).hidden = t !== tab;
  for (const a of document.querySelectorAll<HTMLAnchorElement>(".subtabs a")) {
    if (a.hash === `#${tab}`) a.setAttribute("aria-current", "true");
    else a.removeAttribute("aria-current");
  }
  if (tab === "stats" && !statsLoaded) { statsLoaded = true; loadStats(); }
  if (tab === "guests") loadGuests(); // fresh each time: new ones come in
  if (tab === "moods" && !moodsLoaded) { moodsLoaded = true; loadMoods(); }
  if (tab === "fetch" && !feedsLoaded) { feedsLoaded = true; loadFeeds(); }
  if (tab === "fetch") checkFetch(); // one running or waiting shows at once, not at the next check (30 s)
}

// When a user was last active, in the viewer's time zone; "—" if not since it was recorded.
const lastActive = (t: number) => (t ? new Date(t * 1000).toLocaleString([], { dateStyle: "medium", timeStyle: "short" }) : "—");

// Every user, their role and last activity, by username; under each, Flags: their Optional Features, saved as
// a box is ticked or unticked. Open dropdowns stay open when the list is redrawn.
const openFlags = new Set<string>();
function showUsers(users: UserRole[]) {
  const row = (cells: string[], tag: "th" | "td") => el("tr", {}, ...cells.map((c) => el(tag, { textContent: c })));
  const flags = (u: UserRole) => {
    const on = new Set(u.features);
    const drop = el("details", { className: "user-flags", open: openFlags.has(u.username) },
      el("summary", { textContent: "Flags" }),
      el("div", { className: "features-list" }, ...u.flags.map((f) => {
        // One they can't have (an admin's, for a user) is dimmed and can't be ticked.
        const off = !u.available.includes(f.name);
        const box = el("input", { type: "checkbox", value: f.name, checked: on.has(f.name), disabled: off }) as HTMLInputElement;
        box.addEventListener("change", () => saveFlags(u.username, drop));
        return el("label", { className: `feature-row${off ? " unavailable" : ""}`, title: off ? `Not for ${ROLES[u.role] ?? u.role}s` : f.description },
          box, el("span", {}, el("b", { textContent: f.title }), el("small", { textContent: f.description })));
      })));
    drop.addEventListener("toggle", () => { if (drop.open) openFlags.add(u.username); else openFlags.delete(u.username); });
    return el("tr", { className: "flags-row" }, el("td", { colSpan: 3 }, drop));
  };
  $("users").replaceChildren(el("thead", {}, row(["User", "Role", "Last activity"], "th")),
    el("tbody", {}, ...users.flatMap((u) => [row([u.username, ROLES[u.role] ?? u.role, lastActive(u.last_active)], "td"), flags(u)])));
}
function usersError(e: Error) {
  $("users-error").hidden = false;
  $("users-error").textContent = e.message;
}
async function users(resp: Response): Promise<UserRole[]> {
  if (!resp.ok) throw new Error((await resp.text()).trim() || `${resp.status} ${resp.statusText}`);
  return resp.json() as Promise<UserRole[]>;
}
async function saveFlags(username: string, drop: HTMLElement) {
  const body = new URLSearchParams({ action: "features", username });
  for (const box of drop.querySelectorAll<HTMLInputElement>("input:checked")) body.append("feature", box.value);
  $("users-error").hidden = true;
  await fetch("/api/admin/users", { method: "POST", body }).then(users).then(showUsers)
    .catch((e: Error) => usersError(new Error(`Couldn't save ${username}'s flags: ${e.message}`)));
}
fetch("/api/admin/users").then(users).then(showUsers)
  .catch((e: Error) => usersError(new Error(`Couldn't load the users: ${e.message}`)));

// ---------- Guest sign-ins ----------
function loadGuests() {
  getJson("/api/admin/guest-logins").then((logins: GuestLogin[]) => {
    $("guests-error").hidden = true;
    fill($("guests"), ["Name", "Signed in", "Account"], logins.map((g) => [g.name, lastActive(g.signed_in_at), g.username || "—"]), []);
  }).catch((e: Error) => {
    $("guests-error").hidden = false;
    $("guests-error").textContent = `Couldn't load the guest sign-ins: ${e.message}`;
  });
}

// ---------- Public moods ----------
// The editor of Preferences > Moods (mood-editor.ts), on the public moods.
mountMoodEditor($("mood-editor"), { api: "/api/admin/public-moods", personal: false });
function loadMoods() {
  Promise.all([getJson("/api/admin/public-moods"), getJson("/api/languages"), getJson("/api/sources"), getJson("/api/labels")])
    .then(([list, languages, sources, labels]: [MoodList, string[], SourceInfo[], string[]]) => {
      setCatalog(languages, sources, labels);
      showRules(list, null);
    })
    .catch((e: Error) => {
      $("moods-error").hidden = false;
      $("moods-error").textContent = `Couldn't load the public moods: ${e.message}`;
    });
}

// ---------- Fetch ----------
// The feeds to fetch, grouped by language or country (as on Sources) or not; none chosen: every feed.
// The button says how many.
let feedPicker: Picker | null = null, everyFeed = 0; // feeds and sources not disabled, besides the personal ones
const fetchNow = $<HTMLButtonElement>("fetch-now");
const chosenFeeds = () => feedPicker?.selected() ?? [];
const checkFetch = fetchControl($("fetch-control"), () => {}, fetchNow, chosenFeeds);
function labelFetch() {
  const n = chosenFeeds().length;
  fetchNow.textContent = n ? `Fetch ${n} feed${n > 1 ? "s" : ""} now` : `Fetch every feed${everyFeed ? ` (${everyFeed})` : ""} now`;
}
function loadFeeds() {
  getJson("/api/fetch/feeds").then((feeds) => {
    everyFeed = feeds.filter((f) => !f.disabled && f.key !== "personal").length;
    const byKey = new Map(feeds.map((f) => [f.key, f]));
    const grouping = (by: (f: FetchChoice) => string) => (key: string) => (key === "personal" ? "Personal" : by(byKey.get(key)!));
    const groupings = [
      { value: "language", label: "By language", group: grouping((f) => (f.language ? languageName(f.language) : "Language not declared")) },
      { value: "country", label: "By country", group: grouping((f) => (f.country ? countryName(f.country) : "Country not known")) },
      { value: "", label: "Ungrouped", group: () => "" },
    ];
    feedPicker = multiPicker($("fetch-feeds"), labelFetch, feeds.map((f) => ({
      value: f.key, name: f.name, group: groupings[0].group(f.key), off: f.disabled, tip: f.disabled ? "Disabled: not fetched" : "",
    })), [], "Every feed", "feed", () => null, [], () => {}, false, groupings);
    labelFetch();
  }).catch((e: Error) => {
    $("fetch-error").hidden = false;
    $("fetch-error").textContent = `Couldn't load the feeds: ${e.message}`;
  });
}

// ---------- Data stats ----------
// Bytes as KB, MB or GB: one decimal under 10, none above.
function size(n: number): string {
  const units = ["B", "KB", "MB", "GB", "TB"];
  let i = 0;
  while (n >= 1000 && i < units.length - 1) { n /= 1000; i++; }
  return `${i && n < 10 ? n.toFixed(1) : Math.round(n)} ${units[i]}`;
}
const count = (n: number) => n.toLocaleString();
const SHOWN_TABLES = ["pnit_documents", "pnit_story_entities", "pnit_enriched", "pnit_entity_links", "pnit_entity_cache", "pnit_entities"];
const day = (iso: string | null) => (iso ? iso.slice(0, 10) : "—");

// A table: a header row of names, then rows of cells; numeric columns are right-aligned.
function fill(table: HTMLElement, head: string[], rows: string[][], numeric: number[]) {
  const row = (cells: string[], tag: "th" | "td") => el("tr", {}, ...cells.map((c, i) => el(tag, { className: numeric.includes(i) ? "num" : "", textContent: c })));
  table.replaceChildren(el("thead", {}, row(head, "th")), el("tbody", {}, ...rows.map((r) => row(r, "td"))));
}

// The query scans every table, so it can take a while: it runs when the tab is first shown, and
// the loading line shows until it answers, once it has taken half a second (as loading() in common.ts).
function loadStats() {
  setTimeout(() => { if (document.getElementById("loading")) $("loading").hidden = false; }, 500);
  fetch("/api/stats").then((r) => {
    if (!r.ok) throw new Error(`${r.status} ${r.statusText}`);
    return r.json() as Promise<DataStats>;
  }).then((s) => {
    fill($("totals"), ["Stories", "Published", "Undated", "Fetched", "Database"], [[
      count(s.stories), `${day(s.oldest)} → ${day(s.newest)}`, count(s.undated),
      `${day(s.first_fetched)} → ${day(s.last_fetched)}`, size(s.database_bytes),
    ]], [0, 2, 4]);

    // Cumulative runs from the oldest month; undated stories are outside it.
    const dated = s.months.filter((m) => m.month);
    let running = 0;
    const cumulative = new Map<MonthStats, number>(dated.slice().reverse().map((m) => [m, (running += m.body + m.raw_payload)]));
    fill($("months"), ["Month", "Stories", "Body", "Raw payload", "Total", "Cumulative"],
      s.months.map((m) => [m.month || "undated", count(m.stories), size(m.body), size(m.raw_payload),
        size(m.body + m.raw_payload), m.month ? size(cumulative.get(m)!) : ""]), [1, 2, 3, 4, 5]);
    const cumulativeHead = $("months").querySelector<HTMLElement>("th:last-child")!;
    cumulativeHead.title = "If I delete everything published in this month or earlier, how much text goes?";
    cumulativeHead.append(" ", el("span", { className: "help", textContent: "?" }));

    // Only the tables that grow with the stories are listed; the overhead row still counts them all.
    const data = s.tables.reduce((sum, t) => sum + t.bytes, 0);
    const tables = s.tables.filter((t) => SHOWN_TABLES.includes(t.table)).sort((a, b) => b.bytes - a.bytes);
    fill($("tables"), ["Table", "Rows", "Size"], [
      ...tables.flatMap((t) => {
        // A split table (documents) is followed by its largest columns, largest first.
        const name = t.table.replace(/^pnit_/, "");
        const columns = Object.entries(t.columns).sort((a, b) => b[1] - a[1]);
        return [[name, count(t.rows), size(t.bytes)], ...columns.map(([c, n]) => [`${name} › ${c}`, "", size(n)])];
      }),
      ["(indexes and overhead)", "", `~${size(Math.max(0, s.database_bytes - data))}`],
    ], [1, 2]);
    // Words too long to search: each story's link (when it has one) for a person to see what they are.
    $("long-words").replaceChildren(el("thead", {}, el("tr", {}, ...["Characters", "Where", "Story", "Source", "Starts with"]
      .map((h, i) => el("th", { className: i === 0 ? "num" : "", textContent: h })))),
    el("tbody", {}, ...s.long_words.map((w) => el("tr", {},
      el("td", { className: "num", textContent: count(w.chars) }),
      el("td", { textContent: w.part }),
      el("td", {}, w.url ? el("a", { href: w.url, target: "_blank", rel: "noopener", textContent: w.title || w.story })
        : el("span", { textContent: w.title || w.story })),
      el("td", { textContent: w.source }),
      el("td", {}, el("code", { textContent: w.word }))))));
    if (!s.long_words.length) $("long-words-note").textContent = "None: every word in every story is short enough to search.";
    $("loading").remove();
    $("results").hidden = false;
  }).catch((e: Error) => {
    $("loading").hidden = false; // the error shows at once
    $("loading").className = "stat";
    $("loading").textContent = `Couldn't load the stats: ${e.message}`;
  });
}

window.addEventListener("hashchange", showTab);
showTab();

import type { ApiSource, Feature, MoodList, PersonalFeed, SourceInfo, Watches } from "./api.js";
import { $, el, applyFeatures, ensureFeatures, getJson, loading, postReply, showWatchNews } from "./common.js";
import { markUnwatched, mountMoodEditor, setCatalog, showRules } from "./mood-editor.js";
const TABS = ["rules", "feeds", "features"];

// The tab is in the URL hash, so it lasts only for this view.
function showTab() {
  const tab = TABS.includes(location.hash.slice(1)) ? location.hash.slice(1) : TABS[0];
  for (const t of TABS) $(`panel-${t}`).hidden = t !== tab;
  for (const a of document.querySelectorAll<HTMLAnchorElement>(".subtabs a")) {
    if (a.hash === `#${tab}`) a.setAttribute("aria-current", "true");
    else a.removeAttribute("aria-current");
  }
}
window.addEventListener("hashchange", showTab);
showTab();

// ---------- moods (see mood-editor.ts) ----------
mountMoodEditor($("mood-editor"), { api: "/api/moods", personal: true, onWatches: (w) => showWatching(w) });

// ---------- optional features ----------
let featureChoices: Feature[] = [];
let featureOn = new Set<string>();

function showFeatures() {
  $("features-list").replaceChildren(...featureChoices.map((f) => {
    const box = el("input", { type: "checkbox", name: "feature", value: f.name, checked: featureOn.has(f.name) }) as HTMLInputElement;
    box.addEventListener("change", () => saveFeatures());
    return el("label", { className: "feature-row", title: f.description },
      box, el("span", {}, el("b", { textContent: f.title }), el("small", { textContent: f.description })));
  }));
}

function checkedFeatures(): string[] {
  return [...$("features-list").querySelectorAll<HTMLInputElement>("input:checked")].map((box) => box.value);
}

async function saveFeatures() {
  const on = checkedFeatures();
  applyFeatures(on);
  const body = new URLSearchParams({ action: "features" });
  for (const name of on) body.append("feature", name);
  const resp = await loading("Saving…", fetch("/api/preferences", { method: "POST", body }));
  if (!resp.ok) {
    $("saved").textContent = `Couldn't save: ${(await resp.text()).trim()}`;
    return;
  }
  $("saved").textContent = "Saved.";
  featureOn = new Set((await postReply("/api/preferences", resp)).features);
}

// ---------- personal sources ----------
let personal: { feeds: PersonalFeed[]; api: ApiSource[] } = { feeds: [], api: [] };
function showPersonal() {
  $("feed-list").replaceChildren(...(personal.feeds.length
    ? personal.feeds.map((f) => {
      const remove = el("button", { className: "btn", type: "button", textContent: "Remove" });
      remove.addEventListener("click", () => postFeed({ action: "remove", url: f.url }));
      return el("div", { className: "feed-row" }, el("span", { textContent: f.name || f.source || f.url, title: f.url }), remove);
    })
    : [el("p", { className: "empty", textContent: "No feeds of your own yet." })]));
  $("api-list").replaceChildren(...(personal.api.length
    ? personal.api.map((a) => el("div", { className: "feed-row" },
      a.key_set ? el("b", { className: "warn" })
        : el("b", { className: "warn error", textContent: "!",
          title: `${a.key} is not set in the server's environment, so ${a.source} isn't fetched. Set it (e.g. in .envrc) and restart the server.` }),
      el("span", { textContent: a.source }),
      el("small", { textContent: a.active || !a.key_set ? a.key : `${a.key}: not fetched (disabled)` })))
    : [el("p", { className: "empty", textContent: "None." })]));
}

// ---------- subscriptions (paywalled sources the user pays for) ----------
let paywalled: string[] = [];
let paid = new Set<string>();
function showPaid() {
  $("paid-list").replaceChildren(...(paywalled.length
    ? paywalled.map((source) => {
      const box = el("input", { type: "checkbox", value: source, checked: paid.has(source) }) as HTMLInputElement;
      box.addEventListener("change", () => savePaid());
      return el("label", { className: "feed-row" }, box, el("span", { textContent: source }));
    })
    : [el("p", { className: "empty", textContent: "None." })]));
}

async function savePaid() {
  const body = new URLSearchParams({ action: "paid" });
  for (const box of $("paid-list").querySelectorAll<HTMLInputElement>("input:checked")) body.append("source", box.value);
  const resp = await loading("Saving…", fetch("/api/preferences", { method: "POST", body }));
  $("saved").textContent = resp.ok ? "Saved." : `Couldn't save: ${(await resp.text()).trim()}`;
  if (resp.ok) paid = new Set((await postReply("/api/preferences", resp)).paid);
  showPaid();
}

async function postFeed(fields: Record<string, string>): Promise<boolean> {
  const resp = await fetch("/api/feeds", { method: "POST", body: new URLSearchParams(fields) });
  $("saved").textContent = resp.ok ? "Saved." : `Couldn't save: ${(await resp.text()).trim()}`;
  if (resp.ok) {
    personal.feeds = (await postReply("/api/feeds", resp)).feeds;
    showPersonal();
  }
  return resp.ok;
}

$("feed-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  const feedForm = e.target as HTMLFormElement;
  const value = (name: string) => (feedForm.elements.namedItem(name) as HTMLInputElement).value.trim();
  if (await postFeed({ action: "add", url: value("url"), name: value("name") })) feedForm.reset();
});

loading("Loading your preferences…", Promise.all([
  getJson("/api/moods", "mood="),
  getJson("/api/preferences"),
  getJson("/api/languages"),
  getJson("/api/sources"),
  getJson("/api/labels"),
])).then(([list, prefs, languages, sources, labels]: [MoodList, Awaited<ReturnType<typeof getJson<"/api/preferences">>>, string[], SourceInfo[], string[]]) => {
  setCatalog(languages, sources, labels);
  showRules(list, null);
  personal = { feeds: prefs.feeds, api: prefs.api_sources };
  showPersonal();
  $("personal-feeds").hidden = prefs.guest; // guests have none
  $("guest-no-feeds").hidden = !prefs.guest;
  paywalled = prefs.paywalled;
  paid = new Set(prefs.paid);
  showPaid();
  featureChoices = prefs.available_features;
  featureOn = new Set(prefs.features);
  showFeatures();
  ensureFeatures(prefs.features);
});

// Watching: each watched mood, with how many stories are new, and × to stop watching it.
function showWatching(w: Watches) {
  $("watch-list").replaceChildren(...(w.watches.length ? w.watches.map((x) => {
    const stop = el("button", { className: "btn", type: "button", textContent: "×", title: `Stop watching ${x.name}`, ariaLabel: `Stop watching ${x.name}` });
    stop.addEventListener("click", async () => {
      const resp = await fetch("/api/watches", { method: "POST", body: new URLSearchParams({ action: "unwatch", key: x.key }) }).catch(() => null);
      if (!resp?.ok) return;
      const next = await postReply("/api/watches", resp);
      markUnwatched(x.key);
      showWatching(next);
      showWatchNews(next);
    });
    return el("div", { className: "watch-row" }, el("a", { href: `/?${new URLSearchParams({ mood: x.key })}`, textContent: x.name }),
      el("span", { className: "stat", textContent: x.new ? ` · ${x.new} new` : "" }), stop);
  }) : [el("p", { className: "stat", textContent: "You aren't watching any moods." })]));
}
void getJson("/api/watches").then(showWatching).catch(() => {});

import type { SourceInfo } from "./api.js";
import { $, el, byLanguage, collapseExpandButtons, countryName, getJson, languageName, postReply } from "./common.js";
import type { Group } from "./common.js";

// The sources editor, opened in a new tab from a Sources dropdown (?pick=<token>&source=… repeated):
// sources grouped by language or country (or not), the choice sent back to the dropdown that
// opened it on Done. Without pick (the Sources tab), a read-only way to browse them: nothing to choose.
const page = new URLSearchParams(location.search);
const token = page.get("pick") || "";
const editing = Boolean(token);
if (editing) $("source-heading").textContent = "Edit sources";
let selected = new Set(page.getAll("source"));

function byCountry<T extends { country: string }>(sources: T[]): Group<T>[] {
  const groups = new Map<string, T[]>();
  for (const s of sources) {
    if (!groups.has(s.country)) groups.set(s.country, []);
    groups.get(s.country)!.push(s);
  }
  return [...groups].map(([c, list]) => ({ c, heading: c ? countryName(c) : "Country not known", sources: list }))
    .sort((a, b) => (Number(!a.c) - Number(!b.c)) || a.heading.localeCompare(b.heading));
}

let sources: SourceInfo[] = (await getJson("/api/sources")).sort((a, b) => a.source.localeCompare(b.source));
const me = await getJson("/api/me");
const filter = el("input", { type: "search", placeholder: "Filter sources", ariaLabel: "Filter sources" });
const groupBy = el("select", { ariaLabel: "Group sources by" },
  el("option", { value: "language", textContent: "By language" }), el("option", { value: "country", textContent: "By country" }),
  el("option", { value: "", textContent: "Ungrouped" }));
const [collapseAll, expandAll] = collapseExpandButtons();
const clear = el("button", { className: "btn", type: "button", textContent: "Clear" });
// Done: the choice into the search that opened this (once), and back to it, closing this tab.
const done = el("button", { className: "btn", type: "button", textContent: "Done", title: "Back to the search, with these sources", hidden: !window.opener });
done.addEventListener("click", () => {
  window.opener?.postMessage({ pick: token, values: [...selected], done: true }, location.origin);
  window.close();
});
// Show all, only the chosen, or only the others.
let show: "all" | "in" | "out" = "all";
const shows = ([["all", "All"], ["in", "Selected"], ["out", "Not selected"]] as const).map(([value, text]) => {
  const b = el("button", { className: "btn", type: "button", textContent: text });
  b.addEventListener("click", () => { show = value; render(); });
  return [value, b] as const;
});
const list = el("div", { className: "picker-list" });
const collapsed = new Set<string>(); // groups closed, for this page only
// Browsing, each source's labels, changed in place: yours (everyone's, with what you added or took away),
// or for an admin, everyone's.
const labelsFor = el("select", { ariaLabel: "Whose labels", hidden: editing || !me.admin },
  el("option", { value: "mine", textContent: "My labels" }), el("option", { value: "everyone", textContent: "Everyone's labels" }));
labelsFor.addEventListener("change", () => render());
$("editor").replaceChildren(el("div", { className: "picker-top" }, filter, groupBy, labelsFor, collapseAll, expandAll, ...(editing ? [clear, done] : [])),
  ...(editing ? [el("div", { className: "show-bar" }, ...shows.map(([, b]) => b))] : []), list);
function changed() {
  const q = new URLSearchParams(page);
  q.delete("source");
  for (const s of selected) q.append("source", s);
  history.replaceState(null, "", `${location.pathname}?${q}`);
  render();
}

// Browsing (the Sources tab): + adds a source, a language or a country's sources to the current
// search (carried in this page's URL) and opens Stories with it.
function addButton(kind: "source" | "language", values: string[], what: string): HTMLElement {
  const b = el("button", { className: "add", type: "button", textContent: "+", title: `Add ${what} to the search` });
  b.addEventListener("click", (e) => {
    e.preventDefault(); e.stopPropagation();
    const q = new URLSearchParams(page);
    for (const v of values) q.append(`add-${kind}`, v);
    location.href = `/?${q}`;
  });
  return b;
}

// A warning triangle (hover for why): red if its last fetch failed, yellow if it has no stories yet.
function warning(s: SourceInfo): HTMLElement {
  if (s.error) return el("b", { className: "warn error", textContent: "!", title: `Last fetch failed: ${s.error}` });
  if (!s.count) return el("b", { className: "warn", textContent: "!", title: "No stories yet" });
  return el("b", { className: "warn" }); // keeps the names lined up
}

// More info: the source's Feed Info page, in a new tab.
function moreInfo(s: SourceInfo): HTMLElement {
  const a = el("a", { className: "more-info", href: `/feed-info?${new URLSearchParams({ source: s.source })}`, target: "_blank", rel: "noopener",
    textContent: "More info", title: `About ${s.source}` });
  a.addEventListener("click", (e) => e.stopPropagation()); // not the row's checkbox
  return a;
}

function labelCell(s: SourceInfo): HTMLElement {
  const everyone = labelsFor.value === "everyone", labels = everyone ? s.labels : s.my_labels;
  const cell = el("span", { className: "labels" });
  const show = () => {
    const b = el("button", { className: "labels-btn", type: "button", textContent: labels.join(", ") || "—",
      title: `Change ${everyone ? "everyone's" : "your"} labels of ${s.source}${everyone || labels.join() === s.labels.join() ? "" : ` (everyone's: ${s.labels.join(", ") || "none"})`}` });
    b.addEventListener("click", edit);
    cell.replaceChildren(b);
  };
  const edit = () => {
    const input = el("input", { value: labels.join(" "), placeholder: "science news …", ariaLabel: `Labels of ${s.source}, space between them` });
    const save = el("button", { className: "btn", type: "button", textContent: "Save" });
    const cancel = el("button", { className: "btn", type: "button", textContent: "Cancel" });
    const why = el("small", { className: "error" });
    const submit = async () => {
      const body = new URLSearchParams({ source: s.source, for: everyone ? "everyone" : "mine" });
      for (const label of input.value.split(/[\s,]+/).filter(Boolean)) body.append("label", label);
      const resp = await fetch("/api/source-labels", { method: "POST", body });
      if (!resp.ok) { why.textContent = (await resp.text()).trim(); return; }
      sources = (await postReply("/api/source-labels", resp)).sort((a, b) => a.source.localeCompare(b.source));
      render();
    };
    save.addEventListener("click", submit);
    cancel.addEventListener("click", show);
    input.addEventListener("keydown", (e) => { if (e.key === "Enter") void submit(); if (e.key === "Escape") show(); });
    cell.replaceChildren(input, save, cancel, why);
    input.focus();
  };
  show();
  return cell;
}

// Sorting: a column header sorts by it (in each group), again the other way round.
let sortBy = "Source", descending = false;
let sortKey: (s: SourceInfo) => string | number = (s) => s.source;
function sortButton(head: string, key: (s: SourceInfo) => string | number): HTMLElement {
  const on = sortBy === head;
  const b = el("button", { className: "sort", type: "button", textContent: `${head}${on ? (descending ? " ↓" : " ↑") : ""}`,
    title: `Sort by ${head.toLowerCase()}`, ariaPressed: String(on) });
  b.addEventListener("click", () => {
    descending = on ? !descending : head === "Stories"; // most stories first, names A to Z
    sortBy = head; sortKey = key;
    render();
  });
  return b;
}
function sorted(list: SourceInfo[]): SourceInfo[] {
  const by = (a: SourceInfo, b: SourceInfo) => {
    const x = sortKey(a), y = sortKey(b);
    const c = typeof x === "number" && typeof y === "number" ? x - y : String(x).localeCompare(String(y));
    return (descending ? -c : c) || a.source.localeCompare(b.source);
  };
  return [...list].sort(by);
}

function render() {
  for (const [value, b] of shows) b.setAttribute("aria-pressed", String(show === value));
  $("source-count").textContent = !editing ? `${sources.length} sources` : `${selected.size} of ${sources.length} chosen${token && !window.opener ? " (the page that opened this is gone: changes stay here)" : ""}`;
  const f = filter.value.trim().toLowerCase();
  // Grouped, Stories sorts the groups by their stories (the sources in each by name); the other
  // columns sort the sources within each group.
  const groupsByStories = Boolean(groupBy.value) && sortBy === "Stories";
  const shown = (groupsByStories ? [...sources].sort((a, b) => a.source.localeCompare(b.source)) : sorted(sources)).filter((s) => (!f || s.source.toLowerCase().includes(f)) && (show === "all" || (show === "in") === selected.has(s.source)));
  // A table in every view: language and country columns, but not the one the groups are by.
  const columns = [
    ...(groupBy.value === "language" ? [] : [{ head: "Language", text: (s: SourceInfo) => (s.language ? languageName(s.language) : "") }]),
    ...(groupBy.value === "country" ? [] : [{ head: "Country", text: (s: SourceInfo) => (s.country ? countryName(s.country) : "") }]),
  ];
  list.style.setProperty("--cols", `20px minmax(160px, 1fr) ${columns.map(() => "130px ").join("")}${editing ? "" : "minmax(120px, 1fr) "}60px 70px 70px`);
  const row = (s: SourceInfo) => {
    const box = el("input", { type: "checkbox", checked: selected.has(s.source) });
    box.addEventListener("change", () => { box.checked ? selected.add(s.source) : selected.delete(s.source); changed(); });
    const only = el("button", { className: "only", type: "button", textContent: "Only this", title: `Only ${s.source}` });
    only.addEventListener("click", (e) => { e.preventDefault(); selected = new Set([s.source]); changed(); });
    return el(editing ? "label" : "div", { className: `with-cols${editing ? "" : " read-only"}` },
      editing ? box : addButton("source", [s.source], s.source), el("span", { className: "source-name" }, warning(s), el("span", { textContent: s.source })), ...columns.map((c) => el("small", { className: "col", textContent: c.text(s) })),
      ...(editing ? [] : [labelCell(s)]),
      el("small", { textContent: String(s.count) }), editing ? only : el("span"), moreInfo(s));
  };
  const head = el("div", { className: "cols-head" }, el("span"),
    sortButton("Source", (s) => s.source),
    ...columns.map((c) => sortButton(c.head, c.text)), ...(editing ? [] : [el("span", { textContent: labelsFor.value === "everyone" ? "Everyone's labels" : "Labels" })]),
    sortButton("Stories", (s) => s.count), el("span"), el("span"));
  collapseAll.hidden = expandAll.hidden = !groupBy.value;
  list.classList.toggle("grouped", Boolean(groupBy.value)); // sources indented under their group's heading
  if (!groupBy.value) return list.replaceChildren(head, ...shown.map(row));
  const groups = groupBy.value === "country" ? byCountry(shown) : byLanguage(shown);
  const total = (g: { sources: SourceInfo[] }) => g.sources.reduce((n, s) => n + s.count, 0);
  if (groupsByStories) groups.sort((a, b) => (descending ? total(b) - total(a) : total(a) - total(b)) || a.heading.localeCompare(b.heading));
  list.replaceChildren(head, ...groups.map(({ heading, sources: group }) => {
    const key = `${groupBy.value}:${heading}`;
    // Browsing, a group's + adds its language, or its country's sources.
    const add = editing ? [] : groupBy.value === "language" ? (group[0].language ? [addButton("language", [group[0].language], heading)] : [])
      : group[0].country ? [addButton("source", group.map((s) => s.source), `${heading}'s sources`)] : [];
    const d = el("details", { className: "group", open: Boolean(f) || !collapsed.has(key) },
      el("summary", {}, ...add, el("span", { className: "arrow", ariaHidden: "true" }), el("span", { textContent: `${heading} (${group.length})` }), el("small", { className: "group-stories", textContent: `${total({ sources: group })} stories` })), ...group.map(row));
    d.dataset.key = key;
    d.addEventListener("toggle", () => { if (!f) d.open ? collapsed.delete(key) : collapsed.add(key); });
    return d;
  }));
}
function setAllOpen(open: boolean) {
  for (const d of list.querySelectorAll<HTMLDetailsElement>("details.group")) {
    d.open = open;
    open ? collapsed.delete(d.dataset.key!) : collapsed.add(d.dataset.key!);
  }
}
filter.addEventListener("input", render);
groupBy.addEventListener("change", render);
collapseAll.addEventListener("click", () => setAllOpen(false));
expandAll.addEventListener("click", () => setAllOpen(true));
clear.addEventListener("click", () => { selected = new Set(); changed(); });
render();

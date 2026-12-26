import { $, el, countryName, getJson, languageName } from "./common.js";

// One source's Feed Info (?source=<name>), opened from the sources editor's More info.
const name = new URLSearchParams(location.search).get("source") || "";
const [sources, dates] = await Promise.all([getJson("/api/sources"), getJson("/api/sources/dates", new URLSearchParams({ source: name }))]);
const s = sources.find((x) => x.source === name);
$("feed-name").textContent = name || "Feed Info";
document.title = `Snooooze ${name || "Feed Info"}`;

const day = (iso: string) => new Date(iso).toLocaleDateString(undefined, { year: "numeric", month: "short", day: "numeric" });
const fact = (label: string, value: Node | string) => [el("dt", { textContent: label }), el("dd", {}, value)];
$("feed-facts").replaceChildren(...(!s ? [el("dd", { textContent: "No such source." })] : [
  ...fact("Description", s.description || (s.described ? "The feed doesn't describe itself."
    : s.error ? "Not known: the feed can't be read (see Last fetch)." : "Not known yet: it's read on the next fetch.")),
  ...fact("Website", s.site ? el("a", { href: s.site, target: "_blank", rel: "noopener", textContent: s.site }) : "Not known"),
  // Wikipedia redirects ISO 639:<code> to the language's article.
  ...fact("Language", s.language ? el("a", { href: `https://en.wikipedia.org/wiki/ISO_639:${encodeURIComponent(s.language.split("-")[0])}`,
    target: "_blank", rel: "noopener", textContent: languageName(s.language) }) : "Not declared"),
  ...fact("Country", s.country ? countryName(s.country) : "Not known"),
  ...fact("Labels", s.labels.filter((l) => l !== "starter").join(", ") || "None"),
  ...fact("Stories", String(s.count)),
  ...fact("Dates", dates.first ? `${day(dates.first)} to ${day(dates.last)}` : "No dated stories"),
  ...(s.error ? fact("Last fetch", el("span", { className: "error", textContent: s.error })) : []),
]));

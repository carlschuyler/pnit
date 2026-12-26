import type { ArticleText, TranslationMention } from "./api.js";
import { $, el, getJson, languageName, postReply } from "./common.js";

// The translated raw text page (?id=&to=, from a tile's ⋮ menu): the stored translation into `to`,
// else the raw text translated by the browser's on-device Translator (where it has one for the
// pair), else by the server's; either is kept for the next reader. The text is marked with its
// language, for the browser's own Translate when neither can.
interface BrowserTranslator { translate(text: string): Promise<string> }
interface TranslatorApi {
  availability(o: { sourceLanguage: string; targetLanguage: string }): Promise<string>;
  create(o: { sourceLanguage: string; targetLanguage: string; monitor?: (m: EventTarget) => void }): Promise<BrowserTranslator>;
}
const api = (globalThis as { Translator?: TranslatorApi }).Translator;

const page = new URLSearchParams(location.search);
const id = page.get("id") || "";
const to = page.get("to") || (navigator.language || "en").split("-")[0].toLowerCase();
const status = $("status"), button = $<HTMLButtonElement>("translate");
const say = (text: string) => { status.textContent = text; };

// Where the translation stands: the original language, then not submitted / submitted (when; failed: why)
// / complete (when asked for, when made, and by the browser or the server).
const when = (t: number) => (t ? new Date(t * 1000).toLocaleString() : "");
function showState(story: ArticleText, browser?: { requested: number; done: number }) {
  const parts = [`Original language: ${story.language ? languageName(story.language) : "not known"}`];
  const t = story.translation, q = story.request;
  if (t || browser) {
    const requested = t ? t.requested_at : browser!.requested, done = t ? t.translated_at : browser!.done;
    const by = t ? ({ browser: "in the browser", server: "on the server" } as Record<string, string>)[t.method] : "in the browser";
    parts.push(`Translation: complete${by ? `, ${by}` : ""}`, ...(requested ? [`requested ${when(requested)}`] : []), `completed ${when(done)}`);
  } else if (q) {
    parts.push(`Translation: submitted ${when(q.requested_at)}`, ...(q.error ? [`failed: ${q.error}`] : ["waiting for the server"]));
  } else parts.push("Translation: not submitted");
  $("state").textContent = parts.join(" · ");
}

// The search's entities (entity=, from the tile) are marked yellow, the others gray, as on the raw text page.
const wanted = new Set(page.getAll("entity"));

// A part's text with its mentions (part 0: the title, 1…: the paragraphs) marked, each with its tooltip,
// and a link to Stories searching for just that entity (named as the tooltip names it).
function marked(text: string, part: number, mentions: TranslationMention[]): (string | HTMLElement)[] {
  const out: (string | HTMLElement)[] = [];
  let at = 0;
  for (const m of mentions.filter((m) => m.part === part && m.start >= 0 && m.end <= text.length)) {
    if (m.start < at) continue;
    const label = m.tip.split(" · ")[0] || text.slice(m.start, m.end);
    out.push(text.slice(at, m.start), el("a", { className: "entity", href: `/?${new URLSearchParams([["mood", ""], ["entity", m.entity], ["entity-label", label]])}` },
      el("mark", { className: wanted.has(m.entity) ? "hit" : "other", title: m.tip, textContent: text.slice(m.start, m.end) })));
    at = m.end;
  }
  out.push(text.slice(at));
  return out;
}

function show(title: string, paragraphs: string[], lang: string, mentions: TranslationMention[] = []) {
  $("article").lang = lang;
  $("title").replaceChildren(...marked(title, 0, mentions));
  document.title = title;
  $("paragraphs").replaceChildren(...paragraphs.map((p, i) => el("p", {}, ...marked(p, i + 1, mentions))));
}

const resp = await fetch(`/api/article?${new URLSearchParams({ id, to })}`);
if (!resp.ok) {
  say("No such story.");
} else {
  const story: ArticleText = await resp.json();
  const from = $("from");
  from.append(story.source, story.published_at ? ` · ${story.published_at.slice(0, 10)}` : "");
  if (/^https?:\/\//.test(story.url)) from.append(" · ", el("a", { href: story.url, textContent: "full article at source" }));

  // The languages to offer: this one, the browser's, and those the sources are in.
  const codes = new Set([to, ...navigator.languages.map((l) => l.split("-")[0].toLowerCase()), ...await getJson("/api/languages")]);
  const pick = $<HTMLSelectElement>("to");
  pick.replaceChildren(...[...codes].filter(Boolean).sort((a, b) => languageName(a).localeCompare(languageName(b)))
    .map((c) => el("option", { value: c, textContent: languageName(c), selected: c === to })));
  pick.addEventListener("change", () => {
    const q = new URLSearchParams(page);
    q.set("to", pick.value);
    location.search = q.toString();
  });

  const into = languageName(to);
  showState(story);
  // At the top: the raw text (the search's entities still marked), and the story's other translations.
  const raw = new URLSearchParams([["id", id], ...page.getAll("entity").map((e) => ["entity", e])]);
  const others = story.translations.filter((lang) => lang !== to);
  $("versions").replaceChildren(el("a", { href: `/article?${raw}`, textContent: "Raw text" }),
    ...(others.length ? [" · Also translated into: "] : []),
    ...others.flatMap((lang, i) => [...(i ? [" · "] : []),
      el("a", { href: `/article-translated?${new URLSearchParams([["id", id], ["to", lang], ...page.getAll("entity").map((e) => ["entity", e])])}`, textContent: languageName(lang) })]));
  if (story.translation) {
    show(story.translation.title, story.translation.paragraphs, to, story.translation.mentions);
  } else {
    show(story.title, story.paragraphs, story.language);
    const fromName = languageName(story.language);
    // The translator (a separate service), when the browser has none for this pair (or it failed): the
    // story goes in its queue, and the page looks for the translation until it's there.
    const onServer = async (why: string) => {
      const resp = await fetch("/api/translations/queue", { method: "POST", body: new URLSearchParams({ story: id, language: to }) });
      if (!resp.ok) {
        say(`Couldn't ask for a translation: ${(await resp.text()).trim()}. The browser's own Translate may work: the text is marked as ${fromName}.`);
        return;
      }
      say(`${why} Queued for translation into ${into}; this page shows it when it's done (you can close it and come back).`);
      showState({ ...story, request: await postReply("/api/translations/queue", resp) });
      for (;;) {
        await new Promise((done) => setTimeout(done, 5000));
        const now: ArticleText = await (await fetch(`/api/article?${new URLSearchParams({ id, to })}`)).json();
        showState(now);
        if (now.translation) {
          show(now.translation.title, now.translation.paragraphs, to, now.translation.mentions);
          say(`Translated into ${into}.`);
          return;
        }
        if (now.request?.error) {
          say(`Couldn't translate: ${now.request.error}. The browser's own Translate may work: the text is marked as ${fromName}.`);
          return;
        }
      }
    };
    if (story.language.split("-")[0] === to) say(`Already in ${into}.`);
    else if (!story.language) say("The story's language isn't known, so it can't be translated here. Your browser's own Translate may work.");
    else if (!api) void onServer("This browser has no translator here.");
    else {
      const pair = { sourceLanguage: story.language, targetLanguage: to };
      let why = "";
      const can = await api.availability(pair).catch((e: unknown) => { why = e instanceof Error ? e.message : String(e); return "unavailable"; });
      const run = async () => {
        button.hidden = true;
        const requested = Math.floor(Date.now() / 1000);
        try {
          say("Translating in the browser…");
          const t = await api.create({ ...pair, monitor: (m) => m.addEventListener("downloadprogress", (e) => {
            say(`Downloading the ${languageName(story.language)} to ${into} model… ${Math.round(((e as ProgressEvent).loaded || 0) * 100)}%`);
          }) });
          const title = await t.translate(story.title);
          const paragraphs: string[] = [];
          for (const p of story.paragraphs) {
            paragraphs.push(await t.translate(p));
            say(`Translating… ${paragraphs.length} of ${story.paragraphs.length}`);
          }
          show(title, paragraphs, to);
          const form = new URLSearchParams({ story: id, language: to, title, requested_at: String(requested) });
          for (const p of paragraphs) form.append("paragraph", p);
          const kept = await fetch("/api/translations", { method: "POST", body: form });
          if (kept.ok) {
            const stored = await postReply("/api/translations", kept);
            show(stored.title, stored.paragraphs, to);
            showState({ ...story, translation: stored });
            say(`Translated into ${into}.`);
          } else {
            showState(story, { requested, done: Math.floor(Date.now() / 1000) });
            say(`Translated into ${into} (not kept: ${(await kept.text()).trim()}).`);
          }
        } catch (e) {
          await onServer(`The browser couldn't translate (${e instanceof Error ? e.message : e}).`);
        }
      };
      button.addEventListener("click", () => void run());
      if (can === "unavailable") void onServer(`This browser can't translate ${fromName} into ${into}${why ? ` (${why})` : ""}.`);
      else if (can === "available") void run();
      else { // the browser's model has to be downloaded first, which needs a click
        say(`Translating ${fromName} into ${into} in the browser needs a download first.`);
        button.hidden = false;
      }
    }
  }
}

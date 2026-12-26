"""A story as an article page, with its entities marked, and its translations: stored ones, and the queue the translator works through."""

from __future__ import annotations

import html
import re
import shlex
import time
import urllib.parse
from collections import defaultdict
from collections.abc import Mapping, Sequence

from pnitlib.api_shapes import (
    ArticleText,
    StoryEntities,
    TileTranslation,
    Translation,
    TranslationMention,
    TranslationRequest,
)
from pnitlib.content import article_paragraphs, summarize
from pnitlib.db import DB, Row
from pnitlib.enrich import enrich_text

ARTICLE_SHORT = 2000  # characters: less, and the stored text is likely just the feed's summary


def entity_names(conn: DB, entities: Sequence[str]) -> dict[str, list[str]]:
    """Each entity's label and the names it was found under."""
    if not entities:
        return {}
    marks = ", ".join("?" * len(entities))
    names: dict[str, set[str]] = defaultdict(set)
    for r in conn.execute(f"SELECT entity, label AS name FROM pnit_entities WHERE entity IN ({marks})"
                          f" UNION SELECT entity, surface AS name FROM pnit_entity_cache WHERE entity IN ({marks})", [*entities, *entities]):
        if r["name"]:
            names[r["entity"]].add(r["name"])
    return {e: sorted(n) for e, n in names.items()}


ENTITY_KIND_NAMES = {"PER": "Person", "LOC": "Place", "ORG": "Organisation", "MISC": "Other"}  # as the Entities page says


def entity_tips(conn: DB, entities: Sequence[str]) -> dict[str, str]:
    """Each entity's tooltip on the raw text page: its canonical name and type ("Emmanuel Macron · Person")."""
    if not entities:
        return {}
    rows = conn.execute(f"SELECT entity, label, kind FROM pnit_entities WHERE entity IN ({', '.join('?' * len(entities))})", list(entities))
    return {r["entity"]: f"{r['label']} · {ENTITY_KIND_NAMES.get(r['kind'], 'Unknown type')}" for r in rows}


SHORT_NAME = 3  # characters: a name this short ("US", "AS") is marked only as written, capitals and all


def _terms(hits: Sequence[str], others: Sequence[str]) -> dict[tuple[str, bool], str]:
    """(text, case aside) -> kind, "hit" or "other" (a hit wins a name both have). A short name
    (SHORT_NAME) only as written; others case aside, so casefolded."""
    terms: dict[tuple[str, bool], str] = {}
    for kind, names in (("other", others), ("hit", hits)):
        for n in names:
            if n.strip():
                short = len(n) <= SHORT_NAME
                terms[(n if short else n.casefold(), not short)] = kind
    return terms


def _term_marks(text: str, terms: Mapping[tuple[str, bool], str], tips: Mapping[str, str],
                links: Mapping[str, str] | None = None) -> list[tuple]:
    """(start, end, kind, tooltip, link) of each whole-word match of terms in text, longest terms first."""
    if not terms:
        return []
    order = sorted(terms, key=lambda t: -len(t[0]))
    alts = "|".join(f"(?P<t{i}>{'(?i:' if ci else '(?:'}{re.escape(t)}))" for i, (t, ci) in enumerate(order))
    return [(m.start(), m.end(), terms[order[int(m.lastgroup[1:])]], tips.get(m.group().casefold(), ""),
             (links or {}).get(m.group().casefold(), ""))
            for m in re.finditer(rf"(?<!\w)(?:{alts})(?!\w)", text)]


def _marked(text: str, hits: Sequence[str], others: Sequence[str], spans: Sequence[tuple] = (),
            tips: Mapping[str, str] | None = None, links: Mapping[str, str] | None = None) -> str:
    """text, escaped, with each of hits (yellow) and others (gray) marked where it stands as a whole
    word or phrase, case aside, except a short name (SHORT_NAME), only as written: "US" marks "US",
    not the "us" of "join us" or of "accused". Also spans, (start, end, "hit" or "other"[, tooltip]), as
    given[, tooltip[, link]]). A name's mark has the tooltip tips gives it and links to where links
    says (by the name, case aside). Where marks overlap, the earliest wins, then a hit, then the longest."""
    tips = {k.casefold(): v for k, v in (tips or {}).items()}
    links = {k.casefold(): v for k, v in (links or {}).items()}
    found = [(a, b, k, *(list(more) + ["", ""])[:2]) for a, b, k, *more in spans if 0 <= a < b <= len(text)]
    found += _term_marks(text, _terms(hits, others), tips, links)
    out, at = [], 0
    for a, b, kind, tip, link in sorted(found, key=lambda f: (f[0], f[2] != "hit", f[0] - f[1])):
        if a >= at:
            title = f' title="{html.escape(tip)}"' if tip else ""
            mark = f'<mark class="{kind}"{title}>{html.escape(text[a:b])}</mark>'
            out += [html.escape(text[at:a]), f'<a class="entity" href="{html.escape(link)}">{mark}</a>' if link else mark]
            at = b
    return "".join(out) + html.escape(text[at:])


def _placed(text: str, title: str, paragraphs: Sequence[str],
            mentions: Sequence[tuple]) -> list[list[tuple]] | None:
    """mentions, (start, end, kind) in text (enrich_text of the story), as spans of the title (first)
    and of each paragraph, which are that text's body split up: each is found in turn, the last
    perhaps cut short. None if they don't read the same (then the page matches names)."""
    if not text.startswith(title):
        return None
    regions, at = [(0, len(title))], len(title) + 2
    for p in paragraphs:
        rest = text[at:at + len(p)]
        if at < len(text) and rest != p and not (rest.endswith("…") and p.startswith(rest[:-1])):
            return None
        regions.append((at, at + len(p)))  # past the text's end (cut there): no spans
        at += len(p) + 1
    return [[(a - r0, b - r0, *rest) for a, b, *rest in mentions if r0 <= a and b <= r1] for r0, r1 in regions]


_LANGUAGE_CODE_RE = re.compile(r"[a-z]{2,3}(-[A-Za-z0-9]{2,8}){0,3}")
MAX_TRANSLATION_BYTES = 2_000_000  # a translation's form: a long article, percent-encoded


def visible_story(conn: DB, story: str, viewer: str | None):
    """The story's row (title, body, source, published_at, canonical_url, language), if viewer may see it."""
    row = conn.execute("SELECT title, body, source, published_at, canonical_url, language, owner FROM pnit_documents WHERE id = ?",
                       (story,)).fetchone()
    return row if row and row["owner"] in ("", viewer) else None


def article_text(conn: DB, story: str, viewer: str | None, to: str) -> ArticleText | None:
    """A story's raw text (as the raw text page shows it), and its stored translation into `to`."""
    row = visible_story(conn, story, viewer)
    if not row:
        return None
    language = row["language"] or ""
    if not language:
        found = conn.execute("SELECT language FROM pnit_source_languages WHERE source = ?", (row["source"],)).fetchone()
        language = found["language"] if found else ""
    t = stored_translation(conn, story, to) if to else None
    return {"title": row["title"] or "", "paragraphs": article_paragraphs(row["body"]), "source": row["source"] or "",
            "published_at": row["published_at"] or "", "url": row["canonical_url"] or "", "language": language,
            "translation": t,
            "request": translation_request(conn, story, to) if to and not t else None,
            "translations": translation_languages(conn, [story]).get(story, [])}


def store_translation(conn: DB, story: str, language: str, title: str, paragraphs: Sequence[str],
                      method: str = "browser", requested_at: int | None = None) -> Translation:
    """Keep a translation of a story's raw text (the first one stored stays; whitespace collapsed, as
    article_paragraphs does), made by method ("browser" or "server"), asked for at requested_at (default
    now); returns the stored one. Raises ValueError for a language that isn't a code (fr, pt-BR)."""
    if not _LANGUAGE_CODE_RE.fullmatch(language):
        raise ValueError("Not a language code")
    paragraphs = [" ".join(p.split()) for p in paragraphs]
    now = int(time.time())
    conn.execute("INSERT INTO pnit_translations (story, language, title, body, translated_at, requested_at, method)"
                 " VALUES (?, ?, ?, ?, ?, ?, ?) ON CONFLICT DO NOTHING",
                 (story, language, " ".join(title.split()), "\n\n".join(p for p in paragraphs if p), now,
                  now if requested_at is None else requested_at, method))
    conn.execute("UPDATE pnit_enriched SET classified = 0 WHERE story = ?", (story,))  # its labels: from this text too (see classify)
    conn.commit()
    return stored_translation(conn, story, language)


def stored_translation(conn: DB, story: str, language: str) -> Translation | None:
    """A kept translation, with the entities the enricher found in it (none until it has)."""
    t = conn.execute("SELECT title, body, translated_at, requested_at, method FROM pnit_translations WHERE story = ? AND language = ?",
                     (story, language)).fetchone()
    return {"title": t["title"], "paragraphs": t["body"].split("\n\n") if t["body"] else [], "translated_at": t["translated_at"],
            "requested_at": t["requested_at"], "method": t["method"], "mentions": translation_mentions(conn, story, language)} if t else None


def translation_mentions(conn: DB, story: str, language: str) -> list[TranslationMention]:
    """The entities the enricher found in a translation, in order, with each one's tooltip (entity_tips)."""
    rows = conn.execute("SELECT part, start, stop, entity FROM pnit_translation_mentions WHERE story = ? AND language = ?"
                        " ORDER BY part, start", (story, language)).fetchall()
    tips = entity_tips(conn, sorted({r["entity"] for r in rows}))
    return [{"part": r["part"], "start": r["start"], "end": r["stop"], "entity": r["entity"], "tip": tips.get(r["entity"], "")} for r in rows]


def translations_to_enrich(conn: DB, limit: int) -> list[Row]:
    """Kept translations the enricher hasn't found the entities in yet, newest first: story, language, title, body."""
    return conn.execute("SELECT story, language, title, body FROM pnit_translations WHERE enriched_at = 0"
                        " ORDER BY translated_at DESC LIMIT ?", (limit,)).fetchall()


def store_translation_mentions(conn: DB, story: str, language: str, mentions: Sequence[tuple[int, int, int, str, str]]) -> None:
    """A translation's entities as the enricher found them, (part, start, end, entity, surface), replacing any
    before; the translation is then enriched (its enriched_at set)."""
    conn.execute("DELETE FROM pnit_translation_mentions WHERE story = ? AND language = ?", (story, language))
    conn.executemany("INSERT INTO pnit_translation_mentions (story, language, part, start, stop, entity, surface)"
                     " VALUES (?, ?, ?, ?, ?, ?, ?)", [(story, language, *m) for m in mentions])
    conn.execute("UPDATE pnit_translations SET enriched_at = ? WHERE story = ? AND language = ?", (int(time.time()), story, language))
    conn.commit()


TRANSLATION_CLAIM_TTL = 30 * 60  # seconds before another translator run may take over a claimed request
TRANSLATION_ATTEMPTS = 3  # tries before a request that keeps failing stays failed


def queue_translation(conn: DB, story: str, viewer: str | None, to: str) -> TranslationRequest | None:
    """Ask the translator for the story's raw text in `to` (once: asking again keeps the request, and
    gives one that failed TRANSLATION_ATTEMPTS times as many tries again). None if viewer can't see the story.
    Raises ValueError for a language that isn't a code, or a story whose language isn't known."""
    if not _LANGUAGE_CODE_RE.fullmatch(to):
        raise ValueError("Not a language code")
    text = article_text(conn, story, viewer, to)
    if text is None:
        return None
    if text["translation"]:
        return {"queued": False, "error": "", "requested_at": 0}
    if not text["language"]:
        raise ValueError("The story's language isn't known")
    conn.execute("INSERT INTO pnit_translation_queue (story, language, requested_at) VALUES (?, ?, ?)"
                 " ON CONFLICT (story, language) DO UPDATE SET error = '', attempts = 0, claimed_by = '', claimed_at = 0"
                 " WHERE pnit_translation_queue.error <> ''",
                 (story, to, int(time.time())))
    conn.commit()
    return translation_request(conn, story, to)


def translation_request(conn: DB, story: str, to: str) -> TranslationRequest | None:
    """The story's request in the translation queue, if it's waiting (error: why it failed, if it did)."""
    row = conn.execute("SELECT error, requested_at FROM pnit_translation_queue WHERE story = ? AND language = ?", (story, to)).fetchone()
    return {"queued": True, "error": row["error"], "requested_at": row["requested_at"]} if row else None


def claim_translations(conn: DB, run: str, limit: int, newest: bool = False) -> list[Row]:
    """Claim up to limit requests for this translator run, oldest request first (newest: the most recently
    published story first, undated ones last): those unclaimed, or claimed longer than TRANSLATION_CLAIM_TTL
    ago, and not failed. Returns the claimed (story, language, requested_at) rows, in that order."""
    now = int(time.time())
    join, order = ((" LEFT JOIN pnit_documents d ON d.id = q.story",
                    "(COALESCE(d.published_at, '') = '') ASC, d.published_at DESC, q.requested_at") if newest else ("", "q.requested_at"))
    rows = conn.execute(f"SELECT q.story, q.language FROM pnit_translation_queue q{join}"
                        f" WHERE q.error = '' AND (q.claimed_by = '' OR q.claimed_at < ?) ORDER BY {order} LIMIT ?",
                        (now - TRANSLATION_CLAIM_TTL, limit)).fetchall()
    for r in rows:  # one at a time, so two runs racing for a row don't both get it
        conn.execute("UPDATE pnit_translation_queue SET claimed_by = ?, claimed_at = ? WHERE story = ? AND language = ?"
                     " AND (claimed_by = '' OR claimed_at < ?)", (run, now, r["story"], r["language"], now - TRANSLATION_CLAIM_TTL))
    conn.commit()
    return conn.execute(f"SELECT q.story, q.language, q.requested_at FROM pnit_translation_queue q{join}"
                        f" WHERE q.claimed_by = ? AND q.claimed_at = ? ORDER BY {order}", (run, now)).fetchall()


def finish_translation(conn: DB, story: str, language: str, error: str = "") -> None:
    """A claimed request is done: removed, or, with error, given back to be tried again, until it has
    failed TRANSLATION_ATTEMPTS times; then kept with why, for the reader to see, and not tried again."""
    if error:
        conn.execute("UPDATE pnit_translation_queue SET attempts = attempts + 1, claimed_by = '',"
                     " error = CASE WHEN attempts + 1 >= ? THEN ? ELSE '' END WHERE story = ? AND language = ?",
                     (TRANSLATION_ATTEMPTS, error, story, language))
    else:
        conn.execute("DELETE FROM pnit_translation_queue WHERE story = ? AND language = ?", (story, language))
    conn.commit()


def article_marks(conn: DB, story: str, q: str, wanted: set[str]) -> dict:
    """What an article page marks (article_page's hits, others, mentions, named and tips) for a
    search's words q and entities wanted."""
    # Marked: the search's words (q) and entities (entity=, repeated) in yellow; the other entities
    # enrich found in the story, under their names, in gray.
    found = [r["entity"] for r in conn.execute("SELECT entity FROM pnit_story_entities WHERE story = ?", (story,))]
    names = entity_names(conn, sorted(wanted | set(found)))
    try:
        words = shlex.split(q)
    except ValueError:
        words = q.split()
    hits = [w for w in words if w and not w.startswith("label:")]
    # Where enrich found them, once it has (ENRICH_VERSION 2); else by their names (named, others).
    # Each entity's mark tells its canonical name and type.
    about = entity_tips(conn, sorted(wanted | set(found)))
    # Each entity's mark links to Stories searching for just it.
    ids = sorted(wanted | set(found))
    labels = {r["entity"]: r["label"] for r in conn.execute(
        f"SELECT entity, label FROM pnit_entities WHERE entity IN ({', '.join('?' * len(ids))})", ids)} if ids else {}
    href = {e: entity_search_href(e, labels.get(e, e)) for e in ids}
    mentions = [(r["start"], r["stop"], "hit" if r["entity"] in wanted else "other", about.get(r["entity"], ""), href.get(r["entity"], ""))
                for r in conn.execute("SELECT start, stop, entity FROM pnit_story_mentions WHERE story = ?", (story,))]
    named = [n for e in wanted for n in names.get(e, [])]
    others = [n for e in found if e not in wanted for n in names.get(e, [])]
    tips = {n: about[e] for e in sorted(wanted | set(found), key=lambda e: e in wanted)  # a search's entity wins a shared name
            for n in names.get(e, []) if e in about}
    links = {n: href[e] for e in sorted(ids, key=lambda e: e in wanted) for n in names.get(e, [])}
    return {"hits": hits, "others": others, "mentions": mentions, "named": named, "tips": tips, "links": links}


def entity_search_href(entity: str, label: str) -> str:
    """Stories searching for just this entity: no mood, the entity as the search."""
    return "/?" + urllib.parse.urlencode([("mood", ""), ("entity", entity), ("entity-label", label)])


def article_page(title: str, body: str, source: str, published: str, url: str,
                 hits: Sequence[str] = (), others: Sequence[str] = (),
                 mentions: Sequence[tuple] = (), named: Sequence[str] = (), tips: Mapping[str, str] | None = None,
                 links: Mapping[str, str] | None = None, story: str = "", translations: Sequence[str] | None = None) -> bytes:
    """A story's text as stored (from its feed), as plain paragraphs: no markup but the paragraphs,
    the title, where it's from, and a note when it's short (then likely only the feed's summary).
    hits (the search's words and entities' names) marked in yellow, others (the story's other
    entities' names) in gray. The search's entities' names (named) are hits too, unless mentions
    ((start, end, "hit" or "other", tooltip) in enrich_text) place the entities: then only those are marked.
    tips and links: a name's tooltip and link where names are matched (see _marked). translations: with
    translate on, the languages it has been translated into, linked at the top (each named in the reader's
    browser), with Translate (into the browser's language) when there are none; None: translate off."""
    paragraphs = article_paragraphs(body)
    placed = _placed(enrich_text(title, body), title, paragraphs, mentions) if mentions else None
    spans = placed or [[] for _ in range(len(paragraphs) + 1)]
    if placed is None:
        hits = [*hits, *named]
    else:
        others = ()
    esc = html.escape
    link = f' · <a href="{esc(url)}"><em>full article at source</em></a>' if url.startswith(("http://", "https://")) else ""
    note = (f'<p class="note">This is all the feed sent ({sum(map(len, paragraphs)):,} characters): often just a summary.'
            f'{" Navigate to the full article to be sure." if link else ""}</p>' if sum(map(len, paragraphs)) < ARTICLE_SHORT else "")
    return (f'<!doctype html><html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">'
            f"<title>{esc(title)}</title><style>body {{ max-width: 42em; margin: 2em auto; padding: 0 1em; font: 16px/1.6 Georgia, serif; }}"
            f" .from, .note {{ color: #777; font: 13px system-ui, sans-serif; }} a {{ color: inherit; }}"
            f" mark.hit {{ background: #ffe066; }} mark.other {{ background: #ddd; }} a.entity {{ text-decoration: none; }}"
            f" .other-versions {{ color: #777; font: 13px system-ui, sans-serif; }}</style></head><body>"
            f"{_versions(story, translations)}"
            f"<h1>{_marked(title, hits, others, spans[0], tips, links)}</h1><p class=\"from\">{esc(source)}{' · ' + esc(published[:10]) if published else ''}{link}</p>{note}"
            + "".join(f"<p>{_marked(p, hits, others, sp, tips, links)}</p>" for p, sp in zip(paragraphs, spans[1:])) + "</body></html>").encode()


def _versions(story: str, translations: Sequence[str] | None) -> str:
    """The raw text page's link(s) to its translated page: one per language it has been translated into,
    named by a script in the reader's browser (Intl.DisplayNames), else Translate. "" with translate off."""
    if translations is None or not story:
        return ""
    def href(lang: str = "") -> str:
        return html.escape("/article-translated?" + urllib.parse.urlencode([("id", story), *([("to", lang)] if lang else [])]))
    links = " · ".join(f'<a href="{href(lang)}" data-lang="{html.escape(lang)}">{html.escape(lang)}</a>' for lang in translations)
    name = ("<script>for (const a of document.querySelectorAll('a[data-lang]')) { try { a.textContent ="
            " new Intl.DisplayNames(['en'], { type: 'language' }).of(a.dataset.lang) || a.textContent; } catch {} }</script>")
    return (f'<p class="other-versions">Translated: {links}{name}</p>' if translations
            else f'<p class="other-versions"><a href="{href()}">Translate</a></p>')


def pending_translations(conn: DB, ids: Sequence[str], to: str) -> set[str]:
    """Those of ids waiting in the translation queue for `to` (not failed); none without a `to`."""
    found: set[str] = set()
    for i in range(0, len(ids) if to else 0, 500):
        chunk = list(ids[i:i + 500])
        found |= {r["story"] for r in conn.execute(
            f"SELECT story FROM pnit_translation_queue WHERE language = ? AND error = '' AND story IN ({', '.join('?' * len(chunk))})",
            [to, *chunk])}
    return found


def failed_translations(conn: DB, ids: Sequence[str], to: str) -> dict[str, str]:
    """Those of ids whose request for `to` failed (see finish_translation), each with why; none without a `to`."""
    found: dict[str, str] = {}
    for i in range(0, len(ids) if to else 0, 500):
        chunk = list(ids[i:i + 500])
        found.update((r["story"], r["error"]) for r in conn.execute(
            f"SELECT story, error FROM pnit_translation_queue WHERE language = ? AND error <> '' AND story IN ({', '.join('?' * len(chunk))})",
            [to, *chunk]))
    return found


def translation_languages(conn: DB, ids: Sequence[str]) -> dict[str, list[str]]:
    """Each of these stories' languages it has been translated into, sorted (stories with none left out)."""
    found: dict[str, list[str]] = {}
    for i in range(0, len(ids), 500):
        chunk = list(ids[i:i + 500])
        for r in conn.execute(f"SELECT story, language FROM pnit_translations WHERE story IN ({', '.join('?' * len(chunk))})"
                              " ORDER BY story, language", chunk):
            found.setdefault(r["story"], []).append(r["language"])
    return found


def story_entities(conn: DB, ids: Sequence[str]) -> StoryEntities:
    """Each of these stories' entities (stories with none left out), and each entity's label."""
    stories: dict[str, list[str]] = {}
    labels: dict[str, str] = {}
    for i in range(0, len(ids), 500):
        chunk = list(ids[i:i + 500])
        for r in conn.execute(
                "SELECT se.story, se.entity, e.label FROM pnit_story_entities se JOIN pnit_entities e ON e.entity = se.entity"
                f" WHERE se.story IN ({', '.join('?' * len(chunk))}) ORDER BY se.story, se.entity", chunk):
            stories.setdefault(r["story"], []).append(r["entity"])
            labels[r["entity"]] = r["label"]
    return {"stories": stories, "labels": labels}


def story_languages(conn: DB, ids: Sequence[str]) -> dict[str, str]:
    """Each of these stories' language code (the story's, else its source's), "" if not known."""
    found: dict[str, str] = {}
    for i in range(0, len(ids), 500):
        chunk = list(ids[i:i + 500])
        for r in conn.execute(
                "SELECT d.id, COALESCE(NULLIF(d.language, ''), s.language, '') AS language FROM pnit_documents d"
                " LEFT JOIN pnit_source_languages s ON s.source = d.source"
                f" WHERE d.id IN ({', '.join('?' * len(chunk))})", chunk):
            found[r["id"]] = r["language"]
    return found


def tile_translations(conn: DB, ids: Sequence[str], to: str) -> dict[str, TileTranslation]:
    """The stored translations into `to` of those of ids not already in that language (the story's,
    else its source's), as tiles show them: the summary made as story_json makes it."""
    found: dict[str, TileTranslation] = {}
    primary = to.split("-")[0].lower()
    for i in range(0, len(ids) if to else 0, 500):
        chunk = list(ids[i:i + 500])
        rows = conn.execute(
            "SELECT t.story, t.title, t.body, COALESCE(NULLIF(d.language, ''), s.language, '') AS language"
            " FROM pnit_translations t JOIN pnit_documents d ON d.id = t.story"
            " LEFT JOIN pnit_source_languages s ON s.source = d.source"
            f" WHERE t.language = ? AND t.story IN ({', '.join('?' * len(chunk))})",
            [to, *chunk],
        )
        for r in rows:
            if r["language"].split("-")[0].lower() != primary:
                found[r["story"]] = {"title": r["title"], "summary": summarize(r["body"]), "language": r["language"]}
    return found

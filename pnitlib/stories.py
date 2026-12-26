"""Stories in the store: saving fetched ones, querying them, and what is recorded per source."""

from __future__ import annotations

import re
import urllib.parse
from collections import Counter
from collections.abc import Iterable, Sequence
from datetime import datetime, timedelta, timezone
from typing import Any

from pnitlib.api_shapes import SourceStories, Story
from pnitlib.content import document_image, long_words, summarize, word_count
from pnitlib.db import DB, Row
from pnitlib.model import Document
from pnitlib.moods import (
    PAID_LABEL,
    PAYWALL_LABEL,
    STARTER_LABEL,
    _phrase,
    _text_match_sql,
    _visible,
    add_source_counts,
    label_sql,
    my_source_labels,
    source_labels,
    source_languages,
)


def store_documents(conn: DB, docs: list[Document]) -> int:
    """Insert docs, ignoring ones already stored. Returns count of new rows."""
    return len(store_new_documents(conn, docs))


def stored_published(published: str, latest: datetime) -> str:
    """published_at as stored: in UTC, so that text order is time order (feeds give their own
    offsets: 10:07+13:00 is before 21:38+00:00), and no later than latest (when it was fetched: a
    date in the future, a feed's mistake, would sit atop newest first until then). Without an
    offset it counts as UTC. '' and anything unparseable stay as they are."""
    try:
        dt = datetime.fromisoformat(published)
    except (TypeError, ValueError):
        return published
    dt = dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)
    return min(dt, latest).isoformat()


def store_new_documents(conn: DB, docs: list[Document]) -> list[str]:
    """Insert docs, ignoring ones already stored. Returns the new ones' ids."""
    fetched = datetime.now(timezone.utc)
    now = fetched.isoformat()
    # One query for which are already stored, one batch for the rest: few round trips per feed.
    unique = list({d.id: d for d in docs}.values())
    stored = existing_ids(conn, [d.id for d in unique])
    new = [d for d in unique if d.id not in stored]
    if new:
        conn.executemany(
            """
            INSERT INTO pnit_documents
                (id, source, source_type, title, body, author, published_at,
                 canonical_url, tags, language, raw_payload, fetched_at, owner, words, image)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT (id) DO NOTHING
            """,
            # The raw payload is read for the image and not stored: nothing else needs it.
            [(d.id, d.source, d.source_type, d.title, d.body, d.author, stored_published(d.published_at, fetched), d.canonical_url,
              "\n".join(d.tags), d.language, "", now, d.owner, word_count(d.body), document_image(d)) for d in new],
        )
        add_source_counts(conn, [(d.owner, d.source) for d in new])
        record_long_words(conn, [(d.id, d.title, d.body) for d in new])
    conn.commit()
    return [d.id for d in new]


def record_long_words(conn: DB, stories: Iterable[tuple[str, str | None, str | None]]) -> int:
    """Store the long words (see long_words) of each (id, title, body) into pnit_long_words. Doesn't commit.
    Returns how many."""
    rows = [(story, part, *w) for story, title, body in stories
            for part, text in (("title", title), ("body", body)) for w in long_words(text)]
    if rows:
        conn.executemany("INSERT INTO pnit_long_words (story, part, start, chars, word) VALUES (?, ?, ?, ?, ?)"
                         " ON CONFLICT (story, part, start) DO NOTHING", rows)
    return len(rows)


def existing_ids(conn: DB, ids: Sequence[str]) -> set[str]:
    """Those of ids already in pnit_documents."""
    found: set[str] = set()
    for i in range(0, len(ids), 500):
        chunk = list(ids[i:i + 500])
        rows = conn.execute(f"SELECT id FROM pnit_documents WHERE id IN ({', '.join('?' * len(chunk))})", chunk)
        found.update(r["id"] for r in rows)
    return found


def query_documents(
    conn: DB,
    limit: int = 25,
    source: str | None = None,
    sources: list[str] | None = None,
    oldest_first: bool = False,
    search: str = "",
    languages: list[str] | None = None,
    liked_by: str | None = None,
    viewer: str | None = None,
    since: datetime | None = None,
    entity: str | Sequence[str] = "",
    labels: list[str] | None = None,
    rule: tuple[str, list] | None = None,
    full_text: bool = False,
    rank: Sequence[str] = (),
) -> list[Row]:
    """Stories matching the filters (see _document_where), newest (or oldest) first, without
    duplicates (see story_key), up to limit. rank (Postgres with full text only): words or phrases
    to order by relevance to instead (title over body, then newest first)."""
    where, params = _document_where(conn, source=source, sources=sources, search=search, languages=languages,
                                    liked_by=liked_by, viewer=viewer, since=since, entity=entity, labels=labels, rule=rule,
                                    full_text=full_text)
    # published_at is ISO 8601, so lexical sort == chronological. Empty dates sort last: newest first,
    # '' is the least of them already (never NULL; store_new_documents writes text), and the plain
    # order reads pnit_documents_published backwards instead of sorting every story (5 s to 5 ms).
    order = " ORDER BY (published_at = '') ASC, published_at ASC" if oldest_first and not rank else " ORDER BY published_at DESC"
    order_params: list = []
    if rank:
        query = " || ".join("pnit_query(?)" for _ in rank)
        order = f" ORDER BY ts_rank_cd(pnit_story_tsv(language, title, body), {query}) DESC," + order.removeprefix(" ORDER BY")
        order_params = [_phrase(t) for t in rank]
    # Sort just the ids, then read the chosen rows whole: sorting whole rows drags every
    # matching story's body and raw payload through the sort (about 3x slower for 400).
    ids = "SELECT id FROM pnit_documents" + (" WHERE " + " AND ".join(where) if where else "") + order + " LIMIT ?"
    sql = f"SELECT * FROM pnit_documents WHERE id IN ({ids}){order}"
    # Fetch extra rows so dropping duplicates still fills the limit.
    params += [*order_params, limit * 2, *order_params]
    rows = conn.execute(sql, params)
    return _unique_stories((r for r in rows if published_since(r, since)) if since else rows, limit)


def broaden_counts(conn: DB, kind: str, rest: tuple[str, list] | None, current: tuple[str, list],
                   viewer: str | None, liked_by: str | None, entity: Sequence[str]) -> dict[str, int]:
    """For a search split by kind (language or source; see split_kind): how many stories each value of
    kind its current clauses keep out would let in, given the rest of the search (only those that would).
    A language is a source's (as a language clause has it)."""
    where, params = _document_where(conn, liked_by=liked_by, viewer=viewer, entity=entity, rule=rest)
    where.append(f"NOT ({current[0]})")
    params += current[1]
    stories = "SELECT source FROM pnit_documents WHERE " + " AND ".join(where)
    sql = (f"SELECT sl.language AS value, COUNT(*) AS n FROM ({stories}) d JOIN pnit_source_languages sl ON sl.source = d.source"
           " WHERE sl.language <> '' GROUP BY sl.language" if kind == "language"
           else f"SELECT d.source AS value, COUNT(*) AS n FROM ({stories}) d GROUP BY d.source")
    return {r["value"]: int(r["n"]) for r in conn.execute(sql, params)}


def _document_where(
    conn: DB,
    source: str | None = None,
    sources: list[str] | None = None,
    search: str = "",
    languages: list[str] | None = None,
    liked_by: str | None = None,
    viewer: str | None = None,
    since: datetime | None = None,
    entity: str | Sequence[str] = "",
    labels: list[str] | None = None,
    rule: tuple[str, list] | None = None,
    full_text: bool = False,
) -> tuple[list[str], list]:
    """WHERE clauses on pnit_documents (to AND together) and their params.
    source is a case-insensitive substring match (CLI); sources is a list of exact names (UI).
    search matches title or body, or the label or any name (in any language) of an entity
    `pnit enrich` found in the story: by Postgres full text with full_text, else as a substring
    (see _text_match_sql). languages keeps
    sources whose feed declares one of them (see pnit_source_languages). liked_by keeps the
    stories that user liked. viewer keeps the stories everyone sees plus that user's own (from
    their personal feeds); None (the CLI) keeps every story. since keeps stories published at or
    after it (a time-zone-aware datetime). entity (a Wikidata id, or several: any of them) keeps
    the stories `pnit enrich` found it in (exactly: a story not enriched yet has none)."""
    where: list[str] = []
    params: list = []
    if viewer is not None:
        where.append("(owner = '' OR owner = ?)")
        params.append(viewer)
    if sources:
        where.append(f"source IN ({', '.join('?' * len(sources))})")
        params.extend(sources)
    elif source:
        where.append("LOWER(source) LIKE ?")
        params.append(f"%{source.lower()}%")
    if search:
        match, match_params = _text_match_sql(search, full_text and conn.postgres)
        where.append(match)
        params.extend(match_params)
    if languages:
        where.append(f"source IN (SELECT source FROM pnit_source_languages WHERE language IN ({', '.join('?' * len(languages))}))")
        params.extend(languages)
    if labels:  # for the viewer (see label_sql)
        sql, label_params = label_sql(labels, viewer)
        where.append(sql)
        params.extend(label_params)
    if rule:  # a search's WHERE expression and params (see search_sql)
        where.append(rule[0])
        params.extend(rule[1])
    if liked_by:
        where.append("id IN (SELECT story FROM pnit_user_likes WHERE username = ?)")
        params.append(liked_by)
    # Entities: by their canonical (Wikidata) id, exactly, in enrich's links (indexed by entity,
    # migration 023); several: any of them, as several words are.
    ids = [e for e in ([entity] if isinstance(entity, str) else entity) if e]
    if ids:
        where.append(f"id IN (SELECT story FROM pnit_story_entities WHERE entity IN ({', '.join('?' * len(ids))}))")
        params.extend(ids)
    if since:
        # Feeds give dates in their own UTC offsets, so the text comparison is loosened by the
        # widest offset and published_since then compares the times.
        where.append("published_at >= ?")
        params.append((since - timedelta(hours=14)).strftime("%Y-%m-%dT%H:%M"))
    return where, params


STORIES_WHERE_MAX = 5000  # stories stories_where counts at most


def stories_where(conn: DB, viewer: str | None, **filters: Any) -> list[SourceStories]:
    """The sources (each with its language: the one its feed declares, else its stories') that
    stories matching filters (query_documents arguments, other than sources and languages) come
    from: {source, language, stories}, most stories first."""
    langs = source_languages(conn)
    counts = Counter(
        (r["source"], langs.get(r["source"]) or r["language"] or "")
        for r in query_documents(conn, limit=STORIES_WHERE_MAX, viewer=viewer, **filters)
    )
    return [{"source": s, "language": lang, "stories": n}
            for (s, lang), n in sorted(counts.items(), key=lambda x: (-x[1], x[0][0].casefold()))]


def published_since(r: Row, since: datetime) -> bool:
    """Whether the story was published at or after since; dates without an offset count as UTC."""
    try:
        published = datetime.fromisoformat(r["published_at"])
    except (TypeError, ValueError):
        return False
    return (published if published.tzinfo else published.replace(tzinfo=timezone.utc)) >= since


_TRACKING_PARAM_RE = re.compile(r"(utm_|at_)", re.IGNORECASE)


def story_key(r: Row) -> str:
    """What makes two stored stories the same story: their article URL without fragment
    or tracking parameters (feeds re-issue ids, e.g. BBC's "#1", "#4", and the same
    article comes from several feeds), else the id."""
    url = r["canonical_url"] or ""
    if not url:
        return r["id"]
    parts = urllib.parse.urlsplit(url)
    query = [(k, v) for k, v in urllib.parse.parse_qsl(parts.query, keep_blank_values=True) if not _TRACKING_PARAM_RE.match(k)]
    return urllib.parse.urlunsplit(("", parts.netloc.lower(), parts.path, urllib.parse.urlencode(query), ""))


def _unique_stories(rows: Iterable[Row], limit: int) -> list[Row]:
    """The first row of each story (see story_key), in order, up to limit."""
    seen: set[str] = set()
    unique: list[Row] = []
    for r in rows:
        key = story_key(r)
        if key not in seen:
            seen.add(key)
            unique.append(r)
            if len(unique) == limit:
                break
    return unique


def record_languages(conn: DB, docs: list[Document]) -> None:
    """Remember the language each source's documents declare."""
    pairs = sorted({(d.source, d.language) for d in docs if d.language})
    if pairs:
        conn.executemany(
            "INSERT INTO pnit_source_languages (source, language) VALUES (?, ?)"
            " ON CONFLICT (source) DO UPDATE SET language = excluded.language",
            pairs,
        )
    conn.commit()


def record_sites(conn: DB, docs: list[Document]) -> None:
    """Remember the website each source's feed links to."""
    pairs = sorted({(d.source, d.site) for d in docs if d.site})
    if pairs:
        conn.executemany(
            "INSERT INTO pnit_source_sites (source, url) VALUES (?, ?) ON CONFLICT (source) DO UPDATE SET url = excluded.url",
            pairs,
        )
    conn.commit()


def record_about(conn: DB, docs: list[Document]) -> None:
    """Remember what each source's feed says about itself: "" for a feed read that says nothing."""
    pairs = sorted({(d.source, d.about) for d in docs})
    if pairs:
        conn.executemany(
            "INSERT INTO pnit_source_about (source, about) VALUES (?, ?) ON CONFLICT (source) DO UPDATE SET about = excluded.about",
            pairs,
        )
    conn.commit()


def source_about(conn: DB) -> dict[str, str]:
    """source -> its feed's description of itself."""
    return {r["source"]: r["about"] for r in conn.execute("SELECT source, about FROM pnit_source_about")}


def tidy_about(source: str, about: str) -> str:
    """A feed's description without the parts (split on " - ") that only repeat its name or each other:
    "BBC News Yorùbá - Àbáwọlé - BBC News Yorùbá" -> "Àbáwọlé"; "" if nothing else is left."""
    parts: list[str] = []
    for part in about.split(" - "):
        if part.strip() and part.strip() != source and part.strip() not in parts:
            parts.append(part.strip())
    return " - ".join(parts)


def short_about(about: str, limit: int = 100) -> str:
    """A description's first sentence, cut to limit characters (with …) if longer."""
    first = re.split(r"(?<=[.!?])\s", about, maxsplit=1)[0]
    return first if len(first) <= limit else first[: limit - 1].rstrip() + "…"


def source_sites(conn: DB) -> dict[str, str]:
    """source -> its website."""
    return {r["source"]: r["url"] for r in conn.execute("SELECT source, url FROM pnit_source_sites")}


def list_languages(conn: DB, viewer: str | None = None) -> list[str]:
    """Languages that sources with stories viewer may see declare, e.g. ["en", "es"]. viewer: see query_documents."""
    visible, params = _visible(viewer)
    rows = conn.execute(
        "SELECT DISTINCT language FROM pnit_source_languages"
        f" WHERE source IN (SELECT source FROM pnit_source_counts{visible}) ORDER BY language",
        params,
    )
    return [r["language"] for r in rows]


def list_labels(conn: DB, viewer: str | None = None) -> list[str]:
    """The labels of stories viewer may see, for people to pick: the classifier's on them, and
    their sources' (the viewer's, see my_source_labels; with no viewer, everyone's). Not STARTER_LABEL, which
    only marks the sources a new user starts on (see starter_sources). viewer: see query_documents."""
    visible, params = _visible(viewer)
    # The classifier's few labels, each kept if one story it's on may be seen: a lookup or two each,
    # not one per labelled story.
    seen = "" if viewer is None else " AND (d.owner = '' OR d.owner = ?)"
    labels = {label for label in (r["label"] for r in conn.execute(
        "SELECT DISTINCT label FROM pnit_story_labels WHERE origin <> 'feed'"))
        if conn.execute("SELECT 1 FROM pnit_story_labels l JOIN pnit_documents d ON d.id = l.story"
                        f" WHERE l.label = ? AND l.origin <> 'feed'{seen} LIMIT 1", (label, *params)).fetchone()}
    of_source = my_source_labels(conn, viewer) if viewer else source_labels(conn)
    for r in conn.execute(f"SELECT DISTINCT source FROM pnit_source_counts{visible}", params):
        labels.update(of_source.get(r["source"], []))
    labels.discard(STARTER_LABEL)
    if viewer and paid_sources(conn, viewer):
        labels.add(PAID_LABEL)
    return sorted(labels)


def paid_sources(conn: DB, username: str) -> list[str]:
    """The paywalled sources this user subscribes to (see PAID_LABEL)."""
    return [r["source"] for r in conn.execute("SELECT source FROM pnit_user_paid WHERE username = ? ORDER BY source", (username,))]


def save_paid_sources(conn: DB, username: str, sources: Sequence[str]) -> None:
    """Replace the user's subscriptions: those of sources that are labeled PAYWALL_LABEL."""
    paywalled = {s for s, labels in source_labels(conn).items() if PAYWALL_LABEL in labels}
    with conn.one_commit():
        conn.execute("DELETE FROM pnit_user_paid WHERE username = ?", (username,))
        conn.executemany("INSERT INTO pnit_user_paid (username, source) VALUES (?, ?)",
                         [(username, s) for s in sorted(set(sources) & paywalled)])


def story_json(r: Row) -> Story:
    return {
        "id": r["id"],
        "title": r["title"] or "(untitled)",
        "url": r["canonical_url"] or "",
        "source": r["source"],
        "published_at": r["published_at"] or "",
        "summary": summarize(r["body"] or ""),
        "image": r["image"],
    }

"""`pnit enrich`: find the entities in stories not enriched yet and link them to Wikidata.

It consumes stories as they are stored, by any fetch on any machine: it reads its queue afresh
every ENRICH_PASS stories, so new stories go first, and when there's nothing to do it waits,
polling the database. It exits when it's done (see enrich). `--build-names` builds the
names table it needs first (see build)."""

from __future__ import annotations

import argparse
import os
import secrets
import signal
import socket
import sys
import time
from typing import Callable

from pnitlib.analysis import store_entities
from pnitlib.articles import translations_to_enrich
from pnitlib.classify import classify_backlog, label_stories
from pnitlib.content import word_count
from pnitlib.db import DB, Row
from pnitlib.enrich import (
    ENRICH_CLAIM_TTL,
    ENRICH_MAX_TEXT,
    Timings,
    _Dots,
    _enrich_queue,
    claim_stories,
    enrich_languages,
    enrich_progress,
    enrich_ranking,
    enrich_text,
    ENRICH_VERSION,
    mark_enriched,
    mark_for_redo,
    mark_stories_for_redo,
    release_claims,
    timing_report,
)
from pnitlib.migrations import connect
from pnitlib.progress import configure_logging, took
from pnitlib.stats import count_words

from entities.gliner_names import BothFinder, gliner_available, truncated
from entities.lemmas import Lemmas
from entities.names import Finder, distinct
from entities.resolve import NAMES_DIR, Names, wiki_of
from entities.translations import enrich_translation, placed as _placed, recent_finder as _finder, resolve

from . import benchmark, build, compare, report

ENRICH_PASS = 500  # stories taken from the queue at a time
# Progress: a dot per this many stories, so a line of dots (_Dots ends one every 50) is one pass, and the
# count after each line, the stories done as the database has them, moves by a pass each line.
STORIES_PER_DOT = ENRICH_PASS // 50
ENRICH_LIMIT = 100_000  # stories a run takes at most: more than the backlog, now that each costs ms, not lookups
POLL = 5.0  # seconds between looks at an empty queue
IDLE = 5.0  # seconds with nothing to do before a run is done


MAX_TEXT = ENRICH_MAX_TEXT  # of a story's body, the characters the NER model reads


def story_text(r: Row) -> str:
    return enrich_text(r["title"], r["body"])


def link_entities(conn: DB, names: Names, entities: list[str], found_in: dict[str, set[str]]) -> int:
    """Store the Wikipedia article of these entities that the names table has: English, else
    a wiki of a language it was found in (found_in, entity -> wikis; else pnit_entity_cache).
    Returns how many it linked."""
    cached: dict[str, set[str]] = {}
    unknown = [e for e in entities if not found_in.get(e)]
    for i in range(0, len(unknown), 500):  # the languages they were found in, 500 entities a query
        chunk = unknown[i:i + 500]
        for r in conn.execute(f"SELECT DISTINCT entity, language FROM pnit_entity_cache WHERE entity IN ({', '.join('?' * len(chunk))})",
                              chunk):
            cached.setdefault(r["entity"], set()).add(wiki_of(r["language"]))
    links = []
    for entity in entities:
        wikis = found_in.get(entity) or cached.get(entity, set())
        article = names.article(entity, ["en", *sorted(wikis)])
        if article:
            links.append((entity, article[1]))
    if links:
        conn.executemany(
            "INSERT INTO pnit_entity_links (entity, url) VALUES (?, ?) ON CONFLICT (entity) DO UPDATE SET url = excluded.url",
            links,
        )
    conn.commit()
    return len(links)


TRANSLATION_PASS = 20  # translations taken at a time, when no stories are waiting


def enrich_translations(conn: DB, names: Names, finder: Finder, limit: int = TRANSLATION_PASS,
                        lemmas: Lemmas | None = None) -> int:
    """Find and resolve the entities in up to limit kept translations not done yet (enrich_translation:
    the translator does its own as it keeps them, where it has the names tables). Returns how many it
    did. Two runs may take the same translation: the second's mentions replace the first's, the same."""
    rows = translations_to_enrich(conn, limit)
    for r in rows:
        enrich_translation(conn, r, names, finder, lemmas)
    return len(rows)


def _rows(conn: DB, sql: str, keys: list[str]) -> list[tuple]:
    """The rows (as tuples) sql finds for keys, given as "IN ({})", 500 keys a query."""
    out: list[tuple] = []
    for i in range(0, len(keys), 500):
        chunk = keys[i:i + 500]
        out += [tuple(r[k] for k in r.keys()) for r in conn.execute(sql.format(", ".join("?" * len(chunk))), chunk)]
    return out


def unlinked_entities(conn: DB) -> list[str]:
    return [r["entity"] for r in conn.execute(
        "SELECT entity FROM pnit_entities WHERE entity NOT IN (SELECT entity FROM pnit_entity_links WHERE url <> '')"
        " ORDER BY entity")]


def _language_queue(conn: DB, n: int, current: str | None, lemmas: Lemmas | None) -> tuple[list[Row], str | None]:
    """by_language: up to n stories of the current language; when it has none left, of the
    language with the most waiting. Returns the batch and the language being done."""
    while True:
        batch = _enrich_queue(conn, n, set(), current) if current is not None else []
        if batch:
            return batch, current
        current = next(iter(enrich_languages(conn)), None)
        if current is None:
            return [], None
        print(f"\nEnriching the {current or 'no-language'} stories.", flush=True)
        if lemmas:
            lemmas.free()  # the last language's lemmatizer, before this one's loads


def _idle(conn: DB, names: Names, finder: Finder, lemmas: Lemmas | None, timings: Timings,
          idle_since: float | None, idle: float, poll: float) -> tuple[float | None, bool]:
    """With no stories waiting: the translations, else a wait of poll seconds. Returns when
    idleness began (None when translations were done) and whether idle seconds have passed."""
    with timings.timed("translations"):
        if enrich_translations(conn, names, finder, lemmas=lemmas):
            return None, False
    with timings.timed("labels"):  # a story translated since: its labels again, from the translation too
        if classify_backlog(conn)[0]:
            return None, False
    with timings.timed("waiting"):
        now = time.monotonic()
        if idle_since is not None and now - idle_since >= idle:
            return idle_since, True
        time.sleep(poll)
    return (now if idle_since is None else idle_since), False


class _Found:
    """What a pass found in its batch: names resolved, story links and where mentions are."""

    def __init__(self) -> None:
        self.answers: list[tuple[str, str, str, str, str]] = []
        self.links: list[tuple[str, str]] = []
        self.placed: list[tuple[str, int, int, str, str]] = []  # (story, start, end, entity, text) of each mention resolved
        self.found_in: dict[str, set[str]] = {}  # entity -> wikis
        self.mentions = 0
        self.resolved = 0


def _resolve_batch(names: Names, lemmas: Lemmas | None, batch: list[Row], found: list) -> _Found:
    out = _Found()
    for r, story_mentions in zip(batch, found):
        language = r["language"] or "en"
        wiki = wiki_of(language)
        at: dict[str, str] = {}
        for name, kind in distinct(story_mentions):
            entity = resolve(names, lemmas, language, name)
            out.mentions += 1
            if entity:
                out.resolved += 1
                out.found_in.setdefault(entity, set()).add(wiki)
                article = names.article(entity, ["en", wiki])
                out.answers.append((language, name, entity, article[0] if article else name, kind))
                at[name] = entity
        out.placed += [(r["id"], *m) for m in _placed(story_mentions, at)]
        out.links += [(r["id"], entity) for entity in sorted(set(at.values()))]
    return out


def _write_pass(conn: DB, timings: Timings, run: str, batch: list[Row], f: _Found) -> None:
    """Store a pass's entities, word counts, story links and mentions, and mark its stories
    enriched, in one commit."""
    # Only lengths not counted yet (or counted differently): an UPDATE of a story can re-index it.
    lengths = [(n, r["id"]) for r in batch if (n := word_count(r["body"])) != r["words"]]
    done = [r["id"] for r in batch]
    with conn.one_commit():  # each write timed apart (db: …), the commit as db: commit
        with timings.timed("db: entities"):
            store_entities(conn, f.answers)
        with timings.timed("db: words"):
            if lengths:
                conn.executemany("UPDATE pnit_documents SET words = ? WHERE id = ?", lengths)
        # Re-enriching finds most links and mentions as they were: only the differences are written.
        with timings.timed("db: story entities"):  # a story enriched again: its entities found afresh, as its mentions
            had = set(_rows(conn, "SELECT story, entity FROM pnit_story_entities WHERE story IN ({})", done))
            gone = sorted(had - set(f.links))
            if gone:
                conn.executemany("DELETE FROM pnit_story_entities WHERE story = ? AND entity = ?", gone)
            new_links = [link for link in f.links if link not in had]
            if new_links:
                conn.executemany("INSERT INTO pnit_story_entities (story, entity) VALUES (?, ?) ON CONFLICT DO NOTHING", new_links)
        with timings.timed("db: mentions"):  # a story enriched again has its mentions found afresh
            before = set(_rows(conn, "SELECT story, start, stop, entity, surface FROM pnit_story_mentions WHERE story IN ({})", done))
            now = set(f.placed)
            gone = sorted({(m[0], m[1]) for m in before - now})  # by key: one replaced at the same start goes too
            if gone:
                conn.executemany("DELETE FROM pnit_story_mentions WHERE story = ? AND start = ?", gone)
            new = sorted(now - before)
            if new:
                conn.executemany("INSERT INTO pnit_story_mentions (story, start, stop, entity, surface) VALUES (?, ?, ?, ?, ?)", new)
        with timings.timed("db: enriched"):
            # At ENRICH_VERSION, also for a story enriched under an older one (else it is queued again and again).
            mark_enriched(conn, done)
            release_claims(conn, run)
        with timings.timed("db: labels"):  # from its text, whatever its source (see pnitlib/classify.py)
            label_stories(conn, batch)
        commit_started = time.monotonic()
    timings.add("db: commit", time.monotonic() - commit_started)


def _link_found(conn: DB, names: Names, found_in: dict[str, set[str]]) -> None:
    """Link the entities found that have no Wikipedia link yet."""
    linked = {r["entity"] for r in conn.execute(
        f"SELECT entity FROM pnit_entity_links WHERE url <> '' AND entity IN ({', '.join('?' * len(found_in))})",
        list(found_in))} if found_in else set()
    link_entities(conn, names, sorted(set(found_in) - linked), found_in)


def _take(conn: DB, run: str, n: int, by_language: bool, current: str | None,
          lemmas: Lemmas | None) -> tuple[list[Row], str | None]:
    """Up to n stories from the queue that this run has claimed, and (by_language) the language
    being done: one language until it has none left, then the one with the most waiting."""
    if by_language:
        batch, current = _language_queue(conn, n, current, lemmas)
    else:
        batch = _enrich_queue(conn, n, set())
    mine = claim_stories(conn, run, [r["id"] for r in batch])
    return [r for r in batch if r["id"] in mine], current  # another run took the others


def backfill(conn: DB, names: Names, timings: Timings, say: Callable[[str], None]) -> tuple[int, int, int, int]:
    """What enrich does for stories and entities from before it did it: Wikipedia links of older entities, word counts
    of older stories, labels of stories enriched before them or translated since. Each can take minutes on a database
    not enriched for a while: say says which is going. Returns (entities linked, words counted, stories labelled,
    of which food)."""
    say("Linking older entities to Wikipedia…")
    with timings.timed("links"):
        backfilled = link_entities(conn, names, unlinked_entities(conn), {})
    # Stories enriched before word counts were stored, or copied in with none: counted here,
    # without another NER pass. Stories still queued are counted when they're enriched.
    say("Counting words of older stories…")
    with timings.timed("words"):
        counted = count_words(conn, enriched=True)
    say("Labelling older stories…")
    with timings.timed("labels"):
        classified, food = classify_backlog(conn, progress=_every(LABELLED_EVERY, "labelled"))
    return backfilled, counted, classified, food


def enrich_pass(conn: DB, names: Names, finder: Finder, lemmas: Lemmas | None, timings: Timings, run: str,
                batch: list[Row]) -> _Found:
    """One pass over a batch this run has claimed: its names found and resolved, written in one commit (which gives
    the claims back), and the new entities linked to Wikipedia. Returns what it found."""
    with timings.timed("names"):
        found = finder.mentions([(story_text(r), r["language"] or "en") for r in batch])
    with timings.timed("resolve"):
        f = _resolve_batch(names, lemmas, batch, found)
    _write_pass(conn, timings, run, batch, f)
    with timings.timed("links"):
        _link_found(conn, names, f.found_in)
    return f


def enrich(conn: DB, names: Names, finder: Finder, run: str, limit: int, poll: float = POLL, idle: float = IDLE,
           lemmas: Lemmas | None = None, by_language: bool = False) -> int:
    """Enrich stories, highest enrich_priority first, until it's done: limit stories processed,
    or nothing to do for idle seconds. It doesn't wait for fetches: a slow one may still be
    storing stories when it's done, which the next run takes. Each pass claims
    up to ENRICH_PASS stories (claim_stories), so several runs can share a database. A story's
    names (finder) are looked up in the names table in its language; it is enriched with the
    items found (none is fine), and its word count (word_count of the raw text) is stored.
    Stories already enriched without one are counted first, without another NER pass. Entities
    without a Wikipedia link get one where the names table has it, at the start for those found before.
    With no stories waiting, it does the translations readers made (enrich_translations)."""
    print(f"enrich: limit={limit} poll={poll} idle={idle} names={','.join(names.languages())}", flush=True)
    started = time.monotonic()
    timings = Timings()
    backfilled, counted, classified, food = backfill(conn, names, timings, lambda line: print(line, flush=True))
    dots = _Dots(lambda: enrich_progress(conn), repeat=False)  # current ENRICH_VERSION, of all; a line only when that count moves
    dots.start()
    stories = mentions = resolved = undotted = 0
    saved = 0  # of stories (those taken), those whose pass was written: an interrupted pass is rolled back
    entities: set[str] = set()
    idle_since = None
    current: str | None = None  # by_language: the language being done
    try:
        while stories < limit:
            with timings.timed("db: queue"):
                batch, current = _take(conn, run, min(ENRICH_PASS, limit - stories), by_language, current, lemmas)
            if not batch:
                idle_since, finished = _idle(conn, names, finder, lemmas, timings, idle_since, idle, poll)
                if finished:
                    break
                continue
            idle_since = None
            stories += len(batch)
            f = enrich_pass(conn, names, finder, lemmas, timings, run, batch)
            mentions += f.mentions
            resolved += f.resolved
            entities |= set(f.found_in)
            saved += len(batch)
            with timings.timed("db: progress"):  # the count, read from the database, moves once per pass
                undotted += len(batch)
                for _ in range(undotted // STORIES_PER_DOT):
                    dots.dot()
                undotted %= STORIES_PER_DOT
    except KeyboardInterrupt:  # what this run took so far, then out (main releases its claims)
        dots.end_line()
        unsaved = stories - saved
        print(f"Interrupted: {saved} stories saved" + (f"; {unsaved} more taken but not saved (back in the queue)" if unsaved else "")
              + f". {took(started)}")
        print(timing_report(timings, time.monotonic() - started))
        raise
    dots.end_line()
    backfilled_note = f"; {backfilled} older entities linked to Wikipedia" if backfilled else ""
    counted_note = f"; {counted} word counts filled in" if counted else ""
    counted_note += f"; {classified} older stories labelled ({food} food)" if classified else ""
    print(f"Enriched {stories} stories: {len(entities)} entities; {resolved} of {mentions} names resolved"
          f"{backfilled_note}{counted_note}. {took(started)}")
    _print_remaining(conn)
    print(timing_report(timings, time.monotonic() - started))
    return 0


LABELLED_EVERY = 10_000  # stories between progress lines while labelling older ones


def _every(n: int, what: str) -> Callable[[int], None]:
    """A progress callback that prints "  <done> <what>" each time done passes another n."""
    shown = 0

    def progress(done: int) -> None:
        nonlocal shown
        if done - shown >= n:
            print(f"  {done} {what}", flush=True)
            shown = done
    return progress


def _print_remaining(conn: DB) -> None:
    done, total = enrich_progress(conn)
    if total - done:
        print(f"{total - done} stories not enriched yet. Run it again to continue.")


def print_ranking(conn: DB) -> None:
    ranking = enrich_ranking(conn)
    print(f"{'priority':>9} {'waiting':>7}  source")
    for r in ranking:
        print(f"{r['priority']:9.3f} {r['waiting']:7d}  {r['source']}")
    print(f"\n{len(ranking)} sources, {sum(r['waiting'] for r in ranking)} stories not enriched yet.")


def corpus_wikis(conn: DB) -> list[str]:
    """English, and the wikis of the languages stories are in."""
    return list(dict.fromkeys(["en", *sorted(wiki_of(r["language"]) for r in conn.execute(
        "SELECT DISTINCT language FROM pnit_documents WHERE language <> ''"))]))


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="pnit enrich", description="Find entities in stories and link them to Wikidata")
    p.add_argument("-n", "--limit", type=int, default=ENRICH_LIMIT, help=f"Max stories this run (default {ENRICH_LIMIT})")
    p.add_argument("--redo", type=int, metavar="STORIES",
                   help="Only put this many of the stories enriched most recently back in the queue, to be enriched"
                        " again by the next run, and exit")
    p.add_argument("--redo-truncated", action="store_true",
                   help="Only put the stories GLiNER read only part of (before its windows were counted in its words)"
                        " back in the queue, to be enriched again by the next run, and exit")
    p.add_argument("--ranking", action="store_true",
                   help="Only print the sources in the order enrich would get to them, and exit")
    p.add_argument("--poll", type=float, default=POLL,
                   help=f"Seconds between looks for new stories when there are none (default {POLL})")
    p.add_argument("--by-language", action="store_true",
                   help="One language at a time, the one with the most waiting first, freeing each one's lemmatizer"
                        " before the next loads: for a machine short of memory (default: newest first, any language)")
    p.add_argument("--idle", type=float, default=IDLE,
                   help=f"Done after this many seconds with nothing to do (default {IDLE})")
    p.add_argument("--benchmark", type=int, nargs="?", const=benchmark.SAMPLE, metavar="STORIES",
                   help=f"Only time each stage of enriching STORIES stories (default {benchmark.SAMPLE}), the same"
                        " ones on any machine, writing nothing, and exit")
    p.add_argument("--compare-ner", type=int, nargs="?", const=compare.PER_LANGUAGE, metavar="STORIES",
                   help=f"Only compare the entities spaCy's NER and GLiNER's find in STORIES stories of each language"
                        f" (default {compare.PER_LANGUAGE}), writing nothing to the database, and exit; needs gliner"
                        " (uv run --with gliner --with sentencepiece --with protobuf)")
    p.add_argument("--compare-ner-out", metavar="PATH",
                   help="With --compare-ner: where the HTML report goes (default enricher/reports/compare-ner-<date>.html)")
    p.add_argument("--names-report", action="store_true",
                   help="Only print each language's dumps, names, entities and build status, and exit (safe during a build)")
    p.add_argument("--sort", choices=sorted(report.SORTS), default="status",
                   help="With --names-report: the column to sort by: numbers largest first, lang alphabetically,"
                        " status least complete first (default status)")
    p.add_argument("-v", "--verbose", action="store_true",
                   help="With --names-report: also how long each stage (download, parse, fill, merge) took")
    p.add_argument("--build-names", action="store_true",
                   help="Build the names table from Wikipedia's dumps (see --languages), and exit")
    p.add_argument("--languages", help="With --build-names: these wikis, comma-separated (default: English and the stories' languages)")
    p.add_argument("--dumps-dir", default=build.DUMPS_DIR,
                   help=f"With --build-names: where dumps are downloaded and kept (default {build.DUMPS_DIR}; PNIT_DUMPS_DIR)")
    p.add_argument("--downloads", type=int, default=build.DOWNLOADS,
                   help=f"With --build-names: dumps downloaded at once (default {build.DOWNLOADS})")
    p.add_argument("--jobs", type=int, default=os.cpu_count(),
                   help=f"With --build-names: dumps parsed at once, each in a process (default {os.cpu_count()}, the CPUs)")
    p.add_argument("--rebuild", action="store_true",
                   help="With --build-names: rebuild languages already built from the same dumps (default: skip them)")
    p.add_argument("--delete-dumps", action="store_true",
                   help="With --build-names: delete each wiki's dumps once its names are built (default: keep them for rebuilds)")
    p.add_argument("--names-dir", default=NAMES_DIR,
                   help=f"The names tables, a SQLite file per language (default {NAMES_DIR}; PNIT_NAMES_DIR)")
    p.add_argument("--import-names-db", metavar="PATH",
                   help="One-off: split a names.db from before per-language files into --names-dir, and exit")
    return p


def _terminated(_signum: int, _frame: object) -> None:
    for s in (signal.SIGTERM, signal.SIGHUP):  # once: another (uv passes them on too) mustn't cut the release short
        signal.signal(s, signal.SIG_IGN)
    raise KeyboardInterrupt  # so `kill` (or a hangup) releases claims like Ctrl-C does


def _build_names(conn: DB, args: argparse.Namespace) -> int:
    wikis = [w.strip() for w in args.languages.split(",") if w.strip()] if args.languages else corpus_wikis(conn)
    if args.downloads < 1 or args.jobs < 1:
        print("--downloads and --jobs must be at least 1.", file=sys.stderr)
        return 2
    return build.build(args.names_dir, wikis, args.dumps_dir, args.downloads, args.jobs, not args.delete_dumps,
                       rebuild=args.rebuild)


def _benchmark(conn: DB, args: argparse.Namespace) -> int:
    if args.benchmark < 1:
        print("--benchmark needs at least 1 story.", file=sys.stderr)
        return 2
    try:
        names = Names(args.names_dir)
    except FileNotFoundError:
        print(f"No names in {args.names_dir}: build them first with `pnit enrich --build-names`.", file=sys.stderr)
        return 1
    try:
        return benchmark.benchmark(conn, names, _finder, args.benchmark, story_text, _resolve_batch)
    finally:
        names.close()


def _compare_ner(conn: DB, args: argparse.Namespace) -> int:
    if args.compare_ner < 1:
        print("--compare-ner needs at least 1 story per language.", file=sys.stderr)
        return 2
    try:
        names = Names(args.names_dir)
    except FileNotFoundError:
        print(f"No names in {args.names_dir}: build them first with `pnit enrich --build-names`.", file=sys.stderr)
        return 1
    try:
        return compare.compare(conn, names, _finder, args.compare_ner, story_text, resolve, args.compare_ner_out)
    finally:
        names.close()


def _enrich_finder(conn: DB) -> Finder | BothFinder | None:
    """The names enrich finds: spaCy's NER and GLiNER's together (ENRICH_VERSION 4), or with PNIT_NER=spacy, spaCy's
    alone. None (and why, printed) when GLiNER can't run here: enriching with spaCy alone would mark stories done at
    this version with GLiNER's entities missing."""
    print("Reading recent stories for each language's common words…", flush=True)
    spacy = _finder(conn)
    if os.environ.get("PNIT_NER", "") == "spacy":
        print("PNIT_NER=spacy: spaCy's NER alone (these stories get none of GLiNER's entities).", flush=True)
        return spacy
    why = gliner_available()
    if why:
        print(f"enrich finds names with spaCy and GLiNER, which needs a GPU: here {why}. `./pnit enrich` adds the"
              " gliner extra where nvidia-smi works; PNIT_NER=spacy enriches with spaCy alone.", file=sys.stderr)
        return None
    from entities.gliner_names import GlinerFinder

    print("Finding names with spaCy and GLiNER (on the GPU).", flush=True)
    return BothFinder(spacy, GlinerFinder(spacy.common))


def _enrich(conn: DB, args: argparse.Namespace, run: str) -> int:
    if args.limit < 0 or args.poll < 0 or args.idle < 0:
        print("--limit, --poll and --idle can't be negative.", file=sys.stderr)
        return 2
    try:
        names = Names(args.names_dir)
    except FileNotFoundError:
        print(f"No names in {args.names_dir}: build them first with `pnit enrich --build-names`.", file=sys.stderr)
        return 1
    try:
        finder = _enrich_finder(conn)
        if finder is None:
            return 1
        return enrich(conn, names, finder, run, args.limit, args.poll, args.idle,
                      Lemmas(one_at_a_time=args.by_language), by_language=args.by_language)
    finally:
        names.close()


TRUNCATED_PAGE = 2000  # stories read at a time by --redo-truncated


def truncated_stories(conn: DB) -> list[str]:
    """The stories at ENRICH_VERSION whose text GLiNER cut short when its windows were counted in characters (see
    entities.gliner_names.truncated), read a page at a time."""
    found: list[str] = []
    after = ""
    while True:
        rows = conn.execute(
            "SELECT d.id, d.title, d.body FROM pnit_documents d JOIN pnit_enriched e ON e.story = d.id"
            " WHERE e.version = ? AND d.id > ? ORDER BY d.id LIMIT ?", (ENRICH_VERSION, after, TRUNCATED_PAGE)).fetchall()
        if not rows:
            return found
        found += [r["id"] for r in rows if truncated(story_text(r))]
        after = rows[-1]["id"]


def _command(conn: DB, args: argparse.Namespace, run: str) -> int:
    if args.redo_truncated:
        stories = truncated_stories(conn)
        print(f"{mark_stories_for_redo(conn, stories)} stories GLiNER read only part of back in the queue,"
              " to be enriched again.")
        return 0
    if args.redo is not None:
        if args.redo < 1:
            print("--redo needs at least 1 story.", file=sys.stderr)
            return 2
        print(f"{mark_for_redo(conn, args.redo)} stories back in the queue, to be enriched again.")
        return 0
    if args.ranking:
        print_ranking(conn)
        return 0
    if args.benchmark is not None:
        return _benchmark(conn, args)
    if args.compare_ner is not None:
        return _compare_ner(conn, args)
    if args.names_report:
        report.print_report(args.names_dir, args.dumps_dir, corpus_wikis(conn), args.sort, args.verbose)
        return 0
    if args.import_names_db:
        return build.import_names_db(args.import_names_db, args.names_dir)
    if args.build_names:
        return _build_names(conn, args)
    return _enrich(conn, args, run)


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    configure_logging("enrich")
    signal.signal(signal.SIGTERM, _terminated)
    signal.signal(signal.SIGHUP, _terminated)  # what WSL sends when wsl.exe goes (a Windows task ended)
    conn = connect(fetch=True)
    run = f"{socket.gethostname()}:{os.getpid()}:{secrets.token_hex(4)}"
    try:
        return _command(conn, args, run)
    except KeyboardInterrupt:
        print("\nInterrupted: releasing this run's stories…", file=sys.stderr)
        return 130
    finally:
        _clean_up(conn, run)


def _clean_up(conn: DB, run: str) -> None:
    """Release the run's claims and close, whatever state an interrupt left the connection in (a
    write cut off leaves Postgres's transaction aborted, so roll it back first); a second Ctrl-C
    meanwhile is ignored, and a failure here is reported, not raised (claims expire anyway)."""
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    try:
        conn.rollback()
        release_claims(conn, run)
    except Exception as e:  # noqa: BLE001 - the database may be gone; the claims expire (ENRICH_CLAIM_TTL)
        print(f"Couldn't release this run's stories ({e}); they're free again in {ENRICH_CLAIM_TTL // 60} minutes.",
              file=sys.stderr)
    finally:
        try:
            conn.close()
        except Exception:  # noqa: BLE001, S110 - closing a broken connection
            pass


if __name__ == "__main__":
    sys.exit(main())

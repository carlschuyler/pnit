"""``pnit sync``."""

from __future__ import annotations

import argparse
import contextlib
import logging
import os
import sqlite3
import sys
import time
import urllib.parse
from collections import defaultdict
from collections.abc import Callable, Sequence
from datetime import datetime, timezone

from pnitlib.analysis import ENTITY_KIND_RANK
from pnitlib.db import DB, is_database_url
from pnitlib.fetching import disabled_feeds, set_feed_disabled
from pnitlib.migrations import _table_columns, connect, describe_database, fill_images
from pnitlib.moods import refresh_source_counts
from pnitlib.progress import took
from pnitlib.stage import Reporter, clear_stage, record_stage, set_stage

log = logging.getLogger("pnit")

DOCUMENT_COLUMNS = (
    "id, source, source_type, title, body, author, published_at,"
    " canonical_url, tags, language, raw_payload, fetched_at"
)


COPY_BATCH = 1000  # rows per read, insert and commit in sync; progress reports after each


class Source:
    """A pnit database to sync from, only ever read: a SQLite file (opened read-only) or a
    postgresql:// URL (not set up or migrated, unlike connect)."""

    def __init__(self, where: str) -> None:
        self.where = where
        self.postgres = is_database_url(where)
        if self.postgres:
            import psycopg  # optional dependency: the `postgres` extra

            self.conn = psycopg.connect(where)
            self.target = f"Postgres {self.conn.info.dbname} on {self.conn.info.host}"
        else:
            if not os.path.isfile(where):
                raise FileNotFoundError(where)
            self.conn = sqlite3.connect(f"file:{urllib.parse.quote(os.path.abspath(where))}?mode=ro", uri=True)
            self.target = f"SQLite {os.path.abspath(where)}"

    def tables(self) -> set[str]:
        if self.postgres:
            sql = "SELECT table_name FROM information_schema.tables WHERE table_schema = current_schema()"
        else:
            sql = "SELECT name FROM sqlite_master WHERE type = 'table'"
        return {r[0] for r in self.conn.execute(sql).fetchall()}

    def columns(self, table: str) -> set[str]:
        if self.postgres:
            rows = self.conn.execute(
                "SELECT column_name FROM information_schema.columns WHERE table_schema = current_schema() AND table_name = %s",
                (table,),
            ).fetchall()
            return {r[0] for r in rows}
        return {r[1] for r in self.conn.execute(f"PRAGMA table_info({table})")}

    def _exec(self, sql: str, params: Sequence[object] = ()):
        if params:
            return self.conn.execute(sql, params)
        return self.conn.execute(sql)

    def rows(self, sql: str, params: Sequence[object] = ()) -> list[tuple]:
        cur = self._exec(sql, params)
        try:
            return [tuple(r) for r in cur.fetchall()]
        finally:
            cur.close()

    def count(self, sql: str, params: Sequence[object] = ()) -> int:
        cur = self._exec(sql, params)
        try:
            return int(cur.fetchone()[0])
        finally:
            cur.close()

    def batches(self, sql: str, params: Sequence[object] = ()):
        """Yield up to COPY_BATCH rows at a time. Postgres uses a server-side cursor, so a large
        table is fetched batch by batch instead of all at once; the caller inserts and reports
        progress between batches. One cursor at a time, closed before the next query."""
        if self.postgres:
            self._copy_n = getattr(self, "_copy_n", 0) + 1
            cur = self.conn.cursor(name=f"pnit_copy_{self._copy_n}")
            try:
                if params:
                    cur.execute(sql, params)
                else:
                    cur.execute(sql)
                while True:
                    chunk = cur.fetchmany(COPY_BATCH)
                    if not chunk:
                        break
                    yield [tuple(r) for r in chunk]
            finally:
                cur.close()
        else:
            cur = self._exec(sql, params)
            try:
                while True:
                    chunk = cur.fetchmany(COPY_BATCH)
                    if not chunk:
                        break
                    yield [tuple(r) for r in chunk]
            finally:
                cur.close()

    def close(self) -> None:
        self.conn.close()


@contextlib.contextmanager
def _source(src: str | Source):
    """src as a Source, opened (and closed after) if given as a path or URL."""
    if isinstance(src, Source):
        yield src
        return
    opened = Source(src)
    try:
        yield opened
    finally:
        opened.close()


def _have_keys(conn: DB, table: str, key: Sequence[str]) -> set[tuple]:
    """Primary keys already in conn's table. One query; sync then sends only rows it lacks."""
    return {tuple(r[c] for c in key) for r in conn.execute(f"SELECT {', '.join(key)} FROM {table}")}


def _insert_batches(
    conn: DB, table: str, sql: str, rows: list[tuple], progress: Callable[[str, int, int], None] | None,
) -> None:
    """Insert rows COPY_BATCH at a time, committing after each. progress, when set, is
    progress(table, done, total) with total = len(rows) — the rows passed in, not a source count.
    Sync itself reports progress over the source scan (see _copy_stream) and passes None."""
    if progress:
        progress(table, 0, len(rows))
    for i in range(0, len(rows), COPY_BATCH):
        conn.executemany(sql, rows[i:i + COPY_BATCH])
        conn.commit()
        if progress:
            progress(table, min(i + COPY_BATCH, len(rows)), len(rows))


FETCH_IN = 500  # values per IN (…) when fetching missing rows; under SQLite's older bound of 999 variables


def _copy_stream(
    source: Source, conn: DB, table: str, queries: Sequence[tuple[str, str, str, Sequence[object]]],
    insert_sql: str, cols: Sequence[str], key: Sequence[str],
    progress: Callable[[str, int, int], None] | None, total: int,
    take: Callable[[tuple], bool] | None = None,
) -> tuple[int, int]:
    """Copy the rows whose key conn lacks. Each query is (select list, source table, where, params).

    Only the source's keys are streamed (COPY_BATCH at a time), so rows the target has are never
    read; the missing rows are then fetched by their first key column, FETCH_IN values at a time.
    total is COUNT(*) of those queries: progress(table, keys scanned, total), once up front and
    after each batch, then progress(f"{table} new", rows fetched, missing) when any are missing.
    Returns (keys kept, rows added). kept counts keys take accepts (every one, when take is None)
    — documents uses take to drop ids the newer table already supplied.
    """
    if progress:
        progress(table, 0, total)
    if total == 0:
        return 0, 0
    before = conn.execute(f"SELECT COUNT(*) AS n FROM {table}").fetchone()["n"]
    have = _have_keys(conn, table, key)

    def scanned(n: int) -> None:
        if progress:
            progress(table, n, total)

    kept, wanted = _missing_keys(source, queries, ", ".join(key), have, take, scanned)
    _fetch_missing(source, conn, table, wanted, insert_sql, [list(cols).index(c) for c in key], key[0], progress)
    return kept, conn.execute(f"SELECT COUNT(*) AS n FROM {table}").fetchone()["n"] - before


_Query = tuple[str, str, str, Sequence[object]]  # (select list, source table, where, params)


def _missing_keys(
    source: Source, queries: Sequence[_Query], key_sql: str, have: set[tuple],
    take: Callable[[tuple], bool] | None, scanned: Callable[[int], None],
) -> tuple[int, list[tuple[_Query, set[tuple]]]]:
    """Stream each query's keys; returns (keys take accepts, per query the keys have lacks).
    have gains them, so a key two queries share is fetched once. scanned(keys so far) after each batch."""
    n, kept = 0, 0
    wanted: list[tuple[_Query, set[tuple]]] = []
    for query in queries:
        _select, src_table, where, params = query
        missing: set[tuple] = set()
        for chunk in source.batches(f"SELECT {key_sql} FROM {src_table}{where}", params):
            n += len(chunk)
            accepted = [k for k in chunk if take is None or take(k)]
            kept += len(accepted)
            new = {k for k in accepted if k not in have}
            missing |= new
            have |= new
            scanned(n)
        if missing:
            wanted.append((query, missing))
    return kept, wanted


def _fetch_missing(
    source: Source, conn: DB, table: str, wanted: list[tuple[_Query, set[tuple]]], insert_sql: str,
    at: list[int], first_key: str, progress: Callable[[str, int, int], None] | None,
) -> None:
    """Fetch the wanted rows by their first key column, FETCH_IN values at a time, and insert
    them. at: the key columns' positions in a row."""
    count = sum(len(m) for _q, m in wanted)
    done = 0
    if progress and count:
        progress(f"{table} new", 0, count)
    mark = _mark(source)
    for (select, src_table, where, params), missing in wanted:
        firsts = sorted({k[0] for k in missing})
        joiner = " AND" if where else " WHERE"
        for i in range(0, len(firsts), FETCH_IN):
            part = firsts[i:i + FETCH_IN]
            sql = f"SELECT {select} FROM {src_table}{where}{joiner} {first_key} IN ({', '.join(mark for _ in part)})"
            rows = [r for r in source.rows(sql, (*params, *part)) if tuple(r[j] for j in at) in missing]
            if rows:
                _insert_batches(conn, table, insert_sql, rows, None)
                done += len(rows)
                if progress:
                    progress(f"{table} new", done, count)
    if progress and done < count:  # rows gone from the source since their keys were read
        progress(f"{table} new", count, count)


def copy_documents(
    src: str | Source, conn: DB, progress: Callable[[str, int, int], None] | None = None,
) -> tuple[int, int]:
    """Copy stories from another pnit database (a SQLite path, a URL or a Source; only read)
    into conn, skipping ids already there. Reads pnit_documents and/or the older unprefixed
    documents table. Returns (rows read, rows added): distinct ids, and how many were new.
    progress: see _copy_stream. The percent is of rows scanned (both tables, when an old
    documents table is still there); rows read counts each id once.
    words comes along when the source has the column; an older database leaves -1 for count_words.
    So does image; an older database's stories get theirs from their raw payload."""
    with _source(src) as source:
        present = source.tables()
        log.info("  Reading stories from the source…")
        _name_table(progress, "pnit_documents")
        # pnit_documents first: it wins over the older documents table for the same id.
        # owner: databases from before it have only public stories.
        queries: list[tuple[str, str, str, Sequence[object]]] = []
        total = 0
        for t in ("pnit_documents", "documents"):
            if t not in present:
                continue
            cols = source.columns(t)
            words = "words" if "words" in cols else "-1"
            owner = "owner" if "owner" in cols else "''"
            image = "image" if "image" in cols else "''"
            queries.append((f"{DOCUMENT_COLUMNS}, {words}, {owner}, {image}", t, "", ()))
            total += source.count(f"SELECT COUNT(*) FROM {t}")
        seen: set[str] = set()

        def take(row: tuple) -> bool:
            if row[0] in seen:
                return False
            seen.add(row[0])
            return True

        fields = len(DOCUMENT_COLUMNS.split(",")) + 3  # words, owner, image
        doc_cols = [c.strip() for c in DOCUMENT_COLUMNS.split(",")] + ["words", "owner", "image"]
        counts = _copy_stream(
            source, conn, "pnit_documents", queries,
            f"INSERT INTO pnit_documents ({DOCUMENT_COLUMNS}, words, owner, image) VALUES ({', '.join('?' * fields)}) ON CONFLICT (id) DO NOTHING",
            doc_cols, ("id",), progress, total, take,
        )
        # Stories from a database before the image column get theirs as migration 032 gives them.
        if any("image" not in source.columns(t) for t in ("pnit_documents", "documents") if t in present):
            fill_images(conn, "image = '' AND raw_payload <> ''")
            conn.commit()
        return counts


# Tables sync carries over besides the stories (pnit_documents): a full sync, adding
# only rows the target lacks (by primary key); nothing there is changed or deleted,
# except an empty pnit_entities.kind, filled from the source when it has one.
# Each table's primary key, among its copied columns: rows the target has are not sent.
COPY_KEYS: dict[str, tuple[str, ...]] = {
    "pnit_enriched": ("story",),
    "pnit_entities": ("entity",),
    "pnit_entity_cache": ("language", "surface"),
    "pnit_entity_links": ("entity",),
    "pnit_story_entities": ("story", "entity"),
    "pnit_story_mentions": ("story", "start"),
    "pnit_source_languages": ("source",),
    "pnit_source_sites": ("source",),
    "pnit_source_about": ("source",),
    "pnit_story_labels": ("story", "label", "origin"),
    "pnit_translations": ("story", "language"),
    "pnit_translation_mentions": ("story", "language", "part", "start"),
    "pnit_long_words": ("story", "part", "start"),
}
COPY_TABLES: dict[str, tuple[str, ...]] = {
    "pnit_enriched": ("story", "enriched_at", "version"),
    "pnit_entities": ("entity", "label", "kind"),
    "pnit_entity_cache": ("language", "surface", "entity"),
    "pnit_entity_links": ("entity", "url"),
    "pnit_story_entities": ("story", "entity"),
    "pnit_story_mentions": ("story", "start", "stop", "entity", "surface"),
    "pnit_source_languages": ("source", "language"),
    "pnit_source_sites": ("source", "url"),
    "pnit_source_about": ("source", "about"),
    "pnit_story_labels": ("story", "label", "origin"),
    "pnit_translations": ("story", "language", "title", "body", "translated_at", "requested_at", "method", "enriched_at"),
    "pnit_translation_mentions": ("story", "language", "part", "start", "stop", "entity", "surface"),
    "pnit_long_words": ("story", "part", "start", "chars", "word"),
}
# Of pnit_story_labels, only the classifier's: a source's labels are each database's own (see COPY_SKIPPED).
COPY_WHERE = {"pnit_story_labels": " WHERE origin <> 'feed'"}
# Each database's users' own data: they change it there (copied, a change taken back would come back).
USER_TABLES = ("pnit_user_languages", "pnit_user_sources", "pnit_user_features", "pnit_user_paid", "pnit_user_likes",
               "pnit_user_feeds", "pnit_user_connectors", "pnit_personas", "pnit_persona_languages", "pnit_persona_sources",
               "pnit_persona_features", "pnit_rules", "pnit_rule_literals", "pnit_rule_features")
# Tables sync leaves alone, and why.
COPY_SKIPPED = {
    "pnit_users": "accounts and passwords stay per database; user data is matched by user name",
    "pnit_tokens": "sign-up links belong to the database that sent them",
    "pnit_sessions": "sign-ins belong to the database they were made in",
    "pnit_fetches": "the target's own fetch history; copying it would trip its fetch cooldowns",
    "pnit_fetch_lock": "runtime state of a running fetch",
    "pnit_translation_queue": "each database's own requests for its translator",
    "pnit_fetch_requests": "each database's own requests for the fetcher",
    "pnit_sync_marks": "each database's own record of when it was last copied into, and from where",
    "pnit_pipeline_stage": "runtime state of the pipeline that writes it (enriching, copying)",
    "pnit_pipeline_timings": "the timings of the latest run of the pipeline that writes it",
    "pnit_stage_times": "the timings of the pipeline that writes it",
    "pnit_fetch_progress": "runtime state of the latest fetch",
    "pnit_feed_sizes": "each database's own fetch statistics",
    "pnit_feed_status": "each database's own fetch results and errors (its disabled flags are copied, see copy_tables)",
    "pnit_enrich_claims": "runtime state of running enrich runs",
    "pnit_starters_given": "each database gives its users its own starter sources (see give_new_starters)",
    "pnit_public_moods": "each database's own: admins change them on its Admin page (copied, a deleted one would come back)",
    "pnit_source_labels": "each database's own: admins change them on its Sources page (copied, a label taken away would come back)",
    "pnit_source_counts": "each database counts its own stories (see refresh_source_counts)",
    **{t: "each database's users' own: they change it there" for t in USER_TABLES},
}


def _mark(source: Source) -> str:
    return "%s" if source.postgres else "?"


def _name_table(progress: Callable[[str, int, int], None] | None, table: str) -> None:
    """Print the table name before COUNT(*). total -1: the row count isn't known yet, so no percent."""
    if progress:
        progress(table, 0, -1)


def _fill_empty_entity_kinds(
    source: Source, conn: DB, progress: Callable[[str, int, int], None] | None = None,
) -> tuple[int, int]:
    """Fill pnit_entities.kind where the target's is empty and the source has PER/LOC/ORG/MISC.

    Inserts skip a row the target already has, so entities copied before kind was stored stay
    blank. A kind the target already has is left as it is; labels are not changed. The source's
    cache and mention rows do not store a kind. Returns (source rows read that had a kind among
    the target's blank entities, rows filled)."""
    if "kind" not in source.columns("pnit_entities") or "kind" not in _table_columns(conn, "pnit_entities"):
        return (0, 0)
    blank = [r["entity"] for r in conn.execute("SELECT entity FROM pnit_entities WHERE kind = ''")]
    if not blank:
        return (0, 0)
    mark = _mark(source)
    show = progress if len(blank) > COPY_BATCH else None
    if show:
        show("entity kinds", 0, len(blank))
    read = filled = 0
    step = 500  # under SQLite's older bound of 999 variables per statement
    for i in range(0, len(blank), step):
        chunk = blank[i:i + step]
        marks = ", ".join(mark for _ in chunk)
        rows = source.rows(
            f"SELECT entity, kind FROM pnit_entities WHERE entity IN ({marks}) AND kind <> ''", chunk,
        )
        read += len(rows)
        updates = [(kind, entity) for entity, kind in rows if kind in ENTITY_KIND_RANK]
        if updates:
            conn.executemany("UPDATE pnit_entities SET kind = ? WHERE entity = ? AND kind = ''", updates)
            conn.commit()
            filled += len(updates)
        if show:
            show("entity kinds", min(i + step, len(blank)), len(blank))
    return (read, filled)


def _present(source: Source, table: str, cols: tuple[str, ...]) -> tuple[str, ...]:
    """Of a table's copied columns, those the source has: one from before a column was added (e.g.
    pnit_translations.method, migration 027) leaves the target's default there."""
    have = set(source.columns(table))
    return tuple(c for c in cols if c in have)


def copy_tables(
    src: str | Source, conn: DB, progress: Callable[[str, int, int], None] | None = None,
    tables: Sequence[str] | None = None,
) -> dict[str, tuple[int, int]]:
    """Copy COPY_TABLES (or those of tables) from another pnit database (only read) into conn, adding only
    rows whose key conn lacks (of a table in COPY_WHERE, only those it lets in). Tables the file
    doesn't have are skipped. Returns table -> (rows read, rows added). An empty
    pnit_entities.kind is filled from the source when it has one; when any were filled the
    result also has "entity kinds": (rows read that had a kind, rows filled). progress: see _copy_stream."""
    with _source(src) as source:
        present = source.tables()
        log.info("  Reading the other tables from the source…")
        off = []
        if "pnit_feed_status" in present and "disabled" in source.columns("pnit_feed_status"):
            off = [r[0] for r in source.rows("SELECT feed FROM pnit_feed_status WHERE disabled = 1")]
        counts = {}
        for table, cols in COPY_TABLES.items():
            if tables is not None and table not in tables:
                continue
            if table not in present:
                continue
            cols = _present(source, table, cols)
            col_sql = ", ".join(cols)
            _name_table(progress, table)
            where = COPY_WHERE.get(table, "")
            counts[table] = _copy_stream(
                source, conn, table, [(col_sql, table, where, ())],
                f"INSERT INTO {table} ({col_sql}) VALUES ({', '.join('?' * len(cols))}) ON CONFLICT DO NOTHING",
                cols, COPY_KEYS[table], progress, source.count(f"SELECT COUNT(*) FROM {table}{where}"),
            )
            if table == "pnit_entities":
                read, filled = _fill_empty_entity_kinds(source, conn, progress)
                if filled:
                    counts["entity kinds"] = (read, filled)
        if off:
            counts["disabled feeds"] = _disable_feeds(conn, off)
        return counts


# --------------------------------------------------------------------------- copying only what changed
#
# An hourly copy reads only the stories changed since the last one (the source's timestamps: fetched, enriched,
# labelled, translated), and for those: the story, its enrichment record, its entities and mentions, its labels and
# translations, and the entities they name. Every key of every table needn't cross the network (a full copy, above,
# reads them all: minutes).
#
# A story's entities and mentions are the source's: the target's for a changed story are made the same (the ones
# gone deleted, the new added), so a story enriched again doesn't keep its old ones. Only the source's enricher
# writes them, so nothing of the target's own is lost. Translations, their mentions and labels are only added: the
# target's translator writes those too. Rows already the same are left alone, so a copy rewrites nothing needlessly
# (a Postgres row rewritten is a dead row till it's vacuumed).

SYNC_OVERLAP = 300  # seconds a copy reaches back before the last one started: rows written as it started, in
# transactions begun before (an enrich pass, a feed of a fetch: seconds); not more, as a story enriched again inside
# it is copied twice
PER_STORY_REPLACED = ("pnit_story_entities", "pnit_story_mentions")  # the target's made the same as the source's
PER_STORY_ADDED = ("pnit_story_labels", "pnit_translations", "pnit_translation_mentions")  # only added to
ENTITY_TABLES = ("pnit_entities", "pnit_entity_links", "pnit_entity_cache")  # those the changed stories name
WHOLE_TABLES = ("pnit_source_languages", "pnit_source_sites", "pnit_source_about")  # small: compared whole
STORY_BATCH = 200  # changed stories copied at a time, each batch in one transaction
# A story's text and payload are written once (a story stored already is left alone) or emptied, never rewritten, so
# a copy compares their lengths: the target's rows read back are small, not the whole text from across the network.
BY_LENGTH = {"pnit_documents": ("body", "raw_payload")}


class StepTimes:
    """Seconds spent in each step of a copy, and how often each ran: where an incremental copy's time goes."""

    def __init__(self) -> None:
        self.seconds: dict[str, float] = defaultdict(float)
        self.calls: dict[str, int] = defaultdict(int)

    @contextlib.contextmanager
    def __call__(self, step: str):
        began = time.monotonic()
        try:
            yield
        finally:
            self.add(step, time.monotonic() - began)

    def add(self, step: str, seconds: float) -> None:
        self.seconds[step] += seconds
        self.calls[step] += 1

    def total(self) -> float:
        return sum(self.seconds.values())

    def lines(self) -> list[str]:
        """One line per step, the slowest first: seconds, share of the steps' total, calls."""
        total = self.total() or 1.0
        return [f"  {secs:8.2f}s {secs * 100 / total:5.1f}% {self.calls[step]:6d}x  {step}"
                for step, secs in sorted(self.seconds.items(), key=lambda kv: -kv[1])]


def last_synced(conn: DB, source_name: str) -> int | None:
    """When the last copy from source_name into conn started (epoch seconds), or None: none yet."""
    r = conn.execute("SELECT started_at FROM pnit_sync_marks WHERE source = ?", (source_name,)).fetchone()
    return r["started_at"] if r else None


def mark_synced(conn: DB, source_name: str, started_at: int) -> None:
    conn.execute("INSERT INTO pnit_sync_marks (source, started_at) VALUES (?, ?)"
                 " ON CONFLICT (source) DO UPDATE SET started_at = excluded.started_at", (source_name, started_at))
    conn.commit()


def changed_stories(source: Source, since: int) -> list[str]:
    """The stories the source fetched, enriched, labelled or translated (or enriched a translation of) at or after
    since (epoch seconds), sorted."""
    mark = _mark(source)
    fetched = datetime.fromtimestamp(since, timezone.utc).isoformat()  # fetched_at is ISO text, in UTC
    ids = {r[0] for r in source.rows(f"SELECT id FROM pnit_documents WHERE fetched_at >= {mark}", (fetched,))}
    ids |= {r[0] for r in source.rows(f"SELECT story FROM pnit_enriched WHERE enriched_at >= {mark} OR classified_at >= {mark}",
                                      (since, since))}
    if "pnit_translations" in source.tables():
        ids |= {r[0] for r in source.rows(f"SELECT story FROM pnit_translations WHERE translated_at >= {mark} OR enriched_at >= {mark}",
                                          (since, since))}
    return sorted(ids)


def _in(source: Source, column: str, values: Sequence[object]) -> str:
    return f"{column} IN ({', '.join(_mark(source) for _ in values)})"


def _target_in(column: str, values: Sequence[object]) -> str:
    return f"{column} IN ({', '.join('?' * len(values))})"


def _fingerprint(row: Sequence[object], cols: Sequence[str], by_length: Sequence[str]) -> tuple:
    """row, with the columns in by_length as their lengths (None stays None): as _upsert_changed reads the target's."""
    return tuple(v if c not in by_length or v is None else len(v) for c, v in zip(cols, row))


def _upsert_changed(source: Source, conn: DB, table: str, cols: Sequence[str], key: str, ids: Sequence[str],
                    times: StepTimes) -> int:
    """The source's rows of table for ids (keyed by key), into conn: new ones added, those that differ updated, the
    same left alone (its BY_LENGTH columns compared by length). Returns how many were added or updated."""
    with times(f"{table}: read source"):
        rows = source.rows(f"SELECT {', '.join(cols)} FROM {table} WHERE {_in(source, key, ids)}", ids)
    if not rows:
        return 0
    by_length = BY_LENGTH.get(table, ())
    read = ", ".join(f"LENGTH({c}) AS {c}" if c in by_length else c for c in cols)
    with times(f"{table}: read target"):
        found = conn.execute(f"SELECT {read} FROM {table} WHERE {_target_in(key, ids)}", list(ids)).fetchall()
    with times(f"{table}: compare"):
        have = {tuple(r[c] for c in cols) for r in found}
        changed = [r for r in rows if _fingerprint(r, cols, by_length) not in have]
    if changed:
        others = [c for c in cols if c != key]
        with times(f"{table}: write"):
            conn.executemany(f"INSERT INTO {table} ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))})"
                             f" ON CONFLICT ({key}) DO UPDATE SET {', '.join(f'{c} = excluded.{c}' for c in others)}",
                             changed)
    return len(changed)


def _replace_changed(source: Source, conn: DB, table: str, cols: Sequence[str], key: Sequence[str],
                     stories: Sequence[str], times: StepTimes) -> tuple[int, int]:
    """Make the target's rows of table for these stories the source's: those gone deleted (by key), the new added.
    Returns (deleted, added)."""
    with times(f"{table}: read source"):
        src = set(source.rows(f"SELECT {', '.join(cols)} FROM {table} WHERE {_in(source, 'story', stories)}", stories))
    with times(f"{table}: read target"):
        found = conn.execute(f"SELECT {', '.join(cols)} FROM {table} WHERE {_target_in('story', stories)}",
                             list(stories)).fetchall()
    with times(f"{table}: compare"):
        have = {tuple(r[c] for c in cols) for r in found}
        at = [list(cols).index(c) for c in key]
        gone = sorted({tuple(r[i] for i in at) for r in have - src})
        new = sorted(src - have)
    if gone:
        with times(f"{table}: delete"):
            conn.executemany(f"DELETE FROM {table} WHERE {' AND '.join(f'{c} = ?' for c in key)}", gone)
    if new:
        with times(f"{table}: write"):
            conn.executemany(f"INSERT INTO {table} ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))})"
                             " ON CONFLICT DO NOTHING", new)
    return len(gone), len(new)


def _add_where(source: Source, conn: DB, table: str, column: str, values: Sequence[object], times: StepTimes,
               where: str = "") -> int:
    """The source's rows of table whose column is among values (and where lets in), into conn, only those it lacks.
    Returns how many were added."""
    if not values:
        return 0
    cols = _present(source, table, COPY_TABLES[table])
    with times(f"{table}: read source"):
        rows = source.rows(f"SELECT {', '.join(cols)} FROM {table} WHERE {_in(source, column, values)}{where}", values)
    if not rows:
        return 0
    key = COPY_KEYS[table]
    with times(f"{table}: read target"):
        found = conn.execute(f"SELECT {', '.join(key)} FROM {table} WHERE {_target_in(column, values)}",
                             list(values)).fetchall()
    with times(f"{table}: compare"):
        at = [list(cols).index(c) for c in key]
        have = {tuple(r[c] for c in key) for r in found}
        new = [r for r in rows if tuple(r[i] for i in at) not in have]
    if new:
        with times(f"{table}: write"):
            conn.executemany(f"INSERT INTO {table} ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))})"
                             " ON CONFLICT DO NOTHING", new)
    return len(new)


def copy_changed(source: Source, conn: DB, since: int, progress: Callable[[str, int, int], None] | None = None,
                 times: StepTimes | None = None) -> dict[str, tuple[int, int]]:
    """Copy what the source changed at or after since (see the comment above) into conn. Returns, as copy_tables
    does, table -> (rows looked at, rows added or changed); for a replaced table, (rows deleted, rows added).
    times, when given, gathers the seconds each step took."""
    times = times if times is not None else StepTimes()
    with times("changed stories: find"):
        stories = changed_stories(source, since)
    log.info("  %d stories changed since %s", len(stories), datetime.fromtimestamp(since).strftime("%Y-%m-%d %H:%M"))
    doc_cols = [c.strip() for c in DOCUMENT_COLUMNS.split(",")] + ["words", "owner", "image"]
    counts: dict[str, list[int]] = {t: [0, 0] for t in ("pnit_documents", "pnit_enriched", *PER_STORY_REPLACED,
                                                        *PER_STORY_ADDED, *ENTITY_TABLES)}
    if progress:
        progress("changed stories", 0, len(stories))
    for i in range(0, len(stories), STORY_BATCH):
        ids = stories[i:i + STORY_BATCH]
        began, timed = time.monotonic(), times.total()
        with conn.one_commit():  # a batch's stories whole, or not at all
            counts["pnit_documents"][0] += len(ids)
            counts["pnit_documents"][1] += _upsert_changed(source, conn, "pnit_documents", doc_cols, "id", ids, times)
            with times("pnit_enriched: which stories"):
                enriched = [r[0] for r in source.rows(f"SELECT story FROM pnit_enriched WHERE {_in(source, 'story', ids)}", ids)]
            counts["pnit_enriched"][0] += len(enriched)
            if enriched:
                counts["pnit_enriched"][1] += _upsert_changed(source, conn, "pnit_enriched", COPY_TABLES["pnit_enriched"],
                                                              "story", enriched, times)
                for table in PER_STORY_REPLACED:  # only an enriched story's: one not yet has none to go by
                    gone, added = _replace_changed(source, conn, table, COPY_TABLES[table], COPY_KEYS[table], enriched, times)
                    counts[table][0] += gone
                    counts[table][1] += added
            for table in PER_STORY_ADDED:
                counts[table][1] += _add_where(source, conn, table, "story", ids, times,
                                               COPY_WHERE.get(table, "").replace(" WHERE", " AND"))
            with times("entities: which named"):
                named = sorted({r[0] for r in source.rows(f"SELECT DISTINCT entity FROM pnit_story_entities WHERE {_in(source, 'story', ids)}", ids)}
                               | {r[0] for r in source.rows(f"SELECT DISTINCT entity FROM pnit_translation_mentions WHERE {_in(source, 'story', ids)}", ids)})
            for j in range(0, len(named), FETCH_IN):
                part = named[j:j + FETCH_IN]
                for table in ENTITY_TABLES:
                    counts[table][0] += len(part)
                    counts[table][1] += _add_where(source, conn, table, "entity", part, times)
        # The commit, at the end of one_commit, and whatever else of the batch no step above timed.
        times.add("commit, and the rest", time.monotonic() - began - (times.total() - timed))
        if progress:
            progress("changed stories", min(i + STORY_BATCH, len(stories)), len(stories))
    # Entities copied bring their kind; an older one's empty kind is filled by a full copy (it reads them all).
    return {t: (a, b) for t, (a, b) in counts.items()}


def _disable_feeds(conn: DB, off: list[str]) -> tuple[int, int]:
    """Feeds disabled in the source are disabled in the target too (never enabled by a sync).
    Returns (disabled in the source, newly disabled here)."""
    already = disabled_feeds(conn)
    for feed in off:
        set_feed_disabled(conn, feed, True)
    return len(off), len(set(off) - already)


def _same_database(a: str, b: str) -> bool:
    if is_database_url(a) or is_database_url(b):
        return a == b
    return os.path.exists(a) and os.path.exists(b) and os.path.samefile(a, b)


def _format_copy_progress(
    table: str, done: int, total: int, shown: int | None, *, started: bool,
) -> tuple[str, int | None]:
    """One step of sync's per-table progress line, and the percent now shown (None if none).

    started/shown are the previous step for this table. The first step prints the name. A later
    step with done > 0 prints a dot. total < 0 names the table before its row count is known.
    When total > 0, the percent of done/total is included whenever it changes (0% once the count
    is known; 100% only when done == total, since the division rounds down). total == 0 prints no
    percent. done == total ends the line with the row count.
    """
    parts: list[str] = []
    if not started:
        parts.append(f"  {table} ")
    elif done > 0:
        parts.append(".")
    new = shown
    if total > 0:
        pct = done * 100 // total
        if pct != shown:
            parts.append(f" {pct}%" if parts and parts[-1] == "." else f"{pct}%")
            new = pct
    if done == total:
        parts.append(f" {total}\n")
    return "".join(parts), new


def _copy_progress() -> Callable[[str, int, int], None]:
    """Stdout for sync: per table, name, a dot per batch, and the percent of rows read when it changes."""
    shown: dict[str, int | None] = {}
    started: set[str] = set()

    def progress(table: str, done: int, total: int) -> None:
        text, pct = _format_copy_progress(table, done, total, shown.get(table), started=table in started)
        started.add(table)
        shown[table] = pct
        print(text, end="", flush=True)

    return progress


def vacuum_documents(conn: DB) -> None:
    """Changed stories leave their pages unmarked as all-visible until a vacuum, and the source and language lists'
    index-only scans read the table for each row on them."""
    began, vacuumed = time.time(), time.monotonic()
    conn.vacuum("pnit_documents")
    record_stage(conn, "vacuum", began, time.monotonic() - vacuumed)  # for the fetch page (pnitlib/stage.py)
    print(f"Vacuumed pnit_documents. {took(vacuumed)}", flush=True)


def sync_once(source: Source, conn: DB, progress: Callable[[str, int, int], None], times: StepTimes | None = None,
              since: int | None = None, full: bool = False, vacuum: bool = True,
              ) -> tuple[dict[str, tuple[int, int]], int | None]:
    """One copy from source into conn: what changed at or after since, else since the last copy from this source
    (less SYNC_OVERLAP); every row when full or with no copy yet. Marks it done (for the next one's since), and
    vacuums pnit_documents if a story was added or changed and vacuum. times, given, gathers an incremental copy's
    steps. Returns the counts (table -> (read, added)) and the since used (None: a full copy)."""
    began = int(time.time())
    if since is None and not full:
        last = last_synced(conn, source.target)
        since = None if last is None else max(0, last - SYNC_OVERLAP)
    if since is None:
        print(f"A full copy: every row of every table compared{'' if full else ' (no copy from this source yet)'}.",
              flush=True)
        read, added = copy_documents(source, conn, progress)
        counts = {"pnit_documents": (read, added), **copy_tables(source, conn, progress)}
    else:
        times = times if times is not None else StepTimes()
        counts = copy_changed(source, conn, since, progress, times)
        with times("whole tables"):
            counts.update(copy_tables(source, conn, progress, WHOLE_TABLES))
    if counts["pnit_documents"][1]:
        refresh_source_counts(conn)  # committed with the mark
    mark_synced(conn, source.target, began)
    if vacuum and counts["pnit_documents"][1]:
        vacuum_documents(conn)
    return counts, since


def cmd_sync(args: argparse.Namespace) -> int:
    """Copy one pnit database into another: stories, enrichment, translations and source metadata
    (see COPY_TABLES; not users' data or source labels, each database's own); each side a SQLite path or
    a postgresql:// URL."""
    if _same_database(args.source, args.target):
        print("The source and the target are the same database.", file=sys.stderr)
        return 2
    started = time.monotonic()
    times = StepTimes()
    try:
        source = Source(args.source)
    except FileNotFoundError:
        print(f"No such file: {args.source}", file=sys.stderr)
        return 2
    conn = connect(args.target)
    log.info("From: %s", describe_database(args.source))
    log.info("To:   %s", describe_database(args.target))
    print(f"Syncing {source.target} -> {conn.target}", flush=True)
    printed = _copy_progress()
    # The target shows it's being copied into (the site, when it's production's): what's being copied, how far.
    report = Reporter(conn, "copy")

    def progress(table: str, done: int, total: int) -> None:
        printed(table, done, total)
        report(done, max(total, 0), table)
    set_stage(conn, "copy")

    try:
        counts, since = sync_once(source, conn, progress, times, args.since, args.full)
        clear_stage(conn)
    finally:
        source.close()
        conn.close()
    for table, (read, added) in counts.items():
        if table == "entity kinds":
            print(f"  {table}: read {read}; filled {added} empty.")
        elif since is not None and table in PER_STORY_REPLACED:
            print(f"  {table}: of the changed stories, {read} gone, {added} added.")
        elif since is not None and table in ("pnit_documents", "pnit_enriched"):
            print(f"  {table}: {read} changed stories; {added} added or brought up to date.")
        elif since is not None and table not in WHOLE_TABLES and table != "disabled feeds":
            print(f"  {table}: added {added}.")
        else:
            print(f"  {table}: read {read}; added {added}, {read - added} already there.")
    if since is not None:
        print("Where the time went (source: the database copied from; target: the one copied into):")
        for line in times.lines():
            print(line)
    print(f"Done. {took(started)}")
    return 0

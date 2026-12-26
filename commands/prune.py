"""``pnit prune``."""

from __future__ import annotations

import argparse
import sys
import time
from collections.abc import Callable, Sequence
from datetime import datetime, timedelta, timezone

from commands.sync import _format_copy_progress
from pnitlib.db import DB
from pnitlib.migrations import connect
from pnitlib.moods import refresh_source_counts
from pnitlib.progress import took

PRUNE_DAYS = 10
PRUNE_BATCH = 1000  # stories or rows per delete and commit; progress reports after each
_SCAN_BATCH = 10000  # stories read between progress reports when finding old ones
# Rows that belong to one story (by story id). A liked story is never pruned, so its likes stay;
# likes of stories that are gone stay too, since likes may name stories not stored here.
_STORY_DELETE = (
    "pnit_story_entities",
    "pnit_story_labels",
    "pnit_story_mentions",
    "pnit_enriched",
    "pnit_enrich_claims",
    "pnit_translations",
    "pnit_translation_mentions",
    "pnit_translation_queue",  # requests to translate it, failed ones included
    "pnit_long_words",
)
# Entity catalog rows no remaining story refers to; enrich stores them again when it finds them.
_ENTITY_DELETE = ("pnit_entities", "pnit_entity_links")
_IDS = "pnit_prune_ids"  # temporary table: ids of the stories to delete, for the preview counts
# NOT EXISTS, not NOT IN: Postgres runs NOT IN (subquery) as a rescan of the subquery per row once
# it is too big to hash in work_mem, which never finishes on large tables.
_STORY = "EXISTS (SELECT 1 FROM pnit_documents d WHERE d.id = {t}.story{w})"  # the row's story is there
_NOT_PRUNED = f" AND NOT EXISTS (SELECT 1 FROM {_IDS} p WHERE p.id = d.id)"


def _unused(table: str, w: str = "") -> str:
    """Rows of table whose entity no row of pnit_story_entities or pnit_story_mentions refers to,
    counting only those rows that match w (a condition on alias r)."""
    return " AND ".join(f"NOT EXISTS (SELECT 1 FROM {t} r WHERE r.entity = {table}.entity{w})"
                        for t in ("pnit_story_entities", "pnit_story_mentions"))


def _when(value: str | None) -> datetime | None:
    """A stored ISO 8601 timestamp, or None if empty, unparseable, or before 1970-01-02 (a zero
    timestamp, not a real date). No offset means UTC."""
    if not value or value < "1970-01-02":
        return None
    try:
        when = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return when if when.tzinfo else when.replace(tzinfo=timezone.utc)


def old_story_ids(conn: DB, cutoff: datetime,
                  progress: Callable[[str, int, int], None] | None = None) -> tuple[list[str], int]:
    """Stories published before cutoff (those without a usable published_at go by fetched_at),
    and how many more were that old but are kept because someone liked them. Reads only the
    stories with either date before cutoff plus a day as text (by the indexes of migrations 029-030:
    ISO 8601 sorts as text, and the day covers any UTC offset), then checks each one's dates.
    Reports progress("pnit_documents", read, -1) every _SCAN_BATCH stories and (read, read) at the end."""
    liked = {r["story"] for r in conn.execute("SELECT DISTINCT story FROM pnit_user_likes")}
    before = (cutoff + timedelta(days=1)).isoformat()
    old, kept, read = [], 0, 0
    for r in conn.execute("SELECT id, published_at, fetched_at FROM pnit_documents"
                          " WHERE published_at < ? OR fetched_at < ?", (before, before)):
        when = _when(r["published_at"]) or _when(r["fetched_at"])
        if when is not None and when < cutoff:
            if r["id"] in liked:
                kept += 1
            else:
                old.append(r["id"])
        read += 1
        if progress and read % _SCAN_BATCH == 0:
            progress("pnit_documents", read, -1)
    if progress and read:
        progress("pnit_documents", read, read)
    return old, kept


def _count(conn: DB, sql: str) -> int:
    return int(conn.execute(f"SELECT COUNT(*) AS n FROM {sql}").fetchone()["n"])


def prune_counts(conn: DB, ids: Sequence[str],
                 progress: Callable[[str, int, int], None] | None = None) -> dict[str, int]:
    """Rows prune_rows would delete for these stories. Does not commit. progress gets the ids
    stored (as _IDS), then each table's name as its count starts and the count when done."""
    conn.execute(f"DROP TABLE IF EXISTS {_IDS}")
    conn.execute(f"CREATE TEMPORARY TABLE {_IDS} (id TEXT PRIMARY KEY)")
    for i in range(0, len(ids), PRUNE_BATCH):
        conn.executemany(f"INSERT INTO {_IDS} (id) VALUES (?)", [(x,) for x in ids[i:i + PRUNE_BATCH]])
        if progress:
            progress(_IDS, min(i + PRUNE_BATCH, len(ids)), len(ids))
    conn.execute(f"ANALYZE {_IDS}")
    # A row goes when its story is gone or being pruned: not among the stories that stay.
    queries = [(t, f"{t} WHERE NOT {_STORY.format(t=t, w=_NOT_PRUNED)}") for t in _STORY_DELETE]
    kept = " AND " + _STORY.format(t="r", w=_NOT_PRUNED)
    queries += [(t, f"{t} WHERE {_unused(t, kept)}") for t in _ENTITY_DELETE]
    counts = {"pnit_documents": len(ids)}
    for table, sql in queries:
        if progress:
            progress(table, 0, -1)
        counts[table] = _count(conn, sql)
        if progress:
            progress(table, counts[table], counts[table])
    conn.execute(f"DROP TABLE {_IDS}")
    return counts


def _delete_in(conn: DB, table: str, column: str, keys: Sequence[str]) -> int:
    marks = ", ".join("?" * len(keys))
    return conn.execute(f"DELETE FROM {table} WHERE {column} IN ({marks})", list(keys)).rowcount


def prune_rows(conn: DB, ids: Sequence[str],
               progress: Callable[[str, int, int], None] | None = None,
               step: Callable[[str], None] | None = None) -> dict[str, int]:
    """Delete these stories and the rows that belong to them, then rows of stories that are gone
    (except likes) and entities no remaining story refers to, PRUNE_BATCH at a time, committing
    after each batch (so an interrupted run keeps what it did). step, when set, is called with
    the name of each of those three phases as it starts. Returns table -> rows deleted."""
    counts = dict.fromkeys(("pnit_documents", *_STORY_DELETE, *_ENTITY_DELETE), 0)

    def batches(table: str, keys: Sequence[str], delete: Callable[[Sequence[str]], None]) -> None:
        if progress:
            progress(table, 0, len(keys))
        for i in range(0, len(keys), PRUNE_BATCH):
            conn.begin_write()
            delete(keys[i:i + PRUNE_BATCH])
            conn.commit()
            if progress:
                progress(table, min(i + PRUNE_BATCH, len(keys)), len(keys))

    def rows(table: str, column: str) -> Callable[[Sequence[str]], None]:
        def delete(chunk: Sequence[str]) -> None:
            counts[table] += _delete_in(conn, table, column, chunk)
        return delete

    def stories(chunk: Sequence[str]) -> None:
        for table in _STORY_DELETE:
            rows(table, "story")(chunk)
        rows("pnit_documents", "id")(chunk)

    def named(table: str) -> None:  # before a slow SELECT: name the table, no percent yet
        if progress:
            progress(table, 0, -1)

    if step:
        step("deleting old stories")
    batches("pnit_documents", ids, stories)
    conn.begin_write()
    refresh_source_counts(conn)
    conn.commit()
    if step:
        step("removing orphan rows")
    for table in _STORY_DELETE:
        named(table)
        gone = [r["story"] for r in conn.execute(
            f"SELECT DISTINCT story FROM {table} WHERE NOT {_STORY.format(t=table, w='')}")]
        conn.commit()
        batches(table, gone, rows(table, "story"))
    if step:
        step("removing unused entities")
    for table in _ENTITY_DELETE:
        named(table)
        unused = [r["entity"] for r in conn.execute(
            f"SELECT entity FROM {table} WHERE {_unused(table)}")]
        conn.commit()
        batches(table, unused, rows(table, "entity"))
    return counts


def vacuum(conn: DB, tables: Sequence[str], timings: list[list] | None = None) -> None:
    """Vacuum each of tables (see DB.vacuum), printing its name as it starts. timings, when
    given, gets [table, started, finished or None] per table, for _report."""
    for table in tables:
        print(f"  {table}", flush=True)
        row = [table, time.monotonic(), None]
        if timings is not None:
            timings.append(row)
        conn.vacuum(table)
        row[2] = time.monotonic()


def prune_old(conn: DB, days: int) -> tuple[dict[str, int], int]:
    """Without asking or printing progress: delete the stories older than days that nobody liked
    and what belongs to them (see prune_rows), then vacuum the tables deleted from. Returns
    table -> rows deleted, and how many old liked stories were kept."""
    ids, liked = old_story_ids(conn, datetime.now(timezone.utc) - timedelta(days=days))
    counts = prune_rows(conn, ids)
    for table in [t for t, n in counts.items() if n]:
        conn.vacuum(table)
    return counts, liked


def _show(counts: dict[str, int]) -> None:
    for table in ("pnit_documents", *_STORY_DELETE, *_ENTITY_DELETE):
        print(f"  {table}: {counts.get(table, 0)}")


def _progress(timings: list[list] | None = None) -> Callable[[str, int, int], None]:
    """Stdout: per table, its name, a dot per batch, and the percent done when it changes.
    timings, when given, gets [table, started, finished or None] per table, for _report."""
    shown: dict[str, int | None] = {}
    rows: dict[str, list] = {}

    def progress(table: str, done: int, total: int) -> None:
        if timings is not None:
            if table not in rows:
                rows[table] = [table, time.monotonic(), None]
                timings.append(rows[table])
            if 0 <= total <= done:
                rows[table][2] = time.monotonic()
        text, shown[table] = _format_copy_progress(table, done, total, shown.get(table), started=table in shown)
        print(text, end="", flush=True)

    return progress


def _steps(total: int, timings: list[list] | None = None) -> Callable[[str | None], None]:
    """Stdout: 'Step k/total: what…' as each step starts, and 'Done. Took …' when the next one
    starts (or with None, after the last). timings, when given, gets [step, started, finished
    or None] per step, for _report."""
    started: list[float] = []
    current: list[list] = []  # this step's row of timings
    n = 0

    def step(what: str | None) -> None:
        nonlocal n
        if started:
            print(f"  Done. {took(started.pop())}", flush=True)
            if current:
                current.pop()[2] = time.monotonic()
        if what:
            n += 1
            print(f"Step {n}/{total}: {what}…", flush=True)
            started.append(time.monotonic())
            if timings is not None:
                current.append([f"Step {n}/{total}: {what}", started[-1], None])
                timings.append(current[-1])

    return step


def _report(timings: Sequence[list]) -> None:
    """Stdout: how long each step and table took, from _steps and _progress timings, in the
    order they started; one not finished says how long it ran until now."""
    now = time.monotonic()
    print("\nTimings:")
    for name, started, finished in timings:
        indent = "" if name.startswith("Step ") else "  "
        spent = took(started if finished is None else now - (finished - started))
        print(f"  {indent}{name}: {spent}{'' if finished else ' (interrupted)'}", flush=True)


def _confirm(prompt: str) -> bool:
    """True when the answer is y or yes. EOF (no terminal) is no."""
    try:
        answer = input(prompt).strip().lower()
    except EOFError:
        print()
        return False
    return answer in ("y", "yes")


def cmd_prune(args: argparse.Namespace) -> int:
    """Delete stories older than --days (by published date, else fetch date) that nobody liked,
    the rows that belong to them, rows of stories already gone, and entities no story refers to
    any more. With --yes, deletes without counting first (the count repeats the deletes' scans)."""
    if args.days < 1:
        print("--days must be at least 1.", file=sys.stderr)
        return 2
    cutoff = datetime.now(timezone.utc) - timedelta(days=args.days)
    conn = connect()
    timings: list[list] = []
    step = _steps(5 if args.yes else 6, timings)
    try:
        step("finding old stories")
        ids, liked = old_story_ids(conn, cutoff, _progress(timings))
        if not args.yes:
            step("counting rows")
            counts = prune_counts(conn, ids, _progress(timings))
            conn.commit()
        step(None)
        print(f"Older than {args.days} days (before {cutoff:%Y-%m-%d %H:%M} UTC):"
              f" {len(ids)} {'story' if len(ids) == 1 else 'stories'}.")
        if liked:
            print(f"Kept {liked} older liked {'story' if liked == 1 else 'stories'}.")
        if not args.yes:
            if not any(counts.values()):
                print("Nothing to prune.")
                return 0
            print("Would delete:")
            _show(counts)
            if not _confirm("Delete these rows? [y/N]: "):
                print("Nothing deleted.")
                return 0
        counts = prune_rows(conn, ids, _progress(timings), step)
        step(None)
        if args.yes and not any(counts.values()):
            print("Nothing to prune.")
            return 0
        step("vacuuming")
        vacuum(conn, [t for t, n in counts.items() if n], timings)
        step(None)
    except KeyboardInterrupt:
        conn.rollback()
        _report(timings)
        raise
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    print("Deleted:")
    _show(counts)
    return 0

"""``pnit delete-source``."""

from __future__ import annotations

import argparse
import os
import sys
from collections.abc import Sequence
from dataclasses import dataclass

from pnitlib.config import FEEDS_PATH
from pnitlib.connectors import API_CONNECTORS, connector_source
from pnitlib.db import DB, STORY_TABLES
from pnitlib.feeds import (
    Feed,
    feed_matches_source,
    read_feeds_file,
    remove_matching_feed_lines,
)
from pnitlib.fetching import disabled_feeds, set_feed_disabled
from pnitlib.migrations import connect
from pnitlib.moods import (
    all_user_feeds,
    personal_feed_key,
    personal_feed_source,
    refresh_source_counts,
)

# Story rows of one source (by story id: STORY_TABLES), then the source's own metadata.
# Mood clauses (pnit_rule_literals kind "source") are not deleted: a mood keeps naming the source.
_STORY_DELETE = STORY_TABLES
_SOURCE_DELETE = (
    "pnit_source_labels",
    "pnit_source_languages",
    "pnit_source_sites",
    "pnit_source_about",
)


def source_feed_keys(conn: DB, source: str, feeds: Sequence[Feed]) -> set[str]:
    """Feed URLs and other feed keys (connector names, personal-feed keys) linked to this source:
    pnit_feed_status rows whose source or key is the name, plus the source's site when that URL
    is itself one of its feeds."""
    keys = {r["feed"] for r in conn.execute(
        "SELECT feed FROM pnit_feed_status WHERE source = ? OR feed = ?", (source, source))}
    site = conn.execute("SELECT url FROM pnit_source_sites WHERE source = ?", (source,)).fetchone()
    site_url = site["url"] if site else ""
    if not site_url or site_url in keys:
        return keys
    named = any(f.url == site_url and f.name in ("", source) for f in feeds)
    linked = conn.execute(
        "SELECT 1 FROM pnit_feed_status WHERE feed = ? AND (source = ? OR source = '' OR source = feed)",
        (site_url, source),
    ).fetchone()
    if named or linked:
        keys.add(site_url)
    return keys


def source_has_rows(conn: DB, source: str, feed_keys: set[str]) -> bool:
    """Whether the database has stories, source metadata, or feed status/sizes for this source."""
    if conn.execute("SELECT 1 FROM pnit_documents WHERE source = ?", (source,)).fetchone():
        return True
    for table in _SOURCE_DELETE:
        if conn.execute(f"SELECT 1 FROM {table} WHERE source = ?", (source,)).fetchone():
            return True
    if not feed_keys:
        return False
    marks = ", ".join("?" * len(feed_keys))
    keys = sorted(feed_keys)
    for table in ("pnit_feed_status", "pnit_feed_sizes"):
        if conn.execute(f"SELECT 1 FROM {table} WHERE feed IN ({marks})", keys).fetchone():
            return True
    return False


def delete_source_rows(conn: DB, source: str, feed_keys: set[str]) -> dict[str, int]:
    """Delete this source's stories, rows that belong to those stories, its source metadata,
    and feed status and sizes for feed_keys. Does not commit. Mood text is left as it is.
    Returns table -> rows deleted."""
    counts: dict[str, int] = {}
    conn.commit()
    conn.begin_write()
    story = "SELECT id FROM pnit_documents WHERE source = ?"
    for table in _STORY_DELETE:
        cur = conn.execute(f"DELETE FROM {table} WHERE story IN ({story})", (source,))
        counts[table] = cur.rowcount
    cur = conn.execute("DELETE FROM pnit_documents WHERE source = ?", (source,))
    counts["pnit_documents"] = cur.rowcount
    refresh_source_counts(conn)
    for table in _SOURCE_DELETE:
        cur = conn.execute(f"DELETE FROM {table} WHERE source = ?", (source,))
        counts[table] = cur.rowcount
    if feed_keys:
        marks = ", ".join("?" * len(feed_keys))
        keys = sorted(feed_keys)
        for table in ("pnit_feed_status", "pnit_feed_sizes"):
            cur = conn.execute(f"DELETE FROM {table} WHERE feed IN ({marks})", keys)
            counts[table] = cur.rowcount
    else:
        counts["pnit_feed_status"] = 0
        counts["pnit_feed_sizes"] = 0
    return counts


def _confirm(prompt: str) -> bool:
    """True when the answer is y or yes. EOF (no terminal) is no."""
    try:
        answer = input(prompt).strip().lower()
    except EOFError:
        print()
        return False
    return answer in ("y", "yes")


def _replace_file(path: str, text: str) -> None:
    """Write text over path via a temp file in the same directory."""
    tmp = path + ".tmp"
    try:
        with open(tmp, "w", encoding="utf-8", newline="\n") as f:
            f.write(text)
        os.replace(tmp, path)
    except OSError:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _disable_again(keys: set[str]) -> None:
    """Put back the disabled flag on feed keys delete_source_rows removed. That flag lives on
    pnit_feed_status; a feed that is still configured keeps it."""
    if not keys:
        return
    conn = connect()
    try:
        for key in sorted(keys):
            set_feed_disabled(conn, key, True)
    finally:
        conn.close()


def _n(n: int, word: str) -> str:
    return f"{n} {word}" if n == 1 else f"{n} {word}s"


@dataclass(frozen=True)
class _Deletion:
    """What delete-source found and removed, for the report and the feeds.txt question."""
    source: str
    counts: dict[str, int]
    moods: int
    disabled_before: set[str]
    personal: list[tuple[str, Feed]]
    connectors: list[str]
    matched: list[Feed]
    delete_keys: set[str]


def _personal_feeds(conn: DB, source: str, delete_keys: set[str]) -> list[tuple[str, Feed]]:
    """Personal feeds whose name, url, feed key or recorded source is this source."""
    return [
        (username, feed) for username, feed in all_user_feeds(conn)
        if feed.name == source or feed.url in delete_keys
        or personal_feed_key(username, feed.url) in delete_keys
        or personal_feed_source(conn, username, feed) == source
    ]


def _connector_names(source: str) -> list[str]:
    return [name for name in API_CONNECTORS if name == source or connector_source(name) == source]


def _delete(source: str) -> _Deletion | None:
    """Delete the source's rows. None when the database and feeds.txt have nothing by that name
    (the message is already printed)."""
    conn = connect()
    try:
        feeds = read_feeds_file()
        keys = source_feed_keys(conn, source, feeds)
        matched = [f for f in feeds if feed_matches_source(f, source, keys)]
        delete_keys = set(keys) | {f.url for f in matched}
        if not source_has_rows(conn, source, delete_keys) and not matched:
            print(f"No such source: {source}", file=sys.stderr)
            return None
        moods = conn.execute(
            "SELECT COUNT(*) AS n FROM (SELECT DISTINCT username, rule, clause FROM pnit_rule_literals"
            " WHERE kind = 'source' AND value = ?) t",
            (source,),
        ).fetchone()["n"]
        disabled_before = disabled_feeds(conn)
        personal = _personal_feeds(conn, source, delete_keys)
        connectors = _connector_names(source)
        counts = delete_source_rows(conn, source, delete_keys)
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    return _Deletion(
        source, counts, moods, disabled_before, personal, connectors, matched, delete_keys)


def _print_counts(source: str, counts: dict[str, int]) -> None:
    shown = [(table, counts[table]) for table in
             ("pnit_documents", *_STORY_DELETE, *_SOURCE_DELETE, "pnit_feed_status", "pnit_feed_sizes")
             if counts.get(table)]
    if shown:
        print(f"Deleted {source}:")
        for table, n in shown:
            print(f"  {table}: {n}")
    else:
        print(f"No stored rows for {source}.")


def _print_moods(moods: int) -> None:
    if moods:
        print(f"Left {_n(moods, 'mood clause')} that {'names' if moods == 1 else 'name'} it.")


def _print_personal(personal: list[tuple[str, Feed]], disabled_before: set[str]) -> set[str]:
    """Print personal feeds left in place. Returns the keys that were disabled."""
    on = [(u, f) for u, f in personal if personal_feed_key(u, f.url) not in disabled_before]
    off = [(u, f) for u, f in personal if personal_feed_key(u, f.url) in disabled_before]
    if on:
        print(f"Left {_n(len(on), 'personal feed')}; the next fetch will add this source again.")
    if off:
        print(f"Left {_n(len(off), 'disabled personal feed')}.")
    return {personal_feed_key(u, f.url) for u, f in off}


def _print_connectors(connectors: list[str], disabled_before: set[str]) -> set[str]:
    """Print API connectors left in place. Returns the ones that were disabled."""
    active = [name for name in connectors if name not in disabled_before]
    quiet = [name for name in connectors if name in disabled_before]
    if active:
        label = "API connector" if len(active) == 1 else "API connectors"
        print(f"{label} still configured ({', '.join(active)}); the next fetch will add this source again.")
    if quiet:
        label = "API connector stays" if len(quiet) == 1 else "API connectors stay"
        print(f"{label} disabled ({', '.join(quiet)}).")
    return set(quiet)


def _report(deleted: _Deletion) -> set[str]:
    """Print what was deleted and what was left. Returns feed keys whose disabled flag
    delete_source_rows removed and that should stay disabled."""
    _print_counts(deleted.source, deleted.counts)
    _print_moods(deleted.moods)
    stay = _print_personal(deleted.personal, deleted.disabled_before)
    stay |= _print_connectors(deleted.connectors, deleted.disabled_before)
    return stay


def _list_feeds(matched: list[Feed]) -> None:
    print("Still in feeds.txt:")
    for feed in matched:
        print(f"  {feed.url}" + (f"  {feed.name}" if feed.name else ""))


def _decline(deleted: _Deletion, stay: set[str]) -> None:
    stay |= {f.url for f in deleted.matched if f.url in deleted.disabled_before}
    kept = {f.url for f in deleted.matched}
    if kept <= deleted.disabled_before:
        print(f"Left feeds.txt unchanged. The {'feed stays' if len(kept) == 1 else 'feeds stay'} disabled.")
    elif kept & deleted.disabled_before:
        print("Left feeds.txt unchanged. Disabled feeds stay disabled;"
              " the next fetch will add this source again from the others.")
    else:
        print("Left feeds.txt unchanged. The next fetch will add this source again.")


def _remove_lines(deleted: _Deletion, stay: set[str]) -> int:
    """Rewrite feeds.txt without this source's lines. 1 when the write failed (disabled flags
    already put back); 0 when the file was updated or had no matching line."""
    with open(FEEDS_PATH, encoding="utf-8") as f:
        text = f.read()
    new, removed = remove_matching_feed_lines(
        text, lambda feed: feed_matches_source(feed, deleted.source, deleted.delete_keys))
    if not removed:
        print("Not in feeds.txt.")
        return 0
    try:
        _replace_file(FEEDS_PATH, new)
    except OSError as e:
        stay |= {f.url for f in deleted.matched if f.url in deleted.disabled_before}
        _disable_again(stay)
        print(f"Could not update feeds.txt: {e}", file=sys.stderr)
        return 1
    print(f"Removed {_n(len(removed), 'line')} from feeds.txt.")
    return 0


def _feeds_file(deleted: _Deletion, stay: set[str]) -> int:
    """Ask about feeds.txt, then put disabled flags back. 1 when feeds.txt could not be written."""
    if not deleted.matched:
        print("Not in feeds.txt.")
    else:
        _list_feeds(deleted.matched)
        if not _confirm("Remove from feeds.txt? [y/N]: "):
            _decline(deleted, stay)
        elif _remove_lines(deleted, stay):
            return 1
    _disable_again(stay)
    return 0


def cmd_delete_source(args: argparse.Namespace) -> int:
    """Delete one source's stories and metadata. If a feeds.txt line still names it, ask
    whether to remove that line. Mood clauses that name the source are left."""
    source = " ".join(args.source).strip()
    if not source:
        print("Name the source to delete.", file=sys.stderr)
        return 2
    deleted = _delete(source)
    if deleted is None:
        return 2
    return _feeds_file(deleted, _report(deleted))

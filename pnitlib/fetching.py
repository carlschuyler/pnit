"""Fetching: every feed and API connector into the store, in the background with a lock and progress; and what is recorded per feed."""

from __future__ import annotations

import functools
import logging
import os
import queue
import socket
import time
from collections.abc import Callable, Collection, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from typing import Any

from pnitlib.api_shapes import ApiSource, FetchChoice, FetchItem, SourceInfo
from pnitlib.connectors import API_CONNECTOR_COUNTRIES, API_CONNECTORS, connector_source
from pnitlib.db import DB, Row
from pnitlib.enrich import Timings
from pnitlib.feeds import Feed, fetch_url, parse_feed, read_feeds_file
from pnitlib.migrations import CONNECTOR_LABELS, PUBLIC_CONNECTORS, connect
from pnitlib.model import Document
from pnitlib.moods import (
    all_user_feeds,
    list_sources,
    my_source_labels,
    personal_feed_key,
    record_labels,
    source_labels,
    source_languages,
    user_feeds,
)
from pnitlib.stories import (
    record_about,
    record_languages,
    record_sites,
    short_about,
    source_about,
    source_sites,
    store_new_documents,
    tidy_about,
)

log = logging.getLogger("pnit")


def connector_owners(conn: DB) -> dict[str, str]:
    """API connector name -> the user whose Personal Sources it's in."""
    return {r["connector"]: r["username"] for r in conn.execute("SELECT connector, username FROM pnit_user_connectors")}


def user_connector_sources(conn: DB, username: str) -> list[ApiSource]:
    """The API sources in the user's Personal Sources: {source, key, key_set, active}: the source name its
    stories carry (once, though both NYT connectors carry it), the key's variable, whether that is
    set, and whether fetch runs it (key set, not disabled)."""
    disabled, owners = disabled_feeds(conn), connector_owners(conn)
    found: dict[str, dict] = {}
    for name, (env_var, _fn) in API_CONNECTORS.items():
        if name not in PUBLIC_CONNECTORS and owners.get(name) == username:
            entry = found.setdefault(connector_source(name), {"source": connector_source(name), "key": env_var,
                                                              "key_set": bool(os.environ.get(env_var)), "active": False})
            entry["active"] = entry["active"] or (bool(os.environ.get(env_var)) and name not in disabled)
    return list(found.values())


def _report(conn: DB, label: str, docs: list[Document]) -> tuple[list[str], int]:
    """Store docs (those not stored yet) and what they say about their sources. Returns (the new ones' ids, how
    many were stored already)."""
    new = store_new_documents(conn, docs)
    record_languages(conn, docs)
    record_sites(conn, docs)
    record_about(conn, docs)
    seen = len(docs) - len(new)
    log.info("  %4d new  %4d seen  %s", len(new), seen, label)
    return new, seen


FETCH_WORKERS = 16  # feeds downloaded at once
PERSONAL_FEED = "Personal feed"  # a personal feed's name in fetch progress


def _download_feed(feed: Feed) -> tuple[list[Document], str]:
    """Download and parse one feed, applying its name and lang overrides. Returns (docs, source label)."""
    docs = parse_feed(fetch_url(feed.url))
    for d in docs:
        d.source = feed.name or d.source
        d.language = feed.language or d.language
    return docs, docs[0].source if docs else feed.name or feed.url


def _download_personal_feed(username: str, feed: Feed) -> tuple[list[Document], str]:
    """_download_feed for a user's personal feed: its stories are theirs, with ids of their own
    (another user may have the same feed)."""
    docs, label = _download_feed(feed)
    for d in docs:
        d.owner = username
        d.id = f"{username} {d.id}"
    return docs, label


def _download_connector(fetch_fn: Callable[[str], list[Document]], key: str, name: str, owner: str) -> tuple[list[Document], str]:
    """Run one API connector for the user whose Personal Sources it's in. Returns (docs, source name): its
    stories' source, else connector_source."""
    docs = fetch_fn(key)
    for d in docs:
        d.owner = owner
    return docs, docs[0].source if docs else connector_source(name)


_Download = Callable[[], tuple[list[Document], str]]
# (key: feed URL or connector name, name shown in progress, labels, download or None if skipped)
_Entry = tuple[str, str, Sequence[str], "_Download | None"]


def _feed_entries(users: DB, disabled: set[str]) -> tuple[list[_Entry], set[str]]:
    """feeds.txt's feeds and every user's personal feeds (from users, the database with the users' data),
    not disabled; and the personal feeds' keys. Progress (seen by every user) doesn't name personal feeds."""
    entries: list[_Entry] = [
        (feed.url, feed.name or feed.url, feed.labels, functools.partial(_download_feed, feed))
        for feed in read_feeds_file() if feed.url not in disabled
    ]
    personal = {personal_feed_key(owner, feed.url): (owner, feed) for owner, feed in all_user_feeds(users)}
    entries += [
        (key, PERSONAL_FEED, (), functools.partial(_download_personal_feed, owner, feed))
        for key, (owner, feed) in personal.items() if key not in disabled
    ]
    return entries, set(personal)


def _connector_entries(users: DB, disabled: set[str]) -> tuple[list[_Entry], set[str], dict[str, str]]:
    """API connectors in someone's Personal Sources (in users, see _feed_entries; others aren't fetched), then the public ones
    (PUBLIC_CONNECTORS, fetched for everyone and named in progress). Returns the entries, the
    personal ones' names (unnamed in progress) and the skipped ones' (no key): name -> its variable."""
    entries: list[_Entry] = []
    hidden: set[str] = set()
    skipped: dict[str, str] = {}
    owned = [(name, owner) for name, owner in connector_owners(users).items() if name not in PUBLIC_CONNECTORS]
    public = [(name, "") for name in PUBLIC_CONNECTORS]
    for name, owner in (*owned, *public):
        if name in disabled or name not in API_CONNECTORS:
            continue
        env_var, fetch_fn = API_CONNECTORS[name]
        personal_only = name not in PUBLIC_CONNECTORS
        if personal_only:
            hidden.add(name)
        shown = PERSONAL_FEED if personal_only else name
        api_key = os.environ.get(env_var)
        if api_key:
            entries.append((name, shown, CONNECTOR_LABELS.get(name, ()),
                            functools.partial(_download_connector, fetch_fn, api_key, name, owner)))
        else:
            entries.append((name, shown, (), None))
            skipped[name] = env_var
    return entries, hidden, skipped


def _ago(seconds: int) -> str:
    return f"{seconds} s" if seconds < 120 else f"{seconds // 60} min"


def _jobs(progress: DB, entries: list[_Entry], skipped: dict[str, str], recent: Mapping[str, int]) -> dict[int, tuple[str, Sequence[str], _Download]]:
    """Position in progress -> (key, labels, download) of each entry to fetch; the others (no key, or
    in recent: fetched then, too lately to fetch again) are logged and shown as skipped (in progress)."""
    jobs: dict[int, tuple[str, Sequence[str], _Download]] = {}
    for position, (key, _name, labels, download) in enumerate(entries):
        if download and key in recent:
            ago = _ago(max(0, int(time.time()) - recent[key]))
            log.info("  ---- skip  %s (fetched %s ago)", key, ago)
            set_progress(progress, position, "skipped", detail=f"Fetched {ago} ago: not again yet")
        elif download:
            jobs[position] = (key, labels, download)
        else:
            log.info("  ---- skip  %s (set %s to enable)", key, skipped[key])
            set_progress(progress, position, "skipped", detail=f"{skipped[key]} not set")
    return jobs


def _store_fetched(conn: DB, progress: DB, position: int | None, name: str, labels: Sequence[str],
                   payload: tuple[list[Document], str], hidden: set[str]) -> tuple[list[str], int]:
    """Store a download of feed or connector name; its progress at position, unless None. Returns (the new stories'
    ids, how many were stored already)."""
    docs, label = payload
    with conn.one_commit():
        new, seen = _report(conn, label, docs)
        record_labels(conn, docs, labels)
        record_feed_size(conn, name, len(docs))
        record_feed_source(conn, name, label)
        if position is not None:
            set_progress(progress, position, "done", len(new), seen, name="" if name in hidden else label)
    return new, seen


def _run_jobs(conn: DB, progress: DB, jobs: dict[int, tuple[str, Sequence[str], _Download]], hidden: set[str],
              timings: Timings, downloads: Timings) -> tuple[int, int]:
    """Download on FETCH_WORKERS threads; store here, where only this thread touches conn and progress.
    Returns (new, already seen). timings: this thread's time, by part (waiting on the downloads among them);
    downloads: each feed's download time, on its worker thread."""
    events: queue.Queue[tuple[str, int, Any]] = queue.Queue()

    def work(position: int, download: _Download) -> None:
        events.put(("running", position, None))
        try:
            with downloads.timed(jobs[position][0]):
                payload = download()
            events.put(("done", position, payload))
        except Exception as e:  # noqa: BLE001 - any failure is that feed's error, not the fetch's
            events.put(("error", position, e))

    total_new = total_seen = 0
    with ThreadPoolExecutor(FETCH_WORKERS) as pool:
        for position, (_name, _labels, download) in jobs.items():
            pool.submit(work, position, download)
        remaining = len(jobs)
        while remaining:
            with timings.timed("waiting for downloads"):
                kind, position, payload = events.get()
            if kind == "running":
                with timings.timed("progress"):
                    set_progress(progress, position, "running")
                continue
            remaining -= 1
            name, labels, _download = jobs[position]
            if kind == "error":
                log.warning("  ERROR  %s: %s", name, payload)
                with timings.timed("errors"):
                    set_progress(progress, position, "error", detail=str(payload))
                    record_feed_error(conn, name, str(payload))
                continue
            with timings.timed("store"):
                new, seen = _store_fetched(conn, progress, position, name, labels, payload, hidden)
            total_new += len(new)
            total_seen += seen
    return total_new, total_seen


PERSONAL_CHOICE = "personal"  # a fetch's choice of every personal feed and connector at once (they aren't named)


def fetch_choices(conn: DB) -> list[FetchChoice]:
    """What a fetch can be limited to (Admin > Fetch): feeds.txt's feeds and the public connectors, each
    with its language (its own, else its source's from the last fetch) and country; then PERSONAL_CHOICE."""
    disabled, status = disabled_feeds(conn), feed_status(conn)
    languages = {r["source"]: r["language"] for r in conn.execute("SELECT source, language FROM pnit_source_languages ORDER BY language")}
    language = lambda key, own="": own or languages.get(status.get(key, ("", ""))[0], "")
    choices: list[FetchChoice] = [{"key": f.url, "name": f.name or f.url, "language": language(f.url, f.language), "country": f.country,
                                   "disabled": f.url in disabled} for f in read_feeds_file()]
    choices += [{"key": n, "name": n, "language": language(n), "country": API_CONNECTOR_COUNTRIES.get(n, ""), "disabled": n in disabled}
                for n in PUBLIC_CONNECTORS if n in API_CONNECTORS]
    return [*choices, {"key": PERSONAL_CHOICE, "name": "Every personal feed and source", "language": "", "country": "", "disabled": False}]


def _entries(conn: DB, only: Collection[str] | None, users: DB | None = None) -> tuple[list[_Entry], set[str], dict[str, str]]:
    """What a fetch of every feed, or only those keyed in only (see fetch_choices), goes through: the
    entries, those unnamed in progress, and the skipped ones' (no key) variables (see _connector_entries).
    users: the database with the users' personal feeds and sources, if not conn."""
    disabled = disabled_feeds(conn)
    entries, hidden = _feed_entries(users or conn, disabled)
    connectors, hidden_connectors, skipped = _connector_entries(users or conn, disabled)
    entries += connectors
    hidden |= hidden_connectors
    if only is not None:
        entries = [e for e in entries if e[0] in only or (PERSONAL_CHOICE in only and e[0] in hidden)]
    return entries, hidden, skipped


def recent_feeds(conn: DB, only: Collection[str] | None, cooldown: int, users: DB | None = None) -> tuple[dict[str, int], bool]:
    """Of what a fetch of only (see _entries) would download, those fetched less than cooldown seconds
    ago (pnit_feed_status.fetched_at): key -> when; and whether that's all of them (and there are some)."""
    keys = [e[0] for e in _entries(conn, only, users)[0] if e[3]]
    at = {r["feed"]: r["fetched_at"] for r in conn.execute("SELECT feed, fetched_at FROM pnit_feed_status WHERE fetched_at > ?",
                                                             (int(time.time()) - cooldown,))}
    recent = {k: at[k] for k in keys if k in at}
    return recent, bool(keys) and len(recent) == len(keys)


def fetch_all(conn: DB, username: str, only: Collection[str] | None = None, recent: Mapping[str, int] | None = None,
              prod: DB | None = None, timings: Timings | None = None, downloads: Timings | None = None) -> tuple[int, int]:
    """Fetch every feed and keyed API connector, or only those keyed in only (see fetch_choices), but
    those in recent (see recent_feeds), store new stories, and record the fetch in pnit_fetches as
    started by username. Returns (new, already seen).
    prod, when the stories go to the fetch database: production, whose users' personal feeds and sources are
    fetched too, and where the progress and the fetch's record go as well (the site shows them).
    Downloads run on FETCH_WORKERS threads; only this thread touches conn and prod.
    timings and downloads, when given, gather where the time went (see _run_jobs)."""
    timings = timings if timings is not None else Timings()
    downloads = downloads if downloads is not None else Timings()
    progress = prod or conn
    with timings.timed("setup"):
        entries, hidden, skipped = _entries(conn, only, prod)
        # Meatiest first (by items on the last fetch); never-fetched and skipped ones last, in file order.
        sizes = feed_sizes(conn)
        entries.sort(key=lambda e: -sizes.get(e[0], -1) if e[3] else 1)
        start_progress(progress, [e[1] for e in entries])
        jobs = _jobs(progress, entries, skipped, recent or {})
    total_new, total_seen = _run_jobs(conn, progress, jobs, hidden, timings, downloads)

    with timings.timed("record"):
        for db in {id(conn): conn, id(progress): progress}.values():
            record_fetch(db, username, total_new)
    return total_new, total_seen


def record_fetch(conn: DB, username: str, added: int) -> None:
    """A fetch finished, now, by username, adding added stories (pnit_fetches: last_fetch)."""
    conn.execute("INSERT INTO pnit_fetches (fetched_at, username, added) VALUES (?, ?, ?)", (int(time.time()), username, added))
    conn.commit()


def downloads_report(downloads: Timings, slowest: int = 5) -> str:
    """The downloads' time on their worker threads (it overlaps, so it isn't a share of the run): in all, and the slowest."""
    total = sum(downloads.seconds.values())
    lines = [f"Downloads: {len(downloads.seconds)} on {FETCH_WORKERS} threads, {total:.1f} thread-seconds in all; slowest:"]
    lines += [f"  {secs:8.1f}s  {feed}" for feed, secs in sorted(downloads.seconds.items(), key=lambda kv: -kv[1])[:slowest]]
    return "\n".join(lines)


def feed_sizes(conn: DB) -> dict[str, int]:
    """Feed URL or connector name -> items it returned on its last fetch."""
    return {r["feed"]: r["items"] for r in conn.execute("SELECT feed, items FROM pnit_feed_sizes")}


def record_feed_size(conn: DB, feed: str, items: int) -> None:
    conn.execute(
        "INSERT INTO pnit_feed_sizes (feed, items) VALUES (?, ?) ON CONFLICT (feed) DO UPDATE SET items = excluded.items",
        (feed, items),
    )
    conn.commit()


def record_feed_source(conn: DB, feed: str, source: str) -> None:
    """A feed or connector fetched without error, now; its stories carry this source name."""
    conn.execute(
        "INSERT INTO pnit_feed_status (feed, source, error, fetched_at) VALUES (?, ?, '', ?)"
        " ON CONFLICT (feed) DO UPDATE SET source = excluded.source, error = '', fetched_at = excluded.fetched_at",
        (feed, source, int(time.time())),
    )
    conn.commit()


def record_feed_error(conn: DB, feed: str, error: str) -> None:
    """A feed or connector tried now, and failed."""
    conn.execute(
        "INSERT INTO pnit_feed_status (feed, source, error, fetched_at) VALUES (?, '', ?, ?)"
        " ON CONFLICT (feed) DO UPDATE SET error = excluded.error, fetched_at = excluded.fetched_at",
        (feed, error, int(time.time())),
    )
    conn.commit()


def disabled_feeds(conn: DB) -> set[str]:
    """Feed URLs and connector names that are disabled: fetch skips them and the source
    lists leave them out (see set_feed_disabled)."""
    return {r["feed"] for r in conn.execute("SELECT feed FROM pnit_feed_status WHERE disabled = 1")}


def set_feed_disabled(conn: DB, feed: str, disabled: bool) -> None:
    conn.execute(
        "INSERT INTO pnit_feed_status (feed, source, error, disabled) VALUES (?, '', '', ?)"
        " ON CONFLICT (feed) DO UPDATE SET disabled = excluded.disabled",
        (feed, int(disabled)),
    )
    conn.commit()


def feed_status(conn: DB) -> dict[str, tuple[str, str]]:
    """Feed URL or connector name -> (source name, error) from its last fetch."""
    return {r["feed"]: (r["source"], r["error"]) for r in conn.execute("SELECT feed, source, error FROM pnit_feed_status")}


def all_sources(conn: DB, viewer: str | None = None) -> list[SourceInfo]:
    """Every source with stories plus every configured feed and connector, even those with
    none yet: {source, count, language, labels, my_labels, site, error, country} (labels: everyone's;
    my_labels: the viewer's, see my_source_labels). error is the last
    fetch's error of a feed or connector behind the source, '' if none; country comes from
    feeds.txt or API_CONNECTOR_COUNTRIES, '' if none. A feed or connector never fetched is
    named by its name in feeds.txt or API_CONNECTORS, else its URL. viewer: see query_documents;
    a viewer's personal feeds are listed too."""
    langs, labels, sites, status = source_languages(conn), source_labels(conn), source_sites(conn), feed_status(conn)
    raw_about = source_about(conn)
    about = {s: tidy_about(s, a) for s, a in raw_about.items()}
    found: dict[str, dict] = {
        s: {"source": s, "count": n, "language": langs.get(s, ""), "labels": labels.get(s, []),
            "site": sites.get(s, ""), "error": "", "country": "",
            "short": short_about(about.get(s, "")), "description": about.get(s, ""), "described": s in raw_about}
        for s, n in list_sources(conn, viewer)
    }
    configured = [(f.url, f.name, f.language, f.labels, f.country) for f in read_feeds_file()]
    if viewer:
        configured += [(personal_feed_key(viewer, f.url), f.name, "", (), "") for f in user_feeds(conn, viewer)]
    owners = connector_owners(conn)
    configured += [
        (name, connector_source(name), "en", (), API_CONNECTOR_COUNTRIES.get(name, ""))
        for name in API_CONNECTORS
        if name in PUBLIC_CONNECTORS or (viewer and owners.get(name) == viewer)
    ]
    disabled = disabled_feeds(conn)
    for key, name, language, feed_labels, country in configured:
        if key in disabled:
            continue
        source, error = status.get(key, ("", ""))
        source = source or name or key
        entry = found.setdefault(source, {"source": source, "count": 0, "language": language,
                                          "labels": list(feed_labels), "site": "", "error": "", "country": "",
                                          "short": "", "description": "", "described": False})
        entry["error"] = entry["error"] or error
        entry["country"] = entry["country"] or country
    mine = my_source_labels(conn, viewer) if viewer else labels
    for entry in found.values():  # the viewer's: everyone's with their own changes (a source never fetched: its feed's)
        entry["my_labels"] = mine.get(entry["source"], []) if entry["source"] in labels or entry["source"] in mine else list(entry["labels"])
    return sorted(found.values(), key=lambda e: (e["source"].lower(), e["source"]))


def clear_progress(conn: DB) -> None:
    """Forget the last fetch's progress, as a new one starts (it reads as 0% until start_progress)."""
    conn.execute("DELETE FROM pnit_fetch_progress")
    conn.commit()


def start_progress(conn: DB, names: list[str]) -> None:
    """Reset the progress table to these feeds and connectors, all pending."""
    conn.execute("DELETE FROM pnit_fetch_progress")
    conn.executemany(
        "INSERT INTO pnit_fetch_progress (position, name, status, added, seen, detail) VALUES (?, ?, 'pending', 0, 0, '')",
        [(i, n) for i, n in enumerate(names)],
    )
    conn.commit()


def set_progress(conn: DB, position: int, status: str, added: int = 0, seen: int = 0, detail: str = "", name: str = "") -> None:
    """Record one feed's status; name, when given, replaces its URL with the source's name."""
    conn.execute(
        "UPDATE pnit_fetch_progress SET status = ?, added = ?, seen = ?, detail = ? WHERE position = ?",
        (status, added, seen, detail, position),
    )
    if name:
        conn.execute("UPDATE pnit_fetch_progress SET name = ? WHERE position = ?", (name, position))
    conn.commit()


def set_progresses(conn: DB, rows: Sequence[tuple[int, str, int, int, str, str]]) -> None:
    """Several feeds' status at once (position, status, added, seen, detail, name; name "": kept), in one commit."""
    conn.executemany(
        "UPDATE pnit_fetch_progress SET status = ?, added = ?, seen = ?, detail = ?,"
        " name = CASE WHEN ? = '' THEN name ELSE ? END WHERE position = ?",
        [(status, added, seen, detail, name, name, position) for position, status, added, seen, detail, name in rows],
    )
    conn.commit()


def fetch_percent(conn: DB) -> int:
    """How much of the latest fetch is finished: feeds and connectors done, failed or skipped,
    as a whole percentage of all of them."""
    rows = [r["status"] for r in conn.execute("SELECT status FROM pnit_fetch_progress")]
    finished = sum(status in ("done", "error", "skipped") for status in rows)
    return finished * 100 // len(rows) if rows else 0


def fetch_progress(conn: DB) -> list[FetchItem]:
    rows = conn.execute("SELECT name, status, added, seen, detail FROM pnit_fetch_progress ORDER BY position")
    return [{"name": r["name"], "status": r["status"], "added": r["added"], "seen": r["seen"], "detail": r["detail"]} for r in rows]


def last_fetch(conn: DB) -> int | None:
    """Unix time of the last completed fetch, or None."""
    return conn.execute("SELECT MAX(fetched_at) AS t FROM pnit_fetches").fetchone()["t"]


PIPELINE_USER = "pipeline"  # who holds the fetch lock while the pipeline fetches for good (pnitlib/roundrobin.py)
FETCH_COOLDOWN = 60  # seconds after a feed is fetched before a requested fetch fetches it again
FETCH_LOCK_TTL = 60 * 60  # a lock older than this was left by a fetch that died


def _this_process() -> str:
    """Which process holds a lock: host:pid."""
    return f"{socket.gethostname()}:{os.getpid()}"


def _process_gone(owner: str) -> bool:
    """True if owner (host:pid) is a process on this host that no longer exists. A process on
    another host can't be checked, so it counts as alive (its lock waits out FETCH_LOCK_TTL)."""
    host, _, pid = owner.rpartition(":")
    if host != socket.gethostname() or not pid.isdigit():
        return False
    try:
        os.kill(int(pid), 0)  # signal 0: only checks that the process exists
    except ProcessLookupError:
        return True
    except PermissionError:
        return False  # exists, but belongs to another user
    return False


def _drop_abandoned_fetch_lock(conn: DB) -> None:
    """Release a fetch lock whose process died (a server restarted or killed mid-fetch), so the
    lock doesn't hold off fetches and show "Fetching" until it expires."""
    for r in conn.execute("SELECT owner FROM pnit_fetch_lock WHERE name = 'fetch'").fetchall():
        if r["owner"] and _process_gone(r["owner"]):
            log.warning("Releasing the fetch lock of %s, which no longer exists.", r["owner"])
            conn.execute("DELETE FROM pnit_fetch_lock WHERE name = 'fetch' AND owner = ?", (r["owner"],))
            conn.commit()


def acquire_fetch_lock(conn: DB, username: str) -> bool:
    """Take the database-wide fetch lock, so fetches never overlap across processes.
    False if another fetch holds it."""
    now = int(time.time())
    conn.execute("DELETE FROM pnit_fetch_lock WHERE acquired_at < ?", (now - FETCH_LOCK_TTL,))
    conn.commit()
    _drop_abandoned_fetch_lock(conn)
    cur = conn.execute(
        "INSERT INTO pnit_fetch_lock (name, username, acquired_at, owner) VALUES ('fetch', ?, ?, ?) ON CONFLICT (name) DO NOTHING",
        (username, now, _this_process()),
    )
    conn.commit()
    return cur.rowcount == 1


def refresh_fetch_lock(conn: DB) -> None:
    """Keep this process's fetch lock from expiring (FETCH_LOCK_TTL): one that fetches for good refreshes it."""
    conn.execute("UPDATE pnit_fetch_lock SET acquired_at = ? WHERE name = 'fetch' AND owner = ?",
                 (int(time.time()), _this_process()))
    conn.commit()


def release_fetch_lock(conn: DB) -> None:
    conn.execute("DELETE FROM pnit_fetch_lock WHERE name = 'fetch'")
    conn.commit()


def fetch_lock_holder(conn: DB) -> Row | None:
    """The live lock row (username, acquired_at), or None when no fetch is running."""
    _drop_abandoned_fetch_lock(conn)
    return conn.execute(
        "SELECT username, acquired_at FROM pnit_fetch_lock WHERE acquired_at >= ?", (int(time.time()) - FETCH_LOCK_TTL,)
    ).fetchone()


def request_fetch(conn: DB, username: str, feeds: Collection[str] = ()) -> None:
    """Ask for a fetch of feeds (keys, see fetch_choices; none: every feed), for the fetcher to take
    (take_requests). The same user asking twice in a second keeps the later choice."""
    conn.execute(
        "INSERT INTO pnit_fetch_requests (requested_at, requested_by, feeds) VALUES (?, ?, ?)"
        " ON CONFLICT (requested_at, requested_by) DO UPDATE SET feeds = excluded.feeds",
        (int(time.time()), username, "\n".join(sorted(feeds))),
    )
    conn.commit()


def oldest_request(conn: DB) -> Row | None:
    """The oldest fetch request not taken yet (requested_at, requested_by, feeds), or None."""
    return conn.execute("SELECT requested_at, requested_by, feeds FROM pnit_fetch_requests"
                        " ORDER BY requested_at LIMIT 1").fetchone()


def waiting_request(conn: DB) -> int | None:
    """Unix time of the oldest fetch request not taken yet, or None."""
    r = oldest_request(conn)
    return r["requested_at"] if r else None


def take_requests(conn: DB) -> tuple[str, set[str] | None] | None:
    """Take every waiting fetch request, as one: (who asked first, the feeds asked for, None for every
    feed); None if none is waiting."""
    rows = conn.execute("SELECT requested_at, requested_by, feeds FROM pnit_fetch_requests ORDER BY requested_at").fetchall()
    if not rows:
        return None
    conn.executemany("DELETE FROM pnit_fetch_requests WHERE requested_at = ? AND requested_by = ?",
                     [(r["requested_at"], r["requested_by"]) for r in rows])
    conn.commit()
    feeds: set[str] | None = set()
    for r in rows:
        if not r["feeds"]:
            feeds = None
            break
        feeds.update(r["feeds"].split("\n"))
    return rows[0]["requested_by"], feeds

"""``pnit pipeline``: fetch, enrich and copy to production for good, each on a thread of its own, so a story fetched
reaches the site within minutes rather than after the whole hour's fetch, enrich and copy.

- Fetch (pnitlib/roundrobin.py): every feed and connector once an hour, spread over it; a fetch asked for on the site
  goes ahead. Into the fetch database (PNIT_FETCH_DATABASE_URL); the new stories' ids go on the enrich queue.
- Enrich: the models loaded once. Each pass takes the queued stories first, then any other the database queue has
  (stories marked for redo, a new ENRICH_VERSION, or ids the full queue dropped); with none, readers' translations.
  The older stories' backfills (links, word counts, labels) and the common words, hourly.
- Copy: every COPY_EVERY seconds, what changed in the fetch database since the last copy, into production, the app's
  database (PNIT_APP_DATABASE_URL); once a day (PNIT_PIPELINE_FULL_HOUR, default 05) both databases pruned to the last
  PRUNE_DAYS days, then every row copied, then the vacuum.

Each thread says how its hour went (stories, where the time went). A thread's failure (a database gone) is logged
and the thread starts again after RETRY_WAIT; SIGTERM, SIGHUP or Ctrl-C stops them all, the enricher giving back its
claims."""

from __future__ import annotations

import argparse
import logging
import os
import queue
import secrets
import signal
import socket
import sys
import threading
import time
from collections.abc import Callable
from datetime import date, datetime

from entities.lemmas import Lemmas
from entities.names import Finder
from entities.resolve import NAMES_DIR, Names
from entities.translations import recent_finder

from commands.prune import prune_old
from commands.sync import Source, StepTimes, last_synced, sync_once
from pnitlib.classify import classify_backlog
from pnitlib.db import DB, Row
from pnitlib.enrich import (
    ENRICH_CLAIM_TTL,
    Timings,
    claim_stories,
    enrich_pending_sql,
    release_claims,
    timing_report,
)
from pnitlib.fetching import record_fetch
from pnitlib.migrations import APP_DB_ENV, FETCH_DB_ENV, connect
from pnitlib.progress import configure_logging
from pnitlib.roundrobin import PIPELINE_USER, RoundRobin
from pnitlib.stage import StageLog

from .__main__ import (
    ENRICH_PASS,
    POLL,
    _enrich_finder,
    _take,
    backfill,
    enrich_pass,
    enrich_translations,
)

log = logging.getLogger("pnit")

QUEUE_SIZE = 20 * ENRICH_PASS  # story ids waiting for enrich; more are dropped, for the database queue to give
COPY_EVERY = 5 * 60  # seconds from one copy's start to the next's
HOURLY = 60 * 60  # seconds between a thread's reports, and enrich's backfills
RETRY_WAIT = 60  # seconds before a failed thread starts again
FULL_HOUR = "05"  # the hour of the day's full copy (PNIT_PIPELINE_FULL_HOUR)
# Days of stories both databases keep (liked ones are kept longer): each is pruned before the day's full copy.
# Both, since the full copy adds every story production lacks: pruning only production would be undone.
PRUNE_DAYS = 15


def _forever(name: str, stop: threading.Event, body: Callable[[threading.Event], None]) -> Callable[[], None]:
    """A thread's target: body until stop is set; when it fails, logged and run again after RETRY_WAIT."""
    def run() -> None:
        while not stop.is_set():
            try:
                body(stop)
            except Exception:
                log.exception("%s failed; starting again in %d s.", name, RETRY_WAIT)
                stop.wait(RETRY_WAIT)
    return run


def enqueue(q: queue.Queue[str]) -> Callable[[list[str]], None]:
    """on_new for the fetch thread: each new story's id on the enrich queue, or dropped when it's full (the database
    queue still has it, for enrich to take when the queue's are done)."""
    def put(ids: list[str]) -> None:
        for story in ids:
            try:
                q.put_nowait(story)
            except queue.Full:
                return
    return put


def _fetch(fetch_url: str, prod_url: str, on_new: Callable[[list[str]], None], stage_log: StageLog,
           ) -> Callable[[threading.Event], None]:
    def body(stop: threading.Event) -> None:
        conn, prod = connect(fetch_url), connect(prod_url)
        try:
            RoundRobin(conn, prod, on_new, Timings(), Timings(), stage_log=stage_log).run(stop)
        finally:
            conn.close()
            prod.close()
    return body


def _pending(conn: DB, ids: list[str]) -> list[Row]:
    """Those of ids still waiting for enrich, as _take's rows."""
    rows: list[Row] = []
    for i in range(0, len(ids), 500):
        part = ids[i:i + 500]
        rows += conn.execute(f"SELECT d.id, d.title, d.body, d.language, d.words FROM pnit_documents d"
                             f" WHERE d.id IN ({', '.join('?' * len(part))}) AND {enrich_pending_sql('d')}", part).fetchall()
    return rows


def take(q: queue.Queue[str], conn: DB, run: str, lemmas: Lemmas | None, wait: float) -> list[Row]:
    """Up to ENRICH_PASS stories for a pass, claimed: the queued ones (waiting up to wait seconds for the first), then
    the database queue's."""
    ids: list[str] = []
    try:
        ids.append(q.get(timeout=wait) if wait > 0 else q.get_nowait())
        while len(ids) < ENRICH_PASS:
            ids.append(q.get_nowait())
    except queue.Empty:
        pass
    queued = _pending(conn, list(dict.fromkeys(ids)))
    mine = claim_stories(conn, run, [r["id"] for r in queued])
    batch = [r for r in queued if r["id"] in mine]
    if len(batch) < ENRICH_PASS:  # those claimed already aren't in the database queue
        batch += _take(conn, run, ENRICH_PASS - len(batch), False, None, lemmas)[0]
    return batch


def set_common(finder: Finder, common: dict[str, set[str]]) -> None:
    """Each language's common words, for finder (and, of a BothFinder, both of its finders)."""
    for f in (finder, getattr(finder, "spacy", None), getattr(finder, "gliner", None)):
        if f is not None:
            f.common = common


def _enrich(fetch_url: str, names_dir: str, q: queue.Queue[str], fatal: threading.Event, stage_log: StageLog,
            ) -> Callable[[threading.Event], None]:
    def body(stop: threading.Event) -> None:
        conn = connect(fetch_url)
        names = Names(names_dir)
        run = f"{socket.gethostname()}:{os.getpid()}:{secrets.token_hex(4)}"
        try:
            finder = _enrich_finder(conn)
            if finder is None:  # why, printed: no GPU for GLiNER
                fatal.set()
                stop.set()
                return
            lemmas = Lemmas()
            timings, began, stories = Timings(), time.monotonic(), 0
            backfilled = float("-inf")
            wait = 0.0  # none while there's work: the database queue may have more
            while not stop.is_set():
                if time.monotonic() - backfilled >= HOURLY:
                    backfill(conn, names, timings, log.info)
                    set_common(finder, recent_finder(conn).common)
                    backfilled = time.monotonic()
                with timings.timed("waiting"):
                    batch = take(q, conn, run, lemmas, wait)
                if batch:
                    began, started = time.time(), time.monotonic()
                    enrich_pass(conn, names, finder, lemmas, timings, run, batch)
                    stage_log.add("enrich", began, time.monotonic() - started, len(batch))
                    stories += len(batch)
                    wait = 0.0
                else:
                    with timings.timed("translations"):
                        done = enrich_translations(conn, names, finder, lemmas=lemmas)
                    with timings.timed("labels"):  # a story translated since: its labels again
                        done = done or classify_backlog(conn)[0]
                    wait = 0.0 if done else POLL
                    conn.rollback()  # no transaction left open while waiting: it would hold back the vacuum
                if time.monotonic() - began >= HOURLY:
                    wall = time.monotonic() - began
                    log.info("Enriched %d stories in the last hour (%.1f a second while busy).", stories,
                             stories / max(1e-9, wall - timings.seconds.get("waiting", 0.0)))
                    for line in timing_report(timings, wall).split("\n"):
                        log.info("%s", line)
                    timings, began, stories = Timings(), time.monotonic(), 0
        finally:
            try:
                conn.rollback()
                release_claims(conn, run)
            except Exception as e:  # noqa: BLE001 - the database may be gone; the claims expire anyway
                log.warning("Couldn't give back the enricher's stories (%s); they're free again in %d minutes.",
                            e, ENRICH_CLAIM_TTL // 60)
            names.close()
            conn.close()
    return body


def full_due(now: datetime, last_full: date | None, hour: str) -> bool:
    """Whether the day's full copy is due: in its hour, and not yet today."""
    return now.strftime("%H") == hour and last_full != now.date()


def prune_both(fetch_db: DB, prod: DB, days: int = PRUNE_DAYS) -> None:
    """Prune the fetch database, then production, to the last days (see prune_old), logging what went."""
    for name, conn in (("the fetch database", fetch_db), ("production", prod)):
        started = time.monotonic()
        counts, liked = prune_old(conn, days)
        log.info("Pruned %s to %d days: %d stories (%d rows in all; %d old liked ones kept) in %.1f s.", name, days,
                 counts["pnit_documents"], sum(counts.values()), liked, time.monotonic() - started)


def _copy(fetch_url: str, prod_url: str, hour: str, stage_log: StageLog) -> Callable[[threading.Event], None]:
    """Copies, each with the stages' pieces of work since the last (stage_log) into production, for the site."""
    def body(stop: threading.Event) -> None:
        source, prod = Source(fetch_url), connect(prod_url)
        last_full: date | None = None
        hourly, began, copied = StepTimes(), time.monotonic(), 0
        try:
            while not stop.is_set():
                last = last_synced(prod, source.target) or 0
                if stop.wait(max(0.0, last + COPY_EVERY - time.time())):
                    return
                full = full_due(datetime.now(), last_full, hour)
                if full:
                    fetch_conn = connect(fetch_url)
                    try:
                        prune_both(fetch_conn, prod)
                    finally:
                        fetch_conn.close()
                times = StepTimes()
                began, started = time.time(), time.monotonic()
                counts, _since = sync_once(source, prod, lambda *_: None, times, full=full, vacuum=full)
                if full:
                    last_full = datetime.now().date()
                changed, added = counts["pnit_documents"]
                stage_log.add("copy", began, time.monotonic() - started, changed)
                stage_log.flush(prod)
                copied += changed
                log.info("Copied %d changed stories (%d added or brought up to date) in %.1f s.",
                         changed, added, time.monotonic() - started)
                if added:  # the site's "last fetch": new stories are there
                    record_fetch(prod, PIPELINE_USER, added)
                for step, secs in times.seconds.items():
                    hourly.add(step, secs)
                if time.monotonic() - began >= HOURLY:
                    log.info("Copied %d changed stories in the last hour. Where the time went:", copied)
                    for line in hourly.lines():
                        log.info("%s", line)
                    hourly, began, copied = StepTimes(), time.monotonic(), 0
        finally:
            source.close()
            prod.close()
    return body


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="pnit pipeline", description="Fetch, enrich and copy to production, for good")
    p.add_argument("--names-dir", default=NAMES_DIR, help=f"The names tables (default {NAMES_DIR})")
    args = p.parse_args(argv)
    configure_logging("pipeline")
    fetch_url, prod = os.environ.get(FETCH_DB_ENV, ""), os.environ.get(APP_DB_ENV, "")
    if not fetch_url or not prod:
        print(f"pnit pipeline needs {FETCH_DB_ENV} (the fetch database) and {APP_DB_ENV} (production, the app's database).",
              file=sys.stderr)
        return 2
    stop, fatal = threading.Event(), threading.Event()

    def stopping(_signum: int, _frame: object) -> None:
        stop.set()
    for s in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT):
        signal.signal(s, stopping)
    q: queue.Queue[str] = queue.Queue(QUEUE_SIZE)
    stage_log = StageLog()  # each stage's pieces of work, for the site: the copy writes them into production
    threads = [threading.Thread(target=_forever(name, stop, body), name=name) for name, body in (
        ("fetch", _fetch(fetch_url, prod, enqueue(q), stage_log)),
        ("enrich", _enrich(fetch_url, args.names_dir, q, fatal, stage_log)),
        ("copy", _copy(fetch_url, prod, os.environ.get("PNIT_PIPELINE_FULL_HOUR", FULL_HOUR), stage_log)),
    )]
    for t in threads:
        t.start()
    while any(t.is_alive() for t in threads):
        for t in threads:
            t.join(1.0)
    log.info("Pipeline stopped.")
    return 1 if fatal.is_set() else 0


if __name__ == "__main__":
    sys.exit(main())

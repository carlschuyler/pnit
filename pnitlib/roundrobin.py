"""Fetching for good: every feed and connector once an hour, one at a time, spread over the hour (a round), rather than
all at once. A fetch asked for on the site (Admin > Fetch) goes ahead of the round. Downloads run on worker threads, so
a slow feed doesn't hold up the next; only the thread running the round touches the databases. The new stories' ids go
to on_new as they're stored (the pipeline's enrich queue)."""

from __future__ import annotations

import logging
import queue
import threading
import time
from collections.abc import Callable, Collection
from concurrent.futures import ThreadPoolExecutor
from typing import Any

from pnitlib.db import DB
from pnitlib.enrich import Timings, timing_report
from pnitlib.fetching import (
    FETCH_COOLDOWN,
    FETCH_WORKERS,
    PERSONAL_CHOICE,
    PIPELINE_USER,
    _Download,
    _entries,
    _jobs,
    _store_fetched,
    _this_process,
    acquire_fetch_lock,
    downloads_report,
    record_feed_error,
    record_fetch,
    refresh_fetch_lock,
    release_fetch_lock,
    set_progresses,
    start_progress,
    take_requests,
)
from pnitlib.stage import StageLog

log = logging.getLogger("pnit")

ROUND = 3600  # seconds a round takes: each feed and connector is fetched once in it
REQUEST_POLL = 10  # seconds between looks for a fetch asked for on the site (and refreshes of the fetch lock)
STOP_CHECK = 1.0  # seconds at most between looks at whether to stop
PROGRESS_EVERY = 5.0  # seconds between writes of the feeds' status to production (each a round trip or more)
_Job = tuple[str, Any, _Download]  # (key, labels, download)


class RoundRobin:
    """The rounds, fetched into conn (the fetch database) for prod's users (their personal feeds and sources) and shown in
    prod's progress (pnit_fetch_progress: this round's feeds), the feeds whose status changed written together every
    PROGRESS_EVERY seconds rather than as each changes. Each feed's download and store go in stage_log, when given,
    as a piece of the fetch stage. clock and the pool are for tests."""

    def __init__(self, conn: DB, prod: DB, on_new: Callable[[list[str]], None], timings: Timings, downloads: Timings,
                 round_seconds: float = ROUND, clock: Callable[[], float] = time.time, workers: int = FETCH_WORKERS,
                 stage_log: StageLog | None = None) -> None:
        self.conn, self.prod, self.on_new, self.stage_log = conn, prod, on_new, stage_log
        self.timings, self.downloads = timings, downloads
        self.round_seconds, self.clock = round_seconds, clock
        self.pool = ThreadPoolExecutor(workers, thread_name_prefix="download")
        self.events: queue.Queue[tuple[str, int | None, str, Any]] = queue.Queue()
        self.jobs: dict[int, _Job] = {}  # this round's: position in progress -> job
        self.order: list[int] = []  # the positions, in the round's order
        self.hidden: set[str] = set()  # unnamed in progress (personal)
        self.next = 0  # of order: the next to fetch
        self.started = 0.0  # when this round started
        self.in_flight = 0
        self.added = 0  # stories this round
        self.checked = float("-inf")  # when requests were last looked for
        self.progress: dict[int, tuple[str, int, int, str, str]] = {}  # position -> its status not written yet
        self.written = float("-inf")  # when progress was last written

    def start_round(self) -> None:
        """Every feed and connector there is now (new personal ones join), all pending in progress."""
        with self.timings.timed("setup"):
            entries, self.hidden, skipped = _entries(self.conn, None, self.prod)
            start_progress(self.prod, [e[1] for e in entries])
            self.progress.clear()  # the last round's positions
            self.jobs = _jobs(self.prod, entries, skipped, {})
        self.order, self.next, self.added = sorted(self.jobs), 0, 0
        self.started = self.clock()
        log.info("A round of %d feeds and connectors, one every %.1f s.", len(self.order), self.interval())

    def report(self) -> None:
        """The round's stories and where its time went (then forgotten, for the next round's)."""
        wall = self.clock() - self.started
        log.info("The round fetched %d new stories from %d feeds and connectors.", self.added, len(self.order))
        for line in (timing_report(self.timings, wall) + "\n" + downloads_report(self.downloads)).split("\n"):
            log.info("%s", line)
        self.timings.seconds.clear()
        self.downloads.seconds.clear()

    def interval(self) -> float:
        return self.round_seconds / max(1, len(self.order))

    def due(self) -> float:
        """When the next of the round is to be fetched (the round's end once all are)."""
        return self.started + self.interval() * self.next if self.next < len(self.order) else self.started + self.round_seconds

    def _submit(self, position: int | None, job: _Job) -> None:
        key, _labels, download = job

        def work() -> None:
            self.events.put(("running", position, key, job))
            try:
                began, started = time.time(), time.monotonic()
                with self.downloads.timed(key):
                    payload = download()
                self.events.put(("done", position, key, (job, payload, began, time.monotonic() - started)))
            except Exception as e:  # noqa: BLE001 - any failure is that feed's error, not the round's
                self.events.put(("error", position, key, e))

        self.in_flight += 1
        self.pool.submit(work)

    def requested(self) -> None:
        """Fetches asked for on the site, now: those of the round's feeds (all, for every feed) not fetched in the
        last FETCH_COOLDOWN seconds. A feed the round doesn't have yet (just added) waits for the next round."""
        taken = take_requests(self.prod)
        if taken is None:
            return
        by, feeds = taken
        recent = self._recent()
        chosen = [p for p, (key, *_rest) in self.jobs.items()
                  if (feeds is None or key in feeds or (PERSONAL_CHOICE in feeds and key in self.hidden)) and key not in recent]
        log.info("A fetch asked for by %s: %d feeds now, ahead of the round.", by, len(chosen))
        for position in chosen:
            self._submit(position, self.jobs[position])

    def _status(self, position: int | None, status: str, added: int = 0, seen: int = 0, detail: str = "",
                name: str = "") -> None:
        """A feed's status, for the next write of progress (write_progress); its latest replaces one not written."""
        if position is not None:
            self.progress[position] = (status, added, seen, detail, name)

    def write_progress(self) -> None:
        """The feeds whose status changed since the last write, into production's progress, in one commit."""
        self.written = self.clock()
        if not self.progress:
            return
        rows, self.progress = self.progress, {}
        with self.timings.timed("progress"):
            set_progresses(self.prod, [(p, *row) for p, row in sorted(rows.items())])

    def _recent(self) -> Collection[str]:
        since = int(self.clock()) - FETCH_COOLDOWN
        return {r["feed"] for r in self.conn.execute("SELECT feed FROM pnit_feed_status WHERE fetched_at > ?", (since,))}

    def handle(self, event: tuple[str, int | None, str, Any]) -> None:
        """A download's event, stored here."""
        kind, position, key, payload = event
        if kind == "running":
            self._status(position, "running")
            return
        self.in_flight -= 1
        if kind == "error":
            log.warning("  ERROR  %s: %s", key, payload)
            self._status(position, "error", detail=str(payload))
            with self.timings.timed("errors"):
                record_feed_error(self.conn, key, str(payload))
            return
        (key, labels, _download), fetched, began, took = payload
        stored = time.monotonic()
        with self.timings.timed("store"):
            new, seen = _store_fetched(self.conn, self.prod, None, key, labels, fetched, self.hidden)
        self._status(position, "done", len(new), seen, name="" if key in self.hidden else fetched[1])
        if self.stage_log is not None:
            self.stage_log.add("fetch", began, took + time.monotonic() - stored, len(new))
        self.added += len(new)
        if new:
            self.on_new(new)

    def step(self) -> float:
        """Whatever is due now: requests (every REQUEST_POLL), the round's next feeds, a new round once this one's
        time is up and its downloads are in. Returns the seconds until something is due again."""
        now = self.clock()
        if now - self.checked >= REQUEST_POLL:
            self.checked = now
            with self.timings.timed("requests"):
                refresh_fetch_lock(self.conn)
                refresh_fetch_lock(self.prod)
                self.requested()
        while self.next < len(self.order) and self.due() <= now:
            position = self.order[self.next]
            self.next += 1
            self._submit(position, self.jobs[position])
        if now - self.written >= PROGRESS_EVERY:
            self.write_progress()
        over = self.next >= len(self.order) and now >= self.started + self.round_seconds
        if over and not self.in_flight:
            self.write_progress()  # the round's last, before the next round's start
            record_fetch(self.conn, PIPELINE_USER, self.added)
            self.report()
            self.start_round()
        elif over:  # its last downloads still going: their events wake the round
            return max(0.0, self.checked + REQUEST_POLL - self.clock())
        return max(0.0, min(self.due(), self.checked + REQUEST_POLL) - self.clock())

    def run(self, stop: threading.Event) -> None:
        """Rounds until stop is set, holding the fetch lock in both databases (waiting while another fetch has it)."""
        while not (acquire_fetch_lock(self.conn, PIPELINE_USER) and acquire_fetch_lock(self.prod, PIPELINE_USER)):
            release_fetch_lock_if_ours(self.conn)
            log.warning("Another fetch holds the fetch lock; trying again in a minute.")
            if stop.wait(60):
                return
        try:
            self.start_round()
            while not stop.is_set():
                wait = min(self.step(), STOP_CHECK)
                with self.timings.timed("waiting"):
                    try:
                        event = self.events.get(timeout=wait)
                    except queue.Empty:
                        continue
                self.handle(event)
                while True:
                    try:
                        self.handle(self.events.get_nowait())
                    except queue.Empty:
                        break
        finally:
            self.pool.shutdown(wait=False, cancel_futures=True)
            release_fetch_lock(self.prod)
            release_fetch_lock(self.conn)


def release_fetch_lock_if_ours(conn: DB) -> None:
    """Give back conn's fetch lock if this process took it (one database's, while the other's is held elsewhere)."""
    conn.execute("DELETE FROM pnit_fetch_lock WHERE name = 'fetch' AND owner = ?", (_this_process(),))
    conn.commit()

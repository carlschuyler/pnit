"""What a copy run by hand (`pnit sync`) is doing, for the site to show beside the fetch's progress: copying stories
to it. One row (pnit_pipeline_stage) in the database the site reads, which the copy writes into its target. A stage
not updated for STALE seconds is over (its run died): the site doesn't show it. The pipeline (`pnit pipeline`)
copies every few minutes and says nothing here: the indicator would come and go. pnit_pipeline_timings, the hourly
pipeline's stage timings, is no longer written.

What the pipeline's stages take instead: each piece of work (a feed fetched, an enrich pass, a copy, a vacuum) is a
row of pnit_stage_times, kept STAGE_TIMES_KEEP; the fetch page shows the last hour's averages (stage_stats). The
pipeline's threads add theirs to a StageLog, which its copy writes into production with each copy."""

from __future__ import annotations

import threading
import time

from pnitlib.db import DB

STALE = 15 * 60  # seconds without an update after which a stage isn't shown
EVERY = 5.0  # seconds between updates, at most (each is a round trip)
STAGES = ("enrich", "copy")


def set_stage(conn: DB, stage: str, done: int = 0, total: int = 0, detail: str = "") -> None:
    """The pipeline is at stage (enrich, copy), done of total (0, 0: not known yet), detail its words; or "": none."""
    now = int(time.time())
    conn.execute("INSERT INTO pnit_pipeline_stage (id, stage, done, total, detail, started_at, updated_at)"
                 " VALUES (1, ?, ?, ?, ?, ?, ?) ON CONFLICT (id) DO UPDATE SET"
                 " started_at = CASE WHEN pnit_pipeline_stage.stage = excluded.stage THEN pnit_pipeline_stage.started_at"
                 " ELSE excluded.started_at END,"
                 " stage = excluded.stage, done = excluded.done, total = excluded.total, detail = excluded.detail,"
                 " updated_at = excluded.updated_at", (stage, done, total, detail, now, now))
    conn.commit()


def clear_stage(conn: DB) -> None:
    set_stage(conn, "")


def current_stage(conn: DB) -> dict | None:
    """The stage the pipeline is at, as the API shows it (PipelineStage), or None: none, or its run stopped updating it."""
    r = conn.execute("SELECT stage, done, total, detail, started_at, updated_at FROM pnit_pipeline_stage WHERE id = 1").fetchone()
    if not r or r["stage"] not in STAGES or time.time() - r["updated_at"] > STALE:
        return None
    return {"name": r["stage"], "done": r["done"], "total": r["total"], "detail": r["detail"], "started_at": r["started_at"]}


class Reporter:
    """Updates a stage now and then (at most every EVERY seconds, but always the first and a finished one), so a
    progress callback can call it often. Errors writing it are dropped: the work matters, not its report."""

    def __init__(self, conn: DB | None, stage: str) -> None:
        self.conn, self.stage, self.last = conn, stage, float("-inf")  # the first is always written

    def __call__(self, done: int, total: int, detail: str = "") -> None:
        now = time.monotonic()
        if self.conn is None or (now - self.last < EVERY and done != total):
            return
        self.last = now
        try:
            set_stage(self.conn, self.stage, done, total, detail)
        except Exception:  # noqa: BLE001 - see above
            self.conn.rollback()


STAGE_TIMES_KEEP = 8 * 24 * 3600  # seconds pnit_stage_times keeps a row: a week's, and a day to spare
TIMED_STAGES = ("fetch", "enrich", "copy")  # a stage's rows: fetch, a feed or connector; enrich, a pass; copy, a copy
HOUR, DAY, WEEK = 3600, 24 * 3600, 7 * 24 * 3600


def record_stage(conn: DB, stage: str, started_at: float, seconds: float, stories: int = 0) -> None:
    """One piece of stage's work, now in pnit_stage_times."""
    conn.execute("INSERT INTO pnit_stage_times (stage, started_at, seconds, stories) VALUES (?, ?, ?, ?)",
                 (stage, int(started_at), seconds, stories))
    conn.commit()


class StageLog:
    """Pieces of work, added from any thread, kept till flush writes them (with the rows past STAGE_TIMES_KEEP gone)."""

    def __init__(self) -> None:
        self._rows: list[tuple[str, int, float, int]] = []
        self._lock = threading.Lock()

    def add(self, stage: str, started_at: float, seconds: float, stories: int = 0) -> None:
        with self._lock:
            self._rows.append((stage, int(started_at), seconds, stories))

    def flush(self, conn: DB) -> None:
        with self._lock:
            rows, self._rows = self._rows, []
        try:
            if rows:
                conn.executemany("INSERT INTO pnit_stage_times (stage, started_at, seconds, stories) VALUES (?, ?, ?, ?)", rows)
            conn.execute("DELETE FROM pnit_stage_times WHERE started_at < ?", (int(time.time()) - STAGE_TIMES_KEEP,))
            conn.commit()
        except Exception:
            with self._lock:  # for the next flush
                self._rows[:0] = rows
            raise


def stage_stats(conn: DB) -> dict:
    """The last hour's work per stage (PipelineStats): how many pieces, their average seconds, the stories they did,
    their seconds in all; and the vacuum: the last one, and the last day's and week's (count, average, min, max)."""
    now = int(time.time())
    hour = []
    for name in TIMED_STAGES:
        r = conn.execute("SELECT COUNT(*) AS n, AVG(seconds) AS average, SUM(stories) AS stories, SUM(seconds) AS busy"
                         " FROM pnit_stage_times WHERE stage = ? AND started_at >= ?", (name, now - HOUR)).fetchone()
        if r["n"]:
            hour.append({"name": name, "count": r["n"], "average": float(r["average"]), "stories": int(r["stories"] or 0),
                         "busy": float(r["busy"])})
    last = conn.execute("SELECT started_at, seconds FROM pnit_stage_times WHERE stage = 'vacuum'"
                        " ORDER BY started_at DESC LIMIT 1").fetchone()
    vacuum = None
    if last:
        windows = {}
        for label, span in (("day", DAY), ("week", WEEK)):
            r = conn.execute("SELECT COUNT(*) AS n, AVG(seconds) AS average, MIN(seconds) AS low, MAX(seconds) AS high"
                             " FROM pnit_stage_times WHERE stage = 'vacuum' AND started_at >= ?", (now - span,)).fetchone()
            windows[label] = ({"count": r["n"], "average": float(r["average"]), "min": float(r["low"]),
                               "max": float(r["high"])} if r["n"] else None)
        vacuum = {"last_at": last["started_at"], "last_seconds": float(last["seconds"]), **windows}
    return {"hour": hour, "vacuum": vacuum}

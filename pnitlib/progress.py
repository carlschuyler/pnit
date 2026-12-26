"""Console logging, and timing and progress lines for long database work (migrations, prune, sync)."""

from __future__ import annotations

import contextlib
import logging
import os
import re
import sys
import threading
import time
from typing import Any

from pnitlib.db import DB

log = logging.getLogger("pnit")


@contextlib.contextmanager
def _heartbeat(what: str, every: float = 15.0, watch: DB | None = None):
    """While the block runs, log every `every` seconds that `what` still is (a single statement,
    such as an index build, says nothing until it ends). Nothing when INFO isn't logged. Given a
    Postgres `watch`, each line adds how far its index build is, read on a second connection."""
    if not log.isEnabledFor(logging.INFO):
        yield
        return
    started, stop = time.monotonic(), threading.Event()

    def beat() -> None:
        watcher = None
        try:
            while not stop.wait(every):
                detail = ""
                if watch is not None and watch.postgres and watch.url:
                    try:
                        if watcher is None:
                            import psycopg
                            from psycopg.rows import dict_row

                            watcher = psycopg.connect(watch.url, autocommit=True, row_factory=dict_row)
                        detail = _index_progress(watcher, watch.conn.info.backend_pid)
                    except Exception:
                        log.debug("Can't read index progress", exc_info=True)
                log.info("  %s: still running%s, %ds so far", what, detail, time.monotonic() - started)
        finally:
            if watcher is not None:
                watcher.close()

    beater = threading.Thread(target=beat, daemon=True)
    beater.start()
    try:
        yield
    finally:
        stop.set()
        beater.join()


def _index_progress(watcher: Any, pid: int) -> str:
    """How far the CREATE INDEX that backend `pid` is running has got, as ": name, phase, 43%",
    or "" when it isn't building one. A non-concurrent build reports no index id, so the name
    comes from the statement text."""
    row = watcher.execute(
        "SELECT p.phase, p.blocks_done, p.blocks_total, p.tuples_done, p.tuples_total, a.query"
        " FROM pg_stat_progress_create_index p LEFT JOIN pg_stat_activity a ON a.pid = p.pid"
        " WHERE p.pid = %s",
        (pid,),
    ).fetchone()
    if not row:
        return ""
    name = re.search(r"CREATE\s+(?:UNIQUE\s+)?INDEX\s+(?:IF\s+NOT\s+EXISTS\s+)?(\w+)", row["query"] or "", re.I)
    parts = [name.group(1)] if name else []
    parts.append(row["phase"])
    for done, total in ((row["blocks_done"], row["blocks_total"]), (row["tuples_done"], row["tuples_total"])):
        if total:
            parts.append(f"{100 * done // total}%")
            break
    return ": " + ", ".join(parts)


def took(started: float) -> str:
    """'Took 1h 02m 03s' (or '2m 05s', '4.2s') since started, a time.monotonic() reading."""
    seconds = time.monotonic() - started
    if seconds < 60:
        return f"Took {seconds:.1f}s."
    m, sec = divmod(int(seconds), 60)
    h, m = divmod(m, 60)
    return f"Took {h}h {m:02d}m {sec:02d}s." if h else f"Took {m}m {sec:02d}s."


def configure_logging(command: str | None) -> None:
    """Console logging at PNIT_LOG_LEVEL (default INFO; DEBUG adds each request). The server
    stamps each message with time and level; other commands print messages as they are."""
    level = os.environ.get("PNIT_LOG_LEVEL", "INFO").strip().upper()
    fmt = "%(asctime)s %(levelname)s %(message)s" if command == "serve" else "%(message)s"
    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(logging.Formatter(fmt, "%Y-%m-%d %H:%M:%S"))
    log.handlers[:] = [handler]
    log.setLevel(level if isinstance(logging.getLevelName(level), int) else logging.INFO)
    log.propagate = False

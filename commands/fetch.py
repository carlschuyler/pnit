"""``pnit fetch``."""

from __future__ import annotations

import argparse
import logging
import sys
import time

from pnitlib.db import DB
from pnitlib.enrich import Timings, timing_report
from pnitlib.fetching import (
    acquire_fetch_lock,
    clear_progress,
    downloads_report,
    fetch_all,
    fetch_lock_holder,
    release_fetch_lock,
    take_requests,
)
from pnitlib.migrations import connect
from pnitlib.progress import took

log = logging.getLogger("pnit")


def _running(conn: DB) -> None:
    holder = fetch_lock_holder(conn)
    who = f" (started by {holder['username']} at {time.ctime(holder['acquired_at'])})" if holder else ""
    print(f"A fetch is already running{who}.", file=sys.stderr)


def cmd_fetch(args: argparse.Namespace) -> int:
    """A fetch of every feed, once (the pipeline, `pnit pipeline`, fetches for good; it holds the fetch lock while
    it runs, so this one says a fetch is running then)."""
    started = time.monotonic()
    timings, downloads = Timings(), Timings()  # this thread's parts, and each feed's download on its worker
    prod = connect(args.production) if args.production else None
    username = "cli"
    conn = connect(fetch=True)
    try:
        if not acquire_fetch_lock(conn, username):
            _running(conn)
            return 1
        try:
            if prod is not None and not acquire_fetch_lock(prod, username):
                _running(prod)
                return 1
            clear_progress(prod or conn)  # the last fetch's finished feeds would read as 100% until this one starts
            try:
                if prod is not None:
                    take_requests(prod)  # what was asked for there is fetched now, and more
                total_new, total_seen = fetch_all(conn, username, None, None, prod, timings, downloads)
            finally:
                if prod is not None:
                    release_fetch_lock(prod)
        finally:
            release_fetch_lock(conn)
    finally:
        conn.close()
        if prod is not None:
            prod.close()
    print(f"\nDone. {total_new} new stories, {total_seen} already seen. {took(started)}")
    print(timing_report(timings, time.monotonic() - started))
    print(downloads_report(downloads))
    return 0

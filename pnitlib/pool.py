"""Database connections the web server's requests borrow (take) and hand back (give) instead of each opening its own.
On Postgres a new connection is a TCP and TLS handshake and authentication, every request. SQLite isn't pooled:
opening a file is cheap.

Up to KEEP idle connections are kept per database URL. One idle longer than IDLE seconds is closed rather than used
(the server or a proxy between may have dropped it meanwhile), as is one that broke. Given back, a connection's open
transaction is rolled back: what a request didn't commit is dropped, as closing it would."""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable

from pnitlib.db import DB
from pnitlib.migrations import connect, database_url

KEEP = 8
IDLE = 60.0  # seconds

log = logging.getLogger(__name__)


class Pool:
    def __init__(self, open_db: Callable[[], DB], keep: int = KEEP, idle: float = IDLE,
                 clock: Callable[[], float] = time.monotonic) -> None:
        self._open, self._keep, self._idle_limit, self._clock = open_db, keep, idle, clock
        self._idle: list[tuple[DB, float]] = []  # (connection, given back at), the latest last
        self._lock = threading.Lock()

    def take(self) -> DB:
        """The most recently given back connection still fit to use, else a new one."""
        stale: list[DB] = []
        found: DB | None = None
        with self._lock:
            while self._idle:
                db, since = self._idle.pop()
                if self._clock() - since <= self._idle_limit and not _broken(db):
                    found = db
                    break
                stale.append(db)
        for db in stale:
            _close(db)
        return found if found is not None else self._open()

    def give(self, db: DB) -> None:
        """Back to the pool, its transaction rolled back; closed instead when broken or the pool is full."""
        try:
            if _broken(db):
                return _close(db)
            db.rollback()
        except Exception:  # noqa: BLE001 — a connection that can't roll back is no use to the next request
            return _close(db)
        with self._lock:
            if len(self._idle) < self._keep:
                self._idle.append((db, self._clock()))
                return
        _close(db)


def _broken(db: DB) -> bool:
    return bool(getattr(db.conn, "closed", False) or getattr(db.conn, "broken", False))


def _close(db: DB) -> None:
    try:
        db.close()
    except Exception:  # closing a dead connection may fail; it's gone either way
        log.debug("closing a pooled connection failed", exc_info=True)


_pools: dict[str, Pool] = {}
_pools_lock = threading.Lock()


def take() -> DB:
    """A connection to the database connect() would open: borrowed from the pool on Postgres (the app's
    database, PNIT_APP_DATABASE_URL), else opened. Hand it back with give()."""
    url = database_url()
    if not url:
        return connect()
    with _pools_lock:
        pool = _pools.setdefault(url, Pool(connect))
    return pool.take()


def give(db: DB) -> None:
    """Hand back a connection from take(): to its pool on Postgres, else closed."""
    pool = _pools.get(db.url) if db.postgres else None
    if pool is None:
        return db.close()
    pool.give(db)

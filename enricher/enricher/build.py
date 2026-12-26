"""Build the names table (see resolve) from each wiki's dumps on dumps.wikimedia.org:

  page_props  page -> its Wikidata item (wikibase_item), and which pages are disambiguation pages
  page        article titles (namespace 0), and which are redirects
  redirect    each redirect's target: its title is another name for the target's item

Disambiguation pages are left out. In stages, each as parallel as it can be:

  download  each dump into a cache directory, `downloads` at a time; a partial file resumes, a
            complete one of the same dump is reused. A language whose cached dumps have the
            contents (SHA-256) its names were built from is skipped, unless rebuild.
  parse     each downloaded dump, in a process of its own (`jobs` at a time), into a staging file
  fill      a language's three staging files, joined in a process of its own, into its names
            file: collected unsorted a range of page ids at a time (an interrupted fill resumes),
            then sorted once, with its entity index made at the end
  merge     stamping the language's file with how it was built, and moving it into place
            whole (see resolve): readers see the old file until the new one replaces it"""

from __future__ import annotations

import concurrent.futures as cf
import contextlib
import email.utils
import gzip
import hashlib
import json
import multiprocessing
import os
import re
import signal
import sqlite3
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, BinaryIO, Callable, Iterable, Iterator, Optional

from pnitlib.enrich import _Dots
from pnitlib.progress import took

from entities.resolve import ENTITY_INDEX, LANGUAGE_SCHEMA, build_info, language_path, normalize

DUMP_URL = "https://dumps.wikimedia.org/{wiki}wiki/latest/{wiki}wiki-latest-{table}.sql.gz"
RUN_URL = DUMP_URL + "-rss.xml"  # its feed, naming the run (YYYYMMDD) the latest dump is from
SHA1_URL = "https://dumps.wikimedia.org/{wiki}wiki/{run}/{wiki}wiki-{run}-sha1sums.txt"
# Where dumps are downloaded from, first choice first: (name, a run's dump, connections at once). Wikimedia
# asks for 2 or 3 connections per client and gives each about 0.5 MB/s; the mirrors are much faster (2026-11:
# accum.se 25-28 MB/s on one, your.org and pdapps.org 2-6 MB/s). Wikimedia stays the authority: it says which
# dump is latest, a mirror's copy is used only when its size and date are Wikimedia's, and once downloaded it
# must have the SHA-1 Wikimedia lists; otherwise the next source is tried, Wikimedia itself last.
SOURCES = [
    ("accum.se", "https://mirror.accum.se/mirror/wikimedia.org/dumps/{wiki}wiki/{run}/{wiki}wiki-{run}-{table}.sql.gz", 3),
    ("your.org", "https://dumps.wikimedia.your.org/{wiki}wiki/{run}/{wiki}wiki-{run}-{table}.sql.gz", 2),
    ("pdapps.org", "https://wikipedia.mirror.pdapps.org/{wiki}wiki/{run}/{wiki}wiki-{run}-{table}.sql.gz", 2),
    ("wikimedia", DUMP_URL, 2),
]
# Wikimedia's User-Agent policy asks for a way to reach the client's owner.
USER_AGENT = "pnit-enricher/0.1 (https://github.com/carlschuyler/pnit; names table for a personal news reader)"
TABLES = ("page_props", "page", "redirect")
DUMPS_DIR = os.environ.get("PNIT_DUMPS_DIR") or os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "dumps")
STOP_WAIT = 30  # seconds Ctrl-C waits for workers to stop on their own before stopping them
DOWNLOADS = 6  # dumps downloaded at once, spread over SOURCES (each with its own limit)
FINDS = 2  # dumps looked up at once (HEAD requests; more and Wikimedia answers 429, Too Many Requests)
RETRIES = 5  # tries of a request Wikimedia answers 429 or 503 (busy), waiting between them
RETRY_WAIT = 10  # seconds before the first retry (doubling after), when the answer has no Retry-After
CHUNK = 10_000  # staging rows per executemany
MB = 1024 * 1024
DOT_MB = 10  # a progress dot per this many MB of dumps downloaded or parsed...
LINE_MB = 500  # ...and MB done/total every this many

# --------------------------------------------------------------------------- #
# Parsing: one regex per table takes just the columns needed, from the bytes.
# --------------------------------------------------------------------------- #
_STR = rb"'((?:[^'\\]|\\.)*)'"
# table -> (the columns it must start with, in order; a row's regex capturing what's needed)
PARSERS = {
    "page_props": (["pp_page", "pp_propname", "pp_value"],
                   re.compile(rb"\((\d+),'(wikibase_item|disambiguation)'," + _STR, re.S)),
    "page": (["page_id", "page_namespace", "page_title", "page_is_redirect"],  # articles: namespace 0
             re.compile(rb"\((\d+),0," + _STR + rb",(\d)", re.S)),
    "redirect": (["rd_from", "rd_namespace", "rd_title", "rd_interwiki"],  # to an article, on this wiki
                 re.compile(rb"\((\d+),0," + _STR + rb",(?:''|NULL)[,)]", re.S)),
}
_COLUMN = re.compile(rb"\s+`(\w+)`")
_ESCAPE = re.compile(rb"\\(.)", re.S)
_ESCAPES = {b"0": b"\0", b"n": b"\n", b"r": b"\r", b"t": b"\t", b"Z": b"\x1a", b"b": b"\b"}


def text(value: bytes) -> str:
    """A quoted value from a dump (MySQL-escaped UTF-8) as a string."""
    if b"\\" in value:
        value = _ESCAPE.sub(lambda m: _ESCAPES.get(m.group(1), m.group(1)), value)
    return value.decode("utf-8", "replace")


def parse(lines: Iterable[bytes], table: str) -> Iterator[tuple[bytes, ...]]:
    """The rows of a mysqldump of a table that PARSERS[table] matches, as its captured values.
    Its CREATE TABLE must start with the expected columns, else ValueError: the dump's format
    changed. Rows may be one per line (as Wikimedia's are) or several to an INSERT line."""
    expected, row = PARSERS[table]
    columns: list[str] = []
    in_create = checked = False
    for line in lines:
        if in_create:
            m = _COLUMN.match(line)
            if m:
                columns.append(m.group(1).decode())
            elif line.startswith(b")"):
                in_create = False
                if columns[:len(expected)] != expected:
                    raise ValueError(f"{table} dump: columns {columns[:len(expected)]}, expected {expected}")
                checked = True
        elif line.startswith(b"CREATE TABLE"):
            in_create, columns = True, []
        elif line.startswith(b"(") or line.startswith(b"INSERT INTO"):
            if not checked:
                raise ValueError(f"{table} dump: rows before its CREATE TABLE")
            for m in row.finditer(line):
                yield m.groups()


# --------------------------------------------------------------------------- #
# Download: into the cache, named by the dump's date, so a partial file only ever resumes the
# same dump.
# --------------------------------------------------------------------------- #
_STOP = threading.Event()  # set on Ctrl-C: downloads stop at their next MB


class Stopped(Exception):
    """A download stopped because the build was interrupted (its partial file is kept)."""


class Dump:
    """One wiki's dump of one table: where it is online, its size and date, where it's cached."""

    def __init__(self, wiki: str, table: str, size: int, modified: str, dumps_dir: str, run: str = "") -> None:
        self.wiki, self.table, self.size, self.modified, self.run = wiki, table, size, modified, run
        self.url = DUMP_URL.format(wiki=wiki, table=table)
        self.path = os.path.join(dumps_dir, f"{wiki}wiki-{table}-{modified}.sql.gz")

    def cached(self) -> bool:
        return os.path.exists(self.path) and os.path.getsize(self.path) == self.size


def _request(url: str, method: str = "GET", headers: Optional[dict] = None) -> Any:
    """urlopen, retrying when Wikimedia says it's too busy (429, 503): after its Retry-After, or
    RETRY_WAIT seconds doubling, RETRIES tries in all."""
    request = urllib.request.Request(url, method=method, headers={"User-Agent": USER_AGENT, **(headers or {})})
    for attempt in range(RETRIES):
        try:
            return urllib.request.urlopen(request, timeout=60)
        except urllib.error.HTTPError as e:
            if e.code not in (429, 503) or attempt == RETRIES - 1:
                raise
            after = e.headers.get("Retry-After", "") if e.headers else ""
            time.sleep(int(after) if after.isdigit() else RETRY_WAIT * 2 ** attempt)
    raise AssertionError("unreachable")


def find_dump(wiki: str, table: str, dumps_dir: str) -> Optional[Dump]:
    """The wiki's latest dump of the table (a HEAD request, and its feed for the run), None if there is none."""
    try:
        with _request(DUMP_URL.format(wiki=wiki, table=table), "HEAD") as resp:
            size, when = _size_and_date(resp)
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return None
        raise
    return Dump(wiki, table, size, when, dumps_dir, _run_of(wiki, table))


def _size_and_date(resp: Any) -> tuple[int, str]:
    when = email.utils.parsedate_to_datetime(resp.headers["Last-Modified"])
    return int(resp.headers.get("Content-Length") or 0), when.strftime("%Y%m%d%H%M%S")


def _run_of(wiki: str, table: str) -> str:
    """The run (YYYYMMDD) the latest dump is from, '' if its feed doesn't say (then only Wikimedia has it)."""
    try:
        with _request(RUN_URL.format(wiki=wiki, table=table)) as resp:
            m = re.search(rb"/" + wiki.encode() + rb"wiki/(\d{8})", resp.read())
    except OSError:
        return ""
    return m.group(1).decode() if m else ""


_SHA1S: dict[tuple[str, str], dict[str, str]] = {}  # (wiki, run) -> file name -> SHA-1, as Wikimedia lists them
_SHA1S_LOCK = threading.Lock()


def _sha1_of(dump: Dump) -> str:
    """The dump's SHA-1 in Wikimedia's list for its run, '' if there's no list or it isn't in it."""
    key = (dump.wiki, dump.run)
    with _SHA1S_LOCK:
        if key not in _SHA1S:
            try:
                with _request(SHA1_URL.format(wiki=dump.wiki, run=dump.run)) as resp:
                    pairs = [line.split() for line in resp.read().decode().splitlines()]
                _SHA1S[key] = {p[1]: p[0] for p in pairs if len(p) == 2}
            except OSError:
                _SHA1S[key] = {}
    return _SHA1S[key].get(f"{dump.wiki}wiki-{dump.run}-{dump.table}.sql.gz", "")


class _Source:
    def __init__(self, name: str, url: str, connections: int) -> None:
        self.name, self.url = name, url
        self.slots = threading.BoundedSemaphore(connections)


_SOURCES = [_Source(*source) for source in SOURCES]


def _free_source(sources: list[_Source]) -> _Source:
    """The first of these with a connection free, taken (waiting for one if all are busy)."""
    while True:
        for source in sources:
            if source.slots.acquire(blocking=False):
                return source
        if _STOP.is_set():
            raise Stopped
        time.sleep(0.2)


def _has_it(url: str, dump: Dump) -> bool:
    """Whether a mirror's copy is Wikimedia's: the same size and date."""
    try:
        with _request(url, "HEAD") as resp:
            return _size_and_date(resp) == (dump.size, dump.modified)
    except (OSError, KeyError, ValueError, TypeError):
        return False


def download(dump: Dump, progress: Callable[[int], None]) -> None:
    """Download a dump into its cached file (progress(n) for every n bytes), resuming a partial one,
    from the first of SOURCES with a connection free that has it (a dump with no run: Wikimedia only),
    and remove older dumps of the same wiki and table."""
    part = dump.path + ".part"
    have = os.path.getsize(part) if os.path.exists(part) else 0
    progress(have)
    if have == dump.size:  # all there, but not renamed yet
        os.replace(part, dump.path)
    else:
        sources = _SOURCES if dump.run else _SOURCES[-1:]
        tried: list[str] = []
        while True:
            left = [s for s in sources if s.name not in tried]
            if not left:
                raise OSError(f"{dump.url}: not downloaded from {', '.join(tried)} ({problem})")
            source = _free_source(left)
            url = source.url.format(wiki=dump.wiki, run=dump.run, table=dump.table)
            try:
                if source is not _SOURCES[-1] and not _has_it(url, dump):
                    problem = f"{source.name} hasn't this dump"
                elif _download_from(url, dump, part, progress) and _checked(dump, part, progress):
                    break
                else:
                    problem = f"{source.name}'s copy didn't have Wikimedia's SHA-1"
            except (Stopped, KeyboardInterrupt):
                raise
            except OSError as e:
                problem = f"{source.name}: {e}"
            finally:
                source.slots.release()
            tried.append(source.name)
        os.replace(part, dump.path)
    prefix = f"{dump.wiki}wiki-{dump.table}-"
    for name in os.listdir(os.path.dirname(dump.path)):
        if name.startswith(prefix) and os.path.join(os.path.dirname(dump.path), name) != dump.path:
            os.remove(os.path.join(os.path.dirname(dump.path), name))


def _download_from(url: str, dump: Dump, part: str, progress: Callable[[int], None]) -> bool:
    """The rest of a dump from url into part (resumed where it ends). True once it's all there."""
    have = os.path.getsize(part) if os.path.exists(part) else 0
    with _request(url, headers={"Range": f"bytes={have}-"} if have else None) as resp:
        if have and resp.status != 206:  # the server sent it all again
            progress(-have)
            have = 0
        with open(part, "ab" if have else "wb") as out:
            while True:
                if _STOP.is_set():
                    raise Stopped
                data = resp.read(MB)
                if not data:
                    break
                out.write(data)
                progress(len(data))
    if os.path.getsize(part) != dump.size:
        raise OSError(f"{url}: got {os.path.getsize(part)} bytes of {dump.size}")
    return True


def _checked(dump: Dump, part: str, progress: Callable[[int], None]) -> bool:
    """Whether a downloaded dump has the SHA-1 Wikimedia lists (when it lists one). If not, it goes."""
    expected = _sha1_of(dump) if dump.run else ""
    if not expected:
        return True
    digest = hashlib.sha1()
    with open(part, "rb") as f:
        for block in iter(lambda: f.read(MB), b""):
            digest.update(block)
    if digest.hexdigest() == expected:
        return True
    os.remove(part)
    progress(-dump.size)
    return False


def file_hash(path: str) -> str:
    """The SHA-256 of a file's contents, kept beside it (<path>.sha256) once worked out."""
    kept = path + ".sha256"
    if os.path.exists(kept) and os.path.getmtime(kept) >= os.path.getmtime(path):
        with open(kept) as f:
            return f.read().strip()
    digest = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(MB), b""):
            digest.update(block)
    with open(kept, "w") as f:
        f.write(digest.hexdigest() + "\n")
    return digest.hexdigest()


def dumps_hash(paths: list[str]) -> str:
    """One hash for a language's dumps (in TABLES order): of their contents' SHA-256s."""
    return combined_hash([file_hash(p) for p in paths])


def combined_hash(hashes: list[str]) -> str:
    return hashlib.sha256("\n".join(hashes).encode()).hexdigest()


# --------------------------------------------------------------------------- #
# Parse and fill: run in worker processes, each with its own SQLite files.
# --------------------------------------------------------------------------- #
STAGING = {
    "page_props": """
        CREATE TABLE stage_items (page INTEGER PRIMARY KEY, entity TEXT NOT NULL);
        CREATE TABLE stage_disambiguation (page INTEGER PRIMARY KEY);""",
    "page": "CREATE TABLE stage_pages (id INTEGER PRIMARY KEY, title TEXT NOT NULL, redirect INTEGER NOT NULL);",
    "redirect": "CREATE TABLE stage_redirects (page INTEGER PRIMARY KEY, title TEXT NOT NULL);",
}

# A fill collects every candidate name unsorted (appending to a table with no index, so its
# writes are sequential), a range of page ids (?, ?) at a time: (step, its rank, the page ids it
# goes over, its insert). Then one sorted pass keeps, of each name, the candidate ranked first:
# articles before redirects, and lower page ids first, so an article's own title wins over a
# redirect spelled the same.
FILL = [
    ("articles", 0, "SELECT MIN(id), MAX(id) FROM pg.stage_pages",
     """INSERT INTO fill_raw (step, page, name, entity, title)
        SELECT 0, p.id, normalize(p.title), i.entity, p.title FROM pg.stage_pages p JOIN pp.stage_items i ON i.page = p.id
        WHERE p.id BETWEEN ? AND ? AND p.redirect = 0 AND p.id NOT IN (SELECT page FROM pp.stage_disambiguation)"""),
    ("redirects", 1, "SELECT MIN(page), MAX(page) FROM rd.stage_redirects",
     """INSERT INTO fill_raw (step, page, name, entity, title)
        SELECT 1, p.id, normalize(p.title), i.entity, t.title FROM rd.stage_redirects r
        JOIN pg.stage_pages p ON p.id = r.page
        JOIN pg.stage_pages t ON t.title = r.title AND t.redirect = 0
        JOIN pp.stage_items i ON i.page = t.id
        WHERE r.page BETWEEN ? AND ? AND t.id NOT IN (SELECT page FROM pp.stage_disambiguation)"""),
]
FILL_SORT = """INSERT INTO names (name, entity, title)
    SELECT name, entity, title FROM (
        SELECT name, entity, title, ROW_NUMBER() OVER (PARTITION BY name ORDER BY step, page) AS rank FROM f.fill_raw
    ) AS ranked WHERE rank = 1 ORDER BY name"""
FILL_VERSION = "names-v3"  # in a fill's source: work from an older build's fill isn't reused
FILL_IDS = 200_000  # page ids a fill commits at a time: an interrupted fill resumes after the last
FILL_CACHE_MB = 1024  # SQLite page cache of a fill (and of its sort)
FILL_SCHEMA = """
CREATE TABLE fill_raw (step INTEGER NOT NULL, page INTEGER NOT NULL, name TEXT NOT NULL, entity TEXT NOT NULL,
                       title TEXT NOT NULL);
CREATE TABLE fill_source (source TEXT NOT NULL);
CREATE TABLE fill_progress (step TEXT PRIMARY KEY, done_to INTEGER NOT NULL);
"""

_parsed: Any = None  # bytes of dumps parsed, shared by the worker processes (see _init_worker)
_stop: Any = None  # set by the build on Ctrl-C: workers stop at their next safe point


def _init_worker(parsed: Any, stop: Any) -> None:
    global _parsed, _stop
    _parsed, _stop = parsed, stop
    signal.signal(signal.SIGINT, signal.SIG_IGN)  # Ctrl-C is the build's to handle: it stops the workers


class _Counted:
    """A file read through, adding the bytes read to _parsed, and writing "<read> <total>" to
    progress_path every DOT_MB, for --names-report (a separate process) to read."""

    def __init__(self, f: BinaryIO, total: int, progress_path: str) -> None:
        self.f, self.total, self.progress_path = f, total, progress_path
        self.read_bytes = self.shown = 0
        self.show()

    def read(self, size: int = -1) -> bytes:
        if _stop is not None and _stop.is_set():
            raise Stopped
        data = self.f.read(size)
        self.read_bytes += len(data)
        if _parsed is not None:
            with _parsed.get_lock():
                _parsed.value += len(data)
        if self.read_bytes - self.shown >= DOT_MB * MB or (not data and self.shown != self.read_bytes):
            self.show()
        return data

    def show(self) -> None:
        write_progress(self.progress_path, self.read_bytes, self.total)
        self.shown = self.read_bytes


def write_progress(path: str, done: int, total: int) -> None:
    """ "<done> <total>" at path, for --names-report (a separate process) to read."""
    with open(path + ".tmp", "w") as f:
        f.write(f"{done} {total}\n")
    os.replace(path + ".tmp", path)  # a reader never sees half of it


def _fill_db(path: str, source: str) -> sqlite3.Connection:
    """A fill's candidate names (<wiki>-fill.db): the file an interrupted fill of the same
    source left, to go on with, else a new one. Unlike the parse staging it has a journal, so a fill stopped mid-range
    rolls that range back; it isn't synced to disk, which only an OS crash would need."""
    if os.path.exists(path):
        conn = sqlite3.connect(path)
        try:
            kept = conn.execute("SELECT source FROM fill_source").fetchone()
        except sqlite3.Error:
            kept = None
        if kept and kept[0] == source:
            _fill_pragmas(conn)
            return conn
        conn.close()
        for leftover in (path, path + "-journal"):
            if os.path.exists(leftover):
                os.remove(leftover)
    conn = sqlite3.connect(path)
    _fill_pragmas(conn)
    conn.executescript(FILL_SCHEMA)
    with conn:
        conn.execute("INSERT INTO fill_source VALUES (?)", (source,))
    return conn


def _fill_pragmas(conn: sqlite3.Connection) -> None:
    conn.executescript(f"PRAGMA synchronous=OFF; PRAGMA cache_size=-{FILL_CACHE_MB * 1024};")
    conn.create_function("normalize", 1, normalize, deterministic=True)


def _scratch_db(path: str) -> sqlite3.Connection:
    """A throwaway SQLite file, written fast: no journal, no syncing to disk."""
    if os.path.exists(path):
        os.remove(path)
    conn = sqlite3.connect(path)
    conn.executescript("PRAGMA journal_mode=OFF; PRAGMA synchronous=OFF; PRAGMA cache_size=-262144;")
    conn.create_function("normalize", 1, normalize, deterministic=True)
    return conn


def _insert(conn: sqlite3.Connection, sql: str, rows: Iterable[tuple]) -> int:
    n, chunk = 0, []
    for row in rows:
        chunk.append(row)
        if len(chunk) == CHUNK:
            conn.executemany(sql, chunk)
            n, chunk = n + len(chunk), []
    conn.executemany(sql, chunk)
    return n + len(chunk)


def finished(stage_path: str, source: str) -> Optional[list]:
    """What a parse or fill returned, if it finished making stage_path from source (the dump
    file names it came from): see mark_finished. None if it didn't, or from other dumps."""
    try:
        with open(stage_path + ".done") as f:
            done = json.load(f)
    except (OSError, ValueError):
        return None
    return done["result"] if done.get("from") == source and os.path.exists(stage_path) else None


def mark_finished(stage_path: str, source: str, result: list) -> None:
    """Record that stage_path is complete, made from source, so an interrupted build can reuse it."""
    with open(stage_path + ".done.tmp", "w") as f:
        json.dump({"from": source, "result": result}, f)
    os.replace(stage_path + ".done.tmp", stage_path + ".done")


@contextlib.contextmanager
def _marker(path: str) -> Iterator[None]:
    """An empty file at path while inside: a step in progress, for --names-report to see."""
    open(path, "w").close()
    try:
        yield
    finally:
        if os.path.exists(path):
            os.remove(path)


def _unfinished(stage_path: str) -> None:
    if os.path.exists(stage_path + ".done"):
        os.remove(stage_path + ".done")


def parse_dump(dump_path: str, table: str, stage_path: str) -> tuple[int, float, float]:
    """Parse a downloaded dump into its staging file (see mark_finished). Returns how many rows
    it staged, and when it started and ended (time.time())."""
    started = time.time()
    _unfinished(stage_path)
    conn = _scratch_db(stage_path)
    conn.executescript(STAGING[table])
    counted = _Counted(open(dump_path, "rb"), os.path.getsize(dump_path), stage_path + ".progress")
    with counted.f, gzip.GzipFile(fileobj=counted) as lines:
        rows = parse(lines, table)
        if table == "page_props":
            disambiguation: list[tuple] = []  # few enough to keep in memory

            def items() -> Iterator[tuple]:
                for page, prop, value in rows:
                    if prop == b"wikibase_item":
                        yield int(page), text(value)
                    else:
                        disambiguation.append((int(page),))
            n = _insert(conn, "INSERT INTO stage_items VALUES (?, ?) ON CONFLICT DO NOTHING", items())
            conn.executemany("INSERT INTO stage_disambiguation VALUES (?) ON CONFLICT DO NOTHING", disambiguation)
        elif table == "page":
            n = _insert(conn, "INSERT INTO stage_pages VALUES (?, ?, ?) ON CONFLICT DO NOTHING",
                        ((int(i), text(title), int(redirect)) for i, title, redirect in rows))
            with _marker(stage_path + ".indexing"):  # for --names-report: read it all, now indexing
                conn.execute("CREATE INDEX stage_pages_title ON stage_pages (title)")
        else:
            n = _insert(conn, "INSERT INTO stage_redirects VALUES (?, ?) ON CONFLICT DO NOTHING",
                        ((int(i), text(title)) for i, title in rows))
    conn.commit()
    conn.close()
    mark_finished(stage_path, os.path.basename(dump_path), [n])
    return n, started, time.time()


def fill_names(wiki: str, stages: dict[str, str], out_path: str, source: str) -> tuple[int, int, float, float, float]:
    """Join a wiki's staging files into its names file out_path (made from source, the dumps'
    file names: see mark_finished), by way of <wiki>-fill.db beside it. Returns how many names,
    how many distinct entities they name, and when it started, finished collecting (and began
    sorting) and ended (time.time())."""
    started = time.time()
    _unfinished(out_path)
    fill_path = fill_path_of(out_path)
    conn = _fill_db(fill_path, source)
    for alias, table in (("pp", "page_props"), ("pg", "page"), ("rd", "redirect")):
        conn.execute(f"ATTACH DATABASE ? AS {alias}", (stages[table],))
    done_to = dict(conn.execute("SELECT step, done_to FROM fill_progress").fetchall())
    ranges = {step: conn.execute(span_sql).fetchone() for step, _rank, span_sql, _sql in FILL}
    total = sum(hi - lo + 1 for lo, hi in ranges.values() if lo is not None)

    def done() -> int:
        return sum(min(done_to.get(step, lo - 1), hi) - lo + 1 for step, (lo, hi) in ranges.items() if lo is not None)
    for step, _rank, _span_sql, sql in FILL:
        lo, hi = ranges[step]
        if lo is None:
            continue
        for a in range(done_to.get(step, lo - 1) + 1, hi + 1, FILL_IDS):
            if _stop is not None and _stop.is_set():  # Ctrl-C: stop between ranges, never inside one
                conn.close()
                raise Stopped
            b = min(a + FILL_IDS - 1, hi)
            with conn:  # a range and its record together, so a restart neither skips nor repeats one
                conn.execute(sql, (a, b))
                conn.execute("INSERT INTO fill_progress (step, done_to) VALUES (?, ?)"
                             " ON CONFLICT (step) DO UPDATE SET done_to = excluded.done_to", (step, b))
            done_to[step] = b
            write_progress(out_path + ".progress", done(), total)
    conn.close()
    collected = time.time()
    with _marker(out_path + ".sorting"):  # one pass; an interrupted one is done again
        n, entities = sort_names(fill_path, out_path)
    mark_finished(out_path, source, [n, entities])
    return n, entities, started, collected, time.time()


def fill_path_of(names_path: str) -> str:
    """Where a fill collects the candidates for names_path (<wiki>-names.db): <wiki>-fill.db."""
    return names_path[:-len("-names.db")] + "-fill.db"


def sort_names(fill_path: str, out_path: str) -> tuple[int, int]:
    """A language's names file at out_path, from its fill's candidates: the first of each name,
    sorted, then its entity index. Returns how many names and distinct entities."""
    for leftover in (out_path, out_path + "-journal"):
        if os.path.exists(leftover):
            os.remove(leftover)
    conn = sqlite3.connect(out_path)
    _fill_pragmas(conn)
    conn.executescript("PRAGMA journal_mode=OFF;" + LANGUAGE_SCHEMA)  # a file the sort makes whole, or is redone
    conn.execute("ATTACH DATABASE ? AS f", (fill_path,))
    with conn:
        conn.execute(FILL_SORT)
        conn.execute(ENTITY_INDEX)
        n, entities = conn.execute("SELECT COUNT(*), COUNT(DISTINCT entity) FROM names").fetchone()
        conn.execute("INSERT INTO build (names, entities) VALUES (?, ?)", (n, entities))
    conn.execute("DETACH DATABASE f")
    conn.close()
    return n, entities


# --------------------------------------------------------------------------- #
# The whole build.
# --------------------------------------------------------------------------- #
def publish(names_dir: str, wiki: str, names_path: str, sha256: str, began: float,
            stage_seconds: Optional[dict[str, float]] = None, merge_started: Optional[float] = None) -> int:
    """Stamp a wiki's finished names file with how it was built (dumps whose dumps_hash is
    sha256, starting at began; stage_seconds, plus the merge's own time from merge_started), and
    move it into names_dir in place of the old one. Returns how many names it has."""
    merge_started = merge_started or time.time()
    os.makedirs(names_dir, exist_ok=True)
    conn = sqlite3.connect(names_path)
    try:
        with conn:
            conn.execute("UPDATE build SET built_at = ?, sha256 = ?, seconds = ?",
                         (int(time.time()), sha256, time.time() - began))
            conn.execute("DELETE FROM stage_times")
            times = {**(stage_seconds or {}), "merge": time.time() - merge_started}
            conn.executemany("INSERT INTO stage_times (stage, seconds) VALUES (?, ?)", list(times.items()))
        n = conn.execute("SELECT names FROM build").fetchone()[0]
    finally:
        conn.close()
    os.replace(names_path, language_path(names_dir, wiki))  # whole: the old file until this moment
    return n


def duration(seconds: float) -> str:
    """'1h 02m 03s', '2m 05s' or '4.2s', as took (pnitlib/progress.py) writes them."""
    if seconds < 60:
        return f"{seconds:.1f}s"
    m, s = divmod(int(seconds), 60)
    h, m = divmod(m, 60)
    return f"{h}h {m:02d}m {s:02d}s" if h else f"{m}m {s:02d}s"


class _Progress:
    """Dots for MB of dumps downloaded and parsed, done/total every LINE_MB, and messages
    (say) that end a line of dots. Downloads count from threads, parsing from processes."""

    def __init__(self, total: int, parsed: Any) -> None:
        self.total, self.parsed, self.downloaded = total, parsed, 0
        self.lock = threading.Lock()
        self.dots = _Dots(lambda: (self.work() // MB, 2 * self.total // MB), every=LINE_MB // DOT_MB)
        self.shown = 0

    def work(self) -> int:
        return self.downloaded + self.parsed.value

    def add_downloaded(self, n: int) -> None:
        with self.lock:
            self.downloaded += n

    def tick(self) -> None:
        """A dot for each DOT_MB of work done since the last."""
        with self.lock:
            while self.work() >= (self.shown + DOT_MB) * MB:
                self.shown += DOT_MB
                self.dots.dot()

    def say(self, message: str) -> None:
        with self.lock:
            self.dots.end_line()
            print(message, flush=True)

    def summary(self) -> str:
        return f"downloaded {self.downloaded // MB}/{self.total // MB} MB, parsed {self.parsed.value // MB}/{self.total // MB} MB"


def _remove(paths: Iterable[str]) -> None:
    for path in paths:
        if os.path.exists(path):
            os.remove(path)


def _find_all(wikis: list[str], dumps_dir: str, find: Callable[..., Optional[Dump]]) -> dict[tuple[str, str], Optional[Dump]]:
    """(wiki, table) -> its dump, None when the wiki has none."""
    keys = [(w, t) for w in wikis for t in TABLES]
    with cf.ThreadPoolExecutor(FINDS) as pool:
        return dict(zip(keys, pool.map(lambda wt: find(wt[0], wt[1], dumps_dir), keys)))


def _up_to_date(wikis: list[str], found: dict, names_dir: str, downloads: int) -> set[str]:
    """Wikis whose cached dumps have the contents their names file was built from (printed)."""
    built = {w: (build_info(language_path(names_dir, w)) or {}).get("sha256") for w in wikis}
    same = [w for w in wikis if built[w] and all(found[(w, t)].cached() for t in TABLES)]
    with cf.ThreadPoolExecutor(downloads) as pool:  # hashing a dump the first time reads it all
        hashes = dict(zip(same, pool.map(lambda w: dumps_hash([found[(w, t)].path for t in TABLES]), same)))
    current = {w for w in same if hashes[w] == built[w]}
    for wiki in same:
        if wiki in current:
            print(f"  {wiki}: up to date (built from the same dumps); --rebuild to build it anyway")
    return current


def _select(wikis: list[str], names_dir: str, dumps_dir: str, downloads: int,
            find: Callable[..., Optional[Dump]], rebuild: bool) -> tuple[list[str], dict[tuple[str, str], Dump]]:
    """The wikis to build and their dumps: those without dumps and (unless rebuild) those up
    to date are skipped, with a line each."""
    print(f"Finding the dumps of {len(wikis)} wikis...", flush=True)
    found = _find_all(wikis, dumps_dir, find)
    for wiki in wikis:
        if any(found[(wiki, t)] is None for t in TABLES):
            print(f"  {wiki}: skipped, no dumps", file=sys.stderr)
    wikis = [w for w in wikis if all(found[(w, t)] is not None for t in TABLES)]
    if not rebuild:
        current = _up_to_date(wikis, found, names_dir, downloads)
        wikis = [w for w in wikis if w not in current]
    return wikis, {(w, t): found[(w, t)] for w in wikis for t in TABLES}


def _discard_unfinished(stage_dir: str, wikis: list[str]) -> None:
    """After Ctrl-C: unfinished staging goes, so none looks in progress; finished staging is reused."""
    for wiki in wikis:
        for step in (*TABLES, "names"):
            stage = os.path.join(stage_dir, f"{wiki}-{step}.db")
            if os.path.exists(stage + ".done"):
                continue
            # A fill's candidates (<wiki>-fill.db) and its progress stay: it resumes (see _fill_db).
            keep = (".progress",) if step == "names" else ()
            _remove(stage + suffix for suffix in
                    ("", "-journal", ".progress", ".progress.tmp", ".done.tmp", ".indexing", ".sorting", ".merging")
                    if suffix not in keep)


class _Build:
    """One run of build: the downloads and workers, and each wiki's work as it goes."""

    def __init__(self, names_dir: str, stage_dir: str, wikis: list[str], dumps: dict[tuple[str, str], Dump],
                 downloads: int, jobs: Optional[int], keep_dumps: bool,
                 fetch: Callable[[Dump, Callable[[int], None]], None], progress: _Progress, started: float) -> None:
        self.names_dir, self.stage_dir, self.wikis, self.dumps = names_dir, stage_dir, wikis, dumps
        self.keep_dumps, self.fetch, self.progress, self.started = keep_dumps, fetch, progress, started
        self.failed: set[str] = set()
        self.merged = 0
        self.stages: dict[str, dict[str, str]] = {w: {} for w in wikis}
        self.downloaders = cf.ThreadPoolExecutor(downloads)
        self.stop = multiprocessing.Event()
        self.workers = cf.ProcessPoolExecutor(jobs, initializer=_init_worker, initargs=(progress.parsed, self.stop))
        self.pending: dict[cf.Future, tuple[str, str, Any]] = {}  # future -> (step, wiki, table or dump)
        self.began: dict[str, float] = {}  # wiki -> when its first download or parse started
        self.began_lock = threading.Lock()
        self.spans: dict[str, dict[str, list[float]]] = {w: {} for w in wikis}  # wiki -> stage -> [first start, last end]

    def start(self, wiki: str, when: float) -> None:
        with self.began_lock:
            self.began[wiki] = min(self.began.get(wiki, when), when)

    def span(self, wiki: str, stage: str, started: float, ended: float) -> None:
        with self.began_lock:
            s = self.spans[wiki].setdefault(stage, [started, ended])
            s[0], s[1] = min(s[0], started), max(s[1], ended)

    def timed_fetch(self, d: Dump) -> None:
        started = time.time()
        self.start(d.wiki, started)
        self.fetch(d, self.progress.add_downloaded)
        self.span(d.wiki, "download", started, time.time())

    def reuse(self, step: str, wiki: str, what: Any, result: tuple) -> None:
        """Go on from work an interrupted build finished, as if it had just finished now."""
        future: cf.Future = cf.Future()
        future.set_result(result)
        self.pending[future] = (step, wiki, what)

    def submit_parse(self, d: Dump) -> None:
        stage = os.path.join(self.stage_dir, f"{d.wiki}-{d.table}.db")
        kept = finished(stage, os.path.basename(d.path))
        if kept is not None:
            parsed = self.progress.parsed
            with parsed.get_lock():
                parsed.value += d.size
            self.progress.say(f"  {d.wiki}: {d.table} already parsed (by an interrupted build)")
            self.reuse("parse", d.wiki, d, (kept[0], None, None))
        else:
            self.pending[self.workers.submit(parse_dump, d.path, d.table, stage)] = ("parse", d.wiki, d)

    def submit_fill(self, wiki: str) -> None:
        out = os.path.join(self.stage_dir, f"{wiki}-names.db")
        source = "\n".join([FILL_VERSION, *(os.path.basename(self.dumps[(wiki, t)].path) for t in TABLES)])
        kept = finished(out, source)
        if kept is not None:
            self.progress.say(f"  {wiki}: names already filled (by an interrupted build); merging")
            self.reuse("fill", wiki, None, (kept[0], kept[1], None, None, None))
        else:
            resuming = os.path.exists(fill_path_of(out))  # an interrupted fill: _fill_db goes on with it if it's of these dumps
            self.progress.say(f"  {wiki}: parsed; {'resuming the fill of' if resuming else 'filling'} its names")
            self.pending[self.workers.submit(fill_names, wiki, self.stages[wiki], out, source)] = ("fill", wiki, None)

    def fail(self, wiki: str, e: BaseException) -> None:
        if wiki not in self.failed:
            self.failed.add(wiki)
            self.progress.say(f"  {wiki}: FAILED: {e}. Run it again for this language.")

    def run(self) -> None:
        for d in self.dumps.values():
            if d.cached():
                self.submit_parse(d)
            else:
                self.pending[self.downloaders.submit(self.timed_fetch, d)] = ("download", d.wiki, d)
        while self.pending:
            done, _ = cf.wait(self.pending, timeout=1, return_when=cf.FIRST_COMPLETED)
            self.progress.tick()
            for future in done:
                self.finish(future)
        self.progress.say(self.progress.summary())

    def finish(self, future: cf.Future) -> None:
        step, wiki, what = self.pending.pop(future)
        if wiki in self.failed:
            return
        try:
            result = future.result()
        except Exception as e:  # noqa: BLE001 - one wiki failing leaves the others to finish
            self.fail(wiki, e)
            return
        if step == "download":
            self.submit_parse(what)
        elif step == "parse":
            self.parsed(wiki, what, result)
        else:
            self.filled(wiki, result)

    def parsed(self, wiki: str, d: Dump, result: tuple) -> None:
        if result[1] is not None:  # not reused
            self.start(wiki, result[1])
            self.span(wiki, "parse", result[1], result[2])
        self.stages[wiki][d.table] = os.path.join(self.stage_dir, f"{wiki}-{d.table}.db")
        if len(self.stages[wiki]) == len(TABLES):
            self.submit_fill(wiki)

    def filled(self, wiki: str, result: tuple) -> None:
        if result[2] is not None:  # not reused
            self.start(wiki, result[2])
            self.span(wiki, "fill", result[2], result[3])
            self.span(wiki, "sort", result[3], result[4])
        merge_started = time.time()
        names_path = os.path.join(self.stage_dir, f"{wiki}-names.db")
        try:
            with _marker(names_path + ".merging"):
                n = publish(self.names_dir, wiki, names_path,
                            dumps_hash([self.dumps[(wiki, t)].path for t in TABLES]),
                            self.began.get(wiki, merge_started),
                            {stage: e - s for stage, (s, e) in self.spans[wiki].items()}, merge_started)
        except (sqlite3.Error, OSError) as e:
            self.fail(wiki, e)
            return
        self.clean_up(wiki, names_path)
        self.merged += 1
        self.progress.say(f"  {wiki}: {n} names in {duration(time.time() - self.began.get(wiki, merge_started))}"
                          f" ({self.merged} of {len(self.wikis)} wikis done). {took(self.started)}")

    def clean_up(self, wiki: str, names_path: str) -> None:
        """A merged wiki's staging files go, and its dumps unless keep_dumps."""
        _remove(f + suffix for f in [*self.stages[wiki].values(), names_path, fill_path_of(names_path)]
                for suffix in ("", ".progress", ".done", "-journal"))
        if not self.keep_dumps:
            _remove(f for t in TABLES for f in (self.dumps[(wiki, t)].path, self.dumps[(wiki, t)].path + ".sha256"))

    def interrupt(self) -> None:
        """Stop downloads and workers after Ctrl-C."""
        _STOP.set()
        self.stop.set()  # workers stop at their next safe point: a parse within a MB, a fill between ranges
        self.workers.shutdown(wait=False, cancel_futures=True)
        cf.wait([f for f, (step, _w, _what) in self.pending.items() if step in ("parse", "fill")], timeout=STOP_WAIT)
        for child in multiprocessing.active_children():  # any still busy (a sort): its journal undoes it
            child.terminate()
        for child in multiprocessing.active_children():
            child.join(10)
        self.downloaders.shutdown(wait=True, cancel_futures=True)  # each stops within a MB

    def shut_down(self) -> None:
        self.downloaders.shutdown(wait=False, cancel_futures=True)
        self.workers.shutdown(wait=False, cancel_futures=True)
        _STOP.clear()


def build(names_dir: str, wikis: list[str], dumps_dir: str = DUMPS_DIR, downloads: int = DOWNLOADS,
          jobs: Optional[int] = None, keep_dumps: bool = True, find: Callable[..., Optional[Dump]] = find_dump,
          fetch: Callable[[Dump, Callable[[int], None]], None] = download, rebuild: bool = False) -> int:
    """Build these wikis' names files into names_dir (see the module's docstring). A
    wiki without dumps is skipped, as is one already built from the same dumps (unless
    rebuild); one that fails is reported and the rest go on. Returns 1 if any failed, else 0."""
    os.makedirs(dumps_dir, exist_ok=True)
    stage_dir = os.path.join(dumps_dir, "staging")
    os.makedirs(stage_dir, exist_ok=True)
    started = time.monotonic()
    wikis, dumps = _select(wikis, names_dir, dumps_dir, downloads, find, rebuild)
    total = sum(d.size for d in dumps.values())
    cached = sum(d.size for d in dumps.values() if d.cached())
    print(f"{len(wikis)} wikis, {len(dumps)} dumps, {total // MB} MB ({cached // MB} MB already downloaded);"
          f" {downloads} downloads and {jobs or os.cpu_count()} jobs at a time. Progress: MB downloaded + parsed / total.",
          flush=True)

    progress = _Progress(total, multiprocessing.Value("q", 0))
    progress.add_downloaded(cached)
    progress.dots.start()
    run = _Build(names_dir, stage_dir, wikis, dumps, downloads, jobs, keep_dumps, fetch, progress, started)
    try:
        run.run()
    except KeyboardInterrupt:
        progress.say("Interrupted: stopping downloads and workers. Languages already built are kept;"
                     " partial downloads resume next time.")
        run.interrupt()
        _discard_unfinished(stage_dir, wikis)
        raise
    finally:
        run.shut_down()
    built = len(wikis) - len(run.failed)
    failed = f"; failed: {sorted(run.failed)}" if run.failed else ""
    print(f"Built {built} of {len(wikis)} wikis{failed}. {took(started)}")
    return 1 if run.failed else 0


def import_names_db(old_path: str, names_dir: str) -> int:
    """One-off: split a names.db from before per-language files (every language in one table)
    into names_dir, a language at a time, with how each was built. A language already in
    names_dir is left alone. The old file is only read; delete it once this is done."""
    if not os.path.exists(old_path):
        print(f"No {old_path}.", file=sys.stderr)
        return 1
    os.makedirs(names_dir, exist_ok=True)
    old = sqlite3.connect(f"file:{urllib.parse.quote(old_path)}?mode=ro", uri=True)
    tables = {r[0] for r in old.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}

    def rows(sql: str, table: str) -> list:
        return old.execute(sql).fetchall() if table in tables else []
    built = {lang: (names, at) for lang, names, at in rows("SELECT language, names, built_at FROM names_built", "names_built")}
    runs = {lang: (sha, secs) for lang, sha, secs in rows("SELECT language, sha256, seconds FROM names_runs", "names_runs")}
    counts = dict(rows("SELECT language, entities FROM names_counts", "names_counts"))
    stage_times: dict[str, list] = {}
    for lang, stage, secs in rows("SELECT language, stage, seconds FROM names_stage_times", "names_stage_times"):
        stage_times.setdefault(lang, []).append((stage, secs))
    old.close()
    started = time.monotonic()
    for i, wiki in enumerate(sorted(built), 1):
        dest = language_path(names_dir, wiki)
        if os.path.exists(dest):
            print(f"  {wiki} ({i} of {len(built)}): already in {names_dir}; left alone", flush=True)
            continue
        part = dest + ".importing"
        if os.path.exists(part):
            os.remove(part)
        conn = sqlite3.connect(part, uri=True)  # uri: so the ATTACH below can open the old file read-only
        _fill_pragmas(conn)
        conn.executescript("PRAGMA journal_mode=OFF;" + LANGUAGE_SCHEMA)
        conn.execute("ATTACH DATABASE ? AS o", (f"file:{urllib.parse.quote(old_path)}?mode=ro",))
        with conn:
            conn.execute("INSERT INTO names (name, entity, title) SELECT name, entity, title FROM o.names"
                         " WHERE language = ? ORDER BY name", (wiki,))
            conn.execute(ENTITY_INDEX)
            n = conn.execute("SELECT COUNT(*) FROM names").fetchone()[0]
            entities = counts.get(wiki)
            if entities is None:
                entities = conn.execute("SELECT COUNT(DISTINCT entity) FROM names").fetchone()[0]
            sha256, seconds = runs.get(wiki, (None, None))
            conn.execute("INSERT INTO build (names, entities, built_at, sha256, seconds) VALUES (?, ?, ?, ?, ?)",
                         (n, entities, built[wiki][1], sha256, seconds))
            conn.executemany("INSERT INTO stage_times (stage, seconds) VALUES (?, ?)", stage_times.get(wiki, []))
        conn.execute("DETACH DATABASE o")
        conn.close()
        os.replace(part, dest)
        print(f"  {wiki} ({i} of {len(built)}): {n:,} names. {took(started)}", flush=True)
    print(f"Done: {len(built)} languages in {names_dir}. {old_path} can be deleted.")
    return 0

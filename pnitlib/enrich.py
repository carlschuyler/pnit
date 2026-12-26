"""Enriching: the queue `pnit enrich` (the enricher, in enricher/) works through, its claims, and its progress output."""

from __future__ import annotations

import contextlib
import threading
import time
from collections import Counter, defaultdict
from collections.abc import Callable, Sequence
from datetime import datetime, timezone

from pnitlib.content import summarize
from pnitlib.db import DB, Row


class _Dots:
    """Progress on stdout: done/total from progress() at the start, then a dot per item, and
    " done/total" and a new line every `every` items. With repeat=False, dots are held until the
    line is done, and a line whose done/total equals the previous line is left out. A message on
    stderr first ends the line of dots, if there is one."""

    def __init__(self, progress: Callable[[], tuple[int, int]], every: int = 50, *, repeat: bool = True) -> None:
        self.open = False
        self.count, self.progress, self.every, self.repeat = 0, progress, every, repeat
        self.buf = ""
        self.shown: tuple[int, int] | None = None  # done/total on the last line printed

    def start(self) -> None:
        """The counts before the first dot."""
        done, total = self.progress()
        print(f"{done}/{total}", flush=True)

    def dot(self) -> None:
        self.count += 1
        if self.repeat:
            print(".", end="", flush=True)
        else:
            self.buf += "."
        self.open = True
        if self.count % self.every == 0:
            done, total = self.progress()
            if not self.repeat and (done, total) == self.shown:
                self.buf = ""
                self.open = False
                return
            self.shown = (done, total)
            if self.repeat:
                print(f" {done}/{total}", flush=True)
            else:
                print(f"{self.buf} {done}/{total}", flush=True)
                self.buf = ""
            self.open = False

    def end_line(self) -> None:
        if not self.repeat and self.buf:
            print(self.buf, flush=True)
            self.buf = ""
            self.open = False
        elif self.open:
            print(flush=True)
            self.open = False


class Timings:
    """Seconds spent per part of a run, added up from any thread (see timed)."""

    def __init__(self) -> None:
        self.seconds: dict[str, float] = defaultdict(float)
        self._lock = threading.Lock()

    def add(self, part: str, seconds: float) -> None:
        with self._lock:
            self.seconds[part] += seconds

    @contextlib.contextmanager
    def timed(self, part: str):
        started = time.monotonic()
        try:
            yield
        finally:
            self.add(part, time.monotonic() - started)


ENRICH_CLAIM_TTL = 30 * 60  # seconds before another run may take over a claimed story
# Bump when `pnit enrich` must redo stories already enriched (new fields or a changed NER
# pass). Stories with pnit_enriched.version below this re-enter the queue; their entities are
# updated in place (e.g. empty kinds filled). 1: entity kinds (PER/LOC/ORG/MISC). 2: where each
# entity is in the story (pnit_story_mentions). 3: a name not found as written is looked up in its
# dictionary form ("Праге" -> "Прага", spaCy's lemmatizers; see enricher/lemmas.py). 4: names found by spaCy's NER
# and GLiNER together, on a GPU (entities/entities/gliner_names.py, BothFinder; see `pnit enrich --compare-ner`).
ENRICH_VERSION = 4
# Of a story's body, at most this many characters (cut at a word) go to the NER model: longer than
# almost any article, while a runaway body (a whole page of markup) can't exceed spaCy's limit
# of 1,000,000 or its memory (about 1 GB per 100,000 characters).
ENRICH_MAX_TEXT = 50_000


def enrich_text(title: str, body: str) -> str:
    """The text `pnit enrich` reads of a story; pnit_story_mentions' positions are in it."""
    return f"{title}. {summarize(body or '', ENRICH_MAX_TEXT)}"


def claim_stories(conn: DB, run: str, ids: list[str]) -> set[str]:
    """Claim these stories for this run; returns those it got (not claimed by another run)."""
    now = int(time.time())
    conn.execute("DELETE FROM pnit_enrich_claims WHERE claimed_at < ?", (now - ENRICH_CLAIM_TTL,))
    conn.executemany(
        "INSERT INTO pnit_enrich_claims (story, run, claimed_at) VALUES (?, ?, ?) ON CONFLICT DO NOTHING",
        [(i, run, now) for i in ids],
    )
    conn.commit()
    if not ids:
        return set()
    rows = conn.execute(
        f"SELECT story FROM pnit_enrich_claims WHERE run = ? AND story IN ({', '.join('?' * len(ids))})", [run, *ids]
    )
    return {r["story"] for r in rows}


def release_claims(conn: DB, run: str) -> None:
    conn.execute("DELETE FROM pnit_enrich_claims WHERE run = ?", (run,))
    conn.commit()


ENRICH_HALF_LIFE_HOURS = 24.0  # a story's enrich priority halves with every this many hours of age


def enrich_priority(published_at: str, now: float) -> float:
    """How soon `pnit enrich` gets to a story: newest first, 1 halved for every
    ENRICH_HALF_LIFE_HOURS of age. Undated stories come last (0)."""
    try:
        when = datetime.fromisoformat(published_at.replace("Z", "+00:00"))
    except ValueError:
        return 0.0
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    age_hours = max(0.0, (now - when.timestamp()) / 3600)
    return 0.5 ** (age_hours / ENRICH_HALF_LIFE_HOURS)


def enrich_done_sql(alias: str = "e") -> str:
    """SQL predicate: this pnit_enriched row is current for ENRICH_VERSION."""
    return f"{alias}.version >= {int(ENRICH_VERSION)}"


def enrich_pending_sql(doc_alias: str = "d") -> str:
    """SQL predicate: document needs enrich (never done, or done under an older ENRICH_VERSION)."""
    return (f"NOT EXISTS (SELECT 1 FROM pnit_enriched e WHERE e.story = {doc_alias}.id"
            f" AND {enrich_done_sql('e')})")


def enrich_progress(conn: DB) -> tuple[int, int]:
    """(stories at the current ENRICH_VERSION, stories in all)."""
    done = conn.execute(
        f"SELECT COUNT(*) AS n FROM pnit_enriched WHERE {enrich_done_sql('pnit_enriched')}"
    ).fetchone()["n"]
    total = conn.execute("SELECT COUNT(*) AS n FROM pnit_documents").fetchone()["n"]
    return done, total


def mark_enriched(conn: DB, ids: Sequence[str], when: int | None = None) -> None:
    """Record that these stories were enriched at ENRICH_VERSION (insert or bump version)."""
    if not ids:
        return
    at = int(time.time()) if when is None else when
    conn.executemany(
        "INSERT INTO pnit_enriched (story, enriched_at, version) VALUES (?, ?, ?)"
        " ON CONFLICT (story) DO UPDATE SET enriched_at = excluded.enriched_at, version = excluded.version",
        [(i, at, ENRICH_VERSION) for i in ids],
    )


def mark_for_redo(conn: DB, n: int) -> int:
    """Put the n stories most recently enriched at ENRICH_VERSION back in the queue (their version one below it), so
    the next run enriches them again: work for the pipeline to time. Returns how many."""
    marked = conn.execute(
        "UPDATE pnit_enriched SET version = ? WHERE version = ? AND story IN"
        " (SELECT story FROM pnit_enriched WHERE version = ? ORDER BY enriched_at DESC, story LIMIT ?)",
        (ENRICH_VERSION - 1, ENRICH_VERSION, ENRICH_VERSION, n),
    ).rowcount
    conn.commit()
    return marked


REDO_IN = 500  # ids per UPDATE in mark_stories_for_redo: under SQLite's older bound of 999 variables


def mark_stories_for_redo(conn: DB, ids: Sequence[str]) -> int:
    """Put these stories, those at ENRICH_VERSION, back in the queue (as mark_for_redo). Returns how many."""
    marked = 0
    for i in range(0, len(ids), REDO_IN):
        part = list(ids[i:i + REDO_IN])
        marked += conn.execute(
            f"UPDATE pnit_enriched SET version = ? WHERE version = ? AND story IN ({', '.join('?' * len(part))})",
            (ENRICH_VERSION - 1, ENRICH_VERSION, *part),
        ).rowcount
    conn.commit()
    return marked


def enrich_ranking(conn: DB) -> list[dict]:
    """Sources with stories not at ENRICH_VERSION yet, in the order `pnit enrich` gets to them:
    by the enrich_priority of their best such story. {source, waiting, priority}."""
    now = time.time()
    best: dict[str, float] = {}
    waiting: Counter = Counter()
    for r in conn.execute(
        f"SELECT d.source, d.published_at FROM pnit_documents d WHERE {enrich_pending_sql('d')}"
    ):
        waiting[r["source"]] += 1
        p = enrich_priority(r["published_at"] or "", now)
        best[r["source"]] = max(best.get(r["source"], 0.0), p)
    return [{"source": src, "waiting": waiting[src], "priority": best[src]}
            for src in sorted(best, key=lambda x: (-best[x], x.casefold()))]


def _enrich_waiting_sql() -> str:
    """SQL predicate on pnit_documents d: needs enrich and no run has a live claim on it (param: the claim cutoff)."""
    return (f"{enrich_pending_sql('d')}"
            " AND NOT EXISTS (SELECT 1 FROM pnit_enrich_claims c WHERE c.story = d.id AND c.claimed_at >= ?)")


def enrich_languages(conn: DB) -> list[str]:
    """The story languages (as stored, '' for none) with stories waiting for enrich and unclaimed, the
    most waiting first: the order `pnit enrich --by-language` takes them in."""
    return [r["language"] for r in conn.execute(
        f"SELECT COALESCE(d.language, '') AS language, COUNT(*) AS n FROM pnit_documents d WHERE {_enrich_waiting_sql()}"
        " GROUP BY COALESCE(d.language, '') ORDER BY n DESC, language", (int(time.time()) - ENRICH_CLAIM_TTL,))]


def _enrich_queue(conn: DB, limit: int, skip: set[str], language: str | None = None) -> list[Row]:
    """Up to limit stories not at ENRICH_VERSION yet, not claimed by a run and not in skip (and, given a
    language, only those stored in it; '' for none), newest first
    (as enrich_priority ranks them), undated last: ordered and limited by the database, so only those
    stories are read. published_at sorts as text, so stories hours apart in different UTC offsets may
    come in either order, which a priority halving each ENRICH_HALF_LIFE_HOURS doesn't notice."""
    skipped = sorted(skip)
    not_skipped = f" AND d.id NOT IN ({', '.join('?' * len(skipped))})" if skipped else ""
    in_language = " AND COALESCE(d.language, '') = ?" if language is not None else ""
    return conn.execute(
        f"SELECT d.id, d.title, d.body, d.language, d.words FROM pnit_documents d"
        f" WHERE {_enrich_waiting_sql()}{not_skipped}{in_language}"
        " ORDER BY CASE WHEN d.published_at IS NULL OR d.published_at = '' THEN 1 ELSE 0 END, d.published_at DESC, d.id"
        " LIMIT ?",
        (int(time.time()) - ENRICH_CLAIM_TTL, *skipped, *([language] if language is not None else []), limit),
    ).fetchall()


def timing_report(timings: Timings, wall: float) -> str:
    """Where a run's time went, by part."""
    parts = sorted(timings.seconds.items(), key=lambda kv: -kv[1])
    accounted = sum(v for _k, v in parts)
    lines = [f"Timings over {wall:.1f}s:"]
    lines += [f"  {k:<20} {v:8.1f}s  {100 * v / wall if wall else 0:5.1f}%" for k, v in parts]
    lines.append(f"  {'other':<20} {max(0.0, wall - accounted):8.1f}s")
    return "\n".join(lines)

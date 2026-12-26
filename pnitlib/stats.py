"""Article stats and data stats: what the stories and tables hold."""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Sequence
from typing import NamedTuple

from pnitlib.api_shapes import ArticleStats, DataStats, LengthBucket
from pnitlib.content import word_count
from pnitlib.db import DB, SCHEMA
from pnitlib.enrich import enrich_done_sql
from pnitlib.stories import _document_where

SPLIT_COLUMNS = {"pnit_documents": ("raw_payload", "body")}  # data_stats also sizes these columns on their own


def count_words(conn: DB, batch: int = 1000, enriched: bool = False) -> int:
    """Fill in words for the stories not counted yet (stored before migration 025, or copied in by
    sync), a batch at a time. enriched: only those already at ENRICH_VERSION, which `pnit enrich`
    will not redo; the rest are counted when it enriches them. Returns how many."""
    extra = ""
    if enriched:
        extra = (f" AND EXISTS (SELECT 1 FROM pnit_enriched e WHERE e.story = pnit_documents.id"
                 f" AND {enrich_done_sql('e')})")
    done = 0
    while rows := conn.execute(f"SELECT id, body FROM pnit_documents WHERE words < 0{extra} LIMIT ?", (batch,)).fetchall():
        conn.executemany("UPDATE pnit_documents SET words = ? WHERE id = ?", [(word_count(r["body"]), r["id"]) for r in rows])
        conn.commit()
        done += len(rows)
    return done


def _nice(x: float) -> int:
    """The smallest of 1, 2, 5, 10, 20, 50, … at least x."""
    step = 1
    while True:
        for m in (1, 2, 5):
            if step * m >= x:
                return step * m
        step *= 10


class _Ranges(NamedTuple):
    """article_stats' word-count ranges: n_equal of width up to the 99th percentile's, stopping where
    the final window (the top 1000 words, final_low to the longest) starts; between them, if there is
    room, one tail range from tail_low."""
    width: int
    top: int
    n_equal: int
    tail_low: int
    final_low: int
    has_tail: bool

    @classmethod
    def of(cls, longest: int, p99: int, bins: int) -> _Ranges:
        final_low = max(0, longest - 1000)  # last bar, inclusive: the top 1000 words, not below 0
        width = _nice(max(1, p99) / bins)
        top = p99 // width + 1  # equal ranges up to the 99th percentile's
        n_equal = min(top, (final_low + width - 1) // width) if final_low else 0
        return cls(width, top, n_equal, top * width, final_low, top * width < final_low)

    @property
    def slots(self) -> int:
        return self.n_equal + (1 if self.has_tail else 0) + 1

    def slot(self, words: int) -> int:
        """Which range a story of that many words falls in."""
        if words >= self.final_low:
            return self.slots - 1
        if self.has_tail and words // self.width >= self.top:
            return self.n_equal
        return words // self.width


def _bucket(low: int, high: int, sources: Counter[str]) -> LengthBucket:
    """A range's bar: its stories, and up to ten sources with the most of them (a tie: the earlier name)."""
    ranked = sorted(sources.items(), key=lambda item: (-item[1], item[0].casefold(), item[0]))
    return {"low": low, "high": high, "stories": sum(sources.values()),
            "sources": [{"source": source, "stories": n} for source, n in ranked[:10]]}


def article_stats(conn: DB, viewer: str | None, sources: Sequence[str] = (), bins: int = 40) -> ArticleStats:
    """How long the stories are, in words (their raw text's): of those viewer sees from sources (none:
    every source) that already have a count, in equal ranges up to the 99th percentile, then one
    range for the rest short of the longest 1000 words, then that range itself,
    [max(0, longest - 1000), longest]. Stories not counted yet (words < 0) are left out; `pnit enrich`
    counts them. Each range lists up to ten sources with the most stories in it; a tie goes to the
    earlier name."""
    where, params = _document_where(conn, sources=list(sources), viewer=viewer)
    where.append("words >= 0")
    rows = conn.execute(
        "SELECT words, source FROM pnit_documents WHERE " + " AND ".join(where), params).fetchall()
    if not rows:
        return {"stories": 0, "empty": 0, "median": 0, "p90": 0, "longest": 0, "buckets": []}
    words = sorted(r["words"] for r in rows)
    at = lambda p: words[int(p * (len(words) - 1))]
    longest = words[-1]
    g = _Ranges.of(longest, at(0.99), bins)
    by_slot: list[Counter[str]] = [Counter() for _ in range(g.slots)]
    for r in rows:
        by_slot[g.slot(r["words"])][r["source"]] += 1
    buckets: list[LengthBucket] = [_bucket(i * g.width, min((i + 1) * g.width, g.final_low) - 1, by_slot[i]) for i in range(g.n_equal)]
    if g.has_tail and by_slot[g.n_equal]:
        buckets.append(_bucket(g.tail_low, g.final_low - 1, by_slot[g.n_equal]))
    buckets.append(_bucket(g.final_low, longest, by_slot[-1]))
    return {"stories": len(words), "empty": sum(1 for w in words if w == 0), "median": at(0.5), "p90": at(0.9),
            "longest": longest, "buckets": buckets}


LONG_WORDS_LISTED = 200  # the longest of pnit_long_words that Data stats lists


def data_stats(conn: DB) -> DataStats:
    """How much is stored, and over what dates, to decide what to prune: story totals, stories and
    text per month published (newest first; undated as month ""), and each table's rows and
    approximate data size (the bytes of its values as text: no indexes or storage overhead),
    with the database's real size on disk. A full scan of every table. The published range leaves out
    1970-01-01, the epoch (a zero timestamp, not a real date), in any offset."""
    t = conn.execute(
        "SELECT COUNT(*) AS stories,"
        " MIN(CASE WHEN published_at >= '1970-01-02' THEN published_at END) AS oldest,"
        " MAX(CASE WHEN published_at >= '1970-01-02' THEN published_at END) AS newest,"
        " SUM(CASE WHEN COALESCE(published_at, '') = '' THEN 1 ELSE 0 END) AS undated,"
        " MIN(fetched_at) AS first_fetched, MAX(fetched_at) AS last_fetched"
        " FROM pnit_documents"
    ).fetchone()
    months = conn.execute(
        "SELECT SUBSTR(COALESCE(published_at, ''), 1, 7) AS month, COUNT(*) AS stories,"
        " SUM(COALESCE(OCTET_LENGTH(body), 0)) AS body, SUM(COALESCE(OCTET_LENGTH(raw_payload), 0)) AS raw_payload"
        " FROM pnit_documents GROUP BY SUBSTR(COALESCE(published_at, ''), 1, 7) ORDER BY month DESC"
    ).fetchall()
    tables = []
    for table in sorted(re.findall(r"CREATE TABLE IF NOT EXISTS (\w+)", "".join(SCHEMA)) + ["pnit_migrations"]):
        columns = [d[0] for d in conn.execute(f"SELECT * FROM {table} LIMIT 0").description]
        # OCTET_LENGTH, not LENGTH: bytes, which Postgres reads from a stored value's header without
        # decompressing it, where counting characters decompresses every value.
        length = {c: f"COALESCE(OCTET_LENGTH(CAST({c} AS TEXT)), 0)" for c in columns}
        split = [c for c in SPLIT_COLUMNS.get(table, ()) if c in length]
        parts = "".join(f", SUM({length[c]}) AS {c}" for c in split)
        r = conn.execute(f"SELECT COUNT(*) AS n, SUM({' + '.join(length.values())}) AS size{parts} FROM {table}").fetchone()
        tables.append({"table": table, "rows": int(r["n"]), "bytes": int(r["size"] or 0),
                       "columns": {c: int(r[c] or 0) for c in split}})
    long = conn.execute(
        "SELECT w.story, d.source, d.title, d.canonical_url, w.part, w.chars, w.word FROM pnit_long_words w"
        " JOIN pnit_documents d ON d.id = w.story ORDER BY w.chars DESC, w.story, w.part, w.start LIMIT ?",
        (LONG_WORDS_LISTED,)).fetchall()
    return {
        "stories": int(t["stories"]),
        "oldest": t["oldest"],
        "newest": t["newest"],
        "undated": int(t["undated"] or 0),
        "first_fetched": t["first_fetched"],
        "last_fetched": t["last_fetched"],
        "database_bytes": conn.size_bytes(),
        "months": [{"month": m["month"], "stories": int(m["stories"]), "body": int(m["body"]),
                    "raw_payload": int(m["raw_payload"])} for m in months],
        "tables": tables,
        "long_words": [{"story": r["story"], "source": r["source"], "title": r["title"], "url": r["canonical_url"] or "",
                        "part": r["part"], "chars": int(r["chars"]), "word": r["word"]} for r in long],
    }

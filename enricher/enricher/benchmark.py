"""`pnit enrich --benchmark`: how fast this machine enriches, stage by stage, writing nothing.

The same stories on every machine (the first by id), so runs on different machines compare: the
database's round trip, reading the sample, loading the models, NER, and resolving names (the
names tables and the lemmatizers). It ends with an estimate for the stories still waiting."""

from __future__ import annotations

import os
import platform
import socket
import statistics
import time
from typing import Callable

from pnitlib.db import DB
from pnitlib.enrich import enrich_progress

from entities.lemmas import MODELS, Lemmas
from entities.names import Finder
from entities.resolve import Names

SAMPLE = 1000  # stories, by default
ROUND_TRIPS = 20


def _timed(label: str, f: Callable[[], object]) -> tuple[object, float]:
    started = time.monotonic()
    out = f()
    seconds = time.monotonic() - started
    print(f"  {label:<28} {seconds:8.2f}s", flush=True)
    return out, seconds


def _gpu() -> str:
    """Whether spaCy could use a GPU here (CuPy with CUDA); enrich doesn't ask for one."""
    try:
        from thinc.util import gpu_is_available
    except ImportError:
        return "unknown"
    return "available (unused)" if gpu_is_available() else "none"


def _round_trip(conn: DB) -> float:
    """The median seconds of a trivial query."""
    seconds = []
    for _ in range(ROUND_TRIPS):
        started = time.monotonic()
        conn.execute("SELECT 1").fetchone()
        seconds.append(time.monotonic() - started)
    return statistics.median(seconds)


def benchmark(conn: DB, names: Names, finder_of: Callable[[DB], Finder], sample: int,
              story_text: Callable, resolve_batch: Callable) -> int:
    """Time each stage of enriching sample stories, without storing anything. finder_of,
    story_text and resolve_batch are enrich's own (passed in, so this times what enrich runs)."""
    import spacy

    print(f"Machine: {socket.gethostname()}, {platform.system()} {platform.machine()}, {os.cpu_count()} CPUs,"
          f" Python {platform.python_version()}, spaCy {spacy.__version__}, GPU {_gpu()}")
    print(f"Sample: {sample} stories, the first by id. Nothing is written.")
    print("Stage                              time")

    rtt, _ = _timed("db: round trip (median)", lambda: _round_trip(conn))
    rows, _ = _timed("db: read sample", lambda: conn.execute(
        "SELECT id, title, body, language, words FROM pnit_documents ORDER BY id LIMIT ?", (sample,)).fetchall())
    if not rows:
        print("No stories to benchmark.")
        return 1
    finder, _ = _timed("db: common words", lambda: finder_of(conn))
    texts = [(story_text(r), r["language"] or "en") for r in rows]
    chars = sum(len(t) for t, _ in texts)

    _, load_ner = _timed("load: NER model", lambda: finder.mentions([("Warm up.", "en")]))
    lemmas = Lemmas()
    languages = sorted({language.split("-")[0].lower() for _, language in texts} & set(MODELS))
    _, load_lemmas = _timed(f"load: lemmatizers ({len(languages)})",
                            lambda: [lemmas.lemma("Warm", language) for language in languages])

    found, ner = _timed("ner", lambda: finder.mentions(texts))
    f, resolved = _timed("resolve", lambda: resolve_batch(names, lemmas, rows, found))

    n = len(rows)
    compute = ner + resolved
    print(f"\nround trip {1000 * rtt:.1f} ms; NER {n / ner:.0f} stories/s ({chars / ner / 1000:.0f}k chars/s);"
          f" resolve {n / resolved:.0f} stories/s; {f.resolved} of {f.mentions} names resolved")
    print(f"Compute (NER + resolve): {n / compute:.0f} stories/s, {3600 * n / compute:,.0f} stories/hour;"
          f" models load once a run, {load_ner + load_lemmas:.1f}s")
    done, total = enrich_progress(conn)
    waiting = total - done
    if waiting:
        print(f"{waiting:,} stories waiting: about {waiting * compute / n / 60:.0f} minutes of compute here,"
              f" plus the database's writes")
    return 0

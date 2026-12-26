"""`pnit enrich --names-report`: per language, its dumps, names, entities and build status.
Only reads (the names files, the dump cache), so it can run while a build does."""

from __future__ import annotations

import os
import re
import sys
import time
from collections.abc import Callable
from typing import Optional

from entities.resolve import build_info, built_languages, language_path

from . import build

_DUMP_FILE = re.compile(r"^(\w+?)wiki-(page_props|page|redirect)-\d{14}\.sql\.gz(\.part)?$")
_STAGE_FILE = re.compile(r"^(\w+?)-(page_props|page|redirect|names|fill)\.db(\.progress|\.done|\.indexing|\.merging|\.sorting)?$")


def _hashed(path: str) -> Optional[str]:
    """A dump's SHA-256 if already worked out (see build.file_hash), else None: no reading it."""
    kept = path + ".sha256"
    if os.path.exists(kept) and os.path.getmtime(kept) >= os.path.getmtime(path):
        with open(kept) as f:
            return f.read().strip()
    return None


def report(names_dir: str, dumps_dir: str, wikis: list[str]) -> list[dict]:
    """One row per language (these wikis, and any with names or dumps): {language, dumps (bytes
    downloaded), partial (bytes of downloads in progress), names, entities, built_at, seconds
    (its last build took), status}."""
    langs: dict[str, dict] = {}

    def row(wiki: str) -> dict:
        return langs.setdefault(wiki, {"language": wiki, "dumps": 0, "partial": 0, "files": {}, "names": None,
                                       "entities": None, "built_at": None, "sha256": None, "seconds": None,
                                       "downloading": 0, "parse": {}, "filling": False, "finished": set(),
                                       "indexing": False, "merging": False, "sorting": False, "fill": None,
                                       "stages": {}})

    for wiki in wikis:
        row(wiki)
    _read_dumps(dumps_dir, row)
    _read_staging(os.path.join(dumps_dir, "staging"), row)
    for wiki in built_languages(names_dir):
        info = build_info(language_path(names_dir, wiki))
        if info is not None:
            row(wiki).update(names=info["names"], entities=info["entities"], built_at=info["built_at"],
                             sha256=info["sha256"], seconds=info["seconds"], stages=info["stages"])
    for r in langs.values():
        r["status"] = _status(r)
        r["pipeline"] = pipeline(r)
    return sort_rows(list(langs.values()), "status")


def _read_dumps(dumps_dir: str, row: Callable[[str], dict]) -> None:
    """Each language's downloaded dumps (bytes and files) and those still downloading."""
    if not os.path.isdir(dumps_dir):
        return
    for name in os.listdir(dumps_dir):
        m = _DUMP_FILE.match(name)
        if not m:
            continue
        r = row(m.group(1))
        size = os.path.getsize(os.path.join(dumps_dir, name))
        if m.group(3):
            r["partial"] += size
            r["downloading"] += 1
        else:
            r["dumps"] += size
            r["files"][m.group(2)] = os.path.join(dumps_dir, name)


def _read_staging(stage_dir: str, row: Callable[[str], dict]) -> None:
    """Each language's build stages under way or finished, from the files and markers in staging."""
    for name in os.listdir(stage_dir) if os.path.isdir(stage_dir) else []:
        m = _STAGE_FILE.match(name)
        if not m:
            continue
        r = row(m.group(1))
        if m.group(3) == ".done":  # finished (see build.mark_finished), kept for a restart
            r["finished"].add(m.group(2))
        elif m.group(3) == ".indexing":  # a parse that has read its dump, building its index
            r["indexing"] = True
        elif m.group(3) == ".merging":
            r["merging"] = True
        elif m.group(3) == ".sorting":  # a fill that has collected its names, sorting them
            r["sorting"] = True
        elif m.group(3):  # .progress: "<done> <total>", bytes parsed or page ids filled
            _read_progress(os.path.join(stage_dir, name), m.group(2), r)
        elif m.group(2) in ("names", "fill"):
            r["filling"] = True


def _read_progress(path: str, table: str, r: dict) -> None:
    """A .progress file's "<done> <total>": the fill's, for names, else that table's parse."""
    try:
        with open(path) as f:
            done, size = (int(x) for x in f.read().split())
    except (OSError, ValueError):  # gone, or being replaced: next time
        return
    if table == "names":
        r["filling"], r["fill"] = True, (done, size)
    else:
        r["parse"][table] = (done, size)


STAGES = ("download", "parse", "fill", "sort", "merge")
_COLOURS = {"done": "\033[32m", "current": "\033[34m", "future": "\033[90m"}  # green, blue, gray
_PLAIN = {"done": "#", "current": ">", "future": "."}  # without colour


def pipeline(r: dict) -> list[str]:
    """Each of STAGES for a language: done, current or future. Downloads and parsing can be
    current together: a dump parses as soon as it is downloaded."""
    filled = "names" in r["finished"]
    parsed = filled or all(t in r["finished"] for t in build.TABLES)
    busy = r["downloading"] or r["parse"] or r["filling"] or r["finished"] or r["merging"]
    if not busy:
        if r["built_at"] is not None:
            return ["done"] * len(STAGES)
        return ["done" if len(r["files"]) == len(build.TABLES) else "future"] + ["future"] * (len(STAGES) - 1)
    download = _state(len(r["files"]) == len(build.TABLES) and not r["downloading"], True)
    parse = _state(parsed or r["filling"], r["parse"] or r["finished"])
    fill = _state(filled or r["sorting"], r["filling"])
    sort = _state(filled, r["sorting"])
    # The merge is current while the build's .merging marker is there, else still to come.
    return [download, parse, fill, sort, _state(False, r["merging"])]


def _state(done: object, current: object) -> str:
    """A stage's state: done, else current, else future."""
    return "done" if done else "current" if current else "future"


def boxes(states: list[str], colour: bool) -> str:
    """The pipeline as boxes: green done, blue current, gray future (or #, > and . without colour)."""
    if colour:
        return "".join(f"{_COLOURS[s]}■\033[0m" for s in states)
    return "".join(_PLAIN[s] for s in states)


def _colour() -> bool:
    """Colour on a terminal, or anywhere with FORCE_COLOR set (e.g. under `watch -c`), unless
    NO_COLOR is set (https://no-color.org)."""
    if os.environ.get("NO_COLOR"):
        return False
    return bool(os.environ.get("FORCE_COLOR")) or sys.stdout.isatty()


def _filling(r: dict) -> str:
    if r["sorting"]:
        return "sorting"
    done, total = r["fill"] or (0, 0)
    return f"filling {100 * done / total:.0f}%" if total else "filling"


def _parsing(r: dict) -> str:
    # Of the dumps it has: those parsed or being parsed, and those downloaded, waiting.
    sizes = {t: size for t, (_done, size) in r["parse"].items()}
    sizes.update({t: os.path.getsize(p) for t, p in r["files"].items() if t not in sizes and os.path.exists(p)})
    done = sum(d for d, _size in r["parse"].values())
    total = sum(sizes.values())
    return f"parsing {100 * done / total if total else 0:.0f}%" + (", indexing" if r["indexing"] else "")


def _stage(r: dict) -> str | None:
    """The stage underway after downloading, if any: the furthest along."""
    if r["merging"]:
        return "merging"
    if "names" in r["finished"]:
        return "filled, not merged"
    if r["filling"]:
        return _filling(r)
    if all(t in r["finished"] for t in build.TABLES):
        return "parsed"
    return _parsing(r) if r["parse"] else None


def _built(r: dict) -> str:
    when = time.strftime("%Y-%m-%d %H:%M", time.localtime(r["built_at"]))
    hashes = [_hashed(r["files"][t]) for t in build.TABLES if t in r["files"]]
    if r["sha256"] and len(hashes) == len(build.TABLES) and all(hashes):
        same = build.combined_hash(hashes) == r["sha256"]
        return f"built {when}, {'up to date' if same else 'newer dumps downloaded'}"
    return f"built {when}"


def _status(r: dict) -> str:
    busy = [f"downloading {r['downloading']} of {len(build.TABLES)}"] if r["downloading"] else []
    stage = _stage(r)
    if stage:
        busy.append(stage)
    if busy:
        return ", ".join(busy)
    if r["built_at"] is not None:
        return _built(r)
    if len(r["files"]) == len(build.TABLES):
        return "downloaded, not built"
    return "not started"


# --sort: column -> its value in a row. Numbers sort largest first, text alphabetically, status
# least complete first; a missing value ("-") goes last.
SORTS = {
    "lang": lambda r: r["language"],
    "dumps": lambda r: r["dumps"] + r["partial"],
    "partial": lambda r: r["partial"],
    "names": lambda r: r["names"],
    "entities": lambda r: r["entities"],
    "took": lambda r: r["seconds"],
    "status": lambda r: completeness(r),
}


def completeness(r: dict) -> float:
    """How far along a language is: 1 per stage done, 0.5 per stage current, and a little more
    for a build that's up to date than one with newer dumps downloaded."""
    score = sum({"done": 1.0, "current": 0.5, "future": 0.0}[s] for s in r["pipeline"])
    return score + (0.1 if r["status"].endswith("up to date") else 0)


def sort_rows(rows: list[dict], column: str) -> list[dict]:
    value = SORTS[column]
    present = [r for r in rows if value(r) is not None]
    missing = sorted((r for r in rows if value(r) is None), key=lambda r: r["language"])
    if column == "lang":
        return sorted(present, key=lambda r: r["language"])
    if column == "status":
        return sorted(present, key=lambda r: (value(r), r["language"]))
    return sorted(present, key=lambda r: (-value(r), r["language"])) + missing


TIMED_STAGES = STAGES  # what a language file's stage_times records


def print_report(names_dir: str, dumps_dir: str, wikis: list[str], sort: str = "status", verbose: bool = False) -> None:
    """The report on stdout; verbose adds how long each stage of the last build took."""
    rows = sort_rows(report(names_dir, dumps_dir, wikis), sort)

    def mb(n: int) -> str:
        return f"{n / build.MB:,.0f}" if n else "-"

    def num(n: Optional[int]) -> str:
        return f"{n:,}" if n is not None else "-"

    colour = _colour()
    def seconds(s: Optional[float]) -> str:
        return build.duration(s) if s is not None else "-"

    stages = "".join(f" {s:>11}" for s in TIMED_STAGES) if verbose else ""
    print(f"{'lang':<8} {'dumps MB':>9} {'partial MB':>10} {'names':>12} {'entities':>12} {'took':>11}{stages}  status")
    for r in rows:
        times = "".join(f" {seconds(r['stages'].get(s)):>11}" for s in TIMED_STAGES) if verbose else ""
        print(f"{r['language']:<8} {mb(r['dumps']):>9} {mb(r['partial']):>10} {num(r['names']):>12} "
              f"{num(r['entities']):>12} {seconds(r['seconds']):>11}{times}  {boxes(r['pipeline'], colour)} {r['status']}")
    built = [r for r in rows if r["built_at"] is not None and r["names"] is not None]
    legend = " ".join(f"{boxes([s], colour)} {s}" for s in ("done", "current", "future"))
    print(f"\nPipeline: {' > '.join(STAGES)}; {legend}.")
    print(f"{len(rows)} languages, {len(built)} built: {sum(r['names'] for r in built):,} names."
          f" Dumps: {mb(sum(r['dumps'] for r in rows))} MB downloaded, {mb(sum(r['partial'] for r in rows))} MB in progress"
          f" ({dumps_dir}).")
    files = [language_path(names_dir, w) for w in built_languages(names_dir)]
    if files:
        print(f"Names: {len(files)} files, {mb(sum(os.path.getsize(f) for f in files))} MB ({names_dir}).")
    else:
        print(f"No names yet ({names_dir}).")

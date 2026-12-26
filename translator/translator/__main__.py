"""`pnit translate`: take requests from the translation queue (pnit_translation_queue), oldest first,
translate each story's raw text and keep it (pnit_translations), with the entities found in it (where
this machine has the names tables), until the queue has been empty for --idle seconds (0 with --forever:
never). It doesn't look at who asked or at any feature flag: the web app decides what goes in the queue."""

from __future__ import annotations

import argparse
import os
import re
import secrets
import signal
import socket
import sys
import threading
import time
from collections.abc import Sequence
from typing import Callable

from pnitlib.articles import (
    article_text,
    claim_translations,
    finish_translation,
    store_translation,
)
from pnitlib.db import DB
from pnitlib.migrations import connect

PASS = 10  # requests claimed at a time
POLL = 5.0  # seconds between looks at an empty queue
IDLE = 60.0  # seconds of an empty queue before a run is done

Translate = Callable[[Sequence[str], str, str], list[str]]
# A kept translation's entities found and stored, its story labelled again (story, language); False: not here.
Enrich = Callable[[DB, str, str], bool]
# Kept translations waiting for their entities (others', e.g. made in readers' browsers), some done: how many.
EnrichWaiting = Callable[[DB], int]


class Unavailable(Exception):
    """This pair can't be translated here (no model, or it couldn't be fetched)."""


_lock = threading.Lock()


def _load_cublas() -> bool:
    """Load cuBLAS 12, which CTranslate2 needs on a GPU: the gpu extra's (nvidia-cublas-cu12), else the
    system's. Loaded here, by path, CTranslate2's own load of it by name finds it, with no LD_LIBRARY_PATH."""
    import ctypes

    paths = []
    try:
        import nvidia.cublas  # the gpu extra

        paths += [os.path.join(d, "lib", "libcublas.so.12") for d in nvidia.cublas.__path__]
    except ImportError:
        pass
    for path in [*paths, "libcublas.so.12"]:
        try:
            ctypes.CDLL(path, mode=ctypes.RTLD_GLOBAL)
            return True
        except OSError:
            continue
    return False


def choose_device() -> str:
    """Where Argos translates: ARGOS_DEVICE_TYPE if set; else "cuda" when CTranslate2 sees a GPU and cuBLAS
    loads (the gpu extra); else "cpu". Set before Argos is first imported (it reads its settings then)."""
    if os.environ.get("ARGOS_DEVICE_TYPE"):
        return os.environ["ARGOS_DEVICE_TYPE"]
    try:
        import ctranslate2

        if ctranslate2.get_cuda_device_count() < 1:
            return "cpu"
    except Exception:  # noqa: BLE001 - no CTranslate2 GPU support here: the CPU
        return "cpu"
    return "cuda" if _load_cublas() else "cpu"


def _pair(from_code: str, to_code: str):
    """An installed Argos translation from_code -> to_code, downloading its model the first time.
    None if Argos has no model for the pair."""
    from argostranslate import package, translate

    def installed():
        langs = {lang.code: lang for lang in translate.get_installed_languages()}
        a, b = langs.get(from_code), langs.get(to_code)
        return a.get_translation(b) if a and b else None

    with _lock:
        found = installed()
        if found:
            return found
        package.update_package_index()
        for p in package.get_available_packages():
            if p.from_code == from_code and p.to_code == to_code:
                print(f"Downloading the Argos {from_code} -> {to_code} model…", flush=True)
                package.install_from_path(p.download())
                return installed()
    return None


def _name(code: str) -> str:
    """A language's English name (hy: Armenian), or its code if it has none."""
    import langcodes

    name = langcodes.Language.get(code).display_name()
    return code if name.startswith("Unknown language") else name


def _named(message: str, codes: Sequence[str]) -> str:
    """message with each of codes after "language" named, the first time: "language ms (Malay)";
    after that just "language"."""
    for code in codes:
        seen = []

        def name(m: re.Match, code: str = code) -> str:
            seen.append(code)
            return f"{m[1]} {code} ({_name(code)})" if len(seen) == 1 else m[1]

        message = re.sub(rf"(?i)\b(language) {re.escape(code)}\b", name, message)
    return " ".join(message.split())


def argos(texts: Sequence[str], from_language: str, to_language: str) -> list[str]:
    """texts translated by Argos Translate; through English when it has no model for the pair."""
    a, b = from_language.split("-")[0].lower(), to_language.split("-")[0].lower()
    try:
        direct = _pair(a, b)
        steps = [direct] if direct else [] if "en" in (a, b) else [_pair(a, "en"), _pair("en", b)]
    except Exception as e:
        raise Unavailable(f"Couldn't get a translation model: {e}") from e
    if not steps or not all(steps):
        raise Unavailable(f"No translation model for {_name(a)} to {_name(b)}")
    out = list(texts)
    try:
        for step in steps:
            out = [step.translate(t) if t else t for t in out]
    except Exception as e:  # e.g. stanza: "No processors to load for language ms."
        raise Unavailable(_named(str(e), (a, b))) from e
    return out


def translate_one(conn: DB, story: str, language: str, translate: Translate, requested_at: int = 0,
                  enrich: Enrich | None = None) -> str:
    """Translate one request and keep it, then enrich it (enrich); returns "" when done, else why it couldn't
    (any error in translating, e.g. a language the sentence splitter doesn't know, fails only this request).
    An error in enriching doesn't: the translation is kept, and waits for the enricher."""
    text = article_text(conn, story, None, language)
    if text is None:
        return "The story is gone"
    if text["translation"]:
        return ""
    if not text["language"]:
        return "The story's language isn't known"
    try:
        title, *paragraphs = translate([text["title"], *text["paragraphs"]], text["language"], language)
    except Unavailable as e:
        return str(e)
    except Exception as e:  # Argos and its libraries raise whatever they like
        return str(e)
    store_translation(conn, story, language, title, paragraphs, method="server", requested_at=requested_at)
    if enrich is not None:
        try:
            enrich(conn, story, language)
        except Exception as e:  # noqa: BLE001 - the translation's kept; the enricher finds its entities later
            conn.rollback()
            print(f"{story} -> {language}: kept, but finding its entities failed ({e})", file=sys.stderr, flush=True)
    return ""


def run(conn: DB, name: str, translate: Translate, poll: float = POLL, idle: float = IDLE, forever: bool = False,
        minutes: float | None = None, newest: bool = False, enrich: Enrich | None = None,
        enrich_waiting: EnrichWaiting | None = None) -> int:
    """Translate requests until the queue has been empty for idle seconds (never, with forever), or, with
    minutes, until that long has passed (the story under way is finished; those claimed and not started go
    back to the queue: see main). newest: the most recently published stories first. enrich: each translation's
    entities (see translate_one); enrich_waiting: with nothing to translate, the other kept translations waiting
    for theirs (work, like translating: not idle). Returns how many it translated."""
    done = 0
    idle_since = None
    until = None if minutes is None else time.monotonic() + minutes * 60
    while until is None or time.monotonic() < until:
        batch = claim_translations(conn, name, PASS, newest)
        if not batch:
            if enrich_waiting is not None:
                try:
                    n = enrich_waiting(conn)
                except Exception as e:  # noqa: BLE001 - the translations wait; the queue is what matters
                    conn.rollback()
                    print(f"Finding waiting translations' entities failed ({e})", file=sys.stderr, flush=True)
                    n = 0
                if n:
                    print(f"Found the entities in {n} waiting translation{'s' if n != 1 else ''}.", flush=True)
                    idle_since = None
                    continue
            idle_since = idle_since or time.monotonic()
            if not forever and time.monotonic() - idle_since >= idle:
                return done
            conn.rollback()  # no transaction open while it waits (one holds back vacuum)
            time.sleep(poll)
            continue
        idle_since = None
        for r in batch:
            if until is not None and time.monotonic() >= until:
                print(f"Time's up ({minutes:g} minutes).", flush=True)
                return done
            started = time.monotonic()
            error = translate_one(conn, r["story"], r["language"], translate, r["requested_at"], enrich)
            finish_translation(conn, r["story"], r["language"], error)
            print(f"{r['story']} -> {r['language']}: {error or 'translated'} ({time.monotonic() - started:.1f}s)", flush=True)
            done += 0 if error else 1
    print(f"Time's up ({minutes:g} minutes).", flush=True)
    return done


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="pnit translate", description=__doc__.split("\n\n")[0])
    p.add_argument("--poll", type=float, default=POLL, help=f"Seconds between looks at an empty queue (default {POLL})")
    p.add_argument("--idle", type=float, default=IDLE, help=f"Seconds of an empty queue before it's done (default {IDLE})")
    p.add_argument("--forever", action="store_true", help="Keep waiting for requests; never done")
    p.add_argument("--minutes", type=float, help="Stop after this many minutes (the story under way is finished)")
    p.add_argument("--newest", action="store_true", help="The most recently published stories first (else the oldest requests)")
    return p


def _terminated(_signum: int, _frame: object) -> None:
    for s in (signal.SIGTERM, signal.SIGHUP):  # once: another (uv passes them on too) mustn't cut the release short
        signal.signal(s, signal.SIG_IGN)
    raise KeyboardInterrupt


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.poll < 0 or args.idle < 0 or (args.minutes is not None and args.minutes <= 0):
        print("--poll and --idle can't be negative, nor --minutes 0 or less.", file=sys.stderr)
        return 2
    signal.signal(signal.SIGTERM, _terminated)
    signal.signal(signal.SIGHUP, _terminated)  # what WSL sends when wsl.exe goes (a Windows task ended)
    from entities.translations import TranslationEnricher  # loads nothing until the first translation

    device = choose_device()
    os.environ["ARGOS_DEVICE_TYPE"] = device  # before Argos is imported (_pair)
    print(f"Translating on the {'GPU' if device == 'cuda' else 'CPU'} (ARGOS_DEVICE_TYPE={device}).", flush=True)

    conn = connect()
    name = f"{socket.gethostname()}:{os.getpid()}:{secrets.token_hex(4)}"
    enrich = TranslationEnricher()
    try:
        done = run(conn, name, argos, args.poll, args.idle, args.forever, args.minutes, args.newest, enrich, enrich.waiting)
        print(f"Translated {done}.")
    except KeyboardInterrupt:
        return 130
    finally:  # however it ends, its claims go back to the queue for the next run
        conn.rollback()
        conn.execute("UPDATE pnit_translation_queue SET claimed_by = '' WHERE claimed_by = ?", (name,))
        conn.commit()
        conn.close()
        enrich.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())

"""The names tables: each Wikipedia's article titles and redirects, with the Wikidata item each
names, one SQLite file per language (<wiki>.db) in a directory of their own (NAMES_DIR), apart
from the app's database: reference data, large, and rebuilt from the dumps (see the enricher's build). A
language's file is built aside and moved into place whole, so readers see the old one or the
new one, never half of either. Read here."""

from __future__ import annotations

import functools
import os
import sqlite3
import urllib.parse
from typing import Optional

# Default: the repo's enricher/names (the enricher builds them there).
NAMES_DIR = os.environ.get("PNIT_NAMES_DIR") or os.path.join(
    os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))), "enricher", "names")

# One language's file.
LANGUAGE_SCHEMA = """
CREATE TABLE names (
    name TEXT PRIMARY KEY,  -- an article's title or a redirect's, normalized (see normalize)
    entity TEXT NOT NULL,   -- the Wikidata item of the article
    title TEXT NOT NULL     -- the article's title, as in its URL
);
CREATE TABLE build (        -- one row: how this file was built
    names INTEGER NOT NULL,
    entities INTEGER NOT NULL,  -- distinct
    built_at INTEGER,           -- when it was moved into place
    sha256 TEXT,                -- of the contents of the dumps it was built from (see build.dumps_hash)
    seconds REAL                -- how long it took, from its first download or parse to in place
);
CREATE TABLE stage_times (  -- how long each stage took: download, parse, fill, sort, merge
    stage TEXT PRIMARY KEY,
    seconds REAL NOT NULL
);
"""
ENTITY_INDEX = "CREATE INDEX names_entity ON names (entity)"  # made once the names are in: one sorted pass


def language_path(names_dir: str, wiki: str) -> str:
    return os.path.join(names_dir, f"{wiki}.db")


def built_languages(names_dir: str) -> list[str]:
    """The wikis with a names file in names_dir."""
    if not os.path.isdir(names_dir):
        return []
    return sorted(f[:-3] for f in os.listdir(names_dir) if f.endswith(".db"))


def _read_only(path: str) -> sqlite3.Connection:
    return sqlite3.connect(f"file:{urllib.parse.quote(path)}?mode=ro", uri=True)


def build_info(path: str) -> Optional[dict]:
    """A language file's build row and stage_times: {names, entities, built_at, sha256, seconds,
    stages: {stage: seconds}}, or None if it can't be read."""
    try:
        conn = _read_only(path)
        try:
            r = conn.execute("SELECT names, entities, built_at, sha256, seconds FROM build").fetchone()
            stages = dict(conn.execute("SELECT stage, seconds FROM stage_times").fetchall())
        finally:
            conn.close()
    except sqlite3.Error:
        return None
    if r is None:
        return None
    return dict(zip(("names", "entities", "built_at", "sha256", "seconds"), r), stages=stages)


def normalize(name: str) -> str:
    """How names are compared: underscores as spaces, runs of space as one, case folded."""
    return " ".join(name.replace("_", " ").split()).casefold()


def wiki_of(language: str) -> str:
    """The wiki of a story's language: 'pt-BR' -> 'pt'; no language -> 'en'."""
    return (language or "en").lower().split("-")[0].split("_")[0]


_URL_SAFE = "_()',!:-.~"  # left as they are in an article's URL; the rest is percent-encoded


def article_url(wiki: str, title: str) -> str:
    return f"https://{wiki}.wikipedia.org/wiki/{urllib.parse.quote(title, safe=_URL_SAFE)}"


CACHED = 50_000  # lookups remembered (each kind; some MB): the same names and entities recur across stories


class Names:
    """The names tables in a directory, read-only; a language's file is opened when first needed.
    resolve and article remember their last CACHED answers: a lookup in a large file is a few reads
    from disk when it isn't in memory, slow on a NAS, and stories share many names."""

    def __init__(self, names_dir: str = NAMES_DIR) -> None:
        if not built_languages(names_dir):
            raise FileNotFoundError(names_dir)
        self.names_dir = names_dir
        self.conns: dict[str, Optional[sqlite3.Connection]] = {}
        self.resolve = functools.lru_cache(maxsize=CACHED)(self._resolve)  # type: ignore[method-assign]
        self._article = functools.lru_cache(maxsize=CACHED)(self._lookup_article)

    def _conn(self, wiki: str) -> Optional[sqlite3.Connection]:
        if wiki not in self.conns:
            path = language_path(self.names_dir, wiki)
            self.conns[wiki] = _read_only(path) if os.path.exists(path) else None
        return self.conns[wiki]

    def close(self) -> None:
        self.resolve.cache_clear()
        self._article.cache_clear()
        for conn in self.conns.values():
            if conn is not None:
                conn.close()
        self.conns.clear()

    def languages(self) -> list[str]:
        return built_languages(self.names_dir)

    def _resolve(self, wiki: str, name: str) -> str:
        """The Wikidata item a name means in this wiki, '' if none (or no names for the wiki)."""
        conn = self._conn(wiki)
        r = conn.execute("SELECT entity FROM names WHERE name = ?", (normalize(name),)).fetchone() if conn else None
        return r[0] if r else ""

    def article(self, entity: str, wikis: list[str]) -> tuple[str, str] | None:
        """(label, Wikipedia URL) of an entity's article in the first of these wikis that has one."""
        return self._article(entity, tuple(dict.fromkeys(wikis)))

    def _lookup_article(self, entity: str, wikis: tuple[str, ...]) -> tuple[str, str] | None:
        for wiki in wikis:
            conn = self._conn(wiki)
            r = conn.execute("SELECT title FROM names WHERE entity = ? LIMIT 1", (entity,)).fetchone() if conn else None
            if r:
                return r[0].replace("_", " "), article_url(wiki, r[0])
        return None

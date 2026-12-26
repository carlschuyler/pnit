"""Store: SQLite by default, Postgres when PNIT_APP_DATABASE_URL (for fetching, PNIT_FETCH_DATABASE_URL) is set.
The connection and the tables; connecting (which migrates) is in pnit.py."""

from __future__ import annotations

import contextlib
import urllib.parse
from collections.abc import Mapping, Sequence
from typing import Any

Row = Mapping[str, Any]

# Every table is prefixed pnit_, so pnit can share a database with other apps.
# The tables of rows that belong to a story (by its id, column story): deleted with it.
STORY_TABLES = (
    "pnit_user_likes",
    "pnit_story_entities",
    "pnit_story_labels",
    "pnit_story_mentions",
    "pnit_enriched",
    "pnit_enrich_claims",
    "pnit_translations",
    "pnit_translation_mentions",
    "pnit_long_words",
)

SCHEMA = [
    """
    CREATE TABLE IF NOT EXISTS pnit_documents (
        id            TEXT PRIMARY KEY,
        source        TEXT NOT NULL,
        source_type   TEXT NOT NULL,
        title         TEXT NOT NULL,
        body          TEXT,
        author        TEXT,
        published_at  TEXT,
        canonical_url TEXT,
        tags          TEXT,
        language      TEXT,
        raw_payload   TEXT,
        fetched_at    TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS pnit_users (
        email         TEXT PRIMARY KEY,
        password_hash TEXT NOT NULL,
        created_at    BIGINT NOT NULL
    )
    """,
    # Emailed set-password links; only the SHA-256 of each token is stored.
    """
    CREATE TABLE IF NOT EXISTS pnit_tokens (
        digest     TEXT PRIMARY KEY,
        email      TEXT NOT NULL,
        created_at BIGINT NOT NULL,
        expires_at BIGINT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS pnit_sessions (
        digest     TEXT PRIMARY KEY,
        email      TEXT NOT NULL,
        expires_at BIGINT NOT NULL
    )
    """,
    # Language each source's feed declares (primary subtag, e.g. "en"), refreshed on every fetch.
    """
    CREATE TABLE IF NOT EXISTS pnit_source_languages (
        source   TEXT PRIMARY KEY,
        language TEXT NOT NULL
    )
    """,
    # Each user's preferred languages: the default for the language dropdown.
    """
    CREATE TABLE IF NOT EXISTS pnit_user_languages (
        username TEXT NOT NULL,
        language TEXT NOT NULL,
        PRIMARY KEY (username, language)
    )
    """,
    # Website of each source (its feed's home link), refreshed on every fetch.
    """
    CREATE TABLE IF NOT EXISTS pnit_source_sites (
        source TEXT PRIMARY KEY,
        url    TEXT NOT NULL
    )
    """,
    # What each source's feed says about itself (RSS channel description, Atom subtitle), refreshed on every fetch.
    """
    CREATE TABLE IF NOT EXISTS pnit_source_about (
        source TEXT PRIMARY KEY,
        about  TEXT NOT NULL
    )
    """,
    # Each source's labels, for everyone (see record_labels: admins change them on the Sources page).
    # STARTER_LABEL marks the starter sources (see starter_sources).
    """
    CREATE TABLE IF NOT EXISTS pnit_source_labels (
        source TEXT NOT NULL,
        label  TEXT NOT NULL,
        PRIMARY KEY (source, label)
    )
    """,
    # Stories each user has liked (the heart on a story).
    """
    CREATE TABLE IF NOT EXISTS pnit_user_likes (
        username TEXT NOT NULL,
        story    TEXT NOT NULL,
        liked_at BIGINT NOT NULL,
        PRIMARY KEY (username, story)
    )
    """,
    # Features each user has turned on in Preferences (see FEATURES).
    """
    CREATE TABLE IF NOT EXISTS pnit_user_features (
        username TEXT NOT NULL,
        feature  TEXT NOT NULL,
        PRIMARY KEY (username, feature)
    )
    """,
    # Each user's preferred sources: the default selection of the source picker.
    """
    CREATE TABLE IF NOT EXISTS pnit_user_sources (
        username TEXT NOT NULL,
        source   TEXT NOT NULL,
        PRIMARY KEY (username, source)
    )
    """,
    # Each user's personal feeds (Preferences > Personal Sources): fetched with the others, their stories
    # shown only to that user. name overrides the feed's own title; '' to keep it.
    """
    CREATE TABLE IF NOT EXISTS pnit_user_feeds (
        username TEXT NOT NULL,
        url      TEXT NOT NULL,
        name     TEXT NOT NULL,
        PRIMARY KEY (username, url)
    )
    """,
    # API connectors (by name, see API_CONNECTORS), each in one user's Personal Sources: fetched with the
    # others, their stories shown only to that user. A connector in nobody's isn't fetched.
    """
    CREATE TABLE IF NOT EXISTS pnit_user_connectors (
        connector TEXT PRIMARY KEY,
        username  TEXT NOT NULL
    )
    """,
    # Migration 008's personas (sets of languages, sources, features); migration 009 made each a
    # persona rule. Kept so those migrations run on a new database; otherwise unused.
    """
    CREATE TABLE IF NOT EXISTS pnit_personas (
        username TEXT NOT NULL,
        name     TEXT NOT NULL,
        PRIMARY KEY (username, name)
    )
    """,
    # A persona's languages: the default for the language picker.
    """
    CREATE TABLE IF NOT EXISTS pnit_persona_languages (
        username TEXT NOT NULL,
        persona  TEXT NOT NULL,
        language TEXT NOT NULL,
        PRIMARY KEY (username, persona, language)
    )
    """,
    # A persona's sources: the default selection of the source picker.
    """
    CREATE TABLE IF NOT EXISTS pnit_persona_sources (
        username TEXT NOT NULL,
        persona  TEXT NOT NULL,
        source   TEXT NOT NULL,
        PRIMARY KEY (username, persona, source)
    )
    """,
    # Features a persona has turned on (see FEATURES).
    """
    CREATE TABLE IF NOT EXISTS pnit_persona_features (
        username TEXT NOT NULL,
        persona  TEXT NOT NULL,
        feature  TEXT NOT NULL,
        PRIMARY KEY (username, persona, feature)
    )
    """,
    # The public moods (see Moods), here from the start so that migrations before 039 (which seeds
    # it from rules.txt) can read it while saving users' moods.
    "CREATE TABLE IF NOT EXISTS pnit_public_moods (name TEXT PRIMARY KEY, position INTEGER NOT NULL, definition TEXT NOT NULL)",
    # Each user's own moods (see Moods). mood: unused since migration 011.
    """
    CREATE TABLE IF NOT EXISTS pnit_rules (
        username TEXT NOT NULL,
        name     TEXT NOT NULL,
        mood     INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY (username, name)
    )
    """,
    # A rule's clauses: literal `position` of clause `clause`, one row per value (any of them).
    """
    CREATE TABLE IF NOT EXISTS pnit_rule_literals (
        username TEXT NOT NULL,
        rule     TEXT NOT NULL,
        clause   INTEGER NOT NULL,
        position INTEGER NOT NULL,
        negated  INTEGER NOT NULL DEFAULT 0,
        kind     TEXT NOT NULL,
        value    TEXT NOT NULL,
        PRIMARY KEY (username, rule, clause, position, value)
    )
    """,
    # Features a mood turns on (see FEATURES).
    """
    CREATE TABLE IF NOT EXISTS pnit_rule_features (
        username TEXT NOT NULL,
        rule     TEXT NOT NULL,
        feature  TEXT NOT NULL,
        PRIMARY KEY (username, rule, feature)
    )
    """,
    # Each story's labels: its feed's (origin "feed", see record_labels), and any a classifier gives it.
    """
    CREATE TABLE IF NOT EXISTS pnit_story_labels (
        story  TEXT NOT NULL,
        label  TEXT NOT NULL,
        origin TEXT NOT NULL,
        PRIMARY KEY (story, label, origin)
    )
    """,
    "CREATE INDEX IF NOT EXISTS pnit_story_labels_label ON pnit_story_labels (label, story)",
    # "Words" (runs without whitespace) in a story's title or body longer than full-text search indexes
    # (see long_words), for a person to look at (Admin > Data stats): where, how long, and how it starts.
    """
    CREATE TABLE IF NOT EXISTS pnit_long_words (
        story TEXT NOT NULL,
        part  TEXT NOT NULL,
        start INTEGER NOT NULL,
        chars INTEGER NOT NULL,
        word  TEXT NOT NULL,
        PRIMARY KEY (story, part, start)
    )
    """,
    # At most one row: held by the fetch that is running, from any process (web or CLI).
    """
    CREATE TABLE IF NOT EXISTS pnit_fetch_lock (
        name        TEXT PRIMARY KEY,
        username    TEXT NOT NULL,
        acquired_at BIGINT NOT NULL
    )
    """,
    # Items each feed (by URL) or API connector (by name) returned on its last fetch;
    # the next fetch goes largest first.
    """
    CREATE TABLE IF NOT EXISTS pnit_feed_sizes (
        feed  TEXT PRIMARY KEY,
        items INTEGER NOT NULL
    )
    """,
    # Outcome of each feed's (by URL) or API connector's (by name) last fetch: the source name
    # its stories carry, and its error, '' if it worked.
    """
    CREATE TABLE IF NOT EXISTS pnit_feed_status (
        feed   TEXT PRIMARY KEY,
        source TEXT NOT NULL,
        error  TEXT NOT NULL
    )
    """,
    # Entities: Wikidata ids found in stories by `pnit enrich`.
    # Lookup cache: each capitalised name, per language, and the Wikidata item it names ('' if none).
    """
    CREATE TABLE IF NOT EXISTS pnit_entity_cache (
        language TEXT NOT NULL,
        surface  TEXT NOT NULL,
        entity   TEXT NOT NULL,
        PRIMARY KEY (language, surface)
    )
    """,
    # Wikidata item -> its English (else first available) label, and its NER kind (PER, LOC,
    # ORG, MISC, or '' when unknown: capitalised-run fallback or not yet typed).
    """
    CREATE TABLE IF NOT EXISTS pnit_entities (
        entity TEXT PRIMARY KEY,
        label  TEXT NOT NULL,
        kind   TEXT NOT NULL DEFAULT ''
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS pnit_story_entities (
        story  TEXT NOT NULL,
        entity TEXT NOT NULL,
        PRIMARY KEY (story, entity)
    )
    """,
    # The paywalled sources (PAYWALL_LABEL) a user subscribes to: for them, those sources' stories are PAID_LABEL.
    """
    CREATE TABLE IF NOT EXISTS pnit_user_paid (
        username TEXT NOT NULL,
        source   TEXT NOT NULL,
        PRIMARY KEY (username, source)
    )
    """,
    # Where in a story enrich found each entity: [start, end) in enrich_text(title, body), and the text there.
    """
    CREATE TABLE IF NOT EXISTS pnit_story_mentions (
        story  TEXT NOT NULL,
        start  INTEGER NOT NULL,
        stop   INTEGER NOT NULL,
        entity TEXT NOT NULL,
        surface TEXT NOT NULL,
        PRIMARY KEY (story, start)
    )
    """,
    # Wikidata item -> its Wikipedia article (English, else in a language it was found in); '' if none.
    """
    CREATE TABLE IF NOT EXISTS pnit_entity_links (
        entity TEXT PRIMARY KEY,
        url    TEXT NOT NULL
    )
    """,
    # Stories a `pnit enrich` run is working on, so concurrent runs (from several machines)
    # skip them. A claim older than ENRICH_CLAIM_TTL is from a run that died, and lapses.
    """
    CREATE TABLE IF NOT EXISTS pnit_enrich_claims (
        story      TEXT PRIMARY KEY,
        run        TEXT NOT NULL,
        claimed_at BIGINT NOT NULL
    )
    """,
    # Stories `pnit enrich` has processed, with or without entities. version is ENRICH_VERSION
    # at the time; bump that constant when enrich must redo stories (e.g. a new field on entities).
    """
    CREATE TABLE IF NOT EXISTS pnit_enriched (
        story       TEXT PRIMARY KEY,
        enriched_at BIGINT NOT NULL,
        version     INTEGER NOT NULL DEFAULT 0
    )
    """,
    # Progress of the latest fetch: one row per feed or API connector, in fetch order.
    # status: pending, running, done, error or skipped.
    """
    CREATE TABLE IF NOT EXISTS pnit_fetch_progress (
        position INTEGER PRIMARY KEY,
        name     TEXT NOT NULL,
        status   TEXT NOT NULL,
        added    INTEGER NOT NULL,
        seen     INTEGER NOT NULL,
        detail   TEXT NOT NULL
    )
    """,
    # Audit log of completed fetches: when, who started it (a username, or "cli"), how many new stories.
    """
    CREATE TABLE IF NOT EXISTS pnit_fetches (
        fetched_at BIGINT NOT NULL,
        username   TEXT NOT NULL,
        added      INTEGER NOT NULL
    )
    """,
    # The starter sources (labelled STARTER_LABEL) each user has had, so one added later reaches
    # them once (see give_new_starters). shown: they've been told it was added to My Sources.
    """
    CREATE TABLE IF NOT EXISTS pnit_starters_given (
        username TEXT NOT NULL,
        source   TEXT NOT NULL,
        given_at BIGINT NOT NULL,
        shown    INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY (username, source)
    )
    """,
    # A story's raw text (article_paragraphs) translated into `language` in a reader's browser (the
    # translated raw text page), title and paragraphs (body: joined by a blank line). The first stays.
    """
    CREATE TABLE IF NOT EXISTS pnit_translations (
        story         TEXT NOT NULL,
        language      TEXT NOT NULL,
        title         TEXT NOT NULL,
        body          TEXT NOT NULL,
        translated_at BIGINT NOT NULL,
        PRIMARY KEY (story, language)
    )
    """,
    # Where in a translation (pnit_translations) the enricher found each entity: part 0 is the title,
    # 1… its paragraphs; [start, stop) in that part's text, and the text there.
    """
    CREATE TABLE IF NOT EXISTS pnit_translation_mentions (
        story    TEXT NOT NULL,
        language TEXT NOT NULL,
        part     INTEGER NOT NULL,
        start    INTEGER NOT NULL,
        stop     INTEGER NOT NULL,
        entity   TEXT NOT NULL,
        surface  TEXT NOT NULL,
        PRIMARY KEY (story, language, part, start)
    )
    """,
    # Stories waiting to be translated into `language` by the translator (`pnit translate`, an app of
    # its own), oldest first. A run claims a row (claimed_by, claimed_at) and deletes it once the
    # translation is in pnit_translations; error: why it couldn't, once it has failed TRANSLATION_ATTEMPTS
    # times (attempts, migration 033); then it's left for a reader to see.
    """
    CREATE TABLE IF NOT EXISTS pnit_translation_queue (
        story        TEXT NOT NULL,
        language     TEXT NOT NULL,
        requested_at BIGINT NOT NULL,
        claimed_by   TEXT NOT NULL DEFAULT '',
        claimed_at   BIGINT NOT NULL DEFAULT 0,
        error        TEXT NOT NULL DEFAULT '',
        PRIMARY KEY (story, language)
    )
    """,
    # When `pnit sync` last copied from each source database into this one (source: its name, no password), so the
    # next copies only what changed since (see commands/sync.py).
    """
    CREATE TABLE IF NOT EXISTS pnit_sync_marks (
        source     TEXT PRIMARY KEY,
        started_at BIGINT NOT NULL
    )
    """,
    # What the pipeline is doing after its fetch (enriching, copying to the site), for the site to show: one row
    # (id 1), see pnitlib/stage.py. stage '': none.
    """
    CREATE TABLE IF NOT EXISTS pnit_pipeline_stage (
        id         INTEGER PRIMARY KEY,
        stage      TEXT NOT NULL DEFAULT '',
        done       INTEGER NOT NULL DEFAULT 0,
        total      INTEGER NOT NULL DEFAULT 0,
        detail     TEXT NOT NULL DEFAULT '',
        started_at BIGINT NOT NULL DEFAULT 0,
        updated_at BIGINT NOT NULL DEFAULT 0
    )
    """,
    # When each stage of the pipeline's latest run (fetch, enrich, copy) started and ended (0: not yet), for the
    # fetch page's timings (pnitlib/stage.py).
    """
    CREATE TABLE IF NOT EXISTS pnit_pipeline_timings (
        stage      TEXT PRIMARY KEY,
        started_at BIGINT NOT NULL,
        ended_at   BIGINT NOT NULL DEFAULT 0
    )
    """,
    # Each piece of the pipeline's work (a feed fetched, an enrich pass, a copy, a vacuum): when it started, how long
    # it took, how many stories it did; for the fetch page's averages (pnitlib/stage.py). Kept STAGE_TIMES_KEEP.
    """
    CREATE TABLE IF NOT EXISTS pnit_stage_times (
        stage      TEXT NOT NULL,
        started_at BIGINT NOT NULL,
        seconds    REAL NOT NULL,
        stories    BIGINT NOT NULL DEFAULT 0
    )
    """,
    "CREATE INDEX IF NOT EXISTS pnit_stage_times_stage ON pnit_stage_times (stage, started_at)",
    # How many stories each source has, per owner ('' for everyone's): pnit_documents counted ahead, so pages
    # don't count it on every load. Kept by whatever adds or removes stories (see refresh_source_counts).
    """
    CREATE TABLE IF NOT EXISTS pnit_source_counts (
        owner   TEXT NOT NULL,
        source  TEXT NOT NULL,
        stories BIGINT NOT NULL,
        PRIMARY KEY (owner, source)
    )
    """,
    # Fetches asked for on the site (Admin > Fetch), waiting for the fetcher (`pnit fetch --production`),
    # which takes them all at once. feeds: the keys asked for (see fetch_choices), one per line; '': every feed.
    """
    CREATE TABLE IF NOT EXISTS pnit_fetch_requests (
        requested_at BIGINT NOT NULL,
        requested_by TEXT NOT NULL,
        feeds        TEXT NOT NULL DEFAULT '',
        PRIMARY KEY (requested_at, requested_by)
    )
    """,
]


class DB:
    """One connection to either backend. SQL is written once, with '?' placeholders
    and syntax both SQLite and Postgres accept; rows are read by column name."""

    def __init__(self, conn: Any, postgres: bool, target: str, url: str = "") -> None:
        self._deferring = 0
        self.conn = conn
        self.postgres = postgres
        self.target = target  # human-readable: which database this is (no password)
        self.url = url  # Postgres: for a second connection that watches this one; secret, never log

    def execute(self, sql: str, params: Sequence[object] = ()) -> Any:
        if self.postgres:
            sql = sql.replace("?", "%s")
        return self.conn.execute(sql, params)

    def executemany(self, sql: str, rows: Sequence[Sequence[object]]) -> None:
        if self.postgres:
            sql = sql.replace("?", "%s")
            with self.conn.cursor() as cur:
                cur.executemany(sql, rows)
        else:
            self.conn.executemany(sql, rows)

    def commit(self) -> None:
        if not self._deferring:
            self.conn.commit()

    @contextlib.contextmanager
    def one_commit(self):
        """Inside, commit() calls are put off and done once at the end: one round trip instead of
        many when the database is across a network."""
        self._deferring += 1
        try:
            yield self
        finally:
            self._deferring -= 1
        if not self._deferring:
            self.conn.commit()

    def rollback(self) -> None:
        self.conn.rollback()

    def begin_write(self) -> None:
        """Start a transaction that already holds the write lock. SQLite needs this (BEGIN
        IMMEDIATE, its own syntax) for a read-then-write transaction to wait for another writer
        instead of failing "database is locked"; Postgres locks as it goes, so it's a no-op there."""
        if not self.postgres:
            self.conn.execute("BEGIN IMMEDIATE")

    def size_bytes(self) -> int:
        """The whole database's size on disk (for SQLite, the main file without its WAL). No
        portable SQL does this, so each backend has its own."""
        if self.postgres:
            return int(self.execute("SELECT pg_database_size(current_database()) AS n").fetchone()["n"])
        pages = self.execute("PRAGMA page_count").fetchone()[0]
        return pages * self.execute("PRAGMA page_size").fetchone()[0]

    def vacuum(self, table: str) -> None:
        """Make the space of table's deleted rows reusable and refresh its planner statistics.
        Postgres: VACUUM (ANALYZE), outside a transaction (it can't run in one), without the lock
        VACUUM FULL takes. SQLite reuses freed pages by itself, so only ANALYZE. No portable SQL."""
        self.conn.commit()
        if not self.postgres:
            self.conn.execute(f"ANALYZE {table}")
            self.conn.commit()
            return
        self.conn.autocommit = True
        try:
            self.conn.execute(f"VACUUM (ANALYZE) {table}")
        finally:
            self.conn.autocommit = False

    def close(self) -> None:
        self.conn.close()


def is_database_url(where: str) -> bool:
    return where.startswith(("postgres://", "postgresql://"))


def safe_url(url: str) -> str:
    """A database URL with its password (and any password= parameter) replaced by ***."""
    parts = urllib.parse.urlsplit(url)
    netloc = parts.netloc
    if "@" in netloc:
        userinfo, host = netloc.rsplit("@", 1)
        netloc = f"{userinfo.split(':', 1)[0]}:***@{host}" if ":" in userinfo else netloc
    query = urllib.parse.urlencode(
        [(k, "***" if k.lower() == "password" else v) for k, v in urllib.parse.parse_qsl(parts.query, keep_blank_values=True)],
        safe="*",
    )
    return urllib.parse.urlunsplit((parts.scheme, netloc, parts.path, query, parts.fragment))

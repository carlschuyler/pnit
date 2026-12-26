"""Connecting: open the store, create its tables and apply the migrations not applied yet."""

from __future__ import annotations

import logging
import os
import sqlite3
import time
from datetime import datetime
from collections import defaultdict
from collections.abc import Callable

from pnitlib.accounts import delete_user
from pnitlib.config import HERE
from pnitlib.connectors import API_CONNECTORS, connector_source
from pnitlib.content import image_url
from pnitlib.db import DB, SCHEMA, is_database_url, safe_url
from pnitlib.feeds import read_feeds_file
from pnitlib.moods import (
    FEATURE_DEFAULTS,
    FEATURES,
    PERSONA_TABLES,
    PUBLIC_PREFIX,
    STARTER_LABEL,
    STARTER_LANGUAGES,
    STARTER_MOOD,
    STARTER_SOURCES_FROM,
    Clause,
    Mood,
    _copied_starter_sources,
    _delete_mood_rows,
    _record_starters,
    give_part_moods,
    give_starter_mood,
    mood_definition,
    refresh_source_counts,
    rules_file_moods,
    save_mood,
    set_default_mood,
    starter_sources,
    user_moods,
)
from pnitlib.progress import _heartbeat, took
from pnitlib.stories import record_long_words, stored_published

log = logging.getLogger("pnit")


DB_PATH = os.path.join(HERE, "pnit.db")
# The app's database (what the web app serves), and the fetch database (where fetching and enriching write; the
# app's database unless set). Postgres URLs; with neither, the SQLite file DB_PATH.
APP_DB_ENV, FETCH_DB_ENV = "PNIT_APP_DATABASE_URL", "PNIT_FETCH_DATABASE_URL"


def _database_envs(fetch: bool) -> tuple[str, ...]:
    """The variables that name the database, in the order they're tried: the fetch database's falls back to the app's."""
    return (FETCH_DB_ENV, APP_DB_ENV) if fetch else (APP_DB_ENV,)


def database_url(fetch: bool = False) -> str:
    """The app's database URL ($PNIT_APP_DATABASE_URL), or with fetch the fetch database's
    ($PNIT_FETCH_DATABASE_URL, else the app's); "" for the SQLite file."""
    return next((url for var in _database_envs(fetch) if (url := os.environ.get(var, ""))), "")


def describe_database(where: str | None = None, fetch: bool = False) -> str:
    """Which database a command uses and why, without secrets: where (a path or URL given on the
    command line), else the app's database (with fetch, the fetch database), else the default SQLite file."""
    if where is not None:
        return f"{safe_url(where) if is_database_url(where) else 'SQLite ' + os.path.abspath(where)} (given on the command line)"
    envs = _database_envs(fetch)
    for var in envs:
        url = os.environ.get(var, "")
        if url:
            return f"{safe_url(url)} (from {var})"
    unset = f"{envs[0]} is unset" if len(envs) == 1 else f"{' and '.join(envs)} are unset"
    return f"SQLite {os.path.abspath(DB_PATH)} (the default: {unset})"


SQLITE_WAIT = 30  # seconds


def _use_wal(conn: sqlite3.Connection) -> None:
    """WAL: readers and the writer never block each other (fetches write constantly). A file not
    in WAL yet is switched once; when two connections switch it at the same moment (two processes
    starting together), SQLite fails one at once with "database is locked" instead of waiting, so
    that one retries."""
    deadline = time.monotonic() + SQLITE_WAIT
    while True:
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            return
        except sqlite3.OperationalError as e:
            if "locked" not in str(e) or time.monotonic() > deadline:
                raise
            time.sleep(0.05)


_SET_UP: set[str] = set()  # Postgres URLs this process has brought up to date (SCHEMA and MIGRATIONS)


def connect(db_path: str | None = None, fetch: bool = False) -> DB:
    """Postgres if the app's database is set (with fetch, the fetch database; see database_url) and no
    explicit db_path, else SQLite. db_path may itself be a postgresql:// URL."""
    url = database_url(fetch) if db_path is None else db_path if is_database_url(db_path) else ""
    if url:
        import psycopg  # optional dependency: the `postgres` extra
        from psycopg.rows import dict_row

        conn = psycopg.connect(url, row_factory=dict_row)
        db = DB(conn, postgres=True, target=f"Postgres {conn.info.dbname} on {conn.info.host} as {conn.info.user}", url=url)
    else:
        path = db_path or DB_PATH
        # Wait up to SQLITE_WAIT for another writer instead of failing with "database is locked".
        conn = sqlite3.connect(path, timeout=SQLITE_WAIT)
        _use_wal(conn)
        conn.row_factory = sqlite3.Row
        db = DB(conn, postgres=False, target=f"SQLite {path if path == ':memory:' else os.path.abspath(path)}")
    # Postgres: once per database per process. Every statement is a round trip, and CREATE INDEX IF NOT EXISTS
    # locks its table even when the index is there, waiting for whatever is writing it.
    if not (url and url in _SET_UP):
        for statement in SCHEMA:
            db.execute(statement)
        db.commit()
        migrate(db)
        if url:
            _SET_UP.add(url)
    return db


# Schema changes to tables that already exist, and data repairs, applied once each, in order,
# on connect: SQL, or a function given the connection. Append only: never edit or reorder an
# entry once it has shipped. Additive schema changes only (new columns with defaults); anything
# destructive needs the owner's go-ahead.
def _fix_feed_source_names(db: DB) -> None:
    """Feeds that returned no items had their URL recorded as their source name, and API
    connectors their connector name; give them the name their stories carry (feeds.txt's
    name, connector_source). A feed without a name in feeds.txt keeps its URL."""
    names = {f.url: f.name for f in read_feeds_file() if f.name}
    names.update({n: connector_source(n) for n in API_CONNECTORS})
    for feed, name in names.items():
        db.execute("UPDATE pnit_feed_status SET source = ? WHERE feed = ? AND source = feed", (name, feed))


def rename_source(db: DB, old: str, new: str, url_like: str) -> None:
    """Rename a source everywhere it is stored: its stories (only those whose URL matches
    url_like, in case another feed shares the old name), then, if no stories keep the old name,
    its language, labels, website, feed status, and the rules naming it. Rows that already exist under
    the new name (a fetch since the rename) win; the old ones are dropped."""
    db.execute("UPDATE pnit_documents SET source = ? WHERE source = ? AND canonical_url LIKE ?", (new, old, url_like))
    if db.execute("SELECT 1 FROM pnit_documents WHERE source = ?", (old,)).fetchone():
        return
    db.execute("UPDATE pnit_feed_status SET source = ? WHERE source = ?", (new, old))
    for table, key in [("pnit_source_languages", ()), ("pnit_source_sites", ()), ("pnit_source_about", ()), ("pnit_source_labels", ("label",)),
                       ("pnit_user_sources", ("username",)), ("pnit_persona_sources", ("username", "persona"))]:
        same = "".join(f" AND t.{k} = {table}.{k}" for k in key)
        db.execute(
            f"UPDATE {table} SET source = ? WHERE source = ?"
            f" AND NOT EXISTS (SELECT 1 FROM {table} t WHERE t.source = ?{same})",
            (new, old, new),
        )
        db.execute(f"DELETE FROM {table} WHERE source = ?", (old,))
    # Rules naming the source (kind "source"), as in the tables above.
    db.execute("UPDATE pnit_rule_literals SET value = ? WHERE kind = 'source' AND value = ? AND NOT EXISTS"
               " (SELECT 1 FROM pnit_rule_literals t WHERE t.kind = 'source' AND t.value = ? AND t.username = pnit_rule_literals.username"
               " AND t.rule = pnit_rule_literals.rule AND t.clause = pnit_rule_literals.clause AND t.position = pnit_rule_literals.position)",
               (new, old, new))
    db.execute("DELETE FROM pnit_rule_literals WHERE kind = 'source' AND value = ?", (old,))


# The API keys are this user's: migration 006 gives them the API sources. The site owner's account
# (PNIT_OWNER_EMAIL); unset, nobody's, and 006 skips that step.
API_SOURCES_OWNER = os.environ.get("PNIT_OWNER_EMAIL", "owner@example.com")
# Fetched for everyone (owner ""), not kept in anyone's Personal Sources. The other connectors stay personal.
PUBLIC_CONNECTORS = (
    "The Guardian",
    "The New York Times (top stories)",
    "The New York Times (search)",
)


# The API connectors' labels, as feeds.txt gives feeds theirs.
CONNECTOR_LABELS: dict[str, tuple[str, ...]] = {
    "The New York Times (top stories)": ("paywall",),
    "The New York Times (search)": ("paywall",),
    "Reuters": ("paywall",),
    "Wired": ("paywall",),
}


def _make_api_sources_personal(db: DB) -> None:
    """Put every API connector in API_SOURCES_OWNER's Personal Sources, make the stories already fetched
    from them theirs alone, and drop those sources' labels (their "default" put them in everyone's
    starting selection). Nothing to do in a database without that user."""
    if not db.execute("SELECT 1 FROM pnit_users WHERE email = ?", (API_SOURCES_OWNER,)).fetchone():
        return
    for name in API_CONNECTORS:
        db.execute("INSERT INTO pnit_user_connectors (connector, username) VALUES (?, ?) ON CONFLICT DO NOTHING",
                   (name, API_SOURCES_OWNER))
    sources = sorted({connector_source(name) for name in API_CONNECTORS})
    marks = ", ".join("?" * len(sources))
    db.execute(f"UPDATE pnit_documents SET owner = ? WHERE owner = '' AND source_type <> 'rss' AND source IN ({marks})",
               (API_SOURCES_OWNER, *sources))
    db.execute(f"DELETE FROM pnit_source_labels WHERE source IN ({marks})", sources)


def _public_news_connectors(db: DB) -> None:
    """The Guardian and the New York Times are everyone's sources: drop them from Personal Sources
    and make their API stories public (owner ''). An RSS feed of the same name stays as it is."""
    names = sorted(PUBLIC_CONNECTORS)
    marks = ", ".join("?" * len(names))
    db.execute(f"DELETE FROM pnit_user_connectors WHERE connector IN ({marks})", names)
    sources = sorted({connector_source(name) for name in PUBLIC_CONNECTORS})
    smarks = ", ".join("?" * len(sources))
    db.execute(f"UPDATE pnit_documents SET owner = '' WHERE source_type <> 'rss' AND source IN ({smarks})", sources)


_LEGACY_DEFAULT = "Default"  # migration 008–009 only


def _table_columns(db: DB, table: str) -> set[str]:
    if db.postgres:
        return {r["column_name"] for r in db.execute(
            "SELECT column_name FROM information_schema.columns WHERE table_schema = current_schema() AND table_name = ?",
            (table,))}
    return {r["name"] for r in db.execute(f"PRAGMA table_info({table})")}


def _add_personas(db: DB) -> None:
    """Give pnit_users the active persona, and every user a "Default" persona holding the
    Preferences they had (pnit_user_languages, _sources, _features; left in place, unused)."""
    db.execute("ALTER TABLE pnit_users ADD COLUMN persona TEXT NOT NULL DEFAULT ''")
    db.execute("INSERT INTO pnit_personas (username, name) SELECT email, ? FROM pnit_users", (_LEGACY_DEFAULT,))
    for column, old, new in PERSONA_TABLES:
        db.execute(f"INSERT INTO {new} (username, persona, {column}) SELECT username, ?, {column} FROM {old}"
                   " WHERE username IN (SELECT email FROM pnit_users)", (_LEGACY_DEFAULT,))
    db.execute("UPDATE pnit_users SET persona = ?", (_LEGACY_DEFAULT,))


def _rules_from_personas(db: DB) -> None:
    """Label every story with its feed's labels, and make each persona of migration 008 a persona
    rule of one clause: its sources (none: the sources labeled "default", as it showed) and
    languages, with its features. The persona tables are left in place, unused."""
    db.execute("INSERT INTO pnit_story_labels (story, label, origin) SELECT d.id, l.label, 'feed'"
               " FROM pnit_documents d JOIN pnit_source_labels l ON l.source = d.source ON CONFLICT DO NOTHING")
    values: dict[tuple[str, str, str], list[str]] = defaultdict(list)
    for column, _old, table in PERSONA_TABLES:
        for r in db.execute(f"SELECT username, persona, {column} AS value FROM {table} ORDER BY {column}"):
            values[(r["username"], r["persona"], column)].append(r["value"])
    mood_col = "persona" if "persona" in _table_columns(db, "pnit_rules") else "mood"
    for r in db.execute("SELECT username, name FROM pnit_personas").fetchall():
        user, name = r["username"], r["name"]
        get = lambda column: values[(user, name, column)]
        # One clause of literals (position): its sources (or label default), then its languages.
        literals = [("source", get("source")) if get("source") else ("label", ["default"])]
        if get("language"):
            literals.append(("language", get("language")))
        if db.execute("SELECT 1 FROM pnit_rules WHERE username = ? AND name = ?", (user, name)).fetchone():
            continue
        db.execute(f"INSERT INTO pnit_rules (username, name, {mood_col}) VALUES (?, ?, 1)", (user, name))
        db.executemany("INSERT INTO pnit_rule_literals (username, rule, clause, position, negated, kind, value) VALUES (?, ?, 0, ?, 0, ?, ?)",
                       [(user, name, position, kind, v) for position, (kind, vals) in enumerate(literals) for v in vals])
        db.executemany("INSERT INTO pnit_rule_features (username, rule, feature) VALUES (?, ?, ?)",
                       [(user, name, f) for f in get("feature")])
    db.execute("UPDATE pnit_users SET persona = '' WHERE persona LIKE ?", (PUBLIC_PREFIX + "%",))  # personas.txt's are gone


_WHATEVER = "Whatever"  # migrations 010 and 011 only: what 010 renamed the migrated "Default" to


def _persona_to_mood(db: DB) -> None:
    """Rename persona columns, and the migrated "Default" rule to Whatever."""
    if "persona" in _table_columns(db, "pnit_rules"):
        db.execute("ALTER TABLE pnit_rules RENAME COLUMN persona TO mood")
    user_cols = _table_columns(db, "pnit_users")
    if "persona" in user_cols:
        db.execute("ALTER TABLE pnit_users RENAME COLUMN persona TO default_mood")
    for table, column in [("pnit_rules", "name"), ("pnit_rule_literals", "rule"), ("pnit_rule_features", "rule")]:
        db.execute(f"UPDATE {table} SET {column} = ? WHERE {column} = ?", (_WHATEVER, _LEGACY_DEFAULT))
    if "default_mood" in _table_columns(db, "pnit_users"):
        db.execute("UPDATE pnit_users SET default_mood = ? WHERE default_mood = ?", (_WHATEVER, _LEGACY_DEFAULT))
    elif "persona" in user_cols:
        db.execute("UPDATE pnit_users SET persona = ? WHERE persona = ?", (_WHATEVER, _LEGACY_DEFAULT))


def _starter_moods(db: DB) -> None:
    """Moods become conjunctions of clauses (see Moods). Give every user Normal: their languages from
    before personas (pnit_user_languages, else STARTER_LANGUAGES) ∧ their sources (pnit_user_sources,
    else a copy of STARTER_SOURCES_FROM's), as their default mood; delete Whatever."""
    if "out_of_box" not in _table_columns(db, "pnit_rules"):
        db.execute("ALTER TABLE pnit_rules ADD COLUMN out_of_box INTEGER NOT NULL DEFAULT 0")
    old: dict[tuple[str, str], list[str]] = defaultdict(list)
    for column, table, _new in PERSONA_TABLES[:2]:
        for r in db.execute(f"SELECT username, {column} AS value FROM {table} ORDER BY {column}"):
            old[(r["username"], column)].append(r["value"])
    users = [r["email"] for r in db.execute("SELECT email FROM pnit_users").fetchall()]
    for user in sorted(users, key=lambda u: u != STARTER_SOURCES_FROM):  # theirs first: the others copy it
        _delete_mood_rows(db, user, _WHATEVER)
        db.execute("UPDATE pnit_users SET default_mood = '' WHERE email = ? AND default_mood = ?", (user, _WHATEVER))
        give_starter_mood(db, user, old[(user, "language")], old[(user, "source")])


def _starter_sources_for_all(db: DB) -> None:
    """Every user but STARTER_SOURCES_FROM starts again (none had set up their account): My Sources is a
    copy of STARTER_SOURCES_FROM's, and Normal, their default, is those sources ∧ STARTER_LANGUAGES."""
    sources = tuple(_copied_starter_sources(db))
    if not sources:
        return
    for user in [r["email"] for r in db.execute("SELECT email FROM pnit_users ORDER BY email").fetchall()]:
        if user == STARTER_SOURCES_FROM:
            continue
        own = user_moods(db, user)
        features = tuple(sorted(FEATURE_DEFAULTS))
        save_mood(db, user, Mood("My Sources", [Clause("source", sources)], features),
                  "My Sources" if "My Sources" in own else "")
        save_mood(db, user, Mood(STARTER_MOOD, [Clause("source", sources), Clause("language", STARTER_LANGUAGES)], features),
                  STARTER_MOOD if STARTER_MOOD in own else "")
        set_default_mood(db, user, STARTER_MOOD)


def _part_moods(db: DB) -> None:
    """Give every user My Languages and My Sources from their Normal (see give_part_moods)."""
    for r in db.execute("SELECT email FROM pnit_users").fetchall():
        give_part_moods(db, r["email"])


def _default_ui_features(db: DB) -> None:
    """Turn on FEATURE_DEFAULTS for every existing mood that does not already list them."""
    rows = [(r["username"], r["name"], f)
            for r in db.execute("SELECT username, name FROM pnit_rules")
            for f in FEATURE_DEFAULTS]
    if rows:
        db.executemany(
            "INSERT INTO pnit_rule_features (username, rule, feature) VALUES (?, ?, ?) ON CONFLICT DO NOTHING", rows)


def _user_optional_features(db: DB) -> None:
    """Give FEATURE_DEFAULTS to every user who has no FEATURES-named Optional Features rows."""
    _seed_user_optional_features(db)


def _seed_user_optional_features(db: DB, *, only_stale: bool = False) -> None:
    """Insert FEATURE_DEFAULTS for users with no row whose feature is in FEATURES.
    only_stale: only those who have rows, but none in FEATURES (persona-era junk); leave a
    truly empty set alone (explicit all-off after Preferences save)."""
    for r in db.execute("SELECT email FROM pnit_users"):
        user = r["email"]
        rows = [x["feature"] for x in db.execute(
            "SELECT feature FROM pnit_user_features WHERE username = ?", (user,))]
        known = [f for f in rows if f in FEATURES]
        if known:
            continue
        if only_stale and not rows:
            continue
        db.executemany(
            "INSERT INTO pnit_user_features (username, feature) VALUES (?, ?) ON CONFLICT DO NOTHING",
            [(user, f) for f in sorted(FEATURE_DEFAULTS)])


def _fix_user_optional_features(db: DB) -> None:
    """016 skipped users who only had stale persona feature names; seed FEATURE_DEFAULTS for them."""
    _seed_user_optional_features(db, only_stale=True)


def _entity_kind(db: DB) -> None:
    """NER kind on each entity (PER, LOC, ORG, MISC); empty until `pnit enrich` fills it."""
    if "kind" not in _table_columns(db, "pnit_entities"):
        db.execute("ALTER TABLE pnit_entities ADD COLUMN kind TEXT NOT NULL DEFAULT ''")


def _unaccent(db: DB) -> None:
    """Postgres's unaccent extension, for accent-insensitive full-text search. SQLite has none."""
    if db.postgres:
        db.execute("CREATE EXTENSION IF NOT EXISTS unaccent")


def _text_search(db: DB) -> None:
    """Postgres full-text search over stories (SQLite keeps LIKE; see _text_match_sql): a text search
    configuration per story language Postgres can stem (pnit_en, …; accents folded by unaccent) and
    pnit_simple for the rest (whole words); pnit_ts_config(language) picks one; pnit_story_tsv the
    story's words, title weighted above body, with a GIN index on it (and on entities' names, whole
    words); pnit_query(text) a search's
    words parsed in every configuration, OR'd, as stories' languages differ. Changing any of these
    needs a new migration (and the index rebuilt)."""
    if not db.postgres:
        return
    stemmed = {"ar": "arabic", "hy": "armenian", "eu": "basque", "ca": "catalan", "da": "danish", "nl": "dutch",
               "en": "english", "et": "estonian", "fi": "finnish", "fr": "french", "de": "german", "el": "greek",
               "hi": "hindi", "hu": "hungarian", "id": "indonesian", "ga": "irish", "it": "italian", "lt": "lithuanian",
               "ne": "nepali", "no": "norwegian", "nb": "norwegian", "pt": "portuguese", "ro": "romanian",
               "ru": "russian", "sr": "serbian", "es": "spanish", "sv": "swedish", "ta": "tamil", "tr": "turkish",
               "yi": "yiddish"}
    have = {r["cfgname"] for r in db.execute("SELECT cfgname FROM pg_ts_config")}  # e.g. estonian only from Postgres 18
    stemmed = {code: cfg for code, cfg in stemmed.items() if cfg in have}
    words = "asciiword, asciihword, hword_asciipart, word, hword, hword_part"
    db.execute("CREATE TEXT SEARCH CONFIGURATION pnit_simple (COPY = simple)")
    db.execute(f"ALTER TEXT SEARCH CONFIGURATION pnit_simple ALTER MAPPING FOR {words} WITH unaccent, simple")
    for code, cfg in sorted(stemmed.items()):
        db.execute(f"CREATE TEXT SEARCH CONFIGURATION pnit_{code} (COPY = {cfg})")
        db.execute(f"ALTER TEXT SEARCH CONFIGURATION pnit_{code} ALTER MAPPING FOR {words} WITH unaccent, {cfg}_stem")
    # The functions find the configurations by this search_path, not the caller's: index builds and
    # vacuums run them with only pg_catalog on it (Postgres 17+).
    pinned = "LANGUAGE sql IMMUTABLE SET search_path FROM CURRENT AS"
    cases = " ".join(f"WHEN '{code}' THEN 'pnit_{code}'::regconfig" for code in sorted(stemmed))
    db.execute(f"CREATE FUNCTION pnit_ts_config(TEXT) RETURNS regconfig {pinned}"
               f" $$ SELECT CASE lower($1) {cases} ELSE 'pnit_simple'::regconfig END $$")
    db.execute(f"CREATE FUNCTION pnit_story_tsv(TEXT, TEXT, TEXT) RETURNS tsvector {pinned}"
               " $$ SELECT setweight(to_tsvector(pnit_ts_config($1), coalesce($2, '')), 'A')"
               " || setweight(to_tsvector(pnit_ts_config($1), coalesce($3, '')), 'B') $$")
    parses = " || ".join(f"websearch_to_tsquery('pnit_{code}', $1)" for code in ["simple", *sorted(stemmed)])
    db.execute(f"CREATE FUNCTION pnit_query(TEXT) RETURNS tsquery {pinned} $$ SELECT {parses} $$")
    db.execute("CREATE INDEX pnit_documents_text ON pnit_documents USING GIN (pnit_story_tsv(language, title, body))")
    db.execute("CREATE INDEX pnit_entities_text ON pnit_entities USING GIN (to_tsvector('pnit_simple', label))")
    db.execute("CREATE INDEX pnit_entity_cache_text ON pnit_entity_cache USING GIN (to_tsvector('pnit_simple', surface))")


def _admins(db: DB) -> None:
    """Whether a user is an admin (pnit_users.admin, additive, none at first: set by hand); see ADMIN_ONLY."""
    if "admin" not in _table_columns(db, "pnit_users"):
        db.execute("ALTER TABLE pnit_users ADD COLUMN admin INTEGER NOT NULL DEFAULT 0")


def _public_moods(db: DB) -> None:
    """Public moods in the database (pnit_public_moods, additive), where admins edit them: rules.txt's to start with."""
    db.execute("CREATE TABLE IF NOT EXISTS pnit_public_moods (name TEXT PRIMARY KEY, position INTEGER NOT NULL, definition TEXT NOT NULL)")
    db.executemany("INSERT INTO pnit_public_moods (name, position, definition) VALUES (?, ?, ?)",
                   [(m.name, n, mood_definition(m)) for n, m in enumerate(rules_file_moods().values(), 1)])


def _labels_in_database(db: DB) -> None:
    """Source labels kept in the database, where admins change them: every source labelled so far
    (pnit_labelled_sources: a fetch no longer takes their labels from their feed); and each user's own
    changes to them (pnit_user_source_labels). Additive."""
    db.execute("CREATE TABLE IF NOT EXISTS pnit_labelled_sources (source TEXT PRIMARY KEY)")
    db.execute("INSERT INTO pnit_labelled_sources (source) SELECT DISTINCT source FROM pnit_source_labels")
    db.execute("CREATE TABLE IF NOT EXISTS pnit_user_source_labels (username TEXT NOT NULL, source TEXT NOT NULL,"
               " label TEXT NOT NULL, added INTEGER NOT NULL, PRIMARY KEY (username, source, label))")


def _translation_provenance(db: DB) -> None:
    """pnit_translations.requested_at and .method (additive, with defaults)."""
    columns = _table_columns(db, "pnit_translations")
    if "requested_at" not in columns:
        db.execute("ALTER TABLE pnit_translations ADD COLUMN requested_at BIGINT NOT NULL DEFAULT 0")
    if "method" not in columns:
        db.execute("ALTER TABLE pnit_translations ADD COLUMN method TEXT NOT NULL DEFAULT ''")


def _enriched_version(db: DB) -> None:
    """Which ENRICH_VERSION processed each story; 0 means before versioning (must be redone)."""
    if "version" not in _table_columns(db, "pnit_enriched"):
        db.execute("ALTER TABLE pnit_enriched ADD COLUMN version INTEGER NOT NULL DEFAULT 0")


# Migration 022 only: the starter sources new with it, which every user gets (see give_new_starters).
_STARTERS_022 = ("BBC Sport", "ESPN", "Guardian Sport", "Guardian Travel", "NYT Travel", "Condé Nast Traveler")


def _starter_label(db: DB) -> None:
    """The label marking the starter sources is STARTER_LABEL, not "default": in source and story
    labels, and in moods' label clauses. Every user has had the starter sources there are, but
    _STARTERS_022's: those reach them, added to their My Sources."""
    for table, key in [("pnit_source_labels", "source"), ("pnit_story_labels", "story")]:
        db.execute(f"UPDATE {table} SET label = ? WHERE label = 'default' AND NOT EXISTS"
                   f" (SELECT 1 FROM {table} x WHERE x.{key} = {table}.{key} AND x.label = ?)", (STARTER_LABEL, STARTER_LABEL))
        db.execute(f"DELETE FROM {table} WHERE label = 'default'")
    db.execute("UPDATE pnit_rule_literals SET value = ? WHERE kind = 'label' AND value = 'default' AND NOT EXISTS"
               " (SELECT 1 FROM pnit_rule_literals x WHERE x.username = pnit_rule_literals.username AND x.rule = pnit_rule_literals.rule"
               " AND x.clause = pnit_rule_literals.clause AND x.kind = 'label' AND x.value = ?)", (STARTER_LABEL, STARTER_LABEL))
    db.execute("DELETE FROM pnit_rule_literals WHERE kind = 'label' AND value = 'default'")
    had = [s for s in starter_sources(db) if s not in _STARTERS_022]
    for r in db.execute("SELECT email FROM pnit_users").fetchall():
        _record_starters(db, r["email"], had, shown=True)


def _document_image(db: DB) -> None:
    """The image column. The fetch database already has it, from a change since reverted
    (whose migrations 007-009 it still records), so it is added only where it's missing."""
    if "image" not in _table_columns(db, "pnit_documents"):
        db.execute("ALTER TABLE pnit_documents ADD COLUMN image TEXT NOT NULL DEFAULT ''")


IMAGE_BATCH = 1000  # stories per read and write in fill_images


def _guest_tokens(db: DB) -> None:
    """The nonces of guest tokens taken (use_guest_token), and the tickets of the guest name form (issue_guest_ticket)."""
    db.execute("CREATE TABLE IF NOT EXISTS pnit_guest_nonces (nonce TEXT PRIMARY KEY, expires_at BIGINT NOT NULL)")
    db.execute("CREATE TABLE IF NOT EXISTS pnit_guest_tickets (digest TEXT PRIMARY KEY, expires_at BIGINT NOT NULL)")


def _guest_accounts(db: DB) -> None:
    """Each guest an account of their own: until when (0: not a guest), the name they gave; which account each guest sign-in made."""
    db.execute("ALTER TABLE pnit_users ADD COLUMN guest_until BIGINT NOT NULL DEFAULT 0")
    db.execute("ALTER TABLE pnit_users ADD COLUMN guest_name TEXT NOT NULL DEFAULT ''")
    db.execute("ALTER TABLE pnit_guest_logins ADD COLUMN username TEXT NOT NULL DEFAULT ''")


def _delete_shared_guest(db: DB) -> None:
    """The one account all guests shared before each had their own: deleted, with everything of it."""
    delete_user(db, "guest")


def _published_utc(db: DB) -> None:
    """Every story's published_at as store_new_documents now stores it (see stored_published): in
    UTC, no later than when it was fetched. Only those that may change are read: not in UTC, or
    later than fetched_at (both UTC, so the text comparison holds), IMAGE_BATCH at a time by id."""
    last = ""
    while rows := db.execute(
            "SELECT id, published_at, fetched_at FROM pnit_documents WHERE id > ? AND published_at <> ''"
            " AND (published_at NOT LIKE ? OR published_at > fetched_at) ORDER BY id LIMIT ?",
            (last, "%+00:00", IMAGE_BATCH)).fetchall():
        changed = []
        for r in rows:
            try:
                fetched = datetime.fromisoformat(r["fetched_at"])
            except (TypeError, ValueError):
                continue
            new = stored_published(r["published_at"], fetched)
            if new != r["published_at"]:
                changed.append((new, r["id"]))
        if changed:
            db.executemany("UPDATE pnit_documents SET published_at = ? WHERE id = ?", changed)
        last = rows[-1]["id"]


def _long_words(db: DB) -> None:
    """pnit_long_words for the stories stored before it (see record_long_words), IMAGE_BATCH at a time by id."""
    last = ""
    while rows := db.execute("SELECT id, title, body FROM pnit_documents WHERE id > ? ORDER BY id LIMIT ?",
                             (last, IMAGE_BATCH)).fetchall():
        record_long_words(db, [(r["id"], r["title"], r["body"]) for r in rows])
        last = rows[-1]["id"]


def fill_images(db: DB, where: str = "") -> int:
    """Set image from the raw payload (see image_url) for every story, or those matching where
    (a condition on pnit_documents), IMAGE_BATCH at a time by id. Doesn't commit. Returns how many."""
    last, n = "", 0
    while rows := db.execute(
            "SELECT id, source_type, body, canonical_url, raw_payload FROM pnit_documents WHERE id > ?"
            + (f" AND {where}" if where else "") + " ORDER BY id LIMIT ?", (last, IMAGE_BATCH)).fetchall():
        db.executemany("UPDATE pnit_documents SET image = ? WHERE id = ?", [(image_url(r), r["id"]) for r in rows])
        last, n = rows[-1]["id"], n + len(rows)
    return n


MIGRATIONS: list[tuple[str, str | Callable[[DB], None]]] = [
    ("001-feed-status-disabled", "ALTER TABLE pnit_feed_status ADD COLUMN disabled INTEGER NOT NULL DEFAULT 0"),
    ("002-fix-feed-source-names", _fix_feed_source_names),
    ("003-abc-news-australia", lambda db: rename_source(db, "ABC News", "ABC News (Australia)", "%abc.net.au%")),
    ("004-fetch-lock-owner", "ALTER TABLE pnit_fetch_lock ADD COLUMN owner TEXT NOT NULL DEFAULT ''"),
    ("005-document-owner", "ALTER TABLE pnit_documents ADD COLUMN owner TEXT NOT NULL DEFAULT ''"),
    ("006-api-sources-personal", lambda db: _make_api_sources_personal(db)),
    # The source lists (/api/sources, /api/languages) count stories per source on every page:
    # from this index alone, instead of reading every story.
    ("007-documents-owner-source-index", "CREATE INDEX IF NOT EXISTS pnit_documents_owner_source ON pnit_documents (owner, source)"),
    ("008-personas", _add_personas),
    ("009-rules", _rules_from_personas),
    ("010-persona-to-mood", _persona_to_mood),
    ("011-starter-moods", _starter_moods),
    ("012-part-moods", _part_moods),
    ("013-default-ui-features", _default_ui_features),
    ("014-entity-kind", _entity_kind),
    ("015-enriched-version", _enriched_version),
    ("016-user-optional-features", _user_optional_features),
    ("017-fix-user-optional-features", _fix_user_optional_features),
    ("018-public-news-connectors", _public_news_connectors),
    ("019-starter-sources-for-all", _starter_sources_for_all),
    ("020-unaccent", _unaccent),
    ("021-text-search", _text_search),
    ("022-starter-label", _starter_label),
    # An entity pill finds its stories by the entity (see _document_where), not a scan of every link.
    ("023-story-entities-by-entity", "CREATE INDEX IF NOT EXISTS pnit_story_entities_entity ON pnit_story_entities (entity, story)"),
    ("024-admins", _admins),
    # Each story's length in words (word_count), for Article stats; -1: not counted yet.
    # `pnit enrich` writes it when it enriches a story; count_words fills those already enriched.
    ("025-document-words", "ALTER TABLE pnit_documents ADD COLUMN words INTEGER NOT NULL DEFAULT -1"),
    # prune finds entities no mention refers to by looking each one up here, not a scan per entity.
    ("026-story-mentions-by-entity", "CREATE INDEX IF NOT EXISTS pnit_story_mentions_entity ON pnit_story_mentions (entity, story)"),
    # When each translation was asked for, and how it was made ("browser" or "server"); 0 and "" before.
    ("027-translation-provenance", lambda db: _translation_provenance(db)),
    # When the enricher found the entities in each translation (pnit_translation_mentions); 0: not yet.
    ("028-translation-enriched", "ALTER TABLE pnit_translations ADD COLUMN enriched_at BIGINT NOT NULL DEFAULT 0"),
    # prune reads only the stories old by either date (see old_story_ids), not every story.
    ("029-documents-published", "CREATE INDEX IF NOT EXISTS pnit_documents_published ON pnit_documents (published_at)"),
    ("030-documents-fetched", "CREATE INDEX IF NOT EXISTS pnit_documents_fetched ON pnit_documents (fetched_at)"),
    # Each story's image, found in its raw payload once (at fetch) instead of on every view;
    # new stories then store no raw payload. 032 fills it for the stories already stored.
    ("031-document-image", _document_image),
    ("032-fill-images", lambda db: fill_images(db)),
    # How many times the translator has tried each request (see finish_translation).
    ("033-translation-attempts", "ALTER TABLE pnit_translation_queue ADD COLUMN attempts INTEGER NOT NULL DEFAULT 0"),
    # The moods each user watches (see pnitlib/watches.py): seen_at, when they last looked (ISO 8601, as fetched_at).
    ("034-watches", "CREATE TABLE IF NOT EXISTS pnit_watches (username TEXT NOT NULL, mood TEXT NOT NULL,"
                    " seen_at TEXT NOT NULL DEFAULT '', PRIMARY KEY (username, mood))"),
    # The last announcement (pnitlib/news.py) each user dismissed; 0: none, so existing users see them all.
    ("035-news-seen", "ALTER TABLE pnit_users ADD COLUMN news_seen INTEGER NOT NULL DEFAULT 0"),
    # Full text (Optional Feature full-text) on for every user; new ones get it too (FEATURE_DEFAULTS).
    ("036-full-text-for-all", "INSERT INTO pnit_user_features (username, feature) SELECT email, 'full-text' FROM pnit_users u"
                              " WHERE NOT EXISTS (SELECT 1 FROM pnit_user_features f WHERE f.username = u.email AND f.feature = 'full-text')"),
    # Which classification (pnitlib/classify.py, CLASSIFY_VERSION) each enriched story has had; 0: none yet.
    ("037-enriched-classified", "ALTER TABLE pnit_enriched ADD COLUMN classified INTEGER NOT NULL DEFAULT 0"),
    # When each user was last signed in and using the app (touch_activity), epoch seconds; 0: not since.
    ("038-user-last-active", "ALTER TABLE pnit_users ADD COLUMN last_active BIGINT NOT NULL DEFAULT 0"),
    ("039-public-moods", _public_moods),
    # Optional Features an admin turned on for a user, until What's new shows them (pnitlib/news.py).
    ("040-feature-news", "CREATE TABLE IF NOT EXISTS pnit_feature_news (username TEXT NOT NULL, feature TEXT NOT NULL,"
                         " created_at BIGINT NOT NULL, PRIMARY KEY (username, feature))"),
    # When each feed or connector was last tried (record_feed_source, record_feed_error); 0: not since.
    ("041-feed-fetched-at", "ALTER TABLE pnit_feed_status ADD COLUMN fetched_at BIGINT NOT NULL DEFAULT 0"),
    ("042-labels-in-database", _labels_in_database),
    # The starter moods (Normal, My Languages, My Sources) are their users' own, to change: no longer
    # marked "out of the box" (pnit_rules.out_of_box), which locked them for users who weren't admins.
    ("043-starter-moods-not-public-copies", "UPDATE pnit_rules SET out_of_box = 0"
                                            " WHERE name IN ('Normal', 'My Languages', 'My Sources') AND out_of_box = 1"),
    # pnit_rules.out_of_box, unused since 043 (a drop: approved).
    ("044-drop-out-of-box", "ALTER TABLE pnit_rules DROP COLUMN out_of_box"),
    # When each story was last labelled (label_stories), epoch seconds; 0: not since. Sync copies the stories
    # changed since its last run, and a story labelled again is one (see commands/sync.py, changed_stories).
    ("045-enriched-classified-at", "ALTER TABLE pnit_enriched ADD COLUMN classified_at BIGINT NOT NULL DEFAULT 0"),
    # Whether the viewer may see a story, by its id, from the index alone: the label list (list_labels) checks
    # it for each labelled story, which by the primary key read the table each time.
    ("046-documents-id-owner-index", "CREATE INDEX IF NOT EXISTS pnit_documents_id_owner ON pnit_documents (id, owner)"),
    # The stories still waiting for enrich when the run's enrich stopped (-1: not known), for the fetch page.
    ("047-pipeline-timings-pending", "ALTER TABLE pnit_pipeline_timings ADD COLUMN pending BIGINT NOT NULL DEFAULT -1"),
    # How many stories a stage of the latest run processed (enrich: enriched), for the fetch page; -1: not known.
    ("048-pipeline-timings-processed", "ALTER TABLE pnit_pipeline_timings ADD COLUMN processed BIGINT NOT NULL DEFAULT -1"),
    ("049-source-counts", refresh_source_counts),
    # Stories' newest-first lists, filtered by source, from this index alone: not every matching story read from disk.
    ("050-documents-owner-source-published",
     "CREATE INDEX IF NOT EXISTS pnit_documents_owner_source_published ON pnit_documents (owner, source, published_at, id)"),
    # Each sign-in as the shared guest account, with the name the person gave (log_guest), for the Admin page.
    ("051-guest-logins", "CREATE TABLE IF NOT EXISTS pnit_guest_logins (name TEXT NOT NULL, signed_in_at BIGINT NOT NULL)"),
    ("052-guest-tokens", _guest_tokens),
    ("053-guest-accounts", _guest_accounts),
    ("054-delete-shared-guest", _delete_shared_guest),
    # Dates in UTC (feeds give their own offsets, which broke newest first) and none in the future.
    ("055-published-utc", _published_utc),
    # Words too long for full-text search, in the stories already stored (new ones get theirs when stored).
    ("056-long-words", _long_words),
]


def migrate(db: DB) -> None:
    """Apply the MIGRATIONS not recorded in pnit_migrations yet. Each runs in a transaction
    with the insert of its id, whose primary key is the lock: when several processes start at
    once, the one that loses the insert rolls back and leaves the migration to the winner."""
    db.execute("CREATE TABLE IF NOT EXISTS pnit_migrations (id TEXT PRIMARY KEY, applied_at BIGINT NOT NULL)")
    db.commit()
    done = {r["id"] for r in db.execute("SELECT id FROM pnit_migrations")}
    for migration_id, sql in MIGRATIONS:  # sql: a statement, or a function given db
        if migration_id in done:
            continue
        started = time.monotonic()
        log.info("Migration %s on %s…", migration_id, db.target)
        try:
            with _heartbeat(f"Migration {migration_id}", watch=db):
                db.begin_write()
                db.execute("INSERT INTO pnit_migrations (id, applied_at) VALUES (?, ?)", (migration_id, int(time.time())))
                if callable(sql):
                    sql(db)
                else:
                    db.execute(sql)
                db.commit()
            log.info("Migration %s done. %s", migration_id, took(started))
        except Exception:
            db.rollback()
            if not db.execute("SELECT 1 FROM pnit_migrations WHERE id = ?", (migration_id,)).fetchone():
                raise  # failed, not just applied by another process meanwhile

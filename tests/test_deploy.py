"""A deploy connects to whatever database is there and must leave it at the current schema:
an empty database, one from before migrations existed (as production is now), one migrated
part of the way, and one already fully migrated."""

import os
import sqlite3
import sys
import tempfile
import time
import types
import unittest
import unittest.mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from pnitlib.db import DB, SCHEMA
from pnitlib.feeds import Feed
from pnitlib.fetching import all_sources, disabled_feeds, feed_status, set_feed_disabled
from pnitlib.migrations import connect, rename_source
from pnitlib.moods import STARTER_SOURCES_FROM, default_mood, format_clause, source_languages, user_moods
from pnitlib.progress import _heartbeat, _index_progress
from pnitlib.stories import query_documents, source_sites
import pnitlib.migrations

OWNER = STARTER_SOURCES_FROM  # the site owner's account (PNIT_OWNER_EMAIL), as production has it

# pnit_feed_status as it was before migration 001 added `disabled`.
OLD_FEED_STATUS = """
    CREATE TABLE IF NOT EXISTS pnit_feed_status (
        feed   TEXT PRIMARY KEY,
        source TEXT NOT NULL,
        error  TEXT NOT NULL
    )
"""
FEEDS = [Feed("https://named.example/rss", "Named", "", ())]


def schema(conn: DB) -> dict[str, list[tuple[str, str, int, object]]]:
    """table -> its columns as (name, type, not null, default), for every pnit_ table."""
    tables = [r["name"] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table' AND name LIKE 'pnit_%' ORDER BY name"
    )]
    return {t: [(c["name"], c["type"], c["notnull"], c["dflt_value"]) for c in conn.execute(f"PRAGMA table_info({t})")]
            for t in tables}


def pre_migration_db(path: str) -> None:
    """A database as production is now: every table, the old pnit_feed_status, no pnit_migrations,
    and some data, including a feed whose URL was recorded as its name."""
    raw = sqlite3.connect(path)
    for statement in SCHEMA:
        raw.execute(OLD_FEED_STATUS if "pnit_feed_status (" in statement else statement)
    raw.execute("INSERT INTO pnit_users (email, password_hash, created_at) VALUES (?, 'x', 1)", (OWNER,))
    raw.execute("INSERT INTO pnit_user_languages (username, language) VALUES (?, 'en')", (OWNER,))
    raw.execute("INSERT INTO pnit_documents (id, source, source_type, title, fetched_at) VALUES ('a', 'Named', 'rss', 'T', 'f')")
    raw.execute("INSERT INTO pnit_feed_status VALUES ('https://named.example/rss', 'https://named.example/rss', '')")
    raw.commit()
    raw.close()


class DeployTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = tmp.name
        patch = unittest.mock.patch.object(pnitlib.migrations, "read_feeds_file", lambda: FEEDS)
        patch.start()
        self.addCleanup(patch.stop)
        self.current = schema(self.connect("reference.db"))  # what a fresh database looks like

    def connect(self, name: str) -> DB:
        conn = connect(os.path.join(self.dir, name))
        self.addCleanup(conn.close)
        return conn

    def migrations(self, conn: DB) -> list[str]:
        return [r["id"] for r in conn.execute("SELECT id FROM pnit_migrations ORDER BY id")]

    def assert_current(self, conn: DB) -> None:
        self.assertEqual(schema(conn), self.current)
        self.assertEqual(self.migrations(conn), sorted(m for m, _ in pnitlib.migrations.MIGRATIONS))

    def assert_app_works(self, conn: DB) -> None:
        """What a fresh server does with the database: list stories and sources, disable a feed."""
        query_documents(conn, limit=10, search="t")
        all_sources(conn)
        set_feed_disabled(conn, "https://named.example/rss", True)
        self.assertEqual(disabled_feeds(conn), {"https://named.example/rss"})

    def test_empty_database(self):
        conn = self.connect("empty.db")
        self.assert_current(conn)
        self.assert_app_works(conn)

    def test_database_from_before_migrations(self):
        pre_migration_db(os.path.join(self.dir, "prod.db"))
        conn = self.connect("prod.db")
        self.assert_current(conn)
        # Data survives, and the data repair ran.
        # Their preferences became their Normal mood (011: languages ∧ sources; no sources here, and none
        # labeled default to start from), where their pages start; Whatever (008–010) is gone.
        owner = user_moods(conn, OWNER)
        self.assertEqual({name: [format_clause(c) for c in m.clauses] for name, m in owner.items()},
                         {"Normal": ["language en"], "My Languages": ["language en"]})  # no sources: no My Sources
        self.assertEqual(default_mood(conn, OWNER), "Normal")
        self.assertEqual([r["id"] for r in query_documents(conn)], ["a"])
        self.assertEqual(feed_status(conn), {"https://named.example/rss": ("Named", "")})
        self.assertEqual(disabled_feeds(conn), set())
        self.assert_app_works(conn)

    def test_rename_source_moves_stories_and_settings(self):
        conn = self.connect("rename.db")
        conn.execute("INSERT INTO pnit_users (email, password_hash, created_at) VALUES ('ann', 'x', 1)")
        for id_, url in [("a", "https://www.abc.net.au/news/1"), ("b", "https://www.abc.net.au/news/2")]:
            conn.execute("INSERT INTO pnit_documents (id, source, source_type, title, canonical_url, fetched_at)"
                         " VALUES (?, 'Old', 'rss', 'T', ?, 'f')", (id_, url))
        conn.execute("INSERT INTO pnit_source_languages (source, language) VALUES ('Old', 'en')")
        conn.execute("INSERT INTO pnit_source_sites (source, url) VALUES ('Old', 'https://www.abc.net.au/')")
        conn.execute("INSERT INTO pnit_source_sites (source, url) VALUES ('New', 'https://fetched-since/')")
        conn.execute("INSERT INTO pnit_rules (username, name, mood) VALUES ('ann', 'Mine', 1)")
        conn.execute("INSERT INTO pnit_rule_literals (username, rule, clause, position, negated, kind, value)"
                     " VALUES ('ann', 'Mine', 0, 0, 0, 'source', 'Old')")
        conn.commit()
        rename_source(conn, "Old", "New", "%abc.net.au%")
        conn.commit()
        self.assertEqual({r["source"] for r in conn.execute("SELECT source FROM pnit_documents")}, {"New"})
        self.assertEqual(source_languages(conn), {"New": "en"})
        self.assertEqual(source_sites(conn), {"New": "https://fetched-since/"})  # the newer row wins
        self.assertEqual([format_clause(c) for c in user_moods(conn, "ann")["Mine"].clauses], ["source New"])

    def test_rename_source_leaves_settings_while_other_stories_keep_the_name(self):
        conn = self.connect("shared.db")
        conn.execute("INSERT INTO pnit_documents (id, source, source_type, title, canonical_url, fetched_at)"
                     " VALUES ('us', 'Old', 'rss', 'T', 'https://abcnews.go.com/1', 'f')")
        conn.execute("INSERT INTO pnit_source_languages (source, language) VALUES ('Old', 'en')")
        conn.commit()
        rename_source(conn, "Old", "New", "%abc.net.au%")
        self.assertEqual(source_languages(conn), {"Old": "en"})

    def test_database_migrated_part_of_the_way(self):
        pre_migration_db(os.path.join(self.dir, "partial.db"))
        with unittest.mock.patch.object(pnitlib.migrations, "MIGRATIONS", pnitlib.migrations.MIGRATIONS[:1]):
            self.assertEqual(self.migrations(self.connect("partial.db")), [pnitlib.migrations.MIGRATIONS[0][0]])
        conn = self.connect("partial.db")  # a later deploy applies the rest
        self.assert_current(conn)
        self.assertEqual(feed_status(conn)["https://named.example/rss"][0], "Named")

    def test_migrations_report_progress(self):
        pre_migration_db(os.path.join(self.dir, "progress.db"))
        with self.assertLogs("pnit", "INFO") as logs:
            self.connect("progress.db")
        self.assertIn(f"Migration {pnitlib.migrations.MIGRATIONS[0][0]} done.", " ".join(r.getMessage() for r in logs.records))
        with self.assertLogs("pnit", "INFO") as logs, _heartbeat("Slow step", every=0.01):
            time.sleep(0.05)  # a long statement: a line now and then while it runs
        self.assertIn("still running", logs.records[0].getMessage())

    def test_index_progress(self):
        def watcher(row):
            return types.SimpleNamespace(execute=lambda sql, params: types.SimpleNamespace(fetchone=lambda: row))

        row = {"phase": "building index: scanning table", "blocks_done": 43, "blocks_total": 100,
               "tuples_done": 0, "tuples_total": 0,
               "query": "CREATE INDEX pnit_documents_text ON pnit_documents USING GIN (pnit_story_tsv(language, title, body))"}
        self.assertEqual(_index_progress(watcher(row), 1), ": pnit_documents_text, building index: scanning table, 43%")
        row |= {"phase": "building index: loading tuples in tree", "blocks_total": 0, "tuples_done": 1, "tuples_total": 4}
        self.assertEqual(_index_progress(watcher(row), 1), ": pnit_documents_text, building index: loading tuples in tree, 25%")
        row |= {"tuples_total": 0}
        self.assertEqual(_index_progress(watcher(row), 1), ": pnit_documents_text, building index: loading tuples in tree")
        self.assertEqual(_index_progress(watcher(None), 1), "")  # not building an index

    def test_already_migrated_database(self):
        pre_migration_db(os.path.join(self.dir, "done.db"))
        first = self.connect("done.db")
        set_feed_disabled(first, "https://named.example/rss", True)
        applied_at = {r["id"]: r["applied_at"] for r in first.execute("SELECT id, applied_at FROM pnit_migrations")}
        first.close()
        conn = self.connect("done.db")  # the next deploy, and the one after
        conn = self.connect("done.db")
        self.assert_current(conn)
        self.assertEqual({r["id"]: r["applied_at"] for r in conn.execute("SELECT id, applied_at FROM pnit_migrations")},
                         applied_at)  # nothing re-ran
        self.assertEqual(disabled_feeds(conn), {"https://named.example/rss"})  # data kept

    def test_concurrent_deploys_apply_each_migration_once(self):
        """Two processes start at once (say a deploy and a CLI run): each migration runs once."""
        import threading
        import time
        pre_migration_db(os.path.join(self.dir, "race.db"))
        runs, errors = [], []

        def slow(db):  # holds its transaction open while the other process tries the same migration
            runs.append(threading.get_ident())
            time.sleep(0.3)
            db.execute("UPDATE pnit_users SET created_at = created_at + 1")

        def start():
            try:
                connect(os.path.join(self.dir, "race.db")).close()
            except Exception as e:  # noqa: BLE001 - reported below
                errors.append(e)

        with unittest.mock.patch.object(pnitlib.migrations, "MIGRATIONS", [*pnitlib.migrations.MIGRATIONS, ("999-race", slow)]):
            threads = [threading.Thread(target=start) for _ in range(2)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
        self.assertEqual(errors, [])
        self.assertEqual(len(runs), 1)
        conn = self.connect("race.db")
        self.assertEqual(conn.execute("SELECT created_at FROM pnit_users").fetchone()["created_at"], 2)  # once

if __name__ == "__main__":
    unittest.main()

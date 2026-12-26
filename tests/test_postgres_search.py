"""Postgres full-text search (migration 021). Runs only with PNIT_TEST_DATABASE_URL set, in a schema
of its own that it drops afterwards. ./test-postgres.sh does it all in Docker; by hand, e.g.:

    docker run -d --rm --name pnit-test-pg -p 5433:5432 -e POSTGRES_PASSWORD=test postgres:18
    PNIT_TEST_DATABASE_URL=postgresql://postgres:test@localhost:5433/postgres PYTHONPATH=tests \\
        uv run --extra postgres python -m unittest test_postgres_search
"""
import os
import sys
import unittest
import urllib.parse
import uuid

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from pnitlib.migrations import connect
from pnitlib.model import Document
from pnitlib.moods import Clause, full_text_search, save_user_features, search_sql
from pnitlib.stories import query_documents, store_documents
from pnitlib.web import UIHandler

URL = os.environ.get("PNIT_TEST_DATABASE_URL", "")
STORIES = [  # id, language, title, body
    ("en-elections", "en", "Two elections in May", "Voters went to the <b>polls</b>."),
    ("en-party", "en", "The party met", "A long meeting."),
    ("en-art", "en", "Modern art fair", "Paintings."),
    ("en-pm", "en", "The prime minister spoke", ""),
    ("en-minister", "en", "A minister, not prime", ""),
    ("es-elecciones", "es", "Las elecciones de mayo", ""),
    ("ro-bucuresti", "ro", "Alegeri în Bucureşti", ""),
    ("uk-vybory", "uk", "Вибори у Києві", ""),
    ("en-budget-title", "en", "Budget cut", "Details."),
    ("en-budget-body", "en", "Spending news", "The budget was cut."),  # the newer one
]


@unittest.skipUnless(URL, "PNIT_TEST_DATABASE_URL is not set")
class PostgresTextSearchTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import psycopg

        cls.schema = f"pnit_test_{uuid.uuid4().hex[:8]}"
        cls.admin = psycopg.connect(URL, autocommit=True)
        cls.admin.execute(f"CREATE SCHEMA {cls.schema}")
        parts = urllib.parse.urlsplit(URL)
        query = urllib.parse.parse_qsl(parts.query) + [("options", f"-c search_path={cls.schema},public")]
        cls.conn = connect(urllib.parse.urlunsplit(parts._replace(query=urllib.parse.urlencode(query, quote_via=urllib.parse.quote))))
        store_documents(cls.conn, [
            Document(id=i, source="S", source_type="rss", title=t, body=b, author="", language=lang,
                          published_at=f"2026-01-{n + 1:02d}T00:00:00+00:00", canonical_url="")
            for n, (i, lang, t, b) in enumerate(STORIES)])
        cls.conn.execute("INSERT INTO pnit_entities (entity, label) VALUES ('Q7747', 'Vladimir Putin')")
        cls.conn.execute("INSERT INTO pnit_story_entities (story, entity) VALUES ('es-elecciones', 'Q7747')")
        cls.conn.commit()

    @classmethod
    def tearDownClass(cls):
        cls.conn.close()
        cls.admin.execute(f"DROP SCHEMA {cls.schema} CASCADE")
        cls.admin.close()

    def ids(self, *terms, negated=False):
        rule = search_sql([Clause("text", terms, negated)], postgres=True)
        return sorted(r["id"] for r in query_documents(self.conn, limit=100, rule=rule))

    def test_stemmed_per_language(self):
        self.assertEqual(self.ids("election"), ["en-elections"])
        self.assertEqual(self.ids("elección"), ["es-elecciones"])

    def test_accents_folded(self):
        self.assertEqual(self.ids("Bucuresti"), ["ro-bucuresti"])

    def test_whole_words_not_substrings(self):
        self.assertEqual(self.ids("art"), ["en-art"])  # not "party"
        self.assertEqual(self.ids("вибори"), ["uk-vybory"])  # no stemmer: whole words
        self.assertEqual(self.ids("polls"), ["en-elections"])  # the body's words, not its tags
        self.assertEqual(self.ids("b"), [])

    def test_phrase(self):
        self.assertEqual(self.ids("prime minister"), ["en-pm"])

    def test_any_term_and_negation(self):
        self.assertEqual(self.ids("art", "elección"), ["en-art", "es-elecciones"])
        self.assertNotIn("en-elections", self.ids("election", negated=True))

    def test_entity_names(self):
        self.assertEqual(self.ids("putin"), ["es-elecciones"])

    def test_search_filter(self):
        found = lambda **kw: sorted(r["id"] for r in query_documents(self.conn, limit=100, search="art", **kw))
        self.assertEqual(found(full_text=True), ["en-art"])
        self.assertEqual(found(), ["en-art", "en-party"])  # the feature off: substrings

    def test_feature_toggle(self):
        self.conn.execute("INSERT INTO pnit_users (email, password_hash, created_at) VALUES ('ft', '', 0)")
        self.conn.commit()
        self.assertFalse(full_text_search(self.conn, "ft"))
        save_user_features(self.conn, "ft", ["full-text"])
        self.assertTrue(full_text_search(self.conn, "ft"))
        self.assertFalse(full_text_search(self.conn, None))

    def test_relevance(self):
        rule = search_sql([Clause("text", ("budget",))], postgres=True)
        order = lambda **kw: [r["id"] for r in query_documents(self.conn, limit=100, rule=rule, **kw)]
        self.assertEqual(order(), ["en-budget-body", "en-budget-title"])  # newest first
        self.assertEqual(order(rank=("budget",)), ["en-budget-title", "en-budget-body"])  # the title outranks the body

    def test_sort_defaults_to_relevance_with_full_text(self):
        self.conn.execute("INSERT INTO pnit_users (email, password_hash, created_at) VALUES ('rel', '', 0) ON CONFLICT DO NOTHING")
        self.conn.commit()
        order = lambda sort="": UIHandler._order(self.conn, "rel", {"q": ["budget label:x"], **({"sort": [sort]} if sort else {})})
        self.assertEqual(order()["rank"], ())  # the feature off: newest first
        save_user_features(self.conn, "rel", ["full-text"])
        self.assertEqual(order()["rank"], ("budget",))
        self.assertEqual(order("relevance")["rank"], ("budget",))
        self.assertEqual(order("new")["rank"], ())
        self.assertEqual(order("old"), {"oldest_first": True, "rank": ()})

    def test_uses_the_index(self):
        sql, params = search_sql([Clause("text", ("election",))], postgres=True)
        # A table this small is cheaper to read whole, or along its primary key: rule both out.
        self.conn.execute("SET enable_seqscan = off")
        self.conn.execute("SET enable_indexscan = off")
        try:
            plan = " ".join(str(r) for r in self.conn.execute(f"EXPLAIN SELECT id FROM pnit_documents WHERE {sql}", params).fetchall())
        finally:
            self.conn.execute("RESET enable_seqscan")
            self.conn.execute("RESET enable_indexscan")
        for index in ("pnit_documents_text", "pnit_entities_text", "pnit_entity_cache_text"):
            self.assertIn(index, plan)


if __name__ == "__main__":
    unittest.main()

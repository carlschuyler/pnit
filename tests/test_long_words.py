import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from commands.prune import prune_rows
from pnitlib.content import INDEXED_WORD_MAX, LONG_WORD_SHOWN, long_words
from pnitlib.migrations import _long_words, connect
from pnitlib.model import Document
from pnitlib.stats import data_stats
from pnitlib.stories import store_documents

LONG = "A" * (INDEXED_WORD_MAX + 1)


def doc(id_, title="T", body=""):
    return Document(id=id_, source="S", source_type="rss", title=title, body=body, author="",
                    published_at="2026-12-01T00:00:00+00:00", canonical_url=f"https://x.example/{id_}")


def words(conn):
    return [tuple(r) for r in conn.execute("SELECT story, part, start, chars, word FROM pnit_long_words ORDER BY story, part")]


class LongWordsTest(unittest.TestCase):
    def setUp(self):
        self.conn = connect(":memory:")
        self.addCleanup(self.conn.close)

    def test_runs_without_whitespace_over_the_limit(self):
        self.assertEqual(long_words("short " + "B" * INDEXED_WORD_MAX + " x " + LONG),
                         [(INDEXED_WORD_MAX + 9, INDEXED_WORD_MAX + 1, LONG[:LONG_WORD_SHOWN])])
        self.assertEqual(long_words(None), [])

    def test_recorded_when_stored_and_listed_in_data_stats(self):
        store_documents(self.conn, [doc("a", body=f"intro {LONG}x tail"), doc("b", title=LONG), doc("c", body="fine")])
        self.assertEqual(words(self.conn), [("a", "body", 6, INDEXED_WORD_MAX + 2, LONG[:LONG_WORD_SHOWN]),
                                            ("b", "title", 0, INDEXED_WORD_MAX + 1, LONG[:LONG_WORD_SHOWN])])
        listed = data_stats(self.conn)["long_words"]
        self.assertEqual([(w["story"], w["part"], w["chars"], w["url"]) for w in listed],
                         [("a", "body", INDEXED_WORD_MAX + 2, "https://x.example/a"), ("b", "title", INDEXED_WORD_MAX + 1, "https://x.example/b")])

    def test_pruned_with_their_story(self):
        store_documents(self.conn, [doc("a", body=LONG), doc("b", body=LONG)])
        prune_rows(self.conn, ["a"])
        self.assertEqual([w[0] for w in words(self.conn)], ["b"])

    def test_migration_fills_in_stories_stored_before(self):
        store_documents(self.conn, [doc("a", body=LONG)])
        self.conn.execute("DELETE FROM pnit_long_words")
        _long_words(self.conn)
        self.assertEqual([w[:2] for w in words(self.conn)], [("a", "body")])


if __name__ == "__main__":
    unittest.main()

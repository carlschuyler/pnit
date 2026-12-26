import os
import sys
import unittest
from datetime import datetime, timezone

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from pnitlib.migrations import _published_utc, connect
from pnitlib.model import Document
from pnitlib.stories import query_documents, store_documents, stored_published

LATEST = datetime(2026, 12, 9, 21, 53, 53, tzinfo=timezone.utc)


def doc(id_, published):
    return Document(id=id_, source="S", source_type="rss", title=id_, body="", author="",
                    published_at=published, canonical_url="")


class StoredPublishedTest(unittest.TestCase):
    def test_in_utc(self):
        self.assertEqual(stored_published("2026-12-10T10:07:13+13:00", LATEST), "2026-12-09T21:07:13+00:00")
        self.assertEqual(stored_published("2026-12-09T17:30:00+00:00", LATEST), "2026-12-09T17:30:00+00:00")

    def test_without_offset_is_utc(self):
        self.assertEqual(stored_published("2026-12-09T17:30:00", LATEST), "2026-12-09T17:30:00+00:00")

    def test_future_is_latest(self):
        self.assertEqual(stored_published("2026-12-25T15:36:04+00:00", LATEST), LATEST.isoformat())

    def test_empty_and_unparseable_kept(self):
        self.assertEqual(stored_published("", LATEST), "")
        self.assertEqual(stored_published("yesterday", LATEST), "yesterday")


class StoreAndMigrateTest(unittest.TestCase):
    def setUp(self):
        self.conn = connect(":memory:")
        self.addCleanup(self.conn.close)

    def test_newest_first_across_offsets(self):
        store_documents(self.conn, [doc("nz", "2020-12-10T10:07:13+13:00"), doc("uk", "2020-12-09T21:38:12+00:00")])
        self.assertEqual([r["id"] for r in query_documents(self.conn)], ["uk", "nz"])

    def test_migration(self):
        rows = [("nz", "2026-12-10T10:07:13+13:00", "2026-12-09T21:53:53+00:00"),
                ("future", "2026-12-25T15:36:04+00:00", "2026-12-09T21:53:53+00:00"),
                ("ok", "2026-12-09T17:30:00+00:00", "2026-12-09T21:53:53+00:00"),
                ("none", "", "2026-12-09T21:53:53+00:00")]
        self.conn.executemany("INSERT INTO pnit_documents (id, source, source_type, title, published_at, fetched_at)"
                              " VALUES (?, 'S', 'rss', ?, ?, ?)", [(i, i, p, f) for i, p, f in rows])
        _published_utc(self.conn)
        got = {r["id"]: r["published_at"] for r in self.conn.execute("SELECT id, published_at FROM pnit_documents")}
        self.assertEqual(got, {"nz": "2026-12-09T21:07:13+00:00", "future": "2026-12-09T21:53:53+00:00",
                               "ok": "2026-12-09T17:30:00+00:00", "none": ""})


if __name__ == "__main__":
    unittest.main()

import io
import os
import queue
import tempfile
import threading
import time
import unittest
import unittest.mock
from datetime import date, datetime

import enricher  # noqa: F401 - puts pnit on the path
from commands.sync import last_synced
from pnitlib.enrich import mark_enriched
from pnitlib.fetching import last_fetch
from pnitlib.migrations import connect
from pnitlib.model import Document
from pnitlib.stage import StageLog, stage_stats
from pnitlib.stories import store_documents
from enricher import pipeline


def doc(i, published):
    return Document(id=i, source="S", source_type="rss", title=i, body="", author="", published_at=published,
                    canonical_url=f"https://x.example/{i}", language="en")


class PipelineTest(unittest.TestCase):
    def setUp(self):
        self.conn = connect(":memory:")
        self.addCleanup(self.conn.close)
        store_documents(self.conn, [doc("old", "2026-01-01T00:00:00+00:00"), doc("new", "2026-01-03T00:00:00+00:00"),
                                    doc("mid", "2026-01-02T00:00:00+00:00"), doc("done", "2026-01-04T00:00:00+00:00")])
        mark_enriched(self.conn, ["done"])
        self.conn.commit()

    def test_a_pass_takes_the_queued_stories_first_then_the_database_queues(self):
        q = queue.Queue()
        for story in ("old", "done", "old"):  # done: enriched already; old twice
            q.put(story)
        with unittest.mock.patch.object(pipeline, "ENRICH_PASS", 2):
            batch = pipeline.take(q, self.conn, "run1", None, 0)
        self.assertEqual([r["id"] for r in batch], ["old", "new"])  # then the newest waiting
        claimed = {r["story"] for r in self.conn.execute("SELECT story FROM pnit_enrich_claims WHERE run = 'run1'")}
        self.assertEqual(claimed, {"old", "new"})
        self.assertEqual([r["id"] for r in pipeline.take(queue.Queue(), self.conn, "run2", None, 0)], ["mid"])

    def test_the_queue_drops_ids_when_full(self):
        q = queue.Queue(2)
        pipeline.enqueue(q)(["a", "b", "c"])
        self.assertEqual([q.get_nowait(), q.get_nowait()], ["a", "b"])
        self.assertTrue(q.empty())

    def test_common_words_go_to_both_finders(self):
        spacy, gliner = type("F", (), {"common": {}})(), type("F", (), {"common": {}})()
        both = type("B", (), {"common": {}, "spacy": spacy, "gliner": gliner})()
        pipeline.set_common(both, {"en": {"the"}})
        self.assertEqual([both.common, spacy.common, gliner.common], [{"en": {"the"}}] * 3)

    def test_the_full_copy_is_due_once_in_its_hour(self):
        five = datetime(2026, 11, 21, 5, 10)
        self.assertTrue(pipeline.full_due(five, None, "05"))
        self.assertFalse(pipeline.full_due(five, date(2026, 11, 21), "05"))  # done today
        self.assertFalse(pipeline.full_due(datetime(2026, 11, 21, 6, 0), None, "05"))

    def test_a_copy_every_few_minutes_into_production_without_a_vacuum(self):
        with tempfile.TemporaryDirectory() as tmp:
            src, dst = os.path.join(tmp, "fetch.db"), os.path.join(tmp, "prod.db")
            fetch_db = connect(src)
            store_documents(fetch_db, [doc("a", "2026-01-01T00:00:00+00:00")])
            fetch_db.close()
            waits = []

            class Stop(threading.Event):
                def wait(self, timeout=None):  # the first copy at once (none yet), then stop while waiting for the next
                    waits.append(timeout)
                    return len(waits) > 1
            stop = Stop()
            stage_log = StageLog()
            stage_log.add("enrich", time.time(), 2.0, 1)  # another thread's, written with the copy
            vacuums = []
            with unittest.mock.patch("commands.sync.vacuum_documents", vacuums.append), \
                    unittest.mock.patch("sys.stdout", io.StringIO()):
                pipeline._copy(src, dst, "99", stage_log)(stop)  # 99: never the full copy's hour
            prod = connect(dst)
            self.addCleanup(prod.close)
            self.assertEqual(waits[0], 0)
            self.assertAlmostEqual(waits[1], pipeline.COPY_EVERY, delta=5)
            self.assertEqual([r["id"] for r in prod.execute("SELECT id FROM pnit_documents")], ["a"])
            self.assertIsNotNone(last_synced(prod, f"SQLite {src}"))
            self.assertIsNotNone(last_fetch(prod))  # new stories on the site: its "last fetch"
            self.assertEqual(vacuums, [])
            self.assertEqual([(s["name"], s["count"], s["stories"]) for s in stage_stats(prod)["hour"]],
                             [("enrich", 1, 1), ("copy", 1, 1)])

    def test_both_databases_pruned_to_the_last_days_liked_ones_kept(self):
        fetch_db, prod = connect(":memory:"), connect(":memory:")
        self.addCleanup(fetch_db.close)
        self.addCleanup(prod.close)
        old, new = "2020-01-01T00:00:00+00:00", datetime.now().astimezone().isoformat()
        for conn in (fetch_db, prod):
            store_documents(conn, [doc("old", old), doc("liked", old), doc("new", new)])
        prod.execute("INSERT INTO pnit_user_likes (username, story, liked_at) VALUES ('u', 'liked', 0)")
        prod.commit()
        pipeline.prune_both(fetch_db, prod)
        ids = lambda conn: sorted(r["id"] for r in conn.execute("SELECT id FROM pnit_documents"))
        self.assertEqual(ids(fetch_db), ["new"])
        self.assertEqual(ids(prod), ["liked", "new"])


if __name__ == "__main__":
    unittest.main()

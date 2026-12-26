import io
import os
import sys
import tempfile
import unittest
import unittest.mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pnit  # noqa: E402
from pnitlib import stage  # noqa: E402
from pnitlib.migrations import connect  # noqa: E402


class StageTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = tmp.name
        self.conn = connect(os.path.join(tmp.name, "t.db"))
        self.addCleanup(self.conn.close)
        self.clock = 1000.0
        patch = unittest.mock.patch.object(stage.time, "time", lambda: self.clock)
        patch.start()
        self.addCleanup(patch.stop)

    def test_a_stage_and_how_far_it_is(self):
        stage.set_stage(self.conn, "copy", 0, 300)
        self.clock += 30
        stage.set_stage(self.conn, "copy", 120, 300, "changed stories")
        self.assertEqual(stage.current_stage(self.conn),
                         {"name": "copy", "done": 120, "total": 300, "detail": "changed stories", "started_at": 1000})
        stage.clear_stage(self.conn)  # the copy's done
        self.assertIsNone(stage.current_stage(self.conn))

    def test_a_stage_not_updated_for_a_while_is_over(self):
        stage.set_stage(self.conn, "copy", 1, 10)
        self.clock += stage.STALE + 1  # its run died
        self.assertIsNone(stage.current_stage(self.conn))

    def test_the_reporter_writes_now_and_then_but_always_the_end(self):
        report = stage.Reporter(self.conn, "copy")
        with unittest.mock.patch.object(stage.time, "monotonic", lambda: 0.0):
            report(1, 10)
            report(2, 10)  # too soon: not written
            self.assertEqual(stage.current_stage(self.conn)["done"], 1)
            report(10, 10)  # finished: written anyway
            self.assertEqual(stage.current_stage(self.conn)["done"], 10)

    def test_a_copy_says_so_in_its_target_and_clears_it_when_done(self):
        src, dst = os.path.join(self.tmp, "src.db"), os.path.join(self.tmp, "dst.db")
        connect(src).close()
        seen = []
        real = stage.set_stage

        def spy(conn, name, *args):
            seen.append(name)
            real(conn, name, *args)
        with unittest.mock.patch("commands.sync.set_stage", spy), unittest.mock.patch("sys.stdout", io.StringIO()):
            self.assertEqual(pnit.main(["sync", src, dst]), 0)
        self.assertEqual(seen[0], "copy")
        target = connect(dst)
        self.addCleanup(target.close)
        self.assertIsNone(stage.current_stage(target))  # cleared


    def test_the_last_hours_stages_and_the_vacuums_of_the_last_day_and_week(self):
        log = stage.StageLog()
        now = self.clock
        log.add("fetch", now - 100, 1.0, 3)
        log.add("fetch", now - 50, 3.0, 1)
        log.add("enrich", now - 40, 10.0, 500)
        log.add("fetch", now - stage.HOUR - 1, 99.0, 9)  # over an hour ago: not in the hour's
        log.add("fetch", now - stage.STAGE_TIMES_KEEP - 1, 99.0, 9)  # older than kept: gone at the flush
        log.flush(self.conn)
        log.flush(self.conn)  # nothing new: nothing twice
        stage.record_stage(self.conn, "vacuum", now - 2 * stage.DAY, 100.0)
        stage.record_stage(self.conn, "vacuum", now - 3600, 140.0)
        stats = stage.stage_stats(self.conn)
        self.assertEqual(stats["hour"], [
            {"name": "fetch", "count": 2, "average": 2.0, "stories": 4, "busy": 4.0},
            {"name": "enrich", "count": 1, "average": 10.0, "stories": 500, "busy": 10.0}])
        self.assertEqual(stats["vacuum"], {
            "last_at": int(now - 3600), "last_seconds": 140.0,
            "day": {"count": 1, "average": 140.0, "min": 140.0, "max": 140.0},
            "week": {"count": 2, "average": 120.0, "min": 100.0, "max": 140.0}})
        self.assertEqual(self.conn.execute("SELECT COUNT(*) AS n FROM pnit_stage_times").fetchone()["n"], 6)

    def test_a_copys_vacuum_is_recorded_in_its_target(self):
        src, dst = os.path.join(self.tmp, "src.db"), os.path.join(self.tmp, "dst.db")
        source = connect(src)
        source.execute("INSERT INTO pnit_documents (id, source, source_type, title, body, author, published_at,"
                       " canonical_url, tags, language, raw_payload, fetched_at) VALUES"
                       " ('a', 'S', 'rss', 'T', '', '', '', '', '', 'en', '', '2026-01-01T00:00:00+00:00')")
        source.commit()
        source.close()
        with unittest.mock.patch("sys.stdout", io.StringIO()):
            self.assertEqual(pnit.main(["sync", src, dst]), 0)
        target = connect(dst)
        self.addCleanup(target.close)
        self.assertEqual(stage.stage_stats(target)["vacuum"]["last_at"], 1000)
        self.assertEqual(stage.stage_stats(self.conn), {"hour": [], "vacuum": None})


if __name__ == "__main__":
    unittest.main()

import os
import tempfile
import threading
import time
import unittest
import unittest.mock

import pnitlib.fetching
from pnitlib.connectors import API_CONNECTORS
from pnitlib.enrich import Timings
from pnitlib.feeds import Feed
from pnitlib.fetching import (
    fetch_lock_holder,
    fetch_progress,
    last_fetch,
    request_fetch,
)
from pnitlib.migrations import connect
from pnitlib.roundrobin import PIPELINE_USER, PROGRESS_EVERY, REQUEST_POLL, RoundRobin
from pnitlib.stage import StageLog, stage_stats

FEEDS = [Feed(f"https://{c}.example/rss", c.upper(), "", ()) for c in "abc"]


def rss(url):
    item = url.split("//")[1].split(".")[0]
    return f"<rss><channel><title>{item}</title><item><title>{item}</title><guid>{item}1</guid></item></channel></rss>".encode()


class RoundRobinTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.paths = os.path.join(tmp.name, "fetch.db"), os.path.join(tmp.name, "prod.db")
        self.conn, self.prod = connect(self.paths[0]), connect(self.paths[1])
        self.addCleanup(self.conn.close)
        self.addCleanup(self.prod.close)
        self.urls, self.new = [], []
        self.now = time.time()  # the feeds' fetched_at are real times: the cooldown compares with them

        def fetch_url(url):
            self.urls.append(url)
            return rss(url)
        for patch in (unittest.mock.patch.object(pnitlib.fetching, "read_feeds_file", lambda: FEEDS),
                      unittest.mock.patch.object(pnitlib.fetching, "fetch_url", fetch_url),
                      unittest.mock.patch.dict(API_CONNECTORS, {}, clear=True)):
            patch.start()
            self.addCleanup(patch.stop)
        self.stage_log = StageLog()
        self.rr = RoundRobin(self.conn, self.prod, self.new.extend, Timings(), Timings(), round_seconds=30,
                             clock=lambda: self.now, workers=1, stage_log=self.stage_log)
        self.addCleanup(self.rr.pool.shutdown)

    def settle(self):
        """Handle the downloads' events till none is in flight."""
        while self.rr.in_flight:
            self.rr.handle(self.rr.events.get(timeout=5))

    def at(self, offset):
        self.now = self.rr.started + offset
        wait = self.rr.step()
        self.settle()
        self.rr.write_progress()
        return wait

    def test_a_round_spreads_the_feeds_over_its_time_then_starts_again(self):
        self.rr.start_round()
        self.assertEqual(self.rr.interval(), 10)
        self.assertEqual(self.at(0), 10)  # a, then the next in 10 s
        self.assertEqual(self.urls, ["https://a.example/rss"])
        self.at(9)
        self.assertEqual(len(self.urls), 1)
        self.at(25)  # b and c were both due
        self.assertEqual(self.urls, [f.url for f in FEEDS])
        self.assertEqual(self.new, ["a1", "b1", "c1"])  # each new story's id, as it's stored
        self.stage_log.flush(self.prod)  # each feed a piece of the fetch stage, for the site
        self.assertEqual([(s["name"], s["count"], s["stories"]) for s in stage_stats(self.prod)["hour"]], [("fetch", 3, 3)])
        self.assertEqual([p["status"] for p in fetch_progress(self.prod)], ["done"] * 3)
        started = self.rr.started
        self.at(30)  # the round's time is up and its downloads are in: the next
        self.assertGreater(self.rr.started, started)
        self.assertEqual([p["status"] for p in fetch_progress(self.prod)], ["pending"] * 3)
        self.assertIsNotNone(last_fetch(self.conn))

    def test_a_fetch_asked_for_goes_ahead_of_the_round_unless_just_fetched(self):
        self.rr.start_round()
        self.at(0)
        request_fetch(self.prod, "zbigniew", ["https://a.example/rss", "https://c.example/rss"])
        self.now += REQUEST_POLL
        self.rr.step()
        self.settle()
        self.assertEqual(self.urls, ["https://a.example/rss", "https://c.example/rss", "https://b.example/rss"])
        # a: fetched seconds ago, so not again; c: asked for, ahead of b, the round's (due at 10)

    def test_a_round_holds_the_fetch_lock_in_both_databases_till_it_stops(self):
        stop = threading.Event()

        def run():  # a thread's own connections, as the pipeline's
            conn, prod = connect(self.paths[0]), connect(self.paths[1])
            rr = RoundRobin(conn, prod, self.new.extend, Timings(), Timings(), round_seconds=30, workers=1)
            try:
                rr.run(stop)
            finally:
                conn.close()
                prod.close()
        thread = threading.Thread(target=run)
        thread.start()
        deadline = time.time() + 5
        while (fetch_lock_holder(self.prod) is None or len(self.new) < 1) and time.time() < deadline:
            time.sleep(0.01)
        self.assertEqual(fetch_lock_holder(self.prod)["username"], PIPELINE_USER)
        self.assertEqual(fetch_lock_holder(self.conn)["username"], PIPELINE_USER)
        stop.set()
        thread.join(5)
        self.assertFalse(thread.is_alive())
        self.assertIsNone(fetch_lock_holder(self.prod))
        self.assertIsNone(fetch_lock_holder(self.conn))

    def test_the_feeds_status_is_written_together_every_few_seconds(self):
        self.rr.start_round()
        self.rr._submit(0, self.rr.jobs[0])
        self.rr._submit(2, self.rr.jobs[2])
        self.settle()
        self.assertEqual([p["status"] for p in fetch_progress(self.prod)], ["pending"] * 3)  # not yet written
        self.rr.next = len(self.rr.order)  # none of the round's due: only the write
        self.rr.write_progress()
        self.rr._status(1, "running")
        self.now = self.rr.written + PROGRESS_EVERY - 1
        self.rr.step()  # too soon
        self.assertEqual(fetch_progress(self.prod)[1]["status"], "pending")
        self.now += 1
        self.rr.step()
        self.assertEqual([(p["name"], p["status"], p["added"]) for p in fetch_progress(self.prod)],
                         [("A", "done", 1), ("B", "running", 0), ("C", "done", 1)])

    def test_a_failed_download_is_that_feeds_error(self):
        def fail():
            raise OSError("down")
        self.rr.start_round()
        self.rr._submit(0, ("https://a.example/rss", (), fail))
        self.settle()
        self.rr.write_progress()
        self.assertEqual(fetch_progress(self.prod)[0]["status"], "error")
        status = self.conn.execute("SELECT error FROM pnit_feed_status WHERE feed = 'https://a.example/rss'").fetchone()
        self.assertEqual(status["error"], "down")


if __name__ == "__main__":
    unittest.main()

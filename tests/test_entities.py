import io
import os
import sys
import tempfile
import time
import unittest
import unittest.mock
from collections import Counter
from datetime import datetime

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from pnitlib.analysis import _distinct_names, _entity_vectors, _tfidf_counts, build_graph, cluster_words_share, entity_kinds_from_params, graph_for, log, prefer_entity_kind, store_entities, without_story_outliers
from pnitlib.enrich import ENRICH_CLAIM_TTL, ENRICH_VERSION, Timings, _Dots, _enrich_queue, claim_stories, enrich_priority, enrich_progress, enrich_ranking, mark_enriched, mark_for_redo, release_claims, timing_report
from pnitlib.migrations import connect
from pnitlib.model import Document
from pnitlib.progress import took
from pnitlib.stories import store_documents
import pnitlib.analysis


def story(id_, title, language, body=""):
    return {"id": id_, "title": title, "body": body, "language": language, "source": "S", "source_type": "rss",
            "published_at": "", "canonical_url": f"https://x.example/{id_}", "raw_payload": "", "image": ""}


class TimingReportTest(unittest.TestCase):
    def test_parts(self):
        timings = Timings()
        for part, seconds in [("names", 8.0), ("db: writes", 1.0)]:
            timings.add(part, seconds)
        report = timing_report(timings, 10.0)
        self.assertIn("names                     8.0s   80.0%", report)
        self.assertIn("other                     1.0s", report)


class TookTest(unittest.TestCase):
    def test_formats(self):
        for elapsed, text in [(4.24, "Took 4.2s."), (125, "Took 2m 05s."), (3723, "Took 1h 02m 03s.")]:
            with unittest.mock.patch.object(time, "monotonic", return_value=1000 + elapsed):
                self.assertEqual(took(1000), text)


class DotsTest(unittest.TestCase):
    def test_count_every_n(self):
        out = io.StringIO()
        with unittest.mock.patch("sys.stdout", out):
            totals = iter([(8, 100), (10, 100), (12, 130)])  # a fetch added stories in between
            dots = _Dots(lambda: next(totals), every=2)
            dots.start()
            for _ in range(5):
                dots.dot()
            dots.end_line()
        self.assertEqual(out.getvalue(), "8/100\n.. 10/100\n.. 12/130\n.\n")

    def test_same_count_is_one_line(self):
        out = io.StringIO()
        with unittest.mock.patch("sys.stdout", out):
            totals = iter([(8, 100), (8, 100), (8, 100), (12, 100)])
            dots = _Dots(lambda: next(totals), every=2, repeat=False)
            dots.start()
            for _ in range(6):
                dots.dot()
            dots.end_line()
        self.assertEqual(out.getvalue(), "8/100\n.. 8/100\n.. 12/100\n")

    def test_same_count_keeps_a_partial_line(self):
        out = io.StringIO()
        with unittest.mock.patch("sys.stdout", out):
            totals = iter([(8, 100), (8, 100), (8, 100)])
            dots = _Dots(lambda: next(totals), every=2, repeat=False)
            dots.start()
            for _ in range(5):
                dots.dot()
            dots.end_line()
        self.assertEqual(out.getvalue(), "8/100\n.. 8/100\n.\n")


ROWS = [
    story("en1", "Putin meets Modi in Delhi over oil trade", "en"),
    story("ru1", "Путин встретился с Моди в Дели", "ru"),
    story("en2", "Garden snails thrive in wet spring weather", "en"),
    story("en3", "Snails thrive as spring weather turns wet in gardens", "en"),
    story("ru2", "Погода весной", "ru"),
]
ENTITIES = {"en1": {"Q7747", "Q1058", "Q1353"}, "ru1": {"Q7747", "Q1058", "Q1353"}}
LABELS = {"Q7747": "Vladimir Putin", "Q1058": "Narendra Modi", "Q1353": "Delhi"}


class ClaimTest(unittest.TestCase):
    def setUp(self):
        self.conn = connect(":memory:")
        self.addCleanup(self.conn.close)
        store_documents(self.conn, [Document(
            id=i, source="S", source_type="rss", title=f"Story {i}", body="", author="",
            published_at=f"2026-01-0{n}T00:00:00+00:00", canonical_url=f"https://x.example/{i}", language="en")
            for n, i in enumerate(["a", "b", "c"], 1)])

    def queue(self):
        return [r["id"] for r in _enrich_queue(self.conn, 10, set())]

    def test_runs_do_not_overlap(self):
        self.assertEqual(claim_stories(self.conn, "run1", ["c", "b"]), {"c", "b"})
        self.assertEqual(claim_stories(self.conn, "run2", ["c", "b", "a"]), {"a"})
        self.assertEqual(self.queue(), [])
        release_claims(self.conn, "run1")
        self.assertEqual(self.queue(), ["c", "b"])

    def test_claims_of_a_dead_run_lapse(self):
        claim_stories(self.conn, "dead", ["c"])
        later = time.time() + ENRICH_CLAIM_TTL + 1
        with unittest.mock.patch.object(time, "time", return_value=later):
            self.assertEqual(self.queue(), ["c", "b", "a"])
            self.assertEqual(claim_stories(self.conn, "alive", ["c"]), {"c"})


class EnrichPriorityTest(unittest.TestCase):
    def test_age_halves_it(self):
        now = 1_800_000_000
        day = "2027-01-15T08:00:00+00:00"
        t0 = datetime.fromisoformat(day).timestamp()
        self.assertAlmostEqual(enrich_priority(day, t0), 1.0)
        self.assertAlmostEqual(enrich_priority(day, t0 + 24 * 3600), 0.5)
        self.assertAlmostEqual(enrich_priority("2027-01-15T08:00:00", t0), 1.0)  # no zone: UTC
        self.assertEqual(enrich_priority("", now), 0.0)

    def test_queue_and_ranking_are_newest_first(self):
        conn = connect(":memory:")
        self.addCleanup(conn.close)
        docs = [("new", "Other", "2026-01-02T00:00:00+00:00"),
                ("12h-older", "Mine", "2026-01-01T12:00:00+00:00"),
                ("2d-older", "Mine", "2025-12-31T00:00:00+00:00"),
                ("undated", "Mine", "")]
        store_documents(conn, [Document(
            id=i, source=src, source_type="rss", title=i, body="", author="", published_at=when,
            canonical_url=f"https://x.example/{i}", language="en") for i, src, when in docs])
        self.assertEqual([r["id"] for r in _enrich_queue(conn, 10, set())], ["new", "12h-older", "2d-older", "undated"])
        self.assertEqual([(r["source"], r["waiting"]) for r in enrich_ranking(conn)], [("Other", 1), ("Mine", 3)])

    def test_stale_enrich_version_reenters_the_queue(self):
        conn = connect(":memory:")
        self.addCleanup(conn.close)
        store_documents(conn, [Document(
            id="a", source="S", source_type="rss", title="A", body="", author="",
            published_at="2026-01-02T00:00:00+00:00", canonical_url="https://x.example/a", language="en")])
        conn.execute("INSERT INTO pnit_enriched (story, enriched_at, version) VALUES ('a', 1, 0)")
        conn.commit()
        self.assertEqual([r["id"] for r in _enrich_queue(conn, 10, set())], ["a"])
        self.assertEqual(enrich_progress(conn), (0, 1))
        mark_enriched(conn, ["a"], when=2)
        conn.commit()
        self.assertEqual([r["id"] for r in _enrich_queue(conn, 10, set())], [])
        self.assertEqual(conn.execute("SELECT version FROM pnit_enriched WHERE story = 'a'").fetchone()["version"],
                         ENRICH_VERSION)
        self.assertEqual(enrich_progress(conn), (1, 1))

    def test_redo_puts_the_most_recently_enriched_back_in_the_queue(self):
        conn = connect(":memory:")
        self.addCleanup(conn.close)
        store_documents(conn, [Document(
            id=i, source="S", source_type="rss", title=i, body="", author="",
            published_at="2026-01-02T00:00:00+00:00", canonical_url=f"https://x.example/{i}", language="en") for i in "abcd"])
        conn.executemany("INSERT INTO pnit_enriched (story, enriched_at, version) VALUES (?, ?, ?)",
                         [("a", 1, ENRICH_VERSION), ("b", 3, ENRICH_VERSION), ("c", 2, ENRICH_VERSION), ("d", 4, 0)])
        conn.commit()
        self.assertEqual(mark_for_redo(conn, 2), 2)  # b and c; d is waiting already
        self.assertEqual(sorted(r["id"] for r in _enrich_queue(conn, 10, set())), ["b", "c", "d"])
        self.assertEqual(mark_for_redo(conn, 5), 1)  # only a is left at the current version


class ClusterWordsTest(unittest.TestCase):
    def test_keeps_each_storys_most_distinctive_share(self):
        counts = [Counter({"oil": 3, "trade": 1, "delhi": 1, "rare": 1}), Counter({"oil": 1, "trade": 1, "rare": 1}),
                  Counter({"delhi": 1, "trade": 1}), Counter({"cats": 1})]
        everything = _tfidf_counts(counts)
        kept = _tfidf_counts(counts, keep=0.5)
        self.assertEqual(set(everything[0]), {"oil", "trade", "delhi", "rare"})
        self.assertEqual(set(kept[0]), {"oil", "delhi"})  # 2 of 4: oil repeats; trade is in most stories; delhi ties rare
        self.assertEqual(len(kept[3]), 0)  # a word in no other story can't link anything

    def test_share_comes_from_the_environment(self):
        for raw, share in [("", 0.1), ("25", 0.25), ("100", 1.0), ("0", 0.1), ("lots", 0.1)]:
            with unittest.mock.patch.dict(os.environ, {"PNIT_CLUSTER_WORDS_PERCENT": raw}), \
                    unittest.mock.patch.object(log, "warning"):
                self.assertEqual(cluster_words_share(), share)


class EntityKindTest(unittest.TestCase):
    def test_prefer_and_store_fill_empty(self):
        self.assertEqual(prefer_entity_kind("", "LOC"), "LOC")
        self.assertEqual(prefer_entity_kind("PER", "LOC"), "PER")
        self.assertEqual(prefer_entity_kind("LOC", "ORG"), "ORG")
        self.assertEqual(prefer_entity_kind("DATE", "LOC"), "LOC")
        conn = connect(":memory:")
        self.addCleanup(conn.close)
        store_entities(conn, [("en", "Delhi", "Q1353", "Delhi", ""), ("en", "Delhi", "Q1353", "Delhi", "LOC")])
        self.assertEqual(conn.execute("SELECT kind FROM pnit_entities WHERE entity = 'Q1353'").fetchone()["kind"], "LOC")
        store_entities(conn, [("en", "Delhi", "Q1353", "Delhi", "PER")])  # non-empty kind is not overwritten
        self.assertEqual(conn.execute("SELECT kind FROM pnit_entities WHERE entity = 'Q1353'").fetchone()["kind"], "LOC")

    def test_kinds_from_params(self):
        self.assertIsNone(entity_kinds_from_params([]))
        self.assertEqual(entity_kinds_from_params(["PER", "unknown", "nope"]), {"PER", ""})
        self.assertEqual(entity_kinds_from_params(["LOC"]), {"LOC"})

    def test_without_story_outliers(self):
        few = [{"stories": n} for n in range(1, 6)]
        self.assertEqual(without_story_outliers(few), few)  # need 8+ for a fence
        # Seven common, one spike: the spike is above Q3 + 1.5×IQR.
        rows = [{"stories": n, "label": str(n)} for n in (1, 1, 2, 2, 3, 3, 4, 100)]
        kept = without_story_outliers(rows)
        self.assertEqual([r["label"] for r in kept], ["1", "1", "2", "2", "3", "3", "4"])
        flat = [{"stories": 5} for _ in range(10)]
        self.assertEqual(without_story_outliers(flat), flat)  # no one above the fence


class EntityGraphTest(unittest.TestCase):

    def linked(self, graph):
        ids = [n["id"] for n in graph["nodes"]]
        return {frozenset((ids[link["source"]], ids[link["target"]])) for link in graph["links"]}

    def test_entities_link_across_languages_words_within(self):
        plain = self.linked(build_graph(ROWS))
        enriched = build_graph(ROWS, entities=ENTITIES, entity_labels=LABELS)
        self.assertNotIn(frozenset({"en1", "ru1"}), plain)
        self.assertIn(frozenset({"en1", "ru1"}), self.linked(enriched))
        self.assertIn(frozenset({"en2", "en3"}), self.linked(enriched))
        label = next(c["label"] for c in enriched["clusters"] if c["size"] == 2 and "Putin" in c["label"])
        self.assertNotIn("e:", label)

    def test_labels_skip_case_and_word_repeats(self):
        self.assertEqual(_distinct_names(["Ukraine", "Washington", "ukraine", "putin", "Kyiv"], 3),
                         ["Ukraine", "Washington", "putin"])
        self.assertEqual(_distinct_names(["Vladimir Putin", "putin", "VLADIMIR PUTIN", "oil", "gas"], 3),
                         ["Vladimir Putin", "oil", "gas"])

    def test_words_do_not_link_across_languages(self):
        rows = [story("en", "Zelensky Kyiv drone strike", "en"), story("uk", "Zelensky Kyiv drone strike", "uk"),
                story("x", "unrelated cooking story", "en"), story("y", "another cooking story", "en")]
        self.assertIn(frozenset({"en", "uk"}), self.linked(build_graph(rows)))
        self.assertNotIn(frozenset({"en", "uk"}), self.linked(build_graph(rows, entities={})))

    def test_common_words_are_dropped_per_language(self):
        rows = [story(str(i), f"report today {w}", "en") for i, w in enumerate(["alpha", "beta", "gamma", "delta", "epsilon", "zeta"])]
        vectors = _entity_vectors(rows, [r["title"] for r in rows], {})
        self.assertFalse(any("t:en:report" in v for v in vectors))

    def test_graph_for_uses_entities_only_when_asked(self):
        conn = connect(":memory:")
        self.addCleanup(conn.close)
        with unittest.mock.patch.object(pnitlib.analysis, "build_graph", return_value={}) as bg:
            graph_for(conn, ROWS, False)
            self.assertEqual(bg.call_args.kwargs, {})
            graph_for(conn, ROWS, True)
            self.assertEqual(bg.call_args.kwargs["entities"], {})

if __name__ == "__main__":
    unittest.main()


class EntityListBuildTest(unittest.TestCase):
    def test_a_request_waits_for_the_build_under_way(self):
        """build_entity_list (the server's, at start) builds once; a request meanwhile waits for it."""
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        conn = connect(os.path.join(tmp.name, "t.db"))
        self.addCleanup(conn.close)
        conn.execute("INSERT INTO pnit_entities (entity, label) VALUES ('Q7747', 'Vladimir Putin')")
        conn.commit()
        real, builds = pnitlib.analysis._build_entity_base, []

        def slow(c):
            builds.append(1)
            time.sleep(0.2)
            return real(c)

        with unittest.mock.patch.object(pnitlib.analysis, "_build_entity_base", slow):
            pnitlib.analysis.build_entity_list(conn)
            pnitlib.analysis.build_entity_list(conn)  # one under way: no second
            rows = pnitlib.analysis._entity_base(conn)
        self.assertEqual([e["label"] for e in rows], ["Vladimir Putin"])
        self.assertEqual(len(builds), 1)

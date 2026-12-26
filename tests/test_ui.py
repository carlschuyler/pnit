import argparse
import base64
import getpass
import glob
import gzip
import hashlib
import hmac
import html
import http.client
import io
import json
import math
import os
import socket
import sqlite3
import re
import sys
import tempfile
import threading
import time
import unittest
import unittest.mock
import subprocess
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from html.parser import HTMLParser
from http.server import ThreadingHTTPServer

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import commands.sync
import pnit
from commands.adduser import cmd_adduser
from commands.fetch import cmd_fetch
from commands.sync import COPY_SKIPPED, COPY_TABLES, Source, _format_copy_progress, _insert_batches, copy_documents, copy_tables
from pnitlib.accounts import GUEST_TICKET_TTL, GUEST_TOKEN_SKEW, GUEST_TTL, delete_expired_guests, delete_user, SESSION_COOKIE, SESSION_TTL, authenticate, check_password, create_session, hash_password, issue_link_token, login_page, guest_name_page, normalize_email, normalize_username, save_password, session_email, set_password, token_email, guest_token_claims, use_guest_token
from pnitlib.analysis import build_graph, entity_labels, entity_relationships, entity_story_counts, log, story_entities
from pnitlib.api_shapes import API_ENDPOINTS, CHECK_API_ENV, check_shape
from pnitlib.articles import TRANSLATION_ATTEMPTS, _marked, claim_translations, finish_translation, store_translation
from pnitlib.config import HERE
from pnitlib.connectors import API_CONNECTORS, API_CONNECTOR_COUNTRIES
from pnitlib.content import article_paragraphs, image_url, summarize, word_count
from pnitlib.db import SCHEMA, is_database_url
from pnitlib.enrich import Timings, enrich_text
from pnitlib.feeds import Feed, _parse_rss, parse_feed
from pnitlib.fetching import FETCH_LOCK_TTL, PERSONAL_CHOICE, PIPELINE_USER, PERSONAL_FEED, _download_connector, acquire_fetch_lock, all_sources, downloads_report, connector_owners, disabled_feeds, feed_status, fetch_all, fetch_choices, fetch_lock_holder, fetch_percent, fetch_progress, record_feed_error, record_feed_size, record_feed_source, recent_feeds, release_fetch_lock, request_fetch, set_feed_disabled, set_progress, start_progress, take_requests, user_connector_sources, waiting_request
from pnitlib.migrations import API_SOURCES_OWNER, PUBLIC_CONNECTORS, _make_api_sources_personal, _public_news_connectors, connect, describe_database, fill_images, migrate
from pnitlib.model import Document
from pnitlib.news import LATEST_NEWS, NEWS
from pnitlib.moods import Clause, FEATURES, FEATURE_DEFAULTS, Mood, delete_mood, PAID_LABEL, PAYWALL_LABEL, STARTER_LABEL, STARTER_MOOD, add_user_feed, format_clause, like_story, liked_ids, list_sources, parse_clause, refresh_source_counts, personal_feed_key, record_labels, save_mood, search_sql, source_dates, source_labels, user_features, user_moods
from pnitlib.progress import configure_logging
from pnitlib.stats import article_stats, count_words, data_stats
from pnitlib.stories import list_labels, list_languages, query_documents, record_languages, record_sites, short_about, source_sites, store_documents, stories_where, tidy_about
from pnitlib.web import LIVE_RELOAD_ENV, UI_DIR, UIHandler, UIServer, _static_cache, cmd_serve
import pnitlib.analysis
import pnitlib.fetching
import pnitlib.migrations
import pnitlib.moods
import pnitlib.web


def doc(id_, source, published_at):
    return Document(
        id=id_, source=source, source_type="rss", title=id_, body="", author="",
        published_at=published_at, canonical_url="",
    )


class SummarizeTest(unittest.TestCase):
    def test_strips_html_and_entities(self):
        self.assertEqual(summarize("<p>Fish &amp; <a href='x'>chips</a></p>\n<p>today</p>"), "Fish & chips today")

    def test_drops_wordpress_footer(self):
        body = "<p>Massey has passed.</p><p>The post <a href='u'>X</a> appeared first on PRINT Magazine.</p>"
        self.assertEqual(summarize(body), "Massey has passed.")

    def test_truncates_at_word_boundary(self):
        self.assertEqual(summarize("alpha beta gamma", limit=12), "alpha beta…")


class ArticleStatsTest(unittest.TestCase):
    def setUp(self):
        self.conn = connect(":memory:")
        self.addCleanup(self.conn.close)

    def add(self, id_, source, body, owner=""):
        story = doc(id_, source, "2026-01-01T00:00:00+00:00")
        story.body = body
        story.owner = owner
        store_documents(self.conn, [story])

    def test_word_count_is_the_raw_text(self):
        body = "<p>First &amp; best.</p><p>Second<br>third</p><script>x</script>"
        self.assertEqual(word_count(None), 0)
        self.assertEqual(word_count(""), 0)
        self.assertEqual(word_count("你好"), 1)  # no spaces: one word, as the raw text page shows it
        self.assertEqual(word_count(body), sum(len(p.split()) for p in article_paragraphs(body)))
        self.assertEqual(word_count(body), 6)

    def test_empty_database(self):
        self.assertEqual(article_stats(self.conn, None),
                         {"stories": 0, "empty": 0, "median": 0, "p90": 0, "longest": 0, "buckets": []})

    def test_lengths_source_filter_skips_uncounted(self):
        self.add("a", "BBC", "one two")
        self.add("b", "BBC", "one two three four")
        self.add("c", "Other", "")
        self.assertEqual(self.conn.execute("SELECT words FROM pnit_documents WHERE id = 'a'").fetchone()["words"], 2)
        self.conn.execute("UPDATE pnit_documents SET words = -1 WHERE id = 'a'")
        self.conn.commit()
        stats = article_stats(self.conn, None)
        self.assertEqual(self.conn.execute("SELECT words FROM pnit_documents WHERE id = 'a'").fetchone()["words"], -1)
        self.assertEqual((stats["stories"], stats["empty"], stats["median"], stats["longest"]), (2, 1, 0, 4))
        self.assertEqual(sum(b["stories"] for b in stats["buckets"]), 2)
        only = article_stats(self.conn, None, sources=["BBC"])
        self.assertEqual((only["stories"], only["empty"], only["longest"]), (1, 0, 4))
        self.assertEqual([s["source"] for b in only["buckets"] for s in b["sources"]], ["BBC"])

    def test_tail_bucket_holds_the_longest(self):
        for i, body in enumerate(["one", "one", "one", " ".join(["word"] * 100)]):
            self.add(f"s{i}", "S", body)
        stats = article_stats(self.conn, None, bins=2)
        self.assertEqual((stats["stories"], stats["median"], stats["p90"], stats["longest"]), (4, 1, 1, 100))
        # Longest is under 1000, so the last bar is [0, longest] and nothing is counted twice.
        self.assertEqual(stats["buckets"], [
            {"low": 0, "high": 100, "stories": 4, "sources": [{"source": "S", "stories": 4}]},
        ])

    def test_last_bucket_is_the_top_thousand_words(self):
        self.add("short", "Short", "one")
        self.add("mid", "Mid", " ".join(["w"] * 3999))
        self.add("edge", "Edge", " ".join(["w"] * 4000))
        self.add("long", "Long", " ".join(["w"] * 5000))
        stats = article_stats(self.conn, None, bins=2)
        self.assertEqual([(b["low"], b["high"], b["stories"]) for b in stats["buckets"]], [
            (0, 1999, 1),
            (2000, 3999, 1),
            (4000, 5000, 2),
        ])
        self.assertEqual(stats["buckets"][-1]["sources"], [
            {"source": "Edge", "stories": 1},
            {"source": "Long", "stories": 1},
        ])
        self.assertEqual(sum(b["stories"] for b in stats["buckets"]), stats["stories"])

    def test_open_tail_stops_before_the_top_thousand(self):
        for i in range(100):
            self.add(f"s{i}", "Short", "one")
        self.add("mid", "Mid", " ".join(["w"] * 2000))
        self.add("long", "Long", " ".join(["w"] * 5000))
        stats = article_stats(self.conn, None, bins=2)
        self.assertEqual(stats["buckets"][-2], {
            "low": 2, "high": 3999, "stories": 1, "sources": [{"source": "Mid", "stories": 1}]})
        self.assertEqual(stats["buckets"][-1], {
            "low": 4000, "high": 5000, "stories": 1, "sources": [{"source": "Long", "stories": 1}]})
        self.assertEqual(sum(b["stories"] for b in stats["buckets"]), 102)

    def test_a_viewer_does_not_see_someone_elses_stories(self):
        self.add("pub", "S", "one two")
        self.add("mine", "Mine", "secret text here", owner="zbigniew")
        ann = article_stats(self.conn, "ann")
        self.assertEqual(ann["stories"], 1)
        self.assertEqual([s["source"] for b in ann["buckets"] for s in b["sources"]], ["S"])
        self.assertEqual(article_stats(self.conn, "zbigniew")["stories"], 2)
        self.assertEqual(article_stats(self.conn, None)["stories"], 2)

    def test_each_bucket_names_its_ten_most_common_sources(self):
        for i in range(9):
            for n in range(10 - i):  # S00: 10 stories … S08: 2
                self.add(f"s{i}-{n}", f"S{i:02d}", "one")
        for name in ("Zed", "ann", "Bob"):  # tied at 1; only the first name fits in the ten
            self.add(f"tie-{name}", name, "one")
        buckets = article_stats(self.conn, None)["buckets"]
        filled = [b for b in buckets if b["stories"]]
        self.assertEqual(len(filled), 1)
        self.assertEqual([(s["source"], s["stories"]) for s in filled[0]["sources"]],
                         [(f"S{i:02d}", 10 - i) for i in range(9)] + [("ann", 1)])
        self.assertTrue(all(b["sources"] == [] for b in buckets if not b["stories"]))


class SqliteTest(unittest.TestCase):
    def test_source_counts_read_the_index(self):
        conn = connect(":memory:")
        self.addCleanup(conn.close)
        plan = conn.execute("EXPLAIN QUERY PLAN SELECT source, COUNT(*) AS n FROM pnit_documents"
                            " WHERE (owner = '' OR owner = ?) GROUP BY source", ("zbigniew",)).fetchall()
        self.assertIn("COVERING INDEX pnit_documents_owner_source", " ".join(str(tuple(r)) for r in plan))

    def test_reads_proceed_during_a_write(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "t.db")
            writer, reader = connect(path), connect(path)
            self.addCleanup(reader.close)
            self.addCleanup(writer.close)
            self.assertEqual(reader.execute("PRAGMA journal_mode").fetchone()[0], "wal")
            store_documents(writer, [doc("a", "S", "")])
            writer.execute("BEGIN IMMEDIATE")
            writer.execute("DELETE FROM pnit_documents")
            # Uncommitted write in progress: the reader still sees the committed row, without waiting.
            started = time.monotonic()
            self.assertEqual([r["id"] for r in query_documents(reader)], ["a"])
            self.assertLess(time.monotonic() - started, 1)
            writer.execute("ROLLBACK")


class QueryTest(unittest.TestCase):
    def setUp(self):
        self.conn = connect(":memory:")
        self.addCleanup(self.conn.close)
        store_documents(self.conn, [
            doc("a", "BBC News", "2026-01-01T00:00:00+00:00"),
            doc("b", "BBC News", "2026-03-01T00:00:00+00:00"),
            doc("c", "Not BBC News", "2026-02-01T00:00:00+00:00"),
            doc("d", "BBC News", ""),
        ])

    def ids(self, **kw):
        return [r["id"] for r in query_documents(self.conn, **kw)]

    def test_personal_stories_only_for_their_owner(self):
        mine = doc("zbigniew a", "Mine", "2026-04-01T00:00:00+00:00")
        mine.owner = "zbigniew"
        store_documents(self.conn, [mine])
        record_languages(self.conn, [mine])
        self.assertEqual(self.ids(viewer="zbigniew"), ["zbigniew a", "b", "c", "a", "d"])
        self.assertEqual(self.ids(viewer="ann"), ["b", "c", "a", "d"])
        self.assertEqual(self.ids(viewer=""), ["b", "c", "a", "d"])
        self.assertEqual(self.ids(), ["zbigniew a", "b", "c", "a", "d"])  # the CLI
        self.assertIn("Mine", [s for s, _n in list_sources(self.conn, "zbigniew")])
        self.assertNotIn("Mine", [s for s, _n in list_sources(self.conn, "ann")])

    def test_since_compares_times_across_offsets(self):
        store_documents(self.conn, [
            doc("east", "S", "2026-03-01T09:00:00+05:00"),  # 04:00 UTC: before
            doc("west", "S", "2026-03-01T00:30:00-05:00"),  # 05:30 UTC: after, though its text sorts lower
            doc("naive", "S", "2026-03-01T06:00:00"),  # no offset: UTC
        ])
        since = datetime(2026, 3, 1, 5, 0, tzinfo=timezone.utc)
        self.assertEqual(sorted(self.ids(since=since, limit=100)), ["naive", "west"])

    def test_entity_matches_only_the_stories_enrich_linked_it_to(self):
        tagged, english, indonesian, other = (doc(i, "S", "") for i in ("tagged", "english", "indonesian", "other"))
        english.body = "Peacekeepers in the Central African Republic"
        indonesian.title = "Misi perdamaian di Republik Afrika Tengah"
        store_documents(self.conn, [tagged, english, indonesian, other])
        self.conn.execute("INSERT INTO pnit_entities (entity, label) VALUES ('Q929', 'Central African Republic')")
        self.conn.execute("INSERT INTO pnit_entity_cache (language, surface, entity) VALUES ('id', 'Republik Afrika Tengah', 'Q929')")
        self.conn.execute("INSERT INTO pnit_story_entities (story, entity) VALUES ('tagged', 'Q929')")
        self.conn.commit()
        self.assertEqual(sorted(self.ids(entity="Q929", limit=100)), ["tagged"])  # by its id: naming it isn't enough
        self.assertEqual(self.ids(entity="Q1", limit=100), [])
        indonesian.id, indonesian.source, indonesian.language = "antara", "ANTARA", "id"
        store_documents(self.conn, [indonesian])
        self.conn.execute("INSERT INTO pnit_story_entities (story, entity) VALUES ('antara', 'Q929')")
        self.conn.commit()
        self.assertEqual(stories_where(self.conn, "zbigniew", entity="Q929"),
                         [{"source": "ANTARA", "language": "id", "stories": 1}, {"source": "S", "language": "", "stories": 1}])

    def test_exact_sources_and_sort(self):
        self.assertEqual(self.ids(sources=["BBC News"]), ["b", "a", "d"])
        self.assertEqual(self.ids(sources=["BBC News"], oldest_first=True), ["a", "b", "d"])
        self.assertEqual(self.ids(sources=["BBC News", "Not BBC News"]), ["b", "c", "a", "d"])

    def test_search_title_or_body(self):
        hit = doc("e", "BBC News", "")
        hit.title, hit.body = "Mars Rover Lands", "Probe touches down"
        odd = doc("f", "BBC News", "")
        odd.title = "100% sure_thing"
        store_documents(self.conn, [hit, odd])
        self.assertEqual(self.ids(search="rover"), ["e"])
        self.assertEqual(self.ids(search="TOUCHES"), ["e"])
        self.assertEqual(self.ids(search="0%"), ["f"])
        self.assertEqual(self.ids(search="e_t"), ["f"])
        self.assertEqual(self.ids(search="e%t"), [])
        self.assertEqual(self.ids(search="rover", sources=["Not BBC News"]), [])

    def test_language_from_feed_filters_by_source(self):
        rss = parse_feed(b"<rss><channel><title>Tico</title><language>es-CR</language>"
                              b"<item><title>Hola</title><link>https://t.example/1</link></item></channel></rss>")
        atom = parse_feed(b'<feed xmlns="http://www.w3.org/2005/Atom" xml:lang="en-US"><title>Blog</title>'
                               b'<entry><title>Hi</title><id>x</id></entry></feed>')
        self.assertEqual([d.language for d in rss + atom], ["es", "en"])
        for docs in (rss, atom):
            store_documents(self.conn, docs)
            record_languages(self.conn, docs)
        self.assertEqual(list_languages(self.conn), ["en", "es"])
        self.assertEqual([r["title"] for r in query_documents(self.conn, languages=["es"])], ["Hola"])
        # Older stories with no stored language still match through their source.
        store_documents(self.conn, [doc("old", "Tico", "")])
        self.assertEqual(sorted(self.ids(languages=["es"])), sorted(["old", rss[0].id]))
        self.assertEqual(sorted(self.ids(languages=["es", "en"])), sorted(["old", rss[0].id, atom[0].id]))
        self.assertEqual(self.ids(languages=["fr"]), [])
        self.assertEqual(len(self.ids(limit=100)), 7)

    def test_same_article_shows_once(self):
        def story(id_, source, url):
            d = doc(id_, source, "2026-11-12T17:54:50+00:00")
            d.canonical_url = url
            return d
        bbc = "https://www.bbc.co.uk/news/articles/c6x?at_medium=RSS&at_campaign=rss"
        store_documents(self.conn, [
            story("bbc#1", "BBC News", bbc), story("bbc#4", "BBC News", bbc), story("bbc#0", "BBC News (UK)", bbc),
            story("u1", "Blog", "https://Blog.example/a?utm_source=x"), story("u2", "Blog", "https://blog.example/a#top"),
            story("p1", "Blog", "https://blog.example/?p=1"), story("p2", "Blog", "https://blog.example/?p=2"),
        ])
        ids = self.ids(limit=100)
        self.assertEqual(len([i for i in ids if i.startswith("bbc")]), 1)
        self.assertEqual(len([i for i in ids if i.startswith("u")]), 1)
        self.assertIn("p1", ids)
        self.assertIn("p2", ids)
        # Each source on its own still has its copy.
        self.assertEqual(self.ids(sources=["BBC News (UK)"]), ["bbc#0"])
        self.assertEqual(len(self.ids(limit=3)), 3)

    def test_site_from_feed(self):
        rss = parse_feed(b'<rss xmlns:atom="http://www.w3.org/2005/Atom"><channel><title>Tico</title>'
                              b'<atom:link rel="self" href="https://ticotimes.net/feed"/><link>https://ticotimes.net</link>'
                              b"<item><title>Hola</title><link>https://ticotimes.net/a</link></item></channel></rss>")
        atom = parse_feed(b'<feed xmlns="http://www.w3.org/2005/Atom"><title>Blog</title>'
                               b'<link rel="self" href="https://blog.example/feed.atom"/><link href="https://blog.example/"/>'
                               b'<entry><title>Hi</title><id>x</id></entry></feed>')
        relative = parse_feed(b"<rss><channel><title>R</title><link>/</link><item><title>T</title></item></channel></rss>")
        self.assertEqual([d.site for d in rss + atom + relative], ["https://ticotimes.net", "https://blog.example/", ""])
        for docs in (rss, atom, relative):
            record_sites(self.conn, docs)
        self.assertEqual(source_sites(self.conn), {"Tico": "https://ticotimes.net", "Blog": "https://blog.example/"})

    def test_aggregator_publisher_suffix_stripped(self):
        link = "https://news.google.com/rss/articles/CBMi1?oc=5"
        docs = parse_feed(
            b"<rss><channel><title>G</title>"
            b"<item><title>Radars normal - Reuters</title><link>" + link.encode() + b"</link>"
            b"<description>&lt;a href=\"" + link.encode() + b"\"&gt;Radars normal&lt;/a&gt;&amp;nbsp;&amp;nbsp;"
            b"&lt;font color=\"#6f6f6f\"&gt;Reuters&lt;/font&gt;</description>"
            b'<source url="https://www.reuters.com">Reuters</source></item>'
            b"<item><title>Rates rise - Reuters</title><description>Banks react.</description>"
            b"<source>Reuters</source></item>"
            b"<item><title>Q&amp;A - Reuters</title></item>"
            b"</channel></rss>")
        self.assertEqual([(d.title, d.body, d.canonical_url) for d in docs],
                         [("Radars normal", "", link), ("Rates rise", "Banks react.", ""), ("Q&A - Reuters", "", "")])

    def test_substring_source_default(self):
        self.assertEqual(sorted(self.ids(source="BBC")), ["a", "b", "c", "d"])

    def test_list_sources(self):
        keyed = doc("e", "The Guardian", "")
        keyed.source_type = "guardian"
        store_documents(self.conn, [keyed])
        self.assertEqual(
            list_sources(self.conn),
            [("BBC News", 3), ("Not BBC News", 1), ("The Guardian", 1)],
        )

    def test_source_counts_follow_stories(self):
        mine = doc("zbigniew a", "Mine", "")
        mine.owner = "zbigniew"
        store_documents(self.conn, [mine, doc("e", "BBC News", "")])
        self.assertEqual(dict(list_sources(self.conn, "zbigniew")), {"BBC News": 4, "Not BBC News": 1, "Mine": 1})
        self.conn.execute("DELETE FROM pnit_documents WHERE source = 'BBC News'")
        refresh_source_counts(self.conn)
        self.assertEqual(list_sources(self.conn, "ann"), [("Not BBC News", 1)])
        self.assertEqual(list_sources(self.conn), [("Mine", 1), ("Not BBC News", 1)])

    def test_labels_only_of_stories_the_viewer_may_see(self):
        mine = doc("zbigniew a", "Mine", "")
        mine.owner = "zbigniew"
        store_documents(self.conn, [mine])
        self.conn.execute("INSERT INTO pnit_story_labels (story, label, origin) VALUES ('zbigniew a', 'secret', 'enrich'),"
                          " ('a', 'sport', 'enrich'), ('gone', 'orphan', 'enrich')")
        self.assertEqual([l for l in list_labels(self.conn, "zbigniew") if l in ("secret", "sport", "orphan")], ["secret", "sport"])
        self.assertEqual([l for l in list_labels(self.conn, "ann") if l in ("secret", "sport", "orphan")], ["sport"])

    def test_all_sources_include_configured_ones_without_stories(self):
        feeds = [
            Feed("https://bbc.example/rss", "", "", ()),  # fetched: its stories say BBC News
            Feed("https://broken.example/rss", "Broken", "fr", ("x",), "BE"),
            Feed("https://new.example/rss", "", "", ()),
        ]
        record_feed_source(self.conn, "https://bbc.example/rss", "BBC News")
        record_feed_error(self.conn, "https://bbc.example/rss", "HTTP Error 500")
        record_feed_error(self.conn, "https://broken.example/rss", "HTTP Error 403")
        self.conn.execute("INSERT INTO pnit_user_connectors (connector, username) VALUES ('Keyed', 'zbigniew')")
        self.conn.commit()
        with unittest.mock.patch.object(pnitlib.fetching, "read_feeds_file", lambda: feeds), \
                unittest.mock.patch.dict(API_CONNECTORS, {"Keyed": ("PNIT_TEST_UNSET_KEY", lambda key: [])}, clear=True):
            sources = all_sources(self.conn, "zbigniew")
            self.assertNotIn("Keyed", [s["source"] for s in all_sources(self.conn, "ann")])  # only in zbigniew's Personal Sources
            with unittest.mock.patch.dict(API_CONNECTOR_COUNTRIES, {"Keyed": "US"}):
                self.assertEqual({s["source"]: s["country"] for s in all_sources(self.conn, "zbigniew")}["Keyed"], "US")
        self.assertEqual(
            [(s["source"], s["count"], s["language"], s["labels"], s["error"], s["country"]) for s in sources],
            [
                ("BBC News", 3, "", [], "HTTP Error 500", ""),
                ("Broken", 0, "fr", ["x"], "HTTP Error 403", "BE"),
                ("https://new.example/rss", 0, "", [], "", ""),
                ("Keyed", 0, "en", [], "", ""),
                ("Not BBC News", 1, "", [], "", ""),
            ],
        )

    def test_feed_status_clears_error_on_success(self):
        record_feed_error(self.conn, "f", "boom")
        record_feed_source(self.conn, "f", "F")
        self.assertEqual(feed_status(self.conn), {"f": ("F", "")})
        record_feed_error(self.conn, "f", "again")
        self.assertEqual(feed_status(self.conn), {"f": ("F", "again")})


if __name__ == "__main__":
    unittest.main()


def row(source_type, raw, body="", url="https://site.example/a/story"):
    return {"source_type": source_type, "raw_payload": raw, "body": body, "canonical_url": url}


class DataStatsTest(unittest.TestCase):
    def test_dates_months_and_sizes(self):
        conn = connect(":memory:")
        self.addCleanup(conn.close)
        docs = [doc("a", "S", "2026-01-05T00:00:00+00:00"), doc("b", "S", "2026-03-01T00:00:00+00:00"),
                doc("c", "S", "2026-03-09T00:00:00+00:00"), doc("d", "S", ""),
                doc("e", "S", "1970-01-01T08:00:00+08:00"), doc("f", "S", "1969-12-31T16:00:00+00:00")]
        docs[0].body = "abcd"
        store_documents(conn, docs)
        conn.execute("UPDATE pnit_documents SET raw_payload = '123456' WHERE id = ?", (docs[0].id,))  # as stored before 031
        s = data_stats(conn)
        self.assertEqual((s["stories"], s["oldest"], s["newest"], s["undated"]),
                         (6, "2026-01-05T00:00:00+00:00", "2026-03-09T00:00:00+00:00", 1))
        self.assertEqual([(m["month"], m["stories"]) for m in s["months"]],
                         [("2026-03", 2), ("2026-01", 1), ("1970-01", 1), ("1969-12", 1), ("", 1)])
        self.assertEqual((s["months"][1]["body"], s["months"][1]["raw_payload"]), (4, 6))
        tables = {t["table"]: t for t in s["tables"]}
        self.assertEqual(tables["pnit_documents"]["rows"], 6)
        self.assertGreater(tables["pnit_documents"]["bytes"], 10)
        columns = tables["pnit_documents"]["columns"]
        self.assertEqual(columns, {"raw_payload": 6, "body": 4})
        self.assertEqual(tables["pnit_user_likes"], {"table": "pnit_user_likes", "rows": 0, "bytes": 0, "columns": {}})
        self.assertIn("pnit_migrations", tables)
        self.assertGreater(s["database_bytes"], 0)



class SourceAboutTest(unittest.TestCase):
    def test_a_feeds_description_is_kept_and_shortened(self):
        rss = ('<rss><channel><title>Daily</title><description>News &amp; views. <b>Every</b> day.</description>'
               '<item><title>t</title><link>https://x.example/1</link></item></channel></rss>')
        docs = _parse_rss(ET.fromstring(rss))
        self.assertEqual(docs[0].about, "News & views. Every day.")
        self.assertEqual(short_about(docs[0].about), "News & views.")
        self.assertEqual(short_about("x" * 150, 10), "xxxxxxxxx…")
        self.assertEqual(tidy_about("BBC News አማርኛ", "BBC News አማርኛ - BBC News አማርኛ"), "")
        self.assertEqual(tidy_about("BBC News Yorùbá", "BBC News Yorùbá - Àbáwọlé - BBC News Yorùbá"), "Àbáwọlé")
        self.assertEqual(tidy_about("BBC News (UK)", "BBC News - UK"), "BBC News - UK")

    def test_several_entities_any_of_them(self):
        conn = connect(":memory:")
        store_documents(conn, [doc("both", "S", "2026-01-03T00:00:00+00:00"), doc("one", "S", "2026-01-02T00:00:00+00:00")])
        ids = {r["title"]: r["id"] for r in query_documents(conn)}
        conn.executemany("INSERT INTO pnit_entities (entity, label, kind) VALUES (?, ?, ?)", [("Q1", "Zed", "PER"), ("Q2", "Yan", "PER")])
        conn.executemany("INSERT INTO pnit_story_entities (story, entity) VALUES (?, ?)", [(ids["both"], "Q2"), (ids["one"], "Q1")])
        self.assertEqual([r["title"] for r in query_documents(conn, entity="Q1")], ["one"])
        self.assertEqual([r["title"] for r in query_documents(conn, entity=["Q1", "Q2"])], ["both", "one"])
        store_documents(conn, [doc("Zed in the title", "S", "2026-01-04T00:00:00+00:00")])  # named, not linked
        self.assertEqual([r["title"] for r in query_documents(conn, entity="Q1")], ["one"])  # by the id only

    def test_entity_relationships(self):
        conn = connect(":memory:")
        conn.executemany("INSERT INTO pnit_entities (entity, label, kind) VALUES (?, ?, ?)",
                         [("Q1", "Ann", "PER"), ("Q2", "Bo", "PER"), ("Q3", "Paris", "LOC")])
        conn.executemany("INSERT INTO pnit_story_entities (story, entity) VALUES (?, ?)",
                         [("s1", "Q1"), ("s1", "Q2"), ("s2", "Q1"), ("s2", "Q2"), ("s2", "Q3"), ("s3", "Q3"), ("x", "Q3")])
        got = entity_relationships(conn, ["s1", "s2", "s3"], 10)
        self.assertEqual([(n["label"], n["stories"]) for n in got["nodes"]], [("Ann", 2), ("Bo", 2), ("Paris", 2)])
        links = {(got["nodes"][l["source"]]["label"], got["nodes"][l["target"]]["label"]): l["stories"] for l in got["links"]}
        self.assertEqual(links, {("Ann", "Bo"): 2, ("Ann", "Paris"): 1, ("Bo", "Paris"): 1})
        two = entity_relationships(conn, ["s1", "s2", "s3"], 2)
        self.assertEqual((len(two["nodes"]), two["matched"]), (2, 3))
        self.assertEqual(len(entity_relationships(conn, ["s1", "s2", "s3"], 0)["nodes"]), 3)  # 0: all
        self.assertEqual([n["label"] for n in entity_relationships(conn, ["s1", "s2", "s3"], 10, kinds={"LOC"})["nodes"]], ["Paris"])
        self.assertEqual(entity_relationships(conn, [], 10), {"nodes": [], "links": [], "stories": 0, "matched": 0})

    def test_entity_counts_within_given_stories(self):
        conn = connect(":memory:")
        conn.executemany("INSERT INTO pnit_story_entities (story, entity) VALUES (?, ?)",
                         [("s1", "Q1"), ("s2", "Q1"), ("s2", "Q2"), ("s3", "Q2")])
        self.assertEqual(entity_story_counts(conn, stories=["s1", "s2"]), {"Q1": 2, "Q2": 1})
        self.assertEqual(entity_story_counts(conn, stories=[]), {})

    def test_the_dates_a_source_spans(self):
        conn = connect(":memory:")
        store_documents(conn, [doc("a", "S", "2026-01-02T00:00:00+00:00"), doc("b", "S", "2026-03-01T00:00:00+00:00"),
                                    doc("c", "T", "2025-01-01T00:00:00+00:00")])
        self.assertEqual(source_dates(conn, "S"), {"first": "2026-01-02T00:00:00+00:00", "last": "2026-03-01T00:00:00+00:00"})
        self.assertEqual(source_dates(conn, "none"), {"first": "", "last": ""})

class ImageUrlTest(unittest.TestCase):
    def test_media_rss_thumbnail(self):
        raw = '<item xmlns:media="http://search.yahoo.com/mrss/"><title>t</title><media:thumbnail url="https://i.example/t.jpg"/></item>'
        self.assertEqual(image_url(row("rss", raw)), "https://i.example/t.jpg")

    def test_media_content_video_skipped_for_image_enclosure(self):
        raw = ('<item xmlns:media="http://search.yahoo.com/mrss/">'
               '<media:content url="https://v.example/v.mp4" medium="video"/>'
               '<enclosure url="https://i.example/e.png" type="image/png"/></item>')
        self.assertEqual(image_url(row("rss", raw)), "https://i.example/e.png")

    def test_audio_enclosure_ignored(self):
        raw = '<item><enclosure url="https://a.example/x.mp3" type="audio/mpeg"/></item>'
        self.assertEqual(image_url(row("rss", raw)), "")

    def test_atom_enclosure_link(self):
        raw = ('<entry xmlns="http://www.w3.org/2005/Atom">'
               '<link rel="alternate" href="https://site.example/a"/>'
               '<link rel="enclosure" type="image/jpeg" href="https://i.example/a.jpg"/></entry>')
        self.assertEqual(image_url(row("rss", raw)), "https://i.example/a.jpg")

    def test_body_img_skips_junk_and_resolves_relative(self):
        body = ('<img src="https://s.w.org/images/core/emoji/x.png" class="emoji">'
                '<img src="/px.gif" width="1" height="1">'
                '<img src="/files/fig.png?a=1&amp;b=2">')
        self.assertEqual(image_url(row("rss", "<item/>", body)), "https://site.example/files/fig.png?a=1&b=2")

    def test_guardian_thumbnail(self):
        raw = '{"fields": {"thumbnail": "https://i.guim.co.uk/x.jpg"}}'
        self.assertEqual(image_url(row("guardian", raw)), "https://i.guim.co.uk/x.jpg")

    def test_nyt_top_stories_picks_smallest_tile_size(self):
        raw = ('{"multimedia": [{"type": "image", "url": "big", "width": 2048},'
               ' {"type": "image", "url": "mid", "width": 600}, {"type": "image", "url": "tiny", "width": 150}]}')
        self.assertEqual(image_url(row("nyt", raw)), "mid")

    def test_nyt_search_default(self):
        raw = '{"multimedia": {"default": {"url": "https://static01.nyt.com/d.jpg"}}}'
        self.assertEqual(image_url(row("nyt-search", raw)), "https://static01.nyt.com/d.jpg")

    def test_apify_image(self):
        self.assertEqual(image_url(row("apify", '{"image": "https://apnews.com/i.jpg"}')), "https://apnews.com/i.jpg")

    def test_bad_payload(self):
        self.assertEqual(image_url(row("nyt", "not json")), "")

    def test_image_stored_at_fetch_and_payload_not(self):
        conn = connect(":memory:")
        self.addCleanup(conn.close)
        d = doc("a", "S", "")
        d.source_type, d.raw_payload = "apify", '{"image": "https://apnews.com/i.jpg"}'
        store_documents(conn, [d])
        r = conn.execute("SELECT image, raw_payload FROM pnit_documents").fetchone()
        self.assertEqual((r["image"], r["raw_payload"]), ("https://apnews.com/i.jpg", ""))

    def test_fill_images_from_stored_payloads(self):
        conn = connect(":memory:")
        self.addCleanup(conn.close)
        store_documents(conn, [doc("a", "S", ""), doc("b", "S", "")])
        conn.execute("UPDATE pnit_documents SET source_type = 'apify', raw_payload = ?", ('{"image": "https://x.example/i.jpg"}',))
        with unittest.mock.patch.object(pnitlib.migrations, "IMAGE_BATCH", 1):
            self.assertEqual(fill_images(conn), 2)
        self.assertEqual([r["image"] for r in conn.execute("SELECT image FROM pnit_documents")], ["https://x.example/i.jpg"] * 2)
        self.assertEqual(image_url(row("rss", "<broken")), "")


class ApifyNewsTest(unittest.TestCase):
    def fetch(self, items, env, name="AP News"):
        resp = unittest.mock.MagicMock()
        resp.__enter__.return_value.read.return_value = json.dumps(items).encode()
        with unittest.mock.patch.object(urllib.request, "urlopen", return_value=resp) as urlopen, \
                unittest.mock.patch.dict(os.environ, env):
            docs = API_CONNECTORS[name][1]("tok")
        return docs, urlopen.call_args[0][0]

    def test_items_become_documents(self):
        items = [
            {"url": "https://apnews.com/article/a", "title": "A", "description": "About A", "author": "Ann",
             "published": "2025-03-18T18:35:20", "tags": ["Business"], "image": "https://apnews.com/a.jpg"},
            {"url": "", "title": "No link"},
        ]
        docs, req = self.fetch(items, {"APIFY_NEWS_QUERY": ""})
        self.assertEqual([(d.id, d.source, d.title, d.body, d.author, d.published_at, d.tags, d.language, d.site)
                          for d in docs],
                         [("https://apnews.com/article/a", "AP News", "A", "About A", "Ann", "2025-03-18T18:35:20",
                           ["Business"], "en", "https://apnews.com")])
        self.assertEqual(req.get_header("Authorization"), "Bearer tok")
        self.assertNotIn("tok", req.full_url)
        body = json.loads(req.data)
        self.assertEqual((body["site"], body["query"], body["sort"], body["maxItems"]), ("apnews.com", "news", "date", 50))

    def test_query_from_env(self):
        _docs, req = self.fetch([], {"APIFY_NEWS_QUERY": "world"})
        self.assertEqual(json.loads(req.data)["query"], "world")

    def test_wired_takes_no_search_term(self):
        _docs, req = self.fetch([], {"APIFY_NEWS_QUERY": "world"}, "Wired")
        self.assertEqual((json.loads(req.data)["site"], json.loads(req.data)["query"]), ("wired.com", ""))

    def test_sites_share_the_token(self):
        names = ("Reuters", "AP News", "Wired", "The Times of India")
        self.assertEqual({API_CONNECTORS[n][0] for n in names}, {"APIFY_API_TOKEN"})


class BuildGraphTest(unittest.TestCase):
    def test_similar_stories_cluster_and_loners_drop_out(self):
        conn = connect(":memory:")
        self.addCleanup(conn.close)
        titles = [
            "Nvidia ousts Jensen Huang as chief executive",
            "Jensen Huang ouster shakes Nvidia investors",
            "Nvidia board explains Jensen Huang exit",
            "Gaza hospital strike kills patients",
            "Strike on Gaza hospital condemned",
            "Gaza hospital strike investigation demanded",
            "Recipe for sourdough bread",
        ]
        docs = [doc(f"d{i}", "S", f"2026-01-0{i + 1}T00:00:00+00:00") for i in range(len(titles))]
        for d, t in zip(docs, titles):
            d.title = t
        store_documents(conn, docs)
        g = build_graph(query_documents(conn, limit=50))

        self.assertEqual(g["unlinked"], 1)
        by_title = {n["title"]: n["cluster"] for n in g["nodes"]}
        self.assertNotIn("Recipe for sourdough bread", by_title)
        self.assertEqual(sorted(n["id"] for n in g["nodes"]), [d.id for d in docs[:6]])
        self.assertEqual(len({by_title[t] for t in titles[:3]}), 1)
        self.assertEqual(len({by_title[t] for t in titles[3:6]}), 1)
        self.assertNotEqual(by_title[titles[0]], by_title[titles[3]])
        labels = {c["id"]: c["label"] for c in g["clusters"]}
        self.assertIn("gaza", labels[by_title[titles[3]]])
        for link in g["links"]:
            self.assertLess(link["source"], len(g["nodes"]))
            self.assertLess(link["target"], len(g["nodes"]))



class PasswordTest(unittest.TestCase):
    def test_hash_round_trip(self):
        stored = hash_password("correct horse")
        self.assertTrue(check_password("correct horse", stored))
        self.assertFalse(check_password("wrong horse", stored))
        self.assertNotEqual(stored, hash_password("correct horse"))  # salted

    def test_malformed_hash_rejected(self):
        for stored in ["", "scrypt$", "md5$aa$bb"]:
            self.assertFalse(check_password("x", stored), stored)

    def test_normalize_email(self):
        self.assertEqual(normalize_email("  Me@Example.COM "), "me@example.com")
        for bad in ["", "me", "me@host", "a b@c.d", "me@x.com\nBcc: y@z.com"]:
            self.assertEqual(normalize_email(bad), "", bad)

    def test_normalize_username(self):
        self.assertEqual(normalize_username("  Zbigniew "), "zbigniew")
        self.assertEqual(normalize_username("Me@Example.COM"), "me@example.com")
        self.assertEqual(normalize_username("   "), "")
        self.assertEqual(normalize_username("x" * 255), "")


class AccountTest(unittest.TestCase):
    def setUp(self):
        self.conn = connect(":memory:")
        self.addCleanup(self.conn.close)

    def test_register_verify_login(self):
        token = issue_link_token(self.conn, "me@x.com")
        self.assertEqual(token_email(self.conn, token), "me@x.com")
        self.assertFalse(authenticate(self.conn, "me@x.com", "password1"))
        self.assertEqual(set_password(self.conn, token, "password1"), "me@x.com")
        self.assertTrue(authenticate(self.conn, "me@x.com", "password1"))
        self.assertFalse(authenticate(self.conn, "me@x.com", "password2"))
        self.assertEqual(set_password(self.conn, token, "password2"), "")  # single use

    def test_cooldown_between_links(self):
        self.assertIsNotNone(issue_link_token(self.conn, "me@x.com"))
        self.assertIsNone(issue_link_token(self.conn, "me@x.com"))
        self.assertIsNotNone(issue_link_token(self.conn, "you@x.com"))

    def test_expired_link_and_session_rejected(self):
        token = issue_link_token(self.conn, "me@x.com")
        session = create_session(self.conn, "me@x.com")
        later = time.time() + SESSION_TTL + 1
        with unittest.mock.patch.object(time, "time", return_value=later):
            self.assertEqual(token_email(self.conn, token), "")
            self.assertEqual(session_email(self.conn, session), "")

    def test_reset_ends_existing_sessions(self):
        set_password(self.conn, issue_link_token(self.conn, "me@x.com"), "password1")
        session = create_session(self.conn, "me@x.com")
        self.assertEqual(session_email(self.conn, session), "me@x.com")
        self.conn.execute("DELETE FROM pnit_tokens")  # skip the cooldown
        set_password(self.conn, issue_link_token(self.conn, "me@x.com"), "password2")
        self.assertEqual(session_email(self.conn, session), "")


class UserConnectorsTest(unittest.TestCase):
    def test_api_sources_in_my_feeds_once_each(self):
        conn = connect(":memory:")
        self.addCleanup(conn.close)
        for name in ("The Guardian", "The New York Times (top stories)", "The New York Times (search)", "Wired"):
            conn.execute("INSERT INTO pnit_user_connectors (connector, username) VALUES (?, 'zbigniew')", (name,))
        conn.execute("INSERT INTO pnit_user_connectors (connector, username) VALUES ('Reuters', 'ann')")
        conn.commit()
        env = {"GUARDIAN_API_KEY": "", "NYT_API_KEY": "k", "APIFY_API_TOKEN": "t"}
        with unittest.mock.patch.dict(os.environ, env):
            set_feed_disabled(conn, "Wired", True)
            # Guardian and the New York Times are everyone's, so a leftover Personal Sources row does not list them.
            self.assertEqual([(s["source"], s["key_set"], s["active"]) for s in user_connector_sources(conn, "zbigniew")],
                             [("Wired", True, False)])
            self.assertEqual([s["source"] for s in user_connector_sources(conn, "ann")], ["Reuters"])

    def test_migration_makes_api_sources_the_owners(self):
        conn = connect(":memory:")
        self.addCleanup(conn.close)
        guardian, feed = doc("g", "The Guardian", ""), doc("r", "The Guardian", "")
        guardian.source_type = "guardian"  # an RSS feed with the same name stays public
        store_documents(conn, [guardian, feed])
        record_labels(conn, [guardian], ("default",))
        _make_api_sources_personal(conn)  # no such user here: nothing happens
        self.assertEqual(connector_owners(conn), {})
        save_password(conn, API_SOURCES_OWNER, "pass")
        _make_api_sources_personal(conn)
        self.assertEqual(set(connector_owners(conn)), set(API_CONNECTORS))
        owners = {r["id"]: r["owner"] for r in conn.execute("SELECT id, owner FROM pnit_documents")}
        self.assertEqual(owners, {"g": API_SOURCES_OWNER, "r": ""})
        self.assertEqual(source_labels(conn), {})

    def test_guardian_and_nyt_are_everyones(self):
        conn = connect(":memory:")
        self.addCleanup(conn.close)
        save_password(conn, API_SOURCES_OWNER, "pass")
        _make_api_sources_personal(conn)
        guardian, nyt, wired, rss = (doc(i, source, "") for i, source in (
            ("g", "The Guardian"), ("n", "The New York Times"), ("w", "Wired"), ("r", "The Guardian")))
        guardian.source_type, nyt.source_type, wired.source_type = "guardian", "nyt", "apify"
        for story in (guardian, nyt, wired):
            story.owner = API_SOURCES_OWNER
        store_documents(conn, [guardian, nyt, wired, rss])
        _public_news_connectors(conn)
        owners = connector_owners(conn)
        for name in PUBLIC_CONNECTORS:
            self.assertNotIn(name, owners)
        self.assertEqual(owners["Wired"], API_SOURCES_OWNER)
        self.assertEqual({r["id"]: r["owner"] for r in conn.execute("SELECT id, owner FROM pnit_documents")},
                         {"g": "", "n": "", "w": API_SOURCES_OWNER, "r": ""})
        sources = [s["source"] for s in all_sources(conn, "ann")]
        self.assertIn("The Guardian", sources)
        self.assertEqual(sources.count("The New York Times"), 1)
        self.assertNotIn("Wired", sources)

    def test_public_connector_is_fetched_for_everyone(self):
        conn = connect(":memory:")
        self.addCleanup(conn.close)
        story = doc("g", "The Guardian", "")

        def fetch(_key):
            return [story]
        with unittest.mock.patch.dict(API_CONNECTORS, {"The Guardian": ("GUARDIAN_API_KEY", fetch)}, clear=True), \
                unittest.mock.patch.dict(os.environ, {"GUARDIAN_API_KEY": "k"}), \
                unittest.mock.patch.object(pnitlib.fetching, "read_feeds_file", list), \
                unittest.mock.patch("sys.stdout"), unittest.mock.patch("sys.stderr"):
            fetch_all(conn, "someone")
        self.assertEqual(conn.execute("SELECT owner FROM pnit_documents WHERE id = 'g'").fetchone()["owner"], "")


class UIServerTest(unittest.TestCase):
    def test_client_leaving_early_is_not_an_error(self):
        server = UIServer(("127.0.0.1", 0), UIHandler)
        self.addCleanup(server.server_close)
        for error, reported in [(BrokenPipeError(32, "Broken pipe"), False), (ConnectionResetError(), False), (ValueError("x"), True)]:
            err = io.StringIO()
            with unittest.mock.patch("sys.stderr", err):
                try:
                    raise error
                except (OSError, ValueError):
                    server.handle_error(None, ("127.0.0.1", 1))
            self.assertEqual("Traceback" in err.getvalue(), reported, error)


def guest_token(secret, exp=None, nonce=None, claims=None):
    """A guest token as the linking site makes one (default: expiring in a minute, a fresh nonce)."""
    b64 = lambda b: base64.urlsafe_b64encode(b).rstrip(b"=").decode()
    if claims is None:
        claims = {"exp": int(time.time()) + 60 if exp is None else exp, "nonce": nonce or b64(os.urandom(16))}
    payload = b64(json.dumps(claims, separators=(",", ":")).encode())
    return f"{payload}.{b64(hmac.new(secret.encode(), payload.encode(), hashlib.sha256).digest())}"


class GuestTokenTest(unittest.TestCase):
    """The guest token check, on the linking site's known-good token."""

    TOKEN = ("eyJleHAiOjE3NjcyMjU2MDAsIm5vbmNlIjoiQUFBQUFBQUFBQUFBQUFBQUFBQUFBQSJ9"
             ".ILk6ePKVRHKiAs_XP_8vnyePDyGcDSfNnjRfIFK8CU0")
    EXP, NONCE = 1767225600, "AAAAAAAAAAAAAAAAAAAAAA"

    def test_accepted_before_exp(self):
        self.assertEqual(guest_token_claims("test-secret", self.TOKEN, 1767225500), (self.NONCE, self.EXP))
        self.assertEqual(guest_token_claims("test-secret", self.TOKEN, self.EXP + GUEST_TOKEN_SKEW), (self.NONCE, self.EXP))
        self.assertEqual(guest_token(  # this test's token maker agrees with the linking site's
            "test-secret", self.EXP, self.NONCE), self.TOKEN)

    def test_expired(self):
        self.assertIsNone(guest_token_claims("test-secret", self.TOKEN, self.EXP + GUEST_TOKEN_SKEW + 1))

    def test_any_character_changed(self):
        for i, c in enumerate(self.TOKEN):
            changed = self.TOKEN[:i] + ("B" if c == "A" else "A") + self.TOKEN[i + 1:]
            self.assertIsNone(guest_token_claims("test-secret", changed, 1767225500), f"character {i} changed")

    def test_other_secret(self):
        self.assertIsNone(guest_token_claims("other-secret", self.TOKEN, 1767225500))
        self.assertIsNone(guest_token_claims("", self.TOKEN, 1767225500))  # guest access off

    def test_malformed(self):
        for token in ["", ".", "abc", self.TOKEN.replace(".", ""), self.TOKEN + ".x",
                      guest_token("test-secret", claims=[1]), guest_token("test-secret", claims={"exp": self.EXP}),
                      guest_token("test-secret", claims={"exp": str(self.EXP), "nonce": "n"}),
                      guest_token("test-secret", claims={"exp": True, "nonce": "n"}),
                      guest_token("test-secret", claims={"exp": self.EXP, "nonce": ""})]:
            self.assertIsNone(guest_token_claims("test-secret", token, 1767225500), token)
        bad_json = base64.urlsafe_b64encode(b"{nope").rstrip(b"=").decode()
        sig = base64.urlsafe_b64encode(hmac.new(b"test-secret", bad_json.encode(), hashlib.sha256).digest()).rstrip(b"=").decode()
        self.assertIsNone(guest_token_claims("test-secret", f"{bad_json}.{sig}", 1767225500))

    def test_once(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        with unittest.mock.patch.dict(os.environ, {"PNIT_APP_DATABASE_URL": "", "PNIT_FETCH_DATABASE_URL": ""}):
            conn = connect(os.path.join(tmp.name, "t.db"))
        self.addCleanup(conn.close)
        self.assertTrue(use_guest_token(conn, self.NONCE, self.EXP, 1767225500))
        self.assertFalse(use_guest_token(conn, self.NONCE, self.EXP, 1767225500))


class ServeTest(unittest.TestCase):
    """Whole sign-up flow over HTTP, with email capture instead of SMTP."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = tmp.name
        for patch in [
            unittest.mock.patch.object(pnitlib.migrations, "DB_PATH", os.path.join(tmp.name, "t.db")),
            unittest.mock.patch.dict(os.environ, {"PNIT_APP_DATABASE_URL": "", "PNIT_FETCH_DATABASE_URL": "", CHECK_API_ENV: "1"}),
            unittest.mock.patch.object(pnitlib.web, "send_link_email", lambda to, link: self.sent.append((to, link))),
            # Fetches get no sources unless a test gives them some: no network.
            unittest.mock.patch.object(pnitlib.fetching, "read_feeds_file", list),
            unittest.mock.patch.dict(API_CONNECTORS, clear=True),
            # No public moods, and no starter mood for new users (both would filter what the tests store).
            unittest.mock.patch.object(pnitlib.moods, "RULES_PATH", os.path.join(tmp.name, "rules.txt")),
            unittest.mock.patch.object(pnitlib.moods, "STARTER_LANGUAGES", ()),
        ]:
            patch.start()
            self.addCleanup(patch.stop)
        self.sent = []
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), UIHandler)
        self.server.base_url = f"http://127.0.0.1:{self.server.server_port}"
        self.server.registration = True
        self.server.guest_key = ""
        self.server.guest_return_url = ""
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    def one_feed(self):
        """One feed (with no stories), so that fetches have something to do and a cooldown to keep."""
        for patch in [unittest.mock.patch.object(pnitlib.fetching, "read_feeds_file", lambda: [Feed("https://one.example/rss", "One", "", ())]),
                      unittest.mock.patch.object(pnitlib.fetching, "fetch_url", lambda url: b"<rss><channel><title>One</title></channel></rss>")]:
            patch.start()
            self.addCleanup(patch.stop)

    @staticmethod
    def fetch_args(production=None):
        return argparse.Namespace(production=production)

    def request(self, method, path, form=None, cookie="", headers=None, raw=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.server.server_port)
        hdrs = dict(headers or {})
        if cookie:
            hdrs["Cookie"] = f"{SESSION_COOKIE}={cookie}"
        body = None
        if form is not None or raw is not None:
            body = raw if raw is not None else urllib.parse.urlencode(form, doseq=True)
            hdrs["Content-Type"] = "application/x-www-form-urlencoded"
        conn.request(method, path, body=body, headers=hdrs)
        resp = conn.getresponse()
        resp.body = resp.read()
        conn.close()
        return resp

    @staticmethod
    def translate_on(conn, user):
        """The Optional Feature translate on for user (anyone may have it: not an admin's or beta)."""
        conn.execute("INSERT INTO pnit_user_features (username, feature) VALUES (?, 'translate')", (user,))
        conn.commit()

    def session_from(self, resp):
        return resp.getheader("Set-Cookie").split(";")[0].split("=", 1)[1]

    def test_signup_flow(self):
        self.assertEqual(self.request("GET", "/").getheader("Location"), "/login")
        self.assertEqual(self.request("GET", "/api/stories").status, 401)
        self.assertEqual(self.request("GET", "/ui/favicon.png").getheader("Content-Type"), "image/png")
        self.assertEqual(self.request("GET", "/ui/apple-touch-icon.png").getheader("Content-Type"), "image/png")

        self.assertEqual(self.request("POST", "/register", {"email": "Me@X.com"}).status, 200)
        (to, link), = self.sent
        self.assertEqual(to, "me@x.com")
        verify = urllib.parse.urlparse(link)
        token = urllib.parse.parse_qs(verify.query)["token"][0]
        self.assertEqual(self.request("GET", f"{verify.path}?{verify.query}").status, 200)

        mismatch = {"token": token, "password": "password1", "password2": "password2"}
        self.assertEqual(self.request("POST", "/verify", mismatch).status, 400)
        resp = self.request("POST", "/verify", {"token": token, "password": "password1", "password2": "password1"})
        self.assertEqual(resp.status, 303)
        self.assertIn("HttpOnly", resp.getheader("Set-Cookie"))
        session = self.session_from(resp)
        self.assertEqual(self.request("GET", "/", cookie=session).status, 200)
        self.assertEqual(self.request("GET", "/api/stories", cookie=session).status, 200)

        self.request("POST", "/logout", {}, cookie=session)
        self.assertEqual(self.request("GET", "/", cookie=session).status, 303)

        self.assertEqual(self.request("POST", "/login", {"email": "me@x.com", "password": "nope"}).status, 401)
        resp = self.request("POST", "/login", {"email": "me@x.com", "password": "password1"})
        self.assertEqual(self.request("GET", "/", cookie=self.session_from(resp)).status, 200)

    def test_registration_off(self):
        self.server.registration = False
        self.assertEqual(self.request("GET", "/register").status, 404)
        self.assertEqual(self.request("POST", "/register", {"email": "me@x.com"}).status, 404)
        self.assertEqual(self.request("GET", "/verify?token=x").status, 404)
        self.assertEqual(self.sent, [])

    def test_login_with_plain_username(self):
        conn = connect()
        self.addCleanup(conn.close)
        save_password(conn, "zbigniew", "pass")
        self.assertNotIn(b'type="email"', login_page())
        resp = self.request("POST", "/login", {"email": " Zbigniew ", "password": "pass"})
        self.assertEqual(resp.status, 303)
        self.assertEqual(self.request("GET", "/", cookie=self.session_from(resp)).status, 200)

    def test_guest_login(self):
        """A signed guest link: taken once, asks a name, signs in to a guest account of their own; names listed for admins."""
        def land(token):
            resp = self.request("GET", "/login/guest?" + urllib.parse.urlencode({"t": token}))
            ticket = re.search(rb'name="ticket" value="([^"]+)"', resp.body)
            return resp.status, ticket and ticket.group(1).decode()

        self.assertNotIn(b"/login/guest", self.request("GET", "/login").body)  # not offered on the sign-in page
        self.assertEqual(land(guest_token("s3cret"))[0], 403)  # off without a secret configured
        self.server.guest_key = "s3cret"
        self.server.guest_return_url = "https://portal.example/#work"
        refused = self.request("GET", "/login/guest?t=" + guest_token("wrong"))
        self.assertEqual(refused.status, 403)
        self.assertIn(b'href="https://portal.example/#work"', refused.body)
        token = guest_token("s3cret")
        status, ticket = land(token)
        self.assertEqual(status, 200)
        self.assertEqual(land(token), (403, None))  # a token works once
        self.assertEqual(self.request("POST", "/login/guest", {"ticket": ticket, "name": "  "}).status, 400)  # a name is needed; the ticket kept
        resp = self.request("POST", "/login/guest", {"ticket": ticket, "name": " Ann  Smith "})
        self.assertIn("Max-Age=86400", resp.getheader("Set-Cookie"))  # a day
        first = self.session_from(resp)
        self.assertIn(b'title="Account">Ann Smith</summary>', self.request("GET", "/", cookie=first).body)  # their name, not the account's
        self.assertEqual(self.request("POST", "/login/guest", {"ticket": ticket, "name": "Ann"}).status, 403)  # a ticket works once
        self.assertEqual(self.request("POST", "/login/guest", {"ticket": "made-up", "name": "Ann"}).status, 403)
        second = self.session_from(self.request("POST", "/login/guest", {"ticket": land(guest_token("s3cret"))[1], "name": "Bob"}))
        self.assertEqual(self.request("GET", "/", cookie=first).status, 200)  # the first session kept
        # Each guest's own: what one sets, the other doesn't have.
        self.request("POST", "/api/preferences", {"action": "features", "feature": "translate"}, cookie=first)
        ann, bob = (json.loads(self.request("GET", "/api/preferences", cookie=s).body) for s in (first, second))
        self.assertIn("translate", ann["features"])
        self.assertNotIn("translate", bob["features"])
        self.assertTrue(ann["guest"])
        self.assertEqual(self.request("POST", "/api/feeds", {"action": "add", "url": "https://x.example/rss"}, cookie=first).status, 403)
        self.assertEqual(self.request("GET", "/api/admin/guest-logins", cookie=first).status, 403)  # admins only
        conn = connect()
        self.addCleanup(conn.close)
        save_password(conn, "zbigniew", "pass")
        conn.execute("UPDATE pnit_users SET admin = 1 WHERE email = ?", ("zbigniew",)); conn.commit()
        admin = self.session_from(self.request("POST", "/login", {"email": "zbigniew", "password": "pass"}))
        logins = json.loads(self.request("GET", "/api/admin/guest-logins", cookie=admin).body)
        self.assertEqual(sorted(g["name"] for g in logins), ["Ann Smith", "Bob"])
        accounts = {g["name"]: g["username"] for g in logins}
        self.assertNotEqual(accounts["Ann Smith"], accounts["Bob"])
        roles = {u["username"]: u["role"] for u in json.loads(self.request("GET", "/api/admin/users", cookie=admin).body)}
        self.assertEqual(roles[accounts["Bob"]], "guest")

        # Signing out deletes a guest's account; after a day, the rest go too.
        self.request("POST", "/logout", {}, cookie=first)
        users = lambda: {r["email"] for r in conn.execute("SELECT email FROM pnit_users").fetchall()}
        self.assertNotIn(accounts["Ann Smith"], users())
        self.assertEqual(conn.execute("SELECT COUNT(*) AS n FROM pnit_user_features WHERE username = ?", (accounts["Ann Smith"],)).fetchone()["n"], 0)
        self.assertEqual(delete_expired_guests(conn, int(time.time())), 0)
        self.assertEqual(delete_expired_guests(conn, int(time.time()) + GUEST_TTL + 1), 1)
        self.assertEqual(users(), {"zbigniew"})
        self.assertEqual(self.request("GET", "/", cookie=second).status, 303)  # signed out

    def test_delete_user(self):
        """Everything of a user's goes, the stories only they see with it; others' rows stay."""
        conn = connect()
        self.addCleanup(conn.close)
        save_password(conn, "ann", "pass")
        save_password(conn, "bob", "pass")
        for user in ("ann", "bob"):
            conn.execute("INSERT INTO pnit_user_feeds (username, url, name) VALUES (?, 'https://f.example/rss', '')", (user,))
            conn.execute("INSERT INTO pnit_documents (id, source, source_type, title, body, fetched_at, owner) VALUES (?, 'F', 'rss', 't', 'b', '2026-12-01', ?)", (f"s-{user}", user))
            conn.execute("INSERT INTO pnit_user_likes (username, story, liked_at) VALUES (?, ?, 0)", (user, f"s-{user}"))
        conn.commit()
        delete_user(conn, "ann")
        conn.commit()
        for table, column in [("pnit_users", "email"), ("pnit_user_feeds", "username"), ("pnit_documents", "owner"), ("pnit_user_likes", "username")]:
            left = {r[column] for r in conn.execute(f"SELECT {column} FROM {table}").fetchall()}
            self.assertEqual(left, {"bob"}, table)
        self.assertEqual(conn.execute("SELECT COUNT(*) AS n FROM pnit_rules WHERE username = 'ann'").fetchone()["n"], 0)

    def test_guest_ticket_expires(self):
        self.server.guest_key = "s3cret"
        resp = self.request("GET", "/login/guest?t=" + guest_token("s3cret"))
        ticket = re.search(rb'name="ticket" value="([^"]+)"', resp.body).group(1).decode()
        later = time.time() + GUEST_TICKET_TTL + 1
        with unittest.mock.patch.object(pnitlib.web.time, "time", lambda: later):
            self.assertEqual(self.request("POST", "/login/guest", {"ticket": ticket, "name": "Ann"}).status, 403)

    def test_fetch_is_requested_not_done_by_the_server(self):
        self.one_feed()
        conn = connect()
        self.addCleanup(conn.close)
        save_password(conn, "zbigniew", "pass")
        conn.execute("UPDATE pnit_users SET admin = 1 WHERE email = ?", ("zbigniew",)); conn.commit()  # fetch and Admin: admins only
        self.assertEqual(self.request("POST", "/api/fetch").status, 401)
        session = self.session_from(self.request("POST", "/login", {"email": "zbigniew", "password": "pass"}))
        fetches = lambda: conn.execute("SELECT COUNT(*) AS n FROM pnit_fetches").fetchone()["n"]
        self.assertEqual(fetches(), 0)  # signing in doesn't fetch
        status = json.loads(self.request("GET", "/api/fetch", cookie=session).body)
        self.assertEqual((status["running"], status["last"], status["requested"]), (False, None, None))

        resp = self.request("POST", "/api/fetch", {"feed": "https://one.example/rss"}, cookie=session)
        self.assertEqual((resp.status, json.loads(resp.body)), (202, {"status": "requested"}))
        status = json.loads(self.request("GET", "/api/fetch", cookie=session).body)
        self.assertFalse(status["running"])
        self.assertAlmostEqual(status["requested"], time.time(), delta=5)
        self.assertEqual(json.loads(self.request("GET", "/api/fetch/progress", cookie=session).body)["requested"], status["requested"])
        self.assertEqual([(r["requested_by"], r["feeds"]) for r in conn.execute("SELECT * FROM pnit_fetch_requests")],
                         [("zbigniew", "https://one.example/rss")])
        self.assertEqual(fetches(), 0)  # nor does asking

    def test_requests_are_taken_together(self):
        conn = connect()
        self.addCleanup(conn.close)
        self.assertIsNone(take_requests(conn))
        request_fetch(conn, "alice", ["https://a.example/rss"])
        conn.execute("UPDATE pnit_fetch_requests SET requested_at = requested_at - 10")
        conn.commit()
        request_fetch(conn, "bob", ["https://b.example/rss"])
        self.assertEqual(take_requests(conn), ("alice", {"https://a.example/rss", "https://b.example/rss"}))
        self.assertIsNone(waiting_request(conn))
        request_fetch(conn, "alice", ["https://a.example/rss"])
        request_fetch(conn, "bob")  # every feed
        self.assertEqual(take_requests(conn)[1], None)

    def test_fetch_into_fetch_database_with_production(self):
        """A fetch into the fetch database: personal feeds from production, and the lock, progress and record shown
        there; what was asked for there is taken (and fetched, with everything else)."""
        fetch_db = connect()
        self.addCleanup(fetch_db.close)
        prod_path = os.path.join(self.tmp, "prod.db")
        prod = connect(prod_path)
        self.addCleanup(prod.close)
        add_user_feed(prod, "zbigniew", "https://mine.example/rss", "Mine")
        feeds = [Feed("https://a.example/rss", "A", "", ()), Feed("https://b.example/rss", "B", "", ())]
        urls, shown = [], []

        def fetch_url(url):
            urls.append(url)
            site = connect(prod_path)  # downloads run on threads of their own
            holder = fetch_lock_holder(site)  # while it runs, production shows it: started by whom, from 0%
            shown.append((holder["username"] if holder else None, fetch_percent(site)))
            site.close()
            return f"<rss><channel><title>T</title><item><title>t</title><link>{url}a</link></item></channel></rss>".encode()
        start_progress(prod, ["old"])  # the last fetch, finished
        set_progress(prod, 0, "done")
        with unittest.mock.patch.object(pnitlib.fetching, "read_feeds_file", lambda: feeds), \
                unittest.mock.patch.object(pnitlib.fetching, "fetch_url", fetch_url), \
                unittest.mock.patch("sys.stdout", io.StringIO()) as out, unittest.mock.patch("sys.stderr"):
            request_fetch(prod, "zbigniew", ["https://a.example/rss"])
            self.assertEqual(cmd_fetch(self.fetch_args(prod_path)), 0)  # everything, and takes the request
        self.assertEqual(sorted(urls), ["https://a.example/rss", "https://b.example/rss", "https://mine.example/rss"])
        self.assertEqual(shown[0], ("cli", 0))  # while it runs, production shows it, from 0%
        self.assertIsNone(waiting_request(prod))
        count = lambda db, table: db.execute(f"SELECT COUNT(*) AS n FROM {table}").fetchone()["n"]
        self.assertEqual((count(fetch_db, "pnit_documents"), count(prod, "pnit_documents")), (3, 0))
        self.assertEqual([r["username"] for r in prod.execute("SELECT username FROM pnit_fetches")], ["cli"])
        self.assertEqual(count(fetch_db, "pnit_fetches"), 1)
        self.assertEqual(len(fetch_progress(prod)), 3)
        self.assertEqual((fetch_lock_holder(prod), fetch_lock_holder(fetch_db)), (None, None))

    def test_fetch_lock_spans_processes(self):
        self.one_feed()
        conn = connect()
        self.addCleanup(conn.close)
        save_password(conn, "zbigniew", "pass")
        count = lambda: conn.execute("SELECT COUNT(*) AS n FROM pnit_fetches").fetchone()["n"]

        # Another process (e.g. `pnit fetch`) holds the lock: the site shows it running, the CLI refuses.
        self.assertTrue(acquire_fetch_lock(conn, "cli"))
        self.assertFalse(acquire_fetch_lock(conn, "someone"))
        session = self.session_from(self.request("POST", "/login", {"email": "zbigniew", "password": "pass"}))
        self.assertTrue(json.loads(self.request("GET", "/api/fetch", cookie=session).body)["running"])
        with unittest.mock.patch("sys.stderr"):
            self.assertEqual(cmd_fetch(self.fetch_args()), 1)
        release_fetch_lock(conn)

        # A lock left by a fetch that died expires.
        self.assertTrue(acquire_fetch_lock(conn, "crashed"))
        conn.execute("UPDATE pnit_fetch_lock SET acquired_at = acquired_at - ?", (FETCH_LOCK_TTL + 1,))
        conn.commit()
        self.assertIsNone(fetch_lock_holder(conn))
        with unittest.mock.patch("sys.stdout"):
            self.assertEqual(cmd_fetch(self.fetch_args()), 0)
        self.assertEqual((count(), fetch_lock_holder(conn)), (1, None))

    def test_the_pipeline_fetching_for_good_says_so(self):
        conn = connect()
        self.addCleanup(conn.close)
        save_password(conn, "zbigniew", "pass")
        session = self.session_from(self.request("POST", "/login", {"email": "zbigniew", "password": "pass"}))
        self.assertFalse(json.loads(self.request("GET", "/api/fetch", cookie=session).body)["continuous"])
        self.assertTrue(acquire_fetch_lock(conn, PIPELINE_USER))
        self.addCleanup(release_fetch_lock, conn)
        for path in ("/api/fetch", "/api/fetch/progress"):
            status = json.loads(self.request("GET", path, cookie=session).body)
            self.assertEqual((status["running"], status["continuous"]), (True, True))

    def test_fetch_progress(self):
        conn = connect()
        self.addCleanup(conn.close)
        save_password(conn, "zbigniew", "pass")
        feeds = [Feed("https://ok.example/rss", "", "", ()), Feed("https://bad.example/rss", "Bad", "", ())]
        rss = b"<rss><channel><title>Good Feed</title><item><title>A</title><link>https://ok.example/a</link></item></channel></rss>"

        def fetch_url(url):
            if "bad" in url:
                raise urllib.error.URLError("refused")
            return rss
        connectors = {"Keyed": ("PNIT_TEST_UNSET_KEY", lambda key: [])}
        conn.execute("INSERT INTO pnit_user_connectors (connector, username) VALUES ('Keyed', 'zbigniew')")
        conn.commit()
        with unittest.mock.patch.object(pnitlib.fetching, "read_feeds_file", lambda: feeds), \
                unittest.mock.patch.object(pnitlib.fetching, "fetch_url", fetch_url), \
                unittest.mock.patch.dict(API_CONNECTORS, connectors, clear=True), \
                unittest.mock.patch("sys.stdout"), unittest.mock.patch("sys.stderr"):
            fetch_all(conn, "zbigniew")
            session = self.session_from(self.request("POST", "/login", {"email": "zbigniew", "password": "pass"}))
        self.assertEqual(self.request("GET", "/fetch", cookie=session).status, 200)
        p = json.loads(self.request("GET", "/api/fetch/progress", cookie=session).body)
        self.assertFalse(p["running"])
        self.assertEqual(
            [(i["name"], i["status"], i["added"], i["detail"]) for i in p["items"]],
            [("Good Feed", "done", 1, ""), ("Bad", "error", 0, "<urlopen error refused>"),
             (PERSONAL_FEED, "skipped", 0, "PNIT_TEST_UNSET_KEY not set")],
        )
        self.assertEqual(feed_status(conn), {"https://ok.example/rss": ("Good Feed", ""),
                                                  "https://bad.example/rss": ("", "<urlopen error refused>")})

    def test_admin_fetches_only_the_feeds_chosen(self):
        conn = connect()
        self.addCleanup(conn.close)
        save_password(conn, "zbigniew", "pass")
        add_user_feed(conn, "zbigniew", "https://mine.example/rss", "Mine")
        feeds = [Feed("https://a.example/rss", "A", "fr", ()), Feed("https://b.example/rss", "B", "", ()), Feed("https://off.example/rss", "Off", "", ())]
        set_feed_disabled(conn, "https://off.example/rss", True)
        urls = []

        def fetch_url(url):
            urls.append(url)
            return b"<rss><channel><title>T</title></channel></rss>"
        with unittest.mock.patch.object(pnitlib.fetching, "read_feeds_file", lambda: feeds), \
                unittest.mock.patch.object(pnitlib.fetching, "fetch_url", fetch_url), \
                unittest.mock.patch.dict(API_CONNECTORS, {}, clear=True), \
                unittest.mock.patch("sys.stdout"), unittest.mock.patch("sys.stderr"):
            self.assertEqual([(c["key"], c["language"], c["disabled"]) for c in fetch_choices(conn)],
                             [("https://a.example/rss", "fr", False), ("https://b.example/rss", "", False), ("https://off.example/rss", "", True),
                              (PERSONAL_CHOICE, "", False)])
            fetch_all(conn, "zbigniew", {"https://b.example/rss"})
            self.assertEqual(urls, ["https://b.example/rss"])
            self.assertEqual([p["name"] for p in fetch_progress(conn)], ["B"])  # progress lists only those
            urls.clear()
            fetch_all(conn, "zbigniew", {PERSONAL_CHOICE})
            self.assertEqual(urls, ["https://mine.example/rss"])
            session = self.session_from(self.request("POST", "/login", {"email": "zbigniew", "password": "pass"}))
            self.assertEqual(self.request("GET", "/api/fetch/feeds", cookie=session).status, 403)  # admins only
            conn.execute("UPDATE pnit_users SET admin = 1 WHERE email = 'zbigniew'")
            conn.commit()
            self.assertEqual(len(json.loads(self.request("GET", "/api/fetch/feeds", cookie=session).body)), 4)

    def test_feeds_fetched_lately_are_left_out(self):
        conn = connect()
        self.addCleanup(conn.close)
        feeds = [Feed("https://a.example/rss", "A", "", ()), Feed("https://b.example/rss", "B", "", ())]
        rss = b"<rss><channel><title>T</title></channel></rss>"
        with unittest.mock.patch.object(pnitlib.fetching, "read_feeds_file", lambda: feeds), \
                unittest.mock.patch.object(pnitlib.fetching, "fetch_url", lambda url: rss), \
                unittest.mock.patch.dict(API_CONNECTORS, {}, clear=True), \
                unittest.mock.patch("sys.stdout"), unittest.mock.patch("sys.stderr"):
            fetch_all(conn, "zbigniew", {"https://a.example/rss"})
            self.assertTrue(recent_feeds(conn, {"https://a.example/rss"}, 60)[1])  # all of them just fetched
            recent, all_recent = recent_feeds(conn, None, 60)
            self.assertFalse(all_recent)  # B wasn't
            fetch_all(conn, "zbigniew", None, recent)
        self.assertEqual([(p["name"], p["status"], p["detail"]) for p in fetch_progress(conn)],
                         [("A", "skipped", "Fetched 0 s ago: not again yet"), ("B", "done", "")])

    def test_personal_feeds_fetched_for_everyone_shown_to_owner(self):
        conn = connect()
        self.addCleanup(conn.close)
        for user in ("zbigniew", "ann"):
            save_password(conn, user, "pass")
        add_user_feed(conn, "zbigniew", "https://mine.example/rss", "Mine")
        add_user_feed(conn, "ann", "https://mine.example/rss", "")
        rss = b"<rss><channel><title>Own Title</title><item><title>A</title><guid>g1</guid></item></channel></rss>"
        with unittest.mock.patch.object(pnitlib.fetching, "read_feeds_file", list), \
                unittest.mock.patch.object(pnitlib.fetching, "fetch_url", lambda url: rss), \
                unittest.mock.patch.dict(API_CONNECTORS, {}, clear=True), \
                unittest.mock.patch("sys.stdout"), unittest.mock.patch("sys.stderr"):
            timings, downloads = Timings(), Timings()
            self.assertEqual(fetch_all(conn, "zbigniew", timings=timings, downloads=downloads), (2, 0))
        self.assertLessEqual({"setup", "waiting for downloads", "store", "record"}, set(timings.seconds))
        self.assertEqual(sorted(downloads.seconds), ["ann https://mine.example/rss", "zbigniew https://mine.example/rss"])
        self.assertRegex(downloads_report(downloads, slowest=1),
                         r"^Downloads: 2 on \d+ threads, [\d.]+ thread-seconds in all; slowest:\n +[\d.]+s  \w+ https://mine.example/rss$")
        rows = conn.execute("SELECT id, source, owner FROM pnit_documents ORDER BY id").fetchall()
        self.assertEqual([tuple(r) for r in rows], [("ann g1", "Own Title", "ann"), ("zbigniew g1", "Mine", "zbigniew")])
        # Progress, seen by every user, doesn't name them.
        self.assertEqual([p["name"] for p in fetch_progress(conn)], [PERSONAL_FEED] * 2)
        zbigniew = self.session_from(self.request("POST", "/login", {"email": "zbigniew", "password": "pass"}))
        stories = json.loads(self.request("GET", "/api/stories", cookie=zbigniew).body)
        self.assertEqual([s["source"] for s in stories], ["Mine"])
        sources = [s["source"] for s in json.loads(self.request("GET", "/api/sources", cookie=zbigniew).body)]
        self.assertIn("Mine", sources)
        self.assertNotIn("Own Title", sources)

    def test_serves_compiled_scripts_from_dist(self):
        conn = connect()
        self.addCleanup(conn.close)
        save_password(conn, "zbigniew", "pass")
        session = self.session_from(self.request("POST", "/login", {"email": "zbigniew", "password": "pass"}))
        with tempfile.TemporaryDirectory() as ui, unittest.mock.patch.object(pnitlib.web, "UI_DIR", ui), \
                unittest.mock.patch.object(pnitlib.web, "UI_DIST", os.path.join(ui, "dist")):
            os.mkdir(pnitlib.web.UI_DIST)
            with open(os.path.join(pnitlib.web.UI_DIST, "index.js"), "w") as f:
                f.write("export {};\n")
            resp = self.request("GET", "/ui/dist/index.js", cookie=session)
            self.assertEqual((resp.status, resp.getheader("Content-Type"), resp.body), (200, "text/javascript; charset=utf-8", b"export {};\n"))
            self.assertEqual(self.request("GET", "/ui/dist/index.js").status, 303)  # signed out: to /login
            self.assertEqual(self.request("GET", "/ui/dist/missing.js", cookie=session).status, 404)

    def test_production_build_hashed_names_caching_and_gzip(self):
        conn = connect()
        self.addCleanup(conn.close)
        save_password(conn, "zbigniew", "pass")
        session = self.session_from(self.request("POST", "/login", {"email": "zbigniew", "password": "pass"}))
        script = b"console.log('stories');\n" * 100  # big enough to gzip
        with tempfile.TemporaryDirectory() as ui, unittest.mock.patch.object(pnitlib.web, "UI_DIR", ui), \
                unittest.mock.patch.object(pnitlib.web, "UI_DIST", os.path.join(ui, "dist")), \
                unittest.mock.patch.object(pnitlib.web, "UI_DIST_META", os.path.join(ui, "dist", "meta.json")), \
                unittest.mock.patch.dict(_static_cache, clear=True):
            os.mkdir(pnitlib.web.UI_DIST)
            with open(os.path.join(ui, "index.html"), "w") as f:
                f.write('<script type="module" src="/ui/dist/index.js"></script>\n')
            with open(os.path.join(pnitlib.web.UI_DIST, "index-ABC123.js"), "wb") as f:
                f.write(script)
            with open(pnitlib.web.UI_DIST_META, "w") as f:
                json.dump({"outputs": {"ui/dist/index-ABC123.js": {"entryPoint": "ui/src/index.ts"}}}, f)

            page = self.request("GET", "/", cookie=session)
            self.assertEqual(page.body, b'<script type="module" src="/ui/dist/index-ABC123.js"></script>\n')
            self.assertEqual(page.getheader("Cache-Control"), "private, no-cache")  # checked each time
            again = self.request("GET", "/", cookie=session, headers={"If-None-Match": page.getheader("ETag")})
            self.assertEqual((again.status, again.body), (304, b""))

            plain = self.request("GET", "/ui/dist/index-ABC123.js", cookie=session)
            self.assertEqual((plain.body, plain.getheader("Content-Encoding")), (script, None))
            self.assertEqual(plain.getheader("Cache-Control"), "private, max-age=31536000, immutable")
            packed = self.request("GET", "/ui/dist/index-ABC123.js", cookie=session, headers={"Accept-Encoding": "gzip, br"})
            self.assertEqual(packed.getheader("Content-Encoding"), "gzip")
            self.assertEqual(gzip.decompress(packed.body), script)
            self.assertLess(len(packed.body), len(script) // 10)

    def test_every_endpoint_sends_its_shape(self):
        """Each API_ENDPOINTS entry is requested once over data that fills its lists; _send_json
        checks the shape (CHECK_API_ENV is on), and every entry must have been checked."""
        conn = connect()
        self.addCleanup(conn.close)
        save_password(conn, "zbigniew", "pass")
        conn.execute("UPDATE pnit_users SET admin = 1 WHERE email = ?", ("zbigniew",)); conn.commit()  # fetch and Admin: admins only
        self.translate_on(conn, "zbigniew")
        store_documents(conn, [doc("Mars rover lands", "S", "2026-01-01T00:00:00+00:00"),
                                    doc("Mars rover drives", "S", "2026-01-02T00:00:00+00:00"),
                                    doc("Budget", "S", "2026-01-03T00:00:00+00:00")])  # an entity in every story would weigh nothing
        conn.execute("INSERT INTO pnit_entities (entity, label) VALUES ('Q111', 'Mars')")
        conn.execute("INSERT INTO pnit_story_entities (story, entity) VALUES ('Mars rover lands', 'Q111'), ('Mars rover drives', 'Q111')")
        conn.commit()
        session = self.session_from(self.request("POST", "/login", {"email": "zbigniew", "password": "pass"}))
        save_mood(conn, "zbigniew", Mood("My Sources", [parse_clause("source T")]))
        record_labels(conn, [doc("Budget", "S", "")], [STARTER_LABEL])  # a new starter source: /api/me's new_sources
        conn.execute("UPDATE pnit_documents SET language = 'en' WHERE id = 'Mars rover lands'")  # so it can be queued for translation
        conn.commit()
        checked = []
        real = check_shape
        with unittest.mock.patch.object(pnitlib.web, "check_shape", lambda data, shape, key="$": (key in API_ENDPOINTS and checked.append(key), real(data, shape, key))), \
                unittest.mock.patch.dict(os.environ, {LIVE_RELOAD_ENV: "1"}):
            for path in ["/api/sources", "/api/sources/dates", "/api/stories", "/api/stories/where", "/api/languages", "/api/preferences", "/api/me",
                         "/api/about", "/api/stats", "/api/admin/users", "/api/article-stats", "/api/entities", "/api/entities/coverage",
                         "/api/entities/distribution", "/api/entities/relationships", "/api/fetch",
                         "/api/fetch/progress", "/api/dev/reload", "/api/moods", "/api/labels", "/api/admin/public-moods", "/api/admin/guest-logins", "/api/fetch/feeds"]:
                self.assertEqual(self.request("GET", path, cookie=session).status, 200, path)
            self.assertEqual(self.request("GET", "/api/article?id=Mars+rover+lands&to=fr", cookie=session).status, 200)
            self.assertEqual(self.request("GET", "/api/tile-translation?id=Mars+rover+lands&to=fr", cookie=session).status, 200)
            self.assertEqual(self.request("GET", "/api/tile-translations?id=Mars+rover+lands&id=Budget&to=fr", cookie=session).status, 200)
            self.assertEqual(self.request("GET", "/api/stories/entities?id=Mars+rover+lands&id=Budget", cookie=session).status, 200)
            self.assertEqual(self.request("GET", "/api/stories/broaden?kind=source&clause=source+T", cookie=session).status, 200)
            self.assertEqual(self.request("GET", "/api/stories/alike?id=Mars+rover+lands", cookie=session).status, 200)
            self.assertEqual(self.request("GET", "/api/watches", cookie=session).status, 200)
            graph = json.loads(self.request("GET", "/api/graph", cookie=session).body)
            for path, form in [("/api/feeds", {"action": "add", "url": "https://x.example/rss"}),
                               ("/api/translations", {"story": "Mars rover lands", "language": "fr", "title": "Le rover", "paragraph": "Il roule."}),
                               ("/api/translations/queue", {"story": "Mars rover lands", "language": "de"}),
                               ("/api/likes", {"story": "Mars rover lands", "liked": "1"}), ("/api/fetch", {}),
                               ("/api/starters/seen", {}),
                               ("/api/news/seen", {"id": "1"}),
                               ("/api/moods", {"action": "save", "name": "Mars", "clause": "source S"}),
                               ("/api/watches", {"action": "watch", "key": "Mars"}),
                               ("/api/preferences", {"action": "features", "feature": "translate"}),
                               ("/api/admin/users", {"action": "features", "username": "zbigniew", "feature": "translate"}),
                               ("/api/admin/public-moods", {"action": "save", "name": "Tech", "clause": "label tech"}),
                               ("/api/source-labels", {"source": "S", "label": "x"})]:
                self.assertIn(self.request("POST", path, form, cookie=session).status, (200, 202, 409, 429), path)
        self.assertTrue(graph["nodes"] and graph["links"] and graph["clusters"])
        self.assertEqual(set(checked), set(API_ENDPOINTS))

    def test_graph_search(self):
        conn = connect()
        self.addCleanup(conn.close)
        save_password(conn, "zbigniew", "pass")
        store_documents(conn, [doc("Mars rover", "S", "2026-01-01T00:00:00+00:00"), doc("Budget", "S", "2026-01-02T00:00:00+00:00")])
        session = self.session_from(self.request("POST", "/login", {"email": "zbigniew", "password": "pass"}))
        seen = []
        with unittest.mock.patch.object(pnitlib.web, "graph_for", lambda conn, rows, entities: seen.extend(r["id"] for r in rows)
                                        or {"nodes": [], "links": [], "clusters": [], "unlinked": 0}):
            self.assertEqual(self.request("GET", "/api/graph?q=rover", cookie=session).status, 200)
        self.assertEqual(seen, ["Mars rover"])

    def test_post_feeds(self):
        conn = connect()
        self.addCleanup(conn.close)
        save_password(conn, "zbigniew", "pass")
        self.assertEqual(self.request("POST", "/api/feeds", {"action": "add", "url": "https://a.example/rss"}).status, 401)
        session = self.session_from(self.request("POST", "/login", {"email": "zbigniew", "password": "pass"}))
        post = lambda form: self.request("POST", "/api/feeds", form, cookie=session)
        resp = post({"action": "add", "url": "https://a.example/rss", "name": " Reuters  (World) via Google "})
        self.assertEqual(json.loads(resp.body)["feeds"],
                         [{"url": "https://a.example/rss", "name": "Reuters (World) via Google", "source": "Reuters (World) via Google"}])
        post({"action": "add", "url": "https://b.example/rss"})
        record_feed_source(conn, personal_feed_key("zbigniew", "https://b.example/rss"), "B Title")  # as a fetch would
        feeds = json.loads(self.request("GET", "/api/preferences", cookie=session).body)["feeds"]
        self.assertEqual([f["source"] for f in feeds], ["B Title", "Reuters (World) via Google"])
        post({"action": "remove", "url": "https://b.example/rss"})
        self.assertEqual(post({"action": "add", "url": "ftp://a.example/rss"}).status, 400)
        self.assertEqual(post({"action": "drop", "url": "https://a.example/rss"}).status, 400)
        self.assertEqual(json.loads(post({"action": "remove", "url": "https://a.example/rss"}).body)["feeds"], [])

    def test_feeds_download_in_parallel(self):
        conn = connect()
        self.addCleanup(conn.close)
        feeds = [Feed(f"https://f{i}.example/rss", "", "", ()) for i in range(8)] + [Feed("https://boom.example/rss", "", "", ())]

        def fetch_url(url):
            if "boom" in url:
                raise RuntimeError("unexpected")
            time.sleep(0.3)
            return f"<rss><channel><title>{url}</title><item><title>t</title><link>{url}a</link></item></channel></rss>".encode()
        started = time.monotonic()
        with unittest.mock.patch.object(pnitlib.fetching, "read_feeds_file", lambda: feeds), \
                unittest.mock.patch.object(pnitlib.fetching, "fetch_url", fetch_url), \
                unittest.mock.patch.dict(API_CONNECTORS, clear=True), \
                unittest.mock.patch("sys.stdout"), unittest.mock.patch("sys.stderr"):
            self.assertEqual(fetch_all(conn, "zbigniew"), (8, 0))
        self.assertLess(time.monotonic() - started, 1.5)  # 8 x 0.3s one after another would be 2.4s
        statuses = [i["status"] for i in fetch_progress(conn)]
        self.assertEqual(statuses, ["done"] * 8 + ["error"])

    def test_lock_of_a_dead_process_is_released(self):
        import subprocess
        conn = connect()
        self.addCleanup(conn.close)
        dead = subprocess.Popen([sys.executable, "-c", "pass"])
        dead.wait()
        host = socket.gethostname()
        for owner, released in [(f"{host}:{dead.pid}", True), (f"{host}:{os.getpid()}", False),
                                (f"elsewhere:{dead.pid}", False), ("", False)]:
            conn.execute("DELETE FROM pnit_fetch_lock")
            conn.execute("INSERT INTO pnit_fetch_lock (name, username, acquired_at, owner) VALUES ('fetch', 'zbigniew', ?, ?)",
                         (int(time.time()), owner))
            conn.commit()
            with unittest.mock.patch("sys.stderr"):
                self.assertEqual(fetch_lock_holder(conn) is None, released, owner)
        conn.execute("DELETE FROM pnit_fetch_lock")
        conn.commit()
        self.assertTrue(acquire_fetch_lock(conn, "zbigniew"))
        owner = conn.execute("SELECT owner FROM pnit_fetch_lock").fetchone()["owner"]
        self.assertEqual(owner, f"{host}:{os.getpid()}")

    def test_stories_show_while_fetch_still_running(self):
        conn = connect()
        self.addCleanup(conn.close)
        save_password(conn, "zbigniew", "pass")
        gate = threading.Event()
        self.addCleanup(gate.set)
        feeds = [Feed("https://fast.example/rss", "Fast", "", ()), Feed("https://slow.example/rss", "Slow", "", ())]

        def fetch_url(url):
            if "slow" in url:
                gate.wait(10)  # holds the fetch open until the checks below are done
            word = "zebrafinch" if "fast" in url else "okapi"
            return f"<rss><channel><title>x</title><item><title>{word} story</title><link>{url}a</link></item></channel></rss>".encode()
        with unittest.mock.patch.object(pnitlib.fetching, "read_feeds_file", lambda: feeds), \
                unittest.mock.patch.object(pnitlib.fetching, "fetch_url", fetch_url), \
                unittest.mock.patch.dict(API_CONNECTORS, clear=True), unittest.mock.patch("sys.stdout"):
            session = self.session_from(self.request("POST", "/login", {"email": "zbigniew", "password": "pass"}))
            fetch = threading.Thread(target=cmd_fetch, args=(self.fetch_args(),))  # as `pnit fetch` would, elsewhere
            fetch.start()
            stories = lambda q="": json.loads(self.request("GET", f"/api/stories?q={q}", cookie=session).body)
            deadline = time.monotonic() + 5
            while not stories() and time.monotonic() < deadline:
                time.sleep(0.05)
            # The fetch is still running, yet a refresh and a search already show what it stored.
            status = json.loads(self.request("GET", "/api/fetch", cookie=session).body)
            self.assertEqual((status["running"], status["percent"]), (True, 50))  # Fast done, Slow not
            self.assertEqual([s["title"] for s in stories()], ["zebrafinch story"])
            self.assertEqual([s["source"] for s in stories("zebrafinch")], ["Fast"])
            self.assertEqual(stories("okapi"), [])
            gate.set()
            fetch.join()
            self.assertEqual([s["source"] for s in stories("okapi")], ["Slow"])

    def test_meatiest_feeds_fetched_first(self):
        conn = connect()
        self.addCleanup(conn.close)
        conn.execute("INSERT INTO pnit_user_connectors (connector, username) VALUES ('Keyed', 'zbigniew')")
        conn.commit()
        sizes = {"https://small.example/rss": 1, "https://big.example/rss": 5, "https://mid.example/rss": 3}
        feeds = [Feed(url, url.split("//")[1].split(".")[0], "", ()) for url in sizes]

        def fetch_url(url):
            items = "".join(f"<item><title>t{i}</title><link>{url}{i}</link></item>" for i in range(sizes[url]))
            return f"<rss><channel><title>x</title>{items}</channel></rss>".encode()

        def fetch(feeds):
            with unittest.mock.patch.object(pnitlib.fetching, "read_feeds_file", lambda: feeds), \
                    unittest.mock.patch.object(pnitlib.fetching, "fetch_url", fetch_url), \
                    unittest.mock.patch.dict(API_CONNECTORS, {"Keyed": ("PNIT_TEST_UNSET_KEY", lambda key: [])}, clear=True), \
                    unittest.mock.patch("sys.stdout"), unittest.mock.patch("sys.stderr"):
                fetch_all(conn, "zbigniew")
            return [i["name"] for i in fetch_progress(conn)]

        self.assertEqual(fetch(feeds), ["small", "big", "mid", PERSONAL_FEED])  # no sizes yet: file order
        sizes["https://new.example/rss"] = 9
        feeds.append(Feed("https://new.example/rss", "new", "", ()))
        # Largest last time first; the never-fetched feed and the skipped connector last.
        self.assertEqual(fetch(feeds), ["big", "mid", "small", "new", PERSONAL_FEED])

    def test_live_reload_endpoint_only_in_reload_mode(self):
        with unittest.mock.patch.dict(os.environ, {LIVE_RELOAD_ENV: ""}):
            self.assertEqual(self.request("GET", "/api/dev/reload").status, 404)
        with unittest.mock.patch.dict(os.environ, {LIVE_RELOAD_ENV: "1"}):
            first = json.loads(self.request("GET", "/api/dev/reload").body)["token"]
            self.assertEqual(json.loads(self.request("GET", "/api/dev/reload").body)["token"], first)
            with unittest.mock.patch.object(pnitlib.web, "_BOOT_ID", "restarted"):
                self.assertNotEqual(json.loads(self.request("GET", "/api/dev/reload").body)["token"], first)

    def test_likes(self):
        conn = connect()
        self.addCleanup(conn.close)
        for user in ("zbigniew", "ann"):
            save_password(conn, user, "pass")
        store_documents(conn, [doc("a", "S", "2026-01-02T00:00:00+00:00"), doc("b", "S", "2026-01-01T00:00:00+00:00")])
        self.assertEqual(self.request("POST", "/api/likes", {"story": "a", "liked": "1"}).status, 401)
        zbigniew = self.session_from(self.request("POST", "/login", {"email": "zbigniew", "password": "pass"}))
        ann = self.session_from(self.request("POST", "/login", {"email": "ann", "password": "pass"}))

        def stories(session, query=""):
            return [(s["id"], s["liked"]) for s in json.loads(self.request("GET", f"/api/stories{query}", cookie=session).body)]

        resp = self.request("POST", "/api/likes", {"story": "a", "liked": "1"}, cookie=zbigniew)
        self.assertEqual(json.loads(resp.body), {"story": "a", "liked": True})
        self.assertEqual(stories(zbigniew), [("a", True), ("b", False)])
        self.assertEqual(stories(zbigniew, "?liked=1"), [("a", True)])
        self.assertEqual(stories(ann), [("a", False), ("b", False)])  # likes are per user
        self.assertEqual(stories(ann, "?liked=1"), [])
        graph = json.loads(self.request("GET", "/api/graph", cookie=zbigniew).body)
        self.assertTrue(all("liked" in n for n in graph["nodes"]))
        self.request("POST", "/api/likes", {"story": "a", "liked": "0"}, cookie=zbigniew)
        self.assertEqual(stories(zbigniew, "?liked=1"), [])

    def test_me(self):
        conn = connect()
        self.addCleanup(conn.close)
        save_password(conn, "zbigniew", "pass")
        self.assertEqual(self.request("GET", "/api/me").status, 401)
        session = self.session_from(self.request("POST", "/login", {"email": "zbigniew", "password": "pass"}))
        me = json.loads(self.request("GET", "/api/me", cookie=session).body)
        self.assertEqual(me["username"], "zbigniew")
        self.assertEqual(set(me["features"]), FEATURE_DEFAULTS)

    def test_pages_bring_only_their_own_header_parts(self):
        # (tag, id) of what a page's own <header> may hold; the rest is page_header's.
        HEADER_PARTS = {("div", "filters"), ("span", "count"), ("span", "stat")}
        void = {"input", "br", "img", "hr", "meta", "link"}

        class TopLevel(HTMLParser):
            def __init__(self):
                super().__init__()
                self.depth, self.inside, self.parts = 0, False, []

            def handle_starttag(self, tag, attrs):
                if tag == "header":
                    self.inside = True
                elif self.inside:
                    if self.depth == 0:
                        self.parts.append((tag, dict(attrs).get("id")))
                    if tag not in void:
                        self.depth += 1

            def handle_endtag(self, tag):
                if tag == "header":
                    self.inside = False
                elif self.inside and tag not in void:
                    self.depth -= 1

        for path in sorted(glob.glob(os.path.join(UI_DIR, "*.html"))):
            parser = TopLevel()
            with open(path, encoding="utf-8") as f:
                parser.feed(f.read())
            self.assertLessEqual(set(parser.parts), HEADER_PARTS, os.path.basename(path))

    def test_pages_name_who_is_signed_in(self):
        conn = connect()
        self.addCleanup(conn.close)
        save_password(conn, "zbigniew<b>@x.example", "pass")
        session = self.session_from(self.request("POST", "/login", {"email": "zbigniew<b>@x.example", "password": "pass"}))
        for path in ["/", "/clusters", "/sources", "/preferences", "/about", "/article-stats"]:
            page = self.request("GET", path, cookie=session).body
            self.assertIn(b'<summary class="btn" title="Account">zbigniew&lt;b&gt;@x.example</summary>', page, path)
            self.assertEqual(page.count(b'<details class="account'), 2, path)  # the ⋮ menu and the user's
            self.assertEqual(b'<nav class="tabs side">' in page, path in ("/about", "/article-stats"), path)

    def test_responses_say_where_their_time_went(self):
        conn = connect()
        self.addCleanup(conn.close)
        save_password(conn, "zbigniew@x.example", "pass")
        session = self.session_from(self.request("POST", "/login", {"email": "zbigniew@x.example", "password": "pass"}))
        timing = self.request("GET", "/api/about", cookie=session).getheader("Server-Timing")
        self.assertEqual([p.split(";")[0] for p in timing.split(", ")], ["connect", "session", "touch", "handle", "total"])
        self.assertTrue(all(re.fullmatch(r"\w+;dur=\d+\.\d", p) for p in timing.split(", ")), timing)
        self.assertEqual([p.split(";")[0] for p in self.request("GET", "/api/about").getheader("Server-Timing").split(", ")],
                         ["connect", "session", "handle", "total"])  # signed out: no touch

    def test_pages_carry_the_viewer_and_their_features(self):
        conn = connect()
        self.addCleanup(conn.close)
        save_password(conn, "zbigniew<b>@x.example", "pass")
        self.translate_on(conn, "zbigniew<b>@x.example")
        session = self.session_from(self.request("POST", "/login", {"email": "zbigniew<b>@x.example", "password": "pass"}))
        page = self.request("GET", "/", cookie=session).body
        self.assertEqual(page.count(b'<meta name="viewer"'), 1)
        m = re.search(rb'<meta name="viewer" content="([^"]*)" data-features="([^"]*)">\n</head>', page)
        self.assertEqual(m.group(1), b"zbigniew&lt;b&gt;@x.example")
        self.assertIn(b"translate", m.group(2).split())

    def test_optional_features_preferences(self):
        conn = connect()
        self.addCleanup(conn.close)
        save_password(conn, "zbigniew", "pass")
        conn.execute("UPDATE pnit_users SET admin = 1 WHERE email = ?", ("zbigniew",)); conn.commit()  # fetch and Admin: admins only
        session = self.session_from(self.request("POST", "/login", {"email": "zbigniew", "password": "pass"}))
        prefs = json.loads(self.request("GET", "/api/preferences", cookie=session).body)
        self.assertEqual(set(prefs["features"]), FEATURE_DEFAULTS)
        self.assertEqual({f["name"] for f in prefs["available_features"]}, set(FEATURES))
        resp = self.request("POST", "/api/preferences", {"action": "features", "feature": ["beta-charts", "translate"]}, cookie=session)
        self.assertEqual(resp.status, 200)
        body = json.loads(resp.body)
        self.assertEqual(body["features"], ["beta-charts", "translate"])
        self.assertEqual(json.loads(self.request("GET", "/api/me", cookie=session).body)["features"], ["beta-charts", "translate"])
        off = self.request("POST", "/api/preferences", {"action": "features"}, cookie=session)
        self.assertEqual(json.loads(off.body)["features"], [])
        # Off features are hidden in the HTML, so the first paint does not show them.
        page = self.request("GET", "/", cookie=session).body
        for name in (b"clusters", b"entities", b"translate", b"full-text"):
            self.assertIn(b'data-feature="' + name + b'" hidden', page)
            self.assertNotIn(b'data-feature="' + name + b'">', page)
        self.request("POST", "/api/preferences", {"action": "features", "feature": ["clusters"]}, cookie=session)
        shown = self.request("GET", "/", cookie=session).body
        self.assertIn(b'data-feature="clusters" aria-current', self.request("GET", "/clusters", cookie=session).body)
        self.assertNotIn(b'data-feature="clusters" hidden', shown)
        self.assertIn(b'data-feature="entities" hidden', shown)

    def test_about_page_signed_out(self):
        self.assertIn(b'<a href="/about">About</a>', self.request("GET", "/login").body)
        self.assertIn(b'<a href="/about">About</a>', guest_name_page("ticket"))
        with unittest.mock.patch.dict(os.environ, {"PNIT_VERSION": "2026-12-01_10.00.00_abc1234"}):
            resp = self.request("GET", "/about")
        self.assertEqual(resp.status, 200)
        self.assertIn(b'<span id="version">2026-12-01_10.00.00_abc1234</span>', resp.body)
        self.assertIn(b'<a href="/login">Sign in</a>', resp.body)
        self.assertNotIn(b"<header>", resp.body)
        self.assertNotIn(b"<script", resp.body)
        self.assertEqual(self.request("GET", "/api/about").status, 401)

    def test_about_page_shows_version(self):
        conn = connect()
        self.addCleanup(conn.close)
        save_password(conn, "zbigniew", "pass")
        session = self.session_from(self.request("POST", "/login", {"email": "zbigniew", "password": "pass"}))
        self.assertEqual(self.request("GET", "/about", cookie=session).status, 200)
        def version():
            return json.loads(self.request("GET", "/api/about", cookie=session).body)["version"]

        with unittest.mock.patch.dict(os.environ, {"PNIT_VERSION": ""}):
            self.assertEqual(version(), "dev")
        with unittest.mock.patch.dict(os.environ, {"PNIT_VERSION": "2026-11-13.21.05.09"}):
            self.assertEqual(version(), "2026-11-13.21.05.09")

    def test_article_page_shows_the_stored_text(self):
        conn = connect()
        self.addCleanup(conn.close)
        save_password(conn, "ann", "pass")
        session = self.session_from(self.request("POST", "/login", {"email": "ann", "password": "pass"}))
        story = doc("Short one", "S", "2026-01-02T00:00:00+00:00")
        story.body = "<p>First &amp; best.</p><p>Second<br>third</p><script>x</script>"
        store_documents(conn, [story])
        page = self.request("GET", f"/article?{urllib.parse.urlencode({'id': story.id})}", cookie=session)
        self.assertEqual(page.status, 200)
        text = page.body.decode()
        self.assertIn("<h1>Short one</h1>", text)
        self.assertIn("<p>First &amp; best.</p><p>Second</p><p>third", text)
        self.assertIn("This is all the feed sent", text)  # short: likely only a summary
        self.assertEqual(self.request("GET", "/article?id=nope", cookie=session).status, 404)
        self.assertIn(self.request("GET", f"/article?{urllib.parse.urlencode({'id': story.id})}").status, (302, 303))  # signed out: to sign in

    def test_translation_is_kept_once_per_story_and_language(self):
        conn = connect()
        self.addCleanup(conn.close)
        save_password(conn, "ann", "pass")
        session = self.session_from(self.request("POST", "/login", {"email": "ann", "password": "pass"}))
        self.translate_on(conn, "ann")
        story = doc("Bonjour", "S", "2026-01-02T00:00:00+00:00")
        story.body, story.language = "<p>Un.</p><p>Deux.</p>", "fr"
        store_documents(conn, [story])
        article = lambda to: json.loads(self.request("GET", f"/api/article?{urllib.parse.urlencode({'id': story.id, 'to': to})}", cookie=session).body)
        got = article("en")
        self.assertEqual((got["paragraphs"], got["language"], got["translation"]), (["Un.", "Deux."], "fr", None))
        post = lambda title, paragraphs, language="en": self.request(
            "POST", "/api/translations", [("story", story.id), ("language", language), ("title", title), ("requested_at", "1000"),
                                          *[("paragraph", p) for p in paragraphs]], cookie=session)
        kept = json.loads(post("Hello", ["One.", "Two."]).body)
        self.assertEqual({k: kept[k] for k in ("title", "paragraphs", "requested_at", "method")},
                         {"title": "Hello", "paragraphs": ["One.", "Two."], "requested_at": 1000, "method": "browser"})
        self.assertGreater(kept["translated_at"], 1000)
        self.assertEqual(json.loads(post("Other", ["X."]).body)["title"], "Hello")  # the first stays
        self.assertEqual(article("en")["translation"], kept)
        self.assertIsNone(article("de")["translation"])
        self.assertEqual(post("Hello", ["One."], language="<b>").status, 400)
        self.assertEqual(self.request("POST", "/api/translations", {"story": "nope", "language": "en", "title": "x"}, cookie=session).status, 404)
        self.assertEqual(self.request("POST", "/api/translations", {"story": story.id, "language": "en", "title": "x"}).status, 401)

    def test_stories_listing_includes_stored_translation_for_to(self):
        conn = connect()
        self.addCleanup(conn.close)
        save_password(conn, "ann", "pass")
        session = self.session_from(self.request("POST", "/login", {"email": "ann", "password": "pass"}))
        self.translate_on(conn, "ann")
        fr, fr2 = doc("Bonjour la planète Mars", "S", "2026-01-03T00:00:00+00:00"), doc("Bonsoir la planète Mars", "S", "2026-01-02T00:00:00+00:00")
        en = doc("Hello", "S", "2026-01-01T00:00:00+00:00")
        fr.body = fr2.body = "<p>Le rover explore la planète Mars.</p>"
        fr.language = fr2.language = "fr"
        en.language = "en-GB"
        store_documents(conn, [fr, fr2, en])
        store_translation(conn, fr.id, "en", "Hello there", ["One &amp; <b>two</b>.", "Three."])
        store_translation(conn, en.id, "en", "Already English", ["Same."])  # already in that language: not shown
        # The two French stories share an entity, so Clusters links them (two stories' shared words are all stopwords).
        conn.executemany("INSERT INTO pnit_story_entities (story, entity) VALUES (?, 'Q111')", [(fr.id,), (fr2.id,)])
        conn.commit()

        def translations(path, query):
            body = json.loads(self.request("GET", f"{path}?{query}", cookie=session).body)
            return {s["id"]: s["translation"] for s in (body["nodes"] if path == "/api/graph" else body)}

        wanted = {"title": "Hello there", "summary": "One & two . Three.", "language": "fr"}
        self.assertEqual(translations("/api/stories", "to=en"), {fr.id: wanted, fr2.id: None, en.id: None})
        self.assertEqual(translations("/api/stories", "to=de"), {fr.id: None, fr2.id: None, en.id: None})
        self.assertEqual(translations("/api/stories", ""), {fr.id: None, fr2.id: None, en.id: None})
        self.assertEqual(translations("/api/graph", "to=en"), {fr.id: wanted, fr2.id: None})  # en: unlinked, left out
        self.assertEqual(translations("/api/graph", ""), {fr.id: None, fr2.id: None})
        # Every language each story has been translated into, for the tile's ⋮ menu.
        store_translation(conn, fr.id, "de", "Hallo", ["Eins."])
        made = lambda path: {s["id"]: s["translations"] for s in (lambda b: b["nodes"] if path == "/api/graph" else b)(
            json.loads(self.request("GET", path, cookie=session).body))}
        self.assertEqual(made("/api/stories"), {fr.id: ["de", "en"], fr2.id: [], en.id: ["en"]})
        self.assertEqual(made("/api/graph"), {fr.id: ["de", "en"], fr2.id: []})
        article = json.loads(self.request("GET", f"/api/article?id={urllib.parse.quote(fr.id)}", cookie=session).body)
        self.assertEqual(article["translations"], ["de", "en"])
        conn.execute("DELETE FROM pnit_user_features WHERE username = 'ann' AND feature = 'translate'")
        conn.commit()
        self.assertEqual(made("/api/stories"), {fr.id: [], fr2.id: [], en.id: []})  # translate off: none
        self.translate_on(conn, "ann")
        # One tile's, for refreshing it after the translated page: as the listing gives it.
        one = lambda query: json.loads(self.request("GET", f"/api/tile-translation?{query}", cookie=session).body)
        self.assertEqual(one(urllib.parse.urlencode({"id": fr.id, "to": "en"})), wanted)
        self.assertIsNone(one(urllib.parse.urlencode({"id": fr2.id, "to": "en"})))
        self.assertEqual(self.request("GET", "/api/tile-translation?id=nope&to=en", cookie=session).status, 404)

    def test_stories_entities_and_language_for_filter_these(self):
        conn = connect()
        self.addCleanup(conn.close)
        save_password(conn, "ann", "pass")
        session = self.session_from(self.request("POST", "/login", {"email": "ann", "password": "pass"}))
        ru, en, mine = doc("Привет", "S", "2026-01-02T00:00:00+00:00"), doc("Hello", "T", "2026-01-02T00:00:00+00:00"), doc("Secret", "P", "2026-01-02T00:00:00+00:00")
        ru.language, mine.owner = "ru", "bob"
        store_documents(conn, [ru, en, mine])
        conn.execute("INSERT INTO pnit_source_languages (source, language) VALUES ('T', 'en')")
        conn.executemany("INSERT INTO pnit_entities (entity, label) VALUES (?, ?)", [("Q1", "One"), ("Q2", "Two")])
        conn.executemany("INSERT INTO pnit_story_entities (story, entity) VALUES (?, ?)",
                         [(ru.id, "Q1"), (ru.id, "Q2"), (en.id, "Q2"), (mine.id, "Q1")])
        conn.commit()
        listed = {s["id"]: s["language"] for s in json.loads(self.request("GET", "/api/stories", cookie=session).body)}
        self.assertEqual(listed, {ru.id: "ru", en.id: "en"})  # translate off: the language still comes (the source's, if the story has none)
        q = "&".join(f"id={urllib.parse.quote(i)}" for i in (ru.id, en.id, mine.id))
        got = json.loads(self.request("GET", f"/api/stories/entities?{q}", cookie=session).body)
        self.assertEqual(got, {"stories": {ru.id: ["Q1", "Q2"], en.id: ["Q2"]}, "labels": {"Q1": "One", "Q2": "Two"}})  # not bob's story

    def test_broaden_counts_what_each_kept_out_language_and_source_would_add(self):
        conn = connect()
        self.addCleanup(conn.close)
        save_password(conn, "ann", "pass")
        session = self.session_from(self.request("POST", "/login", {"email": "ann", "password": "pass"}))
        when = "2026-01-02T00:00:00+00:00"
        store_documents(conn, [doc("en1", "E", when), doc("ko1", "K", when), doc("ko2", "K", when), doc("ja1", "J", when),
                               doc("de1", "D", when)])
        conn.executemany("INSERT INTO pnit_source_languages (source, language) VALUES (?, ?)", [("E", "en"), ("K", "ko"), ("J", "ja"), ("D", "de")])
        conn.commit()
        save_mood(conn, "ann", Mood("Langs", [Clause("language", ("en", "de"))]))
        save_mood(conn, "ann", Mood("Mine", [Clause("mood", ("Langs",)), Clause("source", ("E", "K", "D"))]))

        def broaden(kind, search):
            return json.loads(self.request("GET", f"/api/stories/broaden?kind={kind}&{search}", cookie=session).body)["counts"]

        self.assertEqual(broaden("language", "clause=mood+Mine"), {"ko": 2})  # found inside the moods; ja's source is kept out anyway
        self.assertEqual(broaden("source", "clause=mood+Mine"), {})  # J, the one source kept out, is Japanese: Langs keeps it out
        self.assertEqual(broaden("source", "clause=language+ja+|+en+|+de"), {})  # no source clause: every source is in
        self.assertEqual(broaden("source", "clause=source+E"), {"K": 2, "J": 1, "D": 1})
        self.assertEqual(self.request("GET", "/api/stories/broaden?kind=label", cookie=session).status, 400)

    def test_stories_like_one_share_its_entities_rare_ones_first(self):
        conn = connect()
        self.addCleanup(conn.close)
        save_password(conn, "ann", "pass")
        session = self.session_from(self.request("POST", "/login", {"email": "ann", "password": "pass"}))
        when = "2026-01-02T00:00:00+00:00"
        mine = doc("bobs", "S", when)
        mine.owner = "bob"
        store_documents(conn, [doc("it", "S", when), doc("rare", "S", when), doc("common", "S", when), doc("both", "S", when),
                               doc("none", "S", when), doc("filler", "S", when), doc("more", "S", when), mine])
        conn.executemany("INSERT INTO pnit_story_entities (story, entity) VALUES (?, ?)", [
            ("it", "Qrare"), ("it", "Qcommon"), ("rare", "Qrare"), ("common", "Qcommon"), ("both", "Qrare"), ("both", "Qcommon"),
            ("filler", "Qcommon"), ("more", "Qcommon"), ("bobs", "Qrare")])
        conn.commit()

        def like(story, limit=50, search="mood="):
            resp = self.request("GET", f"/api/stories?like={story}&limit={limit}&sort=alike&{search}", cookie=session)
            return [s["title"] for s in json.loads(resp.body)]

        self.assertEqual(like("it"), ["it", "both", "rare", "common", "filler", "more"])  # not bob's; none shares nothing
        self.assertEqual(like("it", 3), ["it", "both", "rare"])
        self.assertEqual(like("none"), ["none"])  # no entities: just itself
        self.assertEqual(like("bobs"), [])  # not ann's to see
        self.assertEqual(like("it", search="mood=&entity=Qrare"), ["it", "both", "rare"])  # the rest of the search narrows them
        self.assertEqual(like("it", search="mood=&clause=source+T"), [])
        counts = json.loads(self.request("GET", "/api/stories/broaden?kind=source&like=it&limit=3&mood=&clause=source+T", cookie=session).body)["counts"]
        self.assertEqual(counts, {"S": 3})  # Broaden lets in only stories like it
        alike = json.loads(self.request("GET", "/api/stories/alike?id=it&id=none&id=both", cookie=session).body)["alike"]
        self.assertEqual(alike, ["it", "both"])  # its ⋮ offers similar ones only when there are some

    def test_a_saved_search_keeps_its_entities_and_watching_counts_what_is_new(self):
        conn = connect()
        self.addCleanup(conn.close)
        save_password(conn, "ann", "pass")
        session = self.session_from(self.request("POST", "/login", {"email": "ann", "password": "pass"}))
        old, new, other, theirs = (doc(t, "S", "2026-01-02T00:00:00+00:00") for t in ("old", "new", "other", "theirs"))
        theirs.owner = "bob"
        store_documents(conn, [old])
        conn.execute("INSERT INTO pnit_entities (entity, label) VALUES ('Q1', 'One')")
        conn.commit()
        reply = json.loads(self.request("POST", "/api/moods", {"action": "save-search", "name": "Ones", "entity": "Q1"}, cookie=session).body)
        ones = next(m for m in reply["moods"] if m["key"] == "Ones")
        self.assertEqual((ones["clauses"], reply["entity_labels"], reply["matching"]), (["entity Q1"], {"Q1": "One"}, "Ones"))

        def post(action, key="Ones"):
            return self.request("POST", "/api/watches", {"action": action, "key": key}, cookie=session)

        def news():
            return json.loads(self.request("GET", "/api/watches", cookie=session).body)["watches"]

        self.assertEqual(post("watch", "Nope").status, 400)
        self.assertEqual(json.loads(post("watch").body)["watches"], [{"key": "Ones", "name": "Ones", "new": 0}])
        self.assertTrue(next(m for m in json.loads(self.request("GET", "/api/moods", cookie=session).body)["moods"] if m["key"] == "Ones")["watched"])
        conn.execute("UPDATE pnit_watches SET seen_at = '2026-01-01T00:00:00+00:00'")  # as if watched before these came
        store_documents(conn, [new, other, theirs])
        conn.executemany("INSERT INTO pnit_story_entities (story, entity) VALUES (?, 'Q1')", [(old.id,), (new.id,), (theirs.id,)])
        conn.execute("UPDATE pnit_documents SET fetched_at = '2025-12-31T00:00:00+00:00' WHERE id = ?", (old.id,))
        conn.commit()
        self.assertEqual(news(), [{"key": "Ones", "name": "Ones", "new": 1}])  # new: not old (seen), other (no Q1), bob's
        post("seen")
        self.assertEqual(news()[0]["new"], 0)
        save_mood(conn, "ann", Mood("Q1s", [Clause("entity", ("Q1",))]), "Ones")  # renamed: the watch follows
        self.assertEqual([w["key"] for w in news()], ["Q1s"])
        delete_mood(conn, "ann", "Q1s")
        self.assertEqual(news(), [])

    def test_whats_new_shows_until_dismissed_and_not_to_new_users(self):
        conn = connect()
        self.addCleanup(conn.close)
        save_password(conn, "ann", "pass")
        session = self.session_from(self.request("POST", "/login", {"email": "ann", "password": "pass"}))

        def news():
            return [n["id"] for n in json.loads(self.request("GET", "/api/me", cookie=session).body)["news"]]

        self.assertEqual(news(), [])  # new: nothing changed for them
        conn.execute("UPDATE pnit_users SET news_seen = 0 WHERE email = 'ann'")  # one from before the announcements
        conn.commit()
        self.assertEqual(news(), [i for i, _, _ in NEWS])
        self.assertEqual(self.request("POST", "/api/news/seen", {"id": "x"}, cookie=session).status, 400)
        self.assertEqual(json.loads(self.request("POST", "/api/news/seen", {"id": str(LATEST_NEWS)}, cookie=session).body), {"news": []})
        self.assertEqual(news(), [])

    def test_translation_requests_go_in_the_queue_for_the_translator(self):
        conn = connect()
        self.addCleanup(conn.close)
        save_password(conn, "ann", "pass")
        session = self.session_from(self.request("POST", "/login", {"email": "ann", "password": "pass"}))
        story = doc("Привет", "S", "2026-01-02T00:00:00+00:00")
        story.body, story.language = "<p>Один.</p>", "ru"
        store_documents(conn, [story])

        def post(language="en", story_id=story.id):
            return self.request("POST", "/api/translations/queue", {"story": story_id, "language": language}, cookie=session)

        def request():
            return json.loads(self.request("GET", f"/api/article?id={urllib.parse.quote(story.id)}&to=en", cookie=session).body)["request"]

        self.assertEqual(post().status, 403)  # translate off: nothing about translations
        self.assertEqual(self.request("GET", f"/article-translated?id={urllib.parse.quote(story.id)}", cookie=session).status, 404)
        self.translate_on(conn, "ann")
        self.assertIsNone(request())  # not submitted
        asked = json.loads(post().body)
        self.assertEqual((asked["queued"], asked["error"]), (True, ""))
        self.assertEqual(request(), asked)  # submitted, with when
        claimed = claim_translations(conn, "run1", 10)
        self.assertEqual([(r["story"], r["language"]) for r in claimed], [(story.id, "en")])
        self.assertEqual(claim_translations(conn, "run2", 10), [])  # claimed by run1
        finish_translation(conn, story.id, "en", "No model")
        self.assertEqual(request(), asked)  # failed once: given back, to be tried again
        for _ in range(TRANSLATION_ATTEMPTS - 1):
            self.assertEqual(len(claim_translations(conn, "run2", 10)), 1)
            finish_translation(conn, story.id, "en", "No model")
        self.assertEqual(request(), dict(asked, error="No model"))  # failed every time: kept with why, not tried again
        self.assertEqual(claim_translations(conn, "run2", 10), [])
        post()  # asked again: as many tries again
        self.assertEqual(request()["error"], "")
        listed = {s["id"]: s["pending"] for s in json.loads(self.request("GET", "/api/stories?to=en", cookie=session).body)}
        self.assertEqual(listed, {story.id: True})  # its tile is watched
        batch = json.loads(self.request("GET", f"/api/tile-translations?to=en&id={urllib.parse.quote(story.id)}", cookie=session).body)
        self.assertEqual(batch, {"translated": {}, "pending": [story.id], "failed": {}})
        self.assertEqual(len(claim_translations(conn, "run2", 10)), 1)
        store_translation(conn, story.id, "en", "Hello", ["One."])
        finish_translation(conn, story.id, "en")
        self.assertIsNone(request())  # complete: the translation is there instead
        batch = json.loads(self.request("GET", f"/api/tile-translations?to=en&id={urllib.parse.quote(story.id)}&id=nope", cookie=session).body)
        self.assertEqual((list(batch["translated"]), batch["pending"]), ([story.id], []))
        self.assertEqual(json.loads(post().body), {"queued": False, "error": "", "requested_at": 0})
        self.assertEqual(post("<b>").status, 400)
        self.assertEqual(post(story_id="nope").status, 404)

    def test_article_page_marks_the_search_and_the_other_entities(self):
        conn = connect()
        self.addCleanup(conn.close)
        save_password(conn, "ann", "pass")
        session = self.session_from(self.request("POST", "/login", {"email": "ann", "password": "pass"}))
        story = doc("Paris talks", "S", "2026-01-02T00:00:00+00:00")
        story.body = "<p>Macron met Le Pen in Paris over climate &amp; budget.</p>"
        store_documents(conn, [story])
        conn.executemany("INSERT INTO pnit_entities (entity, label, kind) VALUES (?, ?, ?)",
                         [("Q3052772", "Emmanuel Macron", "PER"), ("Q12927", "Marine Le Pen", "PER")])
        conn.executemany("INSERT INTO pnit_entity_cache (language, surface, entity) VALUES (?, ?, ?)",
                         [("en", "Macron", "Q3052772"), ("en", "Le Pen", "Q12927")])
        conn.executemany("INSERT INTO pnit_story_entities (story, entity) VALUES (?, ?)", [(story.id, "Q3052772"), (story.id, "Q12927")])
        conn.commit()
        query = urllib.parse.urlencode([("id", story.id), ("q", "climate"), ("entity", "Q3052772")])
        text = self.request("GET", f"/article?{query}", cookie=session).body.decode()
        self.assertIn('<a class="entity" href="/?mood=&amp;entity=Q3052772&amp;entity-label=Emmanuel+Macron">'
                      '<mark class="hit" title="Emmanuel Macron · Person">Macron</mark></a> met'
                      ' <a class="entity" href="/?mood=&amp;entity=Q12927&amp;entity-label=Marine+Le+Pen">'
                      '<mark class="other" title="Marine Le Pen · Person">Le Pen</mark></a>', text)  # the search's entity; another, named in tooltips; each a search for it
        self.assertNotIn('<p class="other-versions">', text)  # translate off: no link to translations
        self.translate_on(conn, "ann")
        text = self.request("GET", f"/article?{query}", cookie=session).body.decode()
        translated = "/article-translated?" + urllib.parse.urlencode([("id", story.id)])
        self.assertIn(f'<p class="other-versions"><a href="{html.escape(translated)}">Translate</a></p>', text)  # none yet
        store_translation(conn, story.id, "fr", "Pourparlers", ["Un."])
        text = self.request("GET", f"/article?{query}", cookie=session).body.decode()
        self.assertIn(f'Translated: <a href="{html.escape(translated + "&to=fr")}" data-lang="fr">fr</a>', text)
        self.assertIn('<mark class="hit">climate</mark> &amp; budget', text)  # a word, escaping kept
        self.assertEqual(_marked("The US has accused us.", ["US", "Macron"], []), 'The <mark class="hit">US</mark> has accused us.')
        self.assertEqual(_marked("A U.S. deal, as usual", ["U.S", "AS"], []), 'A <mark class="hit">U.S</mark>. deal, as usual')
        # Once enrich has kept where it found them: those places only, whatever their names.
        story.body = "<p>Macron met Le Pen.</p><p>Later Pen spoke; Macron again.</p>"
        store_documents(conn, [story])
        conn.execute("UPDATE pnit_documents SET body = ? WHERE id = ?", (story.body, story.id))
        seen = enrich_text(story.title, story.body)
        conn.executemany("INSERT INTO pnit_story_mentions (story, start, stop, entity, surface) VALUES (?, ?, ?, ?, ?)",
                         [(story.id, seen.index(n), seen.index(n) + len(n), e, n) for n, e in [("Macron", "Q3052772"), ("Pen spoke", "Q12927")]])
        conn.commit()
        text = self.request("GET", f"/article?{query}", cookie=session).body.decode()
        self.assertIn('<p><a class="entity" href="/?mood=&amp;entity=Q3052772&amp;entity-label=Emmanuel+Macron">'
                      '<mark class="hit" title="Emmanuel Macron · Person">Macron</mark></a> met Le Pen.</p>'
                      '<p>Later <a class="entity" href="/?mood=&amp;entity=Q12927&amp;entity-label=Marine+Le+Pen">'
                      '<mark class="other" title="Marine Le Pen · Person">Pen spoke</mark></a>; Macron again.</p>', text)

    def test_subscriptions_to_paywalled_sources_are_label_i_paid_for_that_user(self):
        conn = connect()
        self.addCleanup(conn.close)
        save_password(conn, "ann", "pass")
        session = self.session_from(self.request("POST", "/login", {"email": "ann", "password": "pass"}))
        walled, free = doc("Walled", "Paper", "2026-01-02T00:00:00+00:00"), doc("Free", "Blog", "2026-01-02T00:00:00+00:00")
        store_documents(conn, [walled, free])
        record_labels(conn, [walled], [PAYWALL_LABEL])
        body = json.loads(self.request("POST", "/api/preferences", {"action": "paid", "source": ["Paper", "Blog"]}, cookie=session).body)
        self.assertEqual((body["paywalled"], body["paid"]), (["Paper"], ["Paper"]))  # Blog has no paywall
        self.assertIn(PAID_LABEL, list_labels(conn, "ann"))
        self.assertNotIn(PAID_LABEL, list_labels(conn, "bob"))
        paid = Clause("label", (PAID_LABEL,))
        ids = lambda user, clause: [r["id"] for r in query_documents(conn, viewer=user, rule=search_sql([clause], viewer=user))]
        self.assertEqual(ids("ann", paid), [walled.id])
        self.assertEqual(ids("bob", paid), [])
        self.assertEqual(ids("ann", Clause("label", (PAID_LABEL,), negated=True)), [free.id])

    def test_fetch_and_data_stats_are_for_admins(self):
        conn = connect()
        self.addCleanup(conn.close)
        save_password(conn, "ann", "pass")
        session = self.session_from(self.request("POST", "/login", {"email": "ann", "password": "pass"}))
        body = json.loads(self.request("POST", "/api/preferences", {"action": "features", "feature": ["fetch", "search-language", "clusters", "translate"]}, cookie=session).body)
        self.assertEqual(body["features"], ["clusters", "translate"])  # fetch: not a feature (on Admin); not admin: the beta Search Language left out
        self.assertNotIn("search-language", [f["name"] for f in body["available_features"]])
        self.assertEqual(self.request("GET", "/api/stats", cookie=session).status, 403)
        self.assertEqual(self.request("GET", "/admin", cookie=session).status, 403)  # Data stats is on it
        self.assertEqual(self.request("POST", "/api/fetch", {}, cookie=session).status, 403)
        conn.execute("UPDATE pnit_users SET admin = 1 WHERE email = 'ann'")
        conn.commit()
        self.assertIn("search-language", [f["name"] for f in json.loads(self.request("GET", "/api/preferences", cookie=session).body)["available_features"]])
        self.assertIn(b'id="fetch-now"', self.request("GET", "/admin", cookie=session).body)  # Fetch is on Admin
        self.assertNotIn(b'id="fetch-now"', self.request("GET", "/", cookie=session).body)  # not in the header
        self.assertEqual(self.request("GET", "/api/stats", cookie=session).status, 200)

    def test_admin_page_lists_users_and_roles(self):
        conn = connect()
        self.addCleanup(conn.close)
        save_password(conn, "ann", "pass")
        save_password(conn, "bob", "pass")
        session = self.session_from(self.request("POST", "/login", {"email": "ann", "password": "pass"}))
        self.assertEqual(self.request("GET", "/api/admin/users", cookie=session).status, 403)
        self.assertEqual(self.request("GET", "/admin", cookie=session).status, 403)
        self.assertNotIn(b'href="/admin"', self.request("GET", "/preferences", cookie=session).body)  # not in a user's menu
        conn.execute("UPDATE pnit_users SET admin = 1 WHERE email = 'ann'")
        conn.commit()
        listed = json.loads(self.request("GET", "/api/admin/users", cookie=session).body)
        self.assertEqual([(u["username"], u["role"]) for u in listed], [("ann", "admin"), ("bob", "user")])
        self.assertGreater(listed[0]["last_active"], 0)  # ann has been using it
        self.assertEqual(listed[1]["last_active"], 0)  # bob hasn't signed in
        self.assertEqual(self.request("GET", "/admin", cookie=session).status, 200)
        self.assertIn(b'<a href="/admin">Admin</a>', self.request("GET", "/preferences", cookie=session).body)  # in an admin's

    def test_only_admins_edit_public_moods(self):
        conn = connect()
        self.addCleanup(conn.close)
        save_password(conn, "ann", "pass")
        session = self.session_from(self.request("POST", "/login", {"email": "ann", "password": "pass"}))
        add = {"action": "save", "old": "", "name": "Tech", "clause": "label tech"}
        self.assertEqual(self.request("GET", "/api/admin/public-moods", cookie=session).status, 403)
        self.assertEqual(self.request("POST", "/api/admin/public-moods", add, cookie=session).status, 403)
        conn.execute("UPDATE pnit_users SET admin = 1 WHERE email = 'ann'")
        conn.commit()
        self.assertEqual(json.loads(self.request("GET", "/api/admin/public-moods", cookie=session).body)["moods"], [])  # no rules.txt here
        saved = json.loads(self.request("POST", "/api/admin/public-moods", add, cookie=session).body)["moods"]
        self.assertEqual([(m["key"], m["clauses"]) for m in saved], [("public:Tech", ["label tech"])])
        self.assertIn("public:Tech", [m["key"] for m in json.loads(self.request("GET", "/api/moods", cookie=session).body)["moods"]])
        bad = self.request("POST", "/api/admin/public-moods", {**add, "action": "check", "old": "Tech", "clause": "colour red"}, cookie=session)
        self.assertEqual((bad.status, bad.body.startswith(b"'colour red'")), (400, True))
        gone = self.request("POST", "/api/admin/public-moods", {"action": "delete", "key": "public:Tech"}, cookie=session)
        self.assertEqual(json.loads(gone.body)["moods"], [])

    def test_a_new_user_changes_their_starter_moods(self):
        conn = connect()
        self.addCleanup(conn.close)
        with unittest.mock.patch.object(pnitlib.moods, "STARTER_LANGUAGES", ("en",)):
            save_password(conn, "ann", "pass")  # not an admin
        session = self.session_from(self.request("POST", "/login", {"email": "ann", "password": "pass"}))
        moods = {m["name"]: m for m in json.loads(self.request("GET", "/api/moods", cookie=session).body)["moods"]}
        self.assertFalse(moods["Normal"]["public"])
        for name, clause in [("My Languages", "language fr"), ("Normal", "language de")]:
            resp = self.request("POST", "/api/moods", {"action": "save", "old": name, "name": name, "clause": clause}, cookie=session)
            self.assertEqual(resp.status, 200, resp.body)

    def test_api_answers_unchanged_are_304(self):
        conn = connect()
        self.addCleanup(conn.close)
        save_password(conn, "ann", "pass")
        session = self.session_from(self.request("POST", "/login", {"email": "ann", "password": "pass"}))
        first = self.request("GET", "/api/moods", cookie=session)
        etag = first.getheader("ETag")
        self.assertEqual((first.status, first.getheader("Cache-Control")), (200, "private, no-cache"))
        again = self.request("GET", "/api/moods", cookie=session, headers={"If-None-Match": etag})
        self.assertEqual((again.status, again.body), (304, b""))  # nothing sent again
        self.request("POST", "/api/moods", {"action": "save", "name": "Mine", "clause": "label x"}, cookie=session)
        changed = self.request("GET", "/api/moods", cookie=session, headers={"If-None-Match": etag})
        self.assertEqual(changed.status, 200)  # changed: sent, with its new ETag
        self.assertNotEqual(changed.getheader("ETag"), etag)
        posted = self.request("POST", "/api/moods", {"action": "check", "name": "X", "clause": "label y"}, cookie=session)
        self.assertIsNone(posted.getheader("ETag"))  # only a GET's answer is kept

    def test_admins_set_any_users_flags(self):
        conn = connect()
        self.addCleanup(conn.close)
        save_password(conn, "ann", "pass")
        save_password(conn, "bob", "pass")
        ann = self.session_from(self.request("POST", "/login", {"email": "ann", "password": "pass"}))
        set_bob = {"action": "features", "username": "bob", "feature": ["translate", "search-language"]}
        self.assertEqual(self.request("POST", "/api/admin/users", set_bob, cookie=ann).status, 403)
        conn.execute("UPDATE pnit_users SET admin = 1 WHERE email = 'ann'")
        conn.commit()
        bob = next(u for u in json.loads(self.request("POST", "/api/admin/users", set_bob, cookie=ann).body) if u["username"] == "bob")
        self.assertEqual(bob["features"], ["translate"])  # search-language: admins only
        self.assertNotIn("search-language", bob["available"])
        self.assertIn("search-language", [f["name"] for f in bob["flags"]])  # shown, dimmed
        self.assertEqual(user_features(conn, "bob"), ["translate"])
        self.assertEqual(self.request("POST", "/api/admin/users", {**set_bob, "username": "nobody"}, cookie=ann).status, 400)

    def test_features_an_admin_turns_on_are_news_to_the_user(self):
        conn = connect()
        self.addCleanup(conn.close)
        save_password(conn, "ann", "pass")
        save_password(conn, "bob", "pass")
        conn.execute("UPDATE pnit_users SET admin = 1 WHERE email = 'ann'")
        conn.commit()
        ann = self.session_from(self.request("POST", "/login", {"email": "ann", "password": "pass"}))
        bob = self.session_from(self.request("POST", "/login", {"email": "bob", "password": "pass"}))
        news = lambda: [(n["id"], n["title"]) for n in json.loads(self.request("GET", "/api/me", cookie=bob).body)["news"]]
        self.request("POST", "/api/preferences", {"action": "features", "feature": "clusters"}, cookie=bob)
        self.assertEqual(news(), [])  # his own change isn't news
        self.request("POST", "/api/admin/users", {"action": "features", "username": "bob", "feature": ["clusters", "translate"]}, cookie=ann)
        self.assertEqual(news(), [(0, "Translate Stories is on for you")])
        self.request("POST", "/api/news/seen", {"id": "0"}, cookie=bob)
        self.assertEqual(news(), [])
        self.request("POST", "/api/admin/users", {"action": "features", "username": "bob", "feature": ["translate", "entities"]}, cookie=ann)
        self.request("POST", "/api/preferences", {"action": "features", "feature": "translate"}, cookie=bob)  # turned off before he saw it
        self.assertEqual(news(), [])

    def test_stats_page_and_api(self):
        self.assertEqual(self.request("GET", "/api/stats").status, 401)
        conn = connect()
        self.addCleanup(conn.close)
        save_password(conn, "zbigniew", "pass")
        conn.execute("UPDATE pnit_users SET admin = 1 WHERE email = ?", ("zbigniew",)); conn.commit()  # fetch and Admin: admins only
        session = self.session_from(self.request("POST", "/login", {"email": "zbigniew", "password": "pass"}))
        self.assertEqual(self.request("GET", "/admin", cookie=session).status, 200)
        self.assertEqual(self.request("GET", "/stats", cookie=session).status, 404)  # Data stats is on Admin now
        stats = json.loads(self.request("GET", "/api/stats", cookie=session).body)
        self.assertEqual(stats["stories"], 0)
        self.assertIn("pnit_documents", [t["table"] for t in stats["tables"]])

    def test_entities_page_and_api(self):
        conn = connect()
        self.addCleanup(conn.close)
        save_password(conn, "zbigniew", "pass")
        conn.execute("INSERT INTO pnit_entities (entity, label) VALUES ('Q7747', 'Vladimir Putin'), ('Q1', 'Nowhere')")
        conn.execute("INSERT INTO pnit_entity_links (entity, url) VALUES ('Q7747', 'https://en.wikipedia.org/wiki/Vladimir_Putin')")
        conn.execute("INSERT INTO pnit_story_entities (story, entity) VALUES ('a', 'Q7747'), ('b', 'Q7747')")
        conn.commit()
        session = self.session_from(self.request("POST", "/login", {"email": "zbigniew", "password": "pass"}))
        self.assertEqual(self.request("GET", "/entities", cookie=session).status, 200)
        body = json.loads(self.request("GET", "/api/entities", cookie=session).body)
        self.assertEqual(body["total"], 2)
        self.assertEqual([(e["label"], e["kind"], e["stories"], e["wikipedia"]) for e in body["entities"]],
                         [("Vladimir Putin", "", 2, "https://en.wikipedia.org/wiki/Vladimir_Putin"), ("Nowhere", "", 0, "")])
        for sort, order in [("least", ["Nowhere", "Vladimir Putin"]), ("alpha", ["Nowhere", "Vladimir Putin"]),
                            ("most", ["Vladimir Putin", "Nowhere"]), ("wiki", ["Vladimir Putin", "Nowhere"])]:
            body = json.loads(self.request("GET", f"/api/entities?sort={sort}", cookie=session).body)
            self.assertEqual([e["label"] for e in body["entities"]], order, sort)
        page = lambda qs: json.loads(self.request("GET", f"/api/entities?{qs}", cookie=session).body)
        self.assertEqual([e["label"] for e in page("size=1&page=2")["entities"]], ["Nowhere"])
        self.assertEqual(page("size=1&page=3")["entities"], [])
        conn.execute("INSERT INTO pnit_documents (id, source, source_type, title, fetched_at) VALUES ('a', 'Mine', 'rss', 'A', 'f'),"
                     " ('b', 'Other', 'rss', 'B', 'f')")
        conn.commit()
        mine = page("source=Mine&sort=most-filtered")["entities"]
        self.assertEqual([(e["label"], e["stories"], e["filtered"]) for e in mine], [("Vladimir Putin", 2, 1), ("Nowhere", 0, 0)])
        self.assertEqual([e["label"] for e in page("source=Mine&sort=least-filtered")["entities"]], ["Nowhere", "Vladimir Putin"])
        self.assertEqual([e["label"] for e in page("source=Mine&scope=in")["entities"]], ["Vladimir Putin"])
        out = page("source=Mine&scope=out")
        self.assertEqual((out["matched"], [e["label"] for e in out["entities"]]), (1, ["Nowhere"]))
        found = page("q=PUTIN")
        self.assertEqual((found["total"], found["matched"], [e["label"] for e in found["entities"]]), (2, 1, ["Vladimir Putin"]))
        conn.execute("UPDATE pnit_entities SET kind = 'PER' WHERE entity = 'Q7747'")
        conn.commit()
        self.assertEqual(page("kind=PER")["entities"], [])  # the cached list, until it's built again
        with unittest.mock.patch.object(pnitlib.analysis, "ENTITY_CACHE_SECONDS", 0):
            page("")  # stale: answered from the cache, rebuilt in the background
        for t in [t for t in threading.enumerate() if t.name == "entity-base"]:
            t.join()
        self.assertEqual([e["label"] for e in page("kind=PER")["entities"]], ["Vladimir Putin"])
        self.assertEqual([e["label"] for e in page("kind=unknown")["entities"]], ["Nowhere"])
        self.assertEqual(sorted(e["label"] for e in page("kind=PER&kind=unknown")["entities"]), ["Nowhere", "Vladimir Putin"])
        self.assertEqual(page("kind=LOC")["matched"], 0)
        self.assertEqual(page("")["groups"], [])
        self.assertEqual(len(page("group=kind&size=3")["entities"]), 1)  # two group headings take two places
        grouped = page("group=kind&size=1&collapsed=PER")  # a collapsed group's entities leave the page to the rest
        self.assertEqual(sorted((g["kind"], g["entities"], g["stories"]) for g in grouped["groups"]), [("", 1, 0), ("PER", 1, 2)])
        self.assertEqual((grouped["matched"], [e["label"] for e in grouped["entities"]]), (2, ["Nowhere"]))
        self.assertEqual(page("group=kind&collapsed=PER&collapsed=unknown")["entities"], [])

    def test_entity_outliers_api(self):
        conn = connect()
        self.addCleanup(conn.close)
        save_password(conn, "zbigniew", "pass")
        # Seven modest counts and one spike: outliers=1 drops the spike (Tukey fence).
        for i, n in enumerate((1, 1, 2, 2, 3, 3, 4, 100)):
            eid = f"Q{i}"
            conn.execute("INSERT INTO pnit_entities (entity, label) VALUES (?, ?)", (eid, f"E{i}"))
            for s in range(n):
                sid = f"s{i}_{s}"
                conn.execute("INSERT INTO pnit_documents (id, source, source_type, title, fetched_at) VALUES (?, 'Mine', 'rss', ?, 'f')",
                             (sid, sid))
                conn.execute("INSERT INTO pnit_story_entities (story, entity) VALUES (?, ?)", (sid, eid))
        conn.commit()
        session = self.session_from(self.request("POST", "/login", {"email": "zbigniew", "password": "pass"}))
        page = lambda qs: json.loads(self.request("GET", f"/api/entities?{qs}", cookie=session).body)
        self.assertEqual(page("")["matched"], 8)
        trimmed = page("outliers=1")
        self.assertEqual(trimmed["matched"], 7)
        self.assertEqual([e["label"] for e in trimmed["entities"]], ["E6", "E4", "E5", "E2", "E3", "E0", "E1"])

    def test_entity_coverage_api(self):
        conn = connect()
        self.addCleanup(conn.close)
        save_password(conn, "zbigniew", "pass")
        conn.execute("INSERT INTO pnit_entities (entity, label) VALUES ('Q7747', 'Vladimir Putin'), ('Q1', 'Nowhere'), ('Q2', 'Delhi')")
        conn.execute("INSERT INTO pnit_story_entities (story, entity) VALUES ('a', 'Q7747'), ('b', 'Q7747'), ('b', 'Q2')")
        conn.execute("INSERT INTO pnit_documents (id, source, source_type, title, fetched_at) VALUES ('a', 'Mine', 'rss', 'A', 'f'),"
                     " ('b', 'Other', 'rss', 'B', 'f')")
        conn.commit()
        session = self.session_from(self.request("POST", "/login", {"email": "zbigniew", "password": "pass"}))
        cover = lambda qs="": json.loads(self.request("GET", f"/api/entities/coverage?{qs}", cookie=session).body)
        body = cover("source=Mine")
        self.assertEqual(body["matched"], 3)
        self.assertEqual([(p["label"], p["stories"], p["filtered"]) for p in body["points"]],
                         [("Vladimir Putin", 2, 1), ("Delhi", 1, 0), ("Nowhere", 0, 0)])  # Delhi: only outside the selection
        self.assertEqual([p["label"] for p in cover("limit=1")["points"]], ["Vladimir Putin"])
        self.assertEqual(sorted(cover("limit=1")["points"][0]), ["entity", "filtered", "label", "stories", "wikipedia"])
        self.assertEqual([p["label"] for p in cover("q=delhi")["points"]], ["Delhi"])
        self.assertEqual([p["filtered"] for p in cover()["points"]], [2, 1, 0])  # no selection: all of them

    def test_entity_distribution_api(self):
        conn = connect()
        self.addCleanup(conn.close)
        save_password(conn, "zbigniew", "pass")
        conn.execute("INSERT INTO pnit_entities (entity, label) VALUES ('Q7747', 'Vladimir Putin'), ('Q1', 'Nowhere'),"
                     " ('Q2', 'Delhi'), ('Q3', 'Everywhere')")
        conn.execute("INSERT INTO pnit_story_entities (story, entity) VALUES ('a', 'Q7747'), ('b', 'Q7747'), ('b', 'Q2'),"
                     " ('a', 'Q3'), ('b', 'Q3'), ('c', 'Q3')")
        conn.execute("INSERT INTO pnit_documents (id, source, source_type, title, fetched_at) VALUES ('a', 'Mine', 'rss', 'A', 'f'),"
                     " ('b', 'Other', 'rss', 'B', 'f'), ('c', 'Other', 'rss', 'C', 'f')")
        conn.commit()
        session = self.session_from(self.request("POST", "/login", {"email": "zbigniew", "password": "pass"}))
        dist = lambda qs="": json.loads(self.request("GET", f"/api/entities/distribution?{qs}", cookie=session).body)
        body = dist("source=Mine")
        self.assertEqual(body["matched"], 3)  # Nowhere never occurs
        self.assertEqual([(p["label"], p["stories"], p["filtered"]) for p in body["points"]],
                         [("Everywhere", 3, 1), ("Vladimir Putin", 2, 1), ("Delhi", 1, 0)])
        self.assertEqual([p["idf"] for p in body["points"]], [0.0, round(math.log(3 / 2), 6), round(math.log(3), 6)])
        self.assertEqual([p["label"] for p in dist("limit=1")["points"]], ["Everywhere"])
        self.assertEqual(dist("limit=1")["matched"], 3)
        self.assertEqual(sorted(dist("limit=1")["points"][0]), ["entity", "filtered", "idf", "label", "stories"])
        self.assertEqual([p["label"] for p in dist("q=delhi")["points"]], ["Delhi"])
        self.assertEqual([p["filtered"] for p in dist()["points"]], [3, 2, 1])  # no selection: the whole collection

    def test_graph_clusters_through_entities(self):
        conn = connect()
        self.addCleanup(conn.close)
        save_password(conn, "zbigniew", "pass")
        session = self.session_from(self.request("POST", "/login", {"email": "zbigniew", "password": "pass"}))
        calls = []
        with unittest.mock.patch.object(pnitlib.web, "graph_for", lambda conn, rows, entities: calls.append(entities) or {"nodes": [], "links": [], "clusters": [], "unlinked": 0}):
            self.request("GET", "/api/graph", cookie=session)
        self.assertEqual(calls, [True])

    def test_story_labels_follow_their_feeds_and_filter(self):
        conn = connect()
        self.addCleanup(conn.close)
        save_password(conn, "zbigniew", "pass")
        session = self.session_from(self.request("POST", "/login", {"email": "zbigniew", "password": "pass"}))
        rss = parse_feed(b"<rss><channel><title>Tico</title><language>es</language>"
                              b"<item><title>Hola</title><link>https://t.example/1</link></item></channel></rss>")
        store_documents(conn, rss)
        record_languages(conn, rss)
        get = lambda path: json.loads(self.request("GET", path, cookie=session).body)
        self.assertEqual([(x["source"], x["language"], x["labels"]) for x in get("/api/sources")], [("Tico", "es", [])])
        record_labels(conn, rss, ("starter", "x"))
        record_labels(conn, rss, ("x", "starter"))  # every fetch records them
        self.assertEqual([x["labels"] for x in get("/api/sources")], [["starter", "x"]])
        self.assertEqual(get("/api/labels"), ["x"])  # not "starter"
        self.assertEqual([s["title"] for s in get("/api/stories?q=label:x")], ["Hola"])  # a label pill in the search box
        record_labels(conn, rss, ("y",))  # feeds.txt changed: not read again, the database's stay
        self.assertEqual(get("/api/labels"), ["x"])
        self.assertEqual(get("/api/languages"), ["es"])
        post = lambda form: self.request("POST", "/api/source-labels", form, cookie=session)
        self.assertEqual(post({"source": "Tico", "label": ["y"], "for": "everyone"}).status, 403)  # admins only
        # His own: x taken away and z added, for him alone.
        mine = json.loads(post({"source": "Tico", "label": ["starter", "z"]}).body)
        self.assertEqual([(x["labels"], x["my_labels"]) for x in mine], [(["starter", "x"], ["starter", "z"])])
        self.assertEqual([s["title"] for s in get("/api/stories?q=label:z")], ["Hola"])
        self.assertEqual(get("/api/stories?q=label:x"), [])
        self.assertEqual(get("/api/labels"), ["z"])  # his: x taken away
        self.assertEqual(post({"source": "Tico", "label": "Not A Label"}).status, 400)
        conn.execute("UPDATE pnit_users SET admin = 1 WHERE email = 'zbigniew'")
        conn.commit()
        everyone = json.loads(post({"source": "Tico", "label": ["y"], "for": "everyone"}).body)  # an admin's: everyone's
        self.assertEqual([(x["labels"], x["my_labels"]) for x in everyone], [(["y"], ["y", "z"])])  # his changes (z added, x away) kept
        self.assertEqual(source_labels(conn), {"Tico": ["y"]})
        self.assertEqual(query_documents(conn, labels=["y"])[0]["title"], "Hola")  # on the stories too
        self.assertEqual(query_documents(conn, labels=["x"]), [])
        conn.execute("DELETE FROM pnit_story_labels")  # as on a database the story was copied into (sync)
        conn.commit()
        self.assertEqual(get("/api/labels"), ["y", "z"])  # from the source's labels, not the story's rows

    def test_moods_api_and_the_search(self):
        conn = connect()
        self.addCleanup(conn.close)
        save_password(conn, "zbigniew", "pass")
        self.assertEqual(self.request("POST", "/api/moods", {"action": "save"}).status, 401)
        session = self.session_from(self.request("POST", "/login", {"email": "zbigniew", "password": "pass"}))
        store_documents(conn, [doc("en story", "English Daily", "2026-01-02T00:00:00+00:00"),
                                    doc("fr story", "Le Monde", "2026-01-01T00:00:00+00:00")])
        conn.executemany("INSERT INTO pnit_source_languages (source, language) VALUES (?, ?)",
                         [("English Daily", "en"), ("Le Monde", "fr")])
        conn.commit()
        post = lambda fields: self.request("POST", "/api/moods", cookie=session, raw=urllib.parse.urlencode(fields))
        get = lambda query: json.loads(self.request("GET", f"/api/moods?{query}", cookie=session).body)
        titles = lambda query: [s["title"] for s in json.loads(self.request("GET", f"/api/stories?{query}", cookie=session).body)]
        resp = post([("action", "save"), ("name", "French"), ("clause", "language fr")])
        self.assertEqual(resp.status, 200)
        self.assertEqual([(m["key"], m["clauses"]) for m in json.loads(resp.body)["moods"]], [("French", ["language fr"])])
        for fields, why in [([("action", "save"), ("name", "Bad"), ("clause", "colour red")], "a clause starts with"),
                            ([("action", "save"), ("name", "Empty")], "at least one clause"),
                            ([("action", "save"), ("name", "French"), ("clause", "label x")], "already a mood French")]:
            resp = post(fields)
            self.assertEqual(resp.status, 400, fields)
            self.assertIn(why, resp.body.decode())
        # The search: moods (all of them), the dropdowns' clauses, the text clauses; none: the default mood.
        self.assertEqual(titles(""), ["en story", "fr story"])  # no default mood yet: everything
        self.assertEqual(titles("mood=French"), ["fr story"])
        self.assertEqual(titles("mood=French&source=English+Daily"), [])  # AND
        self.assertEqual(titles("source=English+Daily&source=Le+Monde&language=en"), ["en story"])
        self.assertEqual(titles("q=fr+story"), ["en story", "fr story"])  # its words, any of them
        self.assertEqual(titles("clause=text+fr&q=story"), ["fr story"])  # each clause must hold
        record_labels(conn, [doc("fr story", "Le Monde", "")], ["culture"])
        self.assertEqual(titles("mood=&label=culture&label=other"), ["fr story"])  # the Labels section: any of them
        # The mood the search is exactly, whatever the order or the way it was put together.
        self.assertEqual(get("mood=French")["matching"], "French")
        # mood= (blank: not the default) survives a POST: the update is the search, not default AND search
        post([("action", "save"), ("name", "Narrow"), ("clause", "language en")])
        post([("action", "default"), ("key", "Narrow")])
        self.assertEqual(post([("action", "update-search"), ("key", "Narrow"), ("mood", ""), ("clause", "language en | fr")]).status, 200)
        self.assertEqual(format_clause(user_moods(conn, "zbigniew")["Narrow"].clauses[0]), "language en | fr")
        # alt=N:clause: several moods, any of them, none saved
        self.assertEqual(titles("mood=&alt=1:language+en&alt=2:source+Le+Monde"), ["en story", "fr story"])
        self.assertEqual(titles("mood=&alt=1:language+en&alt=2:source+Le+Monde&q=fr+story"), ["en story", "fr story"])
        self.assertEqual(titles("mood=&alt=1:language+en&alt=1:source+Le+Monde&alt=2:language+es"), [])
        # A mood pointing at another (used_by) follows its update, unless kept
        post([("action", "save"), ("name", "Uses"), ("clause", "label x"), ("clause", "language en | fr")])
        self.assertEqual([format_clause(c) for c in user_moods(conn, "zbigniew")["Uses"].clauses], ["label x", "mood Narrow"])
        self.assertEqual(post([("action", "update-search"), ("key", "Narrow"), ("mood", ""), ("clause", "language en"), ("keep", "Uses")]).status, 200)
        self.assertEqual([format_clause(c) for c in user_moods(conn, "zbigniew")["Uses"].clauses], ["label x", "language en | fr"])
        # A mood holding a copy of another's old clause points at it once adopted, so it gets the update
        post([("action", "update-search"), ("key", "Narrow"), ("mood", ""), ("clause", "language en | fr")])
        self.assertEqual(post([("action", "update-search"), ("key", "Narrow"), ("mood", ""), ("clause", "language en"), ("adopt", "Uses")]).status, 200)
        self.assertEqual([format_clause(c) for c in user_moods(conn, "zbigniew")["Uses"].clauses], ["label x", "mood Narrow"])
        # also: a mood of one clause near the search's is updated to it first, and the clause then points at it
        post([("action", "save"), ("name", "Near"), ("clause", "label y"), ("clause", "language en | fr")])
        self.assertEqual(post([("action", "update-search"), ("key", "Near"), ("mood", ""), ("clause", "label y"), ("clause", "language en | fr"),
                               ("also", "Narrow\nlanguage en | fr")]).status, 200)
        self.assertEqual([format_clause(c) for c in user_moods(conn, "zbigniew")["Near"].clauses], ["label y", "mood Narrow"])
        self.assertEqual(format_clause(user_moods(conn, "zbigniew")["Narrow"].clauses[0]), "language en | fr")
        self.assertEqual(post([("action", "update-search"), ("key", "Near"), ("mood", ""), ("clause", "label y"),
                               ("also", "Near\nlanguage en")]).status, 400)  # not a mood of one clause
        # save takes also and adopt too: Narrow becomes Other's list, and Other follows it
        post([("action", "save"), ("name", "Other"), ("clause", "label z"), ("clause", "language en | de")])
        self.assertEqual(post([("action", "save"), ("old", "Narrow"), ("name", "Narrow"), ("clause", "language en | de"), ("adopt", "Other")]).status, 200)
        self.assertEqual([format_clause(c) for c in user_moods(conn, "zbigniew")["Other"].clauses], ["label z", "mood Narrow"])
        self.assertEqual(post([("action", "save"), ("old", "Other"), ("name", "Other"), ("clause", "label z"), ("clause", "language en | it"),
                               ("also", "Narrow\nlanguage en | it")]).status, 200)
        self.assertEqual(format_clause(user_moods(conn, "zbigniew")["Narrow"].clauses[0]), "language en | it")
        self.assertEqual([format_clause(c) for c in user_moods(conn, "zbigniew")["Other"].clauses], ["label z", "mood Narrow"])
        self.assertEqual(get("mood=&language=fr")["matching"], "French")
        self.assertEqual(get("mood=French&source=Le+Monde")["matching"], "")
        # This is a Mood: saves the search as it is.
        saved = json.loads(post([("action", "save-search"), ("name", "Mine"), ("mood", "French"), ("source", "Le Monde")]).body)
        self.assertEqual({m["name"]: m["clauses"] for m in saved["moods"]}["Mine"], ["mood French", "source Le Monde"])  # points at French
        self.assertEqual(saved["matching"], "Mine")
        updated = json.loads(post([("action", "update-search"), ("key", "Mine"), ("mood", ""), ("language", "en")]).body)
        self.assertEqual(({m["name"]: m["clauses"] for m in updated["moods"]}["Mine"], updated["matching"]), (["language en"], "Mine"))
        self.assertEqual(post([("action", "update-search"), ("key", "public:Tech"), ("mood", "")]).status, 400)
        self.assertEqual(post([("action", "default"), ("key", "French")]).status, 200)
        self.assertEqual(titles(""), ["fr story"])
        self.assertEqual(titles("mood="), ["en story", "fr story"])
        post([("action", "save"), ("old", "French"), ("name", "Français"), ("clause", "language fr")])
        self.assertEqual(get("")["default"], "Français")  # renaming follows into the default
        self.assertEqual(post([("action", "delete"), ("key", "Français")]).status, 200)
        self.assertEqual(get("")["default"], "")

    def test_cross_origin_post_refused(self):
        resp = self.request("POST", "/login", {"email": "me@x.com"}, headers={"Origin": "https://evil.example"})
        self.assertEqual(resp.status, 403)


class RoundTripsTest(unittest.TestCase):
    """Each database call is a network round trip to a remote Postgres: storing a feed's stories
    must take a few calls whatever its size, not one per story."""

    def test_store_documents_is_batched(self):
        conn = connect(":memory:")
        self.addCleanup(conn.close)
        calls = []
        for name in ("execute", "executemany"):
            orig = getattr(conn, name)
            setattr(conn, name, lambda *a, _orig=orig, _name=name: calls.append(_name) or _orig(*a))
        docs = [doc(f"d{i}", "S", "") for i in range(120)]
        self.assertEqual(store_documents(conn, docs), 120)
        self.assertLessEqual(len(calls), 3)  # which exist (one per 500 ids), one batched insert, one batch of source counts
        calls.clear()
        self.assertEqual(store_documents(conn, docs + [doc("new", "S", "")]), 1)
        self.assertLessEqual(len(calls), 3)

    def test_one_commit_defers_commits(self):
        conn = connect(":memory:")
        self.addCleanup(conn.close)
        commits = []
        real = conn.conn
        conn.conn = unittest.mock.Mock(wraps=real, commit=lambda: commits.append(1) or real.commit())
        with conn.one_commit():
            store_documents(conn, [doc("a", "S", "")])
            record_feed_size(conn, "f", 1)
        self.assertEqual(len(commits), 1)


class CopyDocumentsTest(unittest.TestCase):
    def test_copies_old_and_new_tables_read_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "local.db")
            src = sqlite3.connect(path)
            for table, id_ in [("documents", "a"), ("documents", "b"), ("pnit_documents", "b")]:
                src.execute(f"CREATE TABLE IF NOT EXISTS {table} (id TEXT PRIMARY KEY, source TEXT NOT NULL, source_type TEXT NOT NULL,"
                            " title TEXT NOT NULL, body TEXT, author TEXT, published_at TEXT, canonical_url TEXT,"
                            " tags TEXT, language TEXT, raw_payload TEXT, fetched_at TEXT NOT NULL)")
                src.execute(f"INSERT INTO {table} (id, source, source_type, title, fetched_at) VALUES (?, 'S', 'rss', 'T', 'f')", (id_,))
            src.commit()
            src.close()
            with open(path, "rb") as f:
                before = f.read()

            conn = connect(":memory:")
            self.addCleanup(conn.close)
            store_documents(conn, [doc("b", "S", "")])
            self.assertEqual(copy_documents(path, conn), (2, 1))
            self.assertEqual(copy_documents(path, conn), (2, 0))
            self.assertEqual(sorted(r["id"] for r in query_documents(conn)), ["a", "b"])
            with open(path, "rb") as f:
                self.assertEqual(f.read(), before)


    def test_copies_owner(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "local.db")
            src = connect(path)
            mine = doc("zbigniew a", "Mine", "")
            mine.owner = "zbigniew"
            store_documents(src, [mine, doc("b", "S", "")])
            src.close()
            conn = connect(":memory:")
            self.addCleanup(conn.close)
            self.assertEqual(copy_documents(path, conn), (2, 2))
            self.assertEqual([r["id"] for r in query_documents(conn, viewer="ann")], ["b"])

    def test_copies_words_or_leaves_them_uncounted(self):
        with tempfile.TemporaryDirectory() as tmp:
            current = os.path.join(tmp, "current.db")
            src = connect(current)
            story = doc("a", "S", "")
            story.body = "one two three"
            store_documents(src, [story])
            src.close()
            conn = connect(":memory:")
            self.addCleanup(conn.close)
            self.assertEqual(copy_documents(current, conn), (1, 1))
            self.assertEqual(conn.execute("SELECT words FROM pnit_documents WHERE id = 'a'").fetchone()["words"], 3)

            old = os.path.join(tmp, "old.db")
            raw = sqlite3.connect(old)
            raw.execute("CREATE TABLE documents (id TEXT PRIMARY KEY, source TEXT NOT NULL, source_type TEXT NOT NULL,"
                        " title TEXT NOT NULL, body TEXT, author TEXT, published_at TEXT, canonical_url TEXT,"
                        " tags TEXT, language TEXT, raw_payload TEXT, fetched_at TEXT NOT NULL)")
            raw.execute("INSERT INTO documents (id, source, source_type, title, body, fetched_at)"
                        " VALUES ('b', 'S', 'rss', 'T', 'four five', 'f')")
            raw.commit()
            raw.close()
            self.assertEqual(copy_documents(old, conn), (1, 1))
            self.assertEqual(conn.execute("SELECT words FROM pnit_documents WHERE id = 'b'").fetchone()["words"], -1)
            self.assertEqual(count_words(conn), 1)
            self.assertEqual(conn.execute("SELECT words FROM pnit_documents WHERE id = 'b'").fetchone()["words"], 2)


class CopyTablesTest(unittest.TestCase):
    def test_adds_missing_rows_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "local.db")
            src = connect(path)
            src.execute("INSERT INTO pnit_entities (entity, label) VALUES ('Q1', 'Local label'), ('Q2', 'Two')")
            src.execute("INSERT INTO pnit_entity_cache (language, surface, entity) VALUES ('ru', 'Путин', 'Q7747')")
            src.execute("INSERT INTO pnit_story_entities (story, entity) VALUES ('a', 'Q1')")
            src.execute("INSERT INTO pnit_enriched (story, enriched_at) VALUES ('a', 1)")
            src.commit()
            src.close()
            with open(path, "rb") as f:
                before = f.read()

            conn = connect(":memory:")
            self.addCleanup(conn.close)
            conn.execute("INSERT INTO pnit_entities (entity, label) VALUES ('Q1', 'Prod label')")
            conn.commit()
            counts = copy_tables(path, conn)
            self.assertEqual(counts["pnit_entities"], (2, 1))
            self.assertEqual(counts["pnit_entity_cache"], (1, 1))
            self.assertEqual(counts["pnit_source_sites"], (0, 0))
            self.assertEqual(entity_labels(conn, ["Q1", "Q2"]), {"Q1": "Prod label", "Q2": "Two"})  # never overwritten
            self.assertEqual(story_entities(conn, ["a"]), {"a": {"Q1"}})
            self.assertEqual(copy_tables(path, conn)["pnit_enriched"], (1, 0))
            with open(path, "rb") as f:
                self.assertEqual(f.read(), before)
            sent = []
            real = _insert_batches
            with unittest.mock.patch.object(commands.sync, "_insert_batches",
                                            lambda c, table, sql, rows, p: (sent.extend(rows), real(c, table, sql, rows, p))):
                copy_tables(path, conn)
            self.assertEqual(sent, [])  # the target has every row: none sent

    def test_copies_translations_from_an_older_source_but_not_users_data(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "old.db")
            src = sqlite3.connect(path)  # as a database from before migrations 027 and 028
            src.executescript("""
                CREATE TABLE pnit_translations (story TEXT, language TEXT, title TEXT, body TEXT, translated_at BIGINT,
                                                PRIMARY KEY (story, language));
                INSERT INTO pnit_translations VALUES ('a', 'en', 'Hello', 'One.', 5);
                CREATE TABLE pnit_translation_mentions (story TEXT, language TEXT, part INTEGER, start INTEGER, stop INTEGER,
                                                        entity TEXT, surface TEXT, PRIMARY KEY (story, language, part, start));
                INSERT INTO pnit_translation_mentions VALUES ('a', 'en', 0, 0, 5, 'Q1', 'Hello');
                CREATE TABLE pnit_user_paid (username TEXT, source TEXT, PRIMARY KEY (username, source));
                INSERT INTO pnit_user_paid VALUES ('ann', 'Paper'), ('stranger', 'Paper');
                CREATE TABLE pnit_translation_queue (story TEXT, language TEXT, requested_at BIGINT);
                INSERT INTO pnit_translation_queue VALUES ('a', 'de', 1);
                CREATE TABLE pnit_users (email TEXT PRIMARY KEY, password_hash TEXT, created_at BIGINT);
                INSERT INTO pnit_users VALUES ('ann', 'x', 1);
            """)
            src.commit()
            src.close()
            conn = connect(":memory:")
            self.addCleanup(conn.close)
            save_password(conn, "ann", "pass")
            counts = copy_tables(path, conn)
            self.assertEqual(counts["pnit_translations"], (1, 1))
            row = conn.execute("SELECT title, translated_at, requested_at, method, enriched_at FROM pnit_translations").fetchone()
            self.assertEqual(tuple(row), ("Hello", 5, 0, "", 0))  # the new columns: their defaults
            self.assertEqual(counts["pnit_translation_mentions"], (1, 1))
            self.assertEqual([tuple(r) for r in conn.execute("SELECT username, source FROM pnit_user_paid")], [])  # users' own: not copied
            self.assertNotIn("pnit_translation_queue", counts)  # each database's own

    def test_fills_empty_entity_kinds_and_copies_kind_when_the_column_exists(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "local.db")
            src = connect(path)
            src.executemany("INSERT INTO pnit_entities (entity, label, kind) VALUES (?, ?, ?)", [
                ("Q1", "Local", "PER"), ("Q2", "Two", "LOC"), ("Q3", "Three", "ORG"), ("Q4", "Dated", "DATE"),
            ])
            src.commit()
            src.close()
            conn = connect(":memory:")
            self.addCleanup(conn.close)
            conn.executemany("INSERT INTO pnit_entities (entity, label, kind) VALUES (?, ?, ?)", [
                ("Q1", "Prod label", ""), ("Q2", "Kept", "ORG"), ("Q4", "Dated here", ""),
            ])
            conn.commit()
            counts = copy_tables(path, conn)
            self.assertEqual(counts["pnit_entities"], (4, 1))  # Q3 added, with its kind
            self.assertEqual(counts["entity kinds"], (2, 1))  # Q1 filled; Q2 already set; DATE is not a kind
            rows = {r["entity"]: (r["label"], r["kind"]) for r in conn.execute("SELECT entity, label, kind FROM pnit_entities")}
            self.assertEqual(rows, {
                "Q1": ("Prod label", "PER"), "Q2": ("Kept", "ORG"), "Q3": ("Three", "ORG"), "Q4": ("Dated here", ""),
            })
            again = copy_tables(path, conn)
            self.assertEqual(again["pnit_entities"], (4, 0))
            self.assertNotIn("entity kinds", again)
            self.assertEqual(
                {r["entity"]: r["kind"] for r in conn.execute("SELECT entity, kind FROM pnit_entities")},
                {"Q1": "PER", "Q2": "ORG", "Q3": "ORG", "Q4": ""},
            )

    def test_entity_copy_skips_kind_when_the_source_has_none(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "old.db")
            raw = sqlite3.connect(path)
            raw.execute("CREATE TABLE pnit_entities (entity TEXT PRIMARY KEY, label TEXT NOT NULL)")
            raw.execute("INSERT INTO pnit_entities VALUES ('Q1', 'Old'), ('Q2', 'Also')")
            raw.commit()
            raw.close()
            conn = connect(":memory:")
            self.addCleanup(conn.close)
            conn.execute("INSERT INTO pnit_entities (entity, label, kind) VALUES ('Q1', 'Prod', '')")
            conn.commit()
            counts = copy_tables(path, conn)
            self.assertEqual(counts["pnit_entities"], (2, 1))
            self.assertNotIn("entity kinds", counts)
            rows = {r["entity"]: (r["label"], r["kind"]) for r in conn.execute("SELECT entity, label, kind FROM pnit_entities")}
            self.assertEqual(rows, {"Q1": ("Prod", ""), "Q2": ("Also", "")})

    def test_migrations_apply_once_and_fresh_matches_migrated(self):
        with tempfile.TemporaryDirectory() as tmp:
            old = os.path.join(tmp, "old.db")
            raw = sqlite3.connect(old)  # a database from before the disabled column
            raw.execute("CREATE TABLE pnit_feed_status (feed TEXT PRIMARY KEY, source TEXT NOT NULL, error TEXT NOT NULL)")
            raw.execute("INSERT INTO pnit_feed_status VALUES ('https://a.example/rss', 'A', '')")
            raw.commit()
            raw.close()
            conn = connect(old)
            self.addCleanup(conn.close)

            def columns(c):
                return [r["name"] for r in c.execute("PRAGMA table_info(pnit_feed_status)")]

            self.assertIn("disabled", columns(conn))
            self.assertEqual(feed_status(conn), {"https://a.example/rss": ("A", "")})  # data kept
            migrate(conn)  # again: nothing to do, no error
            self.assertEqual([r["id"] for r in conn.execute("SELECT id FROM pnit_migrations")],
                             [m for m, _ in pnitlib.migrations.MIGRATIONS])
            fresh = connect(os.path.join(tmp, "fresh.db"))
            self.addCleanup(fresh.close)
            self.assertEqual(columns(fresh), columns(conn))

    def test_repair_gives_feeds_and_connectors_their_story_source_names(self):
        feeds = [Feed("https://named.example/rss", "Named", "", ()), Feed("https://bare.example/rss", "", "", ())]
        with tempfile.TemporaryDirectory() as tmp:
            old = os.path.join(tmp, "old.db")
            raw = sqlite3.connect(old)
            raw.execute("CREATE TABLE pnit_feed_status (feed TEXT PRIMARY KEY, source TEXT NOT NULL, error TEXT NOT NULL)")
            raw.executemany("INSERT INTO pnit_feed_status VALUES (?, ?, '')", [
                ("https://named.example/rss", "https://named.example/rss"),
                ("https://bare.example/rss", "https://bare.example/rss"),
                ("The New York Times (search)", "The New York Times (search)"),
            ])
            raw.commit()
            raw.close()
            with unittest.mock.patch.object(pnitlib.migrations, "read_feeds_file", lambda: feeds):
                conn = connect(old)
            self.addCleanup(conn.close)
            self.assertEqual({k: v[0] for k, v in feed_status(conn).items()}, {
                "https://named.example/rss": "Named",
                "https://bare.example/rss": "https://bare.example/rss",  # no name to give it
                "The New York Times (search)": "The New York Times",
            })

    def test_connector_source_name_comes_from_its_stories(self):
        story = doc("x", "The New York Times", "")
        self.assertEqual(_download_connector(lambda key: [story], "k", "The New York Times (search)", "zbigniew")[1],
                         "The New York Times")
        self.assertEqual(story.owner, "zbigniew")  # in zbigniew's Personal Sources: their stories
        self.assertEqual(_download_connector(lambda key: [], "k", "The New York Times (search)", "zbigniew")[1],
                         "The New York Times")

    def test_disabled_feeds_are_skipped_and_copied(self):
        feeds = [Feed("https://ok.example/rss", "Ok", "", ()), Feed("https://gone.example/rss", "Gone", "", ())]
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "local.db")
            src = connect(path)
            set_feed_disabled(src, "https://gone.example/rss", True)
            fetched = []
            with unittest.mock.patch.object(pnitlib.fetching, "read_feeds_file", lambda: feeds), \
                    unittest.mock.patch.dict(API_CONNECTORS, clear=True), \
                    unittest.mock.patch.object(pnitlib.fetching, "fetch_url", lambda url: fetched.append(url) or b"<rss><channel/></rss>"):
                fetch_all(src, "zbigniew")
                self.assertEqual([s["source"] for s in all_sources(src)], ["Ok"])
            self.assertEqual(fetched, ["https://ok.example/rss"])
            src.close()
            conn = connect(":memory:")
            self.addCleanup(conn.close)
            self.assertEqual(copy_tables(path, conn)["disabled feeds"], (1, 1))
            self.assertEqual(disabled_feeds(conn), {"https://gone.example/rss"})

    def test_every_table_is_copied_or_deliberately_skipped(self):
        tables = set(re.findall(r"CREATE TABLE IF NOT EXISTS (\w+)", "\n".join(SCHEMA)))
        self.assertEqual(tables, {"pnit_documents"} | set(COPY_TABLES) | set(COPY_SKIPPED))

    def test_copy_progress_format(self):
        step = _format_copy_progress
        self.assertEqual(step("t", 0, -1, None, started=False), ("  t ", None))  # name, count not known yet
        self.assertEqual(step("t", 0, 0, None, started=False), ("  t  0\n", None))
        text, shown = step("t", 0, 5, None, started=False)
        self.assertEqual((text, shown), ("  t 0%", 0))
        text, shown = step("t", 2, 5, shown, started=True)
        self.assertEqual((text, shown), (". 40%", 40))
        self.assertEqual(step("t", 4, 200, 2, started=True), (".", 2))  # percent unchanged: dot only
        self.assertEqual(step("t", 199, 200, 98, started=True), (". 99%", 99))
        self.assertEqual(step("t", 200, 200, 99, started=True), (". 100% 200\n", 100))

    def test_progress_per_batch(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "local.db")
            src = connect(path)
            store_documents(src, [doc(f"d{i}", "S", "") for i in range(5)])
            src.close()
            conn = connect(":memory:")
            self.addCleanup(conn.close)
            calls = []
            with unittest.mock.patch.object(commands.sync, "COPY_BATCH", 2):
                self.assertEqual(copy_documents(path, conn, lambda *c: calls.append(c)), (5, 5))
            self.assertEqual(calls, [("pnit_documents", 0, -1), *[("pnit_documents", n, 5) for n in (0, 2, 4, 5)],
                                     ("pnit_documents new", 0, 5), ("pnit_documents new", 5, 5)])

    def test_reads_only_the_rows_the_target_lacks(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "local.db")
            src = connect(path)
            store_documents(src, [doc(f"d{i}", "S", "") for i in range(5)])
            src.close()
            conn = connect(":memory:")
            self.addCleanup(conn.close)
            store_documents(conn, [doc(f"d{i}", "S", "") for i in range(3)])
            fetched = []
            from commands import sync
            rows = sync.Source.rows
            with unittest.mock.patch.object(sync.Source, "rows", lambda s, sql, params=(): fetched.extend(params) or rows(s, sql, params)):
                self.assertEqual(copy_documents(path, conn), (5, 2))
            self.assertEqual(sorted(fetched), ["d3", "d4"])  # full rows only for the ids missing
            self.assertEqual(conn.execute("SELECT COUNT(*) AS n FROM pnit_documents").fetchone()["n"], 5)

    def test_skips_tables_an_older_file_lacks(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "old.db")
            sqlite3.connect(path).close()
            conn = connect(":memory:")
            self.addCleanup(conn.close)
            self.assertEqual(copy_tables(path, conn), {})


class CmdSyncTest(unittest.TestCase):
    def test_refuses_syncing_a_database_into_itself(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "pnit.db")
            connect(path).close()
            with unittest.mock.patch("sys.stderr"):
                self.assertEqual(pnit.main(["sync", path, path]), 2)
                self.assertEqual(pnit.main(["sync", "postgresql://x/db", "postgresql://x/db"]), 2)
                self.assertEqual(pnit.main(["sync", os.path.join(tmp, "missing.db"), path]), 2)

    def _enriched_source(self, path):
        """A source with stories a and b, both enriched: a names Q1 and Q2, b names Q1."""
        conn = connect(path)
        store_documents(conn, [doc("a", "S", ""), doc("b", "S", "")])
        now = int(time.time())
        conn.executemany("INSERT INTO pnit_enriched (story, enriched_at, version) VALUES (?, ?, 3)", [("a", now), ("b", now)])
        conn.executemany("INSERT INTO pnit_entities (entity, label, kind) VALUES (?, ?, 'PER')", [("Q1", "One"), ("Q2", "Two"), ("Q3", "Three")])
        conn.executemany("INSERT INTO pnit_story_entities (story, entity) VALUES (?, ?)", [("a", "Q1"), ("a", "Q2"), ("b", "Q1")])
        conn.executemany("INSERT INTO pnit_story_mentions (story, start, stop, entity, surface) VALUES (?, ?, ?, ?, ?)",
                         [("a", 0, 3, "Q1", "One"), ("a", 10, 13, "Q2", "Two"), ("b", 0, 3, "Q1", "One")])
        conn.commit()
        return conn

    def _sync(self, *args):
        with unittest.mock.patch("sys.stdout", io.StringIO()) as out, unittest.mock.patch("sys.stderr", io.StringIO()):
            self.assertEqual(pnit.main(["sync", *args]), 0)
        return out.getvalue()

    def test_a_second_copy_takes_what_changed_and_makes_a_stories_entities_the_sources(self):
        with tempfile.TemporaryDirectory() as tmp:
            src, dst = os.path.join(tmp, "src.db"), os.path.join(tmp, "dst.db")
            source = self._enriched_source(src)
            self.addCleanup(source.close)
            self.assertIn("A full copy", self._sync(src, dst))  # none yet: everything
            target = connect(dst)
            self.addCleanup(target.close)
            target.execute("INSERT INTO pnit_translations (story, language, title, body, translated_at) VALUES ('a', 'de', 'Eins', '', 1)")
            target.execute("INSERT INTO pnit_translation_mentions (story, language, part, start, stop, entity, surface)"
                           " VALUES ('a', 'de', 0, 0, 4, 'Q1', 'Eins')")  # the target's own translator's
            target.commit()
            # a is enriched again (Q2 gone, Q3 found, the mention at 10 now Q3), and c is fetched.
            source.execute("DELETE FROM pnit_story_entities WHERE story = 'a' AND entity = 'Q2'")
            source.execute("INSERT INTO pnit_story_entities (story, entity) VALUES ('a', 'Q3')")
            source.execute("UPDATE pnit_story_mentions SET entity = 'Q3', surface = 'Three', stop = 15 WHERE story = 'a' AND start = 10")
            source.commit()
            store_documents(source, [doc("c", "S", "")])

            printed = self._sync(src, dst)
            self.assertNotIn("A full copy", printed)
            self.assertIn("pnit_documents: 3 changed stories; 1 added or brought up to date.", printed)  # c; a and b the same
            self.assertIn("pnit_story_entities: of the changed stories, 1 gone, 1 added.", printed)
            rows = lambda table, cols: sorted(tuple(r) for r in target.execute(f"SELECT {cols} FROM {table}"))
            self.assertEqual(rows("pnit_story_entities", "story, entity"), [("a", "Q1"), ("a", "Q3"), ("b", "Q1")])
            self.assertEqual(rows("pnit_story_mentions", "story, start, stop, entity"),
                             [("a", 0, 3, "Q1"), ("a", 10, 15, "Q3"), ("b", 0, 3, "Q1")])
            self.assertEqual(sorted(r["id"] for r in query_documents(target)), ["a", "b", "c"])
            self.assertIn("Q3", [r["entity"] for r in target.execute("SELECT entity FROM pnit_entities")])
            self.assertEqual(rows("pnit_translation_mentions", "story, entity"), [("a", "Q1")])  # the target's own: kept
            self.assertIn("Where the time went", printed)  # each step's seconds, share and calls
            self.assertRegex(printed, r"\n +[\d.]+s +[\d.]+% +\d+x  pnit_story_mentions: read source\n")
            self.assertRegex(printed, r"\n +[\d.]+s +[\d.]+% +1x  commit, and the rest\n")  # one batch

    def test_a_copy_compares_a_storys_text_and_payload_by_length(self):
        with tempfile.TemporaryDirectory() as tmp:
            src, dst = os.path.join(tmp, "src.db"), os.path.join(tmp, "dst.db")
            source = self._enriched_source(src)
            self.addCleanup(source.close)
            source.execute("UPDATE pnit_documents SET raw_payload = '{\"x\": 1}'")
            source.commit()
            self._sync(src, dst)
            source.execute("UPDATE pnit_documents SET raw_payload = '' WHERE id = 'a'")  # emptied: a length of its own
            source.execute("UPDATE pnit_documents SET words = 7 WHERE id = 'b'")
            source.commit()
            printed = self._sync("--since", "0", src, dst)
            self.assertIn("pnit_documents: 2 changed stories; 2 added or brought up to date.", printed)
            target = connect(dst)
            self.addCleanup(target.close)
            self.assertEqual(sorted(tuple(r) for r in target.execute("SELECT id, raw_payload, words FROM pnit_documents")),
                             [("a", "", 0), ("b", '{"x": 1}', 7)])
            self.assertIn("pnit_documents: 2 changed stories; 0 added or brought up to date.", self._sync("--since", "0", src, dst))

    def test_step_times_list_the_slowest_first_with_share_and_calls(self):
        times = commands.sync.StepTimes()
        times.add("a", 1.0)
        times.add("b", 3.0)
        times.add("a", 1.0)
        self.assertEqual(times.lines(), ["      3.00s  60.0%      1x  b", "      2.00s  40.0%      2x  a"])

    def test_a_full_copy_prints_no_step_times(self):
        with tempfile.TemporaryDirectory() as tmp:
            src, dst = os.path.join(tmp, "src.db"), os.path.join(tmp, "dst.db")
            self._enriched_source(src).close()
            self.assertNotIn("Where the time went", self._sync(src, dst))

    def test_full_and_since_override_the_last_copy(self):
        with tempfile.TemporaryDirectory() as tmp:
            src, dst = os.path.join(tmp, "src.db"), os.path.join(tmp, "dst.db")
            self._enriched_source(src).close()
            self._sync(src, dst)
            self.assertIn("A full copy: every row of every table compared.", self._sync("--full", src, dst))
            self.assertIn("pnit_documents: 2 changed stories", self._sync("--since", "0", src, dst))  # every story
            target = connect(dst)
            self.addCleanup(target.close)
            self.assertEqual(target.execute("SELECT COUNT(*) AS n FROM pnit_sync_marks").fetchone()["n"], 1)

    def test_file_to_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            src, dst = os.path.join(tmp, "src.db"), os.path.join(tmp, "dst.db")
            conn = connect(src)
            store_documents(conn, [doc("a", "S", ""), doc("b", "S", "")])
            conn.close()
            out = unittest.mock.MagicMock()
            with unittest.mock.patch("sys.stdout", out):
                self.assertEqual(pnit.main(["sync", src, dst]), 0)
            printed = "".join(c.args[0] for c in out.write.call_args_list)
            self.assertIn(f"Syncing SQLite {src} -> SQLite {dst}", printed)
            self.assertRegex(printed, r"pnit_documents 0%\. 100% 2\n")  # name, percent per batch, count
            self.assertIn("pnit_documents: read 2; added 2, 0 already there.", printed)
            self.assertRegex(printed, r"Done\. Took [\d.]+s\.")
            target = connect(dst)
            self.addCleanup(target.close)
            self.assertEqual(sorted(r["id"] for r in query_documents(target)), ["a", "b"])

    def test_target_url_and_source_url_are_postgres(self):
        self.assertTrue(is_database_url("postgresql://u:p@nas:5433/pnit"))
        self.assertFalse(is_database_url("pnit.db"))
        with unittest.mock.patch.dict(sys.modules, {"psycopg": None}), self.assertRaises(ImportError):
            Source("postgresql://u:p@nas:5433/pnit")  # a URL goes to psycopg, not SQLite


class DescribeDatabaseTest(unittest.TestCase):
    def test_secrets_are_elided_and_the_choice_explained(self):
        url = "postgresql://pnit:s3cr%40t@10.0.0.5:5433/pnit?sslmode=require&password=x"
        with unittest.mock.patch.dict(os.environ, {"PNIT_APP_DATABASE_URL": url}):
            text = describe_database()
        self.assertEqual(text, "postgresql://pnit:***@10.0.0.5:5433/pnit?sslmode=require&password=*** (from PNIT_APP_DATABASE_URL)")
        self.assertNotIn("s3cr", text)
        with unittest.mock.patch.dict(os.environ, {"PNIT_APP_DATABASE_URL": "", "PNIT_FETCH_DATABASE_URL": ""}):
            self.assertRegex(describe_database(), r"^SQLite /.*pnit\.db \(the default: PNIT_APP_DATABASE_URL is unset\)$")
        self.assertEqual(describe_database("postgresql://u@h/db"), "postgresql://u@h/db (given on the command line)")

    def test_every_command_logs_its_database(self):
        with unittest.mock.patch.dict(os.environ, {"PNIT_APP_DATABASE_URL": "", "PNIT_FETCH_DATABASE_URL": "", "PNIT_LOG_LEVEL": ""}), \
                unittest.mock.patch("sys.stderr", io.StringIO()) as err, unittest.mock.patch("sys.stdout", io.StringIO()), \
                unittest.mock.patch.object(pnitlib.fetching, "read_feeds_file", list), \
                tempfile.TemporaryDirectory() as tmp, unittest.mock.patch.object(pnitlib.migrations, "DB_PATH", os.path.join(tmp, "t.db")):
            pnit.main(["feeds"])
        self.assertIn("Database: SQLite ", err.getvalue())


class CmdServeTest(unittest.TestCase):
    def test_server_logs_are_stamped_other_commands_plain(self):
        err = io.StringIO()
        with unittest.mock.patch("sys.stderr", err), unittest.mock.patch.dict(os.environ, {"PNIT_LOG_LEVEL": ""}):
            configure_logging("serve")
            log.info("hello")
            log.debug("hidden")
            configure_logging("fetch")
            log.info("plain")
        lines = err.getvalue().splitlines()
        self.assertRegex(lines[0], r"^\d{4}-\d\d-\d\d \d\d:\d\d:\d\d INFO hello$")
        self.assertEqual(lines[1:], ["plain"])
        with unittest.mock.patch("sys.stderr", io.StringIO()) as err, \
                unittest.mock.patch.dict(os.environ, {"PNIT_LOG_LEVEL": "debug"}):
            configure_logging("serve")
            log.debug("shown")
        self.assertIn("DEBUG shown", err.getvalue())

    def test_reload_restarts_the_server_when_pnit_py_changes(self):
        self.check_reload_restarts(os.path.abspath(pnit.__file__))

    def test_reload_restarts_the_server_when_pnitlib_changes(self):
        self.check_reload_restarts(os.path.join(HERE, "pnitlib", "feeds.py"))

    def check_reload_restarts(self, changed):
        args = pnit.build_parser().parse_args(["serve", "--reload", "--port", "9001"])
        mtimes = iter([1.0, 1.0, 2.0])
        started, envs = [], []

        class Child:
            def __init__(self, command, env=None):
                started.append(command)
                envs.append(env)
                self.stopped = False

            def poll(self):
                return 0 if self.stopped else None

            def terminate(self):
                self.stopped = True

            def wait(self):
                return 0

        def tick(_seconds):
            if len(started) == 2:
                raise KeyboardInterrupt

        stat = unittest.mock.MagicMock(
            side_effect=lambda path: unittest.mock.Mock(st_mtime=next(mtimes) if path == changed else 0.0))
        with unittest.mock.patch.object(subprocess, "Popen", Child), \
                unittest.mock.patch.object(os, "stat", stat), \
                unittest.mock.patch.object(time, "sleep", tick), \
                unittest.mock.patch("sys.stdout", io.StringIO()), self.assertRaises(KeyboardInterrupt):
            cmd_serve(args)
        self.assertEqual(len(started), 2)
        self.assertEqual(started[0][-5:], ["--host", "127.0.0.1", "--port", "9001", "--no-reload"])
        self.assertEqual(envs[0][LIVE_RELOAD_ENV], "1")  # its pages reload themselves

    def test_refuses_public_bind_without_base_url(self):
        args = pnit.build_parser().parse_args(["serve", "--host", "0.0.0.0"])
        with unittest.mock.patch.dict(os.environ, {}, clear=True):
            self.assertEqual(cmd_serve(args), 2)


class CmdAddUserTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        for patch in [
            unittest.mock.patch.object(pnitlib.migrations, "DB_PATH", os.path.join(tmp.name, "t.db")),
            unittest.mock.patch.dict(os.environ, {"PNIT_APP_DATABASE_URL": "", "PNIT_FETCH_DATABASE_URL": ""}),
        ]:
            patch.start()
            self.addCleanup(patch.stop)

    def adduser(self, email, *passwords):
        args = pnit.build_parser().parse_args(["adduser", email])
        with unittest.mock.patch.object(getpass, "getpass", side_effect=passwords), \
                unittest.mock.patch("sys.stdout"), unittest.mock.patch("sys.stderr"):
            return cmd_adduser(args)

    def test_adds_then_resets(self):
        self.assertEqual(self.adduser("Me@X.com", "password1", "password1"), 0)
        conn = connect()
        self.addCleanup(conn.close)
        self.assertTrue(authenticate(conn, "me@x.com", "password1"))
        session = create_session(conn, "me@x.com")
        self.assertEqual(self.adduser("me@x.com", "password2", "password2"), 0)
        self.assertTrue(authenticate(conn, "me@x.com", "password2"))
        self.assertEqual(session_email(conn, session), "")

    def test_plain_username(self):
        self.assertEqual(self.adduser("Zbigniew", "password1", "password1"), 0)
        conn = connect()
        self.addCleanup(conn.close)
        self.assertTrue(authenticate(conn, "zbigniew", "password1"))

    def test_rejects_bad_input(self):
        self.assertEqual(self.adduser("  "), 2)
        self.assertEqual(self.adduser("me@x.com", "abc"), 2)
        self.assertEqual(self.adduser("me@x.com", "password1", "password2"), 2)


if __name__ == "__main__":
    unittest.main()

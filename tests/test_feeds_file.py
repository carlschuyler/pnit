import gzip
import http.server
import os
import sys
import tempfile
import threading
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from commands.delete_source import delete_source_rows, source_feed_keys
from pnitlib.feeds import Feed, feed_matches_source, fetch_url, read_feeds_file, remove_matching_feed_lines
from pnitlib.migrations import connect
from pnitlib.model import Document
from pnitlib.stories import store_documents


class ReadFeedsFileTest(unittest.TestCase):
    def test_optional_name_after_url(self):
        with tempfile.NamedTemporaryFile("w", suffix=".txt", delete=False) as f:
            f.write("# comment\n\nhttps://a.example/rss\nhttps://b.example/feed   New Yorker  \n"
                    "https://c.example/rss  Berita Harian  lang=ms\nhttps://d.example/rss lang=lt-LT label=default\n"
                    "https://e.example/rss  Démocratie  label=default  lang=fr label=x\n")
        try:
            self.assertEqual(
                read_feeds_file(f.name),
                [Feed("https://a.example/rss", "", "", ()), Feed("https://b.example/feed", "New Yorker", "", ()),
                 Feed("https://c.example/rss", "Berita Harian", "ms", ()),
                 Feed("https://d.example/rss", "", "lt", ("default",)),
                 Feed("https://e.example/rss", "Démocratie", "fr", ("default", "x"))],
            )
        finally:
            os.unlink(f.name)

    def test_country(self):
        with tempfile.NamedTemporaryFile("w", suffix=".txt", delete=False) as f:
            f.write("https://a.example/rss  The Hindu  lang=en  country=in  label=default\nhttps://b.example/rss\n")
        try:
            self.assertEqual(
                read_feeds_file(f.name),
                [("https://a.example/rss", "The Hindu", "en", ("default",), "IN"), ("https://b.example/rss", "", "", (), "")],
            )
        finally:
            os.unlink(f.name)


class DeleteSourceTest(unittest.TestCase):
    def test_feed_line_match_and_empty_section(self):
        text = (
            "# PNIT feed list. One feed URL per line.\n"
            "\n"
            "# Science / space\n"
            "https://www.nasa.gov/feed/  label=starter  label=science\n"
            "\n"
            "# Security\n"
            "https://www.cisa.gov/cybersecurity-advisories/all.xml  country=US  label=starter  label=tech\n"
            "\n"
            "# Sports (URLs unchecked)\n"
            "https://feeds.bbci.co.uk/sport/rss.xml  BBC Sport  label=starter  label=sports\n"
        )
        gone = "https://www.cisa.gov/cybersecurity-advisories/all.xml"
        new, removed = remove_matching_feed_lines(text, lambda f: f.url == gone)
        self.assertEqual(removed, [f"{gone}  country=US  label=starter  label=tech"])
        self.assertEqual(
            new,
            "# PNIT feed list. One feed URL per line.\n"
            "\n"
            "# Science / space\n"
            "https://www.nasa.gov/feed/  label=starter  label=science\n"
            "\n"
            "# Sports (URLs unchecked)\n"
            "https://feeds.bbci.co.uk/sport/rss.xml  BBC Sport  label=starter  label=sports\n",
        )
        partial = "# News\nhttps://a.example/rss  Alpha  lang=en\nhttps://b.example/rss  Beta\n\n# Other\nhttps://c.example/rss\n"
        new, removed = remove_matching_feed_lines(partial, lambda f: f.name == "Beta")
        self.assertEqual(removed, ["https://b.example/rss  Beta"])
        self.assertEqual(new, "# News\nhttps://a.example/rss  Alpha  lang=en\n\n# Other\nhttps://c.example/rss\n")
        same, removed = remove_matching_feed_lines(partial, lambda f: False)
        self.assertIs(same, partial)
        self.assertEqual(removed, [])
        self.assertTrue(feed_matches_source(Feed(gone, "", "", ()), "CISA", {gone}))
        self.assertTrue(feed_matches_source(Feed("https://x.example/rss", "CISA", "", ()), "CISA", set()))
        self.assertFalse(feed_matches_source(Feed("https://x.example/rss", "CISA Advisories", "", ()), "CISA", set()))
        self.assertTrue(feed_matches_source(Feed("https://x.example/rss", "", "", ()), "https://x.example/rss", set()))

    def test_delete_source_rows_leaves_moods_and_other_sources(self):
        conn = connect(":memory:")
        self.addCleanup(conn.close)

        def story(id_, source):
            return Document(
                id=id_, source=source, source_type="rss", title=id_, body="x", author="",
                published_at="2026-01-01T00:00:00+00:00", canonical_url="https://x.example/" + id_,
            )

        store_documents(conn, [story("g1", "Gone"), story("s1", "Stay")])
        conn.executemany("INSERT INTO pnit_user_likes (username, story, liked_at) VALUES (?, ?, ?)",
                         [("ann", "g1", 1), ("ann", "s1", 1)])
        conn.executemany("INSERT INTO pnit_story_entities (story, entity) VALUES (?, ?)", [("g1", "Q1"), ("s1", "Q1")])
        conn.execute("INSERT INTO pnit_entities (entity, label) VALUES ('Q1', 'Something')")
        conn.executemany("INSERT INTO pnit_story_labels (story, label, origin) VALUES (?, ?, 'feed')", [("g1", "tech"), ("s1", "news")])
        conn.execute("INSERT INTO pnit_story_mentions (story, start, stop, entity, surface) VALUES ('g1', 0, 1, 'Q1', 'G')")
        conn.execute("INSERT INTO pnit_enriched (story, enriched_at, version) VALUES ('g1', 1, 1), ('s1', 1, 1)")
        conn.execute("INSERT INTO pnit_enrich_claims (story, run, claimed_at) VALUES ('g1', 'run', 1)")
        for source, url in (("Gone", "https://gone.example/"), ("Stay", "https://stay.example/")):
            conn.execute("INSERT INTO pnit_source_languages (source, language) VALUES (?, 'en')", (source,))
            conn.execute("INSERT INTO pnit_source_sites (source, url) VALUES (?, ?)", (source, url))
            conn.execute("INSERT INTO pnit_source_about (source, about) VALUES (?, ?)", (source, source))
            conn.execute("INSERT INTO pnit_source_labels (source, label) VALUES (?, 'starter')", (source,))
        conn.execute("INSERT INTO pnit_feed_status (feed, source, error) VALUES ('https://gone.example/rss', 'Gone', '')")
        conn.execute("INSERT INTO pnit_feed_status (feed, source, error) VALUES ('https://stay.example/rss', 'Stay', '')")
        conn.execute("INSERT INTO pnit_feed_status (feed, source, error) VALUES ('https://named.example/rss', '', '')")
        conn.execute("INSERT INTO pnit_feed_sizes (feed, items) VALUES ('https://gone.example/rss', 3), ('https://stay.example/rss', 4),"
                     " ('https://named.example/rss', 1)")
        conn.execute("INSERT INTO pnit_rule_literals (username, rule, clause, position, negated, kind, value)"
                     " VALUES ('ann', 'Mine', 0, 0, 0, 'source', 'Gone'), ('ann', 'Mine', 0, 0, 0, 'source', 'Stay'),"
                     " ('ann', 'Other', 0, 0, 0, 'source', 'Gone')")
        conn.execute("INSERT INTO pnit_user_paid (username, source) VALUES ('ann', 'Gone')")
        conn.execute("INSERT INTO pnit_starters_given (username, source, given_at, shown) VALUES ('ann', 'Gone', 1, 1)")
        conn.execute("INSERT INTO pnit_user_sources (username, source) VALUES ('ann', 'Gone')")
        conn.commit()
        feeds = [Feed("https://named.example/rss", "Gone", "", ()), Feed("https://stay.example/rss", "Stay", "", ())]
        self.assertEqual(source_feed_keys(conn, "Gone", feeds), {"https://gone.example/rss"})
        self.assertTrue(feed_matches_source(feeds[0], "Gone", source_feed_keys(conn, "Gone", feeds)))
        self.assertFalse(feed_matches_source(feeds[1], "Gone", source_feed_keys(conn, "Gone", feeds)))
        conn.execute("INSERT INTO pnit_source_sites (source, url) VALUES ('SiteIsFeed', 'https://site.example/rss')")
        site_feeds = [Feed("https://site.example/rss", "", "", ()), Feed("https://nope.example/", "Nope", "", ())]
        self.assertEqual(source_feed_keys(conn, "SiteIsFeed", site_feeds), {"https://site.example/rss"})

        counts = delete_source_rows(conn, "Gone", {"https://gone.example/rss", "https://named.example/rss"})
        conn.commit()
        self.assertEqual(counts["pnit_documents"], 1)
        self.assertEqual(counts["pnit_user_likes"], 1)
        self.assertEqual(counts["pnit_story_entities"], 1)
        self.assertEqual(counts["pnit_feed_status"], 2)
        self.assertEqual(counts["pnit_feed_sizes"], 2)
        self.assertEqual([r["id"] for r in conn.execute("SELECT id FROM pnit_documents")], ["s1"])
        self.assertEqual(conn.execute("SELECT story FROM pnit_user_likes").fetchone()["story"], "s1")
        self.assertEqual(conn.execute("SELECT story FROM pnit_story_entities").fetchone()["story"], "s1")
        self.assertEqual(conn.execute("SELECT story FROM pnit_story_labels").fetchone()["story"], "s1")
        self.assertEqual(conn.execute("SELECT story FROM pnit_enriched").fetchone()["story"], "s1")
        self.assertIsNone(conn.execute("SELECT 1 FROM pnit_story_mentions").fetchone())
        self.assertIsNone(conn.execute("SELECT 1 FROM pnit_enrich_claims").fetchone())
        self.assertEqual(conn.execute("SELECT entity FROM pnit_entities").fetchone()["entity"], "Q1")
        self.assertEqual(
            [r["source"] for r in conn.execute("SELECT source FROM pnit_source_languages")], ["Stay"])
        self.assertEqual(conn.execute("SELECT source FROM pnit_source_sites WHERE source = 'Stay'").fetchone()["source"], "Stay")
        self.assertIsNone(conn.execute("SELECT 1 FROM pnit_source_about WHERE source = 'Gone'").fetchone())
        self.assertIsNone(conn.execute("SELECT 1 FROM pnit_source_labels WHERE source = 'Gone'").fetchone())
        self.assertEqual(
            sorted(r["feed"] for r in conn.execute("SELECT feed FROM pnit_feed_status")), ["https://stay.example/rss"])
        self.assertEqual(
            sorted(r["feed"] for r in conn.execute("SELECT feed FROM pnit_feed_sizes")), ["https://stay.example/rss"])
        left = conn.execute(
            "SELECT COUNT(*) AS n FROM (SELECT DISTINCT username, rule, clause FROM pnit_rule_literals"
            " WHERE kind = 'source' AND value = ?) t", ("Gone",)).fetchone()["n"]
        self.assertEqual(left, 2)
        self.assertEqual(conn.execute("SELECT source FROM pnit_user_paid").fetchone()["source"], "Gone")
        self.assertEqual(conn.execute("SELECT source FROM pnit_starters_given").fetchone()["source"], "Gone")
        self.assertEqual(conn.execute("SELECT source FROM pnit_user_sources").fetchone()["source"], "Gone")


class FetchUrlTest(unittest.TestCase):
    """fetch_url against a local server: a gzipped body (sent though not asked for) comes back decompressed."""

    BODY = b"<rss><channel><title>One</title></channel></rss>"

    def _serve(self, gzipped: bool) -> str:
        body = gzip.compress(self.BODY) if gzipped else self.BODY

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(200)
                self.send_header("Content-Type", "application/rss+xml")
                if gzipped:
                    self.send_header("Content-Encoding", "gzip")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return f"http://127.0.0.1:{server.server_port}/feed"

    def test_gzipped_body_is_decompressed(self):
        self.assertEqual(fetch_url(self._serve(gzipped=True)), self.BODY)

    def test_plain_body_unchanged(self):
        self.assertEqual(fetch_url(self._serve(gzipped=False)), self.BODY)


if __name__ == "__main__":
    unittest.main()

import email.message
import gzip
import hashlib
import io
import os
import re
import sys
import tempfile
import time
import unittest
import unittest.mock
import urllib.error

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import enricher  # noqa: F401 - puts pnit on the path
import pnit
from pnitlib.analysis import entity_labels, entity_links, store_entities, story_entities
from pnitlib.articles import store_translation, stored_translation, translations_to_enrich
from pnitlib.enrich import claim_stories, mark_enriched
from pnitlib.fetching import acquire_fetch_lock
from pnitlib.migrations import connect
from pnitlib.model import Document
from pnitlib.stories import query_documents, store_documents
import pnitlib.enrich
import pnitlib.migrations
from enricher import __main__ as cli
from entities import names, resolve
from enricher import benchmark, build, report


def dump(table, columns, rows):
    """A mysqldump of a table, as the lines build reads, one row per line like Wikimedia's."""
    lines = [f"CREATE TABLE `{table}` (", *[f"  `{c}` int NOT NULL," for c in columns], ") ENGINE=InnoDB;",
             f"INSERT INTO `{table}` VALUES"]
    lines += [f"({row})," for row in rows[:-1]] + [f"({rows[-1]});"]
    return [line.encode("utf-8") + b"\n" for line in lines]


# A tiny wiki: Putin (with a redirect), Delhi, a disambiguation page, a talk page.
DUMPS = {
    "page_props": dump("page_props", ["pp_page", "pp_propname", "pp_value", "pp_sortkey"], [
        "1,'wikibase_item','Q7747',NULL", "2,'wikibase_item','Q1353',NULL", "3,'wikibase_item','Q999',NULL",
        "3,'disambiguation','',NULL", "4,'page_image_free','x\\'\\\\y',NULL", "5,'wikibase_item','Q5',NULL"]),
    "page": dump("page", ["page_id", "page_namespace", "page_title", "page_is_redirect"], [
        "1,0,'Vladimir_Putin',0", "2,0,'Delhi',0", "3,0,'Mercury',0", "4,0,'Putin',1", "5,1,'Delhi',0",
        "6,0,'V._Putin',1", "7,0,'Nowhere',1"]),
    "redirect": dump("redirect", ["rd_from", "rd_namespace", "rd_title", "rd_interwiki", "rd_fragment"], [
        "4,0,'Vladimir_Putin','',NULL", "6,0,'Vladimir_Putin',NULL,NULL", "7,0,'Missing_page','',NULL"]),
}


def dump_lines(wiki, table):
    lines = DUMPS[table]
    if wiki == "ru" and table == "page":  # the Russian wiki: Путин and Дели
        lines = dump("page", ["page_id", "page_namespace", "page_title", "page_is_redirect"], [
            "1,0,'Путин,_Владимир_Владимирович',0", "2,0,'Дели',0", "4,0,'Путин',1"])
    if wiki == "ru" and table == "redirect":
        lines = dump("redirect", ["rd_from", "rd_namespace", "rd_title", "rd_interwiki", "rd_fragment"], [
            "4,0,'Путин,_Владимир_Владимирович','',NULL"])
    return gzip.compress(b"".join(lines), mtime=0)


class FakeWikimedia:
    """find and fetch for build: the dumps above, for wikis other than xx."""

    def __init__(self):
        self.fetched = []

    def find(self, wiki, table, dumps_dir):
        if wiki == "xx":
            return None
        return build.Dump(wiki, table, len(dump_lines(wiki, table)), "20261107000000", dumps_dir)

    def fetch(self, d, progress):
        self.fetched.append((d.wiki, d.table))
        data = dump_lines(d.wiki, d.table)
        with open(d.path, "wb") as f:
            f.write(data)
        progress(len(data))


def run_build(path, wikis, dumps_dir, wikimedia, rebuild=False):
    with unittest.mock.patch("sys.stdout", io.StringIO()) as out, unittest.mock.patch("sys.stderr", io.StringIO()):
        code = build.build(path, list(wikis), dumps_dir, 2, 2, True, wikimedia.find, wikimedia.fetch, rebuild=rebuild)
    return code, out.getvalue()


def built_names(tmp, wikis=("en", "ru")):
    path = os.path.join(tmp, "names")
    run_build(path, wikis, os.path.join(tmp, "dumps"), FakeWikimedia())
    return path


class ParseTest(unittest.TestCase):
    def test_takes_the_columns_needed_from_the_rows_wanted(self):
        self.assertEqual(list(build.parse(DUMPS["page"], "page")), [
            (b"1", b"Vladimir_Putin", b"0"), (b"2", b"Delhi", b"0"), (b"3", b"Mercury", b"0"), (b"4", b"Putin", b"1"),
            (b"6", b"V._Putin", b"1"), (b"7", b"Nowhere", b"1")])  # not page 5: another namespace
        self.assertEqual([r[:2] for r in build.parse(DUMPS["page_props"], "page_props")],
                         [(b"1", b"wikibase_item"), (b"2", b"wikibase_item"), (b"3", b"wikibase_item"),
                          (b"3", b"disambiguation"), (b"5", b"wikibase_item")])
        self.assertEqual(len(list(build.parse(DUMPS["redirect"], "redirect"))), 3)

    def test_escapes_several_rows_to_a_line_and_binary(self):
        lines = dump("page", ["page_id", "page_namespace", "page_title", "page_is_redirect"], ["1,0,'it\\'s_\\\\',0"])
        lines.append(b"INSERT INTO `page` VALUES (3,0,'x),(y',0,0),(4,0,'\xd0\x9f\\n',1,\x00\xff);\n")
        rows = list(build.parse(lines, "page"))
        self.assertEqual(build.text(rows[0][1]), "it's_\\")
        self.assertEqual([build.text(r[1]) for r in rows[1:]], ["x),(y", "П\n"])

    def test_a_changed_format_is_an_error(self):
        with self.assertRaises(ValueError):
            list(build.parse(dump("page", ["page_id", "page_title"], ["1,'X'"]), "page"))


class DownloadTest(unittest.TestCase):
    def test_resumes_a_partial_file_and_replaces_older_dumps(self):
        data = dump_lines("en", "page")
        with tempfile.TemporaryDirectory() as tmp:
            d = build.Dump("en", "page", len(data), "20261107000000", tmp)
            with open(d.path + ".part", "wb") as f:
                f.write(data[:10])
            old = os.path.join(tmp, "enwiki-page-20261001000000.sql.gz")
            open(old, "wb").close()
            resp = io.BytesIO(data[10:])
            resp.status = 206
            seen = []
            with unittest.mock.patch.object(build.urllib.request, "urlopen", return_value=resp) as urlopen:
                build.download(d, seen.append)
            request = urlopen.call_args[0][0]
            self.assertEqual(request.get_header("Range"), "bytes=10-")
            self.assertIn("pnit-enricher", request.get_header("User-agent"))
            self.assertEqual(sum(seen), len(data))
            self.assertTrue(d.cached())
            self.assertFalse(os.path.exists(old))
            self.assertEqual(sorted(os.listdir(tmp)), [os.path.basename(d.path)])


    def test_stops_when_interrupted_and_keeps_the_partial_file(self):
        data = dump_lines("en", "page")
        with tempfile.TemporaryDirectory() as tmp:
            d = build.Dump("en", "page", len(data), "20261107000000", tmp)
            resp = io.BytesIO(data)
            resp.status = 200
            build._STOP.set()
            try:
                with unittest.mock.patch.object(build.urllib.request, "urlopen", return_value=resp), \
                        self.assertRaises(build.Stopped):
                    build.download(d, lambda n: None)
            finally:
                build._STOP.clear()
            self.assertTrue(os.path.exists(d.path + ".part"))
            self.assertFalse(d.cached())


class RequestTest(unittest.TestCase):
    def busy(self, code, retry_after=None):
        headers = email.message.Message()
        if retry_after is not None:
            headers["Retry-After"] = retry_after
        return urllib.error.HTTPError("https://dumps.example/x", code, "busy", headers, None)

    def test_waits_and_retries_when_wikimedia_is_busy(self):
        resp = io.BytesIO(b"")
        with unittest.mock.patch.object(build.urllib.request, "urlopen",
                                        side_effect=[self.busy(429, "3"), self.busy(503), resp]) as urlopen, \
                unittest.mock.patch.object(build.time, "sleep") as sleep:
            self.assertIs(build._request("https://dumps.example/x", "HEAD"), resp)
        self.assertEqual(urlopen.call_count, 3)
        self.assertEqual([c.args[0] for c in sleep.call_args_list], [3, build.RETRY_WAIT * 2])

    def test_gives_up_after_its_tries_and_does_not_retry_other_errors(self):
        with unittest.mock.patch.object(build.urllib.request, "urlopen", side_effect=self.busy(429)) as urlopen, \
                unittest.mock.patch.object(build.time, "sleep"), self.assertRaises(urllib.error.HTTPError):
            build._request("https://dumps.example/x")
        self.assertEqual(urlopen.call_count, build.RETRIES)
        with unittest.mock.patch.object(build.urllib.request, "urlopen", side_effect=self.busy(404)) as urlopen, \
                self.assertRaises(urllib.error.HTTPError):
            build._request("https://dumps.example/x")
        self.assertEqual(urlopen.call_count, 1)


class FakeServers:
    """urlopen for downloads: url -> (data, Last-Modified), and Wikimedia's SHA-1 list; records the GETs."""

    MODIFIED = "Sat, 07 Nov 2026 19:27:02 GMT"

    def __init__(self, files, sha1s=""):
        self.files, self.sha1s, self.gets = files, sha1s, []

    def __call__(self, request, timeout=None):
        url = request.full_url
        if url.endswith("-sha1sums.txt"):
            return io.BytesIO(self.sha1s.encode())
        if url not in self.files:
            raise urllib.error.HTTPError(url, 404, "Not Found", email.message.Message(), None)
        data, modified = self.files[url]
        if request.get_method() == "HEAD":
            resp = io.BytesIO(b"")
            resp.headers = {"Content-Length": str(len(data)), "Last-Modified": modified}
            return resp
        self.gets.append(url)
        resp = io.BytesIO(data)
        resp.status = 200
        return resp


class SourcesTest(unittest.TestCase):
    ACCUM = "https://mirror.accum.se/mirror/wikimedia.org/dumps/enwiki/20261101/enwiki-20261101-page.sql.gz"
    YOURORG = "https://dumps.wikimedia.your.org/enwiki/20261101/enwiki-20261101-page.sql.gz"
    WIKIMEDIA = "https://dumps.wikimedia.org/enwiki/latest/enwiki-latest-page.sql.gz"

    def setUp(self):
        build._SHA1S.clear()
        self.addCleanup(build._SHA1S.clear)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.data = dump_lines("en", "page")
        self.dump = build.Dump("en", "page", len(self.data), "20261107192702", tmp.name, run="20261101")
        self.sha1 = f"{hashlib.sha1(self.data).hexdigest()}  enwiki-20261101-page.sql.gz\n"

    def download(self, servers):
        seen = []
        with unittest.mock.patch.object(build.urllib.request, "urlopen", side_effect=servers):
            build.download(self.dump, seen.append)
        self.assertTrue(self.dump.cached())
        self.assertEqual(sum(seen), len(self.data))

    def test_downloads_from_the_first_mirror_with_wikimedias_copy(self):
        servers = FakeServers({self.ACCUM: (self.data, FakeServers.MODIFIED),
                               self.WIKIMEDIA: (self.data, FakeServers.MODIFIED)}, self.sha1)
        self.download(servers)
        self.assertEqual(servers.gets, [self.ACCUM])

    def test_skips_a_mirror_without_it_or_with_another_copy(self):
        servers = FakeServers({self.ACCUM: (self.data, "Sun, 01 Nov 2026 00:00:00 GMT"),  # an older dump
                               self.YOURORG: (self.data, FakeServers.MODIFIED),
                               self.WIKIMEDIA: (self.data, FakeServers.MODIFIED)}, self.sha1)
        self.download(servers)
        self.assertEqual(servers.gets, [self.YOURORG])

    def test_a_copy_without_wikimedias_sha1_goes_and_the_next_source_is_tried(self):
        bad = self.data[:-1] + b"?"
        servers = FakeServers({self.ACCUM: (bad, FakeServers.MODIFIED),
                               self.WIKIMEDIA: (self.data, FakeServers.MODIFIED)}, self.sha1)
        self.download(servers)
        self.assertEqual(servers.gets, [self.ACCUM, self.WIKIMEDIA])
        with open(self.dump.path, "rb") as f:
            self.assertEqual(f.read(), self.data)

    def test_without_a_run_only_wikimedia(self):
        self.dump.run = ""
        servers = FakeServers({self.ACCUM: (self.data, FakeServers.MODIFIED),
                               self.WIKIMEDIA: (self.data, FakeServers.MODIFIED)})
        self.download(servers)
        self.assertEqual(servers.gets, [self.WIKIMEDIA])

    def test_fails_when_no_source_has_it(self):
        servers = FakeServers({self.WIKIMEDIA: (self.data[:-1] + b"?", FakeServers.MODIFIED)}, self.sha1)
        with unittest.mock.patch.object(build.urllib.request, "urlopen", side_effect=servers), \
                self.assertRaisesRegex(OSError, "SHA-1"):
            build.download(self.dump, lambda n: None)
        self.assertFalse(os.path.exists(self.dump.path + ".part"))

    def test_finds_the_run_in_wikimedias_feed(self):
        feed = b"<rss><channel><link>http://download.wikimedia.org/enwiki/20261101</link></channel></rss>"

        def urlopen(request, timeout=None):
            if request.full_url.endswith("-rss.xml"):
                return io.BytesIO(feed)
            resp = io.BytesIO(b"")
            resp.headers = {"Content-Length": "42", "Last-Modified": FakeServers.MODIFIED}
            return resp
        with unittest.mock.patch.object(build.urllib.request, "urlopen", side_effect=urlopen):
            d = build.find_dump("en", "page", "/tmp")
        self.assertEqual((d.size, d.modified, d.run), (42, "20261107192702", "20261101"))


class BuildTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = tmp.name
        self.path = os.path.join(tmp.name, "names")
        self.wikimedia = FakeWikimedia()
        self.code, self.out = run_build(self.path, ("en", "ru", "xx"), os.path.join(tmp.name, "dumps"), self.wikimedia)
        self.names = resolve.Names(self.path)
        self.addCleanup(self.names.close)

    def test_articles_and_redirects_name_items(self):
        self.assertEqual(self.code, 0)
        self.assertEqual(self.names.resolve("en", "Vladimir Putin"), "Q7747")
        self.assertEqual(self.names.resolve("en", "putin"), "Q7747")  # a redirect
        self.assertEqual(self.names.resolve("en", "V. Putin"), "Q7747")
        self.assertEqual(self.names.resolve("ru", "Путин"), "Q7747")
        self.assertEqual(self.names.resolve("en", "Delhi"), "Q1353")

    def test_leaves_out_disambiguation_other_namespaces_and_broken_redirects(self):
        self.assertEqual(self.names.resolve("en", "Mercury"), "")
        self.assertEqual(self.names.resolve("en", "Nowhere"), "")
        self.assertEqual(self.names._conn("en").execute("SELECT COUNT(*) FROM names WHERE entity = 'Q5'").fetchone()[0], 0)
        self.assertEqual(sorted(os.listdir(self.path)), ["en.db", "ru.db"])  # a file per language
        self.assertEqual(os.listdir(os.path.join(self.tmp, "dumps", "staging")), [])

    def test_records_languages_built_skips_missing_wikis_and_shows_progress(self):
        self.assertEqual(self.names.languages(), ["en", "ru"])
        self.assertIn("2 wikis, 6 dumps", self.out)
        self.assertRegex(self.out, r"  ru: 3 names in [\d.]+s \([12] of 2 wikis done\)")  # in parallel: either order
        self.assertIn("Built 2 of 2 wikis.", self.out)

    def test_report_of_languages(self):
        dumps_dir = os.path.join(self.tmp, "dumps")
        open(os.path.join(dumps_dir, "dewiki-page-20261107000000.sql.gz.part"), "wb").write(b"x" * 10)
        rows = {r["language"]: r for r in report.report(self.path, dumps_dir, ["en", "fr"])}
        self.assertEqual(rows["en"]["names"], 4)
        self.assertEqual(rows["en"]["entities"], 2)
        self.assertEqual(rows["en"]["dumps"], sum(len(dump_lines("en", t)) for t in build.TABLES))
        self.assertTrue(rows["en"]["status"].endswith(", up to date"))
        self.assertGreater(rows["en"]["seconds"], 0)
        self.assertEqual(sorted(rows["en"]["stages"]), ["download", "fill", "merge", "parse", "sort"])
        with unittest.mock.patch("sys.stdout", io.StringIO()) as out:
            report.print_report(self.path, dumps_dir, [], verbose=True)
        self.assertRegex(out.getvalue().splitlines()[0], r"took +download +parse +fill +sort +merge  status$")
        self.assertEqual((rows["de"]["partial"], rows["de"]["status"]), (10, "downloading 1 of 3"))
        stage_dir = os.path.join(dumps_dir, "staging")
        open(os.path.join(dumps_dir, "dewiki-redirect-20261107000000.sql.gz"), "wb").write(b"x" * 10)  # waiting
        open(os.path.join(stage_dir, "de-page_props.db"), "wb").close()
        open(os.path.join(stage_dir, "de-page_props.db.progress"), "w").write("5 10\n")
        later = {r["language"]: r for r in report.report(self.path, dumps_dir, [])}
        self.assertEqual(later["de"]["status"], "downloading 1 of 3, parsing 25%")
        open(os.path.join(stage_dir, "de-page_props.db.indexing"), "w").close()
        later = {r["language"]: r for r in report.report(self.path, dumps_dir, [])}
        self.assertEqual(later["de"]["status"], "downloading 1 of 3, parsing 25%, indexing")
        open(os.path.join(stage_dir, "de-names.db"), "wb").close()
        later = {r["language"]: r for r in report.report(self.path, dumps_dir, [])}
        self.assertEqual(later["de"]["status"], "downloading 1 of 3, filling")
        open(os.path.join(stage_dir, "de-names.db.sorting"), "w").close()
        sorting = {r["language"]: r for r in report.report(self.path, dumps_dir, [])}
        self.assertEqual((sorting["de"]["status"], sorting["de"]["pipeline"]),
                         ("downloading 1 of 3, sorting", ["current", "done", "done", "current", "future"]))
        os.remove(os.path.join(stage_dir, "de-names.db.sorting"))
        self.assertEqual(later["de"]["pipeline"], ["current", "done", "current", "future", "future"])
        self.assertEqual(rows["en"]["pipeline"], ["done", "done", "done", "done", "done"])
        self.assertEqual(rows["fr"]["pipeline"], ["future", "future", "future", "future", "future"])
        self.assertEqual(report.boxes(["done", "current", "future"], False), "#>.")
        self.assertEqual(report.boxes(["done"], True), "\033[32m■\033[0m")
        self.assertEqual(rows["fr"]["status"], "not started")
        with unittest.mock.patch("sys.stdout", io.StringIO()) as out:
            report.print_report(self.path, dumps_dir, ["en"])
        self.assertIn("3 languages, 2 built: 7 names.", out.getvalue())
        self.assertIn("Pipeline: download > parse > fill > sort > merge; # done > current . future.", out.getvalue())

    def test_colour_on_a_terminal_or_when_forced_never_with_no_color(self):
        for env, tty, colour in [({}, True, True), ({}, False, False), ({"FORCE_COLOR": "1"}, False, True),
                                 ({"NO_COLOR": "1", "FORCE_COLOR": "1"}, True, False)]:
            with unittest.mock.patch.dict(os.environ, env, clear=True), \
                    unittest.mock.patch.object(report.sys.stdout, "isatty", return_value=tty):
                self.assertEqual(report._colour(), colour, env)

    def test_report_sorts_by_column(self):
        dumps_dir = os.path.join(self.tmp, "dumps")
        open(os.path.join(dumps_dir, "dewiki-page-20261107000000.sql.gz.part"), "wb").write(b"x" * 10)
        rows = report.report(self.path, dumps_dir, ["fr"])

        def order(column):
            return [r["language"] for r in report.sort_rows(rows, column)]
        self.assertEqual(order("lang"), ["de", "en", "fr", "ru"])
        self.assertEqual(order("names"), ["en", "ru", "de", "fr"])  # 4, 3, then no names, alphabetically
        self.assertEqual(order("status"), ["fr", "de", "en", "ru"])  # not started, downloading, built and up to date
        self.assertEqual(order("partial")[0], "de")

    def test_a_language_file_carries_how_it_was_built(self):
        info = resolve.build_info(resolve.language_path(self.path, "ru"))
        self.assertEqual((info["names"], info["entities"]), (3, 2))
        self.assertTrue(info["sha256"])
        self.assertEqual(sorted(info["stages"]), ["download", "fill", "merge", "parse", "sort"])

    def test_imports_a_names_db_from_before_per_language_files(self):
        old = os.path.join(self.tmp, "old-names.db")
        conn = build.sqlite3.connect(old)
        conn.executescript("""
            CREATE TABLE names (language TEXT, name TEXT, entity TEXT, title TEXT, PRIMARY KEY (language, name));
            CREATE TABLE names_built (language TEXT PRIMARY KEY, names INTEGER, built_at INTEGER);
            CREATE TABLE names_runs (language TEXT PRIMARY KEY, sha256 TEXT, seconds REAL);
            INSERT INTO names VALUES ('de', 'delhi', 'Q1353', 'Delhi'), ('de', 'putin', 'Q7747', 'Wladimir_Putin'),
                                     ('ru', 'путин', 'Q7747', 'X');
            INSERT INTO names_built VALUES ('de', 2, 1700000000), ('ru', 1, 1700000000);
            INSERT INTO names_runs VALUES ('de', 'abc', 12.5);""")
        conn.commit()
        conn.close()
        with unittest.mock.patch("sys.stdout", io.StringIO()) as out:
            self.assertEqual(build.import_names_db(old, self.path), 0)
        self.assertIn("ru (2 of 2): already in", out.getvalue())  # this build's ru is left alone
        names_ = resolve.Names(self.path)
        self.assertEqual(names_.resolve("de", "Putin"), "Q7747")
        self.assertEqual(names_.article("Q7747", ["de"]), ("Wladimir Putin", "https://de.wikipedia.org/wiki/Wladimir_Putin"))
        names_.close()
        info = resolve.build_info(resolve.language_path(self.path, "de"))
        self.assertEqual((info["names"], info["entities"], info["sha256"], info["seconds"]), (2, 2, "abc", 12.5))

    def test_reuses_parses_and_fills_an_interrupted_build_finished(self):
        dumps_dir = os.path.join(self.tmp, "dumps")
        stage_dir = os.path.join(dumps_dir, "staging")
        d = {t: self.wikimedia.find("en", t, dumps_dir) for t in build.TABLES}
        stages = {t: os.path.join(stage_dir, f"en-{t}.db") for t in build.TABLES}
        for t in build.TABLES:
            build.parse_dump(d[t].path, t, stages[t])
        _code, out = run_build(self.path, ["en"], dumps_dir, self.wikimedia, rebuild=True)
        self.assertEqual(out.count("already parsed"), 3)
        self.assertEqual(self.names.resolve("en", "putin"), "Q7747")
        self.assertEqual(os.listdir(stage_dir), [])
        for t in build.TABLES:
            build.parse_dump(d[t].path, t, stages[t])
        build.fill_names("en", stages, os.path.join(stage_dir, "en-names.db"),
                         "\n".join([build.FILL_VERSION, *(os.path.basename(d[t].path) for t in build.TABLES)]))
        rows = {r["language"]: r for r in report.report(self.path, dumps_dir, [])}
        self.assertEqual((rows["en"]["status"], rows["en"]["pipeline"]), ("filled, not merged", ["done", "done", "done", "done", "future"]))
        open(os.path.join(stage_dir, "en-names.db.merging"), "w").close()
        rows = {r["language"]: r for r in report.report(self.path, dumps_dir, [])}
        self.assertEqual((rows["en"]["status"], rows["en"]["pipeline"]), ("merging", ["done", "done", "done", "done", "current"]))
        os.remove(os.path.join(stage_dir, "en-names.db.merging"))
        _code, out = run_build(self.path, ["en"], dumps_dir, self.wikimedia, rebuild=True)
        self.assertIn("names already filled", out)
        self.assertRegex(out, r"en: 4 names in")
        self.assertEqual(os.listdir(stage_dir), [])

    def test_an_interrupted_fill_resumes_where_it_stopped(self):
        dumps_dir = os.path.join(self.tmp, "dumps")
        stage_dir = os.path.join(dumps_dir, "staging")
        d = {t: self.wikimedia.find("en", t, dumps_dir) for t in build.TABLES}
        stages = {t: os.path.join(stage_dir, f"en-{t}.db") for t in build.TABLES}
        for t in build.TABLES:
            build.parse_dump(d[t].path, t, stages[t])
        out = os.path.join(stage_dir, "en-names.db")
        source = "\n".join(os.path.basename(d[t].path) for t in build.TABLES)
        real, calls = build.write_progress, []

        def interrupt_after_two(path, done, total):
            calls.append(done)
            real(path, done, total)
            if len(calls) == 2:
                raise KeyboardInterrupt
        with unittest.mock.patch.object(build, "FILL_IDS", 1), \
                unittest.mock.patch.object(build, "write_progress", interrupt_after_two), \
                self.assertRaises(KeyboardInterrupt):
            build.fill_names("en", stages, out, source)
        rows = {r["language"]: r for r in report.report(self.path, dumps_dir, [])}
        self.assertEqual(rows["en"]["status"], "filling 18%")  # 2 of 11 page ids: articles 1-7, redirects 4-7
        with unittest.mock.patch.object(build, "FILL_IDS", 1), \
                unittest.mock.patch.object(build, "write_progress", lambda p, done, t: calls.append(done)):
            self.assertEqual(build.fill_names("en", stages, out, source)[:2], (4, 2))
        self.assertEqual(calls[2], 3)  # went on from the third page id
        with unittest.mock.patch.object(build, "write_progress", lambda *a: None):
            self.assertEqual(build.fill_names("en", stages, out, "other dumps")[:2], (4, 2))  # not reused: started over

    def test_a_finished_parse_of_other_dumps_is_not_reused(self):
        dumps_dir = os.path.join(self.tmp, "dumps")
        stage = os.path.join(dumps_dir, "staging", "en-page.db")
        build.parse_dump(self.wikimedia.find("en", "page", dumps_dir).path, "page", stage)
        self.assertIsNotNone(build.finished(stage, "enwiki-page-20261107000000.sql.gz"))
        self.assertIsNone(build.finished(stage, "enwiki-page-20261201000000.sql.gz"))

    def test_skips_a_language_built_from_the_same_dumps_unless_rebuild(self):
        self.wikimedia.fetched.clear()
        _code, out = run_build(self.path, ["en", "ru"], os.path.join(self.tmp, "dumps"), self.wikimedia)
        self.assertEqual(self.wikimedia.fetched, [])  # all cached
        self.assertIn("  en: up to date", out)
        self.assertIn("0 wikis, 0 dumps", out)
        _code, out = run_build(self.path, ["en"], os.path.join(self.tmp, "dumps"), self.wikimedia, rebuild=True)
        self.assertRegex(out, r"  en: 4 names in [\d.]+s \(1 of 1 wikis done\)")
        self.assertEqual(self.wikimedia.fetched, [])
        dumps_dir = os.path.join(self.tmp, "dumps")
        self.assertEqual(sorted(f for f in os.listdir(dumps_dir) if f.endswith(".sha256"))[:1],
                         ["enwiki-page-20261107000000.sql.gz.sha256"])

    def test_reuses_downloaded_dumps_and_rebuilds_a_language_whose_dumps_changed(self):
        self.wikimedia.fetched.clear()
        before = dict(DUMPS)
        try:
            DUMPS["page"] = dump("page", ["page_id", "page_namespace", "page_title", "page_is_redirect"], ["2,0,'Delhi',0"])
            DUMPS["redirect"] = dump("redirect", ["rd_from", "rd_namespace", "rd_title", "rd_interwiki", "rd_fragment"],
                                     ["9,0,'Delhi','',NULL"])
            run_build(self.path, ["en"], os.path.join(self.tmp, "dumps"), self.wikimedia)
        finally:
            DUMPS.update(before)
        self.assertEqual(sorted(self.wikimedia.fetched), [("en", "page"), ("en", "redirect")])  # their size changed
        self.assertEqual(self.names.resolve("en", "Vladimir Putin"), "")
        self.assertEqual(self.names.resolve("en", "Delhi"), "Q1353")
        self.assertEqual(self.names.resolve("ru", "Путин"), "Q7747")  # other languages untouched


class ResolveTest(unittest.TestCase):
    def test_normalize_and_wiki_of(self):
        self.assertEqual(resolve.normalize("  New_York   City "), "new york city")
        self.assertEqual([resolve.wiki_of(x) for x in ["pt-BR", "", "zh_Hant", "EN"]], ["pt", "en", "zh", "en"])

    def test_lookups_are_remembered(self):
        with tempfile.TemporaryDirectory() as tmp:
            names_ = resolve.Names(built_names(tmp))
            first = names_.resolve("en", "Putin")
            names_.conns["en"].close()  # a second lookup of the same name doesn't touch the file
            self.assertEqual(names_.resolve("en", "Putin"), first)
            names_.close()

    def test_article_prefers_the_first_wiki_with_one(self):
        with tempfile.TemporaryDirectory() as tmp:
            names_ = resolve.Names(built_names(tmp))
            self.assertEqual(names_.article("Q7747", ["en", "ru"]),
                             ("Vladimir Putin", "https://en.wikipedia.org/wiki/Vladimir_Putin"))
            self.assertEqual(names_.article("Q1353", ["de", "ru"]),
                             ("Дели", "https://ru.wikipedia.org/wiki/%D0%94%D0%B5%D0%BB%D0%B8"))
            self.assertIsNone(names_.article("Q42", ["en"]))
            names_.close()


class CandidatesTest(unittest.TestCase):
    def test_names_in_cased_scripts(self):
        self.assertEqual(names.entity_candidates("Vladimir Putin meets Narendra Modi in New Delhi"),
                         ["Vladimir Putin", "Narendra Modi", "New Delhi"])
        self.assertEqual(names.entity_candidates("Путин встретился с Моди в Дели"), ["Путин", "Моди", "Дели"])

    def test_particles_stopwords_and_sentences(self):
        self.assertEqual(names.entity_candidates("The Bank of England said. Then Ursula von der Leyen spoke"),
                         ["Bank of England", "Ursula von der Leyen"])

    def test_title_case_headline_is_not_a_name(self):
        self.assertEqual(names.entity_candidates("Man Arrested After Long Police Chase"), [])

    def test_caseless_script_yields_nothing(self):
        self.assertEqual(names.entity_candidates("بوتين يلتقي مودي في دلهي"), [])

    def test_common_words(self):
        self.assertIn("police", names.common_words(["the police said", "Police Chief"]))
        self.assertNotIn("Putin", names.common_words(["Putin said"]))


class Span:
    def __init__(self, text, label, start=0):
        self.text, self.label_, self.start_char = text, label, start


class FakeNlp:
    """spaCy's pipe(): tags the words in `tags` (word -> label)."""

    def __init__(self, tags):
        self.tags = tags

    def pipe(self, texts, batch_size):
        for t in texts:
            yield type("Doc", (), {"ents": sorted((Span(w, self.tags[w], m.start()) for w in self.tags for m in re.finditer(re.escape(w), t)),
                                                  key=lambda s: s.start_char)})()


class FinderTest(unittest.TestCase):
    def test_tagged_names_else_capitalised_runs(self):
        finder = names.Finder({"en": {"police"}}, FakeNlp({"Putin": "PER", "Delhi": "LOC", "Monday": "DATE"}))
        self.assertEqual(finder.names([("Putin visits Delhi on Monday", "en"), ("Police close Main Street", "en")]),
                         [[("Putin", "PER"), ("Delhi", "LOC")], [("Main Street", "")]])  # one-word "Police" is ordinary

    def test_mentions_where_they_are(self):
        finder = names.Finder({"en": set()}, FakeNlp({"Putin": "PER"}))
        self.assertEqual(finder.mentions([("Putin met Putin", "en"), ("Rain in Main Street. Main Street again", "en")]),
                         [[("Putin", "PER", 0, 5), ("Putin", "PER", 10, 15)],
                          [("Rain", "", 0, 4), ("Main Street", "", 8, 19), ("Main Street", "", 21, 32)]])

    def test_the_real_model_tags_names(self):
        try:
            import spacy  # noqa: F401
        except ImportError:
            self.skipTest("spaCy isn't installed")
        found = dict(names.Finder({}).names([("Vladimir Putin met Narendra Modi in New Delhi.", "en")])[0])
        self.assertIn("Vladimir Putin", found)
        self.assertEqual(found["Vladimir Putin"], "PER")
        self.assertIn("New Delhi", found)
        self.assertEqual(found["New Delhi"], "LOC")


class FakeLemmatizer:
    """A spaCy pipeline that only lemmatizes, from forms (word -> lemma)."""

    def __init__(self, forms):
        self.forms = forms

    def __call__(self, text):
        words = text.split(" ")
        return [type("Token", (), {"lemma_": self.forms.get(w, w), "whitespace_": " " if i < len(words) - 1 else ""})()
                for i, w in enumerate(words)]


class FakeGliner:
    """GLiNER's inference(): tags the words in `tags` (word -> GLiNER label) in each chunk; records the chunks."""

    def __init__(self, tags):
        self.tags, self.chunks = tags, []

    def inference(self, chunks, labels, threshold, batch_size=8):
        self.chunks += chunks
        return [[{"start": m.start(), "end": m.end(), "text": w, "label": label, "score": 0.9}
                 for w, label in self.tags.items() for m in re.finditer(re.escape(w), c)] for c in chunks]


class GlinerFinderTest(unittest.TestCase):
    def test_windows_keep_their_offsets_and_end_at_a_sentence(self):
        from entities import gliner_names
        text = " ".join(f"Sentence {i} is about Paris." for i in range(200))
        ws = gliner_names.windows(text)
        self.assertGreater(len(ws), 1)
        self.assertEqual("".join(w for _, w in ws), text)
        for offset, w in ws:
            self.assertEqual(text[offset:offset + len(w)], w)
            self.assertLessEqual(len(gliner_names.token_spans(w)), gliner_names.BUDGET)
        self.assertTrue(all(w.rstrip().endswith(".") for _, w in ws))  # cut at a sentence's end
        unspaced = "東京で雨が降った。" * 100
        self.assertTrue(all(len(w) <= gliner_names.WINDOW_UNSPACED for _, w in gliner_names.windows(unspaced)))

    def test_windows_count_gliners_words_so_an_indic_text_is_not_cut_short(self):
        from entities import gliner_names
        hindi = " ".join(f"दिल्ली में बारिश हुई {i}।" for i in range(150))  # each vowel sign a word of GLiNER's
        self.assertTrue(gliner_names.truncated(hindi))  # 1,200 characters were more than 384 of its words
        ws = gliner_names.windows(hindi)
        self.assertEqual("".join(w for _, w in ws), hindi)
        self.assertTrue(all(len(gliner_names.token_spans(w)) <= gliner_names.BUDGET for _, w in ws))
        self.assertTrue(all(w.rstrip().endswith("।") for _, w in ws[:-1]))  # cut at a danda
        nostop = "word " * 2000  # no sentence's end: cut after the last word that fits
        self.assertEqual([len(gliner_names.token_spans(w)) for _, w in gliner_names.windows(nostop, budget=900)],
                         [900, 900, 200])
        self.assertFalse(gliner_names.truncated("Sentence about Paris. " * 50))
        self.assertFalse(gliner_names.truncated("東京で雨が降った。" * 100))  # spaced, a word a character

    def test_counts_with_the_models_own_splitter_and_max_len(self):
        from entities import gliner_names

        class Splitter:
            def __call__(self, text):
                return [(m.group(), *m.span()) for m in gliner_names.TOKEN.finditer(text)]

        model = type("Model", (), {"config": type("C", (), {"max_len": 768})(),
                                   "data_processor": type("P", (), {"words_splitter": Splitter()})()})()
        split, budget = gliner_names._splitter(model)
        self.assertEqual((list(split("ab, c")), budget), ([(0, 2), (2, 3), (4, 5)], 690))
        self.assertEqual(gliner_names._splitter(object()), (gliner_names.token_spans, gliner_names.BUDGET))

    def test_drops_lower_case_names_and_reads_an_unspaced_script_a_character_at_a_time(self):
        from entities import gliner_names
        finder = gliner_names.GlinerFinder({}, FakeGliner({"police": "organization", "Paris": "location", "東 京": "location"}))
        en, ja = "The police in Paris said so.", "今日は東京で雨が降った。"
        found = finder.mentions([(en, "en"), (ja, "ja")])
        self.assertEqual([(n, k) for n, k, *_ in found[0]], [("Paris", "LOC")])  # "police": an ordinary word
        self.assertEqual(found[1], [("東京", "LOC", 3, 5)])
        self.assertEqual(ja[3:5], "東京")
        self.assertTrue(gliner_names.lower_case("government"))
        self.assertFalse(gliner_names.lower_case("de Gaulle"))
        self.assertFalse(gliner_names.lower_case("東京"))  # no case: kept
        ka = "საქართველოს პრეზიდენტი თბილისში."  # Georgian: no capitals in use, so nothing's dropped as lower case
        self.assertFalse(gliner_names.uses_capitals(ka))
        self.assertEqual(gliner_names.GlinerFinder({}, FakeGliner({"თბილისში": "location"})).mentions([(ka, "ka")])[0][0][0], "თბილისში")

    def test_both_finders_names_together_a_span_once(self):
        from entities import gliner_names
        spacy = names.Finder({}, FakeNlp({"Putin": "PER", "Delhi": "LOC"}))
        gliner = gliner_names.GlinerFinder({}, FakeGliner({"Delhi": "location", "Kremlin": "organization"}))
        both = gliner_names.BothFinder(spacy, gliner)
        self.assertEqual(both.names([("Putin left Delhi for the Kremlin.", "en")]),
                         [[("Putin", "PER"), ("Delhi", "LOC"), ("Kremlin", "ORG")]])  # Delhi: both, once

    def test_enrich_finds_names_with_both_else_says_why_it_cant(self):
        from entities import gliner_names
        conn = connect(os.path.join(tempfile.mkdtemp(), "t.db"))
        self.addCleanup(conn.close)
        with unittest.mock.patch("sys.stdout", io.StringIO()), unittest.mock.patch("sys.stderr", io.StringIO()) as err, \
                unittest.mock.patch.object(cli, "gliner_available", lambda: "PyTorch sees no GPU"):
            self.assertIsNone(cli._enrich_finder(conn))  # no GLiNER: not stories half enriched
            self.assertIn("PyTorch sees no GPU", err.getvalue())
            with unittest.mock.patch.dict(os.environ, {"PNIT_NER": "spacy"}):
                self.assertIsInstance(cli._enrich_finder(conn), names.Finder)
        with unittest.mock.patch("sys.stdout", io.StringIO()), unittest.mock.patch.object(cli, "gliner_available", lambda: ""):
            self.assertIsInstance(cli._enrich_finder(conn), gliner_names.BothFinder)

    def test_tags_map_to_kinds_and_back_to_the_whole_text_else_the_fallback(self):
        from entities import gliner_names
        long = "Rain fell. " * 200 + "Putin met people in Delhi."
        model = FakeGliner({"Putin": "person", "Delhi": "location", "met": "verb"})  # verb: not one of its labels
        finder = gliner_names.GlinerFinder({"en": {"police"}}, model)
        found = finder.mentions([(long, "en"), ("Police close Main Street", "en")])
        self.assertEqual([(n, k) for n, k, *_ in found[0]], [("Putin", "PER"), ("Delhi", "LOC")])
        for name, _kind, start, end in found[0]:
            self.assertEqual(long[start:end], name)  # offsets in the whole text, not the window
        self.assertGreater(len(model.chunks), 2)
        self.assertEqual(found[1], [("Main Street", "", 13, 24)])  # nothing tagged: capitalised runs, as Finder


class LemmasTest(unittest.TestCase):
    def test_a_names_dictionary_form_where_there_is_a_model(self):
        loaded = []
        lemmas = cli.Lemmas(lambda model: loaded.append(model) or FakeLemmatizer({"Праге": "прага", "Путина": "путин"}))
        self.assertEqual(lemmas.lemma("Праге", "ru"), "прага")
        self.assertEqual(lemmas.lemma("Путина", "ru-RU"), "путин")
        self.assertEqual(lemmas.lemma("Прага", "ru"), "")  # already its dictionary form
        self.assertEqual(lemmas.lemma("Prague", "en"), "")  # no model for English names
        self.assertEqual(loaded, ["ru_core_news_sm"])  # loaded once

    def test_one_at_a_time_frees_a_language_before_the_next_loads(self):
        loaded = []
        lemmas = cli.Lemmas(lambda model: loaded.append(model) or FakeLemmatizer({}), one_at_a_time=True)
        lemmas.lemma("Праге", "ru")
        lemmas.lemma("Berlins", "de")
        self.assertEqual(lemmas.loaded(), ["de"])  # ru freed
        lemmas.lemma("Москве", "ru")
        self.assertEqual((loaded, lemmas.loaded()), (["ru_core_news_sm", "de_core_news_sm", "ru_core_news_sm"], ["ru"]))

    def test_a_missing_model_means_names_as_written(self):
        def missing(model):
            raise OSError(model)
        with self.assertLogs("pnit.enrich", "WARNING"):
            self.assertEqual(cli.Lemmas(missing).lemma("Праге", "ru"), "")


class EnrichTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        for patch in [unittest.mock.patch.object(pnitlib.migrations, "DB_PATH", os.path.join(tmp.name, "t.db")),
                      unittest.mock.patch.dict(os.environ, {"PNIT_APP_DATABASE_URL": "", "PNIT_FETCH_DATABASE_URL": ""})]:
            patch.start()
            self.addCleanup(patch.stop)
        self.names = resolve.Names(built_names(tmp.name))
        self.addCleanup(self.names.close)
        self.conn = connect()
        self.addCleanup(self.conn.close)
        self.add([("a", "Putin visits Delhi", "en"), ("b", "Путин в Дели", "ru"), ("c", "Rain in the Shire", "en")])
        self.finder = names.Finder({}, FakeNlp({"Putin": "PER", "Delhi": "LOC", "Путин": "PER", "Дели": "LOC",
                                                "Shire": "LOC"}))

    def add(self, stories, when="2026-01-01T00:00:00+00:00"):
        store_documents(self.conn, [Document(
            id=i, source="S", source_type="rss", title=title, body="", author="", published_at=when,
            canonical_url=f"https://x.example/{i}", language=lang) for i, title, lang in stories])

    def enrich(self, limit=500, idle=0.0, run="run1"):
        with unittest.mock.patch("sys.stdout", io.StringIO()) as out:
            code = cli.enrich(self.conn, self.names, self.finder, run, limit, poll=0.0, idle=idle)
        return code, out.getvalue()

    def test_links_entities_across_languages_with_wikipedia(self):
        code, out = self.enrich()
        self.assertEqual(code, 0)
        self.assertEqual(story_entities(self.conn, ["a", "b", "c"]), {"a": {"Q7747", "Q1353"}, "b": {"Q7747", "Q1353"}})
        self.assertIn("Labelling older stories…", out)  # a line for each step before the first pass
        self.assertIn("Enriched 3 stories: 2 entities; 4 of 5 names resolved.", out)
        self.assertIn("Timings over ", out)
        self.assertEqual(entity_labels(self.conn, ["Q7747", "Q1353"]), {"Q7747": "Vladimir Putin", "Q1353": "Delhi"})
        kinds = {r["entity"]: r["kind"] for r in self.conn.execute("SELECT entity, kind FROM pnit_entities")}
        self.assertEqual(kinds, {"Q7747": "PER", "Q1353": "LOC"})
        self.assertEqual(entity_links(self.conn), {"Q7747": "https://en.wikipedia.org/wiki/Vladimir_Putin",
                                                        "Q1353": "https://en.wikipedia.org/wiki/Delhi"})
        self.assertIn("Enriched 0 stories", self.enrich()[1])

    def test_benchmark_times_the_stages_and_writes_nothing(self):
        with unittest.mock.patch("sys.stdout", io.StringIO()) as out:
            code = benchmark.benchmark(self.conn, self.names, lambda _conn: self.finder, 1, cli.story_text,
                                       cli._resolve_batch)
        self.assertEqual(code, 0)
        self.assertIn("Sample: 1 stories", out.getvalue())
        self.assertIn("2 of 2 names resolved", out.getvalue())
        self.assertIn("3 stories waiting", out.getvalue())
        for table in ["pnit_enriched", "pnit_entities", "pnit_story_entities"]:
            self.assertEqual(self.conn.execute(f"SELECT COUNT(*) AS n FROM {table}").fetchone()["n"], 0, table)

    def test_a_declined_name_resolves_in_its_dictionary_form(self):
        self.add([("d", "Путина в Дели", "ru")])  # "Путина": Putin, declined; the names table has "Путин"
        self.finder = names.Finder({}, FakeNlp({"Путина": "PER", "Дели": "LOC"}))
        with unittest.mock.patch("sys.stdout", io.StringIO()):
            cli.enrich(self.conn, self.names, self.finder, "run1", 500, poll=0.0, idle=0.0,
                       lemmas=cli.Lemmas(lambda model: FakeLemmatizer({"Путина": "путин"})))
        self.assertEqual(story_entities(self.conn, ["d"]), {"d": {"Q7747", "Q1353"}})
        rows = [tuple(r) for r in self.conn.execute("SELECT start, stop, entity, surface FROM pnit_story_mentions WHERE story = 'd' ORDER BY start")]
        self.assertEqual(rows, [(0, 6, "Q7747", "Путина"), (9, 13, "Q1353", "Дели")])  # marked as written

    def test_by_language_takes_one_language_at_a_time_most_waiting_first(self):
        self.add([("e", "Putin again", "en")], when="2027-01-01T00:00:00+00:00")  # newest, but en has 3 waiting… ru 1
        order = []
        real = cli._enrich_queue

        def queue(conn, limit, skip, language=None):
            rows = real(conn, 1, skip, language)  # one story a pass, to see the order
            order.extend((r["id"], language) for r in rows)
            return rows

        with unittest.mock.patch.object(cli, "_enrich_queue", queue), unittest.mock.patch("sys.stdout", io.StringIO()) as out:
            cli.enrich(self.conn, self.names, self.finder, "run1", 500, poll=0.0, idle=0.0, by_language=True)
        self.assertEqual([language for _id, language in order], ["en", "en", "en", "ru"])
        self.assertEqual(order[0][0], "e")  # newest first within a language
        self.assertIn("Enriching the en stories.", out.getvalue())
        self.assertIn("Enriching the ru stories.", out.getvalue())

    def test_finds_the_entities_in_translations_when_no_stories_wait(self):
        store_translation(self.conn, "b", "en", "Putin in Delhi", ["Delhi, then Putin."], method="server")
        self.enrich()
        t = stored_translation(self.conn, "b", "en")
        self.assertEqual([(m["part"], m["start"], m["end"], m["entity"]) for m in t["mentions"]],
                         [(0, 0, 5, "Q7747"), (0, 9, 14, "Q1353"), (1, 0, 5, "Q1353"), (1, 12, 17, "Q7747")])
        self.assertEqual(t["mentions"][0]["tip"], "Vladimir Putin · Person")
        self.assertEqual(translations_to_enrich(self.conn, 10), [])  # done: not taken again

    def test_the_translators_enricher_does_a_translation_as_its_kept_and_labels_its_story_again(self):
        from entities.translations import TranslationEnricher
        self.enrich()  # the stories enriched (and labelled)
        store_translation(self.conn, "b", "en", "Putin eats pizza in Delhi", ["Delhi, then Putin."], method="server")
        enrich = TranslationEnricher(self.names.names_dir)
        self.addCleanup(enrich.close)
        with unittest.mock.patch("entities.translations.recent_finder", lambda conn: self.finder), \
                unittest.mock.patch("entities.lemmas.Lemmas", lambda: None):
            self.assertTrue(enrich(self.conn, "b", "en"))
        t = stored_translation(self.conn, "b", "en")
        self.assertEqual([(m["part"], m["start"], m["entity"]) for m in t["mentions"]],
                         [(0, 0, "Q7747"), (0, 20, "Q1353"), (1, 0, "Q1353"), (1, 12, "Q7747")])
        self.assertEqual(translations_to_enrich(self.conn, 10), [])  # nothing left for the enricher
        classified = self.conn.execute("SELECT classified FROM pnit_enriched WHERE story = 'b'").fetchone()["classified"]
        self.assertNotEqual(classified, 0)  # labelled again, from the translation too

    def test_the_translators_enricher_does_the_waiting_ones_and_leaves_one_that_fails(self):
        from entities.translations import TranslationEnricher
        self.enrich()
        store_translation(self.conn, "b", "en", "Putin in Delhi", [], method="browser")  # made in a reader's browser
        store_translation(self.conn, "c", "fr", "Pluie", [], method="browser")
        enrich = TranslationEnricher(self.names.names_dir)
        self.addCleanup(enrich.close)
        real = enrich._enrich

        def flaky(conn, t):
            if t["story"] == "c":
                raise RuntimeError("no model")
            real(conn, t)
        with unittest.mock.patch("entities.translations.recent_finder", lambda conn: self.finder), \
                unittest.mock.patch("entities.lemmas.Lemmas", lambda: None), \
                unittest.mock.patch.object(enrich, "_enrich", flaky), unittest.mock.patch("sys.stdout", io.StringIO()) as out:
            self.assertEqual(enrich.waiting(self.conn), 1)
            self.assertEqual(enrich.waiting(self.conn), 0)  # the failed one isn't tried again
        self.assertEqual([m["entity"] for m in stored_translation(self.conn, "b", "en")["mentions"]], ["Q7747", "Q1353"])
        self.assertIn("c -> fr: finding its entities failed (no model)", out.getvalue())
        self.assertEqual([r["story"] for r in translations_to_enrich(self.conn, 10)], ["c"])  # left for later

    def test_compare_ner_reports_both_models_and_where_they_differ(self):
        from enricher import compare
        from entities.gliner_names import GlinerFinder
        gliner = GlinerFinder({}, FakeGliner({"Delhi": "location", "Shire": "location", "Путин": "person"}), device="cuda")
        cpu = GlinerFinder({}, FakeGliner({}), device="cpu")
        out = os.path.join(tempfile.mkdtemp(), "report.html")
        self.addCleanup(lambda: os.path.exists(out) and os.remove(out))
        with unittest.mock.patch("sys.stdout", io.StringIO()) as printed:
            code = compare.compare(self.conn, self.names, lambda conn: self.finder, 1, cli.story_text, cli.resolve, out,
                                   gliner=gliner, gliner_cpu=cpu)
        self.assertEqual(code, 0)
        text = printed.getvalue()
        self.assertIn("2 stories, 1 in each of 2 languages", text)  # en and ru, the first story of each by id
        self.assertIn("found by both", text)
        with open(out) as f:
            page = f.read()
        self.assertIn("<title>", page)
        self.assertIn("Q7747", page)  # Putin: spaCy found him in a, GLiNER didn't
        self.assertEqual(self.conn.execute("SELECT COUNT(*) AS n FROM pnit_story_entities WHERE story IN ('a', 'b')").fetchone()["n"],
                         0)  # nothing written

    def test_the_translators_enricher_without_names_tables_leaves_it_for_the_enricher(self):
        from entities.translations import TranslationEnricher
        store_translation(self.conn, "b", "en", "Putin in Delhi", [], method="server")
        with tempfile.TemporaryDirectory() as empty, unittest.mock.patch("sys.stdout", io.StringIO()) as out:
            enrich = TranslationEnricher(empty)
            self.assertFalse(enrich(self.conn, "b", "en"))
            self.assertFalse(enrich(self.conn, "b", "en"))
        self.assertEqual(out.getvalue().count("No names tables"), 1)  # said once
        self.assertEqual([r["story"] for r in translations_to_enrich(self.conn, 10)], ["b"])

    def test_a_story_enriched_again_loses_the_entities_it_no_longer_names(self):
        self.enrich()
        self.conn.execute("INSERT INTO pnit_story_entities (story, entity) VALUES ('a', 'Q999')")  # found before, not now
        self.conn.execute("UPDATE pnit_enriched SET version = 0 WHERE story = 'a'")
        self.conn.commit()
        self.enrich()
        self.assertNotIn("Q999", story_entities(self.conn, ["a"])["a"])

    def test_keeps_where_each_entity_is_and_finds_them_afresh(self):
        self.enrich()
        rows = lambda: [tuple(r) for r in self.conn.execute(
            "SELECT story, start, stop, entity, surface FROM pnit_story_mentions ORDER BY story, start")]
        self.assertEqual(rows(), [("a", 0, 5, "Q7747", "Putin"), ("a", 13, 18, "Q1353", "Delhi"),
                                  ("b", 0, 5, "Q7747", "Путин"), ("b", 8, 12, "Q1353", "Дели")])
        self.conn.execute("UPDATE pnit_enriched SET version = 0 WHERE story = 'a'")
        self.conn.commit()
        self.enrich()
        self.assertEqual(len(rows()), 4)  # a's again, not twice
        # Found differently the next time: what's gone is deleted, what's new added, the rest left as it was.
        self.conn.execute("UPDATE pnit_documents SET title = 'Delhi visits Putin' WHERE id = 'a'")
        self.conn.execute("UPDATE pnit_enriched SET version = 0 WHERE story = 'a'")
        self.conn.commit()
        self.enrich()
        self.assertEqual([m for m in rows() if m[0] == "a"], [("a", 0, 5, "Q1353", "Delhi"), ("a", 13, 18, "Q7747", "Putin")])

    def test_search_and_entities_command_see_its_names(self):
        self.enrich()
        self.assertEqual(sorted(r["id"] for r in query_documents(self.conn, search="putin")), ["a", "b"])  # b says Путин
        with unittest.mock.patch("sys.stdout", io.StringIO()) as out:
            self.assertEqual(pnit.main(["entities", "--names", "-s", "путин"]), 0)
        lines = out.getvalue().splitlines()
        self.assertEqual(lines[0].split(), ["2", "Q7747", "Vladimir", "Putin"])
        self.assertEqual(lines[1].strip(), "Putin (en), Путин (ru)")

    def test_stores_word_counts(self):
        self.conn.execute("UPDATE pnit_documents SET body = ?, words = -1 WHERE id = 'a'", ("one two three",))
        self.conn.execute("UPDATE pnit_documents SET body = ?, words = -1 WHERE id = 'c'", ("rain falls",))
        mark_enriched(self.conn, ["a"])  # already enriched: counted without another NER pass
        self.conn.commit()
        _code, out = self.enrich(limit=0)
        self.assertIn("1 word counts filled in", out)
        self.assertEqual(self.conn.execute("SELECT words FROM pnit_documents WHERE id = 'a'").fetchone()["words"], 3)
        self.assertEqual(self.conn.execute("SELECT words FROM pnit_documents WHERE id = 'c'").fetchone()["words"], -1)
        self.enrich()  # c is still queued
        self.assertEqual(self.conn.execute("SELECT words FROM pnit_documents WHERE id = 'c'").fetchone()["words"], 2)

    def test_links_older_entities_from_the_names_table(self):
        store_entities(self.conn, [("ru", "Дели", "Q1353", "Delhi", "LOC")])
        self.conn.execute("INSERT INTO pnit_entity_links (entity, url) VALUES ('Q1353', '')")
        self.conn.commit()
        _code, out = self.enrich(limit=0)
        self.assertIn("1 older entities linked to Wikipedia", out)
        self.assertEqual(entity_links(self.conn), {"Q1353": "https://en.wikipedia.org/wiki/Delhi"})

    def test_limit_and_queue_order(self):
        self.add([("new", "Putin", "en")], when="2027-01-01T00:00:00+00:00")
        self.assertIn("Enriched 1 stories", self.enrich(limit=1)[1])
        self.assertEqual(self.conn.execute("SELECT story FROM pnit_enriched").fetchone()["story"], "new")

    def test_skips_stories_another_run_claimed_and_releases_its_own(self):
        claim_stories(self.conn, "other-machine", ["a"])
        self.assertIn("Enriched 2 stories", self.enrich()[1])
        self.assertEqual([r["run"] for r in self.conn.execute("SELECT run FROM pnit_enrich_claims")], ["other-machine"])

    def test_takes_stories_stored_meanwhile_and_is_done_when_idle(self):
        acquire_fetch_lock(self.conn, "cli")  # a fetch running makes no difference
        waits = []

        def fetch_meanwhile(_seconds):
            waits.append(time.monotonic())
            if len(waits) == 1:
                self.add([("late", "Delhi again", "en")])

        with unittest.mock.patch.object(cli.time, "sleep", fetch_meanwhile):
            _code, out = self.enrich(idle=0.0)
        self.assertIn("Enriched 4 stories", out)
        self.assertEqual(len(waits), 2)  # idle once, takes the late story, idle again: done

    def test_redo_only_marks_stories_and_needs_at_least_one(self):
        with unittest.mock.patch("sys.stdout", io.StringIO()) as out, unittest.mock.patch("sys.stderr", io.StringIO()):
            self.assertEqual(cli.main(["--redo", "0"]), 2)
            self.assertEqual(cli.main(["--redo", "5"]), 0)  # none enriched yet, so none to redo
        self.assertIn("0 stories back in the queue, to be enriched again.", out.getvalue())

    def test_redo_truncated_marks_only_stories_gliner_read_part_of(self):
        conn = connect(":memory:")
        self.addCleanup(conn.close)
        hindi = " ".join(f"दिल्ली में बारिश हुई {i}।" for i in range(150))
        store_documents(conn, [Document(id=i, source="S", source_type="rss", title="T", body=body, author="",
                                        published_at="2026-01-02T00:00:00+00:00", canonical_url=f"https://x.example/{i}",
                                        language=lang) for i, body, lang in (("long", hindi, "hi"), ("short", "Paris.", "en"))])
        mark_enriched(conn, ["long", "short"])
        conn.commit()
        with unittest.mock.patch.object(cli, "TRUNCATED_PAGE", 1):  # a page at a time
            self.assertEqual(cli.truncated_stories(conn), ["long"])
        with unittest.mock.patch.object(cli, "connect", lambda **_: conn), unittest.mock.patch.object(conn, "close"), \
                unittest.mock.patch("sys.stdout", io.StringIO()) as out:
            self.assertEqual(cli.main(["--redo-truncated"]), 0)
        self.assertIn("1 stories GLiNER read only part of back in the queue", out.getvalue())
        self.assertEqual([r["id"] for r in pnitlib.enrich._enrich_queue(conn, 10, set())], ["long"])

    def test_main_needs_the_names_table_and_ranking_does_not(self):
        with unittest.mock.patch("sys.stdout", io.StringIO()) as out, unittest.mock.patch("sys.stderr", io.StringIO()) as err:
            self.assertEqual(cli.main(["--names-dir", os.path.join(os.path.dirname(pnitlib.migrations.DB_PATH), "none")]), 1)
            self.assertEqual(cli.main(["--ranking"]), 0)
        self.assertIn("build them first with `pnit enrich --build-names`", err.getvalue())
        self.assertIn("1 sources, 3 stories not enriched yet.", out.getvalue())

    def test_a_runaway_body_is_cut_for_the_ner_model(self):
        text = cli.story_text({"title": "T", "body": "word " * 1_000_000})
        self.assertLessEqual(len(text), cli.MAX_TEXT + 10)
        self.assertTrue(text.endswith("word…"))

    def test_an_interrupt_still_reports_the_timings(self):
        def interrupt(_seconds):
            raise KeyboardInterrupt

        with unittest.mock.patch.object(cli.time, "sleep", interrupt), unittest.mock.patch("sys.stdout", io.StringIO()) as out:
            with self.assertRaises(KeyboardInterrupt):
                cli.enrich(self.conn, self.names, self.finder, "run1", 500, poll=1.0, idle=60.0)
        self.assertIn("Interrupted: 3 stories saved.", out.getvalue())
        self.assertIn("Timings over ", out.getvalue())

    def test_an_interrupt_mid_pass_says_what_was_not_saved(self):
        def interrupt(*_args):
            raise KeyboardInterrupt

        with unittest.mock.patch.object(cli, "store_entities", interrupt), unittest.mock.patch("sys.stdout", io.StringIO()) as out:
            with self.assertRaises(KeyboardInterrupt):
                cli.enrich(self.conn, self.names, self.finder, "run1", 500, poll=0.0, idle=0.0)
        self.assertIn("Interrupted: 0 stories saved; 3 more taken but not saved (back in the queue).", out.getvalue())

    def test_an_interrupt_releases_the_runs_stories_even_mid_write(self):
        claim_stories(self.conn, "run1", ["a", "b"])
        self.conn.execute("INSERT INTO pnit_enriched (story, enriched_at) VALUES ('a', 1)")  # a write cut off
        with unittest.mock.patch.object(cli.signal, "signal"):
            cli._clean_up(self.conn, "run1")
        check = connect()
        self.addCleanup(check.close)
        self.assertEqual(check.execute("SELECT COUNT(*) AS n FROM pnit_enrich_claims").fetchone()["n"], 0)
        self.assertEqual(check.execute("SELECT COUNT(*) AS n FROM pnit_enriched").fetchone()["n"], 0)  # rolled back

    def test_a_cleanup_that_fails_says_so_and_does_not_raise(self):
        broken = unittest.mock.Mock(rollback=unittest.mock.Mock(side_effect=RuntimeError("gone")))
        with unittest.mock.patch.object(cli.signal, "signal"), unittest.mock.patch("sys.stderr", io.StringIO()) as err:
            cli._clean_up(broken, "run1")
        self.assertIn("Couldn't release this run's stories (gone)", err.getvalue())

    def test_corpus_wikis(self):
        self.assertEqual(cli.corpus_wikis(self.conn), ["en", "ru"])


if __name__ == "__main__":
    unittest.main()

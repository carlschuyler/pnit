import io
import os
import sys
import tempfile
import unittest
import unittest.mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from pnitlib.articles import stored_translation, translation_request
from pnitlib.migrations import connect
from pnitlib.model import Document
from pnitlib.stories import store_documents
import pnitlib.migrations
from translator import __main__ as cli


class TranslatorTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        for patch in [unittest.mock.patch.object(pnitlib.migrations, "DB_PATH", os.path.join(tmp.name, "t.db")),
                      unittest.mock.patch.dict(os.environ, {"PNIT_APP_DATABASE_URL": "", "PNIT_FETCH_DATABASE_URL": ""})]:
            patch.start()
            self.addCleanup(patch.stop)
        self.conn = connect()
        self.addCleanup(self.conn.close)
        stories = [("ru", "Привет", "<p>Один.</p><p>Два.</p>", "ru"), ("xx", "Huh", "<p>?</p>", "xx"), ("none", "No language", "", "")]
        store_documents(self.conn, [Document(
            id=i, source="S", source_type="rss", title=title, body=body, author="", published_at="2026-01-01T00:00:00+00:00",
            canonical_url=f"https://x.example/{i}", language=lang) for i, title, body, lang in stories])
        for story, at in [("ru", 100), ("xx", 200)]:
            self.conn.execute("INSERT INTO pnit_translation_queue (story, language, requested_at) VALUES (?, 'en', ?)", (story, at))
        self.conn.commit()

    @staticmethod
    def fake(texts, a, b):
        if a == "xx":
            raise cli.Unavailable("No translation model for xx into en")
        return [f"{b}:{t}" for t in texts]

    def run_once(self):
        with unittest.mock.patch("sys.stdout", io.StringIO()):
            return cli.run(self.conn, "run1", self.fake, poll=0.0, idle=0.0)

    def test_translates_the_queue_keeps_each_and_records_failures(self):
        self.assertEqual(self.run_once(), 1)
        t = stored_translation(self.conn, "ru", "en")
        self.assertEqual((t["title"], t["paragraphs"], t["method"], t["requested_at"]), ("en:Привет", ["en:Один.", "en:Два."], "server", 100))
        self.assertEqual(translation_request(self.conn, "ru", "en"), None)  # done: off the queue
        self.assertEqual(translation_request(self.conn, "xx", "en")["error"], "No translation model for xx into en")
        self.assertEqual(self.conn.execute("SELECT attempts FROM pnit_translation_queue WHERE story = 'xx'").fetchone()["attempts"], 3)
        self.assertEqual(self.run_once(), 0)  # failed three times: not tried again

    def test_a_story_without_a_language_or_gone_fails_with_why(self):
        self.assertEqual(cli.translate_one(self.conn, "none", "en", self.fake), "The story's language isn't known")
        self.assertEqual(cli.translate_one(self.conn, "nope", "en", self.fake), "The story is gone")

    def test_an_error_in_translating_fails_only_that_request(self):
        def broken(texts, a, b):
            if a == "ru":
                raise ValueError("No processors to load for language ru")
            return self.fake(texts, a, b)
        with unittest.mock.patch("sys.stdout", io.StringIO()):
            self.assertEqual(cli.run(self.conn, "run1", broken, poll=0.0, idle=0.0), 0)
        self.assertEqual(translation_request(self.conn, "ru", "en")["error"], "No processors to load for language ru")
        self.assertEqual(translation_request(self.conn, "xx", "en")["error"], "No translation model for xx into en")  # went on to the next

    def test_each_translation_is_enriched_once_kept(self):
        seen = []

        def enrich(conn, story, language):
            seen.append((story, language, stored_translation(conn, story, language)["title"]))
            return True
        with unittest.mock.patch("sys.stdout", io.StringIO()):
            cli.run(self.conn, "run1", self.fake, poll=0.0, idle=0.0, enrich=enrich)
        self.assertEqual(seen, [("ru", "en", "en:Привет")])  # not the failed one

    def test_with_nothing_to_translate_it_enriches_the_waiting_translations(self):
        self.conn.execute("DELETE FROM pnit_translation_queue")
        self.conn.commit()
        passes = [3, 1, 0]  # translations done each time it's asked, till none wait
        with unittest.mock.patch("sys.stdout", io.StringIO()) as out:
            self.assertEqual(cli.run(self.conn, "run1", self.fake, poll=0.0, idle=0.0, enrich_waiting=lambda conn: passes.pop(0)), 0)
        self.assertEqual(passes, [])  # asked until one found none, then idle
        self.assertIn("Found the entities in 3 waiting translations.", out.getvalue())

    def test_an_error_in_enriching_keeps_the_translation(self):
        def broken(conn, story, language):
            raise RuntimeError("no model")
        with unittest.mock.patch("sys.stderr", io.StringIO()) as err:
            self.assertEqual(cli.translate_one(self.conn, "ru", "en", self.fake, enrich=broken), "")
        self.assertEqual(stored_translation(self.conn, "ru", "en")["title"], "en:Привет")
        self.assertIn("finding its entities failed (no model)", err.getvalue())

    def test_translates_on_the_gpu_only_when_there_is_one_and_cublas_loads(self):
        def ct2(gpus):
            return unittest.mock.patch.dict(sys.modules, {"ctranslate2": type("CT2", (), {"get_cuda_device_count": staticmethod(lambda: gpus)})})
        with unittest.mock.patch.dict(os.environ, {"ARGOS_DEVICE_TYPE": ""}):
            with ct2(1), unittest.mock.patch.object(cli, "_load_cublas", lambda: True):
                self.assertEqual(cli.choose_device(), "cuda")
            with ct2(1), unittest.mock.patch.object(cli, "_load_cublas", lambda: False):
                self.assertEqual(cli.choose_device(), "cpu")  # no cuBLAS (no gpu extra)
            with ct2(0), unittest.mock.patch.object(cli, "_load_cublas", lambda: True):
                self.assertEqual(cli.choose_device(), "cpu")  # no GPU
        with unittest.mock.patch.dict(os.environ, {"ARGOS_DEVICE_TYPE": "cpu"}), ct2(1):
            self.assertEqual(cli.choose_device(), "cpu")  # set: it wins

    def test_a_run_that_crashes_gives_its_claims_back(self):
        def crash(conn, name, *_args):
            cli.claim_translations(conn, name, 10)
            raise RuntimeError("boom")
        with unittest.mock.patch.object(cli, "run", crash), self.assertRaises(RuntimeError):
            cli.main([])
        claimed = self.conn.execute("SELECT COUNT(*) AS n FROM pnit_translation_queue WHERE claimed_by <> ''").fetchone()["n"]
        self.assertEqual(claimed, 0)

    def test_newest_first_and_a_time_limit(self):
        self.conn.execute("UPDATE pnit_documents SET published_at = '2026-02-01T00:00:00+00:00' WHERE id = 'xx'")  # newer than ru
        self.conn.commit()
        seen = []

        def record(texts, a, b):
            seen.append(a)
            return self.fake(texts, a, b)
        with unittest.mock.patch("sys.stdout", io.StringIO()):
            cli.run(self.conn, "run1", record, poll=0.0, idle=0.0, newest=True)
        self.assertEqual(seen[:1], ["xx"])  # the newer story first (the oldest request is ru's)
        self.conn.execute("UPDATE pnit_translation_queue SET error = '', attempts = 0")  # all waiting again
        self.conn.execute("INSERT INTO pnit_translation_queue (story, language, requested_at) VALUES ('ru', 'de', 300)")
        self.conn.commit()
        with unittest.mock.patch("sys.stdout", io.StringIO()):
            self.assertEqual(cli.run(self.conn, "run2", record, poll=0.0, idle=0.0, minutes=0.0), 0)  # no time: nothing taken
        self.assertEqual(self.conn.execute("SELECT COUNT(*) AS n FROM pnit_translation_queue WHERE claimed_by <> ''").fetchone()["n"], 0)


if __name__ == "__main__":
    unittest.main()

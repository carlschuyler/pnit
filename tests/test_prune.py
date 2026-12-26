import argparse
import contextlib
import io
import os
import sys
import tempfile
import unittest
import unittest.mock
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import commands.prune
import pnit
from pnitlib.migrations import connect
from pnitlib.model import Document
from pnitlib.stories import store_documents
from commands import prune

NOW = datetime.now(timezone.utc)
OLD = (NOW - timedelta(days=30)).isoformat()
NEW = (NOW - timedelta(days=1)).isoformat()


class PruneTest(unittest.TestCase):
    def setUp(self):
        fd, self.path = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        self.addCleanup(os.unlink, self.path)
        env = unittest.mock.patch.dict(os.environ, {"PNIT_APP_DATABASE_URL": "", "PNIT_FETCH_DATABASE_URL": ""})
        env.start()
        self.addCleanup(env.stop)
        self.conn = connect(self.path)
        self.addCleanup(self.conn.close)

    def story(self, id_, published, fetched):
        store_documents(self.conn, [Document(
            id=id_, source="S", source_type="rss", title=id_, body="x", author="",
            published_at=published, canonical_url="https://x.example/" + id_,
        )])
        self.conn.execute("UPDATE pnit_documents SET published_at = ?, fetched_at = ? WHERE id = ?", (published, fetched, id_))
        self.conn.commit()

    def run_prune(self, *argv, answer="y"):
        out = io.StringIO()
        real_connect = connect
        with unittest.mock.patch.object(commands.prune, "connect", lambda: real_connect(self.path)), \
                unittest.mock.patch("builtins.input", return_value=answer), contextlib.redirect_stdout(out):
            code = pnit.main(["prune", *argv])
        return code, out.getvalue()

    def ids(self, table, column="story"):
        return sorted(r[column] for r in self.conn.execute(f"SELECT {column} FROM {table}"))

    def test_old_story_ids(self):
        self.story("old", OLD, NEW)
        self.story("new", NEW, NEW)
        self.story("undated_old", "", OLD)
        self.story("undated_new", "", NEW)
        self.story("epoch_old", "1970-01-01T00:00:00+00:00", OLD)
        self.story("epoch_new", "1970-01-01T00:00:00+00:00", NEW)
        self.story("junk_old", "not a date", OLD)
        self.story("naive_old", (NOW - timedelta(days=30)).replace(tzinfo=None).isoformat(), NEW)
        self.story("zulu_new", NEW.replace("+00:00", "Z"), OLD)
        self.story("liked_old", OLD, OLD)
        self.conn.execute("INSERT INTO pnit_user_likes (username, story, liked_at) VALUES ('ann', 'liked_old', 1)")
        cutoff = NOW - timedelta(days=14)
        ids, liked = prune.old_story_ids(self.conn, cutoff)
        self.assertEqual(sorted(ids), ["epoch_old", "junk_old", "naive_old", "old", "undated_old"])
        self.assertEqual(liked, 1)

    def seed(self):
        self.story("old", OLD, OLD)
        self.story("liked", OLD, OLD)
        self.story("new", NEW, NEW)
        c = self.conn
        c.execute("INSERT INTO pnit_user_likes (username, story, liked_at) VALUES ('ann', 'liked', 1), ('ann', 'new', 1),"
                  " ('ann', 'elsewhere', 1)")
        c.execute("INSERT INTO pnit_story_entities (story, entity) VALUES ('old', 'Q1'), ('old', 'Q2'), ('new', 'Q2'),"
                  " ('gone', 'Q3'), ('liked', 'Q5')")
        c.execute("INSERT INTO pnit_story_mentions (story, start, stop, entity, surface) VALUES ('old', 0, 1, 'Q1', 'A'),"
                  " ('new', 0, 1, 'Q4', 'D')")
        c.execute("INSERT INTO pnit_story_labels (story, label, origin) VALUES ('old', 'tech', 'feed'), ('new', 'tech', 'feed'),"
                  " ('liked', 'tech', 'feed')")
        c.execute("INSERT INTO pnit_enriched (story, enriched_at, version) VALUES ('old', 1, 1), ('new', 1, 1), ('gone', 1, 1)")
        c.execute("INSERT INTO pnit_enrich_claims (story, run, claimed_at) VALUES ('old', 'r', 1)")
        c.execute("INSERT INTO pnit_translation_queue (story, language, requested_at, error) VALUES ('old', 'en', 1, ''),"
                  " ('gone', 'en', 1, 'No model'), ('new', 'en', 1, '')")
        c.execute("INSERT INTO pnit_entities (entity, label) VALUES ('Q1', 'One'), ('Q2', 'Two'), ('Q3', 'Three'), ('Q4', 'Four'),"
                  " ('Q5', 'Five')")
        c.execute("INSERT INTO pnit_entity_links (entity, url) VALUES ('Q1', 'u1'), ('Q2', 'u2'), ('Q4', '')")
        c.execute("INSERT INTO pnit_entity_cache (language, surface, entity) VALUES ('en', 'A', 'Q1')")
        c.execute("INSERT INTO pnit_source_sites (source, url) VALUES ('S', 'https://x.example/')")
        c.commit()

    def test_prune_deletes_old_stories_their_rows_and_unused_entities(self):
        self.seed()
        code, out = self.run_prune()
        self.assertEqual(code, 0)
        self.assertIn(": 1 story.\nKept 1 older liked story.\n", out)
        counts = ("  pnit_documents: 1\n  pnit_story_entities: 3\n  pnit_story_labels: 1\n  pnit_story_mentions: 1\n"
                  "  pnit_enriched: 2\n  pnit_enrich_claims: 1\n  pnit_translations: 0\n  pnit_translation_mentions: 0\n  pnit_translation_queue: 2\n  pnit_long_words: 0\n  pnit_entities: 2\n  pnit_entity_links: 1\n")
        self.assertIn("Would delete:\n" + counts, out)
        self.assertIn("Deleted:\n" + counts, out)
        self.assertEqual(self.ids("pnit_documents", "id"), ["liked", "new"])
        self.assertEqual(self.ids("pnit_user_likes"), ["elsewhere", "liked", "new"])
        self.assertEqual(self.ids("pnit_story_entities"), ["liked", "new"])
        self.assertEqual(self.ids("pnit_story_labels"), ["liked", "new"])
        self.assertEqual(self.ids("pnit_story_mentions"), ["new"])
        self.assertEqual(self.ids("pnit_enriched"), ["new"])
        self.assertEqual(self.ids("pnit_enrich_claims"), [])
        self.assertEqual(self.ids("pnit_translation_queue"), ["new"])  # the pruned story's request, and one whose story is gone
        self.assertEqual(self.ids("pnit_entities", "entity"), ["Q2", "Q4", "Q5"])
        self.assertEqual(self.ids("pnit_entity_links", "entity"), ["Q2", "Q4"])
        self.assertEqual(self.ids("pnit_entity_cache", "entity"), ["Q1"])
        self.assertEqual(self.ids("pnit_source_sites", "source"), ["S"])

    def test_prune_asks_and_keeps_everything_on_no(self):
        self.seed()
        code, out = self.run_prune(answer="n")
        self.assertEqual(code, 0)
        self.assertIn("Nothing deleted.", out)
        self.assertIn("Step 2/6", out)
        self.assertNotIn("Step 3/6", out)
        self.assertEqual(self.ids("pnit_documents", "id"), ["liked", "new", "old"])
        self.assertEqual(len(self.ids("pnit_entities", "entity")), 5)

    def test_prune_days(self):
        self.seed()
        code, out = self.run_prune("--days", "60", "--yes")
        self.assertEqual(code, 0)
        self.assertIn(": 0 stories.", out)
        self.assertNotIn("Kept", out)
        self.assertIn("Step 3/5: removing orphan rows…\n  pnit_story_entities 0%. 100% 1\n", out)
        self.assertNotIn("counting rows", out)
        self.assertEqual(self.ids("pnit_documents", "id"), ["liked", "new", "old"])
        self.assertEqual(self.ids("pnit_story_entities"), ["liked", "new", "old", "old"])  # orphan 'gone' row pruned
        self.assertEqual(self.ids("pnit_entities", "entity"), ["Q1", "Q2", "Q4", "Q5"])
        self.assertEqual(self.run_prune("--days", "0")[0], 2)

    def many(self, n):
        for i in range(n):
            self.story(f"s{i}", OLD, OLD)
            self.conn.execute("INSERT INTO pnit_story_entities (story, entity) VALUES (?, ?)", (f"s{i}", f"Q{i}"))
            self.conn.execute("INSERT INTO pnit_entities (entity, label) VALUES (?, 'x')", (f"Q{i}",))
        self.conn.commit()

    def test_prune_in_batches(self):
        self.many(5)
        with unittest.mock.patch.object(prune, "PRUNE_BATCH", 2), unittest.mock.patch.object(prune, "_SCAN_BATCH", 2):
            code, out = self.run_prune()
        self.assertEqual(code, 0)
        took = r"  Done\. Took [\d.]+s\.\n"
        self.assertRegex(out, r"Step 1/6: finding old stories…\n  pnit_documents \.\. 100% 5\n" + took
                         + r"Step 2/6: counting rows…\n  pnit_prune_ids 40%\. 80%\. 100% 5\n"
                         r"  pnit_story_entities \. 100% 5\n(  \w+  0\n){8}  pnit_entities \. 100% 5\n"
                         r"  pnit_entity_links  0\n" + took
                         + r"Older than")
        self.assertRegex(out, r"Step 3/6: deleting old stories…\n  pnit_documents 0%\. 40%\. 80%\. 100% 5\n" + took
                         + r"Step 4/6: removing orphan rows…\n  pnit_story_entities  0\n(  \w+  0\n){8}" + took
                         + r"Step 5/6: removing unused entities…\n  pnit_entities 0%\. 40%\. 80%\. 100% 5\n"
                         r"  pnit_entity_links  0\n" + took + r"Step 6/6: vacuuming…\n"
                         r"  pnit_documents\n  pnit_story_entities\n  pnit_entities\n" + took + r"Deleted:\n")
        self.assertIn("  pnit_documents: 5\n  pnit_story_entities: 5\n", out)
        self.assertEqual(self.ids("pnit_documents", "id"), [])
        self.assertEqual(self.ids("pnit_entities", "entity"), [])

    def test_interrupted_prune_keeps_finished_batches(self):
        self.many(5)
        delete_in, calls = prune._delete_in, []

        def failing(conn, table, column, keys):
            if table == "pnit_documents":
                calls.append(keys)
                if len(calls) == 2:
                    raise KeyboardInterrupt
            return delete_in(conn, table, column, keys)

        ids, _ = prune.old_story_ids(self.conn, NOW)
        with unittest.mock.patch.object(prune, "PRUNE_BATCH", 2), unittest.mock.patch.object(prune, "_delete_in", failing):
            with self.assertRaises(KeyboardInterrupt):
                prune.prune_rows(self.conn, sorted(ids))
        self.conn.rollback()
        self.assertEqual(self.ids("pnit_documents", "id"), ["s2", "s3", "s4"])
        self.assertEqual(self.ids("pnit_story_entities"), ["s2", "s3", "s4"])

    def test_interrupt_prints_timings(self):
        self.many(3)
        count = prune._count

        def interrupted(conn, sql):
            if sql.startswith("pnit_entities"):
                raise KeyboardInterrupt
            return count(conn, sql)

        with unittest.mock.patch.object(prune, "_count", interrupted), contextlib.redirect_stderr(io.StringIO()):
            code, out = self.run_prune()
        self.assertEqual(code, 130)
        took = r"Took [\d.]+s\."
        self.assertRegex(out, r"\nTimings:\n  Step 1/6: finding old stories: " + took + r"\n"
                         r"    pnit_documents: " + took + r"\n  Step 2/6: counting rows: " + took + r" \(interrupted\)\n"
                         r"    pnit_prune_ids: " + took + r"\n(    \w+: " + took + r"\n){9}"
                         r"    pnit_entities: " + took + r" \(interrupted\)\n$")
        self.assertEqual(len(self.ids("pnit_documents", "id")), 3)

    def test_nothing_to_prune(self):
        self.story("new", NEW, NEW)
        code, out = self.run_prune()
        self.assertEqual(code, 0)
        self.assertIn("Nothing to prune.", out)
        self.assertNotIn("Step 3/6", out)


if __name__ == "__main__":
    unittest.main()

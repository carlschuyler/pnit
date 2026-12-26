import os
import sys
import unittest
import unittest.mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from pnitlib.articles import store_translation
from pnitlib.classify import CLASSIFY_VERSION, FOOD_LABEL, classify_backlog, is_food
from pnitlib.enrich import mark_enriched
from pnitlib.migrations import connect
from pnitlib.model import Document
from pnitlib.stories import store_documents


def doc(id_, title, body, language="en", source="S"):
    return Document(id=id_, source=source, source_type="rss", title=title, body=body, author="",
                    published_at="2026-01-02T00:00:00+00:00", canonical_url=f"https://x.example/{id_}", language=language)


class FoodTest(unittest.TestCase):
    def test_food_words_weighted_title_double(self):
        self.assertTrue(is_food("The best pasta recipe", "Boil the water.", "en"))  # title: recipe 2 + pasta 1, doubled
        self.assertTrue(is_food("Dinner tonight", "A chef shares a recipe for her favourite dessert.", "en"))
        self.assertFalse(is_food("Election results", "The minister spoke over lunch about the budget.", "en"))
        self.assertFalse(is_food("Breadth of support", "Recipes aside, nothing here.", "en"))  # whole words only: not "bread"
        self.assertTrue(is_food("Receta de paella", "Un plato típico con ingredientes frescos.", "es"))
        self.assertTrue(is_food("美味しいレシピ", "シェフが料理を紹介", "ja"))  # no spaces: substrings


class LabelTest(unittest.TestCase):
    def setUp(self):
        patch = unittest.mock.patch.dict(os.environ, {"PNIT_APP_DATABASE_URL": "", "PNIT_FETCH_DATABASE_URL": ""})
        patch.start()
        self.addCleanup(patch.stop)
        self.conn = connect(":memory:")
        self.addCleanup(self.conn.close)

    def labels(self):
        return sorted(r["story"] for r in self.conn.execute("SELECT story FROM pnit_story_labels WHERE label = ? AND origin = 'enrich'", (FOOD_LABEL,)))

    def test_backlog_labels_enriched_stories_and_a_translation_requeues_its_story(self):
        store_documents(self.conn, [doc("cake", "A chocolate cake recipe", "Bake it for an hour."),
                                    doc("vote", "Vote counted", "Nothing to eat here."),
                                    doc("ko", "오늘의 소식", "정치 뉴스", "ko"),
                                    doc("queued", "A pasta recipe", "Not enriched yet.")])
        mark_enriched(self.conn, ["cake", "vote", "ko"])
        self.conn.commit()
        done = []
        self.assertEqual(classify_backlog(self.conn, batch=2, progress=done.append), (3, 1))
        self.assertEqual(done, [2, 3])  # after each batch
        self.assertEqual(self.labels(), ["cake"])  # not one still waiting to be enriched
        stamped = [r["classified_at"] for r in self.conn.execute("SELECT classified_at FROM pnit_enriched ORDER BY story")]
        self.assertTrue(all(t > 0 for t in stamped))  # when, for sync (changed_stories)
        self.assertEqual(classify_backlog(self.conn), (0, 0))  # all at CLASSIFY_VERSION
        store_translation(self.conn, "ko", "en", "The chef's recipe", ["A dessert from Seoul."])
        self.assertEqual(self.conn.execute("SELECT classified FROM pnit_enriched WHERE story = 'ko'").fetchone()["classified"], 0)
        self.assertEqual(classify_backlog(self.conn), (1, 1))
        self.assertEqual(self.labels(), ["cake", "ko"])  # from its translation
        self.assertEqual(CLASSIFY_VERSION, 1)


if __name__ == "__main__":
    unittest.main()

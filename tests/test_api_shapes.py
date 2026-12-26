import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from pnitlib.api_shapes import API_ENDPOINTS, API_TYPES_PATH, FetchStatus, ListedStory, SourceInfo, api_types_ts, check_shape

STORY = {"id": "a", "title": "T", "url": "", "source": "S", "published_at": "", "summary": "", "image": ""}


class CheckShapeTest(unittest.TestCase):
    def test_accepts_matching_data(self):
        check_shape([dict(STORY, liked=True, translation=None, translations=[], pending=False, language="", error="")], list[ListedStory])
        check_shape({"last": None, "running": False, "continuous": False, "percent": 5, "requested": None, "stage": None}, FetchStatus)
        check_shape({"last": 1, "running": False, "continuous": False, "percent": None, "requested": None,
                     "stage": {"name": "copy", "done": 40, "total": 100, "detail": "changed stories", "started_at": 1}}, FetchStatus)
        check_shape({"error": "no"}, API_ENDPOINTS["POST /api/fetch"])
        check_shape(1, float)  # JSON has one number type

    def test_names_the_path_of_a_wrong_type(self):
        with self.assertRaisesRegex(ValueError, r"\$\[0\]\.liked: expected boolean"):
            check_shape([dict(STORY, liked="yes", translation=None, translations=[], pending=False, language="", error="")], list[ListedStory])
        with self.assertRaisesRegex(ValueError, r"\$\.count: expected integer"):
            check_shape({"source": "S", "count": True, "language": "", "labels": [], "my_labels": [], "site": "", "error": "",
                              "country": "", "short": "", "description": "", "described": False}, SourceInfo)

    def test_missing_and_unexpected_keys(self):
        with self.assertRaisesRegex(ValueError, r"ListedStory missing \['error', 'language', 'liked', 'pending', 'translation', 'translations'\]; unexpected \['free'\]"):
            check_shape(dict(STORY, free=True), ListedStory)

    def test_union_reports_every_member(self):
        with self.assertRaisesRegex(ValueError, "FetchStarted .* or .* ApiError"):
            check_shape({"nope": 1}, API_ENDPOINTS["POST /api/fetch"])


class ApiTypesTest(unittest.TestCase):
    def test_typescript_extends_and_unions(self):
        ts = api_types_ts()
        self.assertIn("export interface ListedStory extends Story {\n  liked: boolean;\n  translation: TileTranslation | null;\n  translations: string[];\n  pending: boolean;\n  language: string;\n  error: string;\n}", ts)
        self.assertIn("  oldest: string | null;", ts)
        self.assertIn('  "/api/fetch": FetchStarted | ApiError;', ts)

    def test_committed_api_ts_is_current(self):
        with open(API_TYPES_PATH, encoding="utf-8") as f:
            self.assertEqual(f.read(), api_types_ts(), "API shapes changed: restart run-dev.sh to regenerate it")


if __name__ == "__main__":
    unittest.main()

import os
import sys
import tempfile
import unittest
import unittest.mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from pnitlib.accounts import save_password
from pnitlib.migrations import _starter_label, _starter_sources_for_all, connect
from pnitlib.model import Document
from pnitlib.moods import refresh_source_counts, Clause, FEATURES, FEATURE_DEFAULTS, Mood, STARTER_LABEL, STARTER_SOURCES_FROM, all_moods, default_mood, delete_mood, format_clause, full_text_search, give_default_features, give_new_starters, give_starter_mood, matching_mood, mood_list, new_starters, parse_clause, parse_moods, record_labels, save_mood, public_mood_list, check_public_mood, save_public_mood, delete_public_mood, save_user_features, search_sql, set_one_clause, source_labels, text_clause, used_by, user_features, user_moods, view_clauses
from pnitlib.stories import query_documents, store_documents
from pnitlib.web import UIHandler
import pnitlib.moods

PUBLIC = """# Public moods
mood Tech
  label tech
  features demo

mood English tech
  label tech
  language en
"""


def doc(id_, source):
    return Document(id=id_, source=source, source_type="rss", title=id_, body="", author="",
                         published_at="2026-01-01T00:00:00+00:00", canonical_url="")


class ClauseTextTest(unittest.TestCase):
    def test_round_trip(self):
        for text in ["label tech", "not source Le Monde | France 24", 'source "A | B" | C', "text climate | label:tech"]:
            self.assertEqual(format_clause(parse_clause(text)), text)
        self.assertEqual(parse_clause("language FR-ca | en"), Clause("language", ("fr", "en")))

    def test_errors_say_what(self):
        for text, why in [("", "a clause starts with"), ("colour red", "a clause starts with"), ("label", "needs a value"),
                          ("label a |", "needs a value"), ('source "open', "No closing quotation")]:
            with self.assertRaisesRegex(ValueError, why):
                parse_clause(text)

    def test_search_box_text(self):
        self.assertEqual(text_clause('climate "sea level" label:tech climate'),
                         Clause("text", ("climate", "sea level", "label:tech")))
        self.assertIsNone(text_clause("  "))

    def test_rules_file(self):
        moods = parse_moods(PUBLIC)
        self.assertEqual(list(moods), ["Tech", "English tech"])
        self.assertEqual((len(moods["English tech"].clauses), moods["Tech"].features), (2, ("demo",)))
        for text in ["  label x", "rule X"]:
            with self.assertRaisesRegex(ValueError, "line 1"):
                parse_moods(text)


class MoodTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = os.path.join(tmp.name, "rules.txt")
        with open(path, "w", encoding="utf-8") as f:
            f.write(PUBLIC)
        for patch in [unittest.mock.patch.object(pnitlib.moods, "RULES_PATH", path),
                      unittest.mock.patch.dict(FEATURES, {"demo": ("Demo", "A feature for tests.")})]:
            patch.start()
            self.addCleanup(patch.stop)
        self.conn = connect(":memory:")
        self.addCleanup(self.conn.close)
        store_documents(self.conn, [doc("hn", "Hacker News"), doc("reg", "The Register"), doc("monde", "Le Monde")])
        self.conn.executemany("INSERT INTO pnit_source_languages (source, language) VALUES (?, ?)",
                              [("Hacker News", "en"), ("The Register", "en"), ("Le Monde", "fr")])
        record_labels(self.conn, [doc("reg", "The Register")], ["tech", "opinion"])
        record_labels(self.conn, [doc("hn", "Hacker News")], ["tech", "default"])
        record_labels(self.conn, [doc("monde", "Le Monde")], ["default"])

    def shown(self, moods, sources=(), languages=(), clauses=(), box=""):
        clauses = view_clauses(self.conn, "ann", moods, sources, languages, clauses, box)
        rule = search_sql(clauses, all_moods(self.conn, "ann"))
        return sorted(r["id"] for r in query_documents(self.conn, limit=10, rule=rule))

    def save(self, name, *clauses):
        save_mood(self.conn, "ann", Mood(name, [parse_clause(c) for c in clauses]))

    def test_a_mood_is_all_of_its_clauses(self):
        self.save("French tech", "label tech | default", "language fr")
        self.assertEqual(self.shown(["French tech"]), ["monde"])
        self.assertEqual(self.shown(["public:English tech"]), ["hn", "reg"])
        self.save("No opinion", "not label opinion")
        self.assertEqual(self.shown(["public:Tech", "No opinion"]), ["hn", "monde", "reg"])  # several moods: any of them
        self.assertEqual(self.shown(["public:Tech"], clauses=["not label opinion"]), ["hn"])

    def test_an_entity_clause_is_any_of_its_entities(self):
        self.conn.executemany("INSERT INTO pnit_story_entities (story, entity) VALUES (?, ?)", [("hn", "Q1"), ("monde", "Q2")])
        self.conn.commit()
        self.save("Ones", "entity Q1 | Q2")
        self.assertEqual(self.shown(["Ones"]), ["hn", "monde"])
        self.save("Not one", "not entity Q1")
        self.assertEqual(self.shown(["Not one"]), ["monde", "reg"])
        self.assertEqual(format_clause(parse_clause("entity Q1 | Q2")), "entity Q1 | Q2")

    def test_not_languages_is_none_of_them(self):
        store_documents(self.conn, [doc("anon", "Anonymous")])  # its source declares no language
        self.save("Not French", "not language fr")
        self.assertEqual(self.shown(["Not French"]), ["hn", "reg"])
        self.save("Neither", "not language en | fr")
        self.assertEqual(self.shown(["Neither"]), [])

    def test_a_language_includes_stories_translated_into_it(self):
        self.conn.execute("INSERT INTO pnit_translations (story, language, title, body, translated_at) VALUES ('monde', 'en', 't', 'b', 1)")
        self.save("English", "language en")
        self.save("Not French", "not language fr")
        rule = lambda name: search_sql(view_clauses(self.conn, "ann", [name]), all_moods(self.conn, "ann"), viewer="ann")
        shown = lambda name: sorted(r["id"] for r in query_documents(self.conn, limit=10, rule=rule(name)))
        self.assertEqual(shown("English"), ["hn", "reg"])  # translate off: as its source's language
        self.conn.execute("INSERT INTO pnit_user_features (username, feature) VALUES ('ann', 'translate')")
        self.assertEqual(shown("English"), ["hn", "monde", "reg"])
        self.assertEqual(shown("Not French"), ["hn", "reg"])  # still French

    def test_a_clause_changed_in_several_moods(self):
        self.save("A", "label tech", "language en")
        self.save("B", "label default", "language en")
        made = {}
        clauses = view_clauses(self.conn, "ann", ["A", "B"], changes={"language": ["fr"]}, made=made)
        rule = search_sql(clauses, {**all_moods(self.conn, "ann"), **made})
        self.assertEqual(sorted(r["id"] for r in query_documents(self.conn, limit=10, rule=rule)), ["monde"])
        made = {}
        clauses = view_clauses(self.conn, "ann", ["A", "B"], changes={"language": []}, made=made)  # none: no language clause
        rule = search_sql(clauses, {**all_moods(self.conn, "ann"), **made})
        self.assertEqual(sorted(r["id"] for r in query_documents(self.conn, limit=10, rule=rule)), ["hn", "monde", "reg"])

    def test_a_mood_can_list_moods(self):
        self.save("French", "language fr")
        self.save("Either", "mood French | Tech")  # Tech: the public one (ann has none of that name)
        self.assertEqual(self.shown(["Either"]), ["hn", "monde", "reg"])
        self.save("Narrow", "mood Either", "not label opinion")
        self.assertEqual(self.shown(["Narrow"]), ["hn", "monde"])
        moods = all_moods(self.conn, "ann")
        self.assertEqual(matching_mood(moods, view_clauses(self.conn, "ann", ["French", "public:Tech"])), "Either")
        with self.assertRaisesRegex(ValueError, "can't include itself"):
            save_mood(self.conn, "ann", Mood("French", [parse_clause("mood Narrow")]), "French")
        with self.assertRaisesRegex(ValueError, "No mood Nobody"):
            self.save("Ghost", "mood Nobody")
        with self.assertRaisesRegex(ValueError, "Either lists French"):
            delete_mood(self.conn, "ann", "French")
        save_mood(self.conn, "ann", Mood("Français", [parse_clause("language fr")]), "French")
        self.assertEqual(format_clause(user_moods(self.conn, "ann")["Either"].clauses[0]), "mood Français | Tech")

    def test_the_dropdowns_and_text_narrow(self):
        self.assertEqual(self.shown([], sources=["Le Monde", "Hacker News"]), ["hn", "monde"])
        self.assertEqual(self.shown([], sources=["Le Monde", "Hacker News"], languages=["en"]), ["hn"])
        self.assertEqual(self.shown([], box="label:opinion monde"), ["monde", "reg"])  # any of its terms
        self.assertEqual(self.shown(["public:Tech"], clauses=["text label:opinion"]), ["reg"])
        self.assertEqual(self.shown([], clauses=["not label tech", "garbled ||"]), ["monde"])  # unreadable ones left out

    def test_matching_mood(self):
        self.save("Mine", "language fr", "label default")
        moods = all_moods(self.conn, "ann")
        clauses = view_clauses(self.conn, "ann", [], ["Le Monde"], ["fr"])
        self.assertEqual(matching_mood(moods, clauses), "")
        clauses = [parse_clause("label default"), parse_clause("language fr")]  # the other way round
        self.assertEqual(matching_mood(moods, clauses), "Mine")
        self.assertEqual(matching_mood(moods, view_clauses(self.conn, "ann", ["public:Tech"])), "public:Tech")
        self.assertEqual(matching_mood(moods, []), "")
        # The same stories however put together: sources narrowed twice, a value repeated, the order.
        both = [parse_clause("source Le Monde | RFI"), parse_clause("source RFI | Le Monde | BBC"),
                parse_clause("label default"), parse_clause("language fr | fr")]
        self.save("Same", "label default", "language fr", "source RFI | Le Monde")
        self.assertEqual(matching_mood(all_moods(self.conn, "ann"), both), "Same")

    def test_obsolete_clauses_give_way(self):
        self.save("Mine", "language en | fr | de", "language en", "source A | B", "not label x", "language en")
        self.assertEqual([format_clause(c) for c in user_moods(self.conn, "ann")["Mine"].clauses],
                         ["language en", "source A | B", "not label x"])

    def test_admins_edit_public_moods(self):
        names = lambda: [m["name"] for m in public_mood_list(self.conn)["moods"]]
        tech = next(m for m in public_mood_list(self.conn)["moods"] if m["name"] == "Tech")  # from rules.txt
        self.assertEqual((tech["key"], tech["clauses"], tech["features"], tech["public"]), ("public:Tech", ["label tech"], ["demo"], True))
        save_public_mood(self.conn, Mood("French", [parse_clause("language fr")]))
        save_public_mood(self.conn, Mood("Techy", [parse_clause("label tech"), parse_clause("not label opinion")]), "Tech")  # renamed
        self.assertEqual(names(), ["English tech", "French", "Techy"])
        self.assertEqual(self.shown(["public:Techy"]), ["hn"])
        x = [parse_clause("label x")]
        for old, mood, why in [("", Mood("French", x), "already a public mood French"), ("Nope", Mood("X", x), "No public mood Nope"),
                               ("", Mood("", x), "A name is needed"), ("", Mood("X", []), "at least one clause"),
                               ("", Mood("X", [parse_clause("mood Ghost")]), "X: No mood Ghost"),
                               ("French", Mood("French", [parse_clause("mood French")]), "can't include itself")]:
            with self.assertRaisesRegex(ValueError, why):
                check_public_mood(self.conn, mood, old)
        save_public_mood(self.conn, Mood("Both", [parse_clause("mood French | English tech")]))
        with self.assertRaisesRegex(ValueError, "Both: No mood French"):
            delete_public_mood(self.conn, "French")
        delete_public_mood(self.conn, "Both")
        delete_public_mood(self.conn, "French")
        self.assertEqual(names(), ["English tech", "Techy"])


class StarterMoodTest(unittest.TestCase):
    def setUp(self):
        self.conn = connect(":memory:")
        self.addCleanup(self.conn.close)

    def normal(self, user):
        mood = user_moods(self.conn, user)["Normal"]
        return [format_clause(c) for c in mood.clauses], default_mood(self.conn, user)

    def starters(self, *sources):
        for s in sources:
            store_documents(self.conn, [doc(s, s)])
            record_labels(self.conn, [doc(s, s)], [STARTER_LABEL])

    def sources(self, user):
        return [format_clause(c) for c in user_moods(self.conn, user)["My Sources"].clauses]

    def test_new_users_start_on_normal_with_the_starter_sources(self):
        save_password(self.conn, "first@x.com", "pass")  # no starter sources yet: languages only
        self.assertEqual(self.normal("first@x.com"), (["language en"], "Normal"))
        self.assertEqual(set(user_moods(self.conn, "first@x.com")["Normal"].features), FEATURE_DEFAULTS)
        self.starters("A", "B")
        save_password(self.conn, "new@x.com", "pass")
        self.assertEqual(self.normal("new@x.com"), (["mood My Languages", "mood My Sources"], "Normal"))  # its halves
        halves = user_moods(self.conn, "new@x.com")
        self.assertEqual({n: [format_clause(c) for c in halves[n].clauses] for n in ("My Languages", "My Sources")},
                         {"My Languages": ["language en"], "My Sources": ["source A | B"]})
        self.assertEqual(set(halves["My Languages"].features), FEATURE_DEFAULTS)
        save_mood(self.conn, "new@x.com", Mood("Normal", [parse_clause("language fr")],
                                                         tuple(sorted(FEATURE_DEFAULTS))), "Normal")
        save_password(self.conn, "new@x.com", "again")  # a password reset changes nothing
        self.assertEqual(self.normal("new@x.com"), (["language fr"], "Normal"))

    def test_a_starter_source_added_later_reaches_everyone_once(self):
        self.starters("A", "B")
        save_password(self.conn, "ann", "pass")
        give_new_starters(self.conn, "ann")
        self.assertEqual((self.sources("ann"), new_starters(self.conn, "ann")), (["source A | B"], []))  # had them at sign-up
        self.starters("C")  # added to feeds.txt, then fetched
        give_new_starters(self.conn, "ann")
        self.assertEqual((self.sources("ann"), new_starters(self.conn, "ann")), (["source A | B | C"], ["C"]))
        self.conn.execute("UPDATE pnit_starters_given SET shown = 1 WHERE username = 'ann'")  # the notice dismissed
        save_mood(self.conn, "ann", Mood("My Sources", [parse_clause("source A")]), "My Sources")
        give_new_starters(self.conn, "ann")  # taken out: stays out
        self.assertEqual((self.sources("ann"), new_starters(self.conn, "ann")), (["source A"], []))

    def test_migration_022_renames_the_label_and_gives_the_new_starters(self):
        for s in ("Old", "BBC Sport"):
            store_documents(self.conn, [doc(s, s)])
            record_labels(self.conn, [doc(s, s)], ["default", "x"])
        self.conn.execute("INSERT INTO pnit_users (email, password_hash, created_at) VALUES ('ann', 'x', 0)")
        save_mood(self.conn, "ann", Mood("My Sources", [parse_clause("source Old")]))
        save_mood(self.conn, "ann", Mood("Mine", [parse_clause("label default | x")]))
        _starter_label(self.conn)
        self.assertEqual(source_labels(self.conn), {"BBC Sport": ["starter", "x"], "Old": ["starter", "x"]})
        self.assertEqual(self.conn.execute("SELECT COUNT(*) AS n FROM pnit_story_labels WHERE label = 'default'").fetchone()["n"], 0)
        self.assertEqual([format_clause(c) for c in user_moods(self.conn, "ann")["Mine"].clauses], ["label starter | x"])
        give_new_starters(self.conn, "ann")
        self.assertEqual((self.sources("ann"), new_starters(self.conn, "ann")), (["source BBC Sport | Old"], ["BBC Sport"]))

    def test_migration_019_gives_everyone_the_starters_sources(self):
        save_mood(self.conn, STARTER_SOURCES_FROM, Mood("My Sources", [parse_clause("source A | B")]))
        give_starter_mood(self.conn, "ann", ["fr"], ["Le Monde"])
        self.conn.execute("INSERT INTO pnit_users (email, password_hash, created_at) VALUES (?, ?, ?)", ("ann", "x", 0))
        _starter_sources_for_all(self.conn)
        self.assertEqual(self.normal("ann"), (["mood My Sources", "language en"], "Normal"))  # it follows My Sources
        self.assertEqual([format_clause(c) for c in user_moods(self.conn, "ann")["My Sources"].clauses], ["source A | B"])
        self.assertNotIn("Normal", user_moods(self.conn, STARTER_SOURCES_FROM))  # theirs untouched

    def test_a_change_reaches_the_moods_pointing_at_it_unless_they_keep_it(self):
        P = parse_clause
        save_mood(self.conn, "ann", Mood("My Sources", [P("source A | B")]))
        save_mood(self.conn, "ann", Mood("Normal", [P("language en"), P("source B | A")]))
        save_mood(self.conn, "ann", Mood("Other", [P("label x"), P("source A | B")]))
        save_mood(self.conn, "ann", Mood("Alias", [P("source A | B")]))  # one clause: stays as it is
        own = user_moods(self.conn, "ann")
        clauses = lambda name: [format_clause(c) for c in user_moods(self.conn, "ann")[name].clauses]
        self.assertEqual(clauses("Normal"), ["language en", "mood My Sources"])
        self.assertEqual(clauses("Alias"), ["source A | B"])
        self.assertEqual(used_by(own, "My Sources"), ["Normal", "Other"])
        self.assertEqual(mood_list(self.conn, "ann")["moods"][1]["used_by"], ["Normal", "Other"])  # My Sources
        save_mood(self.conn, "ann", Mood("My Sources", [P("source C")]), "My Sources", keep=["Other"])
        self.assertEqual(clauses("Normal"), ["language en", "mood My Sources"])  # follows: now source C
        self.assertEqual(clauses("Other"), ["label x", "source A | B"])  # kept what it was
        save_mood(self.conn, "ann", Mood("Mine", [P("source C")]), "My Sources")  # renamed: still followed
        self.assertEqual(clauses("Normal"), ["language en", "mood Mine"])

    def test_a_copy_of_a_moods_old_clause_points_at_it_when_adopted(self):
        P = parse_clause
        save_mood(self.conn, "ann", Mood("My Sources", [P("source A | B")]))
        for name, clauses in [("Normal", ["language en", "source B | A"]), ("Other", ["label x", "source A | B"]),
                              ("Apart", ["label y", "not source A | B"]), ("Near", ["label z", "source A"]),
                              ("Ahead", ["label w", "source C | B | A"])]:
            save_mood(self.conn, "ann", Mood(name, [P(c) for c in clauses]), point=False)  # copies, as from before pointing
        clauses = lambda name: [format_clause(c) for c in user_moods(self.conn, "ann")[name].clauses]
        save_mood(self.conn, "ann", Mood("My Sources", [P("source A | B | C")]), "My Sources", adopt=["Normal", "Apart", "Near", "Ahead"])
        self.assertEqual(clauses("Normal"), ["language en", "mood My Sources"])  # now follows: A, B and C
        self.assertEqual(clauses("Other"), ["label x", "source A | B"])  # not adopted: still the copy
        self.assertEqual(clauses("Apart"), ["label y", "not source A | B"])  # negated: left alone
        self.assertEqual(clauses("Near"), ["label z", "source A"])  # not the same values: left alone
        self.assertEqual(clauses("Ahead"), ["label w", "mood My Sources"])  # a copy of what it is now: follows too

    def test_a_mood_of_one_clause_set_to_another_clause_of_its_kind(self):
        P = parse_clause
        save_mood(self.conn, "ann", Mood("My Sources", [P("source A | B")]))
        save_mood(self.conn, "ann", Mood("Normal", [P("language en"), P("mood My Sources")]))
        set_one_clause(self.conn, "ann", "My Sources", P("source A | B | C"))
        own = user_moods(self.conn, "ann")
        self.assertEqual([format_clause(c) for c in own["My Sources"].clauses], ["source A | B | C"])
        self.assertEqual([format_clause(c) for c in own["Normal"].clauses], ["language en", "mood My Sources"])  # follows
        for name, clause in [("My Sources", "language en"), ("My Sources", "not source A"), ("Normal", "source A")]:
            with self.assertRaises(ValueError):
                set_one_clause(self.conn, "ann", name, P(clause))

    def test_a_user_without_moods_gets_normal_when_their_password_is_reset(self):
        self.conn.execute("INSERT INTO pnit_users (email, password_hash, created_at) VALUES (?, ?, ?)", ("old", "x", 0))
        save_password(self.conn, "old", "password")
        self.assertEqual(default_mood(self.conn, "old"), "Normal")

    def test_their_own_languages_and_sources(self):
        give_starter_mood(self.conn, "ann", ["fr"], ["Le Monde"])
        self.assertEqual(self.normal("ann")[0], ["mood My Languages", "mood My Sources"])
        self.assertEqual(set(user_moods(self.conn, "ann")["Normal"].features), FEATURE_DEFAULTS)

    def test_ui_features_defaults_and_mood_list(self):
        self.assertEqual(FEATURE_DEFAULTS, frozenset({"clusters", "entities", "full-text"}))
        self.assertEqual(set(FEATURES), {"clusters", "entities", "search-language", "beta-charts", "full-text", "translate"})
        save_password(self.conn, "zbigniew", "pass")
        self.conn.execute("UPDATE pnit_users SET admin = 1 WHERE email = ?", ("zbigniew",)); self.conn.commit()  # search-language: admins only
        body = mood_list(self.conn, "zbigniew")
        by_name = {f["name"]: f for f in body["available_features"]}
        self.assertEqual(by_name["search-language"]["default"], False)
        self.assertEqual(by_name["clusters"]["default"], True)
        # Optional Features are per-user (Preferences), seeded to FEATURE_DEFAULTS for new users.
        self.assertEqual(set(user_features(self.conn, "zbigniew")), FEATURE_DEFAULTS)
        save_user_features(self.conn, "zbigniew", ["translate", "stats", "fetch"])  # no longer features (they're on Admin)
        self.assertEqual(user_features(self.conn, "zbigniew"), ["translate"])
        save_user_features(self.conn, "zbigniew", ["full-text"])
        self.assertFalse(full_text_search(self.conn, "zbigniew"))  # Postgres only
        self.assertEqual(UIHandler._order(self.conn, "zbigniew", {"q": ["budget"]}), {"oldest_first": False, "rank": ()})  # so newest first
        save_user_features(self.conn, "zbigniew", [])  # all off stays off
        self.assertEqual(user_features(self.conn, "zbigniew"), [])
        # Stale persona-era names alone do not count; give_default_features restores defaults.
        self.conn.execute("INSERT INTO pnit_user_features (username, feature) VALUES (?, ?)",
                          ("zbigniew", "entity-clusters"))
        self.conn.commit()
        self.assertEqual(user_features(self.conn, "zbigniew"), [])
        give_default_features(self.conn, "zbigniew")
        self.assertEqual(set(user_features(self.conn, "zbigniew")), FEATURE_DEFAULTS)


class SourceCountsTest(unittest.TestCase):
    def test_refresh_counts_anew_over_rows_already_there(self):
        conn = connect(":memory:")
        self.addCleanup(conn.close)
        store_documents(conn, [doc("a", "A"), doc("b", "A"), doc("c", "B")])
        conn.execute("UPDATE pnit_source_counts SET stories = 99 WHERE source = 'A'")  # as if a store raced the count
        conn.execute("INSERT INTO pnit_source_counts (owner, source, stories) VALUES ('', 'Gone', 5)")
        refresh_source_counts(conn)
        got = {r["source"]: r["stories"] for r in conn.execute("SELECT source, stories FROM pnit_source_counts")}
        self.assertEqual(got, {"A": 2, "B": 1})


if __name__ == "__main__":
    unittest.main()

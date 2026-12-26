"""Finding the entities in a text and placing them, shared by the enricher (stories, and the translations
it finds waiting) and the translator (each translation as it's kept): a name resolved to its Wikidata
item (resolve), where the resolved names are in the text (placed), and one kept translation's entities
found and stored (enrich_translation)."""

from __future__ import annotations

from typing import Any, Optional

from pnitlib.analysis import store_entities
from pnitlib.articles import store_translation_mentions, translations_to_enrich
from pnitlib.classify import label_stories
from pnitlib.content import summarize
from pnitlib.db import DB, Row

from .names import Finder, common_words, distinct
from .resolve import NAMES_DIR, Names, wiki_of


def resolve(names: Names, lemmas: Any, language: str, name: str) -> str:
    """The Wikidata item a name means in its language's wiki: as written, else in its dictionary form
    (lemmas, a Lemmas: "Праге" -> "Прага"); '' if neither."""
    wiki = wiki_of(language)
    entity = names.resolve(wiki, name)
    if not entity and lemmas:
        form = lemmas.lemma(name, language)
        entity = names.resolve(wiki, form) if form else ""
    return entity


def placed(mentions: list, at: dict[str, str]) -> list[tuple[int, int, str, str]]:
    """(start, end, entity, name) of the mentions whose name resolved (at, name -> entity), in
    order; overlapping ones are left out."""
    kept = []
    taken = -1  # end of the last mention kept
    for name, _kind, start, end in sorted(mentions, key=lambda m: m[2]):
        if name in at and start >= taken:
            kept.append((start, end, at[name], name))
            taken = end
    return kept


def recent_finder(conn: DB) -> Finder:
    """A Finder that knows each language's common words, from the latest 5000 stories."""
    recent: dict[str, list[str]] = {}
    for r in conn.execute("SELECT title, body, language FROM pnit_documents ORDER BY published_at DESC LIMIT 5000"):
        recent.setdefault(r["language"] or "en", []).append(f"{r['title']} {summarize(r['body'] or '', 600)}")
    return Finder({language: common_words(texts) for language, texts in recent.items()})


def enrich_translation(conn: DB, r: Row, names: Names, finder: Finder, lemmas: Any = None) -> None:
    """Find and resolve the entities in a kept translation (r: story, language, title, body; in its own
    language, title and paragraphs apart) and store where they are, which marks it enriched. Done twice,
    the second's mentions replace the first's, the same."""
    parts = [r["title"], *(r["body"].split("\n\n") if r["body"] else [])]
    wiki = wiki_of(r["language"])
    answers, places = [], []
    for part, found in enumerate(finder.mentions([(p, r["language"]) for p in parts])):
        at: dict[str, str] = {}
        for name, kind in distinct(found):
            entity = resolve(names, lemmas, r["language"], name)
            if entity:
                article = names.article(entity, ["en", wiki])
                answers.append((r["language"], name, entity, article[0] if article else name, kind))
                at[name] = entity
        places += [(part, *m) for m in placed(found, at)]
    store_entities(conn, answers)
    store_translation_mentions(conn, r["story"], r["language"], places)


WAITING_PASS = 20  # waiting translations enriched at a time, while the translator has nothing to translate


class TranslationEnricher:
    """For the translator: each translation it keeps, enriched (enrich_translation) and its story labelled
    again (from the translation too), straight away; and, while it has nothing to translate, the others
    waiting in its database (waiting: those made in readers' browsers, which no enricher takes in
    production). What it needs loads on the first: the names tables (names_dir), the NER model and each
    language's lemmatizer. Without names tables it does nothing, and translations wait for the enricher,
    where one shares the database (enriched_at stays 0)."""

    def __init__(self, names_dir: str = NAMES_DIR) -> None:
        self.names_dir = names_dir
        self.loaded = False
        self.names: Optional[Names] = None
        self.finder: Optional[Finder] = None
        self.lemmas: Any = None
        self.failed: set[tuple[str, str]] = set()  # (story, language) waiting ones that failed: not tried again this run

    def _load(self, conn: DB) -> None:
        self.loaded = True
        try:
            self.names = Names(self.names_dir)
        except FileNotFoundError:
            print(f"No names tables in {self.names_dir}: translations are kept without their entities"
                  " (the enricher finds them, where one shares this database).", flush=True)
            return
        from .lemmas import Lemmas  # spaCy's lemmatizers: only once there are names to look up

        self.finder, self.lemmas = recent_finder(conn), Lemmas()

    def _ready(self, conn: DB) -> bool:
        if not self.loaded:
            self._load(conn)
        return self.names is not None and self.finder is not None

    def _enrich(self, conn: DB, t: Row) -> None:
        """A kept translation enriched, and its story labelled again (from the translation too)."""
        enrich_translation(conn, t, self.names, self.finder, self.lemmas)
        rows = conn.execute("SELECT d.id, d.title, d.body, d.language FROM pnit_documents d JOIN pnit_enriched e"
                            " ON e.story = d.id WHERE d.id = ?", (t["story"],)).fetchall()
        if rows:  # a story the enricher has done: its labels, from the translation too (else the enricher's, later)
            label_stories(conn, rows)
            conn.commit()

    def __call__(self, conn: DB, story: str, language: str) -> bool:
        """Enrich the kept translation and label its story again. Returns whether it did (False: no names tables)."""
        if not self._ready(conn):
            return False
        t = conn.execute("SELECT story, language, title, body FROM pnit_translations WHERE story = ? AND language = ?",
                         (story, language)).fetchone()
        if t is None:
            return False
        self._enrich(conn, t)
        return True

    def waiting(self, conn: DB, limit: int = WAITING_PASS) -> int:
        """Enrich up to limit kept translations not done yet (newest first), each labelling its story again.
        One that fails is told and left (enriched_at stays 0), and not tried again this run. Returns how
        many it did."""
        if not self._ready(conn):
            return 0
        rows = [r for r in translations_to_enrich(conn, limit + len(self.failed))
                if (r["story"], r["language"]) not in self.failed][:limit]
        conn.rollback()  # only read: no transaction left open (it holds back vacuum) while none wait
        done = 0
        for t in rows:
            try:
                self._enrich(conn, t)
                done += 1
            except Exception as e:  # noqa: BLE001 - one translation failing leaves the others
                conn.rollback()
                self.failed.add((t["story"], t["language"]))
                print(f"{t['story']} -> {t['language']}: finding its entities failed ({e}); left for now", flush=True)
        return done

    def close(self) -> None:
        if self.names is not None:
            self.names.close()

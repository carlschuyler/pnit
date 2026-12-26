"""A name's dictionary form, for looking up a name the names table doesn't have as written: a
declined "Праге" ("in Prague") is "Прага", which Wikipedia's titles do have. From spaCy's trained
pipeline for the language (its lemmatizer), each loaded the first time its language comes up."""

from __future__ import annotations

import gc
import logging
from typing import Any, Callable

log = logging.getLogger("pnit.enrich")

# The languages of the stories whose names change form (case, number), with a spaCy pipeline that
# has a lemmatizer. Each is a dependency (pyproject.toml). Not here: languages whose names don't
# change (en, ko, ja, zh) and those with no spaCy pipeline (bg, hu, lv, et).
MODELS = {
    "de": "de_core_news_sm", "el": "el_core_news_sm", "es": "es_core_news_sm", "fi": "fi_core_news_sm",
    "fr": "fr_core_news_sm", "it": "it_core_news_sm", "lt": "lt_core_news_sm", "nl": "nl_core_news_sm",
    "pt": "pt_core_news_sm", "ro": "ro_core_news_sm", "ru": "ru_core_news_sm", "sv": "sv_core_news_sm",
    "uk": "uk_core_news_sm",
}
EXCLUDE = ["ner", "parser", "senter"]  # the lemmatizer needs only the tagger / morphologizer before it


class Lemmas:
    """lemma(name, language): the name's dictionary form in that language, '' when there's no model
    for it or the form is the same. load: model name -> spaCy pipeline (spacy.load by default).
    one_at_a_time: keep only the last language's pipeline loaded, freeing the one before (and its
    lemmas) when another language comes up, for a machine short of memory (`--by-language`)."""

    def __init__(self, load: Callable[[str], Any] | None = None, one_at_a_time: bool = False) -> None:
        self._load = load
        self._one = one_at_a_time
        self._nlp: dict[str, Any] = {}
        self._cache: dict[tuple[str, str], str] = {}

    def _pipeline(self, language: str) -> Any:
        model = MODELS.get(language)
        if not model:
            return None
        if language not in self._nlp:
            if self._one and self._nlp:
                self.free()
            try:
                if self._load:
                    self._nlp[language] = self._load(model)
                else:
                    import spacy  # here, so the rest of the enricher (and its tests) runs without it

                    self._nlp[language] = spacy.load(model, exclude=EXCLUDE)
            except OSError:  # not installed
                log.warning("No spaCy model %s: %s names are looked up only as written", model, language)
                self._nlp[language] = None
        return self._nlp[language]

    def free(self) -> None:
        """Drop every loaded pipeline and the lemmas found, and give their memory back."""
        if self._nlp:
            log.info("Freeing the lemmatizers for %s", ", ".join(sorted(self._nlp)))
        self._nlp.clear()
        self._cache.clear()
        gc.collect()

    def loaded(self) -> list[str]:
        return sorted(self._nlp)

    def lemma(self, name: str, language: str) -> str:
        key = (language, name)
        if key not in self._cache:
            nlp = self._pipeline(language.split("-")[0].lower())
            form = "".join(t.lemma_ + t.whitespace_ for t in nlp(name)).strip() if nlp else ""
            self._cache[key] = form if form and form.casefold() != name.casefold() else ""
        return self._cache[key]

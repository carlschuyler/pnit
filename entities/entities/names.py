"""Names in a story's text: what spaCy's multilingual NER model tags, else runs of capitalised
words."""

from __future__ import annotations

import re
from typing import Any, Iterable

from pnitlib.analysis import _WORD_ANY_RE, STOPWORDS, prefer_entity_kind

MODEL = "xx_ent_wiki_sm"  # spaCy's multilingual NER model (WikiNER), small and CPU-only
LABELS = frozenset({"PER", "LOC", "ORG", "MISC"})
PIPE_BATCH = 64  # texts the model tags at a time

_NAME_TOKEN_RE = re.compile(r"[^\W\d_][\w'’.-]*|[.!?:;|«»“”\"()]")
# Lower-case words allowed inside a name: "Bank of England", "Ursula von der Leyen".
NAME_PARTICLES = frozenset("of de da del della di du la le van von der den bin al el y".split())  # noqa: SIM905
MAX_NAME_WORDS = 4
# Stopwords trimmed from the ends of a name ("The", "In"); "New" starts too many names to trim.
NAME_TRIM = STOPWORDS - {"new"}


def entity_candidates(text: str) -> list[str]:
    """Runs of up to MAX_NAME_WORDS capitalised words (particles allowed inside) in any cased
    script, in order. Longer runs are title-case headlines, not names, and are skipped;
    leading and trailing stopwords ("The", "In") are trimmed."""
    names: list[str] = []
    run: list[str] = []

    def flush() -> None:
        while run and (run[-1].lower() in NAME_PARTICLES or run[-1].lower() in NAME_TRIM):
            run.pop()
        while run and run[0].lower() in NAME_TRIM:
            run.pop(0)
        if 0 < len(run) <= MAX_NAME_WORDS:
            names.append(" ".join(run).rstrip("."))
        run.clear()

    for token in _NAME_TOKEN_RE.findall(text):
        word = token.rstrip(".")
        if word[:1].isupper() or (run and word.lower() in NAME_PARTICLES):
            run.append(word)
        else:
            flush()
            continue
        if token.endswith(".") and len(word) > 1 and not word.isupper():
            flush()  # end of a sentence, not an initial or acronym
    flush()
    return names


def common_words(texts: Iterable[str]) -> set[str]:
    """Words that appear lower-case in texts: one-word names spelled like them ("Police")
    are ordinary words, not entities."""
    return {w for t in texts for w in _WORD_ANY_RE.findall(t) if w[:1].islower()}


class Finder:
    """Names in texts: the spans MODEL tags (people, places, organisations, other names) or,
    where it tags none, capitalised runs that aren't ordinary words of the text's language
    (common: language -> common_words). nlp is the spaCy pipeline, loaded on first use.
    Each name is returned with its NER kind (PER, LOC, ORG, MISC), or '' for the capitalised
    fallback."""

    def __init__(self, common: dict[str, set[str]], nlp: Any = None) -> None:
        self.common, self.nlp = common, nlp

    def names(self, texts: list[tuple[str, str]]) -> list[list[tuple[str, str]]]:
        """The distinct (name, kind) pairs in each (text, language), in order. kind is empty
        when the name came from the capitalised-run fallback."""
        return [distinct(m) for m in self.mentions(texts)]

    def mentions(self, texts: list[tuple[str, str]]) -> list[list[tuple[str, str, int, int]]]:
        """Each (text, language)'s names where they are: (name, kind, start, end) in the text, in
        order. The model's spans; else each whole-word place of a capitalised run."""
        if self.nlp is None:
            import spacy  # here, so the rest of the enricher (and its tests) runs without it

            self.nlp = spacy.load(MODEL)
        found = []
        for (text, language), doc in zip(texts, self.nlp.pipe([t for t, _ in texts], batch_size=PIPE_BATCH)):
            tagged = []
            for e in doc.ents:
                name = e.text.strip()
                if e.label_ in LABELS and name:
                    start = e.start_char + len(e.text) - len(e.text.lstrip())
                    tagged.append((name, e.label_, start, start + len(name)))
            found.append(tagged or capitalised_mentions(text, self.common.get(language, set())))
        return found


def capitalised_mentions(text: str, common: set[str]) -> list[tuple[str, str, int, int]]:
    """The fallback where a model tags nothing: each whole-word place of a capitalised run (entity_candidates)
    that isn't an ordinary word of the text's language (common), as (name, '', start, end), in order."""
    names = [n for n in dict.fromkeys(entity_candidates(text)) if n and (" " in n or n.lower() not in common)]
    return sorted(((n, "", m.start(), m.end()) for n in names
                   for m in re.finditer(rf"(?<!\w){re.escape(n)}(?!\w)", text)), key=lambda m: m[2])


def distinct(mentions: list[tuple[str, str, int, int]]) -> list[tuple[str, str]]:
    """The distinct names of mentions, in order, each with its kind: of a name tagged twice, the
    preferred one (see prefer_entity_kind)."""
    by_name: dict[str, str] = {}
    for name, kind, _start, _end in mentions:
        by_name[name] = prefer_entity_kind(by_name[name], kind) if name in by_name else kind
    return list(by_name.items())

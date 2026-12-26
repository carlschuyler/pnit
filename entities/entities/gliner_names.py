"""Names in a story's text by GLiNER, a transformer that tags the spans of the labels it's given (zero-shot), on a
GPU when there is one. GlinerFinder has Finder's interface (mentions), so resolving and placing names is the same
for either; `pnit enrich --compare-ner` compares the two. gliner (and the PyTorch it brings) isn't one of the
library's dependencies: it's imported on first use, so everything else runs without it."""

from __future__ import annotations

import bisect
import re
from collections.abc import Callable, Iterable
from typing import Any

from .names import LABELS, capitalised_mentions

MODEL = "urchade/gliner_multi-v2.1"  # multilingual (mDeBERTa), Apache-2.0
# GLiNER's labels -> the kinds the rest of pnit knows (PER, LOC, ORG, MISC: spaCy's, from WikiNER).
KINDS = {"person": "PER", "organization": "ORG", "location": "LOC", "event": "MISC", "product": "MISC"}
THRESHOLD = 0.5  # the score a span needs
BATCH = 8  # windows tagged at a time
# GLiNER reads at most MAX_TOKENS of its words (the model's config.max_len) and drops the rest of a text, with a
# warning. Its words aren't spaced words: gliner 0.2's splitter (WhitespaceTokenSplitter) is TOKEN, so punctuation
# is a word of its own, and so is each combining mark of the Indic scripts (not \w in Python), which puts a Hindi or
# Tamil word at 4-5 of GLiNER's. So a text goes in windows of at most BUDGET of them, cut at a sentence's end where
# one is in the window's second half. The model's own splitter counts them where it has one (see _splitter).
TOKEN = re.compile(r"\w+(?:[-_]\w+)*|\S")
MAX_TOKENS = 384
BUDGET = 345  # of MAX_TOKENS (or the model's max_len, times the same 0.9): room for a splitter that counts differently
# Scripts without spaces between words (Chinese, Japanese, Thai) go in windows of this many characters instead:
# spaced, each is a word of GLiNER's (see spaced).
WINDOW_UNSPACED = 300
WINDOW = 1200  # characters: the windows before they were counted in tokens (char_windows; see enrich --redo-truncated)
_SENTENCE_END = re.compile(r"(?<=[.!?。！？।॥])\s+|(?<=[。！？])|\n+")
Split = Callable[[str], Iterable[tuple[int, int]]]  # a text's words, as (start, end)


def token_spans(text: str) -> list[tuple[int, int]]:
    """text's words as GLiNER's splitter (TOKEN) makes them: (start, end) each."""
    return [m.span() for m in TOKEN.finditer(text)]


def unspaced(text: str) -> bool:
    """Whether text is in a script without spaces between words (Chinese, Japanese, Thai, Burmese, Khmer)."""
    return text.count(" ") < len(text) / 50


def spaced(chunk: str) -> str:
    """An unspaced chunk with a space after each character, so GLiNER (which splits words at spaces) sees each as a
    word and finds where names begin and end itself. Character i is at 2i; see unspace."""
    return " ".join(chunk)


def unspace(start: int, end: int) -> tuple[int, int]:
    """A span [start, end) of spaced(chunk), in chunk."""
    return start // 2, (end - 1) // 2 + 1


def uses_capitals(text: str) -> bool:
    """Whether text writes capitals (at least 1% of its letters): Latin, Cyrillic, Greek, Armenian do. Georgian has
    capitals in Unicode (Mtavruli) but hardly uses them, so its letters all read as lower case: not one of these."""
    letters = [c for c in text if c.isalpha()]
    return bool(letters) and sum(c.isupper() for c in letters) >= len(letters) / 100


def lower_case(name: str) -> bool:
    """A name with cased letters but no capital ("police", "government"): in a script with capitals, an ordinary
    word, not a name (GLiNER tags some; "de Gaulle" has a capital, so it stays)."""
    return any(c.islower() for c in name) and not any(c.isupper() for c in name)


def windows(text: str, budget: int = BUDGET, split: Split = token_spans) -> list[tuple[int, str]]:
    """The text in windows of at most budget of GLiNER's words (split: its splitter), each cut at a sentence's end
    where one is in its second half, else after its last word, as (offset in text, window). An unspaced script's
    are char_windows."""
    if not text:
        return []
    if unspaced(text):
        return char_windows(text)
    spans = list(split(text))
    starts = [a for a, _ in spans]
    out, start, i = [], 0, 0  # i: the first word not in a window yet
    while start < len(text):
        if len(spans) - i <= budget:
            end = len(text)
        else:
            hard = spans[i + budget - 1][1]  # after the window's last word
            cuts = [m.end() for m in _SENTENCE_END.finditer(text, spans[i + budget // 2][0], hard)]
            end = cuts[-1] if cuts else hard
        out.append((start, text[start:end]))
        start, i = end, bisect.bisect_left(starts, end)
    return out


def char_windows(text: str) -> list[tuple[int, str]]:
    """The text in windows of about WINDOW characters (WINDOW_UNSPACED for an unspaced script), each cut at a
    sentence's end where one is near, as (offset in text, window)."""
    if not text:
        return []
    size = WINDOW_UNSPACED if unspaced(text) else WINDOW
    out, start = [], 0
    while start < len(text):
        end = min(start + size, len(text))
        if end < len(text):
            cuts = [m.end() for m in _SENTENCE_END.finditer(text, start + size // 2, end)]
            if cuts:
                end = cuts[-1]
        out.append((start, text[start:end]))
        start = end
    return out


def truncated(text: str, max_tokens: int = MAX_TOKENS) -> bool:
    """Whether GLiNER cut any of text's char_windows short (more than max_tokens of its words), as enrich did before
    its windows were counted in words. An unspaced script's, spaced, are a word a character: never."""
    return not unspaced(text) and any(len(token_spans(w)) > max_tokens for _, w in char_windows(text))


def _splitter(model: Any) -> tuple[Split, int]:
    """The model's own word splitter, as (start, end) spans, and its budget (0.9 of its max_len); else token_spans and
    BUDGET. gliner 0.2's yields (word, start, end); one that doesn't is left for token_spans."""
    max_len = getattr(getattr(model, "config", None), "max_len", None)
    budget = int(max_len * BUDGET / MAX_TOKENS) if isinstance(max_len, int) and max_len > 0 else BUDGET
    words = getattr(getattr(model, "data_processor", None), "words_splitter", None)
    if callable(words):
        try:
            shaped = [tuple(w[1:3]) for w in words("ab, c")] == [(0, 2), (2, 3), (4, 5)]
        except Exception:  # noqa: BLE001 - not the shape expected: count with TOKEN
            shaped = False
        if shaped:
            return (lambda text: [(w[1], w[2]) for w in words(text)]), budget
    return token_spans, budget


class GlinerFinder:
    """Names in texts: the spans GLiNER tags as KINDS (not those all lower case: see lower_case; an unspaced script's
    tagged a character at a time: see spaced) or, where it tags none, capitalised runs that aren't ordinary
    words of the text's language (common), as Finder does. model is GLiNER's, loaded on first use (on device:
    "cuda" when PyTorch sees a GPU, else "cpu"; or as given). Each name is returned with its kind, or '' for the
    capitalised fallback."""

    def __init__(self, common: dict[str, set[str]], model: Any = None, device: str | None = None,
                 threshold: float = THRESHOLD) -> None:
        self.common, self.model, self.device, self.threshold = common, model, device, threshold
        self.split: Split | None = None  # the model's words (see _splitter), once it's loaded
        self.budget = BUDGET

    def _load(self) -> Any:
        import torch
        from gliner import GLiNER

        self.device = self.device or ("cuda" if torch.cuda.is_available() else "cpu")
        model = GLiNER.from_pretrained(MODEL)
        return model.to(self.device)

    def _tag(self, chunks: list[str]) -> list[list[dict]]:
        """GLiNER's spans in each chunk: dicts with start, end, text, label, score."""
        predict = getattr(self.model, "inference", None) or self.model.batch_predict_entities
        out: list[list[dict]] = []
        for i in range(0, len(chunks), BATCH):
            out += predict(chunks[i:i + BATCH], list(KINDS), threshold=self.threshold, batch_size=BATCH)
        return out

    def mentions(self, texts: list[tuple[str, str]]) -> list[list[tuple[str, str, int, int]]]:
        """Each (text, language)'s names where they are: (name, kind, start, end) in the text, in order."""
        if self.model is None:
            self.model = self._load()
        if self.split is None:
            self.split, self.budget = _splitter(self.model)
        pieces = [(n, offset, chunk, unspaced(text)) for n, (text, _) in enumerate(texts)
                  for offset, chunk in windows(text, self.budget, self.split)]
        capitals = [uses_capitals(text) for text, _ in texts]  # only there is a lower-case name an ordinary word
        tagged: list[list[tuple[str, str, int, int]]] = [[] for _ in texts]
        inputs = [spaced(chunk) if apart else chunk for _, _, chunk, apart in pieces]
        for (n, offset, chunk, apart), spans in zip(pieces, self._tag(inputs)):
            for s in spans:
                kind = KINDS.get(s["label"])
                at, to = unspace(s["start"], s["end"]) if apart else (s["start"], s["end"])
                raw = chunk[at:to]
                name = raw.strip()
                if kind in LABELS and name and not (capitals[n] and lower_case(name)):
                    start = offset + at + len(raw) - len(raw.lstrip())
                    tagged[n].append((name, kind, start, start + len(name)))
        found = []
        for (text, language), spans in zip(texts, tagged):
            spans = sorted(set(spans), key=lambda m: (m[2], -m[3]))
            found.append(spans or capitalised_mentions(text, self.common.get(language, set())))
        return found


def combined(a: list, b: list) -> list:
    """One text's names from two finders: every span either tagged (a's kind where both tagged the same span), in
    order; where neither tagged any, the fallback's (capitalised runs: the same for both)."""
    tagged: dict[tuple[int, int], tuple] = {}
    for m in (*a, *b):
        if m[1]:
            tagged.setdefault((m[2], m[3]), m)
    return sorted(tagged.values(), key=lambda m: (m[2], -m[3])) if tagged else (a or b)


class BothFinder:
    """Names in texts from spaCy's NER and GLiNER together (combined): each finds names the other misses (see
    `pnit enrich --compare-ner`). Finder's interface."""

    def __init__(self, spacy: Any, gliner: Any) -> None:
        self.spacy, self.gliner = spacy, gliner
        self.common = spacy.common

    def names(self, texts: list[tuple[str, str]]) -> list[list[tuple[str, str]]]:
        from .names import distinct

        return [distinct(m) for m in self.mentions(texts)]

    def mentions(self, texts: list[tuple[str, str]]) -> list[list[tuple[str, str, int, int]]]:
        return [combined(a, b) for a, b in zip(self.spacy.mentions(texts), self.gliner.mentions(texts))]


def gliner_available() -> str:
    """'' when GLiNER can run here on a GPU (gliner installed, PyTorch sees CUDA), else why not."""
    try:
        import gliner  # noqa: F401
        import torch
    except ImportError:
        return "gliner isn't installed (the gliner extra)"
    return "" if torch.cuda.is_available() else "PyTorch sees no GPU"

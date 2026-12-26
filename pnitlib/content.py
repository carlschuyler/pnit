"""A story's text and image, read from its body and raw payload. No database."""

from __future__ import annotations

import html
import json
import re
import urllib.parse
import xml.etree.ElementTree as ET

from pnitlib.db import Row
from pnitlib.feeds import _TAG_RE, _localname
from pnitlib.model import Document

MRSS_NS = "http://search.yahoo.com/mrss/"


def article_paragraphs(body: str | None) -> list[str]:
    """A story body as the raw text page shows it: plain paragraphs, no markup, whitespace collapsed."""
    text = re.sub(r"(?i)<\s*(br|/p|/div|/li|/h[1-6])\s*/?>", "\n\n", body or "")
    return [p for p in (" ".join(html.unescape(_TAG_RE.sub(" ", p)).split()) for p in re.split(r"\n\s*\n", text)) if p]


def word_count(body: str | None) -> int:
    """A story body's words: its raw text (article_paragraphs) split on whitespace, so a language
    written without spaces (Chinese, Japanese) counts a sentence or more as one."""
    return sum(len(p.split()) for p in article_paragraphs(body))


INDEXED_WORD_MAX = 2047  # characters: Postgres full-text search skips longer words (with a notice)
LONG_WORD_SHOWN = 120  # characters of a long word kept for a person to look at
_LONG_WORD_RE = re.compile(r"\S{%d,}" % (INDEXED_WORD_MAX + 1))


def long_words(text: str | None) -> list[tuple[int, int, str]]:
    """Runs without whitespace in text longer than INDEXED_WORD_MAX: (start, characters, the first
    LONG_WORD_SHOWN). Postgres's parser also splits on some punctuation, so not every one is a word
    it skips; every word it skips is one of these."""
    return [(m.start(), len(m.group()), m.group()[:LONG_WORD_SHOWN]) for m in _LONG_WORD_RE.finditer(text or "")]


_IMG_RE = re.compile(r"<img\b[^>]*>", re.IGNORECASE)
_SRC_RE = re.compile(r"""\bsrc=["']([^"']+)["']""", re.IGNORECASE)
_PIXEL_RE = re.compile(r"""\b(width|height)=["']?1["'\s>/]""", re.IGNORECASE)
# Inline <img>s that are decoration, not the story's picture.
_JUNK_IMG_RE = re.compile(r"emoji|icon|share|button|badge|feedburner|pixel", re.IGNORECASE)


def _first_img_src(markup: str) -> str:
    """src of the first <img> in an HTML fragment, skipping pixels, icons and emoji."""
    for tag in _IMG_RE.findall(markup):
        src = _SRC_RE.search(tag)
        if src and not _PIXEL_RE.search(tag) and not _JUNK_IMG_RE.search(tag):
            return html.unescape(src.group(1))
    return ""


def _is_image(el: ET.Element) -> bool:
    return el.get("medium") == "image" or el.get("type", "").startswith("image/")


def _feed_item_image(raw: str) -> str:
    """Image URL from an RSS <item> / Atom <entry>: Media RSS, image enclosures."""
    try:
        item = ET.fromstring(raw)
    except ET.ParseError:
        return ""
    for el in item.iter():
        url = el.get("url") or el.get("href") or ""
        if not url:
            continue
        name = _localname(el.tag)
        if el.tag.startswith("{" + MRSS_NS + "}"):
            # media:content without medium/type is usually an image; video/audio say so.
            if name == "thumbnail" or (name == "content" and (_is_image(el) or not (el.get("medium") or el.get("type")))):
                return url
        elif (name == "enclosure" or (name == "link" and el.get("rel") == "enclosure")) and _is_image(el):
            return url
    return ""


def _nyt_image(payload: dict) -> str:
    media = payload.get("multimedia")
    if isinstance(media, dict):  # Article Search
        return ((media.get("default") or {}).get("url")) or ""
    # Top Stories: a list of renditions. Take the smallest that is still tile-sized.
    images = [m for m in media or [] if m.get("type") == "image" and m.get("url")]
    if not images:
        return ""
    big_enough = [m for m in images if (m.get("width") or 0) >= 400]
    pick = min(big_enough, key=lambda m: m["width"]) if big_enough else max(images, key=lambda m: m.get("width") or 0)
    return pick["url"]


def image_url(r: Row) -> str:
    """Best image for a stored story, read from its raw payload (no refetch needed)."""
    raw = r["raw_payload"] or ""
    kind = r["source_type"]
    try:
        if kind == "guardian":
            return (json.loads(raw).get("fields") or {}).get("thumbnail", "")
        if kind in ("nyt", "nyt-search"):
            return _nyt_image(json.loads(raw))
        if kind == "apify":
            return json.loads(raw).get("image") or ""
    except (ValueError, AttributeError):
        return ""
    # RSS/Atom: explicit media first, then the first <img> in the body or full content.
    url = _feed_item_image(raw) or _first_img_src(r["body"] or "") or _first_img_src(html.unescape(raw))
    return urllib.parse.urljoin(r["canonical_url"] or "", url) if url else ""


def document_image(d: Document) -> str:
    """A fetched story's image, as image_url finds it in a stored one."""
    return image_url({"source_type": d.source_type, "body": d.body, "canonical_url": d.canonical_url,
                      "raw_payload": d.raw_payload})


_WS_RE = re.compile(r"\s+")


# WordPress appends "The post <title> appeared first on <site>." to feed bodies.
_WP_FOOTER_RE = re.compile(r"\s*The post .* appeared first on .*$")


def summarize(body: str, limit: int = 280) -> str:
    """Plain-text summary of an HTML (or plain) feed body, cut at a word boundary."""
    text = html.unescape(_TAG_RE.sub(" ", body or ""))
    text = _WS_RE.sub(" ", text).strip()
    text = _WP_FOOTER_RE.sub("", text)
    if len(text) <= limit:
        return text
    return text[:limit].rsplit(" ", 1)[0] + "…"

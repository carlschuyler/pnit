from __future__ import annotations

import gzip
import hashlib
import html
import json
import os
import re
import urllib.request
import xml.etree.ElementTree as ET
from collections.abc import Callable
from datetime import datetime
from email.utils import parsedate_to_datetime
from typing import NamedTuple

from pnitlib.config import ATOM_NS, FEEDS_PATH, USER_AGENT
from pnitlib.model import Document

_TAG_RE = re.compile(r"<[^>]+>")


# --------------------------------------------------------------------------- #
# Feed parsing (RSS 2.0 + Atom)
# --------------------------------------------------------------------------- #
def _text(el: ET.Element | None) -> str:
    if el is None or el.text is None:
        return ""
    return el.text.strip()


def _localname(tag: str) -> str:
    return tag.rsplit("}", 1)[-1] if "}" in tag else tag


def _normalize_date(value: str) -> str:
    """Return an ISO 8601 string, or '' if unparseable."""
    value = value.strip()
    if not value:
        return ""
    # RSS: RFC 822 (e.g. "Wed, 29 Jul 2026 12:00:00 GMT")
    try:
        dt = parsedate_to_datetime(value)
        if dt is not None:
            return dt.isoformat()
    except (TypeError, ValueError):
        pass
    # Atom: ISO 8601 (e.g. "2026-07-29T12:00:00Z")
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).isoformat()
    except ValueError:
        return ""


def _make_id(source: str, guid: str, link: str, title: str) -> str:
    if guid:
        return guid
    if link:
        return link
    return "sha1:" + hashlib.sha1(f"{source}\n{title}".encode()).hexdigest()


def parse_feed(raw: bytes) -> list[Document]:
    root = ET.fromstring(raw)
    tag = _localname(root.tag).lower()
    if tag == "rss":
        return _parse_rss(root)
    if tag == "feed":
        return _parse_atom(root)
    # Some RSS variants (RDF/RSS 1.0) use a different root; try items anyway.
    if tag == "rdf":
        return _parse_rss(root)
    raise ValueError(f"Unrecognized feed root element: <{tag}>")


def _language(code: str | None) -> str:
    """Primary subtag of a language tag, lower-cased: "en-US" -> "en"."""
    return re.split(r"[-_]", (code or "").strip(), maxsplit=1)[0].lower()


def _site(url: str | None) -> str:
    """url if it is an absolute http(s) URL, else ""."""
    url = (url or "").strip()
    return url if url.startswith(("http://", "https://")) else ""


def _plain(text: str) -> str:
    """Text without HTML tags or entities, its whitespace collapsed."""
    return " ".join(html.unescape(_TAG_RE.sub(" ", text)).split())


def _find_by_localname(parent: ET.Element, name: str) -> ET.Element | None:
    for el in parent:
        if _localname(el.tag).lower() == name:
            return el
    return None


# An item's or entry's child (local name) -> (the field it sets, how to read it, whether the
# first non-empty one wins; else the last does). <category> is read apart: each adds a tag.
_Fields = dict[str, tuple[str, Callable[[ET.Element], str], bool]]
_RSS_FIELDS: _Fields = {
    "title": ("title", _text, False),
    "source": ("publisher", _text, False),
    "link": ("link", lambda el: _text(el) or el.get("href", ""), False),
    "description": ("body", _text, True),
    "encoded": ("body", _text, True),
    "summary": ("body", _text, True),
    "pubdate": ("pubdate", _text, False),
    "date": ("pubdate", _text, False),
    "guid": ("guid", _text, False),
    "author": ("author", _text, True),
    "creator": ("author", _text, True),
}
_ATOM_FIELDS: _Fields = {
    "title": ("title", _text, False),
    "summary": ("body", _text, True),
    "content": ("body", _text, True),
    "published": ("published", _text, False),
    "updated": ("updated", _text, False),
    "id": ("guid", _text, False),
    "author": ("author", lambda el: _text(el.find(f"{{{ATOM_NS}}}name")), True),
}


def _fields(el: ET.Element, table: _Fields, tag: Callable[[ET.Element], str]) -> tuple[dict[str, str], list[str]]:
    """el's fields (see _RSS_FIELDS), each "" when absent, and its tags (tag: a category's)."""
    found = {field: "" for field, _read, _first in table.values()}
    tags: list[str] = []
    for child in el:
        name = _localname(child.tag).lower()
        if name == "category":
            t = tag(child)
            if t:
                tags.append(t)
        elif name in table:
            field, read, first = table[name]
            if not (first and found[field]):
                found[field] = read(child)
    return found, tags


def _rss_channel(root: ET.Element) -> tuple[str, str, str, str]:
    """The feed's source name, language, site and about."""
    # <channel> may be namespaced (RSS 1.0 / RDF), so match by local name.
    channel = _find_by_localname(root, "channel")
    scope = channel if channel is not None else root
    source = _text(_find_by_localname(scope, "title")) or "Unknown"
    language = _language(_text(_find_by_localname(scope, "language")))
    # The channel's <link> text; skip text-less ones such as <atom:link rel="self" href=…/>.
    site = next((_site(_text(el)) for el in scope if _localname(el.tag).lower() == "link" and _text(el)), "")
    described = _find_by_localname(scope, "description")
    about = _plain("".join(described.itertext())) if described is not None else ""
    return source, language, site, about


def _without_publisher(title: str, body: str, publisher: str) -> tuple[str, str]:
    """Aggregators (Google News) name the publisher in <source>, append it to the title
    ("Headline - Reuters"), and give a body of just the headline link and publisher."""
    if publisher and title.endswith(f" - {publisher}"):
        title = title[: -len(f" - {publisher}")]
        if _plain(body) == f"{title} {publisher}":
            body = ""
    return title, body


def _parse_rss(root: ET.Element) -> list[Document]:
    source, language, site, about = _rss_channel(root)
    docs: list[Document] = []
    # RSS 2.0 items live under channel; RSS 1.0/RDF items are root children.
    for item in (el for el in root.iter() if _localname(el.tag).lower() == "item"):
        f, tags = _fields(item, _RSS_FIELDS, lambda el: _text(el) or el.get("term", ""))
        title, body = _without_publisher(f["title"], f["body"], f["publisher"])
        docs.append(Document(
            id=_make_id(source, f["guid"], f["link"], title), source=source, source_type="rss", title=title,
            body=body, author=f["author"], published_at=_normalize_date(f["pubdate"]), canonical_url=f["link"],
            tags=tags, language=language, site=site, about=about, raw_payload=ET.tostring(item, encoding="unicode"),
        ))
    return docs


def _atom_link(entry: ET.Element) -> str:
    """The entry's alternate link, else its first link with an href."""
    link = ""
    for child in entry:
        if _localname(child.tag).lower() == "link":
            href = child.get("href", "")
            if href and (child.get("rel", "alternate") == "alternate" or not link):
                link = href
    return link


def _parse_atom(root: ET.Element) -> list[Document]:
    title_el = next((child for child in root if _localname(child.tag).lower() == "title"), None)
    source = _text(title_el) or "Unknown"
    language = _language(root.get("{http://www.w3.org/XML/1998/namespace}lang"))
    site = next(
        (_site(el.get("href")) for el in root.findall(f"{{{ATOM_NS}}}link") if el.get("rel", "alternate") == "alternate"), ""
    )
    subtitle = root.find(f"{{{ATOM_NS}}}subtitle")
    about = _plain("".join(subtitle.itertext())) if subtitle is not None else ""
    docs: list[Document] = []
    for entry in root.findall(f"{{{ATOM_NS}}}entry"):
        f, tags = _fields(entry, _ATOM_FIELDS, lambda el: el.get("term", "") or _text(el))
        link = _atom_link(entry)
        docs.append(Document(
            id=_make_id(source, f["guid"], link, f["title"]), source=source, source_type="rss", title=f["title"],
            body=f["body"], author=f["author"], published_at=_normalize_date(f["published"] or f["updated"]),
            canonical_url=link, tags=tags, language=language, site=site,
            raw_payload=ET.tostring(entry, encoding="unicode"),
        ))
    return docs


# --------------------------------------------------------------------------- #
# Fetching
# --------------------------------------------------------------------------- #
def fetch_url(url: str, timeout: int = 30) -> bytes:
    """The body at url, decompressed when the server gzipped it (some do though not asked to)."""
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        body = resp.read()
        encoding = (resp.headers.get("Content-Encoding") or "").strip().lower()
    return gzip.decompress(body) if encoding in ("gzip", "x-gzip") else body


class Feed(NamedTuple):
    url: str
    name: str  # overrides the feed's own title; "" to keep it
    language: str  # overrides the language the feed declares; "" to keep it
    labels: tuple[str, ...]  # e.g. ("starter", "tech"): see STARTER_LABEL
    country: str = ""  # ISO 3166 code of the country it covers, upper case; "" if international


_FEED_OPTION_RE = re.compile(r"(lang|label|country)=(\S+)")


def parse_feed_line(line: str) -> Feed | None:
    """One feeds.txt line as a Feed, or None when it is blank or a comment."""
    line = line.strip()
    if not line or line.startswith("#"):
        return None
    url, *words = line.split()
    language, country, labels = "", "", []
    while words and (m := _FEED_OPTION_RE.fullmatch(words[-1])):
        words.pop()
        if m.group(1) == "lang":
            language = _language(m.group(2))
        elif m.group(1) == "country":
            country = m.group(2).upper()
        else:
            labels.insert(0, m.group(2))
    return Feed(url, " ".join(words), language, tuple(labels), country)


def read_feeds_file(path: str = FEEDS_PATH) -> list[Feed]:
    """A line is a URL, optionally followed by a source name, then any number of
    lang=<code>, country=<code> and label=<label> options (label repeats)."""
    if not os.path.exists(path):
        return []
    feeds: list[Feed] = []
    with open(path, "r", encoding="utf-8") as f:
        for line in f:
            feed = parse_feed_line(line)
            if feed:
                feeds.append(feed)
    return feeds


def feed_matches_source(feed: Feed, source: str, feed_keys: set[str]) -> bool:
    """True when this feeds.txt line is that source: its recorded name (the override
    a fetch stores, or the URL when the line names none) or its URL is one of feed_keys
    (pnit_feed_status / the source's site, when that site is itself a feed)."""
    if feed.url in feed_keys or feed.name == source:
        return True
    return feed.name == "" and feed.url == source


def remove_matching_feed_lines(text: str, match: Callable[[Feed], bool]) -> tuple[str, list[str]]:
    """Drop feed lines for which match is true. Comments and every other line stay as written.
    A blank-line-separated block left with no feed line is removed too, heading included
    (the # Security heading went with the CISA feed). Returns (new text, removed lines).
    Text with nothing to remove is returned unchanged."""
    nl = "\r\n" if "\r\n" in text else "\n"
    removed: list[str] = []
    kept: list[list[str] | None] = []
    dropped_block = False
    for block in _blocks(text):
        stay = block if block is None else _filter_block(block, match, removed)
        if block is not None and stay is None:
            dropped_block = True
        else:
            kept.append(stay)
    if not removed:
        return text, []
    if dropped_block:
        kept = _collapse_blanks(kept)
    parts = [line for block in kept for line in ([""] if block is None else block)]
    result = nl.join(parts)
    if text.endswith(("\n", "\r\n")):
        result += nl
    return result, removed


def _blocks(text: str) -> list[list[str] | None]:
    """text's lines in blank-line-separated blocks, each blank line a None between them."""
    blocks: list[list[str] | None] = []
    buf: list[str] = []
    for line in text.splitlines():
        if line.strip() == "":
            if buf:
                blocks.append(buf)
                buf = []
            blocks.append(None)
        else:
            buf.append(line)
    if buf:
        blocks.append(buf)
    return blocks


def _filter_block(block: list[str], match: Callable[[Feed], bool], removed: list[str]) -> list[str] | None:
    """The block's lines without the matching feed lines (added to removed); None when it lost
    some and has no feed line left, so it goes whole."""
    stay: list[str] = []
    for line in block:
        feed = parse_feed_line(line)
        if feed is not None and match(feed):
            removed.append(line.strip())
        else:
            stay.append(line)
    if len(stay) < len(block) and not any(parse_feed_line(line) for line in stay):
        return None
    return stay


def _collapse_blanks(blocks: list[list[str] | None]) -> list[list[str] | None]:
    """Runs of blank lines as one, and none at either end."""
    collapsed: list[list[str] | None] = []
    for block in blocks:
        if block is None and collapsed and collapsed[-1] is None:
            continue
        collapsed.append(block)
    while collapsed and collapsed[0] is None:
        collapsed.pop(0)
    while collapsed and collapsed[-1] is None:
        collapsed.pop()
    return collapsed


def fetch_json(url: str, timeout: int = 30) -> dict:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))

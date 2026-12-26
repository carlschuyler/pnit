from __future__ import annotations

from dataclasses import dataclass, field


# --------------------------------------------------------------------------- #
# Document model (mirrors docs/VISION.md)
# --------------------------------------------------------------------------- #
@dataclass
class Document:
    id: str
    source: str
    source_type: str
    title: str
    body: str
    author: str
    published_at: str  # ISO 8601, empty string if unknown
    canonical_url: str
    tags: list[str] = field(default_factory=list)
    language: str = ""
    raw_payload: str = ""
    site: str = ""  # the publication's website (from the feed), not stored per document
    about: str = ""  # the feed's own description of itself (RSS channel description, Atom subtitle)
    owner: str = ""  # user whose personal feed it came from, shown only to them; "" for everyone

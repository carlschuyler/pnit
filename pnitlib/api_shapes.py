from __future__ import annotations

import os
import types
from typing import Any, Callable, TypedDict, Union, get_args, get_origin, get_type_hints

from pnitlib.config import HERE


# --------------------------------------------------------------------------- #
# API shapes: the JSON each endpoint sends, declared once. run-dev.sh writes them to
# ui/src/api.ts for the UI's TypeScript, and with PNIT_CHECK_API=1 (the tests, run-dev.sh)
# every response is checked against its shape, so the two can't drift apart unnoticed.
# --------------------------------------------------------------------------- #
class SourceInfo(TypedDict):
    source: str
    count: int
    language: str
    labels: list[str]  # everyone's (an admin changes them)
    my_labels: list[str]  # the viewer's: everyone's with the labels they added, without those they took away
    site: str
    error: str
    country: str
    short: str  # its first sentence (short_about)
    description: str  # what its feed says about itself, "" if nothing
    described: bool  # its feed has been read since descriptions are kept (else description is not known yet)


class Story(TypedDict):
    id: str
    title: str
    url: str
    source: str
    published_at: str
    summary: str
    image: str


class TileTranslation(TypedDict):
    title: str
    summary: str
    language: str  # translated from: the story's language code (else its source's), "" if not known


class ListedStory(Story):
    liked: bool
    translation: TileTranslation | None  # its stored translation into ?to=, unless already in that language
    translations: list[str]  # the languages it has been translated into (none unless the user has translate on)
    pending: bool  # waiting in the translation queue for ?to= (not failed)
    language: str  # the story's language code (else its source's); "" if not known
    error: str  # why its translation into ?to= failed, "" if it hasn't


class GraphNode(Story):
    cluster: int
    liked: bool
    translation: TileTranslation | None
    translations: list[str]
    pending: bool
    language: str
    error: str


class GraphLink(TypedDict):
    source: int
    target: int
    weight: float


class Cluster(TypedDict):
    id: int
    size: int
    label: str


class Graph(TypedDict):
    nodes: list[GraphNode]
    links: list[GraphLink]
    clusters: list[Cluster]
    unlinked: int


class SourceStories(TypedDict):
    source: str
    language: str
    stories: int


class PersonalFeed(TypedDict):
    url: str
    name: str
    source: str


class ApiSource(TypedDict):
    source: str
    key: str
    key_set: bool
    active: bool


class Feature(TypedDict):
    name: str
    title: str
    description: str
    default: bool  # checked on a new mood; see FEATURE_DEFAULTS


class ClauseInfo(TypedDict):
    kind: str
    values: list[str]
    negated: bool


class MoodInfo(TypedDict):
    key: str  # what ?mood= and /api/moods take: the name if the user's own, PUBLIC_PREFIX + the name if public
    name: str
    public: bool
    clauses: list[str]  # each as rules.txt writes it
    parts: list[ClauseInfo]  # the same clauses, for a page to fill its controls with
    features: list[str]
    used_by: list[str]  # keys of the user's moods pointing at this one (`mood NAME`), which its changes reach
    watched: bool  # the user watches it (see pnitlib/watches.py)


class MoodList(TypedDict):
    default: str  # the key of the user's default mood; "" for every story
    matching: str  # the key of the mood the page's search is exactly; "" if none
    entity_labels: dict[str, str]  # each entity in an entity clause of these moods: its label
    moods: list[MoodInfo]
    available_features: list[Feature]


class Preferences(TypedDict):
    feeds: list[PersonalFeed]
    api_sources: list[ApiSource]
    features: list[str]  # Optional Features the user has on
    available_features: list[Feature]
    paywalled: list[str]  # sources labeled PAYWALL_LABEL
    paid: list[str]  # of those, the ones the user subscribes to
    guest: bool  # a guest account: no Personal Sources


class MonthStats(TypedDict):
    month: str
    stories: int
    body: int
    raw_payload: int


class LongWord(TypedDict):
    story: str
    source: str
    title: str
    url: str
    part: str  # title or body
    chars: int
    word: str  # its first characters (LONG_WORD_SHOWN)


class TableStats(TypedDict):
    table: str
    rows: int
    bytes: int
    columns: dict[str, int]


class BucketSource(TypedDict):
    source: str
    stories: int


class LengthBucket(TypedDict):
    low: int  # words, inclusive
    high: int | None  # words, inclusive; None: and longer
    stories: int
    sources: list[BucketSource]  # up to ten, most stories in this range first


class ArticleStats(TypedDict):
    stories: int
    empty: int  # stories with no words at all
    median: int
    p90: int
    longest: int
    buckets: list[LengthBucket]


class GuestLogin(TypedDict):
    name: str  # the name they gave
    signed_in_at: int  # epoch seconds
    username: str  # the guest account made for them ("" for sign-ins before each guest had their own)


class UserRole(TypedDict):
    username: str
    role: str  # "admin" (pnit_users.admin), "guest" (pnit_users.guest_until) or "user"
    last_active: int  # when they last used the app signed in (pnit_users.last_active), epoch seconds; 0: not since it was recorded
    features: list[str]  # their Optional Features on (the Admin page's Flags)
    flags: list[Feature]  # every Optional Feature, for the Flags dropdown
    available: list[str]  # the names of those they can have (ADMIN_ONLY ones only for an admin); the others are shown dimmed


class DataStats(TypedDict):
    stories: int
    oldest: str | None
    newest: str | None
    undated: int
    first_fetched: str | None
    last_fetched: str | None
    database_bytes: int
    months: list[MonthStats]
    tables: list[TableStats]
    long_words: list[LongWord]  # the longest LONG_WORDS_LISTED


class Entity(TypedDict):
    entity: str
    label: str
    kind: str
    stories: int
    filtered: int
    names: list[str]
    wikipedia: str


class EntityGroup(TypedDict):
    kind: str
    entities: int
    stories: int
    filtered: int


class EntityPage(TypedDict):
    total: int
    matched: int
    entities: list[Entity]
    groups: list[EntityGroup]


class CoveragePoint(TypedDict):
    entity: str
    label: str
    stories: int
    filtered: int
    wikipedia: str


class SourceDates(TypedDict):
    first: str
    last: str


class Coverage(TypedDict):
    points: list[CoveragePoint]
    matched: int


class DistributionPoint(TypedDict):
    entity: str
    label: str
    stories: int
    filtered: int
    idf: float


class Distribution(TypedDict):
    points: list[DistributionPoint]
    matched: int


class RelationNode(TypedDict):
    entity: str
    label: str
    kind: str  # PER, LOC, ORG, MISC or ''
    stories: int  # among the shown stories


class RelationLink(TypedDict):
    source: int  # indexes into nodes
    target: int
    stories: int  # shown stories both are in


class Relationships(TypedDict):
    nodes: list[RelationNode]
    links: list[RelationLink]
    stories: int  # the shown stories they're from
    matched: int  # entities in those stories (matching the search and kinds), before the limit


class PipelineStage(TypedDict):
    name: str  # what the pipeline is doing after its fetch: "enrich" (the new stories) or "copy" (to the site)
    done: int  # of total; 0 of 0: not known yet
    total: int
    detail: str  # its own words for what it's at (the copy: the table), "" if none
    started_at: int


class FetchStatus(TypedDict):
    last: int | None  # when new stories last reached the site (the pipeline's copy), or a fetch by hand finished
    running: bool
    continuous: bool  # the pipeline fetches every feed once an hour (percent: of this hour's round)
    percent: int | None
    requested: int | None  # when the oldest fetch request not taken yet was made
    stage: PipelineStage | None  # after the fetch: enriching or copying to the site (pnitlib/stage.py); None: neither


class FetchItem(TypedDict):
    name: str
    status: str
    added: int
    seen: int
    detail: str


class FetchChoice(TypedDict):
    key: str  # a feed's URL or a connector's name, as POST /api/fetch's feed= takes it; "personal": every personal one
    name: str
    language: str  # its own, else its source's; "" if not known
    country: str  # ISO 3166 code of the country it covers (feeds.txt, API_CONNECTOR_COUNTRIES); "" if none
    disabled: bool  # not fetched (see set_feed_disabled)


class StageStats(TypedDict):
    name: str  # "fetch" (a piece: a feed or connector), "enrich" (a pass) or "copy" (a copy)
    count: int  # pieces in the last hour
    average: float  # seconds each, on average
    stories: int  # stories they did: new ones fetched, enriched, changed ones copied
    busy: float  # their seconds in all


class VacuumWindow(TypedDict):
    count: int
    average: float  # seconds
    min: float
    max: float


class VacuumStats(TypedDict):
    last_at: int  # when the last vacuum started
    last_seconds: float
    day: VacuumWindow | None  # those of the last day; None: none
    week: VacuumWindow | None


class PipelineStats(TypedDict):
    hour: list[StageStats]  # the stages with work in the last hour, in order (pnitlib/stage.py, stage_stats)
    vacuum: VacuumStats | None  # None: none recorded


class FetchProgress(TypedDict):
    running: bool
    continuous: bool  # as FetchStatus's: items are this hour's round
    started_by: str
    started_at: int | None
    last: int | None
    requested: int | None
    stage: PipelineStage | None
    stats: PipelineStats
    items: list[FetchItem]


class FetchStarted(TypedDict):
    status: str


class ApiError(TypedDict):
    error: str


class Like(TypedDict):
    story: str
    liked: bool


class NewsItem(TypedDict):
    id: int  # 0: an Optional Feature an admin turned on for the user
    title: str
    text: str


class Me(TypedDict):
    username: str
    admin: bool  # pnit_users.admin: the Admin page, and changing everyone's source labels
    features: list[str]  # Optional Features on (header chrome)
    new_sources: list[str]  # starter sources just added to their My Sources, until they've seen the notice
    news: list[NewsItem]  # what's new since they last dismissed it (see pnitlib/news.py)


class NewsSeen(TypedDict):
    news: list[NewsItem]  # what's left to show: nothing


class Seen(TypedDict):
    new_sources: list[str]  # what's left to show: nothing


class Translation(TypedDict):
    title: str
    paragraphs: list[str]
    translated_at: int  # Unix time it was made
    requested_at: int  # Unix time it was asked for; 0: not known (made before that was kept)
    method: str  # "browser" (the reader's, on-device) or "server" (the translator); "": not known
    mentions: list[TranslationMention]  # the entities the enricher found in it (none until it has)


class TranslationMention(TypedDict):
    part: int  # 0: the title; 1…: the paragraphs
    start: int  # [start, end) in that part's text
    end: int
    entity: str  # its Wikidata id
    tip: str  # its canonical name and type (entity_tips)


class StoryEntities(TypedDict):
    stories: dict[str, list[str]]  # of the stories asked about, each one's entities (those with none left out)
    labels: dict[str, str]  # each of those entities' label


class WatchNews(TypedDict):
    key: str  # the watched mood's key
    name: str
    new: int  # stories fetched since the user last looked at it


class Watches(TypedDict):
    watches: list[WatchNews]


class Broaden(TypedDict):
    counts: dict[str, int]  # each language or source the search keeps out: how many stories it would add (only those adding any)


class TileTranslations(TypedDict):
    translated: dict[str, TileTranslation]  # of the stories asked about, those now translated into ?to=
    pending: list[str]  # those still waiting in the queue for it
    failed: dict[str, str]  # those whose request for it failed, each with why


class TranslationRequest(TypedDict):
    queued: bool  # waiting for the translator (false: the translation is already there)
    error: str  # why the translator couldn't, if it couldn't
    requested_at: int  # Unix time it was asked for (0 when not queued)


class ArticleText(TypedDict):
    title: str
    paragraphs: list[str]  # article_paragraphs: the raw text page's
    source: str
    published_at: str
    url: str
    language: str  # the story's language code (else its source's), "" if not known
    translation: Translation | None  # the stored one in the language asked for, if any
    request: TranslationRequest | None  # else its request in the translation queue, if there is one
    translations: list[str]  # the languages it has been translated into (none unless the user has translate on)


class About(TypedDict):
    version: str


class StoryAlike(TypedDict):
    alike: list[str]  # those of the ids asked about sharing an entity with another story (Show articles with similar entities and topics has some)


class ReloadToken(TypedDict):
    token: str


# "METHOD path" -> the shape of what it sends.
API_ENDPOINTS: dict[str, Any] = {
    "GET /api/sources": list[SourceInfo],
    "GET /api/sources/dates": SourceDates,
    "GET /api/stories": list[ListedStory],
    "GET /api/stories/where": list[SourceStories],
    "GET /api/stories/alike": StoryAlike,
    "GET /api/graph": Graph,
    "GET /api/languages": list[str],
    "GET /api/preferences": Preferences,
    "GET /api/me": Me,
    "GET /api/about": About,
    "GET /api/stats": DataStats,
    "GET /api/admin/users": list[UserRole],
    "GET /api/admin/public-moods": MoodList,
    "GET /api/admin/guest-logins": list[GuestLogin],
    "GET /api/article-stats": ArticleStats,
    "GET /api/article": ArticleText,
    "GET /api/tile-translation": Union[TileTranslation, None],
    "GET /api/tile-translations": TileTranslations,
    "GET /api/stories/entities": StoryEntities,
    "GET /api/stories/broaden": Broaden,
    "GET /api/watches": Watches,
    "GET /api/entities": EntityPage,
    "GET /api/entities/coverage": Coverage,
    "GET /api/entities/distribution": Distribution,
    "GET /api/entities/relationships": Relationships,
    "GET /api/fetch": FetchStatus,
    "GET /api/fetch/progress": FetchProgress,
    "GET /api/fetch/feeds": list[FetchChoice],
    "GET /api/dev/reload": ReloadToken,
    "GET /api/moods": MoodList,
    "POST /api/moods": MoodList,
    "POST /api/admin/users": list[UserRole],
    "POST /api/admin/public-moods": MoodList,
    "POST /api/source-labels": list[SourceInfo],
    "POST /api/watches": Watches,
    "GET /api/labels": list[str],
    "POST /api/feeds": Preferences,
    "POST /api/preferences": Preferences,
    "POST /api/likes": Like,
    "POST /api/starters/seen": Seen,
    "POST /api/news/seen": NewsSeen,
    "POST /api/fetch": Union[FetchStarted, ApiError],
    "POST /api/translations": Translation,
    "POST /api/translations/queue": TranslationRequest,
}


def _union_args(hint: Any) -> tuple | None:
    """The members of a union type (Optional, A | B), else None."""
    origin = get_origin(hint)
    return get_args(hint) if origin is Union or origin is getattr(types, "UnionType", Union) else None


def _is_typeddict(hint: Any) -> bool:
    return isinstance(hint, type) and issubclass(hint, dict) and hasattr(hint, "__required_keys__")


# Scalar hint -> (whether a value has it, its name in errors). bool is an int in Python, not in JSON.
_SCALARS: dict[Any, tuple[Callable[[Any], bool], str]] = {
    type(None): (lambda v: v is None, "null"),
    bool: (lambda v: isinstance(v, bool), "boolean"),
    int: (lambda v: isinstance(v, int) and not isinstance(v, bool), "integer"),
    float: (lambda v: isinstance(v, (int, float)) and not isinstance(v, bool), "number"),
    str: (lambda v: isinstance(v, str), "string"),
}


def _fail(value: Any, path: str, expected: str) -> None:
    raise ValueError(f"{path}: expected {expected}, got {value!r:.80}")


def _check_union(value: Any, members: tuple, path: str) -> None:
    errors = []
    for member in members:
        try:
            return check_shape(value, member, path)
        except ValueError as e:
            errors.append(str(e))
    raise ValueError(" or ".join(errors))


def _check_typeddict(value: Any, hint: Any, path: str) -> None:
    if not isinstance(value, dict):
        _fail(value, path, f"{hint.__name__} object")
    fields = get_type_hints(hint)
    missing = sorted(hint.__required_keys__ - value.keys())
    extra = sorted(value.keys() - fields.keys())
    if missing or extra:
        raise ValueError(f"{path}: {hint.__name__} " + "; ".join(
            part for part in (f"missing {missing}" if missing else "", f"unexpected {extra}" if extra else "") if part))
    for k, v in value.items():
        check_shape(v, fields[k], f"{path}.{k}")


def _check_container(value: Any, hint: Any, path: str) -> bool:
    """Check a list[...] or dict[str, ...] hint. False when hint is neither."""
    origin = get_origin(hint)
    if origin is list:
        if not isinstance(value, list):
            _fail(value, path, "array")
        for i, item in enumerate(value):
            check_shape(item, get_args(hint)[0], f"{path}[{i}]")
    elif origin is dict:
        if not isinstance(value, dict):
            _fail(value, path, "object")
        for k, v in value.items():
            check_shape(v, get_args(hint)[1], f"{path}.{k}")
    else:
        return False
    return True


def check_shape(value: Any, hint: Any, path: str = "$") -> None:
    """Raise ValueError, naming the JSON path, unless value (JSON data) has the shape hint."""
    members = _union_args(hint)
    if members is not None:
        return _check_union(value, members, path)
    scalar = _SCALARS.get(type(None) if hint is None else hint)
    if scalar is not None:
        if not scalar[0](value):
            _fail(value, path, scalar[1])
    elif _is_typeddict(hint):
        _check_typeddict(value, hint, path)
    elif not _check_container(value, hint, path):
        raise TypeError(f"{path}: no check for {hint!r}")


def _ts(hint: Any, named: dict[str, Any]) -> str:
    """hint as a TypeScript type; TypedDicts it reaches are added to named."""
    members = _union_args(hint)
    if members is not None:
        return " | ".join(_ts(m, named) for m in members)
    if hint is type(None) or hint is None:
        return "null"
    if hint in (int, float):
        return "number"
    if hint is bool:
        return "boolean"
    if hint is str:
        return "string"
    if get_origin(hint) is list:
        item = _ts(get_args(hint)[0], named)
        return f"({item})[]" if " | " in item else f"{item}[]"
    if get_origin(hint) is dict:
        return f"Record<string, {_ts(get_args(hint)[1], named)}>"
    if _is_typeddict(hint):
        if hint.__name__ not in named:
            for base in _typeddict_bases(hint):
                _ts(base, named)
            named[hint.__name__] = hint
            for field_hint in get_type_hints(hint).values():
                _ts(field_hint, named)
        return hint.__name__
    raise TypeError(f"no TypeScript for {hint!r}")


def _typeddict_bases(hint: Any) -> list[Any]:
    """The TypedDicts hint extends (e.g. ListedStory: Story)."""
    return [b for b in getattr(hint, "__orig_bases__", ()) if _is_typeddict(b)]


def api_types_ts() -> str:
    """ui/src/api.ts: an interface per API shape, and per method, each path's response type."""
    named: dict[str, Any] = {}
    responses = {key: _ts(shape, named) for key, shape in API_ENDPOINTS.items()}
    out = ["// Generated by run-dev.sh from the API shapes in pnit.py. Do not edit.", ""]
    for name, hint in named.items():
        bases = _typeddict_bases(hint)
        inherited = {k for b in bases for k in get_type_hints(b)}
        extends = f" extends {', '.join(b.__name__ for b in bases)}" if bases else ""
        out.append(f"export interface {name}{extends} {{")
        out += [f"  {k}: {_ts(h, named)};" for k, h in get_type_hints(hint).items() if k not in inherited]
        out += ["}", ""]
    for method in ("GET", "POST"):
        out.append(f"export interface {method.capitalize()}Api {{")
        out += [f'  "{key.split(" ", 1)[1]}": {ts};' for key, ts in responses.items() if key.startswith(f"{method} ")]
        out += ["}", ""]
    return "\n".join(out)


API_TYPES_PATH = os.path.join(HERE, "ui", "src", "api.ts")


def write_api_types() -> None:
    """Write api_types_ts() to ui/src/api.ts (run-dev.sh does, at start)."""
    with open(API_TYPES_PATH, "w", encoding="utf-8") as f:
        f.write(api_types_ts())


CHECK_API_ENV = "PNIT_CHECK_API"

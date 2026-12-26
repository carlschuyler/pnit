"""Clustering and entities: how stories relate to each other."""

from __future__ import annotations

import logging
import math
import os
import re
import sys
import threading
import time
from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping, Sequence
from typing import Any, TypeVar

from pnitlib.api_shapes import Coverage, Distribution, Entity, Relationships
from pnitlib.content import summarize
from pnitlib.db import DB, Row
from pnitlib.migrations import connect
from pnitlib.stories import _document_where, story_json

log = logging.getLogger("pnit")


# --------------------------------------------------------------------------- #
# Clustering: TF-IDF over title + body, keeping each story's most distinctive words, a
# k-nearest-neighbour similarity graph, then weighted label propagation for communities.
# --------------------------------------------------------------------------- #
CLUSTER_WORDS_PERCENT = 10.0  # share of a story's distinct words clustering keeps: those with the highest TF-IDF
_WORD_RE = re.compile(r"[a-z][a-z0-9'-]+")
STOPWORDS = frozenset("""
a about above after again against all also am an and any are as at be because been before being
below between both but by can could did do does doing down during each few for from further had
has have having he her here hers herself him himself his how i if in into is it its itself just
me more most my myself no nor not now of off on once only or other our ours ourselves out over own
same she should so some such than that the their theirs them themselves then there these they this
those through to too under until up very was we were what when where which while who whom why will
with would you your yours yourself yourselves new says said say one two three first last year years
week day days time get got make made like could may might us via per its it's that's don't can't
amp nbsp comments post appeared read more just will according told including many much well back
""".split())  # noqa: SIM905


def _tokens(text: str) -> list[str]:
    return [w.strip("'-") for w in _WORD_RE.findall(text.lower()) if w.strip("'-") not in STOPWORDS and len(w) > 2]


def cluster_words_share() -> float:
    """The share of a story's words clustering keeps: PNIT_CLUSTER_WORDS_PERCENT / 100, else
    CLUSTER_WORDS_PERCENT. A value that isn't a number in (0, 100] is warned about and ignored."""
    raw = os.environ.get("PNIT_CLUSTER_WORDS_PERCENT", "").strip()
    try:
        percent = float(raw) if raw else CLUSTER_WORDS_PERCENT
    except ValueError:
        percent = -1.0
    if not 0 < percent <= 100:
        log.warning("PNIT_CLUSTER_WORDS_PERCENT=%r isn't a percentage in (0, 100]; using %g.", raw, CLUSTER_WORDS_PERCENT)
        percent = CLUSTER_WORDS_PERCENT
    return percent / 100


def _tfidf(texts: list[str]) -> list[dict[str, float]]:
    """L2-normalised TF-IDF vectors (sublinear tf) of each text's most distinctive words (see
    _tfidf_counts, cluster_words_share). Terms in only one doc are dropped: they can't link
    anything."""
    return _tfidf_counts([Counter(_tokens(t)) for t in texts], keep=cluster_words_share())


def _tfidf_counts(counts: list[Counter], max_df: int | None = None, keep: float = 1.0) -> list[dict[str, float]]:
    """_tfidf over term counts. Terms in more than max_df docs are dropped too. Each doc keeps
    the share `keep` of its distinct terms (at least one) with the highest TF-IDF."""
    df = Counter(term for c in counts for term in c)
    n = len(counts)
    limit = n - 1 if max_df is None else min(n - 1, max_df)
    vectors = []
    for c in counts:
        v = {t: (1 + math.log(k)) * math.log(n / df[t]) for t, k in c.items() if 1 < df[t] <= limit}
        if keep < 1:
            v = dict(sorted(v.items(), key=lambda tw: (-tw[1], tw[0]))[:max(1, math.ceil(keep * len(c)))])
        norm = math.sqrt(sum(w * w for w in v.values())) or 1.0
        vectors.append({t: w / norm for t, w in v.items()})
    return vectors


def _knn_edges(vectors: list[dict[str, float]], k: int, threshold: float) -> dict[tuple[int, int], float]:
    """Undirected edges from each doc to its k most cosine-similar docs above threshold."""
    postings: dict[str, list[tuple[int, float]]] = defaultdict(list)
    for i, v in enumerate(vectors):
        for t, w in v.items():
            postings[t].append((i, w))
    edges: dict[tuple[int, int], float] = {}
    for i, v in enumerate(vectors):
        sims: dict[int, float] = defaultdict(float)
        for t, w in v.items():
            for j, wj in postings[t]:
                if j != i:
                    sims[j] += w * wj
        best = sorted(((s, j) for j, s in sims.items() if s >= threshold), reverse=True)[:k]
        for sim, j in best:
            edges[(min(i, j), max(i, j))] = sim
    return edges


def _label_propagation(n: int, edges: dict[tuple[int, int], float], rounds: int = 30) -> list[int]:
    """Each node repeatedly adopts the label with the most edge weight among its
    neighbours. Deterministic: fixed visit order, ties go to the smaller label."""
    adj: list[list[tuple[int, float]]] = [[] for _ in range(n)]
    for (a, b), w in edges.items():
        adj[a].append((b, w))
        adj[b].append((a, w))
    labels = list(range(n))
    for _ in range(rounds):
        changed = False
        for i in range(n):
            if not adj[i]:
                continue
            score: dict[int, float] = defaultdict(float)
            for j, w in adj[i]:
                score[labels[j]] += w
            best = min(score, key=lambda lab: (-score[lab], lab))
            if best != labels[i]:
                labels[i], changed = best, True
        if not changed:
            break
    return labels


def build_graph(
    rows: list[Row], k: int = 4, threshold: float = 0.18,
    entities: dict[str, set[str]] | None = None, entity_labels: dict[str, str] | None = None,
) -> dict:
    """Nodes, links and labelled clusters for the stories in rows. Stories with no
    similar neighbour are left out (reported as "unlinked"). With entities (story id ->
    Wikidata ids, see `pnit enrich`), stories also link through shared entities across
    languages, while words link only within a language (see _entity_vectors)."""
    texts = [f"{r['title']} {r['title']} {summarize(r['body'] or '', sys.maxsize)}" for r in rows]
    if entities is None:
        vectors = _tfidf(texts)
    else:
        vectors = _entity_vectors(rows, texts, entities)
    edges = _knn_edges(vectors, k, threshold)
    labels = _label_propagation(len(rows), edges)

    linked = sorted({i for e in edges for i in e})
    members: dict[int, list[int]] = defaultdict(list)
    for i in linked:
        members[labels[i]].append(i)
    # Number clusters biggest first; name each by its heaviest terms.
    ordered = sorted(members.values(), key=lambda m: (-len(m), m[0]))
    cluster_of: dict[int, int] = {}
    clusters = []
    for cid, m in enumerate(ordered):
        weight: Counter = Counter()
        for i in m:
            weight.update(vectors[i])
        names = (_term_label(t, entity_labels or {}) if entities is not None else t for t, _ in weight.most_common())
        clusters.append({"id": cid, "size": len(m), "label": " · ".join(_distinct_names(names, 3))})
        for i in m:
            cluster_of[i] = cid

    index = {i: pos for pos, i in enumerate(linked)}
    nodes = [dict(story_json(rows[i]), cluster=cluster_of[i]) for i in linked]
    links = [{"source": index[a], "target": index[b], "weight": round(w, 3)} for (a, b), w in edges.items()]
    return {"nodes": nodes, "links": links, "clusters": clusters, "unlinked": len(rows) - len(linked)}


# --------------------------------------------------------------------------- #
# Entities: `pnit enrich` (the enricher, in enricher/) finds names in stories and links
# each to a Wikidata item. A Wikidata id is the same in every language, so search matches an
# entity by any of its names, and clustering links stories through shared entities across languages. These are the parts of it the
# enricher shares with the web app: the queue, claims, and writes.
# --------------------------------------------------------------------------- #
ENTITY_WEIGHT = 0.5  # share of a story's similarity that comes from entities
TERM_MAX_DF = 0.2  # with entities, words in more of a language's stories than this are stopwords
_WORD_ANY_RE = re.compile(r"[^\W\d_][\w'’-]*")


def _tokens_any(text: str) -> list[str]:
    """_tokens for any script: lower-cased words of 3+ letters, English stopwords dropped."""
    return [w.strip("'’-") for w in _WORD_ANY_RE.findall(text.lower()) if len(w) > 2 and w.strip("'’-") not in STOPWORDS]


def entity_links(conn: DB) -> dict[str, str]:
    """Wikidata item -> its Wikipedia article URL, for entities that have one."""
    return {r["entity"]: r["url"] for r in conn.execute("SELECT entity, url FROM pnit_entity_links WHERE url <> ''")}


# spaCy NER kinds (WikiNER). Lower rank wins when the same Wikidata item is tagged differently.
ENTITY_KINDS = ("PER", "ORG", "LOC", "MISC")
ENTITY_KIND_RANK = {k: i for i, k in enumerate(ENTITY_KINDS)}
# URL/API token for entities with no kind yet (kind ''); the stored value stays ''.
ENTITY_KIND_UNKNOWN = "unknown"


def entity_kinds_from_params(raw: list[str]) -> set[str] | None:
    """The kinds a request asks for (PER/LOC/ORG/MISC and '' for unknown), or None for every
    type. Unknown labels in raw are ignored; an empty list means no filter."""
    kinds = {"" if k == ENTITY_KIND_UNKNOWN else k for k in raw
             if k == ENTITY_KIND_UNKNOWN or k in ENTITY_KIND_RANK}
    return kinds or None


def prefer_entity_kind(a: str, b: str) -> str:
    """The kind to keep when two mentions disagree: first non-empty, else the higher-ranked of
    ENTITY_KINDS (person over organisation over place over miscellaneous). Unknown labels are
    treated as empty."""
    a = a if a in ENTITY_KIND_RANK else ""
    b = b if b in ENTITY_KIND_RANK else ""
    if not a:
        return b
    if not b:
        return a
    return a if ENTITY_KIND_RANK[a] <= ENTITY_KIND_RANK[b] else b


def _existing(conn: DB, sql: str, keys: Sequence[str], before: Sequence[object] = ()) -> dict[str, str]:
    """key -> kind for those of keys the query finds; sql selects columns named key and kind, with "IN ({})"
    for the keys, after any params in before. 500 keys a query."""
    found: dict[str, str] = {}
    for i in range(0, len(keys), 500):
        chunk = list(keys[i:i + 500])
        for r in conn.execute(sql.format(", ".join("?" * len(chunk))), [*before, *chunk]):
            found[r["key"]] = r["kind"]
    return found


def store_entities(conn: DB, found: list[tuple[str, str, str, str, str]]) -> None:
    """Store many (language, name, entity, label, kind) at once. kind is a spaCy NER label
    (PER, LOC, ORG, MISC) or '' when unknown. A new entity keeps its first label; an empty kind
    is filled later, and a later kind only replaces an empty one (see prefer_entity_kind for
    merges within the same batch)."""
    by_entity = _merged_entities(found)
    # Only what changes anything: an entity not stored yet, or one whose empty kind is now known; a
    # name not cached yet. Re-enriching finds nearly all of them stored, and an upsert of a row that's
    # there still locks it, a write each (one SELECT per 500 instead).
    known = _existing(conn, "SELECT entity AS key, kind FROM pnit_entities WHERE entity IN ({})", sorted(by_entity))
    entities = sorted((e, label, kind) for e, (label, kind) in by_entity.items() if e not in known or (not known[e] and kind))
    if entities:
        conn.executemany(
            "INSERT INTO pnit_entities (entity, label, kind) VALUES (?, ?, ?)"
            " ON CONFLICT (entity) DO UPDATE SET kind = excluded.kind"
            " WHERE pnit_entities.kind = '' AND excluded.kind <> ''",
            entities,
        )
    _store_names(conn, {(language, name): entity for language, name, entity, _label, _kind in found})
    conn.commit()


def _merged_entities(found: list[tuple[str, str, str, str, str]]) -> dict[str, tuple[str, str]]:
    """Entity -> (label, kind) of a batch: its first label, and its kinds merged (prefer_entity_kind)."""
    by_entity: dict[str, tuple[str, str]] = {}
    for _lang, _name, entity, label, kind in found:
        if not entity:
            continue
        kind = kind if kind in ENTITY_KIND_RANK else ""
        prev = by_entity.get(entity)
        by_entity[entity] = (label, kind) if not prev else (prev[0] or label, prefer_entity_kind(prev[1], kind))
    return by_entity


def _store_names(conn: DB, names: dict[tuple[str, str], str]) -> None:
    """Cache (language, name) -> entity for the names not cached yet."""
    cached: set[tuple[str, str]] = set()
    for language in sorted({language for language, _name in names}):
        cached |= {(language, n) for n in _existing(conn, "SELECT surface AS key, surface AS kind FROM pnit_entity_cache WHERE language = ?"
                                                    " AND surface IN ({})", sorted(n for la, n in names if la == language), [language])}
    new_names = sorted((la, n, e) for (la, n), e in names.items() if (la, n) not in cached)
    if new_names:
        conn.executemany(
            "INSERT INTO pnit_entity_cache (language, surface, entity) VALUES (?, ?, ?) ON CONFLICT (language, surface) DO NOTHING",
            new_names,
        )


def story_entities(conn: DB, ids: Sequence[str]) -> dict[str, set[str]]:
    """Story id -> its Wikidata ids, for the stories in ids that have any."""
    found: dict[str, set[str]] = defaultdict(set)
    for i in range(0, len(ids), 500):
        chunk = list(ids[i:i + 500])
        rows = conn.execute(
            f"SELECT story, entity FROM pnit_story_entities WHERE story IN ({', '.join('?' * len(chunk))})", chunk
        )
        for r in rows:
            found[r["story"]].add(r["entity"])
    return dict(found)


def entity_labels(conn: DB, entities: Iterable[str]) -> dict[str, str]:
    wanted = sorted(set(entities))
    labels: dict[str, str] = {}
    for i in range(0, len(wanted), 500):
        chunk = wanted[i:i + 500]
        rows = conn.execute(f"SELECT entity, label FROM pnit_entities WHERE entity IN ({', '.join('?' * len(chunk))})", chunk)
        labels.update({r["entity"]: r["label"] for r in rows})
    return labels


def _entity_vectors(rows: list[Row], texts: list[str], entities: dict[str, set[str]]) -> list[dict[str, float]]:
    """Per story, its most distinctive words (see cluster_words_share) keyed "t:<language>:<word>"
    with TF-IDF computed within its language (so words only match within a language, and words
    in more than TERM_MAX_DF of that language's stories are dropped as stopwords), plus entities keyed "e:<id>" with TF-IDF
    across all stories. Each part is normalised and weighted so that cosine similarity is
    (1 - ENTITY_WEIGHT) x word similarity + ENTITY_WEIGHT x entity similarity."""
    by_language: dict[str, list[int]] = defaultdict(list)
    for i, r in enumerate(rows):
        by_language[r["language"] or ""].append(i)
    words: list[dict[str, float]] = [{} for _ in rows]
    keep = cluster_words_share()
    for language, members in by_language.items():
        counts = [Counter(_tokens_any(texts[i])) for i in members]
        max_df = max(2, int(TERM_MAX_DF * len(members)))
        for i, v in zip(members, _tfidf_counts(counts, max_df, keep)):
            words[i] = {f"t:{language}:{t}": w for t, w in v.items()}
    names = _tfidf_counts([Counter(entities.get(r["id"], ())) for r in rows])
    vectors = []
    for w, e in zip(words, names):
        if w and e:  # a story with only one part keeps it at full weight
            scale_w, scale_e = math.sqrt(1 - ENTITY_WEIGHT), math.sqrt(ENTITY_WEIGHT)
        else:
            scale_w = scale_e = 1.0
        v = {t: x * scale_w for t, x in w.items()}
        v.update({f"e:{q}": x * scale_e for q, x in e.items()})
        vectors.append(v)
    return vectors


def _distinct_names(names: Iterable[str], n: int) -> list[str]:
    """The first n names, skipping one that repeats, ignoring case, a name already taken or a
    word of one ("ukraine" after "Ukraine", "putin" after "Vladimir Putin")."""
    taken: list[str] = []
    seen: set[str] = set()
    for name in names:
        key = name.casefold()
        if key in seen:
            continue
        taken.append(name)
        seen.add(key)
        seen.update(key.split())
        if len(taken) == n:
            break
    return taken


def _term_label(key: str, labels: dict[str, str]) -> str:
    """A cluster label word from an _entity_vectors key: an entity's name, or the word."""
    if key.startswith("e:"):
        return labels.get(key[2:], key[2:])
    return key.split(":", 2)[2]


GRAPH_MAX_STORIES = 2000  # newest stories a time window (/api/graph?since=…) clusters at most


def graph_for(conn: DB, rows: list[Row], entities: bool) -> dict:
    """build_graph, through the stories' entities if entities."""
    if not entities:
        return build_graph(rows)
    found = story_entities(conn, [r["id"] for r in rows])
    return build_graph(rows, entities=found, entity_labels=entity_labels(conn, set().union(*found.values())))


ENTITY_PAGE_SIZE = 20  # entities per page on the Entities page, unless it asks for another size
ENTITY_SORTS = {
    "most": lambda e: (-e["stories"], e["label"].casefold()),
    "most-filtered": lambda e: (-e["filtered"], -e["stories"], e["label"].casefold()),
    "least": lambda e: (e["stories"], e["label"].casefold()),
    "least-filtered": lambda e: (e["filtered"], e["stories"], e["label"].casefold()),
    "alpha": lambda e: (e["label"].casefold(), -e["stories"]),
    "wiki": lambda e: (0 if e["wikipedia"] else 1, e["label"].casefold(), -e["stories"]),
    "kind": lambda e: (e["kind"] or "\uffff", e["label"].casefold(), -e["stories"]),
}


def entity_story_counts(conn: DB, stories: Sequence[str] | None = None, **filters: Any) -> Counter:
    """entity -> how many stories matching filters (_document_where arguments) `pnit enrich` found
    it in; with stories, how many of those."""
    if stories is not None:
        if not stories:
            return Counter()
        marks = ", ".join("?" * len(stories))
        return Counter({r["entity"]: r["n"] for r in conn.execute(
            f"SELECT entity, COUNT(*) AS n FROM pnit_story_entities WHERE story IN ({marks}) GROUP BY entity", list(stories))})
    where, params = _document_where(conn, **filters)
    sql = "SELECT entity, COUNT(*) AS n FROM pnit_story_entities"
    if where:
        sql += " WHERE story IN (SELECT id FROM pnit_documents WHERE " + " AND ".join(where) + ")"
    return Counter({r["entity"]: r["n"] for r in conn.execute(sql + " GROUP BY entity", params)})


_StoryCount = TypeVar("_StoryCount", bound=Mapping[str, Any])


def without_story_outliers(entities: Sequence[_StoryCount]) -> list[_StoryCount]:
    """Drop entities whose story count is above Q3 + 1.5×IQR (Tukey's upper fence). Kept
    unchanged when there are fewer than 8, or when fewer than 4 would remain."""
    if len(entities) < 8:
        return list(entities)
    sorted_counts = sorted(e["stories"] for e in entities)

    def quartile(p: float) -> float:
        i = (len(sorted_counts) - 1) * p
        lo, hi = int(i), math.ceil(i)
        return sorted_counts[lo] + (sorted_counts[hi] - sorted_counts[lo]) * (i - lo)

    fence = quartile(0.75) + 1.5 * (quartile(0.75) - quartile(0.25))
    kept = [e for e in entities if e["stories"] <= fence]
    return kept if len(kept) >= 4 and len(kept) < len(entities) else list(entities)


def list_entities(conn: DB, limit: int | None, search: str = "", sort: str = "most", filtered: Counter | None = None) -> list[Entity]:
    """Entities sorted by ENTITY_SORTS[sort] (most-mentioned first by default): {entity, label,
    kind, stories, filtered, names, wikipedia}, kind being the NER label (PER, LOC, ORG, MISC)
    or ''; wikipedia being its article's URL or ''; filtered counts its stories in a selection
    (see entity_story_counts), 0 without one. names are the spellings, per language, it was
    found under. search matches the label or any name, case-insensitively in any script (in
    Python: SQLite's LOWER is ASCII-only). limit None returns them all."""
    base = _entity_base(conn)
    q = search.casefold()
    counts = filtered or Counter()
    found = [{**e, "filtered": counts[e["entity"]]} for e in base
             if not q or q in e["label"].casefold() or any(q in n.rsplit(" (", 1)[0].casefold() for n in e["names"])]
    return sorted(found, key=ENTITY_SORTS.get(sort, ENTITY_SORTS["most"]))[:limit]


ENTITY_CACHE_SECONDS = 300  # at most this stale, give or take a rebuild
_entity_cache: dict[str, tuple[float, list[dict]]] = {}  # database (DB.target) -> (built at, rows)
_entity_building: dict[str, threading.Event] = {}  # database -> set when its build in the background ends
_entity_lock = threading.Lock()


def _entity_base(conn: DB) -> list[dict]:
    """Every entity with its label, kind, stories, names and wikipedia (filtered: 0). Building it reads
    every entity, name and story link (about 20 s for 160,000 entities and 1.6 million story links on
    Postgres), so it's kept per database: once older than ENTITY_CACHE_SECONDS, the cached rows are
    still returned while a background build (build_entity_list) makes them again. With none cached,
    a call waits for the build under way (the server starts one), else builds them itself. (Checking
    the tables for changes on every call cost 9 s: whole-table counts.) The rows are shared: copy
    before changing one."""
    key = "" if conn.target.endswith(":memory:") else conn.target  # each in-memory database is another
    if not key:
        return _build_entity_base(conn)
    cached = _entity_cache.get(key)
    if cached is None:
        with _entity_lock:
            building = _entity_building.get(key)
        if building:
            building.wait()
            cached = _entity_cache.get(key)
    if cached is None:  # nothing under way, or it failed
        base = _build_entity_base(conn)
        _entity_cache[key] = (time.monotonic(), base)
        return base
    if time.monotonic() - cached[0] >= ENTITY_CACHE_SECONDS:
        build_entity_list(conn)
    return cached[1]


def build_entity_list(conn: DB) -> None:
    """Build _entity_base's rows for conn's database in the background, on a connection of its own,
    unless a build is already under way (the server calls this at start, so the first visitor
    to Entities doesn't wait)."""
    key, target = conn.target, conn.url or conn.target.removeprefix("SQLite ")
    if key.endswith(":memory:"):
        return
    with _entity_lock:
        if key in _entity_building:
            return
        _entity_building[key] = threading.Event()
    threading.Thread(target=_rebuild_entity_base, args=(key, target), daemon=True, name="entity-base").start()


def _rebuild_entity_base(key: str, target: str) -> None:
    """build_entity_list's thread: target is a Postgres URL or an SQLite path."""
    try:
        conn = connect(target)
        try:
            _entity_cache[key] = (time.monotonic(), _build_entity_base(conn))
        finally:
            conn.close()
    except Exception:
        log.exception("Building the entity list failed")
    finally:
        with _entity_lock:
            _entity_building.pop(key).set()


def _build_entity_base(conn: DB) -> list[dict]:
    names: dict[str, list[str]] = defaultdict(list)
    for r in conn.execute("SELECT entity, language, surface FROM pnit_entity_cache WHERE entity <> '' ORDER BY language, surface"):
        names[r["entity"]].append(f"{r['surface']} ({r['language']})")
    counts = {r["entity"]: r["n"] for r in conn.execute("SELECT entity, COUNT(*) AS n FROM pnit_story_entities GROUP BY entity")}
    links = entity_links(conn)
    return [{"entity": r["entity"], "label": r["label"], "kind": r["kind"], "stories": counts.get(r["entity"], 0),
             "filtered": 0, "names": names[r["entity"]], "wikipedia": links.get(r["entity"], "")}
            for r in conn.execute("SELECT entity, label, kind FROM pnit_entities")]


COVERAGE_POINTS = 2000  # entities the coverage map shows, the most-mentioned first
DIST_POINTS = 2000  # entities the distribution chart shows, the most-mentioned first
COVERAGE_MAX = 10000


def entity_coverage(conn: DB, limit: int, search: str, filtered: Counter) -> Coverage:
    """The coverage map's points: the `limit` most-mentioned entities matching search, each with
    its stories in all and in a selection (filtered, see entity_story_counts): {points: [{entity,
    label, stories, filtered, wikipedia}], matched}. Far more in all than in the selection is
    what the selection hides."""
    found = list_entities(conn, None, search, sort="most", filtered=filtered)
    points = [{k: e[k] for k in ("entity", "label", "stories", "filtered", "wikipedia")} for e in found[:limit]]
    return {"points": points, "matched": len(found)}


RELATION_POINTS = 60  # entities the relationship diagram shows, the commonest in the shown stories first


def _stories_entities(conn: DB, stories: Sequence[str]) -> dict[str, set[str]]:
    """Story -> its entities, for those of stories that have any."""
    found: dict[str, set[str]] = defaultdict(set)
    marks = ", ".join("?" * len(stories))
    for r in conn.execute(f"SELECT story, entity FROM pnit_story_entities WHERE story IN ({marks})", list(stories)):
        found[r["story"]].add(r["entity"])
    return found


def _entity_shown(e: Mapping[str, Any], q: str, kinds: set[str] | None) -> bool:
    """Whether an entity (an _entity_base row) is of kinds (None: any) and matches q (casefolded; ""
    matches all) by its label or one of its names (without its " (language)")."""
    if kinds is not None and e["kind"] not in kinds:
        return False
    return not q or q in e["label"].casefold() or any(q in n.rsplit(" (", 1)[0].casefold() for n in e["names"])


def _pairs(found: Mapping[str, set[str]], index: Mapping[str, int]) -> Counter:
    """(i, j) with i < j -> how many stories have both entities, numbered by index (others left out)."""
    pairs: Counter = Counter()
    for es in found.values():
        shown = sorted(index[e] for e in es if e in index)
        pairs.update((a, b) for i, a in enumerate(shown) for b in shown[i + 1:])
    return pairs


def entity_relationships(conn: DB, stories: Sequence[str], limit: int, search: str = "",
                         kinds: set[str] | None = None) -> Relationships:
    """The relationship diagram: the `limit` entities in most of these stories (0: all; matching
    search, of kinds if given), and for each pair of them the stories both are in (none: no link).
    O(stories × entities per story²)."""
    if not stories:
        return {"nodes": [], "links": [], "stories": 0, "matched": 0}
    found = _stories_entities(conn, stories)
    counts = Counter(e for es in found.values() for e in es)
    base = {e["entity"]: e for e in _entity_base(conn)}
    q = search.casefold()
    keep = [e for e in counts if e in base and _entity_shown(base[e], q, kinds)]
    top = sorted(keep, key=lambda e: (-counts[e], base[e]["label"].casefold()))[:limit or None]
    pairs = _pairs(found, {e: i for i, e in enumerate(top)})
    return {
        "nodes": [{"entity": e, "label": base[e]["label"], "kind": base[e]["kind"], "stories": counts[e]} for e in top],
        "links": [{"source": a, "target": b, "stories": n} for (a, b), n in sorted(pairs.items(), key=lambda kv: -kv[1])],
        "stories": len(found),
        "matched": len(keep),
    }


def have_alike(conn: DB, ids: Sequence[str]) -> set[str]:
    """Those of ids sharing an entity with another story: stories_like has some for them."""
    found: set[str] = set()
    for i in range(0, len(ids), 500):
        chunk = list(ids[i:i + 500])
        found |= {r["story"] for r in conn.execute(
            f"SELECT DISTINCT se.story FROM pnit_story_entities se WHERE se.story IN ({', '.join('?' * len(chunk))})"
            " AND EXISTS (SELECT 1 FROM pnit_story_entities o WHERE o.entity = se.entity AND o.story <> se.story)", chunk)}
    return found


def stories_like(conn: DB, story: str, viewer: str | None, limit: int) -> list[str]:
    """story, then up to limit - 1 others viewer may see most like it: those sharing its entities, by
    the sum of the shared ones' entity_idf (a rare entity counts for more), the most first. Only story
    when it has no entities."""
    entities = [r["entity"] for r in conn.execute("SELECT entity FROM pnit_story_entities WHERE story = ?", (story,))]
    if not entities or limit < 2:
        return [story]
    corpus = int(conn.execute("SELECT COUNT(*) AS n FROM pnit_documents").fetchone()["n"])
    marks = ", ".join("?" * len(entities))
    df = {r["entity"]: int(r["n"]) for r in conn.execute(
        f"SELECT entity, COUNT(*) AS n FROM pnit_story_entities WHERE entity IN ({marks}) GROUP BY entity", entities)}
    score: Counter = Counter()
    for r in conn.execute(f"SELECT story, entity FROM pnit_story_entities WHERE entity IN ({marks}) AND story <> ?", [*entities, story]):
        score[r["story"]] += entity_idf(corpus, df[r["entity"]])
    ranked = [s for s, w in sorted(score.items(), key=lambda x: (-x[1], x[0])) if w > 0]
    found: list[str] = []
    for i in range(0, len(ranked), 500):  # the most alike first, until enough of them are viewer's to see
        chunk = ranked[i:i + 500]
        where, params = _document_where(conn, viewer=viewer)
        visible = {r["id"] for r in conn.execute(
            f"SELECT id FROM pnit_documents WHERE id IN ({', '.join('?' * len(chunk))})" + "".join(f" AND {w}" for w in where),
            [*chunk, *params])}
        found += [s for s in chunk if s in visible]
        if len(found) >= limit - 1:
            break
    return [story, *found[:limit - 1]]


def entity_idf(corpus: int, stories: int) -> float:
    """Inverse document frequency, log(N/df), the same logarithm as word TF-IDF (_tfidf_counts).
    0 when the entity is in every story, or when either count is 0. df above N (a story link
    whose story is gone) is treated as being in every story."""
    if corpus <= 0 or stories <= 0 or stories >= corpus:
        return 0.0
    return round(math.log(corpus / stories), 6)


def entity_distribution(conn: DB, limit: int, search: str, filtered: Counter) -> Distribution:
    """The distribution chart: entities that occur in at least one story, most-mentioned first,
    each with its stories in all (stories), in a selection (filtered; see entity_story_counts)
    and its inverse document frequency over the whole collection (entity_idf). matched counts
    the entities before `limit`."""
    corpus = conn.execute("SELECT COUNT(*) AS n FROM pnit_documents").fetchone()["n"]
    found = [e for e in list_entities(conn, None, search, sort="most", filtered=filtered) if e["stories"]]
    points = [
        {"entity": e["entity"], "label": e["label"], "stories": e["stories"],
         "filtered": e["filtered"], "idf": entity_idf(corpus, e["stories"])}
        for e in found[:limit]
    ]
    return {"points": points, "matched": len(found)}

from __future__ import annotations

import logging
import os
import re
import shlex
import time
from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass

from pnitlib.api_shapes import Feature, MoodList, SourceDates
from pnitlib.config import RULES_PATH
from pnitlib.db import DB
from pnitlib.feeds import Feed, _language
from pnitlib.model import Document

log = logging.getLogger("pnit")

# Moods: which stories to show. A clause is a disjunction: one kind (source, language, label, or
# text) and its values, any of which lets a story in (`source Le Monde | RFI`); `not` negates it.
# A search is a conjunction of clauses, and a mood is a saved search: every clause must hold. A
# text clause is the search box's words and label pills (`label:X`), any of them. Public moods,
# the same for everyone, are in pnit_public_moods (seeded from rules.txt; admins edit them on the
# Admin page); a user's own are in pnit_rules and pnit_rule_literals (one row per value; rows of a
# clause are OR'd, clauses AND'd). A mood is
# named by a key: its name if the user's own, PUBLIC_PREFIX + its name if public.
MAX_MOOD_NAME = 40
PUBLIC_PREFIX = "public:"
MOOD_KINDS = ("source", "language", "label", "text", "mood", "entity")  # mood: any of these moods (by name or key); entity: Wikidata ids
STARTER_MOOD = "Normal"  # every user's first mood: their languages ∧ their sources, their default
# Each half of Normal as a mood of its own: (name, the kind of its one clause)
PART_MOODS = [("My Languages", "language"), ("My Sources", "source")]
STARTER_LANGUAGES = ("en",)  # for a user who had none
# Migration 019 only: whose My Sources everyone got a copy of. The site owner's account
# (PNIT_OWNER_EMAIL); unset, nobody's, and everyone got the starter sources.
STARTER_SOURCES_FROM = os.environ.get("PNIT_OWNER_EMAIL", "owner@example.com")
STARTER_LABEL = "starter"  # the label of the starter sources: a new user's My Sources
PAYWALL_LABEL = "paywall"  # feeds.txt's (and CONNECTOR_LABELS') label for sources that usually have a paywall
PAID_LABEL = "i-paid"  # per user: the paywalled sources they subscribe to (pnit_user_paid)
# Migrations 008 and 009 only: (column, its table per user before personas, its table per persona)
PERSONA_TABLES = [("language", "pnit_user_languages", "pnit_persona_languages"),
                  ("source", "pnit_user_sources", "pnit_persona_sources"),
                  ("feature", "pnit_user_features", "pnit_persona_features")]


@dataclass(frozen=True)
class Clause:
    kind: str  # one of MOOD_KINDS
    values: tuple[str, ...]  # any of them; a text clause's words and label pills (label:X)
    negated: bool = False


@dataclass
class Mood:
    name: str
    clauses: list[Clause]  # all of them
    features: tuple[str, ...] = ()
    public: bool = False


def tidy_clauses(clauses: Sequence[Clause]) -> list[Clause]:
    """The clauses without those another makes obsolete: same kind, neither negated, the other's
    values a subset of its own (it lets in nothing the more specific one doesn't; of two alike, the
    first stays). O(clauses² × values)."""
    kept = list(dict.fromkeys(clauses))
    for c in list(kept):
        if not c.negated and any(o is not c and o.kind == c.kind and not o.negated and set(o.values) <= set(c.values)
                                 and (len(o.values) < len(c.values) or kept.index(o) < kept.index(c)) for o in kept):
            kept.remove(c)
    return kept


def mood_name(name: str) -> str:
    """A mood name as stored (spaces collapsed); "" if it isn't usable."""
    name = " ".join(name.split())
    return name if len(name) <= MAX_MOOD_NAME and not name.startswith(PUBLIC_PREFIX) else ""


def _quote(value: str) -> str:
    return f'"{value}"' if any(c in value for c in '|"') or value != " ".join(value.split()) or not value else value


def format_clause(clause: Clause) -> str:
    """A clause as rules.txt writes it: `source Le Monde | RFI`, `not label opinion`, `text climate | label:tech`."""
    return ("not " if clause.negated else "") + clause.kind + " " + " | ".join(_quote(v) for v in clause.values)


def parse_clause(text: str) -> Clause:
    """A clause from its text (see format_clause). Raises ValueError, saying what's wrong."""
    lexer = shlex.shlex(text, posix=True, punctuation_chars="|")
    lexer.whitespace_split = True
    try:
        tokens = list(lexer)
    except ValueError as e:  # an unclosed quote
        raise ValueError(f"{text.strip()!r}: {e}") from None
    negated = bool(tokens) and tokens[0] == "not"
    tokens = tokens[1:] if negated else tokens
    if not tokens or tokens[0] not in MOOD_KINDS:
        raise ValueError(f"{text.strip()!r}: a clause starts with one of {', '.join(MOOD_KINDS)}, then its values")
    values: list[list[str]] = [[]]
    for token in tokens[1:]:
        if token == "|":
            values.append([])
        else:
            values[-1].append(token)
    joined = tuple(" ".join(v) for v in values)
    if any(not v for v in joined):
        raise ValueError(f"{text.strip()!r}: {tokens[0]} needs a value")
    return Clause(tokens[0], tuple(_language(v) for v in joined) if tokens[0] == "language" else joined, negated)


def text_clause(text: str) -> Clause | None:
    """The search box's text as a clause: its words (quoted: a phrase) and label pills (label:X), any
    of them. None for no text."""
    try:
        terms = shlex.split(text)
    except ValueError:  # an unclosed quote: take the words as they are
        terms = text.split()
    terms = [t for t in (" ".join(t.split()) for t in terms) if t]
    return Clause("text", tuple(dict.fromkeys(terms))) if terms else None


def parse_moods(text: str, public: bool = False) -> dict[str, Mood]:
    """Moods from rules.txt's format: a `mood NAME` line, then its clauses, one per indented line,
    and optionally an indented `features F …` line. Raises ValueError."""
    moods: dict[str, Mood] = {}
    current: Mood | None = None
    for number, line in enumerate(text.splitlines(), 1):
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        if not line[0].isspace():
            kind, _, name = line.strip().partition(" ")
            if kind != "mood" or not mood_name(name):
                raise ValueError(f"line {number}: expected `mood NAME`")
            current = moods[mood_name(name)] = Mood(mood_name(name), [], public=public)
        elif current is None:
            raise ValueError(f"line {number}: a clause before any `mood` line")
        elif line.split()[0] == "features":
            current.features = tuple(line.split()[1:])
        else:
            try:
                current.clauses.append(parse_clause(line))
            except ValueError as e:
                raise ValueError(f"line {number}: {e}") from None
    return moods


def rules_file_moods() -> dict[str, Mood]:
    """The moods in rules.txt by name (public): migration 039 seeds pnit_public_moods with them. {} if
    there's no file; raises ValueError if it's malformed."""
    try:
        with open(RULES_PATH, encoding="utf-8") as f:
            text = f.read()
    except FileNotFoundError:
        return {}
    return parse_moods(text, public=True)


def mood_definition(mood: Mood) -> str:
    """A mood's clause lines and features line, as rules.txt writes them under `mood NAME` (unindented)."""
    return "\n".join([format_clause(c) for c in mood.clauses] + ([f"features {' '.join(mood.features)}"] if mood.features else []))


def _parse_definition(name: str, definition: str) -> Mood:
    """A public mood from its name and definition (see mood_definition); a feature there isn't is left
    out. Raises ValueError, saying what's wrong."""
    mood = Mood(name, [], public=True)
    for number, line in enumerate(definition.splitlines(), 1):
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        if line.split()[0] == "features":
            mood.features = tuple(f for f in line.split()[1:] if f in FEATURES)
            continue
        try:
            mood.clauses.append(parse_clause(line))
        except ValueError as e:
            raise ValueError(f"line {number}: {e}") from None
    return mood


def public_moods(conn: DB) -> dict[str, Mood]:
    """The public moods (pnit_public_moods) by name, in order; one that doesn't parse is left out."""
    moods: dict[str, Mood] = {}
    for r in conn.execute("SELECT name, definition FROM pnit_public_moods ORDER BY position, name"):
        try:
            moods[r["name"]] = _parse_definition(r["name"], r["definition"])
        except ValueError as e:
            log.error("Public mood %s: %s", r["name"], e)
    return moods


def public_mood_list(conn: DB) -> MoodList:
    """The public moods as mood_list gives a user's, for the Admin page to edit: by name, none the default."""
    moods = {PUBLIC_PREFIX + n: m for n, m in public_moods(conn).items()}
    return {
        "default": "",
        "matching": "",
        "entity_labels": entity_labels(conn, sorted({v for m in moods.values() for c in m.clauses if c.kind == "entity" for v in c.values})),
        "moods": [{"key": k, "name": m.name, "public": True,
                   "clauses": [format_clause(c) for c in m.clauses],
                   "parts": [{"kind": c.kind, "values": list(c.values), "negated": c.negated} for c in m.clauses],
                   "features": list(m.features), "used_by": [], "watched": False}
                  for k, m in sorted(moods.items(), key=lambda km: (km[1].name.lower(), km[1].name))],
        "available_features": available_features(True),
    }


def _check_public_moods(moods: dict[str, Mood]) -> None:
    """Raises ValueError if a public mood includes one there isn't, or itself."""
    keyed = {PUBLIC_PREFIX + name: mood for name, mood in moods.items()}
    for key, mood in keyed.items():
        try:
            search_sql(mood.clauses, keyed, (key,), public=True, strict=True)
        except ValueError as e:
            raise ValueError(f"{mood.name}: {e}") from None


def check_public_mood(conn: DB, mood: Mood, old: str = "") -> Mood:
    """The public mood as save_public_mood would save it, replacing old's (its name now; "": a new
    one). Raises ValueError, saying what's wrong."""
    name = mood_name(mood.name)
    if not name:
        raise ValueError(f"A name is needed, of at most {MAX_MOOD_NAME} characters")
    moods = public_moods(conn)
    if old and old not in moods:
        raise ValueError(f"No public mood {old}")
    if name != old and name in moods:
        raise ValueError(f"There is already a public mood {name}")
    if not mood.clauses:
        raise ValueError("A mood needs at least one clause")
    checked = Mood(name, tidy_clauses(mood.clauses), tuple(f for f in mood.features if f in FEATURES), public=True)
    _check_public_moods({**{n: m for n, m in moods.items() if n != old}, name: checked})
    return checked


def save_public_mood(conn: DB, mood: Mood, old: str = "") -> None:
    """Add a public mood (old: "") or replace one (old: its name now), renaming it. Raises ValueError,
    see check_public_mood. A user's mood that includes a public one by its old name no longer finds it."""
    checked = check_public_mood(conn, mood, old)
    if old:
        conn.execute("UPDATE pnit_public_moods SET name = ?, definition = ? WHERE name = ?", (checked.name, mood_definition(checked), old))
    else:
        conn.execute("INSERT INTO pnit_public_moods (name, position, definition)"
                     " VALUES (?, (SELECT COALESCE(MAX(position), 0) + 1 FROM pnit_public_moods), ?)", (checked.name, mood_definition(checked)))
    conn.commit()


def delete_public_mood(conn: DB, name: str) -> None:
    """Delete a public mood. Raises ValueError if there's none of that name or another public mood includes it."""
    moods = public_moods(conn)
    if name not in moods:
        raise ValueError(f"No public mood {name}")
    _check_public_moods({n: m for n, m in moods.items() if n != name})
    conn.execute("DELETE FROM pnit_public_moods WHERE name = ?", (name,))
    conn.commit()


def user_moods(conn: DB, username: str) -> dict[str, Mood]:
    """The user's own moods by name."""
    moods = {r["name"]: Mood(r["name"], []) for r in conn.execute("SELECT name FROM pnit_rules WHERE username = ?", (username,))}
    values: dict[tuple[str, int], list[str]] = defaultdict(list)
    shape: dict[tuple[str, int], tuple[str, bool]] = {}
    for r in conn.execute("SELECT rule, clause, negated, kind, value FROM pnit_rule_literals WHERE username = ?"
                          " ORDER BY rule, clause, position, value", (username,)):
        values[(r["rule"], r["clause"])].append(r["value"])
        shape[(r["rule"], r["clause"])] = (r["kind"], bool(r["negated"]))
    for (name, clause), vals in sorted(values.items()):
        if name in moods:
            kind, negated = shape[(name, clause)]
            moods[name].clauses.append(Clause(kind, tuple(vals), negated))
    for mood in moods.values():
        mood.clauses = tidy_clauses(mood.clauses)
    for r in conn.execute("SELECT rule, feature FROM pnit_rule_features WHERE username = ? ORDER BY feature", (username,)):
        if r["rule"] in moods:
            moods[r["rule"]].features += (r["feature"],)
    return moods


def all_moods(conn: DB, username: str) -> dict[str, Mood]:
    """key -> mood: the user's own by name, then the public ones as PUBLIC_PREFIX + name."""
    moods: dict[str, Mood] = dict(user_moods(conn, username))
    moods.update({PUBLIC_PREFIX + name: mood for name, mood in public_moods(conn).items()})
    return moods


def _phrase(text: str) -> str:
    """text for pnit_query (websearch syntax) as one phrase, never an operator."""
    return '"' + text.replace('"', " ") + '"'


def _text_match_sql(text: str, postgres: bool = False) -> tuple[str, list]:
    """A story with the word or phrase text in its title or body, or as the label or a name of an
    entity found in it. Postgres: whole words, stemmed per the story's language and accents folded
    (full text, migration 021). SQLite: a case-insensitive substring."""
    if postgres:
        phrase = _phrase(text)
        # One subquery, not an OR beside the entities': an OR there makes Postgres skip the index
        # and work out every story's words.
        sql = ("id IN (SELECT id FROM pnit_documents WHERE pnit_story_tsv(language, title, body) @@ pnit_query(?)"
               " UNION SELECT story FROM pnit_story_entities WHERE entity IN ("
               "SELECT entity FROM pnit_entities WHERE to_tsvector('pnit_simple', label) @@ pnit_query(?)"
               " UNION SELECT entity FROM pnit_entity_cache WHERE entity <> '' AND to_tsvector('pnit_simple', surface) @@ pnit_query(?)))")
        return sql, [phrase] * 3
    pattern = "%" + re.sub(r"([\\%_])", r"\\\1", text.lower()) + "%"
    sql = ("(LOWER(title) LIKE ? ESCAPE '\\' OR LOWER(body) LIKE ? ESCAPE '\\'"
           " OR id IN (SELECT story FROM pnit_story_entities WHERE entity IN ("
           "SELECT entity FROM pnit_entities WHERE LOWER(label) LIKE ? ESCAPE '\\'"
           " UNION SELECT entity FROM pnit_entity_cache WHERE entity <> '' AND LOWER(surface) LIKE ? ESCAPE '\\')))")
    return sql, [pattern] * 4


def _text_term_sql(term: str, postgres: bool = False, viewer: str | None = None) -> tuple[str, list]:
    """A story matching one term of a text clause: a label pill (label:X; see label_sql), else the word
    or phrase (see _text_match_sql)."""
    if term.startswith("label:") and term[len("label:"):]:
        return label_sql([term[len("label:"):]], viewer)
    return _text_match_sql(term, postgres)


def _resolve(moods: dict[str, Mood], ref: str, from_public: bool) -> str | None:
    """The key a mood clause's value refers to: a key as given (public:X), else the user's own mood of
    that name, else the public one; a public mood refers only to public ones. None if there's none."""
    if ref.startswith((PUBLIC_PREFIX, "~")):  # a key as it is (~N: a mood changed on the page, see view_clauses)
        return ref if ref in moods else None
    if not from_public and ref in moods and not moods[ref].public:
        return ref
    return PUBLIC_PREFIX + ref if PUBLIC_PREFIX + ref in moods else None


def clause_sql(clause: Clause, moods: dict[str, Mood] | None = None, seen: tuple[str, ...] = (), public: bool = False,
               strict: bool = False, postgres: bool = False, viewer: str | None = None) -> tuple[str, list]:
    """A WHERE expression on pnit_documents for the stories a clause lets in, and its params. A mood
    clause is any of its moods (from moods; expanded in place, seen guarding against a mood including
    itself). strict: raise ValueError on an unknown mood or such a loop, else leave it out. postgres:
    text matches by full text (see _text_match_sql). viewer: whose labels (label_sql) and PAID_LABEL a label clause means."""
    if clause.kind == "mood":
        sql, params = _mood_sql(clause, moods, seen, public, strict, postgres, viewer)
    elif clause.kind == "text":
        sql, params = _any([_text_term_sql(t, postgres, viewer) for t in clause.values])
    else:
        sql, params = _literal_sql(clause, viewer)
    if clause.negated and clause.kind == "language":  # none of them, of a language known: not a source that declares none
        return f"(NOT {sql} AND source IN (SELECT source FROM pnit_source_languages WHERE language <> ''))", params
    if clause.kind == "language":  # or translated into one of them, for a viewer with translate on (see translating)
        marks = ", ".join("?" * len(clause.values))
        sql = (f"({sql} OR (id IN (SELECT story FROM pnit_translations WHERE language IN ({marks}))"
               " AND EXISTS (SELECT 1 FROM pnit_user_features WHERE username = ? AND feature = 'translate')))")
        params = [*params, *clause.values, viewer or ""]
    return (f"NOT {sql}" if clause.negated else sql), params


def _any(parts: Sequence[tuple[str, list]]) -> tuple[str, list]:
    """Expressions OR'd, with their params in order."""
    return "(" + " OR ".join(s for s, _p in parts) + ")", [p for _s, ps in parts for p in ps]


def _mood_sql(clause: Clause, moods: dict[str, Mood] | None, seen: tuple[str, ...], public: bool,
              strict: bool, postgres: bool, viewer: str | None) -> tuple[str, list]:
    """A mood clause: any of its moods, each expanded (see clause_sql). None of them known: no story."""
    subs: list[tuple[str, list]] = []
    for ref in clause.values:
        key = _resolve(moods or {}, ref, public)
        if key is None or key in seen:
            if strict:
                raise ValueError(f"{' → '.join(k.removeprefix(PUBLIC_PREFIX) for k in (*seen, key))}: a mood can't include itself"
                                 if key else f"No mood {ref}")
            continue
        sql, params = search_sql(moods[key].clauses, moods, (*seen, key), moods[key].public, strict, postgres, viewer) or ("(1 = 1)", [])
        subs.append((f"({sql})", params))
    return _any(subs) if subs else ("(1 = 0)", [])


def _literal_sql(clause: Clause, viewer: str | None) -> tuple[str, list]:
    """A source, language, label or entity clause: any of its values. PAID_LABEL means the viewer's paid sources."""
    marks = ", ".join("?" * len(clause.values))
    sql = {
        "language": f"source IN (SELECT source FROM pnit_source_languages WHERE language IN ({marks}))",
        "source": f"source IN ({marks})",
        "label": "",
        "entity": f"id IN (SELECT story FROM pnit_story_entities WHERE entity IN ({marks}))",  # enrich found it there
    }[clause.kind]
    params = list(clause.values)
    if clause.kind == "label":
        sql, params = label_sql(clause.values, viewer)
    if clause.kind == "label" and PAID_LABEL in clause.values:
        sql = f"({sql} OR source IN (SELECT source FROM pnit_user_paid WHERE username = ?))"
        params.append(viewer or "")
    return sql, params


def split_kind(clauses: Sequence[Clause], moods: dict[str, Mood], kind: str) -> tuple[list[Clause], list[Clause]]:
    """A search's clauses as (the rest, its clauses of kind that let stories in): each mood clause of one
    mood is put in its place as that mood's clauses first (as the filter panel's Expand does), so a kind
    restricted inside a mood (Normal's My Languages) is found too. A mood clause of several moods, or one
    that isn't known, stays as it is, in the rest."""
    flat: list[Clause] = []
    todo, seen = list(clauses), 0
    while todo:
        c = todo.pop(0)
        key = _resolve(moods, c.values[0], False) if c.kind == "mood" and not c.negated and len(c.values) == 1 else None
        if key is not None and seen < 50:  # 50: more than any real nesting, and no loop goes on forever
            seen += 1
            todo[:0] = moods[key].clauses
        else:
            flat.append(c)
    return [c for c in flat if c.kind != kind or c.negated], [c for c in flat if c.kind == kind and not c.negated]


def search_sql(clauses: Sequence[Clause], moods: dict[str, Mood] | None = None, seen: tuple[str, ...] = (), public: bool = False,
               strict: bool = False, postgres: bool = False, viewer: str | None = None) -> tuple[str, list] | None:
    """The WHERE expression and params for a search: all of its clauses (see clause_sql). None (every story) for none."""
    if not clauses:
        return None
    parts = [clause_sql(c, moods, seen, public, strict, postgres, viewer) for c in clauses]
    return " AND ".join(s for s, _p in parts), [p for _s, ps in parts for p in ps]


SINGLE_VALUED = ("source", "language")  # a story has one of each: two different ones can't both hold
DNF_LIMIT = 100_000  # conjunctions; past it, _canonical compares the clauses as they are


def _options(c: Clause, moods: dict[str, Mood] | None, seen: tuple[str, ...], public: bool) -> set | None:
    """A clause that isn't negated, as conjunctions any one of which satisfies it (see _dnf).
    None when a mood it includes has no DNF."""
    if c.kind != "mood":
        return {frozenset([(c.kind, v, False)]) for v in c.values}
    options: set = set()
    for ref in c.values:
        key = _resolve(moods or {}, ref, public)
        if key is None or key in seen:
            continue
        sub = _dnf(moods[key].clauses, moods, (*seen, key), moods[key].public)
        if sub is None:
            return None
        options |= sub
    return options


def _consistent(conj: frozenset) -> bool:
    """Whether a conjunction needs at most one source and one language."""
    return all(len({v for k, v, n in conj if k == kind and not n}) <= 1 for kind in SINGLE_VALUED)


def _dnf(clauses: Sequence[Clause], moods: dict[str, Mood] | None = None, seen: tuple[str, ...] = (),
         public: bool = False) -> frozenset | None:
    """A search (clauses, all of which must hold) as a disjunction of conjunctions: the set of
    conjunctions, each a set of literals (kind, value, negated). A negated clause is a conjunction of
    negated literals, added to every one; a mood clause, the union of its moods' (from moods). Conjunctions
    needing two different sources or languages are dropped, and so are those another one's subset makes
    redundant. None past DNF_LIMIT, or for a negated mood clause. O(product of the clauses' sizes)."""
    if any(c.negated and c.kind == "mood" for c in clauses):
        return None
    conjunctions = {_negated_literals(clauses)}
    for c in (c for c in clauses if not c.negated):
        options = _options(c, moods, seen, public)
        if options is None or len(conjunctions) * max(1, len(options)) > DNF_LIMIT:
            return None
        conjunctions = {conj | option for conj in conjunctions for option in options}
        conjunctions = {conj for conj in conjunctions if _consistent(conj)}
    return _minimal(conjunctions)


def _negated_literals(clauses: Sequence[Clause]) -> frozenset:
    """The literals every conjunction has: each value of each negated clause, negated."""
    return frozenset((c.kind, v, True) for c in clauses if c.negated for v in c.values)


def _minimal(conjunctions: set) -> frozenset:
    """The conjunctions no other one's subset makes redundant."""
    return frozenset(conj for conj in conjunctions if not any(other < conj for other in conjunctions))


def _canonical(clauses: Sequence[Clause], moods: dict[str, Mood] | None = None, public: bool = False) -> frozenset:
    """A search in a form two searches finding the same stories share, whatever the order of their
    clauses or of the values in each: its DNF (see _dnf), else (too big) its clauses as sets."""
    dnf = _dnf(clauses, moods, public=public)
    return frozenset([("dnf", dnf)]) if dnf is not None else frozenset((c.kind, c.negated, frozenset(c.values)) for c in clauses)


def matching_mood(moods: dict[str, Mood], clauses: Sequence[Clause], saved: dict[str, Mood] | None = None) -> str:
    """The key of a saved mood (of saved: moods, if not given) that is exactly this search (the user's own
    first), else "". moods resolves the search's mood clauses."""
    if not clauses:
        return ""
    want = _canonical(clauses, moods)
    saved = moods if saved is None else saved
    for key in sorted(saved, key=lambda k: (moods[k].public, k)):
        if _canonical(moods[key].clauses, moods, moods[key].public) == want:
            return key
    return ""


def default_mood(conn: DB, username: str) -> str:
    """The key of the mood a user's pages start on (pnit_users.default_mood) while it exists; "" (every story) otherwise."""
    row = conn.execute("SELECT default_mood FROM pnit_users WHERE email = ?", (username,)).fetchone()
    return row["default_mood"] if row and row["default_mood"] in all_moods(conn, username) else ""


def set_default_mood(conn: DB, username: str, key: str) -> None:
    """Make the mood `key` (or "": every story) where the user's pages start. Raises ValueError."""
    if key and key not in all_moods(conn, username):
        raise ValueError("No such mood")
    conn.execute("UPDATE pnit_users SET default_mood = ? WHERE email = ?", (key, username))
    conn.commit()


def check_mood(conn: DB, username: str, mood: Mood, old_name: str = "") -> Mood:
    """The mood as save_mood would save it. Raises ValueError: an unusable or taken name, no clauses."""
    name = _checked_name(conn, username, mood, old_name)
    checked = Mood(name, tidy_clauses(mood.clauses), tuple(f for f in mood.features if f in FEATURES))
    _check_no_loops(conn, username, checked, old_name)
    return checked


def _checked_name(conn: DB, username: str, mood: Mood, old_name: str) -> str:
    """The mood's name, tidied. Raises ValueError: an unusable or taken name, no such old_name, no clauses."""
    name = mood_name(mood.name)
    own = user_moods(conn, username)
    if not name:
        raise ValueError(f"A name is needed, of at most {MAX_MOOD_NAME} characters")
    if old_name and old_name not in own:
        raise ValueError(f"No mood {old_name}")
    if name in own and name != old_name:
        raise ValueError(f"There is already a mood {name}")
    if not mood.clauses:
        raise ValueError("A mood needs at least one clause")
    return name


def _check_no_loops(conn: DB, username: str, checked: Mood, old_name: str) -> None:
    """The moods it lists must exist, and none may lead back to it (also through the user's others).
    Raises ValueError (see clause_sql's strict)."""
    name = checked.name
    moods = all_moods(conn, username)
    if old_name:
        del moods[old_name]
        for other in moods.values():
            if not other.public:
                other.clauses = [Clause(c.kind, tuple(name if c.kind == "mood" and v == old_name else v for v in c.values), c.negated)
                                 for c in other.clauses]
    moods[name] = checked
    for key, other in moods.items():
        if not other.public:
            search_sql(other.clauses, moods, (key,), False, strict=True)


POINTABLE_KINDS = ("language", "source", "label")  # a mood of one such clause can be pointed at (point_at_moods)


def one_clause(mood: Mood | None) -> Clause | None:
    """The mood's clause if it is one (not negated) language, source or label clause: My Languages, My Sources."""
    if mood and len(mood.clauses) == 1 and not mood.clauses[0].negated and mood.clauses[0].kind in POINTABLE_KINDS:
        return mood.clauses[0]
    return None


def point_at_moods(clauses: Sequence[Clause], own: Mapping[str, Mood], skip: Sequence[str] = ()) -> list[Clause]:
    """The clauses with each one that is exactly another mood's one clause (see one_clause; not of the
    moods in skip) as `mood THAT`, so it follows that mood. A mood of one clause stays as it is (else
    it would only name the other). O(clauses × moods)."""
    if len(clauses) < 2:
        return list(clauses)
    alike = {(c.kind, frozenset(c.values)): name for name, m in sorted(own.items(), reverse=True)
             if name not in skip and (c := one_clause(m))}
    return [Clause("mood", (alike[(c.kind, frozenset(c.values))],)) if not c.negated and (c.kind, frozenset(c.values)) in alike
            else c for c in clauses]


def used_by(own: Mapping[str, Mood], name: str) -> list[str]:
    """The user's moods with a clause pointing at this one alone (`mood NAME`): those its changes reach."""
    return sorted(k for k, m in own.items() if k != name and any(c.kind == "mood" and not c.negated and c.values == (name,)
                                                                 for c in m.clauses))


def save_mood(conn: DB, username: str, mood: Mood, old_name: str = "", keep: Sequence[str] = (), point: bool = True,
              adopt: Sequence[str] = ()) -> None:
    """Save one of the user's moods (replacing old_name's, renaming it). A clause that is exactly another
    mood's one clause points at it (point_at_moods; not if point is False). keep: moods pointing at
    this one (used_by) that keep what it was: their `mood NAME` clause becomes its old clauses, the
    others follow the change. adopt: moods holding a copy of its one clause (one_clause), as it was
    or as it is now, that point at it instead, so they get its changes too. Raises ValueError, see check_mood."""
    own = user_moods(conn, username)
    if point:
        mood = Mood(mood.name, point_at_moods(tidy_clauses(mood.clauses), own, (mood_name(mood.name), old_name)), mood.features,
                    mood.public)
    before = own.get(old_name or mood_name(mood.name))
    kept = [k for k in keep if before and k in used_by(own, before.name)]
    mood = check_mood(conn, username, mood, old_name)
    _write_mood(conn, username, mood, old_name)
    for k in kept:  # as it was: its old clauses in place of the clause pointing at it
        d = own[k]
        clauses = [x for c in d.clauses for x in (before.clauses if c.kind == "mood" and not c.negated and c.values == (before.name,) else [c])]
        save_mood(conn, username, Mood(d.name, clauses, d.features), d.name, point=False)
    old, new = one_clause(before), one_clause(mood)
    for k in (adopt if old and new else []):  # a copy of its clause, old or new: now `mood NAME`
        d = own.get(k)
        if not d or k in (mood.name, old_name):
            continue
        same = lambda c: not c.negated and c.kind == old.kind and set(c.values) in (set(old.values), set(new.values))
        clauses = [Clause("mood", (mood.name,)) if same(c) else c for c in d.clauses]
        save_mood(conn, username, Mood(d.name, clauses, d.features), d.name, point=False)


def set_one_clause(conn: DB, username: str, name: str, clause: Clause) -> None:
    """One of the user's moods of one clause (one_clause: My Sources) becomes clause, of the same kind;
    the moods pointing at it follow. Raises ValueError otherwise."""
    old = one_clause(mood := user_moods(conn, username).get(name))
    if not old or clause.negated or clause.kind != old.kind:
        raise ValueError(f"{name} is not one {clause.kind} clause of yours")
    save_mood(conn, username, Mood(mood.name, [clause], mood.features), mood.name)


def _write_mood(conn: DB, username: str, mood: Mood, old_name: str) -> None:
    """Replace old_name's rows (if any) and mood's own with mood's; a rename moves the default and the
    moods listing it along."""
    for other in ([old_name] if old_name else []) + [mood.name]:
        _delete_mood_rows(conn, username, other)
    conn.execute("INSERT INTO pnit_rules (username, name) VALUES (?, ?)", (username, mood.name))
    conn.executemany(
        "INSERT INTO pnit_rule_literals (username, rule, clause, position, negated, kind, value) VALUES (?, ?, ?, 0, ?, ?, ?)",
        [(username, mood.name, c, int(clause.negated), clause.kind, v)
         for c, clause in enumerate(mood.clauses) for v in dict.fromkeys(clause.values)])
    conn.executemany("INSERT INTO pnit_rule_features (username, rule, feature) VALUES (?, ?, ?)",
                     [(username, mood.name, f) for f in dict.fromkeys(mood.features)])
    if old_name and old_name != mood.name:
        conn.execute("UPDATE pnit_users SET default_mood = ? WHERE email = ? AND default_mood = ?", (mood.name, username, old_name))
        conn.execute("UPDATE pnit_rule_literals SET value = ? WHERE username = ? AND kind = 'mood' AND value = ?",
                     (mood.name, username, old_name))  # the moods listing it follow the rename
        conn.execute("UPDATE pnit_watches SET mood = ? WHERE username = ? AND mood = ?", (mood.name, username, old_name))  # and its watch
    conn.commit()


def _delete_mood_rows(conn: DB, username: str, name: str) -> None:
    for table, column in [("pnit_rules", "name"), ("pnit_rule_literals", "rule"), ("pnit_rule_features", "rule")]:
        conn.execute(f"DELETE FROM {table} WHERE username = ? AND {column} = ?", (username, name))


def delete_mood(conn: DB, username: str, name: str) -> None:
    """Delete one of the user's moods. Raises ValueError if it isn't theirs, or another of theirs lists it."""
    own = user_moods(conn, username)
    if name not in own:
        raise ValueError(f"No mood {name}")
    listing = sorted(m.name for m in own.values() if any(c.kind == "mood" and name in c.values for c in m.clauses))
    if listing:
        raise ValueError(f"{', '.join(listing)} list{'s' if len(listing) == 1 else ''} {name}: change {'it' if len(listing) == 1 else 'them'} first")
    _delete_mood_rows(conn, username, name)
    conn.execute("UPDATE pnit_users SET default_mood = '' WHERE email = ? AND default_mood = ?", (username, name))
    conn.execute("DELETE FROM pnit_watches WHERE username = ? AND mood = ?", (username, name))  # nothing left to watch
    conn.commit()


def _copied_starter_sources(conn: DB) -> list[str]:
    """Migration 019 only: STARTER_SOURCES_FROM's My Sources (else their Normal's), else the sources
    labeled default (as starters were labeled before migration 022)."""
    theirs = user_moods(conn, STARTER_SOURCES_FROM)
    mood = theirs.get("My Sources") or theirs.get(STARTER_MOOD)
    found = [v for c in (mood.clauses if mood else []) if c.kind == "source" and not c.negated for v in c.values]
    return found or sorted(s for s, labels in source_labels(conn).items() if "default" in labels)


def starter_sources(conn: DB) -> list[str]:
    """The starter sources: those labelled STARTER_LABEL (see record_labels). A new
    user's My Sources; one added later is added to everyone's (see give_new_starters)."""
    return sorted(s for s, labels in source_labels(conn).items() if STARTER_LABEL in labels)


def _record_starters(conn: DB, username: str, sources: Sequence[str], shown: bool) -> None:
    if not sources:  # an empty executemany still opens a transaction (SQLite), left holding the write lock
        return
    conn.executemany("INSERT INTO pnit_starters_given (username, source, given_at, shown) VALUES (?, ?, ?, ?)"
                     " ON CONFLICT DO NOTHING", [(username, s, int(time.time()), int(shown)) for s in sources])


def give_new_starters(conn: DB, username: str) -> None:
    """Add to the user's My Sources the starter sources they haven't had yet (added to feeds.txt since),
    to be shown to them (see new_starters). Each reaches a user once: one they take out stays out.
    Without a My Sources (deleted or renamed), they're only recorded."""
    given = {r["source"] for r in conn.execute("SELECT source FROM pnit_starters_given WHERE username = ?", (username,))}
    new = [s for s in starter_sources(conn) if s not in given]
    if not new:
        return
    mine = user_moods(conn, username).get("My Sources")
    clause = next((c for c in mine.clauses if c.kind == "source" and not c.negated), None) if mine else None
    added = [s for s in new if clause and s not in clause.values]
    if mine and clause and added:
        clauses = [Clause("source", clause.values + tuple(added)) if c is clause else c for c in mine.clauses]
        save_mood(conn, username, Mood(mine.name, clauses, mine.features), mine.name, point=False)
    _record_starters(conn, username, added, shown=False)
    _record_starters(conn, username, [s for s in new if s not in added], shown=True)
    conn.commit()


def new_starters(conn: DB, username: str) -> list[str]:
    """The starter sources added to the user's My Sources that they haven't been shown yet."""
    return [r["source"] for r in conn.execute(
        "SELECT source FROM pnit_starters_given WHERE username = ? AND shown = 0 ORDER BY source", (username,))]


def give_starter_mood(conn: DB, username: str, languages: Sequence[str] = (), sources: Sequence[str] = ()) -> None:
    """Give the user Normal (their languages ∧ their sources) as their default mood, unless they have
    a mood of that name, and its halves (see give_part_moods): moods of their own, to change as they
    like. Without languages: STARTER_LANGUAGES; without sources: starter_sources.
    Either way, today's starter sources count as had (see give_new_starters)."""
    if STARTER_MOOD in user_moods(conn, username):
        return
    _record_starters(conn, username, starter_sources(conn), shown=True)
    clauses = [c for c in (Clause("language", tuple(languages or STARTER_LANGUAGES)),
                           Clause("source", tuple(sources or starter_sources(conn)))) if c.values]
    if not clauses:  # nothing to start from (a new database): every story
        return
    save_mood(conn, username, Mood(STARTER_MOOD, clauses, tuple(sorted(FEATURE_DEFAULTS))))
    set_default_mood(conn, username, STARTER_MOOD)
    give_part_moods(conn, username)
    # Saved again, now its halves exist: its clauses point at them, so it follows their changes.
    save_mood(conn, username, Mood(STARTER_MOOD, clauses, tuple(sorted(FEATURE_DEFAULTS))), STARTER_MOOD)


def give_part_moods(conn: DB, username: str) -> None:
    """Give the user My Languages and My Sources: their Normal's language and source clauses, as
    moods of their own, unless they have moods of those names."""
    own = user_moods(conn, username)
    normal = own.get(STARTER_MOOD)
    for name, kind in PART_MOODS:
        clause = next((c for c in normal.clauses if c.kind == kind and not c.negated), None) if normal else None
        if clause and name not in own:
            save_mood(conn, username, Mood(name, [clause], tuple(sorted(FEATURE_DEFAULTS))))


def view_clauses(conn: DB, username: str, moods: list[str] | None, sources: Sequence[str] = (), languages: Sequence[str] = (),
                 clauses: Sequence[str] = (), box: str = "", labels: Sequence[str] = (),
                 changes: Mapping[str, Sequence[str]] | None = None, made: dict[str, Mood] | None = None) -> list[Clause]:
    """A page's search: its moods (keys; the user's default mood when None, none when []): one mood's
    clauses, or any of several (a mood clause, changes applied to each); the source, language and label sections' choices as a clause each, the committed clauses (as
    format_clause writes them; unreadable ones left out), and the search box as a text clause.
    Unknown moods are left out."""
    known = all_moods(conn, username)
    if moods is None:
        default = default_mood(conn, username)
        moods = [default] if default else []
    moods = [key for key in moods if key in known]
    if changes and len(moods) > 1 and made is not None:
        moods = _changed_moods(known, moods, changes, made)
    # One mood: its clauses (to change them); several: any of them, a mood clause.
    found = list(known[moods[0]].clauses) if len(moods) == 1 else [Clause("mood", tuple(moods))] if moods else []
    found += _section_clauses(sources, languages, labels)
    found += [c for c in map(_parsed_clause, clauses) if c is not None]
    if text_clause(box):
        found.append(text_clause(box))
    return list(dict.fromkeys(found))


def _changed_moods(known: dict[str, Mood], moods: list[str], changes: Mapping[str, Sequence[str]],
                   made: dict[str, Mood]) -> list[str]:
    """Several moods, each with changes (kind -> values; none: no such clause) in place of its clause
    of that kind: made here, into made, under keys of their own ("~1", …), for search_sql and
    matching_mood. Returns those keys."""
    keys = []
    for i, key in enumerate(moods, 1):
        kept = [c for c in known[key].clauses if c.negated or c.kind not in changes]
        kept += [Clause(kind, tuple(values)) for kind, values in changes.items() if values]
        made[f"~{i}"] = Mood(known[key].name, kept)
        keys.append(f"~{i}")
    return keys


def _section_clauses(sources: Sequence[str], languages: Sequence[str], labels: Sequence[str]) -> list[Clause]:
    """The source, language and label sections' choices, a clause each (none for an empty one)."""
    found = []
    if sources:
        found.append(Clause("source", tuple(dict.fromkeys(sources))))
    if languages:
        found.append(Clause("language", tuple(dict.fromkeys(_language(x) for x in languages))))
    if labels:
        found.append(Clause("label", tuple(dict.fromkeys(labels))))
    return found


def _parsed_clause(text: str) -> Clause | None:
    """A committed clause as format_clause writes it; None when it can't be read."""
    try:
        return parse_clause(text)
    except ValueError:
        return None


def entity_labels(conn: DB, entities: Sequence[str]) -> dict[str, str]:
    """Each of these entities' label (those the catalog lacks left out)."""
    found: dict[str, str] = {}
    for i in range(0, len(entities), 500):
        chunk = list(entities[i:i + 500])
        found.update((r["entity"], r["label"]) for r in conn.execute(
            f"SELECT entity, label FROM pnit_entities WHERE entity IN ({', '.join('?' * len(chunk))})", chunk))
    return found


def mood_list(conn: DB, username: str, search: Sequence[Clause] = (), made: dict[str, Mood] | None = None) -> MoodList:
    """The user's moods and the public ones, with their clauses as text, the default mood, and the
    mood the page's search is exactly (if any)."""
    moods = all_moods(conn, username)
    order = sorted(moods, key=lambda k: (moods[k].public, moods[k].name.lower(), moods[k].name))
    watching = {r["mood"] for r in conn.execute("SELECT mood FROM pnit_watches WHERE username = ?", (username,))}
    admin = is_admin(conn, username)
    return {
        "default": default_mood(conn, username),
        "matching": matching_mood({**moods, **(made or {})}, search, saved=moods),
        "entity_labels": entity_labels(conn, sorted({v for m in moods.values() for c in m.clauses if c.kind == "entity" for v in c.values})),
        "moods": [{"key": k, "name": moods[k].name, "public": moods[k].public,
                   "clauses": [format_clause(c) for c in moods[k].clauses],
                   "parts": [{"kind": c.kind, "values": list(c.values), "negated": c.negated} for c in moods[k].clauses],
                   "features": list(moods[k].features),
                   "used_by": [] if moods[k].public else used_by({n: m for n, m in moods.items() if not m.public}, k),
                   "watched": k in watching} for k in order],
        "available_features": available_features(admin),
    }


# Labels: a source's, the same for everyone (pnit_source_labels), on each of its stories too (pnit_story_labels,
# origin "feed"); a story's own, from the classifier (origin "enrich"). A source's labels are first its feed's
# (CONNECTOR_LABELS; feeds.txt's label=, none there now), then the database's (pnit_labelled_sources), which admins change on the
# Sources page. Each user may add labels to a source, or take them away, for themselves (pnit_user_source_labels).
LABEL_RE = re.compile(r"[a-z0-9][a-z0-9-]{0,39}")


def _set_source_labels(conn: DB, source: str, labels: Sequence[str]) -> None:
    """The source's labels become these, on all its stories too; it's in pnit_labelled_sources. Doesn't commit."""
    conn.execute("DELETE FROM pnit_source_labels WHERE source = ?", (source,))
    conn.executemany("INSERT INTO pnit_source_labels (source, label) VALUES (?, ?)", [(source, label) for label in labels])
    conn.execute("DELETE FROM pnit_story_labels WHERE origin = 'feed' AND story IN (SELECT id FROM pnit_documents WHERE source = ?)",
                 (source,))
    for label in labels:
        conn.execute("INSERT INTO pnit_story_labels (story, label, origin) SELECT id, ?, 'feed' FROM pnit_documents"
                     " WHERE source = ? ON CONFLICT DO NOTHING", (label, source))
    conn.execute("INSERT INTO pnit_labelled_sources (source) VALUES (?) ON CONFLICT DO NOTHING", (source,))


def record_labels(conn: DB, docs: list[Document], labels: Sequence[str]) -> None:
    """Give the stories of docs their source's labels (origin "feed"). A source not labelled before gets
    labels, those of its feed; after that its labels are the database's (see set_source_labels)."""
    kept = {r["source"] for r in conn.execute("SELECT source FROM pnit_labelled_sources")}
    for source in sorted({d.source for d in docs} - kept):
        _set_source_labels(conn, source, sorted(set(labels)))
    now = source_labels(conn)
    conn.executemany("INSERT INTO pnit_story_labels (story, label, origin) SELECT id, ?, 'feed' FROM pnit_documents"
                     " WHERE id = ? ON CONFLICT DO NOTHING", [(label, d.id) for d in docs for label in now.get(d.source, [])])
    conn.commit()


def _checked_labels(labels: Iterable[str]) -> list[str]:
    """The labels, sorted, without duplicates. Raises ValueError for one that isn't lower-case letters,
    digits and hyphens (at most 40)."""
    labels = sorted({label.strip().lower() for label in labels if label.strip()})
    bad = [label for label in labels if not LABEL_RE.fullmatch(label)]
    if bad:
        raise ValueError(f"{', '.join(bad)}: a label is lower-case letters, digits and hyphens, at most 40")
    return labels


def set_source_labels(conn: DB, source: str, labels: Iterable[str]) -> None:
    """Set a source's labels, for everyone (an admin's change). Raises ValueError (see _checked_labels)."""
    _set_source_labels(conn, source, _checked_labels(labels))
    conn.commit()


def user_label_changes(conn: DB, username: str) -> dict[str, tuple[set[str], set[str]]]:
    """source -> (the labels the user added to it, those they took away), for themselves."""
    changes: dict[str, tuple[set[str], set[str]]] = {}
    for r in conn.execute("SELECT source, label, added FROM pnit_user_source_labels WHERE username = ?", (username,)):
        changes.setdefault(r["source"], (set(), set()))[0 if r["added"] else 1].add(r["label"])
    return changes


def my_source_labels(conn: DB, username: str) -> dict[str, list[str]]:
    """source -> its labels for the user: everyone's, with theirs added and those they took away gone."""
    labels = {s: set(ls) for s, ls in source_labels(conn).items()}
    for source, (added, removed) in user_label_changes(conn, username).items():
        labels[source] = (labels.get(source, set()) | added) - removed
    return {s: sorted(ls) for s, ls in labels.items() if ls}


def set_my_source_labels(conn: DB, username: str, source: str, labels: Iterable[str]) -> None:
    """The source's labels for the user become these: kept as what they add to everyone's, and take away.
    Raises ValueError (see _checked_labels)."""
    want, everyone = set(_checked_labels(labels)), set(source_labels(conn).get(source, []))
    conn.execute("DELETE FROM pnit_user_source_labels WHERE username = ? AND source = ?", (username, source))
    conn.executemany("INSERT INTO pnit_user_source_labels (username, source, label, added) VALUES (?, ?, ?, ?)",
                     [(username, source, label, 1) for label in sorted(want - everyone)]
                     + [(username, source, label, 0) for label in sorted(everyone - want)])
    conn.commit()


def label_sql(labels: Sequence[str], viewer: str | None) -> tuple[str, list]:
    """Stories with any of the labels, for the viewer: their own (the classifier's), or their source's
    for the viewer (see my_source_labels; with no viewer, everyone's)."""
    marks = ", ".join("?" * len(labels))
    sql = (f"(id IN (SELECT story FROM pnit_story_labels WHERE label IN ({marks}) AND origin <> 'feed')"
           f" OR source IN (SELECT s.source FROM pnit_source_labels s WHERE s.label IN ({marks}) AND NOT EXISTS"
           " (SELECT 1 FROM pnit_user_source_labels u WHERE u.username = ? AND u.source = s.source AND u.label = s.label AND u.added = 0)"
           f" UNION SELECT source FROM pnit_user_source_labels WHERE username = ? AND added = 1 AND label IN ({marks})))")
    return sql, [*labels, *labels, viewer or "", viewer or "", *labels]


def source_labels(conn: DB) -> dict[str, list[str]]:
    """source -> its labels, sorted."""
    labels: dict[str, list[str]] = {}
    for r in conn.execute("SELECT source, label FROM pnit_source_labels ORDER BY source, label"):
        labels.setdefault(r["source"], []).append(r["label"])
    return labels


def user_feeds(conn: DB, username: str) -> list[Feed]:
    """The user's personal feeds."""
    rows = conn.execute("SELECT url, name FROM pnit_user_feeds WHERE username = ? ORDER BY LOWER(name), url", (username,))
    return [Feed(r["url"], r["name"], "", ()) for r in rows]


def all_user_feeds(conn: DB) -> list[tuple[str, Feed]]:
    """(username, feed) for every user's personal feeds."""
    rows = conn.execute("SELECT username, url, name FROM pnit_user_feeds ORDER BY username, url")
    return [(r["username"], Feed(r["url"], r["name"], "", ())) for r in rows]


def add_user_feed(conn: DB, username: str, url: str, name: str) -> None:
    conn.execute(
        "INSERT INTO pnit_user_feeds (username, url, name) VALUES (?, ?, ?)"
        " ON CONFLICT (username, url) DO UPDATE SET name = excluded.name",
        (username, url, name),
    )
    conn.commit()


def remove_user_feed(conn: DB, username: str, url: str) -> None:
    """Stops fetching the feed; its stories stay, still shown only to the user."""
    conn.execute("DELETE FROM pnit_user_feeds WHERE username = ? AND url = ?", (username, url))
    conn.commit()


def personal_feed_source(conn: DB, username: str, feed: Feed) -> str:
    """The source name a personal feed's stories carry: the one its last fetch recorded, else its
    name, else "" (never fetched, no name)."""
    status = conn.execute("SELECT source FROM pnit_feed_status WHERE feed = ?", (personal_feed_key(username, feed.url),)).fetchone()
    return (status["source"] if status else "") or feed.name


def personal_feed_key(username: str, url: str) -> str:
    """A personal feed's key in pnit_feed_status and pnit_feed_sizes (feeds.txt feeds use the URL)."""
    return f"{username} {url}"


# Optional UI features (Preferences > Optional Features): name -> (title, description).
# The UI shows or hides chrome (tabs, menu items) from the signed-in user's choices
# in pnit_user_features (see applyFeatures). Moods may still list features in the public moods
# file; those no longer drive the header.
FEATURES: dict[str, tuple[str, str]] = {
    "clusters": ("Show Clusters Tab", "The Clusters page in the header."),
    "entities": ("Show Entities Tab", "The Entities page in the header."),
    "beta-charts": ("Show Beta Charts", "The Coverage and Distribution charts on the Entities page."),
    "search-language": ("Search Language", "Type searches as terms (lang:fr, source:…, mood:…, label:…): each becomes a pill as you type, with suggestions."),
    "translate": ("Translate Stories", "Open a story's raw text translated into your language (from its ⋮ menu), and show tiles translated where a translation was made."),
    "full-text": ("Use Postgres Full-Text Engine", "Searches match whole words in any of their forms (election finds elections), ignoring accents, in each story's language. Only where the app runs on Postgres."),
}
# On for every new user and every existing user with no row yet (migration 016).
FEATURE_DEFAULTS = frozenset({"clusters", "entities", "full-text"})
# Beta: only for admins (pnit_users.admin, migration 024): others don't see them in Preferences
# and can't turn them on.
BETA_FEATURES = frozenset({"search-language"})
ADMIN_ONLY = BETA_FEATURES


def is_admin(conn: DB, username: str | None) -> bool:
    row = conn.execute("SELECT admin FROM pnit_users WHERE email = ?", (username,)).fetchone() if username else None
    return bool(row and row["admin"])


_DATA_FEATURE = re.compile(rb'data-feature="([\w-]+)"')


def hide_disabled_features(html: bytes, enabled: Iterable[str]) -> bytes:
    """Mark hidden each element of a page with data-feature="<name>" whose Optional Feature is off,
    so the first paint doesn't show it (applyFeatures in common.ts does the same live)."""
    on = {name.encode() for name in enabled}
    return _DATA_FEATURE.sub(lambda m: m.group(0) if m.group(1) in on else m.group(0) + b" hidden", html)


def available_features(admin: bool = False) -> list[Feature]:
    """FEATURES as the Preferences page lists them (ADMIN_ONLY ones only to an admin)."""
    return [{"name": n, "title": t, "description": d, "default": n in FEATURE_DEFAULTS}
            for n, (t, d) in FEATURES.items() if admin or n not in ADMIN_ONLY]


def user_features(conn: DB, username: str) -> list[str]:
    """Feature names the user has on in Preferences (only those still in FEATURES, and ADMIN_ONLY ones
    only for an admin), ordered."""
    admin = is_admin(conn, username)
    return [r["feature"] for r in conn.execute(
        "SELECT feature FROM pnit_user_features WHERE username = ? ORDER BY feature", (username,))
        if r["feature"] in FEATURES and (admin or r["feature"] not in ADMIN_ONLY)]


def translating(conn: DB, username: str | None) -> bool:
    """Whether the user has the Optional Feature translate on: else nothing about translations is served."""
    return bool(username) and "translate" in user_features(conn, username)


def full_text_search(conn: DB, username: str | None) -> bool:
    """Whether the user's searches use Postgres full text (Optional Feature full-text, migration 021);
    off, and on SQLite, they match substrings (see _text_match_sql)."""
    return conn.postgres and bool(username) and "full-text" in user_features(conn, username)


def save_user_features(conn: DB, username: str, features: Sequence[str]) -> None:
    """Replace the user's Optional Features with those in FEATURES (order kept, duplicates dropped;
    ADMIN_ONLY ones only for an admin)."""
    admin = is_admin(conn, username)
    wanted = [f for f in dict.fromkeys(features) if f in FEATURES and (admin or f not in ADMIN_ONLY)]
    conn.execute("DELETE FROM pnit_user_features WHERE username = ?", (username,))
    conn.executemany("INSERT INTO pnit_user_features (username, feature) VALUES (?, ?)",
                     [(username, f) for f in wanted])
    conn.commit()


def give_default_features(conn: DB, username: str) -> None:
    """Turn on FEATURE_DEFAULTS for a user who has no FEATURES-named Optional Features yet.
    Stale persona-era names do not count."""
    if user_features(conn, username):
        return
    conn.executemany(
        "INSERT INTO pnit_user_features (username, feature) VALUES (?, ?) ON CONFLICT DO NOTHING",
        [(username, f) for f in sorted(FEATURE_DEFAULTS)])
    conn.commit()


def like_story(conn: DB, username: str, story: str, liked: bool) -> None:
    """Like a story for a user, or take the like back."""
    if liked:
        conn.execute(
            "INSERT INTO pnit_user_likes (username, story, liked_at) VALUES (?, ?, ?) ON CONFLICT DO NOTHING",
            (username, story, int(time.time())),
        )
    else:
        conn.execute("DELETE FROM pnit_user_likes WHERE username = ? AND story = ?", (username, story))
    conn.commit()


def liked_ids(conn: DB, username: str, ids: Sequence[str]) -> set[str]:
    """Those of ids the user has liked."""
    liked: set[str] = set()
    for i in range(0, len(ids), 500):
        chunk = list(ids[i:i + 500])
        rows = conn.execute(
            f"SELECT story FROM pnit_user_likes WHERE username = ? AND story IN ({', '.join('?' * len(chunk))})",
            [username, *chunk],
        )
        liked.update(r["story"] for r in rows)
    return liked


def source_languages(conn: DB) -> dict[str, str]:
    """source -> the language its feed declares."""
    return {r["source"]: r["language"] for r in conn.execute("SELECT source, language FROM pnit_source_languages")}


def _visible(viewer: str | None, rule: tuple[str, list] | None = None) -> tuple[str, tuple]:
    """WHERE clause and params keeping the stories viewer may see (see query_documents) and rule lets in."""
    where, params = ([], []) if viewer is None else (["(owner = '' OR owner = ?)"], [viewer])
    if rule:
        where.append(rule[0])
        params.extend(rule[1])
    return (" WHERE " + " AND ".join(where) if where else ""), tuple(params)


def refresh_source_counts(conn: DB) -> None:
    """pnit_source_counts counted anew from pnit_documents. Doesn't commit: readers see the old counts until then.
    An upsert, not delete-then-insert: a store meanwhile (add_source_counts, committed between the two) would make the
    insert's row a duplicate. Such a story may go uncounted till the next refresh. (WHERE 1 = 1: SQLite reads an
    INSERT … SELECT's ON CONFLICT only after a WHERE.)"""
    conn.execute("DELETE FROM pnit_source_counts WHERE NOT EXISTS (SELECT 1 FROM pnit_documents d"
                 " WHERE d.owner = pnit_source_counts.owner AND d.source = pnit_source_counts.source)")
    conn.execute("INSERT INTO pnit_source_counts (owner, source, stories)"
                 " SELECT owner, source, COUNT(*) FROM pnit_documents WHERE 1 = 1 GROUP BY owner, source"
                 " ON CONFLICT (owner, source) DO UPDATE SET stories = excluded.stories")


def add_source_counts(conn: DB, added: Iterable[tuple[str, str]]) -> None:
    """Count stories just stored, one (owner, source) each, into pnit_source_counts. Doesn't commit."""
    conn.executemany("INSERT INTO pnit_source_counts (owner, source, stories) VALUES (?, ?, ?)"
                     " ON CONFLICT (owner, source) DO UPDATE SET stories = pnit_source_counts.stories + excluded.stories",
                     [(owner, source, n) for (owner, source), n in Counter(added).items()])


def list_sources(conn: DB, viewer: str | None = None) -> list[tuple[str, int]]:
    """(source, story count) of the sources with stories viewer may see (see query_documents), from pnit_source_counts."""
    visible, params = _visible(viewer)
    rows = conn.execute(
        f"SELECT source, SUM(stories) AS n FROM pnit_source_counts{visible} GROUP BY source ORDER BY LOWER(source), source",
        params,
    )
    return [(r["source"], int(r["n"])) for r in rows]


def source_dates(conn: DB, source: str, viewer: str | None = None) -> "SourceDates":
    """The first and last publication dates (ISO 8601) of a source's stories viewer may see, "" if none."""
    visible, params = _visible(viewer, ("source = ? AND published_at <> ''", [source]))
    row = conn.execute(f"SELECT MIN(published_at) AS first, MAX(published_at) AS last FROM pnit_documents{visible}", params).fetchone()
    return {"first": row["first"] or "", "last": row["last"] or ""}

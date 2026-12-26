"""`pnit enrich --compare-ner`: the entities two NER models find in the same stories, side by side, writing
nothing to the database. spaCy's xx_ent_wiki_sm (what enrich runs) against GLiNER multi (gliner_names), each
name resolved as enrich resolves it (the names tables and the lemmatizers).

There's no gold standard here, so quality shows three ways: how many names each finds and how many of them
resolve to a Wikidata item (junk rarely does); the entities both find and those only one does; and examples of
those differences, in their sentence, for a person to judge. Plus how fast each runs (GLiNER on the GPU, if
there is one, and on the CPU). A short summary goes to the terminal; the whole report to one HTML file."""

from __future__ import annotations

import datetime
import html
import os
import platform
import socket
import time
from collections import Counter
from dataclasses import dataclass, field
from typing import Any, Callable

from pnitlib.db import DB, Row

from entities.lemmas import Lemmas
from entities.names import Finder, distinct
from entities.resolve import Names, wiki_of

PER_LANGUAGE = 50  # stories per language, by default
CPU_SAMPLE = 100  # stories GLiNER is also timed on the CPU with (spread over the languages)
EXAMPLES = 3  # stories shown per language: those the models disagree on most
UNRESOLVED_SHOWN = 8
KINDS = ("PER", "LOC", "ORG", "MISC", "")
REPORTS_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "reports")


@dataclass
class Found:
    """What one model found in one story, resolved."""

    names: list[tuple[str, str]] = field(default_factory=list)  # distinct (name, kind)
    entities: dict[str, tuple[str, str, str]] = field(default_factory=dict)  # entity -> (label, kind, name as written)
    unresolved: list[str] = field(default_factory=list)
    at: dict[str, int] = field(default_factory=dict)  # name -> where it first is in the text
    fallback: bool = False  # the model tagged nothing: capitalised runs


@dataclass
class Model:
    label: str
    finder: Any
    seconds: float = 0.0
    load: float = 0.0
    stories: list[Found] = field(default_factory=list)


def sample(conn: DB, per_language: int) -> list[Row]:
    """per_language stories (the first by id) of each language with that many, the languages with the most first.
    A language's variants (pt, pt-BR) and its wiki count as one, as enrich looks them up."""
    groups: dict[str, list[str]] = {}
    totals: Counter[str] = Counter()
    for r in conn.execute("SELECT COALESCE(language, '') AS language, COUNT(*) AS n FROM pnit_documents"
                          " GROUP BY COALESCE(language, '')"):
        wiki = wiki_of(r["language"])
        groups.setdefault(wiki, []).append(r["language"])
        totals[wiki] += r["n"]
    rows: list[Row] = []
    for wiki, n in totals.most_common():
        if n < per_language:
            continue
        raw = groups[wiki]
        rows += conn.execute(f"SELECT id, title, body, language, words FROM pnit_documents"
                             f" WHERE COALESCE(language, '') IN ({', '.join('?' * len(raw))}) ORDER BY id LIMIT ?",
                             (*raw, per_language)).fetchall()
    return rows


def _resolved(names: Names, lemmas: Lemmas, row: Row, mentions: list, resolve: Callable) -> Found:
    language = row["language"] or "en"
    wiki = wiki_of(language)
    out = Found(names=distinct(mentions), fallback=bool(mentions) and all(m[1] == "" for m in mentions))
    for name, _kind, start, _end in mentions:
        out.at.setdefault(name, start)
    for name, kind in out.names:
        entity = resolve(names, lemmas, language, name)
        if entity:
            article = names.article(entity, ["en", wiki])
            out.entities.setdefault(entity, (article[0] if article else name, kind, name))
        else:
            out.unresolved.append(name)
    return out


def _timed_run(m: Model, texts: list[tuple[str, str]]) -> list:
    started = time.monotonic()
    m.finder.mentions([("Warm up in Paris.", "en")])  # the model loads
    m.load = time.monotonic() - started
    started = time.monotonic()
    found = m.finder.mentions(texts)
    m.seconds = time.monotonic() - started
    print(f"  {m.label}: {len(texts)} stories in {m.seconds:.1f}s (loading {m.load:.1f}s)", flush=True)
    return found


def compare(conn: DB, names: Names, finder_of: Callable[[DB], Finder], per_language: int, story_text: Callable,
            resolve: Callable, out_path: str | None = None, gliner: Any = None, gliner_cpu: Any = None) -> int:
    """Compare spaCy's NER (finder_of's, as enrich makes it) with GLiNER's on per_language stories of each
    language, and write the report (out_path, default reports/compare-ner-<date>.html). gliner and gliner_cpu
    are GLiNER finders, made here when not given (tests give fakes)."""
    from entities.gliner_names import GlinerFinder, combined

    rows = sample(conn, per_language)
    if not rows:
        print("No language has enough stories to compare.")
        return 1
    finder = finder_of(conn)
    texts = [(story_text(r), r["language"] or "en") for r in rows]
    languages = list(dict.fromkeys(wiki_of(r["language"]) for r in rows))
    print(f"Comparing NER on {len(rows)} stories, {per_language} in each of {len(languages)} languages."
          " Nothing is written.", flush=True)

    gliner = gliner or GlinerFinder(finder.common)
    models = [Model("spaCy xx_ent_wiki_sm", finder), Model("GLiNER multi", gliner)]
    lemmas = Lemmas()
    founds = []
    for m in models:
        founds.append(_timed_run(m, texts))
        m.stories = [_resolved(names, lemmas, r, f, resolve) for r, f in zip(rows, founds[-1])]
    # Both combined: the names either found (no run of its own: its time is the two's).
    both = Model("Both combined", None, seconds=models[0].seconds + models[1].seconds)
    both.stories = [_resolved(names, lemmas, r, combined(fa, fb), resolve) for r, fa, fb in zip(rows, *founds)]
    models.append(both)
    device = getattr(gliner, "device", None) or "cpu"

    cpu_rate = None
    if device != "cpu":  # GLiNER on the CPU too, on a few stories from every language
        step = max(1, len(texts) // CPU_SAMPLE)
        subset = texts[::step][:CPU_SAMPLE]
        cpu = Model("GLiNER multi, CPU", gliner_cpu or GlinerFinder(finder.common, device="cpu"))
        _timed_run(cpu, subset)
        cpu_rate = len(subset) / cpu.seconds

    report = _report(rows, texts, languages, models, device, cpu_rate)
    _summary(report)
    out_path = out_path or os.path.join(REPORTS_DIR, f"compare-ner-{datetime.date.today():%Y-%m-%d}.html")
    os.makedirs(os.path.dirname(os.path.abspath(out_path)), exist_ok=True)
    with open(out_path, "w") as f:
        f.write(_html(report))
    print(f"\nReport: {out_path}")
    return 0


# --------------------------------------------------------------------------- figures


def _figures(stories: list[Found]) -> dict:
    n = len(stories)
    names = sum(len(s.names) for s in stories)
    resolved = sum(len(s.entities) for s in stories)
    kinds = Counter(kind for s in stories for _label, kind, _name in s.entities.values())
    return {"stories": n, "names": names, "per_story": names / n if n else 0.0,
            "resolved": resolved, "resolved_share": resolved / names if names else 0.0,
            "entities_per_story": resolved / n if n else 0.0,
            "fallback": sum(s.fallback for s in stories) / n if n else 0.0,
            "entities": len({e for s in stories for e in s.entities}), "kinds": {k: kinds[k] for k in KINDS}}


def _agreement(a: list[Found], b: list[Found]) -> dict:
    both = sum(len(x.entities.keys() & y.entities.keys()) for x, y in zip(a, b))
    only_a = sum(len(x.entities.keys() - y.entities.keys()) for x, y in zip(a, b))
    only_b = sum(len(y.entities.keys() - x.entities.keys()) for x, y in zip(a, b))
    return {"both": both, "only_a": only_a, "only_b": only_b}


def _snippet(text: str, at: int | None, name: str, around: int = 70) -> tuple[str, str, str]:
    if at is None:
        return "", name, ""
    start, end = max(0, at - around), min(len(text), at + len(name) + around)
    return (("…" if start else "") + text[start:at], text[at:at + len(name)], text[at + len(name):end] + ("…" if end < len(text) else ""))


def _report(rows: list[Row], texts: list[tuple[str, str]], languages: list[str], models: list[Model],
            device: str, cpu_rate: float | None) -> dict:
    a, b, c = models
    by_language: dict[str, list[int]] = {}
    for i, r in enumerate(rows):
        by_language.setdefault(wiki_of(r["language"]), []).append(i)
    per_language = []
    for wiki in languages:
        idx = by_language[wiki]
        sa, sb = [a.stories[i] for i in idx], [b.stories[i] for i in idx]
        disagree = sorted(idx, key=lambda i: -len(a.stories[i].entities.keys() ^ b.stories[i].entities.keys()))
        examples = []
        for i in disagree[:EXAMPLES]:
            x, y, text = a.stories[i], b.stories[i], texts[i][0]

            def side(mine: Found, other: Found) -> list[dict]:
                return [{"entity": e, "label": label, "kind": kind or "fallback", "name": name,
                         "context": _snippet(text, mine.at.get(name), name)}
                        for e, (label, kind, name) in mine.entities.items() if e not in other.entities]
            examples.append({"id": rows[i]["id"], "title": rows[i]["title"], "both": len(x.entities.keys() & y.entities.keys()),
                             "only_a": side(x, y), "only_b": side(y, x),
                             "unresolved_a": x.unresolved[:UNRESOLVED_SHOWN], "unresolved_b": y.unresolved[:UNRESOLVED_SHOWN]})
        per_language.append({"wiki": wiki, "a": _figures(sa), "b": _figures(sb), "c": _figures([c.stories[i] for i in idx]),
                             "agreement": _agreement(sa, sb), "examples": examples})
    n = len(rows)
    return {"when": datetime.datetime.now().strftime("%Y-%m-%d %H:%M"),
            "machine": f"{socket.gethostname()}, {platform.system()} {platform.machine()}, {os.cpu_count()} CPUs",
            "device": device, "stories": n, "languages": len(languages),
            "labels": (a.label, b.label, c.label),
            "speed": {"a": n / a.seconds if a.seconds else 0.0, "b": n / b.seconds if b.seconds else 0.0, "b_cpu": cpu_rate,
                      "a_load": a.load, "b_load": b.load},
            "a": _figures(a.stories), "b": _figures(b.stories), "c": _figures(c.stories),
            "agreement": _agreement(a.stories, b.stories),
            "per_language": per_language}


def _summary(r: dict) -> None:
    la, lb, lc = r["labels"]
    print(f"\n{'':24}{la:>22}{lb:>22}{lc:>16}")
    for key, title, fmt in (("per_story", "names per story", "{:.1f}"), ("resolved_share", "names resolved", "{:.0%}"),
                            ("entities_per_story", "entities per story", "{:.2f}"),
                            ("entities", "distinct entities", "{:,}"), ("fallback", "stories, fallback only", "{:.0%}")):
        print(f"{title:24}{fmt.format(r['a'][key]):>22}{fmt.format(r['b'][key]):>22}{fmt.format(r['c'][key]):>16}")
    s = r["speed"]
    cpu = f", {s['b_cpu']:.1f}/s on the CPU" if s["b_cpu"] else ""
    print(f"{'stories per second':24}{s['a']:>22.1f}{s['b']:>22.1f}   (GLiNER on {r['device']}{cpu})")
    g = r["agreement"]
    print(f"\nEntities per story, summed: {g['both']:,} found by both, {g['only_a']:,} only by spaCy, {g['only_b']:,} only by GLiNER.")
    print(f"\n{'language':10}{'names/story':>14}{'resolved':>14}{'both':>8}{'only spaCy':>12}{'only GLiNER':>13}"
          f"{'entities/story: spaCy / GLiNER / combined':>44}")
    for p in r["per_language"]:
        a, b, c, g = p["a"], p["b"], p["c"], p["agreement"]
        print(f"{p['wiki']:10}{a['per_story']:>6.1f} /{b['per_story']:>5.1f}{a['resolved_share']:>7.0%} /{b['resolved_share']:>4.0%}"
              f"{g['both']:>8}{g['only_a']:>12}{g['only_b']:>13}"
              f"{a['entities_per_story']:>20.2f} /{b['entities_per_story']:>6.2f} /{c['entities_per_story']:>6.2f}")


# --------------------------------------------------------------------------- the HTML report

_CSS = """
/* Layout: one reading column; the summary, then a table per language's figures, then its examples in two
   columns, spaCy's left and GLiNER's right, each model in its own colour throughout. */
:root {
  --bg: #f6f7f5; --surface: #ffffff; --fg: #1c2321; --muted: #5d6764; --rule: #d9dedb;
  --spacy: #0f6f73; --gliner: #9a4d0b; --both: #5b43a8; --mark: #fde9a8;
  --display: "Newsreader", Georgia, serif; --body: "IBM Plex Sans", system-ui, sans-serif;
  --mono: "IBM Plex Mono", ui-monospace, monospace;
}
@media (prefers-color-scheme: dark) { :root:not([data-theme="light"]) {
  --bg: #131716; --surface: #1b201f; --fg: #e3e8e6; --muted: #9aa5a1; --rule: #2e3634;
  --spacy: #5fc4c8; --gliner: #f0a35e; --both: #b6a6f5; --mark: #5a4a14; color-scheme: dark } }
:root[data-theme="dark"] {
  --bg: #131716; --surface: #1b201f; --fg: #e3e8e6; --muted: #9aa5a1; --rule: #2e3634;
  --spacy: #5fc4c8; --gliner: #f0a35e; --both: #b6a6f5; --mark: #5a4a14; color-scheme: dark }
body { background: var(--bg); color: var(--fg); font: 15px/1.55 var(--body); }
main { max-width: 68rem; margin: 0 auto; padding-inline: 16px; padding-block: 2rem 4rem; display: grid; gap: 2.5rem; }
h1, h2 { font-family: var(--display); font-weight: 600; text-wrap: balance; margin: 0; }
h1 { font-size: 2.1rem; line-height: 1.15; } h2 { font-size: 1.45rem; }
h3 { font-size: .8rem; text-transform: uppercase; letter-spacing: .08em; color: var(--muted); margin: 0; }
p { margin: 0; max-width: 65ch; }
.meta { color: var(--muted); font-size: .85rem; }
.a { color: var(--spacy); } .b { color: var(--gliner); } .c { color: var(--both); }
section { display: grid; gap: 1rem; min-width: 0; }
.scroll { overflow-x: auto; }
table { border-collapse: collapse; font-variant-numeric: tabular-nums; font-size: .9rem; width: 100%; }
th, td { text-align: right; padding: .35rem .6rem; border-bottom: 1px solid var(--rule); white-space: nowrap; }
th:first-child, td:first-child { text-align: left; }
thead th { font-weight: 600; color: var(--muted); font-size: .8rem; }
.lang { border-top: 1px solid var(--rule); padding-top: 1.5rem; }
.story { background: var(--surface); border: 1px solid var(--rule); border-radius: 6px; padding: 1rem; display: grid; gap: .75rem; }
.story h4 { margin: 0; font-size: 1rem; font-weight: 600; }
.cols { display: grid; grid-template-columns: repeat(auto-fit, minmax(18rem, 1fr)); gap: 1rem; }
.cols > div { min-width: 0; display: grid; gap: .5rem; align-content: start; }
ul { list-style: none; margin: 0; padding: 0; display: grid; gap: .5rem; }
li { font-size: .88rem; }
.ent { font-weight: 600; } .kind { font-family: var(--mono); font-size: .75rem; color: var(--muted); }
.ctx { color: var(--muted); } mark { background: var(--mark); color: var(--fg); padding: 0 .1em; border-radius: 2px; }
.none { color: var(--muted); font-style: italic; }
.unres { font-size: .82rem; color: var(--muted); }
a { color: inherit; }
"""


def _e(s: Any) -> str:
    return html.escape(str(s))


def _html(r: dict) -> str:
    la, lb, lc = r["labels"]
    s, g = r["speed"], r["agreement"]
    cpu = f"{s['b_cpu']:.1f}" if s["b_cpu"] else "–"

    def row(title: str, key: str, fmt: str) -> str:
        return (f"<tr><td>{_e(title)}</td><td>{fmt.format(r['a'][key])}</td><td>{fmt.format(r['b'][key])}</td>"
                f"<td>{fmt.format(r['c'][key])}</td></tr>")
    kinds = "".join(f"<tr><td>resolved as {_e(k or 'fallback')}</td><td>{r['a']['kinds'][k]:,}</td><td>{r['b']['kinds'][k]:,}</td>"
                    f"<td>{r['c']['kinds'][k]:,}</td></tr>" for k in KINDS)
    lang_rows = "".join(
        f"<tr><td><a href='#{_e(p['wiki'])}'>{_e(p['wiki'])}</a></td><td>{p['a']['per_story']:.1f}</td><td>{p['b']['per_story']:.1f}</td>"
        f"<td>{p['a']['resolved_share']:.0%}</td><td>{p['b']['resolved_share']:.0%}</td>"
        f"<td>{p['agreement']['both']:,}</td><td>{p['agreement']['only_a']:,}</td><td>{p['agreement']['only_b']:,}</td>"
        f"<td>{p['a']['entities_per_story']:.2f}</td><td>{p['b']['entities_per_story']:.2f}</td><td>{p['c']['entities_per_story']:.2f}</td>"
        f"<td>{p['c']['resolved_share']:.0%}</td></tr>" for p in r["per_language"])

    def entities(items: list[dict]) -> str:
        if not items:
            return "<p class='none'>None.</p>"
        return "<ul>" + "".join(
            f"<li><span class='ent'><a href='https://www.wikidata.org/wiki/{_e(i['entity'])}'>{_e(i['label'])}</a></span>"
            f" <span class='kind'>{_e(i['kind'])} · {_e(i['entity'])}</span><br>"
            f"<span class='ctx'>{_e(i['context'][0])}<mark>{_e(i['context'][1])}</mark>{_e(i['context'][2])}</span></li>"
            for i in items) + "</ul>"

    def unresolved(names: list[str]) -> str:
        return f"<p class='unres'>Not resolved: {_e(', '.join(names))}</p>" if names else ""
    langs = []
    for p in r["per_language"]:
        stories = "".join(
            f"<article class='story'><h4>{_e(x['title'])}</h4><p class='meta'>{x['both']} entities found by both</p>"
            f"<div class='cols'><div><h3 class='a'>Only {_e(la)}</h3>{entities(x['only_a'])}{unresolved(x['unresolved_a'])}</div>"
            f"<div><h3 class='b'>Only {_e(lb)}</h3>{entities(x['only_b'])}{unresolved(x['unresolved_b'])}</div></div></article>"
            for x in p["examples"])
        langs.append(f"<section class='lang' id='{_e(p['wiki'])}'><h2>{_e(p['wiki'])}</h2>"
                     f"<p class='meta'>{p['a']['stories']} stories · names per story {p['a']['per_story']:.1f} / {p['b']['per_story']:.1f}"
                     f" · resolved {p['a']['resolved_share']:.0%} / {p['b']['resolved_share']:.0%} · entities {p['agreement']['both']} both,"
                     f" {p['agreement']['only_a']} only spaCy, {p['agreement']['only_b']} only GLiNER</p>{stories}</section>")
    return f"""<title>spaCy vs GLiNER entities</title>
<link rel="stylesheet" href="https://fonts.googleapis.com/css2?family=IBM+Plex+Mono:wght@400&family=IBM+Plex+Sans:wght@400;600&family=Newsreader:opsz,wght@6..72,600&display=swap">
<style>{_CSS}</style>
<main>
<header style="display:grid;gap:.6rem">
<h1>Entities: <span class="a">{_e(la)}</span> and <span class="b">{_e(lb)}</span></h1>
<p>{r['stories']:,} stories, {r['stories'] // max(1, r['languages'])} in each of {r['languages']} languages, from pnit's fetch database.
Each name either model found is looked up as enrich looks it up (the names tables, then the lemmatizers); a name that
resolves to a Wikidata item counts as resolved. Nothing was written.</p>
<p class="meta">{_e(r['when'])} · {_e(r['machine'])} · GLiNER on {_e(r['device'])}</p>
</header>
<section><h2>Summary</h2><div class="scroll"><table>
<thead><tr><th></th><th class="a">{_e(la)}</th><th class="b">{_e(lb)}</th><th class="c">{_e(lc)}</th></tr></thead><tbody>
{row('names per story', 'per_story', '{:.1f}')}{row('names resolved', 'resolved_share', '{:.0%}')}
{row('entities per story (resolved)', 'entities_per_story', '{:.2f}')}{row('distinct entities', 'entities', '{:,}')}{row('stories where only the fallback found names', 'fallback', '{:.0%}')}
{kinds}
<tr><td>stories per second</td><td>{s['a']:.1f}</td><td>{s['b']:.1f} ({_e(r['device'])}); {cpu} on the CPU</td><td>both run</td></tr>
<tr><td>model loading, seconds</td><td>{s['a_load']:.1f}</td><td>{s['b_load']:.1f}</td><td></td></tr>
</tbody></table></div>
<p>Entities, counted per story: <strong>{g['both']:,}</strong> found by both, <strong class="a">{g['only_a']:,}</strong> only by spaCy,
<strong class="b">{g['only_b']:,}</strong> only by GLiNER.</p></section>
<section><h2>By language</h2><div class="scroll"><table>
<thead><tr><th>language</th><th class="a">names/story</th><th class="b">names/story</th><th class="a">resolved</th><th class="b">resolved</th>
<th>both</th><th class="a">only spaCy</th><th class="b">only GLiNER</th>
<th class="a">entities/story</th><th class="b">entities/story</th><th class="c">entities/story</th><th class="c">resolved</th></tr></thead>
<tbody>{lang_rows}</tbody></table></div></section>
<section><h2>Where they differ</h2><p>For each language, the {EXAMPLES} stories the models disagree on most: the entities only one found, in
their sentence, and names neither the names tables nor the lemmatizers resolved.</p></section>
{''.join(langs)}
</main>
"""

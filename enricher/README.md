# Enricher

`./pnit enrich` finds the entities (people, places, organisations, other names) in pnit stories and
links each to a Wikidata item and its Wikipedia article. It is a program of its own, apart from the
web app, so it can run on another machine: the two share only a database (the fetch database,
`PNIT_FETCH_DATABASE_URL`, else the app's, `PNIT_APP_DATABASE_URL`, else `pnit.db`). It needs spaCy, so it has its own project (`pyproject.toml`, `uv.lock`) and image
(`Dockerfile`); it uses `pnit.py` from the repo for the database and the shared enrichment code, and
`../entities` (the `pnit-entities` library, which brings spaCy and its models) for finding names and
looking them up, which the translator uses too.

Two jobs:

- **Build the names tables** (`./pnit enrich --build-names`), from Wikipedia's dumps. Once, then
  to refresh.
- **Enrich stories** (`./pnit enrich`), looking names up in those tables: local, no network per name.

## Layout

```
enricher/
  enricher/
    __main__.py  CLI and the enrich run
    build.py     building the names tables from the dumps
    report.py    --names-report
  tests/
  dumps/         downloaded dumps (--dumps-dir, PNIT_DUMPS_DIR), with staging/ for builds in progress
  names/         the names tables: one SQLite file per language, <wiki>.db (--names-dir, PNIT_NAMES_DIR)
```

Finding names in text (spaCy NER, else capitalised runs), the names tables' format and lookups,
lemmas, and enriching one translation are in `../entities/entities/` (`names.py`, `resolve.py`,
`lemmas.py`, `translations.py`). `dumps/` and `names/` are not in git. Tests: `uv run python -m unittest discover -s tests`.

## The names tables

One SQLite file per language, never the app's database:

| Table | Holds |
|---|---|
| `names (name, entity, title)` | every article title and redirect, normalised (underscores as spaces, case folded), with the Wikidata item of the article and the article's title. Keyed by name; indexed by entity. |
| `build` | one row: names, distinct entities, when it was built, the SHA-256 of the dumps it came from, how long it took |
| `stage_times` | how long each stage took: download, parse, fill, sort, merge |

## Building the names tables

```
./pnit enrich --build-names [--languages en,es] [--rebuild] [--downloads 6] [--jobs N] [--delete-dumps]
```

By default it builds English plus every language the stories are in. A language whose downloaded
dumps have the same content (SHA-256) as the ones its file was built from is skipped, unless
`--rebuild`.

### Stages, per language

Each language goes through five stages. Different languages, and the three dumps of one
language, run at the same time.

| Stage | Runs in | Does |
|---|---|---|
| **download** | threads, `--downloads` at a time (default 6) | Fetches `page_props`, `page` and `redirect` (`.sql.gz`) into `dumps/`, named by the dump's date. Lookups (a HEAD request and the dump's feed, for its run, from Wikimedia) run 2 at a time. Downloads come from mirrors first (`SOURCES`: accum.se, your.org, pdapps.org, each with a limit on connections), Wikimedia last; a mirror's copy must have Wikimedia's size and date, and every download Wikimedia's SHA-1, or the next source is tried. |
| **parse** | worker processes, `--jobs` at a time (default: the CPUs) | Reads one dump with a regex per table, taking only the columns needed, into a staging file. `page_props`: page → Wikidata item, and which pages are disambiguation pages. `page`: article titles and which are redirects; ends by indexing the titles. `redirect`: each redirect's target. |
| **fill** | a worker process | Joins the three staging files into candidate names, appended unsorted to `<wiki>-fill.db`, 200,000 page ids at a time. |
| **sort** | the same worker | One sorted pass keeps, of each name, the best candidate, into the language's new file; then its entity index. |
| **merge** | the main process | Hashes the dumps, stamps the new file's `build` and `stage_times`, and moves it into `names/` in place of the old one. |

### Core algorithm

`D` = dump size, `P` = a language's article pages plus redirects, `N` = its names (≈ `P`).

```
for each language, in parallel:
    download its three dumps                                 O(D), network
    parse each, in parallel:                                 O(D), CPU
        page_props → items(page → QID), disambiguation(page)
        page       → pages(id, title, redirect)  then index pages by title   O(P log P)
        redirect   → redirects(page → target title)
    fill, a range of page ids at a time:                     O(P), sequential appends
        candidates += (0, page, normalize(title), QID, title)         for each article, not a disambiguation page
        candidates += (1, page, normalize(title), QID of target, target title)
                                                             for each redirect to an article
                                                             (the target looked up by title: O(log P))
    sort:                                                    O(N log N), one sorted pass
        names = of each name, the candidate first by (articles before redirects, lower page id)
        index names by entity                                O(N log N), one sorted pass
    merge: rename the file into place                        O(1)
```

An article's own title thus wins over a redirect spelled the same. Every step writes either
sequentially or in one sorted pass, never in random order into a large index. That's what keeps
English (about 17M names) within minutes.

### Restarts

Ctrl-C (or `kill`) stops a build cleanly. Workers stop at their next safe point: a parse within
a MB, a fill between ranges. Anything still busy after 30 s is stopped, and its journal undoes
it. The next run reuses all finished work:

| Interrupted during | What survives | Next run |
|---|---|---|
| download | the partial file (`.part`) | resumes it from where it stopped (an HTTP range request). The file is named by the dump's date, so a newer dump starts afresh. |
| parse | the dump; other finished parses (each marked `.done`, naming the dump file it came from) | parses that dump again; reuses finished parses of the same dump files |
| fill | the candidates collected so far, with the last range done (`fill_progress`, committed with each range) | goes on after the last range. A range cut off part-way is rolled back by the fill file's journal. A fill of other dumps starts afresh. |
| sort | the candidates | sorts again (one pass) |
| merge | the finished file (marked `.done`) | merges it. The old file stays in place until the new one is moved in. |
| anything, by `kill -9` or a crash | as above, except work in progress | redoes that work; a fill resumes from its last committed range |

Other things carried across runs:
- Downloaded dumps are kept, unless `--delete-dumps`, so rebuilds don't download again.
- Each dump's SHA-256 is worked out once and kept beside it (`.sha256`).
- `--import-names-db PATH` is a one-off: it splits a `names.db` from before per-language files
  into `names/`.

### Watching a build

```
./pnit enrich --names-report [-v] [--sort COLUMN]
watch -c -n 10 'FORCE_COLOR=1 ./pnit enrich --names-report'
```

It only reads, so it can run during a build. Per language it shows:
- MB of dumps downloaded and in progress;
- names and entities;
- how long the last build took (`-v`: each stage);
- the five stages as boxes (green done, blue current, gray to come);
- the status: downloading k of 3, parsing %, indexing, filling %, sorting, merging, built (up to
  date, or newer dumps downloaded).

The build leaves small files in `dumps/staging/` for it to read: `.progress`, `.indexing`,
`.sorting`, `.merging` and `.done`.

## Enriching stories

```
./pnit enrich [-n 100000] [--poll 5] [--idle 5]      ./pnit enrich --ranking
```

```
S = stories this run, T = tokens per story, M = names per story, N = names in a language's table

loop until done:
    take up to 200 stories below ENRICH_VERSION, highest priority first, and claim them   O(U log U), U = backlog
    if none: wait --poll seconds (a fetch may add some) and look again
    for each story:
        names = spaCy xx_ent_wiki_sm on title + whole body; capitalised runs if it finds none   O(T)
        for each name:                                                              M per story
            entity = names table of the story's language [normalize(name)]          O(log N), local
        store the story's entities (and kinds), stamp enriched at ENRICH_VERSION, release claims
    link entities without a Wikipedia link to their article: English, else a language
    they were found in                                                              O(log N) each
```

- **Version:** `ENRICH_VERSION` in `pnit.py` is written to `pnit_enriched.version`. Bump it when
  enrich must redo stories (e.g. a new field on entities); they re-enter the queue and update in
  place. The run prints `version=…` at the start.
- **Done:** after `-n` stories, or after `--idle` seconds with nothing to do. It doesn't
  wait for fetches, which can run on any machine: it takes stories as they are stored, and a
  slow fetch's later stories go to the next run.
- **Priority:** new stories from the sources most users follow come first (`--ranking` lists
  them).
- **Restarts:** stories are claimed in `pnit_enrich_claims`, so several runs, on one machine or
  many, can share a database. A run's claims are released when it stops, and lapse after 30
  minutes if it dies. A story is marked enriched only with its entities, in one commit, so an
  interrupted run leaves its unfinished stories for the next one.

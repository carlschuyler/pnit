## CLI (Phase 1)

Zero dependencies (Postgres support is an optional extra). Requires Python 3.9+ and [uv](https://docs.astral.sh/uv/).
The `./pnit` launcher wraps `uv run` with the Postgres driver (uv builds the venv on first use).
Without uv it runs `pnit.py` with this repo's `.venv` if there is one, else `python3` (3.9+):
pnit needs only the standard library, but Postgres needs psycopg in that Python. On a machine
without uv (e.g. a NAS): `python3 -m venv .venv && .venv/bin/pip install 'psycopg[binary]>=3.1'`.
Symlink the launcher onto your PATH to run it from anywhere.

```
./pnit fetch     # read every feed + enabled API connectors into the story list
./pnit list      # show stored stories, newest first
./pnit feeds     # show configured feeds and API connectors
./pnit enrich    # find entities in stories, linked to Wikidata: the enricher (see Entities below)
./pnit clusters  # print clusters of the newest stories (--entities: through entities)
./pnit disable   # disable feeds: fetch and the source lists skip them (--enable undoes it)
./pnit entities  # list entities found, most-mentioned first (-s to search, --names for spellings)
```

`./pnit.py` still runs directly with plain Python, no uv needed. `enrich` is the exception: it is
the enricher, a project of its own in `enricher/` (see Entities below).

### Web UI

```
./run-dev.sh               # http://127.0.0.1:8000/, for development
./run-dev.sh --port 9000
```

`run-dev.sh` writes `ui/src/api.ts`, keeps the pages' scripts compiled (below), and serves with
`--reload`: the server restarts when `pnit.py` changes. Pages, scripts and styles are read on
every request, so they need no restart. Either way, open pages reload themselves: they poll
`/api/dev/reload`, which only exists in reload mode. It needs uv and Node.js/npm.

#### Pages' scripts: TypeScript

Each page's script is TypeScript in `ui/src/` (`common.ts` is shared; `index.ts` is Stories, and
so on). `tsc` type-checks it; esbuild bundles each page with what it imports into one file in
`ui/dist/`, which the page loads as an ES module. `ui/dist/` isn't committed. It needs Node.js
and npm (TypeScript and esbuild, in package.json):

```
npm install        # once
npm run build      # production: type-check, then bundle minified as <page>-<hash>.js into build/ui-dist/, with meta.json
npm run watch      # development: bundle unminified as <page>.js, again on every change
```

The production build goes to `build/ui-dist/`, apart from `ui/dist/`, so building for a deploy
while `run-dev.sh` runs doesn't touch the scripts it serves; the Dockerfile copies it into the
image's `ui/dist/`.

`run-dev.sh` runs `npm run watch` and `tsc --watch` alongside the server, so an edit shows after
a moment and type errors show in its terminal.

In production the server points each page at its content-hashed script (from `meta.json`), which
browsers keep for a year without asking again: a new build means new names. Pages, styles and
everything else are kept but checked each time (ETag, 304 when unchanged). Text responses of
1 KB or more are gzipped for browsers that accept it.

The types of the JSON API come from Python: `pnit.py`'s "API shapes" section declares a
TypedDict per response and `API_ENDPOINTS` maps each endpoint to one. `run-dev.sh` writes
them to `ui/src/api.ts` when it starts (committed; don't edit it). After changing a response:

1. Change its TypedDict, then restart `run-dev.sh`. A test fails until `api.ts` matches.
2. `npm run build`: the compiler points at every script that still uses the old shape.

With `PNIT_CHECK_API=1` (on in the tests and under `run-dev.sh`), every response is checked
against its shape, so a TypedDict that doesn't match what the code sends fails too.

Two tabs, both reading `pnit.db` live (run `fetch` in another shell and reload):

- **Stories**: tiles with image, title, source, date and summary; sort by date.
- **Clusters**: a force-directed graph of related stories. Stories are linked to
  their most similar neighbours (TF-IDF over title + summary) and grouped into
  clusters, each named by its top terms. Click a story for its closest matches,
  click a cluster to focus it. Drag to pan; scroll or use the +/− buttons to zoom.
- **Data stats** (on the Admin page, admins only): how much is stored and over what dates, to decide what to prune: story
  date range, stories and text size per month published, rows and approximate size per table,
  and the database's size on disk.

The source picker is multi-select and shared by both tabs; none selected means all.

#### The search and moods

What a page shows is its **search**, set in its filter box: every part of it must hold.

- **Clause**: one kind and its values, any of which lets a story in: `source Le Monde | RFI`,
  `language en | es`, `label tech`, `text` (words, and `label:X` among them), or `mood A | B` (any
  of those moods); `not` turns it around. `parse_clause` / `format_clause`; SQL by `clause_sql`, a
  search's by `search_sql`.
- **Search**: the search box's terms (`ui/src/searchquery.ts`), all of which must hold: clauses,
  typed `mood:Tech`, `source:"Le Monde"|RFI`, `lang:fr`, `label:tech`, `text:a|b`, `-` for not;
  free text (words, phrases and `#label`s: one text clause, any of them); and entities
  (`entity:<id>:<label>`, sent as `entity=` repeated: any of them). The API takes it as `mood=`
  (empty: not the default), a `clause=` per clause and `q=` for the free text (`addSearch`). An
  entity matches by its Wikidata id exactly, in enrich's links (`pnit_story_entities`, indexed by
  entity, migration 023): a story enrich hasn't processed yet has no entities.
- **Mood**: a saved search: its clauses, AND'd. The box's free text is search, not mood: it
  doesn't change which mood the search is, and isn't saved with one; required text ("And…", a
  `text:` clause) is. The filter panel shows the Mood line (the saved mood the clauses are,
  `matching_mood` in DNF, else "Normal, changed" or none) and a row per clause: the mood's clauses
  as sections, then the others. Changing one of the mood's sections puts its clauses in the box in
  its place. A clause equal to a one-clause mood's (My Sources) is saved pointing at it
  (`point_at_moods`), and an update of that mood asks which moods using it follow (`used_by`, `keep`).
- **Search Language** (optional feature `search-language`, off by default): typed terms become
  pills (coloured by kind) as you type, with completions after `label:`, `lang:`, `source:`,
  `mood:` (`ui/src/searchbox.ts`). Off, the box shows only words, `#label`s and the entity pill;
  the clauses are kept apart and shown and edited in the panel.
- **Normal**: every user's first mood and default: `mood My Languages` ∧ `mood My Sources`
  (sign-up: English and the starter sources, those labelled `starter`, `give_starter_mood`).
  A starter source added to `feeds.txt` later is added to every user's My Sources once, on their
  next page load, with a notice until they dismiss it (`give_new_starters`, `pnit_starters_given`);
  one they take out stays out. Migration 022 renamed the label from `default`.
- URL: `?q=` the terms as typed (absent: the default mood; `mood=` alone: every story), the
  entity as `?entity=`. Older `?mood=`, `?clause=`, `?source=`, `?language=`, `?label=` links are
  read once into terms. Entities has no box: its search is the URL's.
- Public moods are in `pnit_public_moods` (seeded from `rules.txt` by migration 039), edited on
  Admin > Public moods; a user's own in `pnit_rules`, `pnit_rule_literals` (one row per
  value, rows of a clause OR'd), `pnit_rule_features`, edited in Preferences > Moods.
- **Labels** are per story (`pnit_story_labels`): its source's (`pnit_source_labels`, on each of its
  stories as origin `feed`), and any a classifier gives it. A source's labels are its feed's
  (`CONNECTOR_LABELS`; none for a feed) the first time it's fetched (`record_labels`); after that
  the database's (`pnit_labelled_sources`, migration 042), which admins change on the
  Sources page. Each user may add labels to a source or take them away, for themselves
  (`pnit_user_source_labels`, also on the Sources page); a label search is the viewer's (`label_sql`).
- Stories come newest first; relevance ranking for text is planned.

Personal feeds, API sources and likes stay per user.

#### Accounts

Every page needs a signed-in user. All users see the same stories.

Add users (or reset a password, which also signs that user out everywhere) from
the command line; it prompts for the password:

```
./pnit adduser me@example.com
```

Against a hosted Postgres, point `PNIT_APP_DATABASE_URL` at it:

```
PNIT_APP_DATABASE_URL=postgresql://... uv run --extra postgres pnit adduser me@example.com
```

A user name can be an email address or any other name. `./adduser.sh` prompts
for user names and passwords in a loop, against the app's database:
Postgres when `PNIT_APP_DATABASE_URL` is set, otherwise the local SQLite file.

`pnit sync FROM TO` copies one pnit database into another; each side is a SQLite file or a
`postgresql://` URL. It is a full sync of the stories, their enrichment (entities, the names they were found under,
Wikipedia links, which stories are enriched), the classifier's story labels, translations,
per-source metadata (languages, websites) and disabled feeds. Each database's own aren't copied:
users and their data (moods, likes, personal feeds…), source labels and public moods (changed on
each site), sign-ins, sign-up links, and fetch history and state (`COPY_SKIPPED` in
`commands/sync.py` says why for each). The source is only read (a SQLite file is opened read-only; a Postgres source
isn't migrated).

It copies what changed since the last copy from that source (`pnit_sync_marks` in the target, less 5 minutes'
overlap): the stories fetched, enriched, labelled (`pnit_enriched.classified_at`, migration 045) or translated since,
and for them their enrichment record, labels, translations and the entities they name. Those stories' entities and
mentions are made the source's (the ones no longer found deleted, the new added), so a story enriched again doesn't
keep its old ones; only the source's enricher writes those, so nothing of the target's own goes. Translations, their
mentions and labels are only added to (the target's translator writes those too). A row already the same isn't
rewritten. Seconds, where comparing every row takes minutes. The first copy from a source copies everything.
`--full` compares every row of every table instead, adding the rows the target lacks (the pipeline does it once a
day, to catch what timestamps miss); `--since EPOCH` copies the stories changed since then (`--since 0`: every
story, which also makes every story's entities and mentions the source's). A full copy changes or deletes nothing
there, except an empty entity type, which is filled when the source has one (person, place, organisation,
miscellaneous). A type already set is kept, and names are not replaced. Safe to rerun. Entities synced before types were stored pick them up on the next sync,
without re-running enrich. A type empty on the source stays empty: the name cache and mention rows
do not store one. `./copy-local-to-prod.sh [FROM]`
syncs into production (`PNIT_APP_DATABASE_URL`): FROM, else `PNIT_FETCH_DATABASE_URL`, else `pnit.db`. A copy by hand vacuums `pnit_documents` after
it when a story was added or changed.

`pnit pipeline` (`enricher/enricher/pipeline.py`) does it all for good, a thread each: fetch every feed and
connector once an hour, spread over it (`pnitlib/roundrobin.py`), into the fetch database (`PNIT_FETCH_DATABASE_URL`); enrich them
as they're stored (their ids passed in memory, then whatever else the enrich queue has), the models loaded once;
copy to production, the app's database (`PNIT_APP_DATABASE_URL`), every 5 minutes, and once a day (`PNIT_PIPELINE_FULL_HOUR`, default
`05`) every row, then the vacuum. It runs in the enricher's environment, as `pnit enrich` does.

Off loopback, `serve` refuses to start without `PNIT_BASE_URL`, the public URL.
An `https://` base URL marks the session cookie `Secure`. Serve over HTTPS (a
reverse proxy, or the host's TLS): passwords and session cookies cross the wire.

**Self-registration (off unless SMTP is configured).** With `SMTP_HOST` set,
`/register` takes an email address and emails a link to choose a password;
registering an existing address resets it. Without it, `/register` and `/verify`
return 404.

```
export SMTP_HOST=smtp.example.com SMTP_USER=... SMTP_PASSWORD=... SMTP_FROM=pnit@example.com
```

SMTP uses STARTTLS (port 587 by default, `SMTP_PORT` to change).

`list` options:

```
./pnit list -n 50            # show up to 50 stories
./pnit list --source BBC     # filter by source (substring match)
```

### Feeds

Edit `feeds.txt` — one feed URL (RSS or Atom) per line. Lines starting with `#`
are ignored. It ships seeded with examples from VISION.md.

An optional source name after the URL overrides the feed's own title, e.g.
`https://www.newyorker.com/feed/everything  New Yorker`. After it come any of these options:

- `lang=<code>` overrides the language the feed declares (`lang=es`).
- `country=<code>` names the country the feed covers (ISO 3166, `country=IN`); Preferences groups
  sources by it. International and topical feeds leave it out.
- Labels aren't set here but in the database, on the Sources page (see Labels, above); `label=<label>`
  is still read, as a new feed's first labels. `starter` marks the starter sources (see Normal, above).

```
https://www.democracynow.org/democracynow.rss  Democracy Now!  lang=en
```

### Personal feeds

Users add feeds of their own in Preferences > Personal Sources (`pnit_user_feeds`). Fetch reads them
with the others; their stories carry the user in `pnit_documents.owner` and an id prefixed with
the user name, and are shown only to that user (fetch progress calls them "Personal feed").
`pnit enrich` reads them like any story, so entities found in them appear on the shared
Entities page. The CLI's `pnit` story listing shows every story.

### API connectors (Guardian, NYT, Reuters, AP News, Wired, Times of India)

Some sources are keyed JSON APIs rather than RSS. They are enabled by setting an
environment variable with your free API key; connectors with no key are skipped.
The Guardian and both New York Times connectors are everyone's sources (`PUBLIC_CONNECTORS`):
fetched with the RSS feeds, stories shown to every user. Migration 018 made the stories
already fetched from them public. The others are personal, like a personal feed: each runs
only when it is in a user's Personal Sources (`pnit_user_connectors`, one user per connector),
and its stories are shown only to that user. Migration 006 put them all in
`API_SOURCES_OWNER`'s (the owner of the keys); there is no UI to add them.
Keep them in this repo's
`.envrc` (git-ignored; direnv loads it, or `source .envrc`). Start from the template:
`cp envrc-template .envrc`.

```
export GUARDIAN_API_KEY=...   # get one at https://open-platform.theguardian.com/access/
export NYT_API_KEY=...        # get one at https://developer.nytimes.com/get-started
export APIFY_API_TOKEN=...    # https://console.apify.com/settings/integrations
./pnit fetch
```

- Guardian: newest articles from the Content API (`content.guardianapis.com`).
- NYT (top stories): current front-page stories from the Top Stories API.
- NYT (search): newest results from the Article Search API. Set an optional
  `NYT_SEARCH_QUERY` to filter by topic; without it you get newest articles.
  Both NYT connectors share `NYT_API_KEY`, and overlapping articles are
  deduplicated by URL.

```
export NYT_SEARCH_QUERY="artificial intelligence"   # optional topic filter
```

- Reuters, AP News, Wired and The Times of India: these run the third-party Apify actor
  `timgreen/fast-news-scraper`, which scrapes the sites' search (Reuters and AP have no public
  feed or free API). Each fetch runs it once per site for the newest 50 articles: on Reuters, AP
  and indiatimes.com those matching `APIFY_NEWS_QUERY` (default `news`; those sites need a search
  term), on Wired all of them. Apify bills each run by usage.

Run `./pnit feeds` to see which connectors are enabled.

### Storage

Stories are normalized into a common Document model and stored in `pnit.db`
(SQLite, created on first use). Re-fetching deduplicates on each entry's
stable id, so running `fetch` repeatedly only adds new stories. Accounts and
sessions live in the same database.

Set `PNIT_APP_DATABASE_URL` to use Postgres instead; `PNIT_FETCH_DATABASE_URL`, when set, is where
`fetch` and `enrich` write (else the app's database). Every table is prefixed `pnit_`, so the
database can be shared with other apps. That needs the optional `postgres`
extra (psycopg); the SQL is shared, so both backends behave the same.

```
export PNIT_APP_DATABASE_URL=postgresql://user:pass@host:5432/pnit
uv run --extra postgres pnit fetch      # or: pip install '.[postgres]'
```

Tests run on SQLite.

### Deploying

`./deploy/image.sh` builds the pages' scripts (`npm ci && npm run build`, so it needs Node.js and
npm), then the image, which only copies them in; pushes it, then creates and pushes a
`release-v<version>` git tag, and last pushes the branch. It refuses to run with uncommitted changes unless
given `-f`, and if origin has commits not pulled here. The production host doesn't pick up a new `:latest` by itself: afterwards, on the
web service, use Manual Deploy > Deploy latest reference. Once it's live, `./deploy/warm-up.sh`
loads the sign-in page, then the main page and its API calls, once, so the first visitor doesn't get a cold
start. It needs `WARM_URL` (the public URL), `WARM_USER` and `WARM_PASS`: it signs in as that user and signs
out at the end.

| Variable | Default | Description |
|----------|---------|-------------|
| `PNIT_REGISTRY` | (required) | Image repository to tag and push, e.g. `your-dockerhub-user/pnit`. |
| `PNIT_VERSION` | deploy time and commit, `YYYY-MM-DD_hh.mm.ss_<short sha>` (UTC) | Version shown on the About page; also the image tag (`latest` is pushed too) and the git tag `release-v<version>`. |
| `PNIT_ARCHITECTURE` | `linux/amd64` | Build platform (the production host runs only amd64). |

The image runs `serve` on `$PORT` (default 8000) and includes the Postgres extra;
give it `PNIT_APP_DATABASE_URL` and `PNIT_BASE_URL` (plus the `SMTP_*` variables to turn on self-registration), and any
API keys. The web app doesn't fetch. The Fetch button (Admin > Fetch, admins only) asks for a fetch, of the
feeds chosen or every one: a row in `pnit_fetch_requests`. The pipeline's fetch takes the waiting requests (all
of them, as one) every 10 s and fetches those feeds then, ahead of its round, skipping any fetched in the last
minute (`pnit_feed_status.fetched_at`). It reads production's users' personal feeds and sources, and holds the
fetch lock in both databases while it runs (as `pipeline`, refreshed every 10 s; the site says it fetches every
feed once an hour) and writes this hour's round's progress in production. A `pnit fetch --production URL` (by hand,
with the pipeline stopped) fetches everything once and takes the waiting requests too. Fetches never overlap: a
lock in the database (`pnit_fetch_lock`) holds off a second one. `pnit_fetches` records each fetch by hand, each
round's end (in the fetch database), and each copy that brought new stories to production (the site's "last fetch").

## Entities and entity clustering

`pnit enrich` is the enricher: a program of its own in `enricher/`, apart from the web app, so
it can run on another machine. The two share only the database. It needs spaCy, so it is a
separate project with its own dependencies (`enricher/pyproject.toml`) and image
(`enricher/Dockerfile`); the launcher runs it with `uv run --project enricher`, else
`enricher/.venv` (`python3 -m venv enricher/.venv && enricher/.venv/bin/pip install -e 'enricher[postgres]'`).
Its tests: `cd enricher && uv run python -m unittest discover -s tests`.

For each story (title and whole body), spaCy's multilingual NER model (`xx_ent_wiki_sm`) finds
the names; where it finds none, runs of capitalised words do. Each name is looked up in the
**names table**: every Wikipedia article title and redirect, per language, with the Wikidata item
of the article. Disambiguation pages are left out. The lookup is local, with no network, so a
story costs the same however many new names it has. The entity's Wikipedia article (English,
else a language it was found in) goes into `pnit_entity_links` at the same time. Each run also
links entities found before that have no link yet.

The names table is a SQLite file per language (`enricher/names/<wiki>.db`; `--names-dir`,
`PNIT_NAMES_DIR`), never the app's database. Each file also records how it was built: its names,
entities, dumps' hash and stage times. It is large (English alone has millions of names) and is
rebuilt from the dumps.
`pnit enrich --build-names` builds it from Wikipedia's dumps on dumps.wikimedia.org. By default
that's English and the stories' languages; `--languages en,es` picks the wikis. It works in
parallel stages:
- **Download:** `--downloads` dumps at a time (default 6), into `enricher/dumps/`, from mirrors
  first (accum.se, your.org, pdapps.org; each with its own limit on connections), Wikimedia last.
  Wikimedia says which dump is latest; a mirror's copy is used only when its size and date match, and
  a download must have the SHA-1 Wikimedia lists, else the next source is tried (`SOURCES` in
  `enricher/enricher/build.py`).
  (`--dumps-dir`, `PNIT_DUMPS_DIR`). A partial download resumes, and a dump already downloaded
  is reused. `--delete-dumps` removes a language's dumps once it is built. A language whose
  downloaded dumps have the same contents (SHA-256) as when its names were built is skipped;
  `--rebuild` builds it anyway.
- **Parse:** each dump in a process of its own, `--jobs` at a time (default: the CPUs).
- **Fill:** each language in a process of its own. Its names are collected unsorted, 200,000 page
  ids at a time, so an interrupted fill resumes. Then they are sorted once, and the entity
  index is made at the end.
- **Merge:** the finished file is stamped with how it was built and moved into place whole.
  Readers see the old file until the new one replaces it.

Ctrl-C stops a build cleanly, and work already finished is kept for the next run: downloads,
parses, and a fill up to its last range. `--import-names-db PATH` is a one-off that splits a
`names.db` from before per-language files into `--names-dir`.

Progress: a dot per 10 MB downloaded or parsed, MB done/total every 500 MB, and a line as each
language is parsed and built. Run it again to refresh.

`pnit enrich --names-report`, any time (also during a build), lists each language: MB of dumps
downloaded and in progress, names, entities, how long its last build took, and its status
(not started, downloading, parsing %, indexing, filling %, sorting, merging, built: up to date
or newer dumps downloaded). `-v` adds each stage's time, `--sort COLUMN` orders it (default:
status, least complete first), and `watch -c 'FORCE_COLOR=1 ./pnit enrich --names-report'`
keeps it up to date in colour.

A run takes stories not yet at `ENRICH_VERSION` newest first (`pnit enrich --ranking` prints the
sources in that order and exits). It re-reads its queue every 200 stories, so stories a fetch
stores meanwhile go first: it takes stories as they are stored, by any fetch on any machine. With
nothing to do, it looks again every `--poll` seconds (default 5). `pnit enrich --redo N` puts the N
stories enriched most recently back in the queue (their version one below `ENRICH_VERSION`) and exits:
work for the next run, e.g. to time the pipeline under load.

GLiNER reads at most 384 of its words (its `max_len`) and drops the rest of a text. Its words aren't spaced ones:
punctuation is a word of its own, and so is each combining mark of the Indic scripts, so a Hindi or Tamil word is 4-5
of them. So enrich gives it a text in windows counted in its words (`windows` in `entities/entities/gliner_names.py`,
with the model's own splitter where it has one), cut at a sentence's end. Before, windows were 1,200 characters,
which in those scripts ran to 800-900 of its words. `pnit enrich --redo-truncated` puts the stories GLiNER read
only part of then back in the queue, and exits.

`ENRICH_VERSION` (in `pnit.py`) is stamped on each story in `pnit_enriched.version`. Bump it when
enrich must redo stories already processed — for example after adding entity kinds — so they
re-enter the queue; entity rows are updated in place (empty kinds filled) rather than wiped.
`./clear-enrichment.sh` still deletes all enrichment when a full wipe is needed.

It is done after `--limit` stories (default 100,000), or when it has had nothing to do for `--idle`
seconds (default 5). It doesn't wait for fetches, so a slow one may still be storing stories
then; the next run takes them. Several
runs can share a database, from one machine or many: each claims its next stories in
`pnit_enrich_claims` (a claim lapses after 30 minutes if its run dies), so they don't overlap.
Ctrl-C or `kill` releases its claims.

`./clear-enrichment.sh` (local; `--prod` for production, or a SQLite file / `postgresql://` URL)
deletes all enrichment after showing what's there and asking, so the next enrich redoes every
story. A one-off for enrichment from before the enricher, or when a wipe is easier than a version
bump. Clear both databases before the next sync, since `pnit sync` doesn't delete enrichment the source no longer has
(it makes a changed story's entities and mentions the source's, but not a story the source has no enrichment for).

- **Entities page** (the Entities tab) lists entities, most-mentioned first. A name opens
  Stories searching for it (`/?q=…`), and its Wikipedia article, if any, opens in a new tab.
- **Search** also matches a story through its entities: their English label or any name they
  were found under, in any language (searching "putin" finds stories that say "Путин").
- **Clustering** links stories through shared entities across languages, while words link
  only within a language, and words in more than 20% of a language's stories are dropped as
  stopwords. `pnit clusters --entities` prints the same from the command line. See CLUSTERING.md.

Optional features (`FEATURES`: the Clusters and Entities tabs, Search Language, …)
are on or off per user, in Preferences > Optional Features.

## Smoke test

`smoke-test.py` signs in to a running server in a headless browser and checks each tab, the search
and Entities (`SMOKE_URL`, `SMOKE_USER`, `SMOKE_PASS`). `./smoke-local.sh` runs it on the working
tree: the app's image on a scratch copy of `pnit.db` with a throwaway admin, and the browser in
Playwright's image, on an internal Docker network (no internet). Its arguments go to `smoke-test.py`.

## Performance test

`perf-test.py` (same sign-in settings as the smoke test) times a running server now and then, not on every change:
Stories loaded cold and cached (time to the tiles, largest paint, whether the browser's cache drew them), and each
startup request alone and all at once, with the server's own time from its `Server-Timing` header. It prints a
table, appends one JSON line per run to `~/.local/state/snooooze/perf.jsonl` (`--out`), and fails (exit 1) when a
budget is exceeded (`--budget-*`; see `--help`). It measures from wherever it runs, so the network to the server
counts. To run it daily, e.g. a crontab line with the settings in the environment:

    0 7 * * * cd /path/to/pnit && uv run perf-test.py >> ~/.local/state/snooooze/perf.log 2>&1

## Schema changes (migrations)

New tables go in `SCHEMA` in `pnit.py` (`CREATE TABLE IF NOT EXISTS`). Changes to existing tables
go in `MIGRATIONS`: an append-only list of `(id, sql)` in portable SQL, additive only (new columns
with defaults). On every connect, migrations not yet recorded in `pnit_migrations` run once each,
in a transaction with their id, so several processes starting together apply each only once.
Production migrates itself when new code first connects (a deploy, or a local
`copy-local-to-prod.sh`). Never edit or reorder a migration that has shipped; add a new one.

## Disabled feeds

`pnit disable URL...` (or an API connector's name) disables feeds: fetch skips them and they
drop out of the source lists. `--enable` undoes it; `pnit feeds` marks them `DISABLED`. The flag is
`pnit_feed_status.disabled`, and `sync` disables in the target what's disabled in the source
(it never re-enables).

## Environment variables

All configuration is environment variables, and every one is optional. Locally, keep them in this
repo's `.envrc` (git-ignored); start from the sample with `cp envrc-template .envrc && chmod 600 .envrc`.
direnv loads it (`direnv allow` once); without direnv, `source .envrc`. On the production host, set them on the
web service. `./pnit --man` lists the app's variables and whether each is set.

| Variable | Used by | Description |
|----------|---------|-------------|
| `GUARDIAN_API_KEY` | fetch | Enables the Guardian connector. Free key: https://open-platform.theguardian.com/access/ |
| `NYT_API_KEY` | fetch | Enables both NYT connectors. Free key: https://developer.nytimes.com/get-started |
| `NYT_SEARCH_QUERY` | fetch | Topic filter for NYT Article Search; unset, newest articles. |
| `APIFY_API_TOKEN` | fetch | Enables Reuters, AP News, Wired and The Times of India (Apify scraper, billed per run). https://console.apify.com/settings/integrations |
| `APIFY_NEWS_QUERY` | fetch | Search term for Reuters, AP News and The Times of India. Default `news`. |
| `PNIT_APP_DATABASE_URL` | all commands | The app's database: Postgres instead of the local SQLite `pnit.db`. Needs the `postgres` extra. Production's on the production host; the pipeline copies into it. |
| `PNIT_FETCH_DATABASE_URL` | fetch, enrich, pipeline, `copy-local-to-prod.sh` | The fetch database, where fetch and enrich write; unset, the app's. The pipeline needs it, and copies from it. |
| `PNIT_BASE_URL` | serve | Public URL; required off loopback. `https://` marks the session cookie `Secure`. |
| `PNIT_CLUSTER_WORDS_PERCENT` | serve, clusters | Share of each story's distinct words clustering keeps, those with the highest TF-IDF (default `10`; `100` keeps all). |
| `PNIT_LOG_LEVEL` | serve, fetch | Console log level: `INFO` (default), `DEBUG` (adds every request), `WARNING`, `ERROR`. The server stamps each line with time and level. |
| `PORT` | Docker image | Port `serve` listens on in the image. Default 8000. |
| `SMTP_HOST` | serve | Mail server (STARTTLS); setting it turns on self-registration. |
| `SMTP_PORT` | serve | Default 587. |
| `SMTP_USER` | serve | Mail server login; also the From address if `SMTP_FROM` is unset. |
| `SMTP_PASSWORD` | serve | Mail server password. |
| `SMTP_FROM` | serve | From address on sign-up emails. |
| `PNIT_PIPELINE_FULL_HOUR` | pipeline | The hour (`00`-`23`) of the pipeline's daily full copy and vacuum. Default `05`. |
| `PNIT_NER` | enrich, pipeline | `spacy`: spaCy's NER alone, without GLiNER (no GPU needed). |
| `PNIT_CHECK_API` | serve, tests | `1`: check every JSON response against its shape in `API_ENDPOINTS` (on under `run-dev.sh` and in the tests). |
| `PNIT_REGISTRY`, `PNIT_VERSION`, `PNIT_ARCHITECTURE` | `deploy/image.sh` | See Deploying. |

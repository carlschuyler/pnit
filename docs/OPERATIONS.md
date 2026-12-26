# Running PNIT (Snooooze)

What it takes to run the whole system: the machines and what each does, the databases, configuration,
the jobs and their schedules, deploying, accounts and maintenance. DEVELOPERS.md has the detail on each
part; this is the map.

## The parts

| Part | What it is | Needs | Runs on |
|------|------------|-------|---------|
| Web app (`pnit serve`) | The site users sign in to | Python, Postgres driver | Production host (Docker image), or locally |
| Fetch (`pnit pipeline`; by hand, `pnit fetch`) | Reads every feed and API connector into the database, each once an hour | Network, little CPU | The worker machine (the pipeline, all the time); a fetch asked for on the site goes ahead |
| Translator (`pnit translate`) | Translates the stories readers asked for (the translation queue) | Argos Translate: heavy CPU, and an NVIDIA GPU if there is one; spaCy and the names tables, for each translation's entities | The worker machine, all the time (its own scheduled task), against production; the laptop by hand |
| Enricher (`pnit pipeline`; by hand, `pnit enrich`) | Finds entities (Wikidata), word counts, and labels from the text (food) | spaCy and GLiNER together (an NVIDIA GPU, the `gliner` extra), the names tables, lots of memory | The worker machine (the pipeline, as stories are stored); elsewhere only with `PNIT_NER=spacy` |
| Copy to production (`pnit pipeline`; by hand, `copy-local-to-prod.sh`) | Copies to production what changed in the fetch database since the last copy, every 5 minutes (once a day, every row compared, then a vacuum) | Network, little CPU | The worker machine (the pipeline) |

The translator and the enricher are projects of their own (`translator/`, `enricher/`), each with its
own dependencies; `./pnit translate` and `./pnit enrich` run them (uv, else their own `.venv`). Both use
`entities/` (the `pnit-entities` library: spaCy, its models, finding names and looking them up). They
share nothing with the web app but the database, so they can run on any machine that reaches it.

## Machines

- **NAS**: its Postgres is the **fetch database**: fetch writes to it, the
  workers read and write it, and production is copied from it. It can't run the ML libraries.
- **Worker machine** (always on, same LAN; Windows with WSL): runs the pipeline (fetch, enrich and copy to production, all
  the time), against the fetch database, and the translator (all the time), against production.
- **Laptop**: development; can also run the translator and the enricher by hand.
- **Production host**: the production web service (the Docker image) and the production Postgres (5 GB).

No machine waits on another. A story fetched is enriched within seconds and reaches production on the next
copy (every 5 minutes); the translator takes what's queued whenever it runs.

## Databases

| Database | Where | Holds | Pointed at by |
|----------|-------|-------|---------------|
| Fetch database | The NAS's Postgres | Everything: stories, enrichment, translations, users | `PNIT_FETCH_DATABASE_URL` |
| Production, the app's database | The production host's Postgres | What the site serves; copied from the fetch database | `PNIT_APP_DATABASE_URL` |
| Local dev | `pnit.db` (SQLite) | Development and tests | both unset |
| Names tables | `enricher/names/<wiki>.db` (SQLite per language) | Wikipedia titles to Wikidata, for the enricher | `PNIT_NAMES_DIR` |

**Every `./pnit` command migrates the database it connects to**, with the migrations in the code it
runs, including uncommitted ones (`pnitlib/migrations.py`). Running a command with `PNIT_APP_DATABASE_URL` or
`PNIT_FETCH_DATABASE_URL` pointed at a database applies the working tree's migrations there. Migrations
are additive (new tables and columns, data added); see DEVELOPERS.md, Schema changes.

## Configuration

All configuration is environment variables; every one is optional. Locally they live in this repo's
`.envrc` (git-ignored; `cp envrc-template .envrc && chmod 600 .envrc`). On the worker machine the scheduled
task sources `worker-task-scripts/deploymentrc.sh` and `deploymentrc-secrets.sh` (git-ignored) beside it
first; the repo's `.envrc` isn't read there. On the production host they're set on the web service.
`./pnit --man` lists the app's variables and whether each is set.

| Variable | Needed by | What |
|----------|-----------|------|
| `PNIT_APP_DATABASE_URL` | every command, on every machine | The app's database: production. |
| `PNIT_FETCH_DATABASE_URL` | fetch, enrich, copy to production | The fetch database; unset, the app's. |
| `GUARDIAN_API_KEY`, `NYT_API_KEY`, `APIFY_API_TOKEN` | fetch | API connectors; a connector with no key is skipped. |
| `NYT_SEARCH_QUERY`, `APIFY_NEWS_QUERY` | fetch | Optional topic filters. |
| `PNIT_BASE_URL` | serve (production) | The public URL; required off loopback. |
| `SMTP_HOST`, `SMTP_PORT`, `SMTP_USER`, `SMTP_PASSWORD`, `SMTP_FROM` | serve | Turn on self-registration; without them, users are added from the command line. |
| `PNIT_GUEST_KEY` | serve | Turns on guest access: the secret signing guest links (`/login/guest?t=<token>`), shared with the linking site. Unset: no guest access. |
| `PNIT_GUEST_RETURN_URL` | serve | Where a refused guest link's page links back to. Unset: no link. |
| `PNIT_NAMES_DIR` | enrich | Where the names tables are, if not `enricher/names/`. |
| `PNIT_LOG_LEVEL`, `PNIT_CLUSTER_WORDS_PERCENT` | serve, fetch | Logging; clustering. |
| `PORT` | the Docker image | Port `serve` listens on (default 8000). |
| `PNIT_REGISTRY`, `PNIT_VERSION`, `PNIT_ARCHITECTURE` | `deploy/image.sh` | Image repository, version, platform. |

## Setting up a machine

- **Any machine**: clone the repo; install [uv](https://docs.astral.sh/uv/) (or make the `.venv`s
  DEVELOPERS.md describes). Python 3.9+.
- **Worker (translator, enricher)**: reach the database it works on: the fetch database's
  Postgres for the enricher (`PNIT_FETCH_DATABASE_URL`), production's for the worker machine's translator
  (`PNIT_APP_DATABASE_URL`).
  - Enricher: an NVIDIA GPU, for GLiNER (`./pnit enrich` adds the `gliner` extra where `nvidia-smi` works:
    PyTorch with CUDA, a few GB). Without one it stops and says why; `PNIT_NER=spacy` runs spaCy alone (those
    stories then lack GLiNER's entities). The names tables, built once and refreshed now and then:
    `./pnit enrich --build-names` (downloads Wikipedia's dumps; large; resumable). Copy
    `enricher/names/` from a machine that has them instead, or point `PNIT_NAMES_DIR` at them.
    `./pnit enrich --names-report` shows what's built.
  - Translator: each language pair's model downloads the first time it's needed. With an NVIDIA GPU
    (`nvidia-smi` works), `./pnit translate` adds the `gpu` extra (cuBLAS) and translates on it; it says
    which when it starts. `ARGOS_DEVICE_TYPE=cpu` keeps it on the CPU. With the names tables
    (as the enricher's, above) it finds each translation's entities as it keeps it; without, the
    translation is kept without them, and the enricher finds them where it shares the database.
- **Fetch database**: Postgres.
- **Worker machine (the pipeline)**: a checkout of the repo; uv (or `.venv` with the Postgres driver); the
  scheduled task (below).
- **Deploying (any machine)**: Docker, Node.js and npm, and a push login to the image registry.

## Jobs

| Job | Command | Where | When |
|-----|---------|-------|------|
| Pipeline | `./pnit pipeline` | Worker machine | All the time (its own scheduled task, started at boot, below). Fetch: each feed and connector once an hour, spread over it; one asked for on the site (Admin > Fetch: a request in production) within 10 s, the feeds chosen but those fetched in the last minute. Enrich: the models loaded once, stories as they're stored, then anything else waiting (e.g. `pnit enrich --redo`); hourly, the older stories' backfills. Copy: every 5 minutes; once a day (`PNIT_PIPELINE_FULL_HOUR`, default 05) both databases pruned to 15 days (liked stories kept), then every row compared, then a vacuum. Each says how its hour went in the log. It holds the fetch lock in both databases while it runs, so a `pnit fetch` meanwhile says a fetch is running. |
| Fetch | `./pnit fetch --production URL` | worker machine / laptop | By hand, with the pipeline stopped: every feed once. |
| Translate | `./pnit translate --forever --newest` (worker machine); `./pnit translate --minutes 10 --newest` (by hand) | worker machine / laptop | All the time on the worker machine, or by hand. Stops when its time is up or its queue stays empty (`--idle`, 60 s); `--forever` keeps waiting. Only translates what readers queued (Submit for translation, Translate All). |
| Enrich | `./pnit enrich` | worker machine / laptop | By hand. Takes stories not yet enriched, newest first; stops when idle (`--idle`, 5 s). Also enriches new translations and labels older stories (food) when it starts and while idle. `--redo N`, `--redo-truncated`: put stories back in the queue, for the pipeline. |
| Copy to production | `./copy-local-to-prod.sh` | Worker machine | By hand: what changed since the last copy (seconds), then a vacuum; `PNIT_SYNC_FULL=1` compares every row (minutes). |
| Prune | `./pnit prune [--days 10]` | Each database separately | The pipeline prunes both databases to 15 days nightly, before its full copy (pruning only production would be undone: the full copy adds every story production lacks). By hand for a different number of days; deletes old unliked stories and what belongs to them, then vacuums. |

Several translators or enrichers can share a database (on one machine or many): each claims its work
(claims lapse after 30 minutes if a run dies), and Ctrl-C, `kill` or a hangup (SIGHUP) gives its claims back.

**The pipeline's task**: `worker-task-scripts/task-pnit-pipeline.sh`, started at boot by the worker machine's Windows Task
Scheduler through WSL (`worker-task-scripts/`, whose README has the setup): `./pnit pipeline`, started again
(after a minute) if it exits; a thread that fails (a database gone) starts again on its own after a minute. The
translator runs on its own, all the time (`task-pnit-translator.sh`, started at boot: `--forever --newest`,
started again if it exits), against production: readers ask there, and sync doesn't copy the queue. It finds
each translation's entities (and labels its story again) as it keeps it, so they're highlighted at once; and,
with nothing to translate, those of translations made in readers' browsers, which no enricher takes there.
Like every `./pnit` command it migrates that database with the worker machine checkout's code: a migration there not
yet deployed reaches production when the translator (re)starts.
Ending either Windows task hangs up its WSL side, and the translator and the pipeline's enricher give back their
claims.

## Deploying the web app

1. Commit. `./deploy/image.sh` refuses to run with uncommitted changes (`-f` overrides).
2. `./deploy/image.sh` builds the pages' scripts and the image, pushes it (version
   `YYYY-MM-DD_hh.mm.ss_<short sha>` and `latest`), tags the commit `release-v<version>`, and last pushes the
   branch. It refuses to run if origin has commits not pulled here.
3. On the production host, the web service: Manual Deploy > Deploy latest reference. The host doesn't pick up a new
   `latest` by itself.
4. The first connection of the new code migrates the production database.

Deploy before pushing to main: the deploy pushes.

## Accounts

- Add a user, or reset a password: `./pnit adduser NAME` (prompts), against the database
  `PNIT_APP_DATABASE_URL` points at; `./adduser.sh` loops. With SMTP set, people can register themselves.
- Admins (beta features, and Admin in the user menu: the users and their roles, public moods, Fetch, and Data stats): set `pnit_users.admin = 1` for the user, by hand.
- New announcements for users (the What's new popup): add an entry to `NEWS` in `pnitlib/news.py`.

## Watching it run

- On the worker machine, `worker-task-scripts/worker-status.sh` (`--no-db`: without the queues): the Windows
  tasks' last and next runs, what's running (a translator left without its task is flagged), the end of each
  task's log, the queues in both databases (read-only), and the names tables.
- Each job prints what it did and how long it took. The pipeline's, on the worker machine:
  - In WSL: `tail -f ~/logs/tasks/task-pnit-pipeline/latest.log` follows it: each feed as it's fetched, each copy,
    and each hour, per thread, its stories and where the time went (`The round fetched`, `in the last hour`).
  - In PowerShell: `Get-ScheduledTaskInfo -TaskPath '\pnit\' -TaskName 'task-pnit-pipeline'`;
    `Stop-ScheduledTask` stops it (claims and the fetch lock given back); `Start-ScheduledTask` starts it again.
  - By hand, without Task Scheduler: `worker-task-scripts/run-task.sh task-pnit-pipeline.sh`.
  - The translator, the same way: `task-pnit-translator` (its log `~/logs/tasks/task-pnit-translator/latest.log`).
    `Stop-ScheduledTask` stops it (claims given back); `Start-ScheduledTask` starts it again.
- The site's Fetch page (Admin > Fetch, then the progress link): this hour's round, the last hour's work per stage
  on average (a feed fetched, an enrich pass, a copy: `pnit_stage_times`, which the pipeline's copy writes into
  production), and the last vacuum with the last day's and week's average, shortest and longest.
- User menu > Admin > Data stats (admins): stories, dates, sizes per month and table.
- `./pnit enrich --names-report`: the names tables. `./pnit feeds`: feeds and connectors, and which
  are disabled.
- Database size on the production host's dashboard. The production database filled up once (2026-11-18): prune it,
  and VACUUM FULL its big tables to give the space back (locks each table while it runs).

## What copying to production doesn't do

`pnit sync` makes the entities and mentions of each story changed since the last copy the same as the fetch
database's, so re-enrichment's changes reach production. Otherwise it only adds: a label taken back, a
translation's old mentions, or a pruned story stay on production until removed there (prune production;
`clear-enrichment.sh --prod` wipes enrichment). `pnit sync --since 0 <fetch database> <production>` brings every story's
entities and mentions into line, once (for those from before copies did).

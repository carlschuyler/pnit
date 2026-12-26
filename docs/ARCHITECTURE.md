# Architecture

pnit's components, the databases they use, and the work queues between them: a logical view, not where
each runs (the tables below and OPERATIONS.md have the machines and schedules). There is no message
broker: each "queue" is a table (or a condition on one) that its consumer polls, claiming rows so that
several consumers can share it, but one: inside the pipeline (`pnit pipeline`: fetch, enrich and copy, each a
thread of one process), the new stories' ids go from fetch to enrich in memory. The diagram draws them as queues
all the same.

```mermaid
flowchart LR
    %% Two columns side by side, so the diagram is about square: what gathers and enriches stories (the fetch
    %% database, from the feeds at the top down to the copy at the bottom), and what serves them (production,
    %% from the reader at the top down to the database at the bottom), so the links between them run across:
    %% fetch requests -> fetch at the top, copy -> production database at the bottom. The columns' boxes
    %% are invisible.

    subgraph gather[" "]
        direction TB
        feeds(["Feeds and news APIs"])
        subgraph fetcher["Fetcher"]
            fetch["Every feed once an hour<br/>pnit pipeline"]
        end
        mq{{"New stories' ids, in memory<br/>(the pipeline's)"}}
        eq{{"Enrich queue, in the fetch database<br/>stories not at ENRICH_VERSION,<br/>claims: pnit_enrich_claims"}}
        teq{{"Translations to enrich, in the fetch database<br/>pnit_translations, enriched_at = 0<br/>(web app and translator, only when<br/>they share the fetch database: local runs)"}}
        subgraph enricher["Enricher"]
            enrich["Enrich stories<br/>pnit pipeline (by hand: pnit enrich)"]
            build["Build the names tables<br/>pnit enrich --build-names"]
        end
        wikimedia(["Wikimedia dumps<br/>and mirrors"])
        subgraph namesdbs["Names tables"]
            names[("SQLite,<br/>one file per language")]
        end
        subgraph stagedbs["Fetch database"]
            stagedb[("Postgres")]
        end
        subgraph sync["Copy to production"]
            copy["Every 5 minutes<br/>pnit pipeline (by hand: pnit sync)"]
        end
    end

    subgraph serve[" "]
        direction TB
        reader(["Reader's browser"])
        subgraph webapp["Web app"]
            web["pnit serve"]
        end
        fq{{"Fetch requests, in production<br/>pnit_fetch_requests"}}
        tq{{"Translation queue, in production<br/>pnit_translation_queue"}}
        btq{{"Browser translations to enrich, in production<br/>pnit_translations, enriched_at = 0"}}
        subgraph translators["Translator"]
            translator["pnit translate --forever"]
        end
        subgraph proddbs["Production database"]
            proddb[("Postgres")]
        end
    end

    style gather fill:none,stroke:none
    style serve fill:none,stroke:none

    feeds -->|"reads"| fetch
    fetch -->|"new stories"| eq
    fetch -->|"their ids"| mq
    mq -->|"taken first"| enrich
    eq poll1@-.->|"then the rest, claimed 500 at a time"| enrich
    teq poll2@-.->|"polled when no stories wait"| enrich
    wikimedia --> build
    enrich -->|"entities, mentions, labels"| stagedb
    build --> names
    enrich -->|"looks names up"| names
    stagedb -->|"what changed since the last copy"| copy

    reader <-->|"pages, API"| web
    web -->|"Submit for translation"| tq
    web -->|"a translation made in the browser"| btq
    web <--> proddb
    tq poll3@-.->|"polled every 5 s, claimed 10 at a time"| translator
    btq poll4@-.->|"when nothing waits to be translated"| translator
    translator -->|"translation, with its entities and labels"| proddb

    web -->|"Admin > Fetch"| fq
    fq poll5@-.->|"polled every 10 s"| fetch
    fetch -->|"lock, progress; reads users' feed lists"| proddb
    copy --> proddb
    translator -->|"looks names up"| names
    web --> teq
    translator --> teq

    %% A consumer polling its queue: long dashes.
    classDef poll stroke-dasharray: 8 4
    class poll1,poll2,poll3,poll4,poll5 poll
```

Shapes: rectangles are processes, cylinders databases, hexagons queues; a dashed arrow is a consumer
polling its queue. Each component and each database has a box of its own; each queue says which database
it's a table in.
It's two columns, the fetch database on the left and production on the right, to keep it about square; to
rearrange it, try it in the Mermaid Live Editor (mermaid.live).

## Processes

What each needs of the machine it runs on, rather than which machine that is (OPERATIONS.md has those).

| Process | When | Needs | Reads | Writes |
|---------|------|-------|-------|--------|
| Web app (`pnit serve`) | Always | Little CPU or memory (no ML libraries); reachable from the internet | Production | Production: users' data, translation requests, browser translations, fetch requests |
| Fetcher (`pnit pipeline`'s fetch thread; by hand, `pnit fetch --production`) | Always: each feed and connector once an hour, one every few seconds (an hour over their number), on 16 download threads; one asked for on the site at once (checked every 10 s) | Network to the feeds and APIs and both databases; little CPU, memory or disk | Feeds and APIs; production's fetch requests and its users' personal feeds and sources | Fetch database: new stories, which join the enrich queue (and their ids the pipeline's, in memory). Production: the fetch lock (held while the pipeline runs), this hour's round's progress, for the site to show |
| Enricher (`pnit pipeline`'s enrich thread; by hand, `pnit enrich`) | Always, the models loaded once: as stories are stored | An NVIDIA GPU, for GLiNER (with the `gliner` extra; about 57 stories a second on an RTX 3060 Ti), which it runs together with spaCy's NER on the CPU (`PNIT_NER=spacy`: spaCy alone, without a GPU). Plenty of memory: the NER model and up to 13 lemmatizers loaded at once (`--by-language` for less). The names tables on a fast local disk: many small random reads. A low-latency link to the fetch database | The enrich queue, then translations to enrich; the names tables | Fetch database: entities, where they are, word counts, labels |
| Copy to production (`pnit pipeline`'s copy thread; by hand, `pnit sync`) | Always: every 5 minutes | Network to both databases; little CPU or memory | Fetch database | Production: what changed since the last copy, the changed stories' entities and mentions made the fetch database's (not the translation queue, users, sessions; see `commands/sync.py`), and when new stories reached it (the site's last fetch); once a day, both databases pruned to 15 days (liked stories kept), every row compared, then a vacuum |
| Translator (`pnit translate --forever`) | Always | CPU, the most of any; an NVIDIA GPU, if there is one, takes the translating itself (CTranslate2, with the `gpu` extra: about 15–20% faster, since splitting sentences and turning tokens back into text stay on the CPU). Memory for each language pair's model and spaCy's. Disk for the models (downloaded per pair, the first time) and the names tables | Production's translation queue, then the translations waiting for their entities (those made in readers' browsers); the names tables | Production: each translation, its entities and its story's labels, as it keeps it; the waiting translations' entities and their stories' labels |
| Names build (`pnit enrich --build-names`) | By hand, now and then | Disk: about 8.3 GB of dumps and 8.5 GB of names tables for 57 languages, and staging files while it builds. CPU cores: a dump parsed per core (`--jobs`). Bandwidth: it downloads every dump (a mirror gave about 30 MB/s) | Wikimedia's dumps, from mirrors first | The names tables |

The enricher and the translator share the `entities/` library (spaCy, finding names and resolving them
through the names tables). Each claims what it takes; Ctrl-C, `kill` or a hangup gives the claims back,
and claims lapse after 30 minutes if a process dies.

## Databases

| Database | Where | Used by |
|----------|-------|---------|
| Production (Postgres) | Production host | Web app, translator, fetcher (requests, personal feeds, progress); written by the copy |
| Fetch database (Postgres) | NAS | Fetcher, enricher; read by the copy |
| Names tables (SQLite, one file per language) | Each worker machine, `enricher/names/` | Enricher, translator (read-only); written by the names build |

## Queues

| Queue | In | Producer | Consumer | Taken |
|-------|-----|----------|----------|-------|
| Fetch requests | Production, `pnit_fetch_requests` | Web app (Admin > Fetch) | Fetcher (the pipeline's) | Every 10 s; all waiting at once, those feeds fetched then, ahead of the round (not one fetched in the last minute) |
| Translation queue | Production, `pnit_translation_queue` | Web app (Submit for translation, Translate All) | Translator | Every 5 s when empty; 10 claimed at a time, newest stories first; a request fails after 3 tries |
| New stories' ids | The pipeline's memory (up to 10,000; more are dropped, the enrich queue has them) | Fetcher | Enricher | As they come: each pass takes those waiting first |
| Enrich queue | Fetch database, stories not at `ENRICH_VERSION` and not claimed (`pnit_enrich_claims`) | Fetcher (and a new `ENRICH_VERSION`, `pnit enrich --redo`, `--redo-truncated`) | Enricher | Each pass fills up to 500 from it, newest first, after the ids in memory |
| Translations to enrich | Fetch database, `pnit_translations` with `enriched_at = 0` | Web app and translator, when they share the fetch database (local runs) | Enricher, when no stories wait | 20 at a time |
| Browser translations to enrich | Production, `pnit_translations` with `enriched_at = 0` | Web app (a translation made in the reader's browser) | Translator, when it has nothing to translate | 20 at a time; one that fails is left, and not tried again until the translator restarts |

Production's translation queue isn't copied anywhere (each database's requests are its own), which is
why the translator works on production rather than the fetch database.

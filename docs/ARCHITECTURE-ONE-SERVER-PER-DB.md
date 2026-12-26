# Architecture riff: one server per database

What ARCHITECTURE.md might look like after a planned change, "One server per database": each database is
reached only by the web app or service that owns it, the stories' text moves to a document store of its own, and
search moves to a search engine fed from it, with the stories' entities indexed too. A sketch, not a plan.

```mermaid
---
config:
  layout: elk
  elk:
    considerModelOrder: NODES_AND_EDGES
    forceNodeModelOrder: true
    nodePlacementStrategy: NETWORK_SIMPLEX
    mergeEdges: false
  flowchart:
    defaultRenderer: elk
---
flowchart LR
    %% Layers, left to right: the processes and the reader; the web app and the services they call; the queues
    %% and stores. A process calls only what it needs, and only the web app and the services call the document
    %% service. Queues are real queues (a message broker), not tables: a dashed arrow is a consumer taking from
    %% one, drawn from the consumer so the layers stay in order. Nodes are listed top to bottom in the order
    %% with the fewest crossings: keep it when adding any.

    reader(["Reader's browser"])
    feeds(["Feeds and news APIs"])
    fetch["Fetcher<br/>pnit fetch"]
    translator["Translator<br/>pnit translate --forever"]
    enrich["Enricher<br/>pnit enrich"]
    wikimedia(["Wikimedia dumps<br/>and mirrors"])

    web["Web app (production server)<br/>pnit serve: pages, API"]
    stageapi["Fetch service<br/>fetch API"]
    namesapi["Entities service<br/>names API: lookups, batched per story"]
    build["Entities service<br/>build: pnit enrich --build-names"]

    fq{{"Fetch request queue"}}
    tq{{"Translation queue"}}
    btq{{"Browser translation queue<br/>(to enrich)"}}
    proddb[("Production database<br/>Postgres: users, moods,<br/>metadata, entities")]
    docapi["Document service<br/>documents API"]
    eq{{"Enrich queue"}}
    stagedb[("Fetch database<br/>Postgres: metadata,<br/>entities, labels")]
    names[("Entities tables<br/>one per language")]
    docstore[("Document store<br/>stories' and translations' text")]
    search[("Search engine<br/>text and entities")]

    reader <-->|"pages, API"| web
    feeds -->|"reads"| fetch
    fetch take1@-.->|"takes; all waiting, as one fetch"| fq
    fetch -->|"lock, progress; feed lists"| web
    fetch -->|"new stories"| stageapi
    translator take2@-.->|"takes 10 at a time"| tq
    translator take3@-.->|"takes when nothing waits to be translated"| btq
    translator -->|"translations"| web
    translator -->|"names"| namesapi
    enrich take4@-.->|"takes 500 at a time"| eq
    enrich -->|"text; entities, labels"| stageapi
    enrich -->|"names"| namesapi
    wikimedia --> build

    web -->|"Admin > Fetch"| fq
    web -->|"Submit for translation"| tq
    web -->|"a translation made in the browser"| btq
    web <--> proddb
    web -->|"search; text, translations"| docapi
    stageapi -->|"new stories"| eq
    stageapi <--> stagedb
    stageapi -->|"copies rows production lacks"| web
    stageapi -->|"text; entities"| docapi
    namesapi --> names
    build --> names
    docapi <--> docstore
    docapi -->|"indexes text and entities"| search

    %% A consumer taking from its queue: long dashes.
    classDef take stroke-dasharray: 8 4
    class take1,take2,take3,take4 take
```

What changes from today:

- **Each database has one owner.** Production Postgres: the web app only. The translator, the fetcher and the
  fetch service call its API (post translations and fetch progress, read users' feed lists, copy rows
  in), rather than connecting. Fetch database Postgres: a fetch service, which the fetcher and the
  enricher call. Document store and search engine: a document service, which only the web app and the other
  services call. Entities tables: an entities service.
- **Real queues, no polling.** The fetch requests, the translation queue, the browser translations to enrich
  and the enrich queue move out of the databases into a message broker. Producers publish; a consumer is
  handed what's waiting as it arrives and acknowledges it when done, and what it doesn't acknowledge (it died)
  is handed out again: that replaces the claims tables, their 30-minute lapse, and the polling (the fetch
  watcher's 30 s, the translator's 5 s). Producer and consumer still never meet: the web app doesn't know when
  the fetcher or the translator runs, nor the fetcher when the enricher does. A new ENRICH_VERSION publishes
  every story to the enrich queue again.
- **One copy of the text.** Stories' text is written once, at fetch (the fetch service passes it on),
  to the document store, which the fetch database and production share. The enricher reads it through the fetch
  service, and the translator gets it, and hands its translations back, through the web app. The copy
  carries only metadata, entities and labels; production's database shrinks to what the site queries and
  filters on.
- **The copy is the fetch service's job.** It pushes the rows production lacks to the web app's API
  itself, so there's no copy process of its own (`pnit sync` today).
- **Search moves out of Postgres.** The document service indexes each document as it's stored; the web app
  asks it, gets story ids back, and filters and ranks them with what's in production (moods, sources,
  languages, dates). Postgres full text and its migration go away, and archive months can stay searchable in
  the engine (see Data storage).
- **Entities in the search index.** The fetch service passes each story's entities (from the enricher)
  to the document service, and the web app each translation's (from the translator); the engine indexes them
  with the text: Wikidata ids, their names, and their kind (person, place, organisation). A search can then
  ask for an entity rather than a word, and match stories in every language that mention it (Germany,
  Allemagne, Deutschland: one id). The engine can also count them per result (facets), so the Entities page's
  counts and the "Finding what the filters hide" views come from it rather than from Postgres. Entities stay
  in the databases too, for the copy and the site's joins; the index is what's searched.
- **An entities service.** The entities tables (the names tables today) move behind a service of their own,
  which also runs the build: built once, on one machine, rather than on every worker. The enricher and the
  translator ask it, a story's candidate names in one request rather than a lookup each (an enrich run makes
  millions), and keep their cache. Swapping a language's table while lookups go on is then the service's
  business alone. Whether the tables stay SQLite files on its disk or move to Postgres is its own choice (see
  "Postgres instead of SQLite for the workers").

Open questions it raises:

- Who owns the document service: a process of its own, or the fetch service (it writes nearly all of
  the text)? Production then depends on a machine on the LAN, or the store and engine are hosted.
- Search filtered by production metadata: send the filters to the engine (copy them into its index too), or
  filter after (paging gets harder).
- Fetch service and web app now need APIs for what workers do with SQL today: locks, the copy's bulk
  rows. More code; in exchange, schema changes stay behind one owner each.
- Which broker, and where it runs: the web app publishes to it and the worker machine's processes take from it, so both
  must reach it (hosted, or on the LAN with the web app reaching in).

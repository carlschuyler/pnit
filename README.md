# Snooze News

A news reader that collects stories from several hundred RSS/Atom feeds and news APIs around the
world, in dozens of languages and scripts, and lets you search, group and follow them your way,
rather than an algorithm's. Its code name, used throughout the code, is pnit.

- **Moods**: saved searches made of clauses (sources, languages, labels, words, other moods),
  typed or picked as pills in one search box.
- **Entities**: people, places and organisations found in every story and identified by their
  Wikidata item, so "Путин" and "Putin" are the same person; browse them, chart how they
  co-occur, search by them.
- **Clusters**: related stories grouped across languages, by shared words and shared entities.
- **Translation**: stories translated on request, offline (Argos Translate).
- **Your sources**: personal feeds, likes, and paywall labels for the papers you subscribe to.

Python (standard library HTTP server) and plain TypeScript, no framework; PostgreSQL in
production, SQLite on a laptop, with the same portable SQL.

## Architecture

[docs/ARCHITECTURE.md](docs/ARCHITECTURE.md): a diagram of the components, the databases they
use and the work queues between them. [docs/OPERATIONS.md](docs/OPERATIONS.md) has where each
part runs and on what schedule.

## Quick start

Needs [uv](https://docs.astral.sh/uv/) and Node.js.

```sh
npm install && npm run build      # the pages' scripts (TypeScript)
./pnit adduser me@example.com     # a user to sign in as
./pnit fetch                      # read every feed into a local SQLite database
./run-dev.sh                      # http://127.0.0.1:8000/
```

## Documentation

- [docs/DEVELOPERS.md](docs/DEVELOPERS.md): the CLI, the web UI, the search and moods, feeds,
  entities, schema changes, tests and deploying.
- [docs/OPERATIONS.md](docs/OPERATIONS.md): machines, databases, the jobs and their schedules.
- [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) and
  [docs/ARCHITECTURE-ONE-SERVER-PER-DB.md](docs/ARCHITECTURE-ONE-SERVER-PER-DB.md), a planned
  change.
- [docs/CLUSTERING.md](docs/CLUSTERING.md): how stories are grouped.
- [docs/VISION.md](docs/VISION.md): the design ideas it started from.
- [worker-task-scripts/README.md](worker-task-scripts/README.md): the scheduled tasks on
  Windows + WSL; [enricher/README.md](enricher/README.md),
  [entities/README.md](entities/README.md): the language processing.

## License

MIT: [LICENSE](LICENSE).

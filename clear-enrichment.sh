#!/usr/bin/env bash
# One-off cleanup (not a migration): delete all enrichment, so the next `./pnit enrich` redoes
# every story. Enrichment from before the enricher (Wikidata search on capitalised names) is
# obsolete. Shows each table's rows and asks before deleting anything; one transaction.
#
#   ./clear-enrichment.sh          # the fetch database: PNIT_FETCH_DATABASE_URL, else PNIT_APP_DATABASE_URL, else pnit.db
#   ./clear-enrichment.sh --prod   # production, the app's database: PNIT_APP_DATABASE_URL
#   ./clear-enrichment.sh DB       # a SQLite file or postgresql:// URL
#
# Clear local and production both before the next sync: `pnit sync` only adds rows, so a
# database still holding old enrichment would copy it back.
set -euo pipefail
cd "$(dirname "$0")"

target="${PNIT_FETCH_DATABASE_URL:-}"
if [ "${1:-}" = --prod ]; then
  if [ -z "${PNIT_APP_DATABASE_URL:-}" ]; then
    echo "Error: set PNIT_APP_DATABASE_URL to the production database URL." >&2
    exit 1
  fi
  target="$PNIT_APP_DATABASE_URL"
elif [ -n "${1:-}" ]; then
  target="$1"
fi

# The script goes in -c, so stdin stays free for the answer.
read -r -d '' script <<'EOF' || true
import sys

from pnitlib.migrations import connect, describe_database

TABLES = ["pnit_enrich_claims", "pnit_enriched", "pnit_story_entities", "pnit_entity_links",
          "pnit_entity_cache", "pnit_entities"]
target = sys.argv[1] or None
conn = connect(target)
print(f"Database: {describe_database(target)}")
for t in TABLES:
    print(f"  {t:<22} {conn.execute(f'SELECT COUNT(*) AS n FROM {t}').fetchone()['n']} rows")
try:
    answer = input("Delete all of these rows? Type yes: ")
except EOFError:
    answer = ""
if answer.strip() != "yes":
    print("Nothing deleted.")
    sys.exit(1)
with conn.one_commit():
    for t in TABLES:
        conn.execute(f"DELETE FROM {t}")
conn.close()
print("Deleted. The next `./pnit enrich` redoes every story.")
EOF
uv run --quiet --extra postgres --project . python -c "$script" "$target"

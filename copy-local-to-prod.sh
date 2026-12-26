#!/usr/bin/env bash
# Sync a pnit database into production (`pnit sync`): stories, enrichment, translations and source
# metadata; not users' data or source labels, which are prod's own. It copies what changed since the last
# copy (the first time: everything); PNIT_SYNC_FULL=1 compares every row instead (slow; the pipeline does it
# once a day). The source is the first argument, else PNIT_FETCH_DATABASE_URL (e.g. the NAS's Postgres), else
# pnit.db; it is only read. The target is production, the app's database: PNIT_APP_DATABASE_URL.
set -e
cd "$(dirname "$0")"
if [ -n "${1:-}" ]; then
  source="$1" how="the first argument"
elif [ -n "${PNIT_FETCH_DATABASE_URL:-}" ]; then
  source="$PNIT_FETCH_DATABASE_URL" how="PNIT_FETCH_DATABASE_URL"
else
  source="pnit.db" how="the default, pnit.db (no argument, PNIT_FETCH_DATABASE_URL unset)"
fi
if [ -z "${PNIT_APP_DATABASE_URL:-}" ]; then
  echo "Error: set PNIT_APP_DATABASE_URL to the production database URL." >&2
  exit 1
fi
# Names where each side came from; pnit sync then shows both, passwords hidden.
echo "Copying to production. Source: from $how. Target: from PNIT_APP_DATABASE_URL."

full=()
if [ "${PNIT_SYNC_FULL:-}" = 1 ]; then
  full=(--full)
fi
./pnit sync "${full[@]}" "$source" "$PNIT_APP_DATABASE_URL"

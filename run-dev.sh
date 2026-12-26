#!/usr/bin/env bash
# Run the web UI for development at http://127.0.0.1:8001/ (arguments go to `pnit serve`, e.g.
# --port 9000): writes ui/src/api.ts from the API shapes (pnitlib/api_shapes.py), bundles the pages' scripts
# unminified under their plain names and again on every change (esbuild), type-checks them as
# they change (tsc, errors in this terminal), and serves with --reload (the server
# restarts when pnit.py or pnitlib/ changes; open pages reload themselves) and every JSON response checked
# against its shape (PNIT_CHECK_API). Needs uv and Node.js/npm.
set -euo pipefail
cd "$(dirname "$0")"

if ! command -v npm >/dev/null 2>&1; then
    echo "run-dev.sh: needs Node.js and npm, for the TypeScript compiler" >&2
    exit 1
fi
[ -d node_modules ] || npm install

uv run --quiet python -c 'from pnitlib.api_shapes import write_api_types; write_api_types()'

# Both watchers run until this script ends, the server with them (kill 0: this process group).
trap 'trap - EXIT; kill 0' EXIT
npm run --silent watch &
npx tsc --watch --preserveWatchOutput &

PNIT_CHECK_API=1 ./pnit serve --reload "$@"

#!/usr/bin/env bash
# Check the frontend (ui/src): the TypeScript type-checks, and every page bundles. The bundles go
# to a temporary directory, so ui/dist and build/ are left as they are.
set -euo pipefail
cd "$(dirname "$0")"
[ -d node_modules ] || npm ci
npm run -s check
out=$(mktemp -d)
trap 'rm -rf "$out"' EXIT
npm run -s bundle -- --outdir="$out" --log-level=warning
echo "Frontend OK: type-checks and bundles."

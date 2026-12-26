#!/usr/bin/env bash
# Smoke-test the working tree (smoke-test.py) without deploying it: builds the app's image, serves it
# on a scratch copy of the local SQLite database (pnit.db) with a throwaway admin user, and runs
# smoke-test.py in Playwright's image (headless Chromium). Both containers share an internal network,
# so the app can't reach the internet (the fetch that signing in starts fails at once, in the copy).
# Arguments go to smoke-test.py, e.g. --min-stories 10. The newest story's age isn't checked (the copy
# is as old as pnit.db, and nothing is fetched): --max-age-hours N checks it. Needs Docker, npm, sqlite3.
set -euo pipefail
cd "$(dirname "$0")"

PLAYWRIGHT_VERSION=1.49.1  # the browsers in Playwright's image; its Python package added to match
IMAGE=pnit-smoke
BROWSER_IMAGE=pnit-smoke-browser
run=pnit-smoke-$$
scratch=$(mktemp -d)
cleanup() {
  docker rm -f "$run-app" >/dev/null 2>&1 || true
  docker network rm "$run" >/dev/null 2>&1 || true
  rm -rf "$scratch"
}
trap cleanup EXIT

(set -x && npm run --silent build && docker build --quiet -t "$IMAGE" .)
docker build --quiet -t "$BROWSER_IMAGE" - >/dev/null <<EOF
FROM mcr.microsoft.com/playwright/python:v$PLAYWRIGHT_VERSION-noble
RUN pip install --no-cache-dir --break-system-packages playwright==$PLAYWRIGHT_VERSION
EOF
[ -f pnit.db ] || { echo "smoke-local.sh: no pnit.db to copy" >&2; exit 1; }
sqlite3 pnit.db ".backup $scratch/pnit.db"
chmod 666 "$scratch/pnit.db"
password=$(openssl rand -hex 16)

docker network create --internal "$run" >/dev/null
docker run -d --name "$run-app" --network "$run" -v "$scratch/pnit.db:/app/pnit.db" \
  -e PNIT_BASE_URL="http://$run-app:8000" -e SMOKE_PASS="$password" "$IMAGE" >/dev/null
up=false
for _ in $(seq 30); do
  docker exec "$run-app" python -c 'import urllib.request; urllib.request.urlopen("http://127.0.0.1:8000/login")' 2>/dev/null && { up=true; break; }
  sleep 1
done
if [ "$up" != true ]; then
  echo "smoke-local.sh: the app didn't start; its log:" >&2
  docker logs "$run-app" >&2 || true
  exit 1
fi
# The throwaway user, an admin with every Optional Feature on (so every page and view is checked), in the copy.
docker exec "$run-app" python -c '
import os
from pnitlib.accounts import save_password
from pnitlib.migrations import connect
from pnitlib.moods import FEATURES, save_user_features
c = connect()
save_password(c, "smoke", os.environ["SMOKE_PASS"])
c.execute("UPDATE pnit_users SET admin = 1 WHERE email = ?", ("smoke",))
c.commit()
save_user_features(c, "smoke", list(FEATURES))'

docker run --rm --network "$run" -v "$PWD/smoke-test.py:/smoke-test.py:ro" \
  -e SMOKE_URL="http://$run-app:8000" -e SMOKE_USER=smoke -e SMOKE_PASS="$password" \
  "$BROWSER_IMAGE" python /smoke-test.py --max-age-hours 0 "$@"

#!/usr/bin/env bash
# Load the sign-in page, then the main page and what it asks for, once, so the first visitor doesn't
# wait on a cold start. Run it after the new version is live. Needs WARM_URL (the public URL) and
# WARM_USER and WARM_PASS: it signs in as that user (which, like any sign-in, starts a fetch of
# their stale feeds), and signs out at the end.
set -e
missing=()
for v in WARM_URL WARM_USER WARM_PASS; do
  [ -n "${!v:-}" ] || missing+=("$v")
done
if [ ${#missing[@]} -gt 0 ]; then
  echo "Error: set ${missing[*]} (e.g. in .envrc)." >&2
  exit 1
fi
base="${WARM_URL%/}"
warm() {  # path, then any curl options
  local path="$1"; shift
  curl -sS -o /dev/null --max-time 120 -w "  warm-up %{http_code} %{time_total}s $path\n" "$@" "$base$path" || true
}

warm /login
jar=$(mktemp)
trap 'rm -f "$jar"' EXIT
code=$(curl -sS -o /dev/null --max-time 120 -w '%{http_code}' -c "$jar" \
  --data-urlencode "email=$WARM_USER" --data-urlencode "password=$WARM_PASS" "$base/login")
if [ "$code" != 303 ]; then
  echo "Error: signing in as $WARM_USER got $code, not 303." >&2
  exit 1
fi
for path in / /api/me /api/moods /api/labels /api/languages /api/sources /api/stories; do
  warm "$path" -b "$jar"
done
curl -sS -o /dev/null --max-time 30 -b "$jar" -X POST "$base/logout" || true

#!/usr/bin/env bash
# pnit's pipeline, kept running: `./pnit pipeline` (fetch, enrich and copy to production for good; see
# enricher/enricher/pipeline.py), started again (after PNIT_PIPELINE_RESTART_WAIT s, default 60) whenever it exits.
# Meant for a scheduled task started at boot (the worker machine's, see worker-task-scripts); everything goes to the terminal /
# task log.
#
# It fetches every feed once an hour, spread over the hour, and takes the fetches asked for on the site (Admin >
# Fetch) as they come; enriches as stories are stored; copies to production every 5 minutes, and once a day
# (PNIT_PIPELINE_FULL_HOUR, default 05) compares every row and vacuums.
#
# Enrich needs this machine's names tables (enricher/names/; `./pnit enrich --names-report`): a story in a
# language without one is enriched with its entities missing. And GLiNER a GPU (PNIT_NER=spacy: spaCy alone).
#
# Stopping: a TERM, INT or HUP (HUP is what WSL sends when wsl.exe goes: the Windows task ended, or Windows
# shutting down) is passed on as TERM to the pipeline's process group, so the enricher gives its claims back to the
# queue (else they'd wait ENRICH_CLAIM_TTL, 30 min) and the fetch lock is released; then this stops, without
# starting it again. One at a time: a second one leaves at once.
#
#   task-pnit-pipeline.sh
#
# Runs in the pnit checkout it's in. Config (API keys, PNIT_FETCH_DATABASE_URL, PNIT_APP_DATABASE_URL) must
# already be in the environment: the scheduled task sources deploymentrc.sh and deploymentrc-secrets.sh first. The
# repo's .envrc is not read. Needs uv (for the enricher's environment), or enricher/.venv.
set -uo pipefail

for var in PNIT_FETCH_DATABASE_URL PNIT_APP_DATABASE_URL; do
  if [ -z "${!var:-}" ]; then
    echo "$(basename "$0") [ERROR] Must set $var (source deploymentrc-secrets.sh first)" >&2
    exit 1
  fi
done

cd "$(dirname "$0")/.."  # the pnit checkout this is in
# Scheduled tasks get a minimal PATH; uv usually installs to one of these.
export PATH="$HOME/.local/bin:$HOME/.cargo/bin:$PATH"

say() { echo "$(date '+%Y-%m-%d %H:%M:%S')  $*"; }

# The lock is at a fixed place, not under XDG_RUNTIME_DIR: every run (the task's, by hand) must take the same one,
# whatever its environment.
mkdir -p "$HOME/.cache/pnit"
exec 9>"$HOME/.cache/pnit/pipeline.lock"
if ! flock -n 9; then
  say "=== the pipeline is already running; leaving."
  exit 0
fi

child=""
stopping=false
# The stop is passed on before anything is said: on a hangup the log's tee (run-logged.sh) is gone too, and
# writing to it then would fail. SIGPIPE is ignored so that a failed write is only an error, never this's end.
trap '' PIPE
stop() {
  stopping=true
  if [ -n "$child" ]; then
    kill -TERM -- "-$child" 2>/dev/null
  fi
  say "=== $1: stopping the pipeline (the enricher gives back its claims)"
}
for sig in TERM INT HUP; do
  trap "stop $sig" "$sig"
done

while true; do
  say "=== pipeline starting"
  # Its own process group (setsid), so a stop reaches uv and the Python under it, and a hangup only this.
  setsid ./pnit pipeline &
  child=$!
  status=0
  wait "$child" || status=$?
  while kill -0 "$child" 2>/dev/null; do  # a signal ends `wait` early: wait for its release to finish
    wait "$child" || status=$?
  done
  child=""
  if $stopping; then
    say "=== pipeline stopped (exit $status)"
    exit 0
  fi
  say "=== pipeline exited (exit $status); starting it again in ${PNIT_PIPELINE_RESTART_WAIT:-60}s"
  sleep "${PNIT_PIPELINE_RESTART_WAIT:-60}" &
  wait $! || true
  if $stopping; then
    exit 0
  fi
done

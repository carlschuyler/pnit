#!/usr/bin/env bash
# pnit's translator, kept running: `./pnit translate --forever --newest`, started again (after
# PNIT_TRANSLATOR_RESTART_WAIT s, default 60) whenever it exits. Meant for a scheduled task started at boot (the
# worker machine's, see worker-task-scripts); everything goes to the terminal / task log.
#
# Stopping: a TERM, INT or HUP (HUP is what WSL sends when wsl.exe goes: the Windows task ended, or Windows
# shutting down) is passed on as TERM to the translator's process group, so it gives its claims back to the queue
# (else they'd wait TRANSLATION_CLAIM_TTL, 30 min); then this stops, without starting it again.
#
#   task-pnit-translator.sh
#
# Against production, the app's database (PNIT_APP_DATABASE_URL): readers ask for translations on the site, and production's
# queue is its own (sync doesn't copy it). Each translation is kept there with its entities (the names tables
# on this machine). Like every ./pnit command, it migrates the database it connects to with the checkout's
# code: a migration in this checkout not yet deployed reaches production when this (re)starts.
#
# Runs in the pnit checkout it's in; config (PNIT_APP_DATABASE_URL) as for task-pnit-pipeline.sh.
set -uo pipefail

if [ -z "${PNIT_APP_DATABASE_URL:-}" ]; then
  echo "$(basename "$0") [ERROR] Must set PNIT_APP_DATABASE_URL (source deploymentrc-secrets.sh first)" >&2
  exit 1
fi

cd "$(dirname "$0")/.."  # the pnit checkout this is in
export PATH="$HOME/.local/bin:$HOME/.cargo/bin:$PATH"

say() { echo "$(date '+%Y-%m-%d %H:%M:%S')  $*"; }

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
  say "=== $1: stopping the translator (it gives back its claims)"
}
for sig in TERM INT HUP; do
  trap "stop $sig" "$sig"
done

while true; do
  say "=== translator starting"
  # Its own process group (setsid), so a stop reaches uv and the Python under it, and a hangup only this.
  setsid ./pnit translate --forever --newest &
  child=$!
  status=0
  wait "$child" || status=$?
  while kill -0 "$child" 2>/dev/null; do  # a signal ends `wait` early: wait for its release to finish
    wait "$child" || status=$?
  done
  child=""
  if $stopping; then
    say "=== translator stopped (exit $status)"
    exit 0
  fi
  say "=== translator exited (exit $status); starting it again in ${PNIT_TRANSLATOR_RESTART_WAIT:-60}s"
  sleep "${PNIT_TRANSLATOR_RESTART_WAIT:-60}" &
  wait $! || true
  if $stopping; then
    exit 0
  fi
done

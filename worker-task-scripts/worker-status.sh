#!/usr/bin/env bash
# The state of pnit's workers on the worker machine, at a glance: the Windows tasks (last run, its result, next run), the
# processes running (translator, pipeline, enrich by hand, names build; a translator not under its task is flagged), the
# last thing each task's log says, the queues in both databases, and the names tables. Read-only: it changes
# nothing, and its database connections are read-only (they don't migrate, as ./pnit commands do).
#
#   worker-status.sh            everything
#   worker-status.sh --no-db    without the queues (no database connections)
#
# The queues need deploymentrc-secrets.sh (PNIT_FETCH_DATABASE_URL: the fetch database; PNIT_APP_DATABASE_URL: production).
set -uo pipefail

here="$(cd "$(dirname "$0")" && pwd)"
pnit="$(cd "$here/.." && pwd)"
logs="$HOME/logs/tasks"
db=true
[ "${1:-}" = --no-db ] && db=false

section() { printf '\n== %s\n' "$*"; }

ago() {  # seconds -> "3h 12m"
  local s=$1
  if [ "$s" -ge 86400 ]; then echo "$((s / 86400))d $((s % 86400 / 3600))h"
  elif [ "$s" -ge 3600 ]; then echo "$((s / 3600))h $((s % 3600 / 60))m"
  elif [ "$s" -ge 60 ]; then echo "$((s / 60))m $((s % 60))s"
  else echo "${s}s"; fi
}

# --------------------------------------------------------------------------- Windows tasks
# The tasks' Task Scheduler folder: local-settings.ps1's $TaskFolder (settings.ps1), else \pnit\
folder=$(sed -n "s/^\$TaskFolder *= *'\(.*\)'.*/\1/p" "$(dirname "$0")/local-settings.ps1" 2>/dev/null)
folder=${folder:-\\pnit\\}
section "Windows tasks ($folder)"
if command -v powershell.exe >/dev/null 2>&1; then
  powershell.exe -NoProfile -Command '
    Get-ScheduledTask -TaskPath "'"$folder"'" | ForEach-Object {
      $i = $_ | Get-ScheduledTaskInfo
      $next = if ($i.NextRunTime) { $i.NextRunTime.ToString("yyyy-MM-dd HH:mm") } else { "-" }
      $last = if ($i.LastRunTime -and $i.LastRunTime.Year -gt 2000) { $i.LastRunTime.ToString("yyyy-MM-dd HH:mm") } else { "never" }
      "{0}`t{1}`t{2}`t{3}`t{4}" -f $_.TaskName, $_.State, $last, $i.LastTaskResult, $next
    }' 2>/dev/null | tr -d '\r' |
  while IFS=$'\t' read -r name state last result next; do
    case "$result" in
      0) why="ok" ;;
      267009) why="running" ;;
      267011) why="not run yet" ;;
      267014) why="ended by a user" ;;
      *) why="failed: exit $result" ;;
    esac
    printf '  %-22s %-8s last %s (%s), next %s\n' "$name" "$state" "$last" "$why" "$next"
  done
else
  echo "  (no powershell.exe: not WSL on Windows?)"
fi

# --------------------------------------------------------------------------- processes
section "Processes"
ps_out="$(ps -eo pid=,ppid=,etimes=,args=)"

under() {  # pid pattern: whether an ancestor of pid runs a command matching pattern
  local pid=$1 pattern=$2 ppid args
  while [ "$pid" -gt 1 ]; do
    read -r ppid args < <(awk -v p="$pid" '$1 == p { $1 = ""; $3 = ""; print }' <<<"$ps_out")
    [ -z "${ppid:-}" ] && return 1
    case "$args" in *$pattern*) return 0 ;; esac
    pid=$ppid
  done
  return 1
}

show() {  # label, then the matching processes (pid ppid etimes args)
  local label=$1 rows=$2
  if [ -z "$rows" ]; then
    printf '  %-14s none\n' "$label"
    return
  fi
  while read -r pid ppid etimes args; do
    note=""
    if [ "$label" = translator ]; then
      if under "$pid" "task-pnit-translator.sh"; then note="under its task"
      elif [ "$(awk -v p="$ppid" '$1 == p { print $2 }' <<<"$ps_out")" = 1 ]; then note="ORPHANED: its task is gone (kill -TERM -- -$(ps -o pgid= -p "$pid" | tr -d ' '))"
      else note="not under its task (run by hand?)"; fi
    fi
    printf '  %-14s pid %-7s up %-9s %s\n' "$label" "$pid" "$(ago "$etimes")" "$note"
  done <<<"$rows"
}

# The Python processes (not their uv parents), so each run counts once.
show translator "$(awk '$4 ~ /python$/ && $5 == "-m" && $6 == "translator"' <<<"$ps_out")"
show "names build" "$(awk '$4 ~ /python$/ && $5 == "-m" && $6 == "enricher" && / --build-names/' <<<"$ps_out")"
show enrich "$(awk '$4 ~ /python$/ && $5 == "-m" && $6 == "enricher" && !/ --build-names| --names-report| --benchmark/' <<<"$ps_out")"
show pipeline "$(awk '$4 ~ /python$/ && $5 == "-m" && $6 == "enricher.pipeline"' <<<"$ps_out")"
show "pipeline task" "$(awk '$4 == "bash" && $5 ~ /task-pnit-pipeline\.sh$/' <<<"$ps_out")"

n=$(awk '$4 ~ /python$/ && $5 == "-m" && $6 == "translator"' <<<"$ps_out" | wc -l)
[ "$n" -gt 1 ] && echo "  NOTE: $n translators running; the task runs one."

# --------------------------------------------------------------------------- logs
section "Logs ($logs/<task>/latest.log)"
for task in task-pnit-pipeline task-pnit-translator; do
  log="$logs/$task/latest.log"
  if [ ! -e "$log" ]; then
    printf '  %-22s no log yet\n' "$task"
    continue
  fi
  started=$(sed -n "s/^run-logged.sh \[INFO\] START '[^']*' @ //p" "$log" | head -1)
  ended=$(sed -n "s/^run-logged.sh \[INFO\] END '[^']*' @ \(.*\)$/\1/p" "$log" | tail -1)
  printf '  %-22s started %s%s\n' "$task" "$started" "${ended:+, ended $ended}"
  if [ "$task" != task-pnit-translator ]; then
    grep -E '=== |The round fetched|in the last hour|failed; starting again' "$log" | tail -4 | sed 's/^/      /'
  else
    echo "      translated (in the kept logs): $(cat "$logs/$task"/*.log 2>/dev/null | grep -c ': translated (')"
    grep -E ' -> [a-zA-Z-]+: |=== ' "$log" | tail -3 | sed 's/^/      /'
  fi
done

# --------------------------------------------------------------------------- names tables
section "Names tables ($pnit/enricher/names)"
names_dir="${PNIT_NAMES_DIR:-$pnit/enricher/names}"
built=$(find "$names_dir" -maxdepth 1 -name '*.db' 2>/dev/null | wc -l)
size=$(du -sh "$names_dir" 2>/dev/null | cut -f1)
echo "  $built languages built (${size:-0}); \`./pnit enrich --names-report\` for each one's status"

# --------------------------------------------------------------------------- queues
$db || exit 0
section "Queues"
if [ -f "$here/deploymentrc-secrets.sh" ]; then
  # shellcheck disable=SC1091
  source "$here/deploymentrc-secrets.sh"
fi
if [ -z "${PNIT_FETCH_DATABASE_URL:-}${PNIT_APP_DATABASE_URL:-}" ]; then
  echo "  (no PNIT_FETCH_DATABASE_URL or PNIT_APP_DATABASE_URL: $here/deploymentrc-secrets.sh)"
  exit 0
fi
export PATH="$HOME/.local/bin:$PATH"
PNIT_REPO="$pnit" uv run --quiet --extra postgres --project "$pnit/enricher" python - <<'EOF'
import os, sys, time
sys.path.insert(0, os.environ["PNIT_REPO"])
import psycopg
from psycopg.rows import dict_row
from pnitlib.articles import TRANSLATION_CLAIM_TTL
from pnitlib.db import DB
from pnitlib.enrich import ENRICH_CLAIM_TTL, _enrich_waiting_sql


def one(db, sql, params=()):
    return next(iter(db.execute(sql, params).fetchone().values()))


def age(seconds):
    return "-" if seconds is None else f"{int(seconds) // 3600}h {int(seconds) % 3600 // 60}m" if seconds >= 3600 else f"{int(seconds) // 60}m"


now = int(time.time())
for label, var in (("fetch database", "PNIT_FETCH_DATABASE_URL"), ("production", "PNIT_APP_DATABASE_URL")):
    url = os.environ.get(var, "")
    if not url:
        print(f"  {label}: {var} isn't set")
        continue
    try:
        conn = psycopg.connect(url, row_factory=dict_row, connect_timeout=10)
    except Exception as e:  # noqa: BLE001
        print(f"  {label}: can't connect ({type(e).__name__})")
        continue
    conn.execute("SET SESSION CHARACTERISTICS AS TRANSACTION READ ONLY")
    db = DB(conn, postgres=True, target=label)
    cutoff = now - TRANSLATION_CLAIM_TTL
    waiting = one(db, "SELECT COUNT(*) FROM pnit_translation_queue WHERE error = '' AND (claimed_by = '' OR claimed_at < ?)", (cutoff,))
    claimed = one(db, "SELECT COUNT(*) FROM pnit_translation_queue WHERE error = '' AND claimed_by <> '' AND claimed_at >= ?", (cutoff,))
    failed = one(db, "SELECT COUNT(*) FROM pnit_translation_queue WHERE error <> ''")
    oldest = one(db, "SELECT MIN(requested_at) FROM pnit_translation_queue WHERE error = '' AND (claimed_by = '' OR claimed_at < ?)", (cutoff,))
    unenriched = one(db, "SELECT COUNT(*) FROM pnit_translations WHERE enriched_at = 0")
    enrich_waiting = one(db, f"SELECT COUNT(*) FROM pnit_documents d WHERE {_enrich_waiting_sql()}", (now - ENRICH_CLAIM_TTL,))
    enrich_claimed = one(db, "SELECT COUNT(*) FROM pnit_enrich_claims WHERE claimed_at >= ?", (now - ENRICH_CLAIM_TTL,))
    print(f"  {label}:")
    print(f"    translation queue      {waiting} waiting (oldest {age(now - oldest if oldest else None)}), {claimed} being translated, {failed} failed")
    print(f"    translations to enrich {unenriched}")
    print(f"    stories to enrich      {enrich_waiting} waiting, {enrich_claimed} being enriched")
    try:  # last: a database not yet migrated has no such table, and the failed query ends the transaction
        requests, oldest = one(db, "SELECT COUNT(*) FROM pnit_fetch_requests"), one(db, "SELECT MIN(requested_at) FROM pnit_fetch_requests")
        print(f"    fetch requests         {requests} waiting (oldest {age(now - oldest if oldest else None)})")
    except psycopg.Error:
        pass
    conn.close()
EOF

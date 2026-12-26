#!/usr/bin/env bash
# Mini framework for scheduled tasks: runs a command with its
# combined stdout/stderr teed to a per-run log file (so it's `tail -f`-able
# over SSH while the task is running), and prunes old runs for that task.
#
# USAGE: run-logged.sh [<task-name>] <command> [args...]
#        run-logged.sh --name <task-name> <command> [args...]
#
# <task-name> defaults to the basename of <command> with its extension
# stripped (e.g. `task-foo.sh` -> `task-foo`), so the common case is just:
#   run-logged.sh task-foo.sh
# A leading bare <task-name> is recognized as such (rather than as
# <command>) whenever it doesn't resolve to a runnable command/file and a
# second argument is present, e.g.:
#   run-logged.sh task-foo task-foo.sh
# Use --name explicitly whenever that heuristic could go wrong - e.g.
# <command> is `eval`, `bash`, or another interpreter/wrapper (which *do*
# resolve, so a leading name would otherwise be mistaken for the command).
#
# Requires $LOGS to be set (source deploymentrc.sh first, as every other
# task script here does).
#
# Logs land in:      $LOGS/tasks/<task-name>/<task-name>_<timestamp>.log
# Always-current symlink: $LOGS/tasks/<task-name>/latest.log
#   -> tail -f "$LOGS/tasks/<task-name>/latest.log" always follows whatever
#      ran most recently for that task, whether or not it's still running.
#
# Retention: keeps the newest $RUN_LOGGED_KEEP runs per task (default 20;
# override by exporting RUN_LOGGED_KEEP before calling, or per-call:
#   RUN_LOGGED_KEEP=5 run-logged.sh <command> [args...]
#
# Exit status is the wrapped command's exit status, unchanged - DSM's
# Task Scheduler still sees real success/failure.
#
# GOTCHA: a leading VAR=value (or brace-expanded VAR={a,b}=value) only works
# as an env-assignment prefix if the shell parses it as such BEFORE this
# script's "$@" runs it - which it won't, since "$@" is already-expanded
# argv, not re-parsed source text. Prefix the command with `eval` whenever
# it relies on a leading assignment, e.g.:
#   run-logged.sh --name my-task eval do_{video1,downloads}=true bash rsync-my-data.sh ...
#   run-logged.sh --name my-task eval do_test=true bash rsync-my-data.sh ...
set -o errexit
set -o pipefail
set -o nounset

script_file="$(basename "$0")"

if [[ -z "${LOGS:-}" ]]; then
  echo "$script_file [ERROR] Must set LOGS env var (source deploymentrc.sh first)" >&2
  exit 1
fi

usage="USAGE: $script_file [<task-name>] <command> [args...]"

task_name=""
if [[ "${1-}" == "--name" ]]; then
  if [[ $# -lt 3 ]]; then
    echo "$usage" >&2
    exit 2
  fi
  task_name="$2"
  shift 2
elif [[ $# -ge 2 ]] && ! command -v -- "$1" >/dev/null 2>&1; then
  # $1 isn't a runnable command/file, so treat it as a positional task-name.
  task_name="$1"
  shift
fi

if [[ $# -lt 1 ]]; then
  echo "$usage" >&2
  exit 2
fi

if [[ -z "$task_name" ]]; then
  base="$(basename "$1")"
  task_name="${base%.*}"
fi

# Keep directory/file names predictable no matter what's passed as task-name.
safe_name="$(printf '%s' "$task_name" | tr -c 'A-Za-z0-9_-' '_')"

RUN_LOGGED_KEEP="${RUN_LOGGED_KEEP:-20}"

logdir="$LOGS/tasks/$safe_name"
mkdir -p "$logdir"

timestamp="$(date +"%Y-%m-%d_%H-%M-%S")"
logfile="$logdir/${safe_name}_${timestamp}.log"

{
  echo "$script_file [INFO] START '$task_name' @ $(date -Iseconds 2>/dev/null || date)"
  echo "$script_file [INFO] Command: $*"
} > "$logfile"

# Point latest.log at the new file BEFORE running, so `tail -f latest.log`
# picks up this run immediately even if started mid-run.
ln -sfn "$(basename "$logfile")" "$logdir/latest.log"

echo "$script_file [INFO] Logging '$task_name' to $logfile" >&2

# Run with errexit off so a non-zero exit from the wrapped command doesn't
# abort this wrapper before we capture its real exit code and write the
# END marker / prune old logs.
set +o errexit
"$@" 2>&1 | tee -a "$logfile"
rc="${PIPESTATUS[0]}"
set -o errexit

echo "$script_file [INFO] END '$task_name' @ $(date -Iseconds 2>/dev/null || date) exit=$rc" >> "$logfile"

# --- prune old runs for this task, keep the newest RUN_LOGGED_KEEP ---
old_logs=()
while IFS= read -r f; do
  old_logs+=("$f")
done < <(ls -1t "$logdir/${safe_name}"_*.log 2>/dev/null | tail -n "+$((RUN_LOGGED_KEEP + 1))")

if [[ ${#old_logs[@]} -gt 0 ]]; then
  echo "$script_file [INFO] Pruning ${#old_logs[@]} old log(s) for '$task_name' (keeping $RUN_LOGGED_KEEP)" >&2
  rm -f -- "${old_logs[@]}"
fi

exit "$rc"

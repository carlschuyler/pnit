#!/usr/bin/env bash
# The one command a worker machine's scheduled task runs (Windows Task Scheduler, through wsl.exe; see README.md):
# sources deploymentrc.sh and deploymentrc-secrets.sh, then runs the task under run-logged.sh, so each
# run gets a log in $LOGS/tasks/<task>/ (latest.log follows the newest).
#
#   run-task.sh task-pnit-pipeline.sh
set -euo pipefail

here="$(cd "$(dirname "$0")" && pwd)"
source "$here/deploymentrc.sh"
if [ ! -f "$here/deploymentrc-secrets.sh" ]; then
  echo "$(basename "$0") [ERROR] Missing $here/deploymentrc-secrets.sh" >&2
  exit 1
fi
source "$here/deploymentrc-secrets.sh"

exec run-logged.sh "$@"

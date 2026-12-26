# Sourced by run-task.sh before every worker's scheduled task. Secrets go in deploymentrc-secrets.sh (git-ignored,
# chmod 600).
export LOGS="$HOME/logs"
# This directory (the task scripts and run-logged.sh), and uv.
export PATH="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd):$HOME/.local/bin:$PATH"

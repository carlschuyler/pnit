# Worker task scripts

Scheduled tasks on the worker machine (Windows + WSL). Windows Task Scheduler runs, through `wsl.exe`,
the one command `run-task.sh <task-script>`: it sources `deploymentrc.sh` and `deploymentrc-secrets.sh` and
runs the task under `run-logged.sh` (a per-run log, and pruning). The task scripts are here too:
`task-pnit-pipeline.sh` and `task-pnit-translator.sh`, each run in the pnit checkout they're in.
(A systemd timer in WSL wouldn't do: WSL shuts down when nothing's using it.)

Logs: `~/logs/tasks/<task>/`; `tail -f ~/logs/tasks/<task>/latest.log`.

Status: `worker-status.sh` (`--no-db` skips the queues): the tasks' last and next runs, what's running
(a translator left without its task is flagged), the end of each log, both databases' queues (read-only)
and the names tables.

## Set up

1. `local-settings.ps1` here (git-ignored): your WSL user, the checkout's path in WSL, and optionally
   the distro and the Task Scheduler folder (default `\pnit\`). `settings.ps1` has an example.
2. `deploymentrc-secrets.sh` (git-ignored, `chmod 600`): the `export`s the tasks need. For pnit:
   `GUARDIAN_API_KEY`, `NYT_API_KEY`, `APIFY_API_TOKEN`, `PNIT_FETCH_DATABASE_URL`, `PNIT_APP_DATABASE_URL`
   (literal values: the shell's own variables aren't set here).
3. Register the Windows tasks, from PowerShell as your own Windows account (each asks for the password):
   `powershell -ExecutionPolicy Bypass -File \\wsl.localhost\<distro>\<checkout>\worker-task-scripts\register-task-pnit-pipeline.ps1`,
   and the same with `register-task-pnit-translator.ps1` (each also starts its task).

## Tasks

| Windows task | Runs | When |
|--------------|------|------|
| `\pnit\task-pnit-pipeline` | `run-task.sh task-pnit-pipeline.sh` (`pnit pipeline`: every feed fetched once an hour, a fetch asked for on the site at once; stories enriched as they're stored; copied to production every 5 minutes; started again if it exits) | At boot, logged on or not; no time limit |
| `\pnit\task-pnit-translator` | `run-task.sh task-pnit-translator.sh` (pnit's translator, `--forever`, started again if it exits) | At boot, logged on or not; no time limit |

Ending a task (`Stop-ScheduledTask`, or End in Task Scheduler) kills its `wsl.exe`, and WSL sends its side a
hangup (SIGHUP): the translator and the pipeline's enricher give their claims back to the queue before they stop.

Restarting them (e.g. after `git pull` in the checkout, so they run the new code): every
`task-pnit-*` task in the tasks' folder, or only those named, each stopped (the translator and the
pipeline's enricher give their claims back), waited for, and started again; one the checkout defines (its `register-task-*.ps1`) but that isn't registered yet
is registered and started instead (it asks for the password):
`powershell -ExecutionPolicy Bypass -File \\wsl.localhost\<distro>\<checkout>\worker-task-scripts\restart-tasks.ps1`
(`… restart-tasks.ps1 task-pnit-translator` for one).

By hand: `Start-ScheduledTask -TaskPath '\pnit\' -TaskName 'task-pnit-pipeline'`, or in WSL
`<checkout>/worker-task-scripts/run-task.sh task-pnit-pipeline.sh`. Each task's log grows while it runs (pruned
only when a run ends).

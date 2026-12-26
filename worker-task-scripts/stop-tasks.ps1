# Stops pnit's background tasks on the worker machine: every Windows Task Scheduler task in
# $TaskFolder (settings.ps1) whose name
# starts task-pnit- (the pipeline and the translator, and any added later), or only those named.
# Each is stopped (which hangs up its WSL side, so the translator and the enricher give their claims
# back) and waited for until it's no longer running. They stay stopped until restart-tasks.ps1 (or a
# reboot: they start at startup). Run from PowerShell as your own Windows account:
#
#   powershell -ExecutionPolicy Bypass -File \\wsl.localhost\<distro>\<checkout>\worker-task-scripts\stop-tasks.ps1
#   ... stop-tasks.ps1 task-pnit-translator      # only that one (several: comma-separated)

param(
    [string[]]$Name = @(),           # task names; none: every one of this app's
    [string]$TaskPath = '',          # default: settings.ps1's $TaskFolder
    [int]$TimeoutSeconds = 120       # how long to wait for one to stop
)

$ErrorActionPreference = 'Stop'
. (Join-Path $PSScriptRoot 'settings.ps1')
if (-not $TaskPath) { $TaskPath = $TaskFolder }

$prefix = 'task-pnit-'  # this app's tasks
$names = @(Get-ScheduledTask -TaskPath $TaskPath -ErrorAction SilentlyContinue |
    Where-Object { $_.TaskName -like "$prefix*" } | ForEach-Object { $_.TaskName })
if ($Name.Count -gt 0) {
    $missing = $Name | Where-Object { $_ -notin $names }
    if ($missing) { throw "No such $prefix* task in ${TaskPath}: $($missing -join ', ')" }
    $names = @($names | Where-Object { $_ -in $Name })
}
if ($names.Count -eq 0) { throw "No $prefix* tasks in $TaskPath" }

foreach ($n in $names) {
    $label = "$TaskPath$n"
    if ((Get-ScheduledTask -TaskPath $TaskPath -TaskName $n).State -eq 'Running') {
        Write-Host "Stopping $label"
        Stop-ScheduledTask -TaskPath $TaskPath -TaskName $n
        $deadline = (Get-Date).AddSeconds($TimeoutSeconds)
        while ((Get-ScheduledTask -TaskPath $TaskPath -TaskName $n).State -eq 'Running') {
            if ((Get-Date) -gt $deadline) { throw "$label still running after ${TimeoutSeconds}s" }
            Start-Sleep -Seconds 1
        }
    }
    Write-Host "Stopped  $label ($((Get-ScheduledTask -TaskPath $TaskPath -TaskName $n).State))"
}

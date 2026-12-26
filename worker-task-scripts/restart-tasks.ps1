# Restarts pnit's background tasks on the worker machine: every Windows Task Scheduler task in
# $TaskFolder (settings.ps1) whose
# name starts task-pnit- (the pipeline and the translator, and any added later), or only those
# named. Each is stopped (which hangs up its WSL side, so the translator and the enricher give
# their claims back), waited for until it's no longer running, then started again. One this checkout defines (register-<task>.ps1 here) that isn't registered
# yet is registered and started instead. E.g. after
# `git pull` in the checkout, so they run the new code. Run from PowerShell as your own Windows
# account:
#
#   powershell -ExecutionPolicy Bypass -File \\wsl.localhost\<distro>\<checkout>\worker-task-scripts\restart-tasks.ps1
#   ... restart-tasks.ps1 task-pnit-translator      # only that one (several: comma-separated)

param(
    [string[]]$Name = @(),           # task names; none: every one of this app's
    [string]$TaskPath = '',          # default: settings.ps1's $TaskFolder
    [int]$TimeoutSeconds = 120       # how long to wait for one to stop
)

$ErrorActionPreference = 'Stop'
. (Join-Path $PSScriptRoot 'settings.ps1')
if (-not $TaskPath) { $TaskPath = $TaskFolder }

$prefix = 'task-pnit-'  # this app's tasks
# This app's tasks: those registered, and those this checkout defines (a register-<task>.ps1
# beside this script) but that aren't registered yet, e.g. one new in the code just pulled.
$registered = @(Get-ScheduledTask -TaskPath $TaskPath -ErrorAction SilentlyContinue |
    Where-Object { $_.TaskName -like "$prefix*" } | ForEach-Object { $_.TaskName })
$defined = @(Get-ChildItem -Path $PSScriptRoot -Filter "register-$prefix*.ps1" |
    ForEach-Object { $_.BaseName -replace '^register-', '' })
$names = @($registered + $defined | Sort-Object -Unique)
if ($Name.Count -gt 0) {
    $missing = $Name | Where-Object { $_ -notin $names }
    if ($missing) { throw "No such $prefix* task in ${TaskPath} or this checkout: $($missing -join ', ')" }
    $names = @($names | Where-Object { $_ -in $Name })
}
if ($names.Count -eq 0) { throw "No $prefix* tasks in $TaskPath or this checkout" }

foreach ($n in $names) {
    $label = "$TaskPath$n"
    if ($n -notin $registered) {
        # Not registered yet: its register script registers it and starts it (asks for the password).
        Write-Host "Registering $label (new)"
        & (Join-Path $PSScriptRoot "register-$n.ps1")
        continue
    }
    if ((Get-ScheduledTask -TaskPath $TaskPath -TaskName $n).State -eq 'Running') {
        Write-Host "Stopping $label"
        Stop-ScheduledTask -TaskPath $TaskPath -TaskName $n
        $deadline = (Get-Date).AddSeconds($TimeoutSeconds)
        while ((Get-ScheduledTask -TaskPath $TaskPath -TaskName $n).State -eq 'Running') {
            if ((Get-Date) -gt $deadline) { throw "$label still running after ${TimeoutSeconds}s" }
            Start-Sleep -Seconds 1
        }
    }
    Start-ScheduledTask -TaskPath $TaskPath -TaskName $n
    Write-Host "Started  $label ($((Get-ScheduledTask -TaskPath $TaskPath -TaskName $n).State))"
}

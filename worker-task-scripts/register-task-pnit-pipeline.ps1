# Registers (or replaces) the worker machine's Windows Task Scheduler task for pnit's pipeline (fetch, enrich and copy to
# production, for good), kept running: started at boot, whether or not anyone is logged on, with no time limit. It
# runs run-task.sh task-pnit-pipeline.sh in WSL, as $WslUser (settings.ps1); that script starts the pipeline again whenever it
# exits. Ending the task (or Windows shutting down) hangs up WSL's side, and the enricher gives its claims back to
# the queue before it stops. Run from PowerShell as your own Windows account (WSL distros are per user); it asks for
# that account's password, which Task Scheduler stores so the task can run while logged off (a Microsoft account's
# password, not the PIN). It also starts the task, so you needn't reboot:
#
#   powershell -ExecutionPolicy Bypass -File \\wsl.localhost\<distro>\<checkout>\worker-task-scripts\register-task-pnit-pipeline.ps1
#
# This replaces the hourly task of the same name: registering it again changes its trigger to at-boot.

$ErrorActionPreference = 'Stop'
. (Join-Path $PSScriptRoot 'settings.ps1')  # $Distro, $WslUser, $Checkout, $TaskFolder

$taskName = 'task-pnit-pipeline'
$taskPath = $TaskFolder
$wslArgs  = "-d $Distro -u $WslUser -- $Checkout/worker-task-scripts/run-task.sh task-pnit-pipeline.sh"

$action = New-ScheduledTaskAction -Execute "$env:SystemRoot\System32\wsl.exe" -Argument $wslArgs
$trigger = New-ScheduledTaskTrigger -AtStartup

# One at a time; no time limit (the default stops a task after 3 days).
$settings = New-ScheduledTaskSettingsSet -MultipleInstances IgnoreNew -ExecutionTimeLimit ([TimeSpan]::Zero) `
    -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries

$user = "$env:USERDOMAIN\$env:USERNAME"
$cred = Get-Credential -UserName $user -Message "Password for $user (stored by Task Scheduler, to run while logged off)"

Register-ScheduledTask -TaskName $taskName -TaskPath $taskPath -Action $action -Trigger $trigger -Settings $settings `
    -User $user -Password $cred.GetNetworkCredential().Password -RunLevel Limited -Force |
    Select-Object TaskPath, TaskName, State

Start-ScheduledTask -TaskPath $taskPath -TaskName $taskName
Write-Host "Started. Stop it: Stop-ScheduledTask -TaskPath '$taskPath' -TaskName '$taskName'"

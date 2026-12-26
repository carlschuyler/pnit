# Where the tasks run, for the register-task-*.ps1 scripts, restart-tasks.ps1 and stop-tasks.ps1
# (worker-status.sh reads $TaskFolder too). Set your values in local-settings.ps1 beside this file
# (git-ignored), e.g.:
#
#   $WslUser    = 'you'                   # your Linux user in WSL
#   $Checkout   = '/home/you/pnit'        # the pnit checkout, in WSL
#   $Distro     = 'Ubuntu'                # the WSL distro (default Ubuntu)
#   $TaskFolder = '\pnit\'                # the Task Scheduler folder for the tasks (default \pnit\)

$Distro     = 'Ubuntu'
$WslUser    = $null
$Checkout   = $null
$TaskFolder = '\pnit\'

$localSettings = Join-Path $PSScriptRoot 'local-settings.ps1'
if (Test-Path $localSettings) { . $localSettings }
if (-not $WslUser -or -not $Checkout) {
    throw "Set `$WslUser and `$Checkout in $localSettings (see settings.ps1)"
}

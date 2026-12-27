# Restarts Argus: checks a new copy could start, stops the old one cleanly, waits until its window
# has really gone, then starts it again.
#
#     powershell -ExecutionPolicy Bypass -File tools\restart-argus.ps1
#     powershell -ExecutionPolicy Bypass -File tools\restart-argus.ps1 -Force     (skip the check)
#
# The check comes first because a copy that is running keeps working when something on the PC changes
# under it, and a new copy may not. Windows Smart App Control once began blocking a Python file
# it had allowed the day before. Stopping a working copy to find the new one cannot start would leave
# nothing running.
#
# The wait matters too. Task Scheduler ignores a start request while the old copy is still closing, so
# starting too soon leaves nothing running (this has happened, for about a minute).

param([switch]$Force)

$root = Split-Path -Parent $PSScriptRoot
$python = Join-Path $root ".venv\Scripts\python.exe"
$task = "Argus Clips"

if (-not $Force) {
    Push-Location $root
    try {
        $report = & $python -m argus check
        $checkFailed = $LASTEXITCODE -ne 0
    } finally {
        Pop-Location
    }
    if ($checkFailed) {
        Write-Host "Argus was NOT restarted: a new copy would not start. The copy that is running has been left alone."
        $report | Where-Object { $_ -match '^PROBLEM' } | ForEach-Object { Write-Host "  $_" }
        Write-Host "Fix that first. To restart anyway, add -Force."
        exit 1
    }
}

Push-Location $root
try {
    & $python -m argus stop
} finally {
    Pop-Location
}

$deadline = (Get-Date).AddSeconds(60)
while ((Get-ScheduledTask -TaskName $task).State -ne "Ready" -and (Get-Date) -lt $deadline) {
    Start-Sleep -Milliseconds 500
}
if ((Get-ScheduledTask -TaskName $task).State -ne "Ready") {
    Write-Host "The old copy has not finished closing. Close the 'Argus Clips' window, then run this again."
    exit 1
}

Start-ScheduledTask -TaskName $task
Start-Sleep -Seconds 3
$state = (Get-ScheduledTask -TaskName $task).State
if ($state -eq "Running") {
    Write-Host "Argus is starting. Give it half a minute, then check:  .venv\Scripts\python.exe -m argus status"
    exit 0
}
Write-Host "Argus did not start (Task Scheduler says: $state). Run:  .venv\Scripts\python.exe -m argus check"
exit 1

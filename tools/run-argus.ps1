# Keeps Argus running in its own window.
#
# Starts Argus, and starts it again if it stops by itself (a crash). It does not restart Argus
# when it was stopped on purpose:
#     .venv\Scripts\python.exe -m argus stop      stops it cleanly from any window
#     Ctrl+C in this window                       also stops it
#     closing this window                         stops it at once
#
# Windows starts this script when you log in (Task Scheduler, task name "Argus Clips").
# To start it by hand: open Task Scheduler and run that task, or run this file with PowerShell.

$root = Split-Path -Parent $PSScriptRoot
Set-Location $root
$Host.UI.RawUI.WindowTitle = "Argus Clips"
$python = Join-Path $root ".venv\Scripts\python.exe"

if (-not (Test-Path $python)) {
    Write-Host "Cannot find $python. Argus was not started."
    Read-Host "Press Enter to close"
    exit 1
}

$quickFailures = 0
while ($true) {
    $started = Get-Date
    & $python -m argus run
    $code = $LASTEXITCODE
    if ($code -eq 0) {
        Write-Host ("{0:HH:mm:ss}  Argus was stopped on purpose. Not starting it again." -f (Get-Date))
        break
    }
    # A run that dies within a minute is a start-up problem (bad settings, a missing tool),
    # and restarting forever would not fix it.
    if (((Get-Date) - $started).TotalSeconds -lt 60) { $quickFailures++ } else { $quickFailures = 0 }
    if ($quickFailures -ge 5) {
        Write-Host ""
        Write-Host "Argus failed to start five times in a row, so this has given up."
        Write-Host "Run this to see what is wrong:  .venv\Scripts\python.exe -m argus check"
        Read-Host "Press Enter to close"
        exit 1
    }
    $wait = [Math]::Min(60, 10 * $quickFailures + 5)
    Write-Host ("{0:HH:mm:ss}  Argus stopped unexpectedly (exit code {1}). Starting it again in {2} seconds." -f (Get-Date), $code, $wait)
    Start-Sleep -Seconds $wait
}

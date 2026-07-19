# .claude/skills/mitm-lab-admin/scripts/stop-tunnel.ps1
# Kills the tunnel started by start-tunnel.ps1 and verifies it's
# actually gone rather than assuming the kill succeeded.

$ErrorActionPreference = "Stop"
$PidFile = Join-Path $env:TEMP "mitm-lab-admin-tunnel.pid"

if (-not (Test-Path $PidFile)) {
    Write-Host "No tunnel PID file found -- nothing to stop."
    exit 0
}

$tunnelPid = Get-Content $PidFile -Raw
$proc = Get-Process -Id $tunnelPid -ErrorAction SilentlyContinue
if ($proc) {
    Stop-Process -Id $tunnelPid -Force -ErrorAction SilentlyContinue
    Start-Sleep -Seconds 1
}

Remove-Item $PidFile -Force -ErrorAction SilentlyContinue

$stillRunning = Get-Process -Id $tunnelPid -ErrorAction SilentlyContinue
if ($stillRunning) {
    Write-Host "FAILED: process $tunnelPid is still running after Stop-Process."
    exit 1
} else {
    Write-Host "Tunnel stopped and confirmed gone."
}

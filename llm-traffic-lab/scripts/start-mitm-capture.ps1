# scripts/start-mitm-capture.ps1
# Loads .mitm-lab/connection.env into process environment variables and
# launches mitmdump in local-capture mode. Meant to be invoked directly
# for a manual run, or as the action of a persistent Scheduled Task (see
# docs/superpowers/specs/2026-07-13-endpoint-deployment-design.md). Not
# interactive: assumes connection.env already exists (setup-local-capture.ps1
# or the equivalent skill install step writes it).

$ErrorActionPreference = "Stop"
$repoRoot = Split-Path -Parent $PSScriptRoot
$configPath = Join-Path $repoRoot ".mitm-lab\connection.env"

if (-not (Test-Path $configPath)) {
    throw "$configPath not found -- run setup-local-capture.ps1 first."
}

Get-Content $configPath | ForEach-Object {
    if ($_ -match '^([^=]+)=(.*)$') {
        Set-Item -Path ("env:" + $Matches[1]) -Value $Matches[2]
    }
}

$mitmdump = Join-Path $repoRoot "mitmproxy\.venv\Scripts\mitmdump.exe"
$addon = Join-Path $repoRoot "mitmproxy\addon.py"

Set-Location $repoRoot
& $mitmdump --mode "local:Claude,claude.exe" -s $addon

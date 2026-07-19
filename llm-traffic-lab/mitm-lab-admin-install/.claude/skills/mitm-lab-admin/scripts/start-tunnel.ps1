# .claude/skills/mitm-lab-admin/scripts/start-tunnel.ps1
# Opens a detached SSH tunnel forwarding localhost:15432 to the VM's
# Postgres. Not persistent across reboot/logout by design -- open a
# fresh one each session. See
# docs/superpowers/specs/2026-07-19-mitm-lab-admin-design.md.

$ErrorActionPreference = "Stop"

$BundleRoot = Split-Path -Parent (Split-Path -Parent (Split-Path -Parent (Split-Path -Parent $PSScriptRoot)))  # .../mitm-lab-admin-install
$ConfigPath = Join-Path $BundleRoot "admin-config.env"
$KeyPath = Join-Path $env:USERPROFILE ".ssh\mitm_lab_admin_ed25519"
$PidFile = Join-Path $env:TEMP "mitm-lab-admin-tunnel.pid"
$LocalPort = 15432

if (-not (Test-Path $ConfigPath)) {
    throw "$ConfigPath not found -- this script must be run from the downloaded bundle location."
}
if (-not (Test-Path $KeyPath)) {
    throw "No SSH key found at $KeyPath -- run setup-connection.ps1 first."
}

$config = Get-Content $ConfigPath -Raw
$vmHost = [regex]::Match($config, '(?m)^VM_HOST=(.+)$').Groups[1].Value.Trim()
$sshPort = [regex]::Match($config, '(?m)^SSH_PORT=(.+)$').Groups[1].Value.Trim()
$sshUser = [regex]::Match($config, '(?m)^SSH_USER=(.+)$').Groups[1].Value.Trim()
$pgPort = [regex]::Match($config, '(?m)^PG_PORT=(.+)$').Groups[1].Value.Trim()
if (-not ($vmHost -and $sshPort -and $sshUser -and $pgPort)) {
    throw "$ConfigPath is missing VM_HOST, SSH_PORT, SSH_USER, or PG_PORT."
}

if (Test-Path $PidFile) {
    $existingPid = Get-Content $PidFile -Raw
    $proc = Get-Process -Id $existingPid -ErrorAction SilentlyContinue
    if ($proc) {
        Write-Host "Tunnel already running (PID $existingPid) -- skipping."
        Write-Host "Tunnel up: localhost:$LocalPort -> ${vmHost}:$pgPort"
        return
    } else {
        Remove-Item $PidFile -Force
    }
}

$sshArgs = @(
    "-N",
    "-L", "${LocalPort}:localhost:${pgPort}",
    "-p", $sshPort,
    "-i", "`"$KeyPath`"",
    "-o", "StrictHostKeyChecking=accept-new",
    "${sshUser}@${vmHost}"
)
# Note: -i's value is wrapped in explicit literal quotes above because
# Start-Process's array-form -ArgumentList (Windows PowerShell 5.1) does
# NOT auto-quote array elements containing spaces -- it just joins them
# with a space. Without this, a key path under a user profile with a
# space in it (e.g. "C:\Users\Jane Doe\...") silently splits into two
# broken argv tokens and ssh fails with "Could not resolve hostname".
# Discovered via live testing against the real VM (Task 5).
$proc = Start-Process -FilePath "ssh" -ArgumentList $sshArgs -WindowStyle Hidden -PassThru
Start-Sleep -Seconds 2

if ($proc.HasExited) {
    throw "SSH tunnel process exited immediately (exit code $($proc.ExitCode)) -- run the same ssh command manually to see the real error: ssh $($sshArgs -join ' ')"
}

$proc.Id | Set-Content -Path $PidFile -NoNewline
Write-Host "Tunnel up: localhost:$LocalPort -> ${vmHost}:$pgPort (PID $($proc.Id))"

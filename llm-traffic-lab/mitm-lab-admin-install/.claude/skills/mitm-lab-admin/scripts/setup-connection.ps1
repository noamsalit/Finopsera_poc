# .claude/skills/mitm-lab-admin/scripts/setup-connection.ps1
# Copies this skill to ~/.claude/skills/mitm-lab-admin (so it's available
# in any future Claude Code session without needing the downloaded bundle
# to still exist), then generates an SSH keypair for connecting to the
# mitm-lab read-only database, if one doesn't already exist. Never reads
# or prints the private key's contents -- only ever references it by
# path. Prints the PUBLIC key for the user to send to the lab admin. See
# docs/superpowers/specs/2026-07-19-mitm-lab-admin-design.md.

$ErrorActionPreference = "Stop"

# .../mitm-lab-admin-install/.claude/skills/mitm-lab-admin (this script's
# own containing skill directory) -- one level up from scripts/.
$SkillSourceDir = Split-Path -Parent $PSScriptRoot
$InstallDir = Join-Path $env:USERPROFILE ".claude\skills\mitm-lab-admin"

Write-Host "Copying skill to $InstallDir ..."
New-Item -ItemType Directory -Force -Path $InstallDir | Out-Null
Copy-Item -Path (Join-Path $SkillSourceDir "*") -Destination $InstallDir -Recurse -Force

$KeyPath = Join-Path $env:USERPROFILE ".ssh\mitm_lab_admin_ed25519"
$PubKeyPath = "$KeyPath.pub"

if (Test-Path $KeyPath) {
    Write-Host "SSH key already exists at $KeyPath -- skipping generation."
} else {
    Write-Host "Generating a new SSH keypair at $KeyPath (no passphrase -- this authenticates an unattended tunnel, and the private key never leaving this machine is the actual security boundary, not a passphrase on top of it)..."
    $sshDir = Split-Path -Parent $KeyPath
    New-Item -ItemType Directory -Force -Path $sshDir | Out-Null
    & ssh-keygen -t ed25519 -f $KeyPath -N '""' -q
    if (-not (Test-Path $KeyPath)) {
        throw "ssh-keygen did not produce a key at $KeyPath -- check that 'ssh-keygen' is on PATH (it ships with Windows' built-in OpenSSH client, Settings > Optional Features if missing)."
    }
}

Write-Host ""
Write-Host "Your PUBLIC key (safe to share -- send this to the lab admin):"
Write-Host "----------------------------------------------------------------"
Get-Content $PubKeyPath
Write-Host "----------------------------------------------------------------"
Write-Host ""
Write-Host "Send the block above to the lab admin (Slack, email, whatever)."
Write-Host "Wait for them to confirm your access is granted before running start-tunnel."

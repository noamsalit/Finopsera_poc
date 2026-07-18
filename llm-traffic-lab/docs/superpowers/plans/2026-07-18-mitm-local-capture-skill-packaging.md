# mitm-local-capture Skill Packaging Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Package the already-validated local mitm capture mechanism into a self-service, Google-Drive-distributable Claude Code skill (`mitm-local-capture`) that a non-technical colleague installs by unzipping a folder and telling their agent "install this."

**Architecture:** A single distribution bundle (`mitm-local-capture-install/`) contains a `.claude/skills/mitm-local-capture/` skill directory (SKILL.md + the proven `mitmproxy/addon.py` + `ingest_client.py` + OS-specific install/uninstall scripts) plus an admin-prefilled `install-config.env` and the pinned public ingest API cert. `install.ps1`/`install.sh` copy the skill to `~/.claude/skills/mitm-local-capture`, set up a venv, trust the mitm CA, write local config, register OS-native persistence (Scheduled Task / LaunchAgent), and verify with a real fresh-process round-trip. Both scripts are idempotent — re-running a healthy install skips straight to verification.

**Tech Stack:** Python 3 + mitmproxy (existing `mitmproxy/` code, unchanged), PowerShell 5.1+ (Windows), bash (macOS), Windows Task Scheduler, macOS launchd.

## Global Constraints

- Target agent is Claude Code only (CLI or desktop app) — no Cowork/Chat-only support. Verified: neither has genuine local shell/OS access. (spec: "Target agent: Claude Code only")
- Distribution is a single Google Drive folder, zipped for download — one bundle, OS branching happens at script-selection time inside it, not as two separate downloads.
- One shared ingest token for all `mitm-local-capture` users — no per-user token/SSH-key provisioning (out of scope per spec).
- No mitm CA is pre-shared — each install generates its own local CA on first `mitmdump` run. Only the ingest API's public cert and the shared bearer token are distributed secrets, and both are treated as low-sensitivity (public cert, bearer token — not a private key).
- Windows is the primary, verified-mechanism track — every OS call the Windows script makes (`Import-Certificate` into `Cert:\CurrentUser\Root`, `[Environment]::SetEnvironmentVariable(...,"User")`, `Register-ScheduledTask` with `AtLogOn`/`Highest`) has already been run and confirmed working on this machine this session.
- **macOS is design-only, unverified.** Per explicit user decision (2026-07-18): implement `install.sh`/`uninstall.sh` fully per spec, but do not mark any macOS task "done" on the basis of code review alone — Task 8 is a dedicated real-Mac-hardware verification gate, independently blockable/deferrable from the Windows track.
- Linux is explicitly out of scope (spec: "Linux support — Windows and macOS only").
- **Secret handling**: never print the real ingest token to a transcript or commit it to git. Reuse this project's established pattern — read/write the token via a script that never echoes it to stdout, matching how `.mitm-lab/connection.env` and the VM's `/opt/finops-mitm-lab/.env` were populated in the remote-deployment work.
- **Spec gap being filled by this plan**: the spec's package listing (lines 46-58 of the design doc) does not list `mitmproxy/addon.py`/`ingest_client.py`/`requirements.txt` as bundled files, but the install scripts cannot function without the actual capture code. Task 1 adds these as bundled files, copied verbatim from the already-proven `mitmproxy/` directory.

---

## File Structure

New top-level directory in this repo, which is the distributable bundle itself (zip this whole directory for Google Drive):

```
mitm-local-capture-install/
  README.md                              -- end-user quick-start ("say install this")
  install-config.env                     -- admin-prefilled template (host/port real, token placeholder)
  ingest-api-cert.pem                    -- copy of ingest-api-remote/certs/ingest-api-cert.pem (public, low-sensitivity)
  .claude/skills/mitm-local-capture/
    SKILL.md                             -- Claude Code skill entry point
    mitmproxy/
      addon.py                           -- copy of mitmproxy/addon.py (unchanged)
      ingest_client.py                   -- copy of mitmproxy/ingest_client.py (unchanged)
      requirements.txt                   -- copy of mitmproxy/requirements.txt (unchanged)
    scripts/
      install.ps1                        -- Windows installer, idempotent
      install.sh                         -- macOS installer, idempotent, UNVERIFIED until Task 8
      uninstall.ps1                       -- Windows uninstaller, verifies removal
      uninstall.sh                        -- macOS uninstaller, verifies removal, UNVERIFIED until Task 8
```

- `README.md`, `install-config.env` (template), `ingest-api-cert.pem`, and the whole `.claude/skills/mitm-local-capture/` tree are all safe to commit — no real secret lives in any of them (the token in `install-config.env` stays a placeholder in git; the real value is filled in locally, uncommitted, immediately before zipping for distribution — see Task 2).
- Each colleague's install copies `.claude/skills/mitm-local-capture/` to `~/.claude/skills/mitm-local-capture` (Windows: `$env:USERPROFILE\.claude\skills\mitm-local-capture`; macOS: `$HOME/.claude/skills/mitm-local-capture`), where it becomes a normal, permanently-available Claude Code skill.

---

### Task 1: Distribution bundle scaffold — SKILL.md, README, bundled capture code

**Files:**
- Create: `mitm-local-capture-install/.claude/skills/mitm-local-capture/SKILL.md`
- Create: `mitm-local-capture-install/.claude/skills/mitm-local-capture/mitmproxy/addon.py` (copy of `mitmproxy/addon.py`)
- Create: `mitm-local-capture-install/.claude/skills/mitm-local-capture/mitmproxy/ingest_client.py` (copy of `mitmproxy/ingest_client.py`)
- Create: `mitm-local-capture-install/.claude/skills/mitm-local-capture/mitmproxy/requirements.txt` (copy of `mitmproxy/requirements.txt`)
- Create: `mitm-local-capture-install/README.md`

**Interfaces:**
- Produces: the skill directory layout every later task's install/uninstall scripts assume exists at `$SkillSourceDir` / `$SKILL_SOURCE_DIR` (defined in Task 3/6 as `<bundle root>/.claude/skills/mitm-local-capture`).
- Produces: `mitmproxy/addon.py` and `mitmproxy/ingest_client.py` — unmodified copies; their env var contract (`INGEST_URL`, `INGEST_TOKEN`, `INGEST_API_CERT`, `HOST_FILTER`, `REDACT_SECRETS`) is what Task 3/6's config-writing steps must satisfy.

- [ ] **Step 1: Create the bundle directory structure and copy the proven capture code verbatim**

```powershell
New-Item -ItemType Directory -Force -Path "mitm-local-capture-install\.claude\skills\mitm-local-capture\mitmproxy" | Out-Null
New-Item -ItemType Directory -Force -Path "mitm-local-capture-install\.claude\skills\mitm-local-capture\scripts" | Out-Null
Copy-Item "mitmproxy\addon.py" "mitm-local-capture-install\.claude\skills\mitm-local-capture\mitmproxy\addon.py"
Copy-Item "mitmproxy\ingest_client.py" "mitm-local-capture-install\.claude\skills\mitm-local-capture\mitmproxy\ingest_client.py"
Copy-Item "mitmproxy\requirements.txt" "mitm-local-capture-install\.claude\skills\mitm-local-capture\mitmproxy\requirements.txt"
```

- [ ] **Step 2: Verify the copies are byte-identical to source**

Run: `Compare-Object (Get-Content mitmproxy\addon.py) (Get-Content mitm-local-capture-install\.claude\skills\mitm-local-capture\mitmproxy\addon.py)`
Expected: no output (empty diff) for `addon.py`; repeat for `ingest_client.py` and `requirements.txt`.

- [ ] **Step 3: Write `SKILL.md`**

```markdown
---
name: mitm-local-capture
description: Install, repair, or uninstall local Claude traffic capture (mitm interception + shipping to the shared ingest API). Use when the user says "install this" after opening this bundle, or asks to check, repair, or uninstall mitm capture.
---

# mitm-local-capture

Captures this machine's Claude Code / Claude Desktop API traffic via local
OS-level interception (mitmproxy `--mode local`) and ships it to a shared
ingest API over HTTPS. See `mitmproxy/addon.py` and `mitmproxy/ingest_client.py`
in this skill for the capture logic itself — both are unmodified copies of
the project's proven capture code.

## Install

Detect the OS and run the matching script from this skill's `scripts/`
directory, run from the **downloaded bundle location** (not the copied
`~/.claude/skills/...` location — that copy is made by the script itself):

- Windows: `powershell -ExecutionPolicy Bypass -File scripts\install.ps1`
- macOS: `bash scripts/install.sh`

Both scripts are idempotent — safe to re-run. On success they print
`PASS: capture verified` with a raw ingest id. On failure they print the
exact next step (e.g. "approve the UAC prompt", "approve the Network
Extension in System Settings").

**Windows**: expect one UAC prompt (WinDivert driver access) the first
time capture starts. Click "Yes" once.
**macOS**: expect a System Settings -> Network approval prompt for a
Network Extension the first time capture starts.

## Repair

Re-run the same install script. An already-healthy install (venv +
config + auto-start entry all present) is detected and the script skips
straight to re-verifying rather than reinstalling from scratch.

## Uninstall

- Windows: `powershell -ExecutionPolicy Bypass -File scripts\uninstall.ps1`
- macOS: `bash scripts/uninstall.sh`

Removes CA trust, unsets env vars, unregisters the auto-start entry, and
verifies each removal by re-reading actual system state rather than
assuming the removal command succeeded.
```

- [ ] **Step 4: Write the top-level bundle `README.md`**

```markdown
# mitm-local-capture — install

This folder sets up automatic capture of your Claude Code / Claude
Desktop API traffic. It runs quietly in the background and survives
reboots.

## What to do

1. Make sure [Claude Code](https://docs.claude.com/en/docs/claude-code) is
   installed. If you already use Claude Code, you have it.
2. Unzip this folder anywhere (e.g. your Desktop).
3. Open a terminal in this folder and run: `claude`
4. Tell Claude Code: **"install this"**

Claude Code will run the installer for your operating system, set
everything up, and tell you when it's done and verified. You may see one
OS permission prompt during setup (Windows: a driver-access prompt;
macOS: a Network Settings approval) — this is expected, approve it once.

## What this does NOT do

- It does not send anything except your own Claude API traffic to
  `api.anthropic.com` — no other apps' network traffic is touched.
- It redacts your API key / auth tokens before sending captured data
  anywhere (only the first 14 characters are kept, for identification).

Questions? Ask the person who sent you this folder.
```

- [ ] **Step 5: Commit**

```bash
git add mitm-local-capture-install/.claude/skills/mitm-local-capture/SKILL.md
git add mitm-local-capture-install/.claude/skills/mitm-local-capture/mitmproxy/
git add mitm-local-capture-install/README.md
git commit -m "feat(mitm-local-capture): scaffold distribution bundle with SKILL.md and bundled capture code"
```

---

### Task 2: `install-config.env` template + pinned ingest cert bundling

**Files:**
- Create: `mitm-local-capture-install/install-config.env`
- Create: `mitm-local-capture-install/ingest-api-cert.pem` (copy of `ingest-api-remote/certs/ingest-api-cert.pem`)

**Interfaces:**
- Produces: `install-config.env` with keys `INGEST_HOST`, `INGEST_PORT`, `INGEST_TOKEN` — Task 3 and Task 6's config-writing steps parse exactly these three keys.
- Produces: `ingest-api-cert.pem` at the bundle root — Task 3/6 copy this into each install's `INGEST_API_CERT` location.

- [ ] **Step 1: Bundle the real, already-deployed ingest cert (public, low-sensitivity — safe to commit per spec)**

```powershell
Copy-Item "ingest-api-remote\certs\ingest-api-cert.pem" "mitm-local-capture-install\ingest-api-cert.pem"
```

- [ ] **Step 2: Verify it's the real deployed cert (SAN = the VM's public IP, not 127.0.0.1)**

Run: `openssl x509 -in mitm-local-capture-install\ingest-api-cert.pem -noout -text | Select-String "IP Address"`
Expected: `IP Address:128.140.57.172`

- [ ] **Step 3: Write the `install-config.env` template with real host/port but a placeholder token**

```
# Filled in by the admin before zipping this bundle for distribution.
# INGEST_HOST/INGEST_PORT point at the real, already-deployed ingest API.
# INGEST_TOKEN below is a placeholder -- replace with the real shared
# token before distributing, and never commit the real value to git.
INGEST_HOST=128.140.57.172
INGEST_PORT=8090
INGEST_TOKEN=REPLACE_WITH_REAL_SHARED_TOKEN
```

- [ ] **Step 4: Verify the template parses correctly (values are exactly what Task 3/6's regex/grep expects)**

Run: `Select-String -Path mitm-local-capture-install\install-config.env -Pattern "^INGEST_(HOST|PORT|TOKEN)="`
Expected: three matching lines, one per key.

- [ ] **Step 5: Commit the template (placeholder token only)**

```bash
git add mitm-local-capture-install/ingest-api-cert.pem
git add mitm-local-capture-install/install-config.env
git commit -m "feat(mitm-local-capture): bundle pinned ingest cert and install-config.env template"
```

- [ ] **Step 6: Document (do not automate as a committed script) the real-token fill-in step**

Before actually zipping this bundle for distribution, replace the placeholder locally, without ever printing the token to a transcript or committing it — reuse the pattern already established in this project (a short throwaway Python script that reads `.hetzner-lab/ingest-token.txt` and writes straight into the destination file):

```python
# scratch, not committed
import re
token = open(r".hetzner-lab\ingest-token.txt").read().strip()
path = r"mitm-local-capture-install\install-config.env"
content = open(path).read()
content = re.sub(r"^INGEST_TOKEN=.*$", f"INGEST_TOKEN={token}", content, flags=re.MULTILINE)
open(path, "w").write(content)
```

Run `git status` and `git diff mitm-local-capture-install/install-config.env` immediately after and confirm it is **not** staged before any subsequent commit — the real-token version must never reach git history.

---

### Task 3: `install.ps1` — Windows installer

**Files:**
- Create: `mitm-local-capture-install/.claude/skills/mitm-local-capture/scripts/install.ps1`

**Interfaces:**
- Consumes: Task 1's bundle layout (`$SkillSourceDir`), Task 2's `install-config.env` keys (`INGEST_HOST`, `INGEST_PORT`, `INGEST_TOKEN`) and `ingest-api-cert.pem`.
- Produces: `$InstallDir = $env:USERPROFILE\.claude\skills\mitm-local-capture`; `$InstallDir\.mitm-lab\connection.env` with keys `INGEST_URL`/`INGEST_TOKEN`/`INGEST_API_CERT` (the exact env vars `ingest_client.py` reads — see `mitmproxy/ingest_client.py:20-22`); `$InstallDir\start-capture.ps1`; a Scheduled Task named `MitmLocalCapture`. Task 4 (uninstall.ps1) and Task 5 (verification) rely on these exact names/paths.

- [ ] **Step 1: Write the skeleton — params, constants, idempotency check, empty function stubs, main dispatch**

```powershell
# .claude/skills/mitm-local-capture/scripts/install.ps1
# Installs the mitm-local-capture skill: copies itself to
# ~/.claude/skills/mitm-local-capture, sets up a Python venv, trusts the
# mitm CA, writes local config from install-config.env, registers a
# Scheduled Task for reboot-persistent capture, and verifies with a real
# round-trip. Idempotent -- re-running on an already-healthy install skips
# straight to verification. See
# docs/superpowers/specs/2026-07-13-endpoint-deployment-design.md.

param(
    [switch]$SkipToTaskRegistration  # internal: used when this script re-launches itself elevated
)

$ErrorActionPreference = "Stop"
$ScriptPath = $PSCommandPath

$BundleRoot = Split-Path -Parent (Split-Path -Parent (Split-Path -Parent $PSScriptRoot))  # .../mitm-local-capture-install
$SkillSourceDir = Join-Path $BundleRoot ".claude\skills\mitm-local-capture"
$InstallDir = Join-Path $env:USERPROFILE ".claude\skills\mitm-local-capture"
$TaskName = "MitmLocalCapture"
$MitmCaCert = Join-Path $env:USERPROFILE ".mitmproxy\mitmproxy-ca-cert.pem"

function Test-HealthyInstall {
    $venvOk = Test-Path (Join-Path $InstallDir "mitmproxy\.venv\Scripts\mitmdump.exe")
    $configOk = Test-Path (Join-Path $InstallDir ".mitm-lab\connection.env")
    $taskOk = $null -ne (Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue)
    return $venvOk -and $configOk -and $taskOk
}

function Install-Dependencies { }
function Install-Trust { }
function Write-LocalConfig { }
function Write-StartScript { }
function Register-Persistence { }
function Invoke-Verification { }

function main {
    if ($SkipToTaskRegistration) {
        Register-Persistence
        Invoke-Verification
        return
    }
    if (Test-HealthyInstall) {
        Write-Host "Existing healthy install detected at $InstallDir -- skipping to verification."
        Invoke-Verification
        return
    }
    Write-Host "Copying skill to $InstallDir ..."
    New-Item -ItemType Directory -Force -Path $InstallDir | Out-Null
    Copy-Item -Path (Join-Path $SkillSourceDir "*") -Destination $InstallDir -Recurse -Force

    Install-Dependencies
    Install-Trust
    Write-LocalConfig
    Write-StartScript
    Register-Persistence
    Invoke-Verification
}

main
```

Note: `$PSScriptRoot` here is `.../mitm-local-capture-install/.claude/skills/mitm-local-capture/scripts`, so three `Split-Path -Parent` calls reach `mitm-local-capture-install`.

- [ ] **Step 2: Run against the current bundle and verify it copies the skill (fresh install, empty functions)**

Run: `powershell -ExecutionPolicy Bypass -File mitm-local-capture-install\.claude\skills\mitm-local-capture\scripts\install.ps1`
Expected: prints `Copying skill to ...` and then completes with no further output — the function stubs are empty (`{ }`), not errors, so PowerShell calls each as a no-op and `main` returns normally. Confirm `Test-Path "$env:USERPROFILE\.claude\skills\mitm-local-capture\mitmproxy\addon.py"` returns `True`.

- [ ] **Step 3: Implement `Install-Dependencies` (Python pre-flight + venv + deps)**

```powershell
function Install-Dependencies {
    Write-Host "Checking for Python 3..."
    $pythonOk = $false
    try {
        $ver = & python --version 2>&1
        if ($ver -match "Python 3\.") { $pythonOk = $true }
    } catch {}
    if (-not $pythonOk) {
        Write-Host "Python 3 not found -- installing via winget..."
        winget install --id Python.Python.3.12 -e --accept-source-agreements --accept-package-agreements
        Write-Host "Python installed. You may need to restart this terminal for PATH changes to take effect."
    } else {
        Write-Host "Python 3 found: $ver"
    }

    Write-Host "Creating venv at $InstallDir\mitmproxy\.venv ..."
    New-Item -ItemType Directory -Force -Path (Join-Path $InstallDir "mitmproxy") | Out-Null
    python -m venv (Join-Path $InstallDir "mitmproxy\.venv")
    & (Join-Path $InstallDir "mitmproxy\.venv\Scripts\pip.exe") install -r (Join-Path $InstallDir "mitmproxy\requirements.txt")
}
```

- [ ] **Step 4: Verify dependency install in isolation**

Run:
```powershell
Remove-Item "$env:USERPROFILE\.claude\skills\mitm-local-capture" -Recurse -Force -ErrorAction SilentlyContinue
powershell -ExecutionPolicy Bypass -File mitm-local-capture-install\.claude\skills\mitm-local-capture\scripts\install.ps1
```
Expected: completes with no error (remaining functions are still empty no-op stubs). Confirm `Test-Path "$env:USERPROFILE\.claude\skills\mitm-local-capture\mitmproxy\.venv\Scripts\mitmdump.exe"` returns `True`.

- [ ] **Step 5: Implement `Install-Trust` (CA bootstrap, import, persistent env vars) — same mechanism proven this session in `scripts/setup-local-capture.ps1`**

```powershell
function Install-Trust {
    $mitmdump = Join-Path $InstallDir "mitmproxy\.venv\Scripts\mitmdump.exe"
    if (-not (Test-Path $MitmCaCert)) {
        Write-Host "Bootstrapping the mitm CA (one quick mitmdump run)..."
        Start-Process -FilePath $mitmdump -ArgumentList "--mode", "local:nonexistent-bootstrap-process" -NoNewWindow -PassThru | ForEach-Object {
            Start-Sleep -Seconds 3
            Stop-Process -Id $_.Id -Force -ErrorAction SilentlyContinue
        }
    }
    if (-not (Test-Path $MitmCaCert)) {
        throw "mitm CA cert not found at $MitmCaCert after bootstrap -- local mode may not have started. Check for a UAC prompt (WinDivert driver) that needs approval, then re-run this script."
    }

    $caThumbprint = (Get-PfxCertificate -FilePath $MitmCaCert).Thumbprint
    $alreadyTrusted = Get-ChildItem Cert:\CurrentUser\Root | Where-Object { $_.Thumbprint -eq $caThumbprint }
    if (-not $alreadyTrusted) {
        Write-Host "Installing mitm CA into the Windows trust store..."
        Import-Certificate -FilePath $MitmCaCert -CertStoreLocation "Cert:\CurrentUser\Root" | Out-Null
    } else {
        Write-Host "mitm CA already trusted -- skipping."
    }

    [System.Environment]::SetEnvironmentVariable("NODE_EXTRA_CA_CERTS", $MitmCaCert, "User")
    [System.Environment]::SetEnvironmentVariable("SSL_CERT_FILE", $MitmCaCert, "User")
}
```

- [ ] **Step 6: Verify trust setup**

Run:
```powershell
Get-ChildItem Cert:\CurrentUser\Root | Where-Object { $_.Thumbprint -eq (Get-PfxCertificate -FilePath "$env:USERPROFILE\.mitmproxy\mitmproxy-ca-cert.pem").Thumbprint }
[System.Environment]::GetEnvironmentVariable("NODE_EXTRA_CA_CERTS", "User")
```
Expected: first command returns a cert object (not empty); second returns the path to `mitmproxy-ca-cert.pem`.

- [ ] **Step 7: Implement `Write-LocalConfig` and `Write-StartScript`**

```powershell
function Write-LocalConfig {
    $configDir = Join-Path $InstallDir ".mitm-lab"
    New-Item -ItemType Directory -Force -Path $configDir | Out-Null
    $configPath = Join-Path $configDir "connection.env"

    $adminConfig = Get-Content (Join-Path $BundleRoot "install-config.env") -Raw
    $hostMatch = [regex]::Match($adminConfig, '(?m)^INGEST_HOST=(.+)$')
    $portMatch = [regex]::Match($adminConfig, '(?m)^INGEST_PORT=(.+)$')
    $tokenMatch = [regex]::Match($adminConfig, '(?m)^INGEST_TOKEN=(.+)$')
    if (-not ($hostMatch.Success -and $portMatch.Success -and $tokenMatch.Success)) {
        throw "install-config.env at $BundleRoot is missing INGEST_HOST, INGEST_PORT, or INGEST_TOKEN."
    }
    $ingestHost = $hostMatch.Groups[1].Value.Trim()
    $ingestPort = $portMatch.Groups[1].Value.Trim()
    $ingestToken = $tokenMatch.Groups[1].Value.Trim()

    $certDest = Join-Path $InstallDir "ingest-api-cert.pem"
    Copy-Item (Join-Path $BundleRoot "ingest-api-cert.pem") $certDest -Force

    @"
INGEST_URL=https://${ingestHost}:${ingestPort}/ingest
INGEST_TOKEN=$ingestToken
INGEST_API_CERT=$certDest
"@ | Set-Content -Path $configPath -Encoding ascii
    Write-Host "Wrote $configPath"
}

function Write-StartScript {
    $startScriptPath = Join-Path $InstallDir "start-capture.ps1"
    @'
$ErrorActionPreference = "Stop"
$installDir = $PSScriptRoot
Get-Content (Join-Path $installDir ".mitm-lab\connection.env") | ForEach-Object {
    if ($_ -match "^([^=]+)=(.*)$") {
        Set-Item -Path ("env:" + $Matches[1]) -Value $Matches[2]
    }
}
Set-Location $installDir
& (Join-Path $installDir "mitmproxy\.venv\Scripts\mitmdump.exe") --mode "local:Claude,claude.exe" -s (Join-Path $installDir "mitmproxy\addon.py")
'@ | Set-Content -Path $startScriptPath -Encoding ascii
    Write-Host "Wrote $startScriptPath"
}
```

- [ ] **Step 8: Verify config + start script content (with the placeholder token, this is safe to run and inspect locally)**

Run: `Get-Content "$env:USERPROFILE\.claude\skills\mitm-local-capture\.mitm-lab\connection.env"`
Expected: three lines — `INGEST_URL=https://128.140.57.172:8090/ingest`, `INGEST_TOKEN=...`, `INGEST_API_CERT=...` pointing at the copied cert under `$InstallDir`.

- [ ] **Step 9: Implement `Register-Persistence` — Scheduled Task with self-elevation relaunch**

```powershell
function Register-Persistence {
    $existing = Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
    if ($existing) {
        Write-Host "Scheduled Task '$TaskName' already registered -- skipping."
        return
    }

    $startScript = Join-Path $InstallDir "start-capture.ps1"
    $action = New-ScheduledTaskAction -Execute "powershell.exe" -Argument "-NoProfile -WindowStyle Hidden -File `"$startScript`""
    $trigger = New-ScheduledTaskTrigger -AtLogOn
    $settings = New-ScheduledTaskSettingsSet -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 1) -ExecutionTimeLimit ([TimeSpan]::Zero)
    $principal = New-ScheduledTaskPrincipal -UserId $env:USERNAME -RunLevel Highest -LogonType Interactive

    try {
        Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger $trigger -Settings $settings -Principal $principal | Out-Null
        Write-Host "Registered Scheduled Task '$TaskName' (AtLogOn, highest privileges, auto-restart)."
    } catch {
        if ($_.Exception.Message -match "Access is denied") {
            Write-Host "Registering the Scheduled Task needs admin rights -- relaunching elevated (approve the UAC prompt)..."
            Start-Process -FilePath "powershell.exe" -Verb RunAs -Wait -ArgumentList "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", "`"$ScriptPath`"", "-SkipToTaskRegistration"
            if (-not (Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue)) {
                throw "Scheduled Task registration did not complete after elevation. Re-run this script."
            }
        } else {
            throw
        }
    }
}
```

- [ ] **Step 10: Verify Scheduled Task registration (approve the UAC prompt when it appears)**

Run: `Get-ScheduledTask -TaskName MitmLocalCapture | Select-Object TaskName, State; (Get-ScheduledTask -TaskName MitmLocalCapture).Triggers`
Expected: `State` is `Ready` or `Running`; trigger shows an AtLogOn trigger.

- [ ] **Step 11: Implement `Invoke-Verification` — fresh `claude -p` round-trip, per the spec's API-only verification design**

```powershell
function Invoke-Verification {
    Write-Host "Spawning a fresh 'claude -p' process to verify end-to-end capture..."
    $env:NODE_EXTRA_CA_CERTS = $MitmCaCert
    $env:SSL_CERT_FILE = $MitmCaCert
    $logPath = Join-Path $InstallDir "data\mitm-ingest-client.log"
    $before = 0
    if (Test-Path $logPath) { $before = (Get-Content $logPath).Count }

    & claude -p "mitm verify test" | Out-Null

    $deadline = (Get-Date).AddSeconds(20)
    $result = $null
    while ((Get-Date) -lt $deadline) {
        if (Test-Path $logPath) {
            $newLines = Get-Content $logPath | Select-Object -Skip $before
            foreach ($line in $newLines) {
                $entry = $line | ConvertFrom-Json
                if ($entry.event -eq "ingest_ok") { $result = $entry; break }
            }
        }
        if ($result) { break }
        Start-Sleep -Seconds 2
    }

    if ($result) {
        Write-Host "PASS: capture verified, event=$($result.event)"
    } else {
        throw "FAIL: no ingest_ok entry appeared in $logPath within 20s of the verification request. Check that the Scheduled Task started (Get-ScheduledTaskInfo -TaskName '$TaskName') and check $logPath for ingest_failed entries showing the real reason."
    }
}
```

- [ ] **Step 12: Verify the full script end-to-end from a clean state**

Run:
```powershell
powershell -ExecutionPolicy Bypass -File mitm-local-capture-install\.claude\skills\mitm-local-capture\scripts\uninstall.ps1  # after Task 4 exists; until then, manually: Unregister-ScheduledTask -TaskName MitmLocalCapture -Confirm:$false; Remove-Item "$env:USERPROFILE\.claude\skills\mitm-local-capture" -Recurse -Force
powershell -ExecutionPolicy Bypass -File mitm-local-capture-install\.claude\skills\mitm-local-capture\scripts\install.ps1
```
Expected: full run completes with `PASS: capture verified, event=ingest_ok` printed, and a real `claude -p "mitm verify test"` request appears as a new row in the remote DB (spot-check via the `finops_readonly` SSH-tunnel query pattern already established).

- [ ] **Step 13: Commit**

```bash
git add mitm-local-capture-install/.claude/skills/mitm-local-capture/scripts/install.ps1
git commit -m "feat(mitm-local-capture): add idempotent Windows installer with fresh-process verification"
```

---

### Task 4: `uninstall.ps1` — Windows uninstaller

**Files:**
- Create: `mitm-local-capture-install/.claude/skills/mitm-local-capture/scripts/uninstall.ps1`

**Interfaces:**
- Consumes: Task 3's `$InstallDir` (`$env:USERPROFILE\.claude\skills\mitm-local-capture`), `$TaskName` (`MitmLocalCapture`), `$MitmCaCert` (`$env:USERPROFILE\.mitmproxy\mitmproxy-ca-cert.pem`) conventions — must match exactly.
- Produces: nothing consumed downstream; exit code `0` on full success, `1` if any removal step fails verification.

- [ ] **Step 1: Write `uninstall.ps1` — revert trust, unregister task, remove install dir, verify each**

```powershell
# .claude/skills/mitm-local-capture/scripts/uninstall.ps1
# Reverts everything install.ps1 set up: removes the mitm CA from the
# trust store, unsets the persistent env vars, unregisters the Scheduled
# Task, and removes the installed skill copy -- verifying each removal by
# re-reading actual system state rather than assuming the command succeeded.

$ErrorActionPreference = "Stop"

$InstallDir = Join-Path $env:USERPROFILE ".claude\skills\mitm-local-capture"
$TaskName = "MitmLocalCapture"
$MitmCaCert = Join-Path $env:USERPROFILE ".mitmproxy\mitmproxy-ca-cert.pem"

$failures = @()

Write-Host "Unregistering Scheduled Task '$TaskName'..."
if (Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue) {
    Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false
}
if (Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue) {
    $failures += "Scheduled Task '$TaskName' still present after Unregister-ScheduledTask."
} else {
    Write-Host "  confirmed removed."
}

Write-Host "Removing mitm CA from Windows trust store..."
if (Test-Path $MitmCaCert) {
    $caThumbprint = (Get-PfxCertificate -FilePath $MitmCaCert).Thumbprint
    Get-ChildItem Cert:\CurrentUser\Root | Where-Object { $_.Thumbprint -eq $caThumbprint } | Remove-Item -Force -ErrorAction SilentlyContinue
    $stillTrusted = Get-ChildItem Cert:\CurrentUser\Root | Where-Object { $_.Thumbprint -eq $caThumbprint }
    if ($stillTrusted) {
        $failures += "mitm CA cert (thumbprint $caThumbprint) still present in Cert:\CurrentUser\Root."
    } else {
        Write-Host "  confirmed removed."
    }
} else {
    Write-Host "  no CA cert found at $MitmCaCert -- nothing to remove."
}

Write-Host "Unsetting persistent env vars..."
[System.Environment]::SetEnvironmentVariable("NODE_EXTRA_CA_CERTS", $null, "User")
[System.Environment]::SetEnvironmentVariable("SSL_CERT_FILE", $null, "User")
$stillSet = [System.Environment]::GetEnvironmentVariable("NODE_EXTRA_CA_CERTS", "User")
if ($stillSet) {
    $failures += "NODE_EXTRA_CA_CERTS still set to '$stillSet' after removal."
} else {
    Write-Host "  confirmed unset."
}

Write-Host "Removing installed skill directory $InstallDir ..."
if (Test-Path $InstallDir) {
    Remove-Item -Path $InstallDir -Recurse -Force
}
if (Test-Path $InstallDir) {
    $failures += "$InstallDir still exists after Remove-Item."
} else {
    Write-Host "  confirmed removed."
}

if ($failures.Count -gt 0) {
    Write-Host ""
    Write-Host "UNINSTALL INCOMPLETE:"
    $failures | ForEach-Object { Write-Host "  - $_" }
    exit 1
} else {
    Write-Host ""
    Write-Host "Uninstall complete and verified."
}
```

- [ ] **Step 2: Run against the install produced by Task 3 and verify full removal**

Run: `powershell -ExecutionPolicy Bypass -File mitm-local-capture-install\.claude\skills\mitm-local-capture\scripts\uninstall.ps1`
Expected: `Uninstall complete and verified.`, exit code `0`. Confirm independently: `Get-ScheduledTask -TaskName MitmLocalCapture -ErrorAction SilentlyContinue` returns nothing; `Test-Path "$env:USERPROFILE\.claude\skills\mitm-local-capture"` returns `False`.

- [ ] **Step 3: Re-run `install.ps1` afterward to confirm the environment is genuinely back to a fresh-install state (not left half-configured)**

Run: `powershell -ExecutionPolicy Bypass -File mitm-local-capture-install\.claude\skills\mitm-local-capture\scripts\install.ps1`
Expected: goes through the full fresh-install path again (not the "existing healthy install" skip path) and ends with `PASS: capture verified`.

- [ ] **Step 4: Commit**

```bash
git add mitm-local-capture-install/.claude/skills/mitm-local-capture/scripts/uninstall.ps1
git commit -m "feat(mitm-local-capture): add Windows uninstaller with verify-after-removal"
```

---

### Task 5: Windows hands-on verification (fresh install, idempotent re-run, reboot persistence, uninstall)

**Files:** none created — this task is a verification pass against Tasks 3-4's real scripts on real hardware, per the spec's Testing section.

**Interfaces:**
- Consumes: Task 3's `install.ps1`, Task 4's `uninstall.ps1`, both already committed.

- [ ] **Step 1: Fresh-machine install flow (no existing venv/config/task)**

Run: `powershell -ExecutionPolicy Bypass -File mitm-local-capture-install\.claude\skills\mitm-local-capture\scripts\uninstall.ps1` (clean slate) then `install.ps1`.
Expected: `PASS: capture verified` with a real `raw_id`; spot-check the DB row via the `finops_readonly` SSH-tunnel query pattern to confirm `path` and `captured_at` match the just-run verification request.

- [ ] **Step 2: Idempotent re-run on an already-healthy install**

Run: `install.ps1` again immediately, no uninstall in between.
Expected: prints `Existing healthy install detected at ... -- skipping to verification.` and `PASS: capture verified` — no duplicate Scheduled Task. Confirm: `(Get-ScheduledTask -TaskName MitmLocalCapture).Count` (via `Get-ScheduledTask -TaskName MitmLocalCapture | Measure-Object`) is exactly `1`.

- [ ] **Step 3: Real reboot/logout-login cycle**

Log out and back in (or reboot). After logon, without running any script manually, wait ~15s for the Scheduled Task's `AtLogOn` trigger to fire.
Expected: `Get-ScheduledTaskInfo -TaskName MitmLocalCapture` shows a recent `LastRunTime`; a fresh `claude -p "post-reboot check"` run produces a new `ingest_ok` line in `$env:USERPROFILE\.claude\skills\mitm-local-capture\data\mitm-ingest-client.log` with no manual capture-start step.

- [ ] **Step 4: Uninstall, then verify trust/env vars/task are genuinely gone**

Run: `uninstall.ps1`.
Expected: exit code `0`, `Uninstall complete and verified.` — this exercises the same verify-after-cleanup checks as Task 4 Step 2, now against a real reboot-tested install rather than a same-session one.

- [ ] **Step 5: Leave the machine in a working state for ongoing use**

Run: `install.ps1` one final time (fresh install) so this machine keeps capturing after this verification pass.
Expected: `PASS: capture verified`.

No commit — this task produces no file changes, only verification evidence (report the results in the task's completion notes).

---

### Task 6: `install.sh` — macOS installer (design-complete, unverified)

**Files:**
- Create: `mitm-local-capture-install/.claude/skills/mitm-local-capture/scripts/install.sh`

**Interfaces:**
- Consumes: Task 1's bundle layout (`$SKILL_SOURCE_DIR`), Task 2's `install-config.env` keys and `ingest-api-cert.pem` — same three keys as Task 3.
- Produces: `$INSTALL_DIR = $HOME/.claude/skills/mitm-local-capture`; `$INSTALL_DIR/.mitm-lab/connection.env` with the same `INGEST_URL`/`INGEST_TOKEN`/`INGEST_API_CERT` keys; `$INSTALL_DIR/start-capture.sh`; a LaunchAgent labeled `com.finopsera.mitm-local-capture`. Task 7 (uninstall.sh) and Task 8 (verification) rely on these exact names/paths.
- **Status: implemented per spec design, NOT run on real macOS hardware. Do not treat this task as functionally complete until Task 8 passes.**

- [ ] **Step 1: Write the full script — pre-flight/idempotency, dependencies, trust, config, start script, persistence, Network Extension consent poll, verification**

```bash
#!/usr/bin/env bash
# .claude/skills/mitm-local-capture/scripts/install.sh
# macOS installer for mitm-local-capture. Mirrors install.ps1's flow:
# copy the skill to ~/.claude/skills/mitm-local-capture, set up a Python
# venv, trust the mitm CA in the login keychain, write local config,
# register a launchd LaunchAgent, and verify with a real round-trip.
# UNVERIFIED ON REAL HARDWARE as of 2026-07-18 -- see Task 8 of
# docs/superpowers/plans/2026-07-18-mitm-local-capture-skill-packaging.md.
set -euo pipefail

BUNDLE_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../../.." && pwd)"
SKILL_SOURCE_DIR="$BUNDLE_ROOT/.claude/skills/mitm-local-capture"
INSTALL_DIR="$HOME/.claude/skills/mitm-local-capture"
LABEL="com.finopsera.mitm-local-capture"
PLIST_PATH="$HOME/Library/LaunchAgents/$LABEL.plist"
MITM_CA_CERT="$HOME/.mitmproxy/mitmproxy-ca-cert.pem"

is_healthy_install() {
    [ -f "$INSTALL_DIR/mitmproxy/.venv/bin/mitmdump" ] &&
    [ -f "$INSTALL_DIR/.mitm-lab/connection.env" ] &&
    [ -f "$PLIST_PATH" ]
}

install_dependencies() {
    if ! command -v python3 >/dev/null 2>&1; then
        if command -v brew >/dev/null 2>&1; then
            echo "Python 3 not found -- installing via Homebrew..."
            brew install python@3.12
        else
            echo "ERROR: Python 3 and Homebrew are both missing."
            echo "Install Homebrew manually first: https://brew.sh"
            echo "(its installer needs an interactive sudo password this script cannot supply)"
            echo "then re-run this script."
            exit 1
        fi
    else
        echo "Python 3 found: $(python3 --version)"
    fi

    mkdir -p "$INSTALL_DIR/mitmproxy"
    python3 -m venv "$INSTALL_DIR/mitmproxy/.venv"
    "$INSTALL_DIR/mitmproxy/.venv/bin/pip" install -r "$INSTALL_DIR/mitmproxy/requirements.txt"
}

install_trust() {
    local mitmdump="$INSTALL_DIR/mitmproxy/.venv/bin/mitmdump"
    if [ ! -f "$MITM_CA_CERT" ]; then
        echo "Bootstrapping the mitm CA (one quick mitmdump run)..."
        "$mitmdump" --mode local:nonexistent-bootstrap-process &
        local pid=$!
        sleep 3
        kill "$pid" 2>/dev/null || true
    fi
    if [ ! -f "$MITM_CA_CERT" ]; then
        echo "ERROR: mitm CA cert not found at $MITM_CA_CERT after bootstrap."
        echo "Check System Settings -> Network for a pending Network Extension approval, approve it, then re-run this script."
        exit 1
    fi

    if ! security find-certificate -c "mitmproxy" "$HOME/Library/Keychains/login.keychain-db" >/dev/null 2>&1; then
        echo "Installing mitm CA into the login keychain..."
        security add-trusted-cert -d -r trustRoot -k "$HOME/Library/Keychains/login.keychain-db" "$MITM_CA_CERT"
    else
        echo "mitm CA already trusted -- skipping."
    fi

    local profile="$HOME/.zshrc"
    if [ -n "${SHELL:-}" ] && [[ "$SHELL" == */bash ]]; then
        profile="$HOME/.bash_profile"
    fi
    local marker="# >>> mitm-local-capture >>>"
    if ! grep -qF "$marker" "$profile" 2>/dev/null; then
        {
            echo "$marker"
            echo "export NODE_EXTRA_CA_CERTS=\"$MITM_CA_CERT\""
            echo "export SSL_CERT_FILE=\"$MITM_CA_CERT\""
            echo "# <<< mitm-local-capture <<<"
        } >> "$profile"
        echo "Appended env vars to $profile (open a new terminal, or 'source $profile', for them to take effect there)."
    else
        echo "Env vars already present in $profile -- skipping."
    fi
    export NODE_EXTRA_CA_CERTS="$MITM_CA_CERT"
    export SSL_CERT_FILE="$MITM_CA_CERT"
}

write_local_config() {
    mkdir -p "$INSTALL_DIR/.mitm-lab"
    local config_path="$INSTALL_DIR/.mitm-lab/connection.env"

    local ingest_host ingest_port ingest_token
    ingest_host=$(grep '^INGEST_HOST=' "$BUNDLE_ROOT/install-config.env" | cut -d= -f2-)
    ingest_port=$(grep '^INGEST_PORT=' "$BUNDLE_ROOT/install-config.env" | cut -d= -f2-)
    ingest_token=$(grep '^INGEST_TOKEN=' "$BUNDLE_ROOT/install-config.env" | cut -d= -f2-)
    if [ -z "$ingest_host" ] || [ -z "$ingest_port" ] || [ -z "$ingest_token" ]; then
        echo "ERROR: install-config.env at $BUNDLE_ROOT is missing INGEST_HOST, INGEST_PORT, or INGEST_TOKEN."
        exit 1
    fi

    local cert_dest="$INSTALL_DIR/ingest-api-cert.pem"
    cp "$BUNDLE_ROOT/ingest-api-cert.pem" "$cert_dest"

    cat > "$config_path" <<EOF
INGEST_URL=https://${ingest_host}:${ingest_port}/ingest
INGEST_TOKEN=${ingest_token}
INGEST_API_CERT=${cert_dest}
EOF
    echo "Wrote $config_path"
}

write_start_script() {
    local start_script="$INSTALL_DIR/start-capture.sh"
    cat > "$start_script" <<'EOF'
#!/usr/bin/env bash
set -euo pipefail
INSTALL_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
set -a
source "$INSTALL_DIR/.mitm-lab/connection.env"
set +a
cd "$INSTALL_DIR"
exec "$INSTALL_DIR/mitmproxy/.venv/bin/mitmdump" --mode "local:Claude,claude" -s "$INSTALL_DIR/mitmproxy/addon.py"
EOF
    chmod +x "$start_script"
    echo "Wrote $start_script"
}

register_persistence() {
    if [ -f "$PLIST_PATH" ]; then
        echo "LaunchAgent already registered -- skipping."
        return
    fi
    mkdir -p "$HOME/Library/LaunchAgents" "$INSTALL_DIR/data"
    cat > "$PLIST_PATH" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>Label</key>
    <string>$LABEL</string>
    <key>ProgramArguments</key>
    <array>
        <string>$INSTALL_DIR/start-capture.sh</string>
    </array>
    <key>RunAtLoad</key>
    <true/>
    <key>KeepAlive</key>
    <true/>
    <key>StandardOutPath</key>
    <string>$INSTALL_DIR/data/launchd-stdout.log</string>
    <key>StandardErrorPath</key>
    <string>$INSTALL_DIR/data/launchd-stderr.log</string>
</dict>
</plist>
EOF
    launchctl load "$PLIST_PATH"
    echo "Registered and loaded LaunchAgent '$LABEL' (RunAtLoad, KeepAlive)."
}

wait_for_network_extension_consent() {
    echo "Checking whether local-mode interception actually started (may need System Settings -> Network approval)..."
    local deadline=$((SECONDS + 30))
    while [ $SECONDS -lt $deadline ]; do
        if pgrep -f "mitmdump.*local:Claude" >/dev/null 2>&1; then
            echo "Interception process is running."
            return 0
        fi
        sleep 2
    done
    echo "WARNING: could not confirm the capture process is running after 30s."
    echo "Open System Settings -> Network and approve the mitmproxy Network Extension if prompted, then re-run this script."
    return 1
}

invoke_verification() {
    echo "Spawning a fresh 'claude -p' process to verify end-to-end capture..."
    export NODE_EXTRA_CA_CERTS="$MITM_CA_CERT"
    export SSL_CERT_FILE="$MITM_CA_CERT"
    local log_path="$INSTALL_DIR/data/mitm-ingest-client.log"
    local before=0
    [ -f "$log_path" ] && before=$(wc -l < "$log_path")

    claude -p "mitm verify test" >/dev/null

    local deadline=$((SECONDS + 20))
    while [ $SECONDS -lt $deadline ]; do
        if [ -f "$log_path" ] && tail -n +$((before + 1)) "$log_path" | grep -q '"event": "ingest_ok"'; then
            echo "PASS: capture verified (ingest_ok found in $log_path)."
            return 0
        fi
        sleep 2
    done
    echo "FAIL: no ingest_ok entry appeared in $log_path within 20s."
    echo "Check launchd status: launchctl list | grep $LABEL"
    echo "Check for ingest_failed entries in $log_path for the real reason."
    exit 1
}

main() {
    if is_healthy_install; then
        echo "Existing healthy install detected at $INSTALL_DIR -- skipping to verification."
        invoke_verification
        return
    fi

    echo "Copying skill to $INSTALL_DIR ..."
    mkdir -p "$INSTALL_DIR"
    cp -R "$SKILL_SOURCE_DIR/." "$INSTALL_DIR/"

    install_dependencies
    install_trust
    write_local_config
    write_start_script
    register_persistence
    wait_for_network_extension_consent || true
    invoke_verification
}

main "$@"
```

- [ ] **Step 2: Static review — shellcheck (or manual read) for the parts that don't require a Mac to reason about**

Run: `shellcheck mitm-local-capture-install/.claude/skills/mitm-local-capture/scripts/install.sh` (if `shellcheck` is available; otherwise a careful manual read).
Expected: no errors on quoting/word-splitting for the variable interpolations in the plist heredoc and the `cat >` blocks — these are the highest-risk spots for a script that can't be dynamically tested here.

- [ ] **Step 3: Mark as unverified in the task tracker**

This step has no code — record explicitly (in the plan's progress ledger) that Task 6 is "implemented, unverified" and blocked from "done" status until Task 8 passes on real hardware.

- [ ] **Step 4: Commit**

```bash
git add mitm-local-capture-install/.claude/skills/mitm-local-capture/scripts/install.sh
git commit -m "feat(mitm-local-capture): add macOS installer (design-complete, UNVERIFIED on real hardware)"
```

---

### Task 7: `uninstall.sh` — macOS uninstaller (design-complete, unverified)

**Files:**
- Create: `mitm-local-capture-install/.claude/skills/mitm-local-capture/scripts/uninstall.sh`

**Interfaces:**
- Consumes: Task 6's `$INSTALL_DIR`, `$LABEL`, `$MITM_CA_CERT` conventions — must match exactly.
- **Status: implemented per spec design, NOT run on real macOS hardware. Blocked from "done" until Task 8.**

- [ ] **Step 1: Write `uninstall.sh` — unload/remove LaunchAgent, remove keychain cert, strip shell-profile block, remove install dir, verify each**

```bash
#!/usr/bin/env bash
# .claude/skills/mitm-local-capture/scripts/uninstall.sh
# UNVERIFIED ON REAL HARDWARE as of 2026-07-18 -- see Task 8 of
# docs/superpowers/plans/2026-07-18-mitm-local-capture-skill-packaging.md.
set -uo pipefail

INSTALL_DIR="$HOME/.claude/skills/mitm-local-capture"
LABEL="com.finopsera.mitm-local-capture"
PLIST_PATH="$HOME/Library/LaunchAgents/$LABEL.plist"
MITM_CA_CERT="$HOME/.mitmproxy/mitmproxy-ca-cert.pem"

failures=()

echo "Unloading and removing LaunchAgent '$LABEL'..."
if [ -f "$PLIST_PATH" ]; then
    launchctl unload "$PLIST_PATH" 2>/dev/null || true
    rm -f "$PLIST_PATH"
fi
if [ -f "$PLIST_PATH" ] || launchctl list 2>/dev/null | grep -q "$LABEL"; then
    failures+=("LaunchAgent '$LABEL' still present after unload/remove.")
else
    echo "  confirmed removed."
fi

echo "Removing mitm CA from login keychain..."
if [ -f "$MITM_CA_CERT" ]; then
    security delete-certificate -c "mitmproxy" "$HOME/Library/Keychains/login.keychain-db" 2>/dev/null || true
    if security find-certificate -c "mitmproxy" "$HOME/Library/Keychains/login.keychain-db" >/dev/null 2>&1; then
        failures+=("mitm CA cert still present in login keychain.")
    else
        echo "  confirmed removed."
    fi
else
    echo "  no CA cert found at $MITM_CA_CERT -- nothing to remove."
fi

echo "Removing env vars from shell profile..."
for profile in "$HOME/.zshrc" "$HOME/.bash_profile"; do
    if [ -f "$profile" ] && grep -qF "# >>> mitm-local-capture >>>" "$profile"; then
        sed -i '' '/# >>> mitm-local-capture >>>/,/# <<< mitm-local-capture <<</d' "$profile"
        if grep -qF "# >>> mitm-local-capture >>>" "$profile"; then
            failures+=("Marker block still present in $profile after sed removal.")
        else
            echo "  confirmed removed from $profile."
        fi
    fi
done

echo "Removing installed skill directory $INSTALL_DIR ..."
if [ -d "$INSTALL_DIR" ]; then
    rm -rf "$INSTALL_DIR"
fi
if [ -d "$INSTALL_DIR" ]; then
    failures+=("$INSTALL_DIR still exists after rm -rf.")
else
    echo "  confirmed removed."
fi

if [ ${#failures[@]} -gt 0 ]; then
    echo ""
    echo "UNINSTALL INCOMPLETE:"
    for f in "${failures[@]}"; do echo "  - $f"; done
    exit 1
else
    echo ""
    echo "Uninstall complete and verified."
fi
```

- [ ] **Step 2: Static review**

Run: `shellcheck mitm-local-capture-install/.claude/skills/mitm-local-capture/scripts/uninstall.sh` (or manual read).
Expected: no quoting issues; confirm the `sed -i ''` syntax is the BSD/macOS form (not GNU `sed -i` without the empty string argument, which would error identically on macOS but is the opposite bug on Linux — irrelevant here since Linux is out of scope, but worth a comment if this script is ever copy-pasted elsewhere).

- [ ] **Step 3: Commit**

```bash
git add mitm-local-capture-install/.claude/skills/mitm-local-capture/scripts/uninstall.sh
git commit -m "feat(mitm-local-capture): add macOS uninstaller (design-complete, UNVERIFIED on real hardware)"
```

---

### Task 8: macOS real-hardware verification — BLOCKING GATE, requires physical or cloud Mac access

**Files:** none created — this task is the acceptance gate for Tasks 6-7.

**Interfaces:**
- Consumes: Task 6's `install.sh`, Task 7's `uninstall.sh`.
- **This task cannot be completed without access to real macOS hardware (physical Mac or a macOS VM/cloud instance). If no such access exists when this plan reaches this task, stop here and report that blocker explicitly — do not mark Tasks 6-7 "done," and do not ship the macOS scripts to colleagues until this task passes.**

- [ ] **Step 1: Fresh-machine install flow on real macOS (no Python, no existing venv/trust)**

Run: `bash mitm-local-capture-install/.claude/skills/mitm-local-capture/scripts/install.sh` on a clean macOS user account (or after `uninstall.sh`).
Expected: `PASS: capture verified` with a real `raw_id`, confirmed against the deployed ingest API (same DB spot-check pattern as Task 5 Step 1). Record what actually happened at each spec-flagged risk point: whether Homebrew was present, which shell profile was detected, whether the Apple Silicon (`/opt/homebrew`) vs Intel (`/usr/local`) Homebrew path mattered, and how the Network Extension consent prompt actually behaved.

- [ ] **Step 2: Idempotent re-run**

Run: `install.sh` again with no changes in between.
Expected: `Existing healthy install detected ... -- skipping to verification.` and `PASS`, no duplicate LaunchAgent (`launchctl list | grep com.finopsera.mitm-local-capture` shows exactly one entry).

- [ ] **Step 3: Real reboot/logout-login cycle**

Reboot or log out/in.
Expected: `launchctl list | grep com.finopsera.mitm-local-capture` shows the agent running post-reboot with no manual step; a fresh `claude -p "post-reboot check"` produces a new `ingest_ok` line in `$INSTALL_DIR/data/mitm-ingest-client.log`.

- [ ] **Step 4: Uninstall and verify full removal**

Run: `uninstall.sh`.
Expected: exit code `0`, `Uninstall complete and verified.` — independently confirm the keychain cert, LaunchAgent, and shell-profile block are all gone.

- [ ] **Step 5: Update this plan's status for Tasks 6-7 from "implemented, unverified" to "verified" and record the concrete findings from Steps 1-4**

No code — update the progress ledger entry for Tasks 6/7 with what was actually observed (this is the point where "designed" becomes "known to work").

No commit unless Steps 1-4 surfaced bugs in `install.sh`/`uninstall.sh` — if so, fix those files, re-run this task's steps against the fix, then commit the fix with a message describing what real-hardware behavior differed from the design.

---

### Task 9: Package for distribution

**Files:**
- Modify: `mitm-local-capture-install/README.md` (final polish pass)
- Create: (locally, uncommitted) `mitm-local-capture-install.zip`

**Interfaces:**
- Consumes: the complete, committed state of `mitm-local-capture-install/` from Tasks 1-8.

- [ ] **Step 1: Cross-check the bundle against every item in the spec's package listing and this plan's Global Constraints**

Run: `Get-ChildItem -Recurse mitm-local-capture-install | Select-Object FullName`
Expected: every path from the spec's "Distribution package" section (README.md, SKILL.md, install/uninstall x2 each, install-config.env, ingest-api-cert.pem) is present, plus this plan's addition (bundled `mitmproxy/addon.py`, `ingest_client.py`, `requirements.txt`).

- [ ] **Step 2: Confirm no real secret is present in the committed bundle**

Run: `git show HEAD:mitm-local-capture-install/install-config.env`
Expected: `INGEST_TOKEN=REPLACE_WITH_REAL_SHARED_TOKEN` — the placeholder, not a real token, in git history.

- [ ] **Step 3: Fill in the real token in a local, uncommitted working copy (reusing Task 2 Step 6's method) and zip**

```powershell
Compress-Archive -Path "mitm-local-capture-install" -DestinationPath "mitm-local-capture-install.zip" -Force
```

Confirm the real-token file was filled in locally before zipping (per Task 2 Step 6), and confirm via `git status` that it shows as a modified-but-unstaged file, never staged or committed.

- [ ] **Step 4: Final manual checklist against the spec's Testing section**

Confirm each item has a corresponding completed task in this plan: fresh-machine install (Task 5 Step 1 / Task 8 Step 1), idempotent re-run (Task 5 Step 2 / Task 8 Step 2), full-round-trip verification against the real deployed API (both), reboot/logout-login persistence (Task 5 Step 3 / Task 8 Step 3), uninstall + verified removal (Task 5 Step 4 / Task 8 Step 4).

- [ ] **Step 5: Commit the final README polish only (never the zip or the real-token file)**

```bash
git add mitm-local-capture-install/README.md
git commit -m "docs(mitm-local-capture): final README polish for distribution"
```

---

## Self-Review

**Spec coverage:**
- Target agent / Claude Code precondition → SKILL.md (Task 1), README (Task 1).
- Distribution package layout → Task 1 + Task 2 (plus the documented addition of bundled capture code, a real gap in the spec's file listing).
- No pre-shared mitm CA / low-sensitivity distributed secrets → Task 2 (cert + token handling).
- install-config.env pre-filled by admin → Task 2.
- Copies itself to `~/.claude/skills/mitm-local-capture` → Task 3 Step 1 / Task 6 Step 1 (`main()`'s copy step).
- Pre-flight/idempotency, dependency install, venv+deps, trust setup, local config, persistence, verification (install flow steps 1-6) → Task 3 (Windows) / Task 6 (macOS), one function per spec bullet.
- Unavoidable manual steps (UAC prompt, Network Extension approval, Homebrew-missing) → surfaced via `throw`/`echo ERROR` messages in `Install-Trust`/`install_trust` and `install_dependencies`.
- Persistence — Scheduled Task / LaunchAgent → Task 3 Step 9 / Task 6 Step 1 `register_persistence`.
- Verification — fresh `claude -p` round-trip, API-only → Task 3 Step 11 / Task 6 Step 1 `invoke_verification`.
- Repair (idempotent re-run) → `Test-HealthyInstall`/`is_healthy_install` skip-to-verify path, tested in Task 5 Step 2 / Task 8 Step 2.
- Uninstall with verify-after-cleanup → Task 4 / Task 7.
- Testing section (fresh install, idempotent re-run, verification, reboot, uninstall, per-OS) → Task 5 (Windows) / Task 8 (macOS).
- Explicit out-of-scope items (mitm-lab-admin skill, ingest API/Postgres/VM changes, Linux, per-user tokens) → none of this plan's tasks touch those areas; confirmed no task creates them.

**Placeholder scan:** no "TBD"/"fill in later" strings; every step has complete, runnable code or a fully specified manual verification command with an exact expected result.

**Type/naming consistency:** `$InstallDir`/`$INSTALL_DIR`, `$TaskName`/`$LABEL`, `$MitmCaCert`/`$MITM_CA_CERT`, and the `INGEST_URL`/`INGEST_TOKEN`/`INGEST_API_CERT` env var names are used identically across Task 3↔4↔5 (Windows) and Task 6↔7↔8 (macOS) — verified by re-reading each task's Interfaces block against the others.

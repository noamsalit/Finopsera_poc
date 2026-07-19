# mitm-lab-admin Skill Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Build and ship `mitm-lab-admin`, a narrow-audience, distributable Claude Code skill letting Noam's partners query the captured traffic data (`sessions` + `raw_data`) read-only, via their own SSH keypair and an on-demand tunnel to the already-deployed Postgres instance.

**Architecture:** A distribution bundle (`mitm-lab-admin-install/`) mirrors `mitm-local-capture-install/`'s structure: `SKILL.md` + OS-specific scripts for keypair generation and tunnel lifecycle, plus a bundled reference doc on the data model. On the VM side, a new dedicated, shell-less, port-forward-only SSH user (`mitm-lab-readonly`) gates access, and the existing `finops_readonly` Postgres role (already `GRANT SELECT`-only, no write grants at all) is the DB-level enforcement — real, not conventional.

**Tech Stack:** OpenSSH (`ssh-keygen`, `ssh -N -L`, `authorized_keys` command restrictions), PowerShell 5.1+ (Windows), bash (macOS), Postgres (`ALTER ROLE`), the already-deployed Docker Compose stack on the Hetzner VM.

## Global Constraints

- The VM, Postgres, and `finops_readonly` role are already deployed at `128.140.57.172` — this plan does not provision new infrastructure beyond one new SSH user and a password rotation.
- Partners never SSH in as `root`. All partner access goes through a dedicated `mitm-lab-readonly` user, each `authorized_keys` entry restricted to port-forwarding only via `command="echo 'no shell access'",no-pty,no-agent-forwarding,no-X11-forwarding,no-user-rc`.
- The private SSH key is never read, printed, or logged by any script or agent — reference by path only, everywhere.
- The `finops_readonly` password must be rotated off its committed dev value (`finops_readonly_dev`, see `attribution/sql/003_finops_readonly_and_admin_role.sql`) before it's distributed in `admin-config.env` — the new value must never be committed to git.
- Read-only enforcement is DB-level (`finops_readonly` has `GRANT SELECT` only, no write grants) — this is the actual safety net, not agent discipline.
- No tunnel persistence across reboot/logout — a fresh tunnel every session, by explicit decision.
- Per-partner key approval is manual (Noam edits `authorized_keys` himself) — no admin-side tooling in this plan.
- Windows is the primary, live-tested track. macOS is design-complete and code-reviewed but explicitly unverified on real hardware — mirrors the established pattern from `mitm-local-capture-install/` (see Task 9).
- README/SKILL.md must include the Cyber Verification Program safety-block warning and copy-paste fallback, matching the wording already established in `mitm-local-capture-install/README.md` and `SKILL.md` (on the not-yet-merged `fix/mitm-local-capture-followups` branch — reproduce that wording style, don't reinvent it).

---

## File Structure

```
mitm-lab-admin-install/
  README.md                              -- leads with direct-script instructions + safety-block fallback
  admin-config.env                       -- VM host, SSH port, SSH user (mitm-lab-readonly), rotated finops_readonly password
  .claude/skills/mitm-lab-admin/
    SKILL.md                             -- entry point, safety-block warning, fast state-check
    scripts/
      setup-connection.ps1 / .sh         -- keygen (if missing) + local config + print public key
      start-tunnel.ps1 / .sh             -- detached SSH port-forward, idempotent
      stop-tunnel.ps1 / .sh              -- kill tunnel, verify gone
    reference/
      querying-captured-data.md          -- schema, JSONB paths, example queries, redaction note

scripts/
  provision-mitm-lab-readonly-user.sh    -- one-time VM-side setup: create user, lock down SSH, rotate DB password (NOT part of the distributed bundle -- run once against the real VM)
```

---

### Task 1: Distribution bundle scaffold — SKILL.md, README.md

**Files:**
- Create: `mitm-lab-admin-install/.claude/skills/mitm-lab-admin/SKILL.md`
- Create: `mitm-lab-admin-install/README.md`

**Interfaces:**
- Produces: the skill directory layout every later task's scripts assume exists (`.claude/skills/mitm-lab-admin/scripts/`, `.claude/skills/mitm-lab-admin/reference/`).

- [ ] **Step 1: Create the directory structure**

```bash
mkdir -p "mitm-lab-admin-install/.claude/skills/mitm-lab-admin/scripts"
mkdir -p "mitm-lab-admin-install/.claude/skills/mitm-lab-admin/reference"
```

- [ ] **Step 2: Write `SKILL.md`**

```markdown
---
name: mitm-lab-admin
description: Connect to the mitm-lab read-only database for querying captured Claude traffic data. Use when the user says "connect me to the lab DB", asks to query/analyze captured traffic data, or asks to disconnect/stop the tunnel.
---

# mitm-lab-admin

Gives read-only access to the captured Claude traffic data (`sessions` +
`raw_data` in Postgres) via an SSH tunnel to the deployed lab VM. Every
partner uses their own SSH keypair, approved individually by the lab
admin; the database connection itself is genuinely read-only at the
database level (the `finops_readonly` role has no write grants at all,
not just a convention this skill follows).

## Before doing anything — tell the user this upfront

This topic (SSH key generation, remote server access) can trigger
Anthropic's Cyber Verification Program safety check and get this
conversation blocked partway through — even though this is legitimate,
narrowly-scoped read-only data access, not anything higher-risk. Before
running anything, tell the user, briefly:

- This might get blocked by Anthropic's safety systems given the topic.
- If it does, they don't need you at all — every step here is a single
  self-contained script they can run directly themselves, in a terminal,
  no agent involved. See this bundle's top-level `README.md` for the
  exact copy-paste commands.
- It does the exact same thing you would have done.

Then proceed as normal below.

## First-time setup

Run from the **downloaded bundle location** (not the copied
`~/.claude/skills/...` location — no copy is made; this skill runs
in place, unlike `mitm-local-capture`, since there's no persistent
background process to install):

- Windows: `powershell -ExecutionPolicy Bypass -File scripts\setup-connection.ps1`
- macOS: `bash scripts/setup-connection.sh`

Idempotent — safe to re-run. If no SSH key exists yet, it generates one
(no passphrase) and prints the **public** key. Tell the user to send that
public key to the lab admin (Slack, email, whatever — it's safe to share,
it's not a secret) and wait for confirmation their access has been
granted before trying to connect.

## Connect and query

- Windows: `powershell -ExecutionPolicy Bypass -File scripts\start-tunnel.ps1`
- macOS: `bash scripts/start-tunnel.sh`

Opens a tunnel to the database on `localhost:15432`. Once it prints
`Tunnel up`, connect with `psql` (or any Postgres client) at
`localhost:15432`, database `finops`, user `finops_readonly` — see
`admin-config.env` for the password. Read `reference/querying-captured-data.md`
for the schema and example queries before writing your own — it explains
what's actually populated, how to reach into the captured JSON, and a
few starter queries.

**The connection is read-only by design** — the database role itself has
no write grants, so an `INSERT`/`UPDATE`/`DELETE` will fail with a
permissions error, not just be discouraged by convention.

## Disconnect

- Windows: `powershell -ExecutionPolicy Bypass -File scripts\stop-tunnel.ps1`
- macOS: `bash scripts/stop-tunnel.sh`

Kills the tunnel and verifies it's actually gone. The tunnel does not
persist across reboot/logout by design — open a fresh one each session.

## What this skill does NOT do

- It cannot grant you access — that's the lab admin's manual approval
  step after you send your public key.
- It cannot revoke your own access or anyone else's.
- It cannot write to the database under any circumstances, by anyone,
  regardless of what's asked — the database role itself blocks it.
```

- [ ] **Step 3: Write the top-level bundle `README.md`**

```markdown
# mitm-lab-admin — connect to the lab DB

This folder sets up read-only access to the captured Claude traffic data
so you can query, aggregate, and explore it however fits your analysis.

## What to do (recommended — no agent needed)

Every step here is a single, self-contained script. Running them
directly yourself is simpler than asking an agent to do it, and it
sidesteps a possible Anthropic safety block (see below).

1. Unzip this folder anywhere.
2. Open a terminal in this folder and run:
   - **Windows**: `powershell -ExecutionPolicy Bypass -File .claude\skills\mitm-lab-admin\scripts\setup-connection.ps1`
   - **macOS**: `bash .claude/skills/mitm-lab-admin/scripts/setup-connection.sh`
3. It prints your **public** SSH key — send it to the lab admin (Slack,
   email, whatever; it's safe to share, it's not a secret) and wait for
   them to confirm your access is granted.
4. Once approved, start the tunnel:
   - **Windows**: `powershell -ExecutionPolicy Bypass -File .claude\skills\mitm-lab-admin\scripts\start-tunnel.ps1`
   - **macOS**: `bash .claude/skills/mitm-lab-admin/scripts/start-tunnel.sh`
5. Connect with any Postgres client (e.g. `psql`) to `localhost:15432`,
   database `finops`, user `finops_readonly` — the password is in
   `admin-config.env` next to this README.
6. When done: `scripts\stop-tunnel.ps1` (Windows) or
   `scripts/stop-tunnel.sh` (macOS).

See `.claude/skills/mitm-lab-admin/reference/querying-captured-data.md`
for the schema and example queries.

## Alternative: ask your agent to do it for you

If you'd rather not open a terminal, you can instead open Claude Code in
this folder and say **"connect me to the lab DB"** — it will run the
scripts above for you and can help you write and run queries directly.

**Heads-up — this can get blocked.** Because this topic (SSH key
generation, remote server access) looks like security-sensitive tooling,
Anthropic's models have a Cyber Verification Program safety check that
may flag and refuse to continue a conversation about this — even though
this is legitimate, narrowly-scoped read-only data access.

**If that happens, here's the complete fix — copy/paste and go:**

1. Don't argue with the agent or try to talk it past the block — it won't work, and isn't necessary.
2. Open a terminal yourself, in this unzipped folder.
3. Run the scripts directly (same commands as above, no agent involved).
4. Connect with `psql` or any Postgres client — no agent needed for that either, though your agent can still help you write queries once you paste it results, or you can ask it to connect via a fresh conversation once the block has passed.

## Your access can be revoked

This is shared lab infrastructure with a very small number of authorized
users. The lab admin can remove your SSH access at any time. Query
responsibly — this is real internal data.

Questions? Ask the person who sent you this folder.
```

- [ ] **Step 4: Commit**

```bash
git add mitm-lab-admin-install/.claude/skills/mitm-lab-admin/SKILL.md
git add mitm-lab-admin-install/README.md
git commit -m "feat(mitm-lab-admin): scaffold distribution bundle with SKILL.md and README"
```

---

### Task 2: `admin-config.env` template

**Files:**
- Create: `mitm-lab-admin-install/admin-config.env`

**Interfaces:**
- Produces: `admin-config.env` with keys `VM_HOST`, `SSH_PORT`, `SSH_USER`, `PG_PORT`, `PG_PASSWORD` — Task 4/5's `setup-connection` and Task 6/7's `start-tunnel` scripts parse these exact keys.

- [ ] **Step 1: Write the template with real, low-sensitivity values and a placeholder password**

```
# Filled in by the lab admin before zipping this bundle for distribution.
# VM_HOST/SSH_PORT/SSH_USER/PG_PORT are not secret. PG_PASSWORD below is
# a placeholder -- replace with the real, freshly-rotated finops_readonly
# password (see scripts/provision-mitm-lab-readonly-user.sh) before
# distributing, and never commit the real value to git.
VM_HOST=128.140.57.172
SSH_PORT=22
SSH_USER=mitm-lab-readonly
PG_PORT=5432
PG_PASSWORD=REPLACE_WITH_ROTATED_FINOPS_READONLY_PASSWORD
```

- [ ] **Step 2: Verify the template parses correctly**

Run: `Select-String -Path mitm-lab-admin-install\admin-config.env -Pattern "^(VM_HOST|SSH_PORT|SSH_USER|PG_PORT|PG_PASSWORD)="`
Expected: five matching lines, one per key.

- [ ] **Step 3: Commit**

```bash
git add mitm-lab-admin-install/admin-config.env
git commit -m "feat(mitm-lab-admin): add admin-config.env template"
```

---

### Task 3: Provision the `mitm-lab-readonly` SSH user and rotate the `finops_readonly` password

**Files:**
- Create: `scripts/provision-mitm-lab-readonly-user.sh`

**Interfaces:**
- Consumes: nothing from earlier tasks.
- Produces: a `mitm-lab-readonly` system user on the real VM (`128.140.57.172`) with a locked-down `~/.ssh/authorized_keys`; a freshly rotated `finops_readonly` Postgres password, written to a root-only file on the VM (never committed, never printed to a transcript). Task 5/7's live tunnel tests depend on this user existing; Task 2's `admin-config.env` needs the rotated password's real value at distribution time (not during this task).

- [ ] **Step 1: Write the provisioning script**

```bash
#!/usr/bin/env bash
# scripts/provision-mitm-lab-readonly-user.sh
# One-time provisioning of the restricted SSH user partners use to reach
# Postgres via tunnel, and rotation of the finops_readonly DB password off
# its dev-only value (attribution/sql/003_finops_readonly_and_admin_role.sql).
# Idempotent -- safe to re-run. Run directly on the VM as root (copy up
# and run, or `ssh root@<VM> "bash -s" < this script`). See
# docs/superpowers/specs/2026-07-19-mitm-lab-admin-design.md.
set -euo pipefail

VM_USER="mitm-lab-readonly"
SECRETS_DIR="/root/.mitm-lab-admin"

if ! id "$VM_USER" &>/dev/null; then
    echo "Creating user $VM_USER (nologin shell -- SSH's forced command= in"
    echo "authorized_keys is the real gate regardless of shell, this is"
    echo "defense in depth on top of it)..."
    useradd --create-home --shell /usr/sbin/nologin "$VM_USER"
else
    echo "User $VM_USER already exists, skipping creation."
fi

SSH_DIR="/home/$VM_USER/.ssh"
mkdir -p "$SSH_DIR"
touch "$SSH_DIR/authorized_keys"
chown -R "$VM_USER:$VM_USER" "/home/$VM_USER"
chmod 700 "$SSH_DIR"
chmod 600 "$SSH_DIR/authorized_keys"
echo "SSH directory ready at $SSH_DIR (owner $VM_USER, mode 700/600)."

mkdir -p "$SECRETS_DIR"
chmod 700 "$SECRETS_DIR"

if [ -s "$SECRETS_DIR/finops_readonly_password" ]; then
    echo "finops_readonly password already rotated (found $SECRETS_DIR/finops_readonly_password) -- skipping rotation."
    echo "Delete that file first if you genuinely want to re-rotate."
else
    echo "Rotating finops_readonly Postgres password..."
    NEW_PASSWORD=$(openssl rand -hex 24)
    CONTAINER=$(docker ps --filter "name=postgres" --format '{{.Names}}' | head -n1)
    if [ -z "$CONTAINER" ]; then
        echo "ERROR: no running container matching 'postgres' found. Run 'docker ps' to find the right name and adjust this script." >&2
        exit 1
    fi
    echo "Using Postgres container: $CONTAINER"
    docker exec -i "$CONTAINER" psql -U finops_admin -d finops -c "ALTER ROLE finops_readonly WITH PASSWORD '$NEW_PASSWORD';"
    printf '%s' "$NEW_PASSWORD" > "$SECRETS_DIR/finops_readonly_password"
    chmod 600 "$SECRETS_DIR/finops_readonly_password"
    echo "New password written to $SECRETS_DIR/finops_readonly_password on this VM (not printed here)."
fi

echo ""
echo "Provisioning complete. To grant a partner access, append a line like"
echo "this to $SSH_DIR/authorized_keys (replace the key and comment):"
echo '  command="echo '"'"'no shell access'"'"'",no-pty,no-agent-forwarding,no-X11-forwarding,no-user-rc ssh-ed25519 AAAA... partner-name'
```

- [ ] **Step 2: Run it against the real VM**

Run:
```bash
scp scripts/provision-mitm-lab-readonly-user.sh root@128.140.57.172:/tmp/provision-mitm-lab-readonly-user.sh
ssh root@128.140.57.172 "bash /tmp/provision-mitm-lab-readonly-user.sh"
```
Expected: prints creation/setup confirmations, ending in "Provisioning complete." with the `authorized_keys` line template. **Do not print `NEW_PASSWORD` to this session's transcript** — the script itself never echoes it; don't add a debug print that would.

- [ ] **Step 3: Verify the user and SSH restriction independently**

Run: `ssh root@128.140.57.172 "id mitm-lab-readonly && ls -la /home/mitm-lab-readonly/.ssh"`
Expected: user exists, `.ssh` directory mode `700`, `authorized_keys` mode `600`, both owned by `mitm-lab-readonly`.

- [ ] **Step 4: Verify the rotated password file exists and is root-only, without ever printing its contents**

Run: `ssh root@128.140.57.172 "stat -c '%a %U' /root/.mitm-lab-admin/finops_readonly_password; wc -c < /root/.mitm-lab-admin/finops_readonly_password"`
Expected: `600 root`, and a non-zero byte count (confirms a real password was written, without ever displaying it).

- [ ] **Step 5: Commit the script (not the password, which never leaves the VM in a printable form)**

```bash
git add scripts/provision-mitm-lab-readonly-user.sh
git commit -m "feat(mitm-lab-admin): provision the restricted mitm-lab-readonly SSH user and rotate finops_readonly's password"
```

---

### Task 4: `setup-connection.ps1` — Windows keypair generation

**Files:**
- Create: `mitm-lab-admin-install/.claude/skills/mitm-lab-admin/scripts/setup-connection.ps1`

**Interfaces:**
- Consumes: nothing from earlier tasks directly (reads `admin-config.env` only to confirm it exists, doesn't need its contents yet).
- Produces: an SSH keypair at `$env:USERPROFILE\.ssh\mitm_lab_admin_ed25519` (private) / `.pub` (public) — Task 6's `start-tunnel.ps1` consumes this exact path.

- [ ] **Step 1: Write the script**

```powershell
# .claude/skills/mitm-lab-admin/scripts/setup-connection.ps1
# Generates an SSH keypair for connecting to the mitm-lab read-only
# database, if one doesn't already exist. Never reads or prints the
# private key's contents -- only ever references it by path. Prints the
# PUBLIC key for the user to send to the lab admin. See
# docs/superpowers/specs/2026-07-19-mitm-lab-admin-design.md.

$ErrorActionPreference = "Stop"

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
```

- [ ] **Step 2: Run it and verify it generates a real keypair and prints only the public half**

Run: `powershell -ExecutionPolicy Bypass -File mitm-lab-admin-install\.claude\skills\mitm-lab-admin\scripts\setup-connection.ps1`
Expected: prints the generation message, then a public key block starting with `ssh-ed25519`. Confirm: `Test-Path "$env:USERPROFILE\.ssh\mitm_lab_admin_ed25519"` and the `.pub` variant both return `True`. Confirm the script's own output never contains the string from the private key file (`Get-Content` was only ever called on `$PubKeyPath`, never `$KeyPath` — verify by reading the script, not just the output).

- [ ] **Step 3: Run it again and verify idempotency**

Run the same command again.
Expected: prints "SSH key already exists ... skipping generation." and still prints the same public key block — no new key generated, `Get-Item $KeyPath | Select-Object LastWriteTime` unchanged from Step 2.

- [ ] **Step 4: Commit**

```bash
git add mitm-lab-admin-install/.claude/skills/mitm-lab-admin/scripts/setup-connection.ps1
git commit -m "feat(mitm-lab-admin): add Windows SSH keypair generation script"
```

---

### Task 5: `start-tunnel.ps1` / `stop-tunnel.ps1` — Windows tunnel lifecycle

**Files:**
- Create: `mitm-lab-admin-install/.claude/skills/mitm-lab-admin/scripts/start-tunnel.ps1`
- Create: `mitm-lab-admin-install/.claude/skills/mitm-lab-admin/scripts/stop-tunnel.ps1`

**Interfaces:**
- Consumes: `admin-config.env` keys (`VM_HOST`, `SSH_PORT`, `SSH_USER`, `PG_PORT`) from Task 2; the SSH key path from Task 4 (`$env:USERPROFILE\.ssh\mitm_lab_admin_ed25519`).
- Produces: a detached SSH process forwarding local `15432` to the VM's Postgres; a PID file at `$env:TEMP\mitm-lab-admin-tunnel.pid` that `stop-tunnel.ps1` consumes to find and kill the right process.

- [ ] **Step 1: Write `start-tunnel.ps1`**

```powershell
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
    "-i", $KeyPath,
    "-o", "StrictHostKeyChecking=accept-new",
    "${sshUser}@${vmHost}"
)
$proc = Start-Process -FilePath "ssh" -ArgumentList $sshArgs -WindowStyle Hidden -PassThru
Start-Sleep -Seconds 2

if ($proc.HasExited) {
    throw "SSH tunnel process exited immediately (exit code $($proc.ExitCode)) -- run the same ssh command manually to see the real error: ssh $($sshArgs -join ' ')"
}

$proc.Id | Set-Content -Path $PidFile -NoNewline
Write-Host "Tunnel up: localhost:$LocalPort -> ${vmHost}:$pgPort (PID $($proc.Id))"
```

- [ ] **Step 2: Write `stop-tunnel.ps1`**

```powershell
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
```

- [ ] **Step 3: Run `start-tunnel.ps1` against the real VM (requires Task 3 complete) and verify the tunnel genuinely works**

First, temporarily put the real rotated password (from Task 3's VM-side file, read via SSH without printing it into a permanent local file) into a scratch location for this test — same never-print discipline used throughout this project:
```powershell
# scratch, not committed -- fetch the rotated password without printing it
ssh root@128.140.57.172 "cat /root/.mitm-lab-admin/finops_readonly_password" | Set-Content -Path "$env:TEMP\finops_readonly_password.txt" -NoNewline
```
Then, since a partner's own key isn't authorized yet at this point in development, temporarily add THIS machine's own `mitm-lab_admin_ed25519.pub` (from Task 4) to `mitm-lab-readonly`'s `authorized_keys` on the VM for testing purposes:
```powershell
$pubKey = Get-Content "$env:USERPROFILE\.ssh\mitm_lab_admin_ed25519.pub" -Raw
ssh root@128.140.57.172 "echo 'command=\"echo no shell access\",no-pty,no-agent-forwarding,no-X11-forwarding,no-user-rc $pubKey' >> /home/mitm-lab-readonly/.ssh/authorized_keys"
```
Run: `powershell -ExecutionPolicy Bypass -File mitm-lab-admin-install\.claude\skills\mitm-lab-admin\scripts\start-tunnel.ps1`
Expected: `Tunnel up: localhost:15432 -> 128.140.57.172:5432 (PID ...)`.

- [ ] **Step 4: Verify a real read-only query works over the tunnel**

Run: `$env:PGPASSWORD = (Get-Content "$env:TEMP\finops_readonly_password.txt" -Raw); psql -h localhost -p 15432 -U finops_readonly -d finops -c "select count(*) from raw_data;"`
Expected: a real row count, no connection error.

- [ ] **Step 5: Verify a write attempt genuinely fails at the database level**

Run: `psql -h localhost -p 15432 -U finops_readonly -d finops -c "insert into logs (level, source, event) values ('INFO', 'test', 'mitm-lab-admin-write-test');"`
Expected: `ERROR: permission denied for table logs` (or equivalent) — NOT success. This is the core safety guarantee; if this succeeds, stop and escalate, do not proceed.

- [ ] **Step 6: Verify shell access is genuinely blocked (the `command=` restriction actually works)**

Run: `ssh -i "$env:USERPROFILE\.ssh\mitm_lab_admin_ed25519" -p 22 mitm-lab-readonly@128.140.57.172`
Expected: prints `no shell access` and disconnects — does NOT drop into an interactive shell.

- [ ] **Step 7: Run `stop-tunnel.ps1` and verify cleanup**

Run: `powershell -ExecutionPolicy Bypass -File mitm-lab-admin-install\.claude\skills\mitm-lab-admin\scripts\stop-tunnel.ps1`
Expected: `Tunnel stopped and confirmed gone.` Confirm independently: the PID from Step 3 no longer appears in `Get-Process`.

- [ ] **Step 8: Remove the test-only authorized_keys entry added in Step 3 (this machine's key was only for testing, not real partner access)**

```powershell
ssh root@128.140.57.172 "grep -v '$(Get-Content "$env:USERPROFILE\.ssh\mitm_lab_admin_ed25519.pub" -Raw)' /home/mitm-lab-readonly/.ssh/authorized_keys > /tmp/ak_filtered && mv /tmp/ak_filtered /home/mitm-lab-readonly/.ssh/authorized_keys && chown mitm-lab-readonly:mitm-lab-readonly /home/mitm-lab-readonly/.ssh/authorized_keys && chmod 600 /home/mitm-lab-readonly/.ssh/authorized_keys"
```
Verify: `ssh root@128.140.57.172 "cat /home/mitm-lab-readonly/.ssh/authorized_keys"` shows it empty again (or absent this test key).
Remove the scratch password file: `Remove-Item "$env:TEMP\finops_readonly_password.txt" -Force`

- [ ] **Step 9: Commit**

```bash
git add mitm-lab-admin-install/.claude/skills/mitm-lab-admin/scripts/start-tunnel.ps1
git add mitm-lab-admin-install/.claude/skills/mitm-lab-admin/scripts/stop-tunnel.ps1
git commit -m "feat(mitm-lab-admin): add Windows tunnel start/stop scripts, live-verified against the real VM"
```

---

### Task 6: Query reference doc

**Files:**
- Create: `mitm-lab-admin-install/.claude/skills/mitm-lab-admin/reference/querying-captured-data.md`

**Interfaces:**
- Consumes: a working tunnel (Task 5) to verify the documented JSONB paths against real data.

- [ ] **Step 1: Write the reference doc**

```markdown
# Querying captured Claude traffic data

This explains the data model so you (the agent) can help the user query,
aggregate, and explore it -- explain this conversationally rather than
dumping raw schema at them.

## What's actually populated

- **`sessions`** -- one row per Claude Code session. Columns:
  `session_id` (text, primary key), `account_user` (the Anthropic org
  identifier), `started_at`, `updated_at`, `turn_count`.
- **`raw_data`** -- one row per captured API call. The interesting column
  is `data` (jsonb) -- the full captured request/response, verbatim.
  Also has `session_id` (references `sessions`), `path`, `captured_at`,
  `request_id`.

## What's NOT populated -- don't be confused by empty results

- **`token_counters`** and **`turn_classification`** exist in the schema
  (built for a different, offline batch-processing pipeline) but are
  never written by the live capture path this data comes from. If a
  query against these comes back empty, that's expected, not a bug in
  your query.
- `sessions.classification` and `sessions.task_ids` (jsonb columns) are
  also unpopulated for the same reason.

## Reaching into `raw_data.data` (jsonb)

The shape is `{"ts": ..., "request": {...}, "response": {...}}`. Useful
paths:

```sql
-- the request path, e.g. '/v1/messages?beta=true'
data->'request'->>'path'

-- the HTTP method
data->'request'->>'method'

-- request headers (redacted -- see below)
data->'request'->'headers'

-- response status code
(data->'response'->>'status')::int

-- response body (present for non-streaming responses)
data->'response'->'body'

-- for streaming (SSE) responses, the parsed event list instead
data->'response'->'sse_events'
```

## Redaction -- expected, not a bug

`Authorization`, `x-api-key`, `Cookie`, and similar headers are already
truncated and redacted client-side before this data ever reached the
database (only the first 14 characters are kept, then `...REDACTED`).
If a query surfaces a header like this, that's the captured, correct
value -- not missing data.

## Starter queries

```sql
-- Most recent sessions
select session_id, account_user, turn_count, updated_at
from sessions
order by updated_at desc
limit 20;

-- Requests in the last 24 hours
select id, session_id, path, captured_at
from raw_data
where captured_at > now() - interval '24 hours'
order by captured_at desc;

-- Count of requests by path
select data->'request'->>'path' as path, count(*)
from raw_data
group by 1
order by 2 desc;

-- Response status code distribution
select (data->'response'->>'status')::int as status, count(*)
from raw_data
group by 1
order by 2 desc;

-- A single session's full turn-by-turn history
select id, captured_at, data->'request'->>'path' as path,
       (data->'response'->>'status')::int as status
from raw_data
where session_id = '<session_id>'
order by captured_at asc;
```

## This connection cannot write

The `finops_readonly` role has no `INSERT`/`UPDATE`/`DELETE`/DDL grants
at all -- any write attempt fails with a permissions error at the
database level, regardless of what's asked. Don't try to work around
this; it's intentional.
```

- [ ] **Step 2: Verify the documented JSONB paths against real data over the tunnel**

Requires Task 5's tunnel working and the test-authorized_keys entry temporarily re-added (same pattern as Task 5 Step 3, or reuse the same session if run immediately after Task 5).
Run: `psql -h localhost -p 15432 -U finops_readonly -d finops -c "select data->'request'->>'path' as path, (data->'response'->>'status')::int as status from raw_data order by captured_at desc limit 3;"`
Expected: real paths (e.g. `/v1/messages?beta=true`) and real status codes (e.g. `200`) — confirms the documented paths are accurate, not guessed.

- [ ] **Step 3: Commit**

```bash
git add mitm-lab-admin-install/.claude/skills/mitm-lab-admin/reference/querying-captured-data.md
git commit -m "feat(mitm-lab-admin): add query reference doc, verified against real captured data"
```

---

### Task 7: Windows hands-on verification (fresh setup, idempotent re-run, full query cycle)

**Files:** none created — this task is a verification pass against Tasks 1-6's real scripts on real hardware.

**Interfaces:**
- Consumes: all prior Windows-track tasks.

- [ ] **Step 1: Fresh setup flow**

If `$env:USERPROFILE\.ssh\mitm_lab_admin_ed25519` already exists from Task 4's testing, temporarily rename it aside (`Rename-Item` both key files) to genuinely test the fresh-generation path, then restore afterward -- OR treat Task 4 Step 2's already-passing fresh-generation test as sufficient and skip re-testing that specific path here; focus this step on the parts not yet tested end-to-end together.

Run `setup-connection.ps1` → `start-tunnel.ps1` → a real query → `stop-tunnel.ps1` as one continuous flow (re-adding the test key to `authorized_keys` temporarily, same as Task 5 Step 3, then removing it again at the end, same as Task 5 Step 8).
Expected: each step succeeds as already individually verified in Tasks 4-6; confirms they compose correctly end-to-end, not just in isolation.

- [ ] **Step 2: Idempotent re-run of `start-tunnel.ps1`**

With a tunnel already running, run `start-tunnel.ps1` again.
Expected: `Tunnel already running (PID ...) -- skipping.` — no duplicate SSH process. Confirm: only one `ssh` process in `Get-Process ssh` (or equivalent) matching the tunnel's arguments.

- [ ] **Step 3: Clean up the test-only authorized_keys entry one final time**

Same as Task 5 Step 8 — confirm no leftover test entries remain in `mitm-lab-readonly`'s `authorized_keys` on the VM after this verification pass.

No commit — this task produces no file changes, only verification evidence (report results in the task's completion notes).

---

### Task 8: macOS scripts (design-complete, unverified on real hardware)

**Files:**
- Create: `mitm-lab-admin-install/.claude/skills/mitm-lab-admin/scripts/setup-connection.sh`
- Create: `mitm-lab-admin-install/.claude/skills/mitm-lab-admin/scripts/start-tunnel.sh`
- Create: `mitm-lab-admin-install/.claude/skills/mitm-lab-admin/scripts/stop-tunnel.sh`

**Interfaces:**
- Mirrors Tasks 4-5's Windows scripts exactly in behavior and config keys consumed.
- **Status: implemented per spec, NOT run on real macOS hardware. Do not treat as functionally complete until tested on real hardware — no dedicated macOS hardware-verification task exists in this plan; note this gap explicitly in the task's report and treat as a known, carried-forward limitation (same posture as `mitm-local-capture-install/install.sh`, which has its own dedicated verification task in a separate plan — this skill is lower-risk (no CA trust, no persistent process) so a full dedicated task is not warranted, but real-hardware testing before wide distribution is still recommended).**

- [ ] **Step 1: Write `setup-connection.sh`**

```bash
#!/usr/bin/env bash
# .claude/skills/mitm-lab-admin/scripts/setup-connection.sh
# Generates an SSH keypair for connecting to the mitm-lab read-only
# database, if one doesn't already exist. Never reads or prints the
# private key's contents -- only ever references it by path. Prints the
# PUBLIC key for the user to send to the lab admin.
set -euo pipefail

KEY_PATH="$HOME/.ssh/mitm_lab_admin_ed25519"
PUB_KEY_PATH="${KEY_PATH}.pub"

if [ -f "$KEY_PATH" ]; then
    echo "SSH key already exists at $KEY_PATH -- skipping generation."
else
    echo "Generating a new SSH keypair at $KEY_PATH (no passphrase -- this authenticates an unattended tunnel, and the private key never leaving this machine is the actual security boundary, not a passphrase on top of it)..."
    mkdir -p "$(dirname "$KEY_PATH")"
    ssh-keygen -t ed25519 -f "$KEY_PATH" -N "" -q
    if [ ! -f "$KEY_PATH" ]; then
        echo "ERROR: ssh-keygen did not produce a key at $KEY_PATH" >&2
        exit 1
    fi
fi

echo ""
echo "Your PUBLIC key (safe to share -- send this to the lab admin):"
echo "----------------------------------------------------------------"
cat "$PUB_KEY_PATH"
echo "----------------------------------------------------------------"
echo ""
echo "Send the block above to the lab admin (Slack, email, whatever)."
echo "Wait for them to confirm your access is granted before running start-tunnel.sh."
```

- [ ] **Step 2: Write `start-tunnel.sh`**

```bash
#!/usr/bin/env bash
# .claude/skills/mitm-lab-admin/scripts/start-tunnel.sh
# Opens a detached SSH tunnel forwarding localhost:15432 to the VM's
# Postgres. Not persistent across reboot/logout by design.
set -euo pipefail

BUNDLE_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../../../.." && pwd)"
CONFIG_PATH="$BUNDLE_ROOT/admin-config.env"
KEY_PATH="$HOME/.ssh/mitm_lab_admin_ed25519"
PID_FILE="/tmp/mitm-lab-admin-tunnel.pid"
LOCAL_PORT=15432

if [ ! -f "$CONFIG_PATH" ]; then
    echo "ERROR: $CONFIG_PATH not found -- run this from the downloaded bundle location." >&2
    exit 1
fi
if [ ! -f "$KEY_PATH" ]; then
    echo "ERROR: no SSH key found at $KEY_PATH -- run setup-connection.sh first." >&2
    exit 1
fi

VM_HOST=$(grep '^VM_HOST=' "$CONFIG_PATH" | cut -d= -f2-)
SSH_PORT=$(grep '^SSH_PORT=' "$CONFIG_PATH" | cut -d= -f2-)
SSH_USER=$(grep '^SSH_USER=' "$CONFIG_PATH" | cut -d= -f2-)
PG_PORT=$(grep '^PG_PORT=' "$CONFIG_PATH" | cut -d= -f2-)
if [ -z "$VM_HOST" ] || [ -z "$SSH_PORT" ] || [ -z "$SSH_USER" ] || [ -z "$PG_PORT" ]; then
    echo "ERROR: $CONFIG_PATH is missing VM_HOST, SSH_PORT, SSH_USER, or PG_PORT." >&2
    exit 1
fi

if [ -f "$PID_FILE" ]; then
    existing_pid=$(cat "$PID_FILE")
    if kill -0 "$existing_pid" 2>/dev/null; then
        echo "Tunnel already running (PID $existing_pid) -- skipping."
        echo "Tunnel up: localhost:$LOCAL_PORT -> ${VM_HOST}:${PG_PORT}"
        exit 0
    else
        rm -f "$PID_FILE"
    fi
fi

ssh -N -L "${LOCAL_PORT}:localhost:${PG_PORT}" -p "$SSH_PORT" -i "$KEY_PATH" \
    -o StrictHostKeyChecking=accept-new \
    "${SSH_USER}@${VM_HOST}" &
tunnel_pid=$!
sleep 2

if ! kill -0 "$tunnel_pid" 2>/dev/null; then
    echo "ERROR: SSH tunnel process exited immediately -- run the ssh command manually to see the real error." >&2
    exit 1
fi

echo "$tunnel_pid" > "$PID_FILE"
echo "Tunnel up: localhost:$LOCAL_PORT -> ${VM_HOST}:${PG_PORT} (PID $tunnel_pid)"
```

- [ ] **Step 3: Write `stop-tunnel.sh`**

```bash
#!/usr/bin/env bash
# .claude/skills/mitm-lab-admin/scripts/stop-tunnel.sh
# Kills the tunnel started by start-tunnel.sh and verifies it's actually
# gone rather than assuming the kill succeeded.
set -uo pipefail

PID_FILE="/tmp/mitm-lab-admin-tunnel.pid"

if [ ! -f "$PID_FILE" ]; then
    echo "No tunnel PID file found -- nothing to stop."
    exit 0
fi

tunnel_pid=$(cat "$PID_FILE")
if kill -0 "$tunnel_pid" 2>/dev/null; then
    kill "$tunnel_pid" 2>/dev/null || true
    sleep 1
fi
rm -f "$PID_FILE"

if kill -0 "$tunnel_pid" 2>/dev/null; then
    echo "FAILED: process $tunnel_pid is still running after kill."
    exit 1
else
    echo "Tunnel stopped and confirmed gone."
fi
```

- [ ] **Step 4: Static review**

Run: `shellcheck mitm-lab-admin-install/.claude/skills/mitm-lab-admin/scripts/setup-connection.sh mitm-lab-admin-install/.claude/skills/mitm-lab-admin/scripts/start-tunnel.sh mitm-lab-admin-install/.claude/skills/mitm-lab-admin/scripts/stop-tunnel.sh` (Docker `koalaman/shellcheck:stable` if no local install, matching the pattern already used for `mitm-local-capture-install/install.sh`'s review).
Expected: no errors. Pay particular attention to the `BUNDLE_ROOT` path-depth arithmetic in `start-tunnel.sh` (`scripts/../../../..`) — verify it empirically against the real directory tree (`mitm-lab-admin-install/.claude/skills/mitm-lab-admin/scripts/` → 4 hops to `mitm-lab-admin-install/`), the exact bug class that was found and fixed twice already in this project's other skill (once in `install.ps1`, once in `install.sh`) — do not repeat it a third time.

- [ ] **Step 5: Commit**

```bash
git add mitm-lab-admin-install/.claude/skills/mitm-lab-admin/scripts/setup-connection.sh
git add mitm-lab-admin-install/.claude/skills/mitm-lab-admin/scripts/start-tunnel.sh
git add mitm-lab-admin-install/.claude/skills/mitm-lab-admin/scripts/stop-tunnel.sh
git commit -m "feat(mitm-lab-admin): add macOS connection scripts (design-complete, UNVERIFIED on real hardware)"
```

---

### Task 9: Package for distribution

**Files:**
- Modify: `mitm-lab-admin-install/README.md` (final polish pass, if needed)
- Create (locally, uncommitted): `mitm-lab-admin-install.zip`

**Interfaces:**
- Consumes: the complete, committed state of `mitm-lab-admin-install/` from Tasks 1-8.

- [ ] **Step 1: Cross-check the bundle structure against this plan's File Structure section**

Run: `Get-ChildItem -Recurse mitm-lab-admin-install | Select-Object FullName`
Expected: `README.md`, `admin-config.env`, `SKILL.md`, all 6 OS scripts (3 Windows + 3 macOS), and the reference doc all present.

- [ ] **Step 2: Confirm no real secret is present in the committed bundle**

Run: `git show HEAD:mitm-lab-admin-install/admin-config.env`
Expected: `PG_PASSWORD=REPLACE_WITH_ROTATED_FINOPS_READONLY_PASSWORD` — the placeholder, not the real rotated password, in git history.

- [ ] **Step 3: Fill in the real rotated password in a local, uncommitted working copy and zip**

```powershell
# fetch the rotated password without printing it, write directly into the local file
ssh root@128.140.57.172 "cat /root/.mitm-lab-admin/finops_readonly_password" | Out-File -FilePath scratch_password.txt -Encoding ascii -NoNewline
$realPassword = Get-Content scratch_password.txt -Raw
(Get-Content mitm-lab-admin-install\admin-config.env -Raw) -replace 'PG_PASSWORD=.*', "PG_PASSWORD=$realPassword" | Set-Content mitm-lab-admin-install\admin-config.env -NoNewline
Remove-Item scratch_password.txt -Force

Compress-Archive -Path "mitm-lab-admin-install" -DestinationPath "mitm-lab-admin-install.zip" -Force
```
Confirm via `git status` that `admin-config.env` shows as modified-but-unstaged, never staged or committed.

- [ ] **Step 4: Revert the working tree back to the placeholder immediately after zipping**

```bash
git checkout -- mitm-lab-admin-install/admin-config.env
git status --short  # expect clean
```

- [ ] **Step 5: Verify the zip contents are exactly right (no stray `__pycache__`-equivalent artifacts, no leftover scratch files)**

Run a directory listing of the zip contents and confirm it matches exactly what Step 1 found on disk, nothing more.

- [ ] **Step 6: Commit the final README polish only (never the zip or the real-password file)**

```bash
git add mitm-lab-admin-install/README.md
git commit -m "docs(mitm-lab-admin): final README polish for distribution"
```
(Skip this commit if Step 1's README needed no changes.)

---

## Self-Review

**Spec coverage:**
- Distribution model (bundle, not manual walkthrough) → Task 1.
- Package structure → Tasks 1, 2, 4-8.
- Dedicated non-root, port-forward-only SSH user → Task 3, live-verified in Task 5 Step 6.
- Password rotation off the committed dev value → Task 3.
- Keypair generation, never reading the private key → Task 4 (Windows) / Task 8 (macOS).
- On-demand, non-persistent tunnel → Task 5 (Windows) / Task 8 (macOS).
- Real DB-level read-only enforcement → verified live in Task 5 Step 5 (write attempt genuinely fails).
- Query reference doc → Task 6, verified against real data.
- README/SKILL.md safety-block framing → Task 1.
- Uninstall/cleanup (stop-tunnel, verify-after-cleanup) → Task 5 Step 7 / Task 8 Step 3.
- Testing section (fresh setup, idempotent re-run, live tunnel, live query, live write-failure, live shell-block, uninstall) → Task 5, Task 7.
- Out-of-scope items (admin-side key tooling, per-partner DB credentials, tunnel persistence) → none of this plan's tasks build them; confirmed no task creates them.

**Placeholder scan:** no "TBD"/"fill in later" strings; every step has complete, runnable code or a fully specified manual verification command with an exact expected result. The one genuine unknown (exact Postgres container name on the VM) is resolved via an explicit discovery step (`docker ps --filter name=postgres`) inside Task 3's script itself, not guessed or left as a placeholder.

**Type/naming consistency:** `$VM_HOST`/`VM_HOST`, `$SSH_USER`/`SSH_USER` (`mitm-lab-readonly`), the tunnel local port (`15432`), and the SSH key path (`~/.ssh/mitm_lab_admin_ed25519` both OSes) are used identically across Task 2 (config keys) ↔ Task 4/8 (key generation) ↔ Task 5/8 (tunnel scripts) ↔ Task 3 (the VM-side user those scripts connect to) — verified by re-reading each task's Interfaces block against the others.

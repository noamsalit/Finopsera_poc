# Remote DB + Ingest API Deployment Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Move Postgres + the ingest API from "running locally on Noam's laptop" to a real, always-on Hetzner Cloud VM with a public IP, migrating today's captured data onto it.

**Architecture:** A single Hetzner CX23 VM (renamed from CX22 by Hetzner after this plan was written -- same specs) (Ubuntu 24.04, fsn1), firewalled to expose only SSH (22) and the ingest API (8090) — Postgres (5432) is never internet-facing. Provisioned via a plain bash script driving the `hcloud` CLI. Software deployed is the exact same Docker Compose stack already built and validated locally today, unmodified except the ingest API's bind address and fresh TLS cert/token for the real IP.

**Tech Stack:** Hetzner Cloud (`hcloud` CLI), Docker + Docker Compose, Postgres 17, bash (provisioning + remote setup scripts — this is Linux-target work, unlike this project's existing `.ps1` scripts which configure the Windows client side).

## Global Constraints

- Provider: Hetzner Cloud, region `fsn1` (Nuremberg), server type `cx23`, image `ubuntu-24.04`.
- Firewall: inbound 22 and 8090 only; everything else (including 5432) denied; outbound open.
- Hetzner's built-in automatic server backups enabled on the VM.
- Provisioning via `hcloud` CLI script, not Terraform.
- `HCLOUD_TOKEN` and the Hetzner SSH key are never committed — read from a local gitignored file, matching this project's established secrets pattern (`.mitm-lab/connection.env`).
- The remote deployment uses a **fresh** ingest-API TLS cert (SAN = the VM's real IP) and a **fresh** ingest token — today's local-test cert/token (SAN `127.0.0.1`) are not reused.
- Today's locally-captured data (1000+ rows, including the 4 confirmed Desktop-surface test captures) is migrated onto the remote DB, not discarded.
- Full spec: `docs/superpowers/specs/2026-07-13-remote-db-api-deployment-design.md`.

## Prerequisite (blocks Task 1 — user-performed, not part of any task below)

Before Task 1 can run, Noam must:
1. Create a Hetzner Cloud account, add a payment method, create a Project.
2. In that project: Security → API Tokens → generate a Read & Write token named `mitm-lab-provisioning`.
3. Save the token to a local, gitignored file at `llm-traffic-lab/.hetzner-lab/token` (create the `.hetzner-lab/` directory if it doesn't exist; the file should contain only the raw token, no quotes, no trailing content beyond a single trailing newline is fine).

Task 1's first step verifies this file exists and is non-empty before doing anything else.

---

### Task 1: Provision the Hetzner VM

**Files:**
- Create: `scripts/provision-hetzner-vm.sh`
- Modify: `.gitignore` (add `.hetzner-lab/`)

**Interfaces:**
- Consumes: `.hetzner-lab/token` (from the Prerequisite above).
- Produces: a running Hetzner VM reachable via SSH, with the firewall from Global Constraints attached; writes its public IP to `.hetzner-lab/vm-ip.txt` (plain text, one line, no trailing content beyond a newline). Later tasks read this file to know where to SSH/scp to.

**Context:** `hcloud` is Hetzner's official CLI. On Windows, install it via `winget` (same pattern already used in this project for installing `psql` — see the superseded `docs/specs/mitm-lab-connect-skill.md`). All commands below run from `llm-traffic-lab/` in PowerShell, but the script itself is bash (run via Git Bash, already present on this machine — confirmed working throughout today's session for `openssl`, `docker compose`, etc.).

- [ ] **Step 1: Add `.hetzner-lab/` to `.gitignore`**

```gitignore
# .gitignore (append)
.hetzner-lab/
```

- [ ] **Step 2: Install the `hcloud` CLI**

Run:
```powershell
winget install --id Hetzner.hcloud-cli -e
```
Expected: installs cleanly; then verify:
```powershell
hcloud version
```
Expected: prints a version string (e.g. `hcloud version 1.4x.x`), no error.

- [ ] **Step 3: Write the provisioning script**

```bash
#!/usr/bin/env bash
# scripts/provision-hetzner-vm.sh
# One-time provisioning of the remote Postgres + ingest API VM on
# Hetzner Cloud. Idempotent -- safe to re-run; skips resources that
# already exist. See
# docs/superpowers/specs/2026-07-13-remote-db-api-deployment-design.md.
set -euo pipefail

TOKEN_FILE=".hetzner-lab/token"
if [ ! -s "$TOKEN_FILE" ]; then
  echo "Missing or empty $TOKEN_FILE -- create a Hetzner API token first (see the plan's Prerequisite section)." >&2
  exit 1
fi
export HCLOUD_TOKEN
HCLOUD_TOKEN="$(cat "$TOKEN_FILE")"

VM_NAME="finops-mitm-lab"
SSH_KEY_NAME="finops-mitm-lab-admin"
FIREWALL_NAME="finops-mitm-lab-fw"
REGION="fsn1"
SERVER_TYPE="cx23"
IMAGE="ubuntu-24.04"
SSH_PUB_KEY_PATH="${SSH_PUB_KEY_PATH:-$HOME/.ssh/id_ed25519.pub}"
SSH_PRIV_KEY_PATH="${SSH_PUB_KEY_PATH%.pub}"

if [ ! -f "$SSH_PUB_KEY_PATH" ]; then
  echo "No SSH key found at $SSH_PUB_KEY_PATH -- generating one (no passphrase, for scripted admin access)."
  ssh-keygen -t ed25519 -N "" -f "$SSH_PRIV_KEY_PATH"
fi

if ! hcloud ssh-key describe "$SSH_KEY_NAME" >/dev/null 2>&1; then
  echo "Creating Hetzner SSH key resource: $SSH_KEY_NAME"
  hcloud ssh-key create --name "$SSH_KEY_NAME" --public-key-from-file "$SSH_PUB_KEY_PATH"
else
  echo "SSH key resource $SSH_KEY_NAME already exists, skipping."
fi

if ! hcloud firewall describe "$FIREWALL_NAME" >/dev/null 2>&1; then
  echo "Creating firewall: $FIREWALL_NAME"
  hcloud firewall create --name "$FIREWALL_NAME"
  hcloud firewall add-rule "$FIREWALL_NAME" --direction in --protocol tcp --port 22 --source-ips 0.0.0.0/0 --source-ips ::/0
  hcloud firewall add-rule "$FIREWALL_NAME" --direction in --protocol tcp --port 8090 --source-ips 0.0.0.0/0 --source-ips ::/0
else
  echo "Firewall $FIREWALL_NAME already exists, skipping."
fi

if ! hcloud server describe "$VM_NAME" >/dev/null 2>&1; then
  echo "Creating VM: $VM_NAME"
  hcloud server create \
    --name "$VM_NAME" \
    --type "$SERVER_TYPE" \
    --image "$IMAGE" \
    --location "$REGION" \
    --ssh-key "$SSH_KEY_NAME" \
    --firewall "$FIREWALL_NAME"
  echo "Enabling automatic backups"
  hcloud server enable-backup "$VM_NAME"
else
  echo "VM $VM_NAME already exists, skipping creation."
fi

VM_IP="$(hcloud server ip "$VM_NAME")"
echo "$VM_IP" > .hetzner-lab/vm-ip.txt
echo "VM ready. Public IP: $VM_IP (written to .hetzner-lab/vm-ip.txt)"
```

- [ ] **Step 4: Run it**

Run (from `llm-traffic-lab/`, in Git Bash):
```bash
mkdir -p .hetzner-lab
chmod +x scripts/provision-hetzner-vm.sh
./scripts/provision-hetzner-vm.sh
```
Expected: ends with `VM ready. Public IP: <ip> (written to .hetzner-lab/vm-ip.txt)`. If it fails at the token check, stop and get the token file created first (see Prerequisite) rather than improvising a different auth method.

- [ ] **Step 5: Verify SSH access and the firewall**

Run:
```bash
ssh -o StrictHostKeyChecking=accept-new root@"$(cat .hetzner-lab/vm-ip.txt)" 'echo ssh-ok'
```
Expected: `ssh-ok` (after accepting the host key on first connect).

Run:
```bash
hcloud firewall describe finops-mitm-lab-fw
```
Expected: shows exactly two inbound rules, TCP 22 and TCP 8090, both `0.0.0.0/0, ::/0` — confirm no other inbound ports are listed.

- [ ] **Step 6: Commit**

```bash
git add scripts/provision-hetzner-vm.sh .gitignore
git commit -m "feat(deploy): provision the Hetzner VM for remote Postgres + ingest API"
```

---

### Task 2: Install Docker on the VM and bring up Postgres (auto-applies the role split)

**Files:**
- Create: `scripts/setup-remote-docker.sh`
- Create: `attribution/tests/test_finops_readonly_remote.py`

**Interfaces:**
- Consumes: `.hetzner-lab/vm-ip.txt` from Task 1.
- Produces: a running `finops-postgres` container on the VM, reachable at `127.0.0.1:5432` **on the VM only** (not the public internet — matches the firewall), with `finops_admin`/`finops_readonly` already set up via the auto-run `sql/003_finops_readonly_and_admin_role.sql`. Later tasks depend on this container being up before restoring data (Task 3) and before building/starting the ingest API (Task 5).

**Context:** `attribution/docker-compose.yml`'s `volumes: - ./sql:/docker-entrypoint-initdb.d:ro` means Postgres runs every `.sql` file in that directory automatically, in filename order, the first time its data directory is empty — this includes `003_finops_readonly_and_admin_role.sql`, so the role split happens automatically on first boot here. No separate manual SQL step is needed on the remote VM.

- [ ] **Step 1: Write the remote Docker setup script**

```bash
#!/usr/bin/env bash
# scripts/setup-remote-docker.sh
# Installs Docker + Compose plugin on a fresh Ubuntu 24.04 VM. Run ON
# the VM (this script gets copied up and executed via ssh in Step 2
# below) -- not on the local machine.
set -euo pipefail

if command -v docker >/dev/null 2>&1; then
  echo "Docker already installed, skipping."
else
  apt-get update
  apt-get install -y ca-certificates curl
  install -m 0755 -d /etc/apt/keyrings
  curl -fsSL https://download.docker.com/linux/ubuntu/gpg -o /etc/apt/keyrings/docker.asc
  chmod a+r /etc/apt/keyrings/docker.asc
  echo \
    "deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/docker.asc] https://download.docker.com/linux/ubuntu \
    $(. /etc/os-release && echo "$VERSION_CODENAME") stable" \
    > /etc/apt/sources.list.d/docker.list
  apt-get update
  apt-get install -y docker-ce docker-ce-cli containerd.io docker-compose-plugin
fi

docker --version
docker compose version
mkdir -p /opt/finops-mitm-lab
echo "Docker ready. App directory: /opt/finops-mitm-lab"
```

- [ ] **Step 2: Copy it up and run it**

Run (from `llm-traffic-lab/`):
```bash
VM_IP="$(cat .hetzner-lab/vm-ip.txt)"
scp scripts/setup-remote-docker.sh root@"$VM_IP":/root/setup-remote-docker.sh
ssh root@"$VM_IP" 'bash /root/setup-remote-docker.sh'
```
Expected: ends with `Docker ready. App directory: /opt/finops-mitm-lab`.

- [ ] **Step 3: Copy the Postgres compose stack up and start it**

Run:
```bash
VM_IP="$(cat .hetzner-lab/vm-ip.txt)"
scp -r attribution root@"$VM_IP":/opt/finops-mitm-lab/attribution
ssh root@"$VM_IP" 'cd /opt/finops-mitm-lab && docker compose -f attribution/docker-compose.yml up -d'
```
Expected: no errors; container starts.

- [ ] **Step 4: Wait for health, confirm the role split ran**

Run:
```bash
VM_IP="$(cat .hetzner-lab/vm-ip.txt)"
ssh root@"$VM_IP" 'cd /opt/finops-mitm-lab && docker compose -f attribution/docker-compose.yml ps'
```
Expected: `finops-postgres` shows `healthy` (may need a few seconds/retries — wait and re-run if still `starting`).

Run:
```bash
ssh root@"$VM_IP" "cd /opt/finops-mitm-lab && docker compose -f attribution/docker-compose.yml exec -T postgres psql -U finops_admin -d finops -c \"select rolname from pg_roles where rolname like 'finops_%' order by rolname;\""
```
Expected:
```
   rolname
---------------
 finops_admin
 finops_readonly
(2 rows)
```
If this doesn't show both roles, stop -- something about the init-script mount didn't work as expected; don't proceed to Task 3 with an unverified role split.

- [ ] **Step 5: Write the remote-pointed role-split test**

```python
# attribution/tests/test_finops_readonly_remote.py
"""Same assertions as test_finops_readonly.py, but pointed at the
remote VM through the SSH tunnel used for admin access -- this is the
first real end-to-end exercise of that path, not just the role split
itself. Run manually (not part of the default local pytest run): the
SSH tunnel must be started first, see the Run instructions below."""
import psycopg
import pytest

# Requires: ssh -N -L 15432:localhost:5432 root@<VM_IP>  (running in another terminal)
READONLY_DSN = "host=localhost port=15432 dbname=finops user=finops_readonly password=finops_readonly_dev connect_timeout=3"
ADMIN_DSN = "host=localhost port=15432 dbname=finops user=finops_admin password=finops_admin_dev connect_timeout=3"


@pytest.fixture()
def both_reachable():
    try:
        psycopg.connect(READONLY_DSN).close()
        psycopg.connect(ADMIN_DSN).close()
    except Exception:
        pytest.skip("Remote Postgres not reachable on localhost:15432 -- "
                     "start the SSH tunnel first: ssh -N -L 15432:localhost:5432 root@<VM_IP>")


def test_finops_readonly_can_read_remote(both_reachable):
    with psycopg.connect(READONLY_DSN) as conn, conn.cursor() as cur:
        cur.execute("select count(*) from sessions")
        assert cur.fetchone() is not None


def test_finops_readonly_cannot_write_remote(both_reachable):
    with psycopg.connect(READONLY_DSN) as conn, conn.cursor() as cur:
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            cur.execute(
                "insert into sessions (session_id) values ('TEST-REMOTE-READONLY-CHECK')"
            )
        conn.rollback()


def test_finops_admin_can_write_remote(both_reachable):
    with psycopg.connect(ADMIN_DSN) as conn, conn.cursor() as cur:
        cur.execute(
            "insert into sessions (session_id) values ('TEST-REMOTE-ADMIN-WRITE-CHECK') "
            "on conflict (session_id) do nothing"
        )
        conn.commit()
        cur.execute("delete from sessions where session_id = 'TEST-REMOTE-ADMIN-WRITE-CHECK'")
        conn.commit()
```

- [ ] **Step 6: Run it against the real SSH tunnel**

In one terminal (leave running):
```bash
ssh -N -L 15432:localhost:5432 root@"$(cat .hetzner-lab/vm-ip.txt)"
```
In another terminal:
```bash
pytest attribution/tests/test_finops_readonly_remote.py -v
```
Expected: `3 passed`.

- [ ] **Step 7: Commit**

```bash
git add scripts/setup-remote-docker.sh attribution/tests/test_finops_readonly_remote.py
git commit -m "feat(deploy): install Docker on the VM, bring up remote Postgres, verify role split over SSH tunnel"
```

---

### Task 3: Migrate local captured data to the remote Postgres

**Files:**
- Create: `scripts/migrate-data-to-remote.sh`

**Interfaces:**
- Consumes: the remote Postgres from Task 2 (already schema'd and role-split, but empty).
- Produces: the remote `finops` database populated with all of today's locally-captured rows. Later tasks (and all future capture) build on this as the real starting dataset.

**Context:** Use `pg_dump --data-only --no-owner --no-privileges` against the **local** Postgres — data only, since the remote already has the schema (created by the same `sql/001_schema.sql`/`002_logs.sql` that ran locally). A full schema+data dump would fail with "relation already exists" against the remote's already-initialized schema.

**Important — local capture is still live while this runs.** `mitmdump` may still be actively writing to the local `raw_data` table throughout this migration (background Desktop traffic, the session's own conversation, etc.), so `select count(*) from raw_data` on the local side is a moving target, not a stable number — it will keep climbing even after the dump completes. The dump itself is a single consistent point-in-time snapshot (Postgres MVCC), so its row count is fixed the instant `pg_dump` starts. **Verify against that snapshot count, captured by the script itself at dump time — never against a fresh, separately-run local count query**, which will almost always disagree with the remote by however many rows landed locally in the intervening time and is not a real discrepancy.

- [ ] **Step 1: Write the migration script**

```bash
#!/usr/bin/env bash
# scripts/migrate-data-to-remote.sh
# One-time migration of locally-captured data onto the fresh remote
# Postgres. Data-only dump/restore -- the remote schema already exists
# (created by the same sql/001+002 that ran locally, mounted as
# Postgres init scripts on both sides).
#
# Local capture may still be running while this executes, so the local
# raw_data count is a moving target -- this script captures the row
# count of the dump's own snapshot (COUNT_FILE) at dump time, which is
# the correct number to verify the remote against, not a fresh local
# count taken after the fact.
set -euo pipefail

VM_IP="$(cat .hetzner-lab/vm-ip.txt)"
DUMP_FILE=".hetzner-lab/finops-data-dump.sql"
COUNT_FILE=".hetzner-lab/migrated-row-count.txt"

echo "Snapshotting the local row count immediately before dumping..."
docker compose -f attribution/docker-compose.yml exec -T postgres \
  psql -U finops_admin -d finops -t -A -c "select count(*) from raw_data;" \
  > "$COUNT_FILE"
echo "Snapshot count: $(cat "$COUNT_FILE")"

echo "Dumping local data (data-only)..."
docker compose -f attribution/docker-compose.yml exec -T postgres \
  pg_dump -U finops_admin -d finops --data-only --no-owner --no-privileges \
  > "$DUMP_FILE"

echo "Copying dump to the VM..."
scp "$DUMP_FILE" root@"$VM_IP":/root/finops-data-dump.sql

echo "Restoring on the remote Postgres..."
ssh root@"$VM_IP" '
  cd /opt/finops-mitm-lab &&
  docker compose -f attribution/docker-compose.yml cp /root/finops-data-dump.sql postgres:/tmp/dump.sql &&
  docker compose -f attribution/docker-compose.yml exec -T postgres \
    psql -U finops_admin -d finops -v ON_ERROR_STOP=1 -f /tmp/dump.sql
'

echo "Migration complete. Verify remote's raw_data count against $COUNT_FILE ($(cat "$COUNT_FILE")), not a fresh local count query."
```

- [ ] **Step 2: Run it**

Run (from `llm-traffic-lab/`):
```bash
chmod +x scripts/migrate-data-to-remote.sh
./scripts/migrate-data-to-remote.sh
```
Expected: no errors, ends with `Migration complete. Verify remote's raw_data count against .hetzner-lab/migrated-row-count.txt (<N>), not a fresh local count query.`

- [ ] **Step 3: Verify the remote count matches the dump's own snapshot count**

```bash
echo "Snapshot count (captured at dump time): $(cat .hetzner-lab/migrated-row-count.txt)"
VM_IP="$(cat .hetzner-lab/vm-ip.txt)"
ssh root@"$VM_IP" 'cd /opt/finops-mitm-lab && docker compose -f attribution/docker-compose.yml exec -T postgres psql -U finops_admin -d finops -c "select count(*) from raw_data;"'
```
Expected: the remote count equals the snapshot count from `.hetzner-lab/migrated-row-count.txt` exactly. Do **not** compare against a fresh `select count(*)` run against local Postgres right now — if local capture is still running, that number has already moved on and comparing against it will produce a false mismatch.

- [ ] **Step 4: Commit**

```bash
git add scripts/migrate-data-to-remote.sh
git commit -m "feat(deploy): migrate locally-captured data to the remote Postgres"
```

---

### Task 4: Generate a fresh ingest-API cert and token for the real IP

**Files:**
- Modify: `.gitignore` (add `ingest-api-remote/certs/`)

**Interfaces:**
- Consumes: `scripts/generate-ingest-api-cert.ps1` (already exists, from today's local deployment).
- Produces: `ingest-api-remote/certs/ingest-api-cert.pem` + `ingest-api-key.pem` (SAN = the VM's real public IP) on Noam's laptop, then copied to the VM; a fresh ingest token written to `.hetzner-lab/ingest-token.txt`. Task 5 consumes both.

**Context:** Today's local test cert (SAN `127.0.0.1`) and token are test-only and are not reused here — a real IP-scoped cert and a freshly generated token are required, per the design.

- [ ] **Step 1: Add the new cert output directory to `.gitignore`**

```gitignore
# .gitignore (append)
ingest-api-remote/certs/
```

- [ ] **Step 2: Generate the cert, SAN = the VM's real IP**

Run (PowerShell, from `llm-traffic-lab/`):
```powershell
$vmIp = (Get-Content .hetzner-lab\vm-ip.txt).Trim()
.\scripts\generate-ingest-api-cert.ps1 -OutDir "ingest-api-remote/certs" -SanIp $vmIp
```
Expected: `Wrote ingest-api-remote/certs/ingest-api-cert.pem and ingest-api-key.pem (SAN: <vm-ip>)`.

Verify the SAN is correct:
```powershell
& "C:\Program Files\Git\usr\bin\openssl.exe" x509 -in "ingest-api-remote\certs\ingest-api-cert.pem" -noout -ext subjectAltName
```
Expected: `IP Address:<vm-ip>`.

- [ ] **Step 3: Generate a fresh token**

Run (PowerShell):
```powershell
$bytes = New-Object byte[] 24
[System.Security.Cryptography.RandomNumberGenerator]::Create().GetBytes($bytes)
$token = ($bytes | ForEach-Object { $_.ToString("x2") }) -join ""
Set-Content -Path .hetzner-lab\ingest-token.txt -Value $token -NoNewline
Write-Output "Token written to .hetzner-lab\ingest-token.txt"
```
Expected: `Token written to .hetzner-lab\ingest-token.txt`. This file is already covered by the `.hetzner-lab/` gitignore entry from Task 1.

- [ ] **Step 4: Copy the cert to the VM**

Run (Git Bash, from `llm-traffic-lab/`):
```bash
VM_IP="$(cat .hetzner-lab/vm-ip.txt)"
ssh root@"$VM_IP" 'mkdir -p /opt/finops-mitm-lab/ingest-api/certs'
scp ingest-api-remote/certs/ingest-api-cert.pem ingest-api-remote/certs/ingest-api-key.pem \
  root@"$VM_IP":/opt/finops-mitm-lab/ingest-api/certs/
```
Expected: both files transferred without error.

- [ ] **Step 5: Commit**

```bash
git add .gitignore
git commit -m "feat(deploy): generate a fresh ingest-API cert and token scoped to the real VM IP"
```

---

### Task 5: Deploy the ingest API to the VM, bound publicly

**Files:**
- Modify: `docker-compose.ingest-api.yml`

**Interfaces:**
- Consumes: the remote Postgres from Task 2, the cert from Task 4 (already on the VM), `.hetzner-lab/ingest-token.txt` from Task 4.
- Produces: the ingest API reachable at `https://<VM_IP>:8090/health`. Task 6 depends on this being live.

**Context:** Parameterize the bind address (default stays `127.0.0.1`, preserving today's local-test behavior unchanged) rather than duplicating the compose file, per this project's DRY preference.

- [ ] **Step 1: Parameterize the bind address**

In `docker-compose.ingest-api.yml`, change:
```yaml
    ports:
      - "127.0.0.1:8090:8090"
```
to:
```yaml
    ports:
      - "${INGEST_BIND:-127.0.0.1}:8090:8090"
```

- [ ] **Step 2: Verify local behavior is unchanged**

Run (from `llm-traffic-lab/`):
```bash
docker compose -f docker-compose.ingest-api.yml config | grep -A1 "published: \"8090\""
```
Expected: shows `target: 8090` bound to `127.0.0.1` (no `INGEST_BIND` set locally, so it falls back to the default) -- confirms nothing changed for today's already-working local setup.

- [ ] **Step 3: Copy the ingest-api app code and updated compose file to the VM**

Run (Git Bash):
```bash
VM_IP="$(cat .hetzner-lab/vm-ip.txt)"
scp -r ingest-api/Dockerfile ingest-api/requirements.txt ingest-api/store.py ingest-api/server.py \
  root@"$VM_IP":/opt/finops-mitm-lab/ingest-api/
scp docker-compose.ingest-api.yml root@"$VM_IP":/opt/finops-mitm-lab/docker-compose.ingest-api.yml
```
Expected: all files transferred (note: this does not overwrite `ingest-api/certs/` already placed there in Task 4).

- [ ] **Step 4: Bring it up on the VM with the public bind**

Run:
```bash
VM_IP="$(cat .hetzner-lab/vm-ip.txt)"
INGEST_TOKEN="$(cat .hetzner-lab/ingest-token.txt)"
ssh root@"$VM_IP" "cd /opt/finops-mitm-lab && INGEST_TOKEN='$INGEST_TOKEN' INGEST_BIND=0.0.0.0 docker compose -f docker-compose.ingest-api.yml up -d --build"
```
Expected: image builds, container starts.

- [ ] **Step 5: Verify it's reachable over the real public IP**

Run:
```bash
VM_IP="$(cat .hetzner-lab/vm-ip.txt)"
curl.exe -sk "https://$VM_IP:8090/health"
```
Expected: `{"status": "ok"}` — reached from Noam's laptop, over the internet, not localhost. This is the first real test that the firewall + public bind + TLS cert all work together.

- [ ] **Step 6: Verify the live service is actually serving the cert generated in Task 4**

`curl -k` (used above) skips certificate verification entirely, so Step 5 alone doesn't prove the *right* cert is mounted -- only that *some* TLS handshake succeeds. Confirm directly:

Run (Git Bash):
```bash
VM_IP="$(cat .hetzner-lab/vm-ip.txt)"
echo | openssl s_client -connect "$VM_IP:8090" 2>/dev/null | openssl x509 -noout -subject -ext subjectAltName
```
Expected: `subject=CN = <VM_IP>` and `IP Address:<VM_IP>` under `X509v3 Subject Alternative Name` -- matches the cert generated in Task 4, confirming the container is serving the file actually mounted at `/certs/ingest-api-cert.pem`, not some other/stale cert.

- [ ] **Step 7: Commit**

```bash
git add docker-compose.ingest-api.yml
git commit -m "feat(deploy): parameterize the ingest API's bind address, deploy publicly to the VM"
```

---

### Task 6: End-to-end verification against the real remote deployment

**Files:** none created — this task drives the already-deployed pieces and verifies the result, same pattern as today's local Task 7.

**Interfaces:**
- Consumes: everything from Tasks 1-5.

This verifies the *deployment itself* (VM, firewall, Postgres, ingest API) in isolation — a direct `curl` against the real ingest API, not routed through `mitmdump`. Exercising the local capture pipeline against this new remote endpoint is part of the deferred `mitm-local-capture` skill work (out of scope here, per the design), not this deployment's own verification.

- [ ] **Step 1: POST a tagged test record directly to the deployed ingest API**

Run (PowerShell, from `llm-traffic-lab/`):
```powershell
$vmIp = (Get-Content .hetzner-lab\vm-ip.txt).Trim()
$token = (Get-Content .hetzner-lab\ingest-token.txt).Trim()
$body = '{"request":{"method":"POST","host":"api.anthropic.com","path":"/v1/messages"},"response":{"status":200},"tag":"MITMTEST-REMOTE-1"}'
curl.exe -sk -X POST "https://$($vmIp):8090/ingest" -H "Authorization: Bearer $token" -H "Content-Type: application/json" -d $body -w "`nHTTP_STATUS:%{http_code}`n"
```
Expected: `HTTP_STATUS:200` (the exact response body depends on `ingest-api/server.py`'s success response, but the status code is the pass/fail signal here).

- [ ] **Step 2: Verify it landed on the remote Postgres, via the real SSH tunnel (not local Docker exec)**

In one terminal (leave running):
```bash
ssh -N -L 15432:localhost:5432 root@"$(cat .hetzner-lab/vm-ip.txt)"
```
In another:
```bash
psql "host=localhost port=15432 dbname=finops user=finops_readonly password=finops_readonly_dev" \
  -c "select id, session_id, captured_at from raw_data where data::text ilike '%MITMTEST-REMOTE-1%';"
```
Expected: one row. Note this query runs as `finops_readonly` deliberately — the first real proof that the read-only tunnel path works end-to-end against production, not just against the local stand-in.

- [ ] **Step 3: Confirm Postgres is genuinely unreachable directly (not just configured to be)**

Task 1's firewall verification only checked Hetzner's firewall *configuration* — this step proves it holds in practice, from a real external client, matching this project's evidence-over-assumption pattern. Run (Git Bash, **without** the SSH tunnel from Step 2 running):
```bash
VM_IP="$(cat .hetzner-lab/vm-ip.txt)"
timeout 8 bash -c "echo > /dev/tcp/$VM_IP/5432" ; echo "exit code: $?"
```
Expected: `exit code: 124` (timeout — the connection attempt got no response at all, consistent with the firewall dropping the packets rather than the port simply being unused). Do **not** expect `Connection refused` — that would indicate the port is reachable but nothing's listening, which is a different (weaker) guarantee than what the firewall is supposed to provide.

- [ ] **Step 4: Confirm the ingest API's abuse-prevention layer works on the real deployment**

Same checks already validated locally — re-run here because the *deployed* instance's config (real token, real TLS termination) could differ from what local testing exercised.

Run:
```bash
VM_IP="$(cat .hetzner-lab/vm-ip.txt)"
curl.exe -sk -X POST "https://$($VM_IP):8090/ingest" -H "Authorization: Bearer wrong-token" -d '{}' -w "`nHTTP_STATUS:%{http_code}`n"
```
Expected: `HTTP_STATUS:401`.

```bash
token="$(cat .hetzner-lab/ingest-token.txt)"
curl.exe -sk -X POST "https://$($VM_IP):8090/ingest" -H "Authorization: Bearer $token" -d '{"not": "a real record"}' -w "`nHTTP_STATUS:%{http_code}`n"
```
Expected: `HTTP_STATUS:400`.

- [ ] **Step 5: Record results**

Append a dated results note to `docs/superpowers/specs/2026-07-13-remote-db-api-deployment-design.md` (or a new dated file) recording: the VM's public IP, confirmation the `MITMTEST-REMOTE-1` capture succeeded end-to-end, and the row-count match from Task 3 — same evidence-over-assumption pattern used for today's local verification.

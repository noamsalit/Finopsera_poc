# Remote DB + ingest API deployment — design

**Status: approved, ready for implementation planning.**

## Goal

Move Postgres + the ingest API from "running locally on Noam's laptop,
standing in for a server" (validated end-to-end today — see
`docs/specs/local-mitm-capture-and-ingest-api.md`) to a real, always-on
remote VM with a public IP, so the `mitm-local-capture` skill (a
separate, deferred piece of work) has a real endpoint to ship data to.

**Scope: this deployment only** — the VM, Postgres, the ingest API,
firewall, backups, and migrating today's captured data onto it. Building
and distributing the `mitm-local-capture` skill (setup script,
persistence as a real background service, and getting it into
colleagues' hands) is a separate, later piece of work and is explicitly
**not** covered here.

## Provider and account

**Hetzner Cloud**, EU region (Nuremberg/Falkenstein). Chosen over
AWS/GCP/Azure for simplicity and cost — this is one small VM running two
lightweight services, not a workload that benefits from a hyperscaler's
complexity. Noam creates the account and API token manually (the one
step requiring payment info); everything after that is scripted.

## VM

- **Size**: Hetzner CX23 (2 vCPU, 4 GB RAM, 40 GB disk -- Hetzner renamed this tier from CX22 after this design was written; same specs) — comfortably
  enough for Postgres plus the ingest API's tiny Python process at this
  traffic volume; cheap to resize later if ever needed.
- **OS**: Ubuntu 24.04 LTS.
- **SSH access**: Noam's existing SSH public key (or a freshly generated
  one if he doesn't have a suitable one already), added at VM creation
  via Hetzner's SSH key resource. Password login disabled.
- **Backups**: Hetzner's built-in automatic daily server backups enabled
  (~20% extra on the server cost) — restores the whole VM if something
  goes wrong. Matches this project's "simple over robust" pattern rather
  than building a custom DB-level backup pipeline.

## Firewall

A Hetzner Cloud Firewall resource, attached to the VM:

- **Inbound 22 (SSH)** — open, key-only auth. Used for Noam's own VM
  admin today; later doubles as the transport for partners' read-only DB
  access via SSH tunnel (that skill/flow is out of scope here, but this
  port serves it).
- **Inbound 8090 (ingest API, HTTPS)** — open. The write path; bearer-
  token authenticated, TLS-protected, rate-limited and shape-validated
  (already implemented in `ingest-api/`).
- **Everything else inbound — denied**, including **5432 (Postgres)**.
  Postgres is never directly internet-facing: the existing design's
  read path (SSH tunnel to a genuinely read-only `finops_readonly` role)
  already assumes this, and it closes off a large attack surface for
  free — reaching Postgres requires already having authenticated via SSH.
- **Outbound** — left open (OS updates, Docker image pulls, etc.).

## Provisioning approach

A plain shell script driving the `hcloud` CLI (Hetzner's official
command-line tool) — not Terraform. Consistent with this project's
pattern throughout today (plain scripts over frameworks for the SQL
migration, the compose files, the local setup script). This is a
one-time provisioning step; the script is kept around for reference and
could be re-run to recreate the VM if ever needed, but there's no
ongoing need for Terraform's state management at this scale.

The script:
1. Creates the SSH key resource (if not already present) from Noam's
   public key.
2. Creates the Firewall resource (rules above).
3. Creates the CX23 VM in fsn1, Ubuntu 24.04, attached to the firewall
   and SSH key, with automatic backups enabled.
4. Waits for the VM to be reachable, prints its public IP.

The Hetzner API token itself is **never committed or hardcoded** —
supplied as an environment variable (`HCLOUD_TOKEN`) for the duration of
running the provisioning script, matching this project's established
pattern for secrets (the ingest token, the DB password) of keeping them
out of version control entirely.

## Software on the VM

Once the VM exists and is reachable via SSH:

1. Install Docker + Docker Compose plugin.
2. Copy over (or `git clone`, if the repo is accessible — otherwise
   `scp`) the two compose files already built today:
   `attribution/docker-compose.yml` (Postgres) and
   `docker-compose.ingest-api.yml` (the ingest API) — same files,
   unmodified, except the ingest API's compose binding changes from
   `127.0.0.1:8090` (today's local-test scope) to `0.0.0.0:8090` (real
   deployment, per the compose file's own existing comment anticipating
   this).
3. Generate a **fresh** self-signed ingest-API TLS cert with the VM's
   real public IP as the SAN (same `scripts/generate-ingest-api-cert.ps1`
   logic, run locally on Noam's machine since it already has working
   OpenSSL, then `scp`'d to the VM) — today's local test cert (SAN
   `127.0.0.1`) is not reused; a real IP-scoped cert is generated fresh.
4. Generate a **fresh** ingest token for the real deployment (today's
   local-test token is not reused) — this becomes the real shared secret
   distributed to `mitm-local-capture` users later, via the existing plan
   (org Google Drive, alongside the CA cert).
5. Run `attribution/sql/003_finops_readonly_and_admin_role.sql` against
   the fresh remote Postgres to set up `finops_admin`/`finops_readonly`
   exactly as validated locally today.
6. Bring up both compose stacks; verify the ingest API's `/health`
   endpoint responds over the real public IP.

## Data migration

Noam's already-captured local data (1000+ rows, including today's four
confirmed Desktop-surface test captures) is migrated onto the new
remote DB rather than starting fresh:

1. `pg_dump` the local `finops` database (schema + data).
2. Transfer the dump to the VM (`scp`, over the same SSH access used for
   admin).
3. Restore it into the remote Postgres **before** running the role-split
   migration (step 4 above) — so `finops_admin` ends up owning the
   restored data the same way it does locally.

## What's explicitly out of scope (deferred)

- The `mitm-local-capture` skill itself (setup script, trust
  distribution, running `mitmdump` as a real persistent
  service/scheduled task instead of a manually-started process).
- The `mitm-lab-admin` skill (per-partner SSH keypairs,
  `authorized_keys` management, the read-only query reference).
- Any DNS/domain setup — this deployment remains IP-only, matching the
  existing spec's stated scope.

## Verification

Once deployed: repeat a scaled-down version of today's local test — a
headless CLI call with a fresh `MITMTEST-REMOTE-1` tag, pointed at the
real VM's IP via a local `.mitm-lab/connection.env`, and confirm the row
lands in the remote Postgres via `psql` over the SSH tunnel (not a
locally-forwarded port, since this is the first real end-to-end test of
that path too).

## Deployment results (2026-07-13)

Task 6 (end-to-end verification against the real deployment) was run
directly against the live VM — no `mitmdump` in the path, per the task's
explicit scope. All four checks below are actual command output, not
assumed-passing.

**VM public IP**: `128.140.57.172` (from `.hetzner-lab/vm-ip.txt`).

### Write test — tagged `curl` POST direct to the ingest API

```
$body = '{"request":{"method":"POST","host":"api.anthropic.com","path":"/v1/messages"},"response":{"status":200},"tag":"MITMTEST-REMOTE-1"}'
curl.exe -sk -X POST "https://128.140.57.172:8090/ingest" -H "Authorization: Bearer <token>" -H "Content-Type: application/json" -d $body -w "`nHTTP_STATUS:%{http_code}`n"
```
Result:
```
{"status": "ok", "session_id": null, "raw_id": 2924, "inserted": true}
HTTP_STATUS:200
```
**PASS.** HTTP 200, `inserted: true`, new row id `2924`.

### Read test — SSH tunnel, queried as `finops_readonly` (not local Docker exec)

Tunnel: `ssh -N -L 15432:localhost:5432 root@128.140.57.172`. Query run
against `localhost:15432` as `finops_readonly`:

```sql
select id, session_id, captured_at, data->>'tag' as tag
from raw_data where data->>'tag' = 'MITMTEST-REMOTE-1';
```
Result:
```
  id  | session_id | captured_at |        tag
------+------------+-------------+--------------------
 2924 |            |             | MITMTEST-REMOTE-1
(1 row)
```
**PASS** — exactly one row, matching the write test's `raw_id`, read
back successfully through the real SSH-tunnel path as the genuinely
read-only role.

Note: the brief's original `ilike '%MITMTEST-REMOTE-1%'` substring query
returned 145 rows, not 1, on first attempt. This was a false-positive
side effect of this very verification session being itself live-captured
by the local mitm proxy setup (see `docs/wip/capture-scope-test-protocol.md`)
— the task brief text containing the literal string `MITMTEST-REMOTE-1`
appears inside this session's own captured Claude API request bodies.
Re-querying on the structured `data->>'tag'` field (shown above) isolates
the single actual test record and confirms the pass. `session_id` and
`captured_at` are empty for row 2924 because the manually-crafted test
payload didn't include those fields — expected for a synthetic test
record, not a defect.

### Port-closure test — Postgres unreachable directly, no tunnel active

Confirmed no SSH tunnel or `ssh` process was running locally
(`Get-NetTCPConnection -LocalPort 15432` empty, `Get-Process ssh` empty)
before running:

```bash
VM_IP="128.140.57.172"
timeout 8 bash -c "echo > /dev/tcp/$VM_IP/5432" ; echo "exit code: $?"
```
Result:
```
Testing against 128.140.57.172
exit code: 124
```
**PASS** — `124` (timeout, packets dropped with no response), matching
the expected firewall-drop behavior, not `Connection refused` (which
would indicate a weaker "port reachable but nothing listening"
guarantee).

### Abuse-prevention checks — deployed instance's real config

Wrong bearer token:
```
curl.exe -sk -X POST "https://128.140.57.172:8090/ingest" -H "Authorization: Bearer wrong-token" -d '{}' -w "`nHTTP_STATUS:%{http_code}`n"

{"error": "unauthorized"}
HTTP_STATUS:401
```
**PASS** — `401` as expected.

Malformed body, valid token:
```
curl.exe -sk -X POST "https://128.140.57.172:8090/ingest" -H "Authorization: Bearer <token>" -d '{"not": "a real record"}' -w "`nHTTP_STATUS:%{http_code}`n"

{"error": "payload does not look like a captured record"}
HTTP_STATUS:400
```
**PASS** — `400` as expected.

### Row count

Task 3 migrated **2648** rows onto the remote Postgres. Immediately
after this task's write test (which adds exactly one new row, id
`2924`), `select count(*) from raw_data;` on the remote DB returned
**2649** — consistent with `2648 + 1`, confirming no data was lost or
duplicated during migration and that the one new row from this task's
write test is the only addition since.

### Summary

All four verification steps passed against the real, deployed VM:
write path, read path (via the genuine SSH-tunnel/`finops_readonly`
path), Postgres port-closure (firewall), and both abuse-prevention
checks (401 / 400). The remote deployment is confirmed working
end-to-end, directly — `mitmdump`-routed verification remains deferred
to the separate `mitm-local-capture` skill work, per this task's scope.

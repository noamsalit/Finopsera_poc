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

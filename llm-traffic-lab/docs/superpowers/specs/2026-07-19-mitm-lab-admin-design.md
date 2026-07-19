# `mitm-lab-admin` skill — design

**Status: approved, ready for implementation planning.**

The narrow-audience companion to `mitm-local-capture`, previously scoped
out as future work — see `docs/specs/local-mitm-capture-and-ingest-api.md`:
*"`mitm-lab-admin` (Noam + partners only, narrow distribution): SSH tunnel
to the VM for read-only querying of the captured data, plus the
agent-facing reference knowledge for how to query it safely."*

## Goal

Let Noam's partners query the captured traffic data (`sessions` +
`raw_data` on the deployed Postgres instance) via their own Claude Code
agent — connect, explore, aggregate, and visualize however fits their own
analysis needs — without any of them getting write access, and without
Noam manually walking each partner through setup.

## Why not remote-VM SSH access reused from the superseded design

The superseded `docs/specs/mitm-lab-connect-skill.md` combined "connect to
the mitm proxy on a remote server" with "query Postgres" into one skill,
back when capture itself happened on a remote VM reached over SSH. That
capture architecture is gone (superseded by local capture + a public
ingest API) — but the *query* half of that old design (SSH tunnel +
`psql`, read-only guardrail, never-read-the-private-key discipline,
verify-after-cleanup) is directly reusable and forms the core of this
skill. This design is scoped to querying only; there is no remote mitm
proxy to connect to anymore.

## Distribution model

A distributable bundle, same pattern as `mitm-local-capture-install/`: a
Drive-shippable folder a partner unzips and either tells their agent
"connect me to the lab DB" or runs directly themselves. Not a manual
per-partner walkthrough — narrow audience doesn't mean hand-held, it
means low volume and higher trust, which the SSH-key-approval step (see
below) already provides.

## Package structure

```
mitm-lab-admin-install/
  README.md                              -- leads with direct-script instructions + safety-block fallback (see below)
  admin-config.env                       -- prefilled: VM host, SSH port, SSH user, shared finops_readonly password
  .claude/skills/mitm-lab-admin/
    SKILL.md                             -- entry point, fast state-check (skip setup if already connected)
    scripts/
      setup-connection.ps1 / .sh         -- generates an SSH keypair if missing, writes local config, prints the public key + handoff instructions
      start-tunnel.ps1 / .sh             -- launches a detached SSH port-forward, idempotent
      stop-tunnel.ps1 / .sh              -- kills the tunnel, verifies it's actually gone
    reference/
      querying-captured-data.md          -- schema, JSONB field paths, what's dormant, example queries -- written for the agent to explain conversationally, not for the partner to read directly
```

`admin-config.env` never contains an SSH private key (each partner
generates their own, locally, and it never leaves their machine) — it
holds only the VM host, the dedicated SSH username (see below), and the
shared `finops_readonly` Postgres password. All three are low-sensitivity
by the same reasoning already established for `install-config.env` in the
capture skill: SSH access is the real per-partner gate (individually
approved/revocable by Noam), so the Postgres credential behind it doesn't
need to distinguish partners from each other — they're all equally
read-only. Postgres itself is bound to `127.0.0.1` on the VM (per the
existing deployment), so this password alone, without SSH access, grants
nothing — SSH is the actual access boundary, the DB password is defense
in depth on top of it.

**Rotate the password before real distribution.** The `finops_readonly`
role currently uses `finops_readonly_dev` (see
`attribution/sql/003_finops_readonly_and_admin_role.sql`) — a dev/lab
convenience value committed in plaintext to git history. That's fine for
a value only Noam and his own agent used this session; it stops being
fine once it's the credential handed to multiple partners. The
implementation plan should generate a fresh `finops_readonly` password
(`ALTER ROLE ... PASSWORD ...`, not committed anywhere) as part of
provisioning the `mitm-lab-readonly` SSH user, mirroring how the ingest
deployment generated a fresh cert/token for real distribution rather than
reusing local dev values.

## SSH access model — a dedicated, restricted, non-root user

Partners do **not** SSH in as `root`. The VM gets a new, dedicated system
user (e.g. `mitm-lab-readonly`) whose `authorized_keys` Noam manages
separately from root's, with each entry restricted to port-forwarding
only:

```
command="echo 'no shell access'",no-pty,no-agent-forwarding,no-X11-forwarding,no-user-rc ssh-ed25519 AAAA... partner-name
```

Even if a partner's laptop were compromised, their key only ever grants
"forward a port to Postgres" — never a shell on the VM, never anything
else. This is a one-time setup task (creating the user, locking down
`sshd_config` if needed to permit this restricted-command pattern), done
once as part of implementation, not per-partner.

**Per-partner approval stays manual, by Noam's explicit choice**: a
partner sends their public key (Slack, email, whatever — public keys are
safe to share in the clear), Noam appends it to `mitm-lab-readonly`'s
`authorized_keys` with the restriction above. No admin-side tooling for
this now; revisit only if onboarding volume grows enough to justify it.

## Keypair generation and handoff

`setup-connection.ps1`/`.sh`: checks for an existing key at a fixed path
(e.g. `~/.ssh/mitm_lab_admin_ed25519`). If missing, generates one:

```
ssh-keygen -t ed25519 -f <path> -N ""
```

No passphrase — this key authenticates an unattended background tunnel
process, so a passphrase prompt would block it; the private key never
leaving the machine is the actual security boundary, not a passphrase on
top of it. The script then prints the **public** key's contents and tells
the partner explicitly to send it to Noam, and that it's safe to share.

**Hard rule, matching this project's established discipline throughout**:
the script and the agent never read, print, or otherwise handle the
private key's contents — only ever reference it by path (e.g. when
constructing the `ssh -i <path> ...` command for the tunnel).

## Tunnel — on-demand, no persistence

A partner queries occasionally for analysis, not continuously like
`mitm-local-capture`'s always-on interception — so the tunnel is a simple
detached background process, not an OS-registered service:

```
ssh -N -L <local-port>:localhost:5432 mitm-lab-readonly@<VM> -i <key path>
```

It does not survive reboot or logout, and does not self-heal. The agent
opens a fresh one each session (`start-tunnel`) and tears it down when
done (`stop-tunnel`, which verifies the process is actually gone rather
than assuming the kill succeeded — same verify-after-cleanup discipline
used throughout this project). `SKILL.md`'s fast state-check detects an
already-open tunnel and skips straight to querying instead of relaunching
redundantly.

## Read-only enforcement — real, not just convention

The shared credential connects as `finops_readonly`, which (per
`attribution/sql/003_finops_readonly_and_admin_role.sql`, already deployed)
has *only* `GRANT SELECT` on all tables — no `INSERT`/`UPDATE`/`DELETE`/DDL
grants exist for that role at all. A write attempt fails at the database
level regardless of what the agent tries. `SKILL.md` still tells the
agent to treat the connection as read-only — clear expectations, good
practice — but the actual safety net is Postgres itself, not agent
discipline. This is strictly stronger than the superseded design's
convention-only guardrail ("writes only when explicitly asked").

## Query reference

`reference/querying-captured-data.md`, written so the agent can explain
the data model conversationally rather than the partner reading a schema
dump themselves:

- **What's actually live**: `sessions` (session_id, account_user,
  turn_count, started_at/updated_at) and `raw_data` (`data jsonb` — the
  full captured request/response, verbatim) — these are what real
  analysis works against.
- **What's dormant**: `token_counters` and `turn_classification` exist in
  the schema but are not populated by the live capture path (see
  `attribution/docs/specs/08-mitm-live-ingest.md`: "Writes only to
  sessions + raw_data (+ logs)") — flagged explicitly so a partner
  doesn't waste time wondering why they're empty.
- **JSONB field paths**: concrete worked examples reaching into `data`
  (`data->'request'->>'path'`, `data->'response'->'body'`,
  `data->'request'->'headers'`).
- **Starter queries**: recent sessions, requests in a date range,
  extracting specific fields, counting by path/status — enough to unblock
  independent exploration, not an exhaustive catalog.
- **Redaction note**: `Authorization`/API-key-shaped headers are already
  truncated and redacted client-side (`addon.py`'s `_headers()`) before
  data ever reaches this database — partners should expect that, not read
  it as a bug or a gap in their query.

## README / SKILL.md — the same safety-block lesson as `mitm-local-capture`

Generating an SSH key and connecting to a remote server plausibly falls
under the same Cyber Verification Program safety check that blocked
MITM-CA installation in the capture skill, even though the actual
actions here are lower-risk (no interception, no persistent background
process, no trust-store changes). README leads with running
`setup-connection`/`start-tunnel` directly, with "ask your agent" framed
as a convenience, and a copy-paste fallback if the agent-mediated
conversation gets blocked. `SKILL.md` gets the same "tell the user this
upfront, before attempting" instruction the capture skill's `SKILL.md`
has.

## Uninstall / cleanup

First-class mode, matching this project's established discipline:
`stop-tunnel` kills the tunnel and verifies it's actually gone. Removing
*access* is explicitly a two-sided action documented as such, not
something the skill can fully automate: the partner can delete their
local keypair themselves, but revoking VM access is on Noam's side
(removing their line from `mitm-lab-readonly`'s `authorized_keys`) — the
skill has no credential capable of touching the VM's user management,
by design (`finops_readonly` is read-only even with respect to itself).

## What's explicitly out of scope

- Any write access, for anyone but Noam (`finops_admin`, used only
  server-side and directly by Noam — unchanged, untouched by this work).
- Admin-side tooling for approving partner keys — manual for now, by
  Noam's explicit choice; revisit if volume grows.
- Tunnel persistence across reboot/logout — by Noam's explicit choice, a
  fresh tunnel every session is the right weight for occasional analysis
  use, not continuous capture.
- Any change to the `mitm-local-capture` skill, the ingest API, or the
  capture pipeline — this is a pure read-side addition alongside them.
- Per-partner Postgres credentials/roles — by Noam's explicit choice, one
  shared `finops_readonly` credential behind individually-gated SSH
  access.

## Testing

The implementation plan should cover:

- Fresh setup: no existing SSH key, `setup-connection` generates one,
  prints the public key correctly, never touches the private key's
  contents.
- Idempotent re-run: existing key detected, skipped, not regenerated.
- Tunnel start/stop: verified via a real connection to the deployed VM's
  `mitm-lab-readonly` user (once provisioned) — confirms the
  restricted-command `authorized_keys` entry actually blocks shell access
  while still permitting port-forwarding.
- A real read-only query against live `raw_data`/`sessions` data over the
  tunnel, confirming the JSONB field paths documented in the reference
  file are accurate against real captured rows.
- A write attempt (e.g. a throwaway `INSERT`) confirmed to fail at the
  database level, not just skipped by convention.
- Uninstall: tunnel process verified gone after `stop-tunnel`.

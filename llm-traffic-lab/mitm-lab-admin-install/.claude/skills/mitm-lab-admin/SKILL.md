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

Run from the **downloaded bundle location**:

- Windows: `powershell -ExecutionPolicy Bypass -File scripts\setup-connection.ps1`
- macOS: `bash scripts/setup-connection.sh`

The first thing this does is copy itself into `~/.claude/skills/mitm-lab-admin`
(user-level), same as `mitm-local-capture` does, so it's available in any
future Claude Code session without needing the downloaded bundle to still
exist. Idempotent — safe to re-run. If no SSH key exists yet, it generates
one (no passphrase) and prints the **public** key. Tell the user to send
that public key to the lab admin (Slack, email, whatever — it's safe to
share, it's not a secret) and wait for confirmation their access has been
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

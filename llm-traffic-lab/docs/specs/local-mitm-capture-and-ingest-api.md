# Local mitm capture + ingest API — design

**Status: approved, ready for implementation planning.**

Supersedes `docs/specs/mitm-lab-connect-skill.md` entirely. That design
was remote-VM capture (mitm proxy running on a server, CLI-only, reached
via SSH tunnel). This design is local capture (mitm proxy running on each
user's own machine, covering Desktop too) shipping data to a small
central ingest API instead.

Based on `C:\Users\Noam Salit\Downloads\capturing-claude-traffic.md`
(the user's own working notes on `mitmproxy --mode local`), verified
against official mitmproxy docs, plus everything learned from this
project's own live testing (see the superseded spec's test protocol and
results for the empirical grounding — Desktop's actual capture behavior,
the "new terminal ≠ fresh process" gotcha, etc.).

## Goal

Capture Claude Code CLI **and** Claude Desktop (Chat, Cowork, the Code
pane) traffic on each user's own machine, and get it into one shared
Postgres database — without requiring every user to generate an SSH
keypair or have an admin manually provision them.

## Why local capture, not remote

The remote-VM design could only ever cover the CLI, because Desktop
Chat/Cowork don't consult `HTTPS_PROXY` at all (proven empirically —
zero connection attempts through the proxy, not a cert-trust failure).
`mitmproxy --mode local` intercepts at the OS network-stack level
(Windows: WinDivert via an elevated redirector process; macOS: a Network
Extension; Linux: eBPF) — the app cannot tell it's being proxied and
doesn't need to cooperate with any proxy setting. This is the only
approach that can reach Chat/Cowork at all.

Trust is a separate problem from capture, and mitmproxy does not solve it
for you (confirmed via mitmproxy's own docs: automated cert installation
for local mode is still on their roadmap, not shipped). The skill has to
handle CA distribution itself — see "Trust setup" below. Two surfaces
stay accepted blind spots regardless: the Electron **main process**
(login/OAuth/session) and the **Cowork VM** (its own ephemeral,
per-boot CA) may still refuse the connection even with local-mode
capture. Not solved by this design; not claimed to be.

## Two skills, two audiences

- **`mitm-local-capture`** (general, broad distribution): "just send me
  data." Installs local mitm capture, sets up trust, points at the
  ingest API with a shared token. No SSH keypair, no admin
  back-and-forth — self-service, run once.
- **`mitm-lab-admin`** (Noam + partners only, narrow distribution): SSH
  tunnel to the VM for **read-only** querying of the captured data, plus
  the agent-facing reference knowledge for how to query it safely. Same
  SSH-key model designed previously, just scoped to a much smaller group
  and read-only now (writes no longer go through this path at all).

## Architecture

```
Each user's machine (mitm-local-capture skill)
  mitmproxy --mode local:<claude process names>   (always-on background service)
        │
        ├─ Electron main process, Cowork VM  ──►  accepted blind spots
        │
        └─ response() hook (CLI, Chat, Code pane, Cowork host re-egress)
              │
              ├─ build `rec` (request/response, same shape as today)
              │
              ├─ async task: POST https://<VM_IP>:8090/ingest
              │     Authorization: Bearer <shared token>
              │     TLS verified against the pinned ingest-API cert
              │     (a *different* cert from the mitm CA — see Trust setup)
              │
              └─ on failure (network error, timeout, non-2xx):
                    local JSONL fallback file (unchanged pattern)
                    + local rotating log file (client-side only now —
                      no `logs` table write from the client; it never
                      holds a DB credential to write with)

VM (ingest API + Postgres)
  Ingest API (new, small service, public on :8090, self-signed TLS)
        │
        ├─ validate Authorization: Bearer token
        ├─ validate payload shape (looks like a real captured record)
        ├─ rate-limit per source IP
        ├─ cap payload size
        │
        └─ on valid payload: ensure_session_and_touch → insert_raw →
           bump_turn_count → log_event (writes to `logs` table — this
           service DOES hold real DB credentials, unlike the client)
           using its own internally-held Postgres admin/write role,
           never given to any client

  Postgres :5432, bound to 127.0.0.1 only
        ├─ `finops_readonly` role: READ-ONLY (GRANT SELECT only — real
        │    DB-level enforcement, not just a convention; a fresh role,
        │    not the original `finops` — see the implementation plan's
        │    Task 1 for why the original bootstrap role can't be reused)
        └─ `finops_admin` role: used only by the ingest API (server-side
             config) and directly by Noam for manual admin work

Admin path (mitm-lab-admin skill, Noam + partners only)
  SSH tunnel (background, key-based, per-admin authorized_keys) ──►
    forwards :5432 only (no :8080 anymore — nothing remote to reach for
    capture purposes) ──► psql, `finops_readonly` role
```

## Trust setup (client-side, per OS)

Two **separate, unrelated** certs get distributed to each user, for two
different purposes — don't conflate them:

1. **The mitm CA** (`mitmproxy-ca-cert.pem`, auto-generated by mitmproxy
   on first run) — for *local interception* to work at all:
   - OS trust store (Windows Cert Store / macOS Keychain) → so Chat's
     Chromium renderer trusts it.
   - `NODE_EXTRA_CA_CERTS` + `SSL_CERT_FILE` (persistent env vars, same
     mechanism proven in the previous design) → so the CLI and the Code
     pane's Bun subprocess trust it.
   - Documented, never-default escape hatch for a Node/Bun surface that
     still won't trust it: `NODE_TLS_REJECT_UNAUTHORIZED=0`. Lab-only,
     explicitly called out as something to turn off again immediately,
     not a default setting.
2. **The ingest API's own self-signed cert** — for securing the upload
   path (the bearer token must not travel in the clear, and the client
   must not blindly trust any HTTPS server). Since this deployment is
   IP-only (no domain, so no Let's Encrypt), generate a self-signed cert
   with the VM's IP as a SAN, distribute the public cert alongside the
   token, and have the client's HTTP call pin to that specific cert
   (e.g. `requests.post(..., verify="<path-to-api-cert>")`) — never
   `verify=False`, which would accept a connection to anything.

Both certs, plus the shared token, travel through the same distribution
channel already used for low-sensitivity items (the org's Google Drive) —
none of them are private keys, so this is consistent with the
private-keys-never-leave-the-machine principle from the previous design.

## The shared token

One token for all `mitm-local-capture` users — not per-person. Chosen
deliberately over per-user tokens/SSH keys for this audience, because the
whole point is removing admin-provisioning friction for a "just send me
data" flow.

- **Never hardcoded in the skill's own source.** Stored in a local,
  gitignored config file, seeded once when the skill runs (same pattern
  as the previous design's `.mitm-lab/connection.env`) — keeps the secret
  out of anything version-controlled or copied around as code, at zero
  added cost to the user (still one paste, same as hardcoding would have
  been).
- **Real tradeoff, accepted deliberately**: no per-person revocation — a
  compromised token means rotating for everyone. Mitigated by the
  abuse-prevention layer below, not eliminated by it.
- **Operational visibility without a new field**: each user has their own
  separate Anthropic account, so the existing `account_user` field
  (`anthropic-organization-id`, already extracted in `record_meta()`) already
  differentiates whose traffic is whose — confirmed, no new client-side
  identifier needed.

## Abuse / garbage prevention (ingest API)

Independent of the token decision, three cheap layers, all server-side:

1. **Payload shape validation** — reject anything that doesn't structurally
   look like a captured Claude API request/response before it touches the
   database.
2. **Rate limiting per source IP.**
3. **Payload size cap.**

## What's carried over unchanged

- DB schema (`sessions` / `raw_data` / `logs`) — untouched.
- Read-only-by-default guardrail for the admin skill's DB-query
  guidance — now *also* enforced at the DB level via `finops_readonly`'s
  `GRANT`, not just convention.
- Never read the SSH private key's contents (admin skill).
- JSONL-fallback-on-failure pattern (client-side).

## What's retired

- `docker-compose.subscription.yml` and the remote-forward-proxy
  `mitm-subscription` service it defines — capture no longer happens on
  the VM at all. Replaced by a new compose file for the ingest API.
- The old `db.py::ingest()` / `log_event()` as *client-side* code — that
  logic moves server-side into the ingest API (which is the only thing
  that still holds a Postgres write credential). The client keeps a much
  smaller job: build `rec`, POST it, log the outcome locally.

## Scope for today

Nothing in this project has connected to a real remote VM yet — every
prior test (including all SSH-tunnel work) ran against Postgres/mitm
running locally on this laptop, standing in for "the server." Today's
goal is validating the **mechanism** end-to-end locally — ingest API
running locally too, `localhost` standing in for the VM's public IP —
using the same `MITMTEST-*` tag convention from the previous test round.
Deploying to an actual cloud VM with a real public IP is a separate,
later step, not part of today's scope.

Also out of scope for today, tracked as follow-up: full macOS validation
(Windows only today, same as before), and full polish of both skills
(first-run keypair generation for the admin skill, OS-trust-store
automation specifics for macOS, etc.) — today's goal is proving the
architecture works, not shipping a polished skill.

## Testing

Reuse the existing tag convention (`MITMTEST-<code>`) against: CLI
(headless + interactive, fresh-process caveat still applies), Desktop
Chat, Desktop Cowork, Desktop Code pane — on Windows. Verify via the
ingest API's own logs/DB rows this time, not by reasoning about mitm
container connection logs, since the architecture is different enough
that the old verification queries need re-deriving against the new path.

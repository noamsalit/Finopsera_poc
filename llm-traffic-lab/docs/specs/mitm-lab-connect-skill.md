# `mitm-lab-connect` skill — design

**Status: superseded, 2026-07-13.** Replaced by
`docs/specs/local-mitm-capture-and-ingest-api.md` — the direction changed
from remote-VM CLI-only capture (SSH tunnel for everything) to local
`mitmproxy --mode local` capture on each user's own machine (covering
Desktop too), shipping data to a small public ingest API instead of a
direct SSH-tunneled Postgres connection. Kept here as historical record of
how the CLI-only direction was reached, including the live test protocol
and its results.

**Previous status: approved, ready for implementation planning.** Supersedes
`docs/wip/mitm-lab-connect-skill.md` and
`docs/wip/capture-scope-test-protocol.md`, which stay as historical record
of how these decisions were reached (including a real empirical test round
against a live deployment).

## Scope

**Claude Code CLI only, on Windows and macOS.** Claude Desktop (Chat,
Cowork, and the Code tab) is explicitly out of scope — see "Why Desktop is
out of scope" below for the evidence.

A Claude Code skill that:
1. Connects the user to the mitm proxy on a remote server — deploys the
   CA cert, configures the environment, runs a preflight.
2. Gets the user access to query Postgres on that same server.
3. Teaches the agent (via the skill's own reference content) how to query
   the captured data safely.

## Why Desktop is out of scope

Empirically tested against a live local deployment (Windows, MSIX
install), 2026-07-11:

- **Chat and Cowork**: zero connection attempts through the proxy at all
  — confirmed via the mitm proxy's own connection log showing no traffic
  to `claude.ai` during either test. These surfaces don't consult
  `HTTPS_PROXY` in any form; there's no certificate to trust because
  there's no connection attempt to begin with.
- **Code tab**: does attempt the connection, but fails — reproduced the
  exact error live (`API Error: Unable to connect to API: SSL certificate
  verification failed`), and confirmed via the proxy's connection log:
  repeated TLS handshake failures for `api.anthropic.com`, "client
  disconnected during handshake." Matches
  [GitHub #70394](https://github.com/anthropics/claude-code/issues/70394)
  exactly — Electron's bundled cert store doesn't trust
  `NODE_EXTRA_CA_CERTS`, even though the same variable works correctly
  for the CLI.

These are two different problems (no attempt vs. failed trust), not one
bug with one fix. Network-level interception (DNS redirect + trusting the
mitm CA at the OS system level) could in principle get in front of
Chat/Cowork's traffic without needing them to respect a proxy setting —
but the GitHub report also found that installing the CA into the Windows
system trust store didn't help Code either, so Electron's cert store
appears to ignore the system store too. That approach risks failing at
the same wall for significantly more engineering effort, and hasn't been
tried.

**macOS is untested** — an earlier community bug report
([#24916](https://github.com/anthropics/claude-code/issues/24916))
describes the *opposite* pattern (Chat working, Code failing), so this
Windows finding should not be assumed to generalize. Not a blocker for
this skill (CLI-only), but worth knowing before ever reopening Desktop
support.

## What's proven and doesn't need re-validating

- `HTTPS_PROXY`/`HTTP_PROXY`/`NO_PROXY` + `NODE_EXTRA_CA_CERTS` reliably
  works for the CLI — official Anthropic docs
  (`code.claude.com/docs/en/network-config`) plus repeated empirical
  confirmation this session, including one clean, unambiguous capture
  (`MITMTEST-C3`, a genuinely fresh terminal process) traced through to a
  real `raw_data` row.
- An already-running interactive session is never retroactively affected
  by an env var change — proven both by design (env vars are read once at
  process startup) and by this session's own conversation, which *did*
  get captured once its hosting process was itself relaunched fresh after
  a reboot.

## Critical UX finding: "open a new terminal" is not sufficient instruction

A new window or tab inside an **already-running** terminal host app (VS
Code confirmed; likely Windows Terminal and similar apps too) does **not**
pick up a persistent env var change. It inherits the *parent* process's
environment, frozen at whenever that parent was originally launched — not
a fresh registry/profile read. Reproduced live: a VS Code window opened
after the env var change still produced zero proxy traffic, because the
underlying `Code.exe` process predated the change.

Only a process launched fresh — via the Start Menu / Dock / a fully
quit-and-relaunched host app, or after a full reboot — reliably sees the
update.

**Design implication:** the skill must not just tell the user to "open a
new terminal" and trust it worked. After setup, it should verify the
wrapper actually took effect (e.g. run `claude` and check whether the
proxy env vars are visible in that invocation's environment) and, if not,
tell the user explicitly to fully quit their terminal application (not
just open a new window in it) and retry — rather than silently leaving
them with a wrapper that looks configured but never fires.

## Decisions (final)

- **One combined skill**, not split into "connect" + "query reference."
  Fast state-check up front; if already connected, skip straight to the
  query-knowledge section.
- **Connection config**: local, gitignored — `.mitm-lab/connection.env`
  at the repo root. Holds `MITM_LAB_HOST`, `MITM_LAB_SSH_USER`,
  `MITM_LAB_SSH_KEY` (path only, never contents), `MITM_LAB_PG_PASSWORD`.
  Skill reads it if present; if missing, gathers these once (see secrets
  flow below) and writes it, with a reminder it's local-only.
- **Query mechanism**: SSH tunnel (`5432` + `8080`) + a locally-installed
  `psql`. Skill installs `psql` if missing (client tools only — verified
  this session on Windows via `winget`, with an installer override that
  skips the server component entirely to avoid a port-5432 conflict;
  needs the macOS equivalent, e.g. `brew install libpq`).
- **Fully autonomous**: the skill performs every step itself (subject to
  normal tool-permission prompts) — no "please run this yourself" steps.
- **Global, not per-session, on both OSes**: persistent env vars (Windows:
  `[Environment]::SetEnvironmentVariable(..., "User")`; macOS: an
  idempotent, clearly-marked block appended to the shell profile,
  detecting the user's actual shell) — but scoped through a **`claude`-only
  wrapper function**, not literal `HTTPS_PROXY`/`HTTP_PROXY` exported
  globally. The wrapper sets the proxy vars only for that one command's
  invocation, then calls the real `claude` binary:
  ```powershell
  function claude {
      $env:HTTPS_PROXY = "http://localhost:8080"
      $env:HTTP_PROXY  = "http://localhost:8080"
      $env:NO_PROXY    = "localhost,127.0.0.1"
      $env:NODE_EXTRA_CA_CERTS = "<path to mitm CA cert>"
      command claude @args
  }
  ```
  This avoids rerouting `git`/`npm`/`curl`/etc. through the tunnel (and
  making unrelated dev work silently depend on the tunnel being up) —
  confirmed today that non-Node tools (`git`, `curl`) fail outright with
  cert errors when routed through an untrusted proxy, so this scoping
  matters in practice, not just in theory.
- **Tunnel durability: simple background process**, not an OS-registered
  service. The skill launches a detached `ssh -N -L 5432:localhost:5432 -L
  8080:localhost:8080 ...` process. Doesn't survive logout/reboot or
  self-heal on drop — re-running the skill brings it back. Chosen over
  Task Scheduler/launchd for simplicity, matching this project's stated
  preference (research lab, not production; working and simple over
  maximally robust).
- **Helper scripts are bundled, not generated**: small, fixed,
  version-controlled scripts in `.claude/skills/mitm-lab-connect/scripts/`
  (one PowerShell + one POSIX `.sh` variant for tunnel start/stop and
  profile/wrapper setup), invoked by the skill rather than freehand-written
  each run. No secrets embedded — they read the local gitignored config
  at runtime.
- **DB access guardrail**: read-only by default.
  `INSERT`/`UPDATE`/`DELETE`/DDL only when the user explicitly asks for it
  in that specific instance.
- **Never read the SSH private key file's contents** — reference by path
  only.
- **Secrets flow**: each colleague generates their *own* SSH keypair
  locally (private key never leaves their machine). The skill offers to
  generate one on first run if none exists (`ssh-keygen -t ed25519`),
  then prints the **public** key for the user to hand to the lab admin,
  who appends it to the VM's `authorized_keys`. Nothing secret is ever
  distributed. What genuinely needs sharing (e.g. via the org's Google
  Drive) — VM host/IP, SSH username, the Postgres password, the mitm CA
  **certificate** (public by design) — is all low-sensitivity. **Still
  needed before writing real distribution instructions**: verify with
  `openssl x509`/`openssl pkcs12` exactly which files under
  `mitmproxy/certs/` are public-cert-only (safe to share) vs. bundle the
  CA's private key (must never leave the VM).
- **Cleanup/disconnect is a first-class mode**: reverses the wrapper
  function / shell-profile block and kills the tunnel process, then
  **verifies** removal by re-reading the registry/profile directly rather
  than assuming the removal command succeeded — proven necessary this
  session (the classifier-blocked/re-approved flow, and the explicit
  verify-after-cleanup step, both worked as designed).

## Known untested gap

Everything validated this session — including the one clean
`MITMTEST-C3` capture — was against Postgres/mitm running **locally** on
the test machine, standing in for "the remote server." The actual
SSH-tunnel-to-a-real-remote-VM path (the skill's core purpose) has not
been tested end-to-end yet. The mechanism (SSH port-forwarding,
`authorized_keys`) is standard and low-risk, but hasn't been exercised in
this project.

## Next step

Hand this spec to `writing-plans` for a task-by-task implementation plan.

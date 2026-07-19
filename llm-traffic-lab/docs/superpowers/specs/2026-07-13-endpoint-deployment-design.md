# Endpoint deployment — `mitm-local-capture` skill packaging and distribution — design

**Status: approved, ready for implementation planning.**

## Goal

Turn the already-validated local-capture mechanism (`mitmproxy/addon.py` +
`mitmproxy/ingest_client.py`, proven end-to-end against the CLI and all
three Desktop surfaces — Chat, Cowork, Code pane — plus the now-deployed
remote ingest API and Postgres) into something a **highly non-technical
colleague** can install themselves: download a folder from Google Drive,
tell their AI agent "install this for me," and have working, persistent,
verified capture with no further manual steps beyond what is genuinely
unavoidable (OS-level consent prompts).

This is the second, previously-deferred deployment scope from
`docs/specs/local-mitm-capture-and-ingest-api.md`. The first scope (remote
Postgres + ingest API on Hetzner) is complete — see
`docs/superpowers/specs/2026-07-13-remote-db-api-deployment-design.md`.

## Target agent: Claude Code only

Verified against official docs before finalizing this: Cowork executes
shell commands and code in an isolated **cloud** sandbox on Anthropic's
servers, not on the user's machine — its local access is limited to a
granted file folder and browser control via Claude in Chrome. Desktop
chat's default mode has no local shell tool either. Neither can install
local system packages, touch the OS certificate trust store, or register
a persistent local background process (Task Scheduler / launchd) — all
three of which this skill requires. Only Claude Code (CLI or desktop app)
has genuine local machine access, and it's the engine everything in this
project has already been built and tested against.

**Consequence**: Claude Code is a hard precondition, not a soft one. The
README states this explicitly, with a link to install Claude Code first
if the colleague doesn't have it. The skill does not attempt to work
around this — there is no workaround.

Sources checked: [Get started with Claude
Cowork](https://support.claude.com/en/articles/13345190-get-started-with-claude-cowork),
[Use skills in
Claude](https://support.claude.com/en/articles/12512180-use-skills-in-claude).

## Distribution package (Google Drive folder, zipped for download)

```
mitm-local-capture-install/
  README.md                          -- "run claude, say install this"
  .claude/skills/mitm-local-capture/
    SKILL.md
    scripts/
      install.ps1                    -- Windows
      install.sh                     -- macOS
      uninstall.ps1
      uninstall.sh
  install-config.env                 -- pre-filled: ingest host/URL + shared token
  ingest-api-cert.pem                -- ingest API's public cert (pinned by client)
```

- No mitm CA cert is pre-shared. Each install generates its own local CA
  on first `mitmdump` run (existing, proven behavior) — only the ingest
  API cert and the shared token are distributed secrets/artifacts, both
  low-sensitivity (a pinned public cert and a bearer token, not a private
  key), consistent with this project's established secrets-handling
  pattern.
- `install-config.env` is pre-filled by the admin (VM IP, ingest URL, the
  one shared token) so the non-technical user is never prompted to paste
  in a host or IP — a deliberate simplification over today's
  `setup-local-capture.ps1`, which interactively asks for these.
- During install, the skill copies itself into `~/.claude/skills/mitm-local-capture`
  (user-level) so it's available in any future Claude Code session. The
  downloaded Drive folder is a one-time installer bundle, not something
  the user needs to keep around afterward.

## Install flow

Pre-flight and idempotency first: detect OS, check for an existing
healthy install (venv present, config present, auto-start entry
registered) — if found, skip straight to verification rather than
reinstalling. This mirrors the idempotent-script pattern already used
throughout this project (`provision-hetzner-vm.sh`, etc.).

For a fresh install:

1. **Dependency pre-flight and install**:
   - Windows: check for Python 3; if missing, `winget install Python.Python.3.12`.
   - macOS: check for Python 3; if missing and Homebrew is present,
     `brew install python@3.12`. If Homebrew itself is missing, this
     becomes a "can't do it myself" step (see below) — its installer
     requires an interactive sudo password prompt, which the agent's
     shell tool cannot supply.
2. **Venv + deps**: create a venv, `pip install -r mitmproxy/requirements.txt`
   (same requirements file already used and proven locally).
3. **Trust setup**:
   - Bootstrap the mitm CA via one throwaway `mitmdump --mode local:nonexistent-bootstrap-process` run (same pattern as today's `setup-local-capture.ps1`).
   - Install the CA into the OS trust store: Windows `Cert:\CurrentUser\Root`
     via `Import-Certificate`; macOS login keychain via
     `security add-trusted-cert -d -r trustRoot`.
   - Set `NODE_EXTRA_CA_CERTS` / `SSL_CERT_FILE` as persistent user-level
     env vars: Windows via `[Environment]::SetEnvironmentVariable(...,"User")`;
     macOS via an idempotent, clearly-marked block appended to the
     detected shell's profile (`~/.zshrc` typically).
4. **Local config**: write `.mitm-lab/connection.env` from
   `install-config.env` + `ingest-api-cert.pem` — no interactive prompts.
5. **Register persistence** (see below).
6. **Verify** (see below).

### What the skill cannot do itself — must instruct the user

Three specific, unavoidable manual steps, all gated by the OS requiring a
human in the loop (not a limitation of the skill's implementation):

- **Windows**: the first `mitmdump --mode local` run triggers a UAC
  elevation prompt for WinDivert driver access. The skill tells the user
  exactly what to expect and to click "Yes" once.
- **macOS**: local-mode interception requires a Network Extension, which
  macOS requires the user to explicitly approve in System Settings →
  Network the first time it's requested. The skill detects whether
  interception actually started (poll/retry) and if not, prints the exact
  System Settings path and waits.
- **macOS, Homebrew missing**: printed instructions to install Homebrew
  manually from brew.sh (its installer needs an interactive sudo password
  the skill's shell tool cannot supply), then re-run the skill.

## Persistence — OS-native auto-start, not a manually-restarted process

This reverses the earlier (superseded) `mitm-lab-connect-skill` design's
choice not to persist its SSH tunnel across reboot — that was an accepted
simplicity tradeoff for a different, lower-stakes component. This skill's
explicit requirement is stronger: install once, survive reboot/power-off
indefinitely, no further user action.

- **Windows**: a Task Scheduler task, trigger "at log on" for the current
  user, "Run with highest privileges" (avoids repeated UAC prompts after
  the first approval), action = `mitmdump --mode local:Claude,claude.exe -s mitmproxy\addon.py`,
  configured to restart on failure.
- **macOS**: a `launchd` LaunchAgent plist in `~/Library/LaunchAgents/`,
  `RunAtLoad=true`, `KeepAlive=true` (auto-restarts on crash), loaded via
  `launchctl`.

Both are per-user-login (not a headless system-boot service) — intercepting
GUI apps (Chat, Cowork) requires a real logged-in user session regardless.

## Verification — full round-trip, API-only, no DB/server access

Per the approved choice: after setup, the skill spawns a **genuinely
fresh** `claude -p "mitm verify test"` process — must be fresh, since env
var and trust changes only take effect in a newly-started process (a
finding already proven earlier in this project: an already-running host
process does not pick up persistent env var changes). It then reads the
ingest client's own local response log for that request and confirms:
HTTP 200, `inserted: true`, and a real `raw_id` present. Reports
PASS/FAIL to the user with the id.

This proves interception and delivery both work using only the client's
own visibility into what it sent and what came back — no DB access, no
SSH, no remote server access at all, matching the requirement directly.

## Repair / uninstall

- **Repair**: re-running the skill later on an already-healthy install is
  idempotent — it detects the existing venv/config/auto-start entry and
  re-verifies rather than reinstalling from scratch.
- **Uninstall**: a first-class mode (bundled `uninstall.ps1`/`uninstall.sh`)
  that reverts trust setup (removes the CA from the OS store, unsets the
  env vars) and unregisters the auto-start entry (Task Scheduler task /
  LaunchAgent), then verifies removal by re-reading the
  registry/profile/launchctl state directly rather than assuming the
  removal command succeeded — same verify-after-cleanup discipline used
  in the superseded `mitm-lab-connect-skill` design.

## What's explicitly out of scope

- The `mitm-lab-admin` skill (SSH-tunnel read-only DB access for Noam +
  partners) — separate, narrow-audience piece of work, not part of this
  broad-distribution skill.
- Any change to the ingest API, Postgres, or the remote VM — that
  deployment is complete and unmodified by this work.
- Linux support — Windows and macOS only, per the stated requirement.
- Per-user token/SSH-key provisioning — carried over unchanged from
  `docs/specs/local-mitm-capture-and-ingest-api.md`'s decision to use one
  shared token for all `mitm-local-capture` users.

## Testing

The implementation plan should cover, per OS (Windows first, macOS
second, consistent with this project's established pattern of validating
Windows live and documenting macOS parity where it can't be tested
directly in this environment):

- Fresh-machine install flow (no Python, no existing venv, no existing
  trust) end-to-end.
- Idempotent re-run on an already-healthy install (no duplicate Task
  Scheduler entries / LaunchAgents, no redundant reinstall).
- The full-round-trip verification step, confirmed against the real
  deployed ingest API.
- A real reboot/logout-login cycle, confirming capture auto-resumes with
  no manual step (mirrors the reboot verification already done for the
  remote deployment's Postgres restart-policy fix).
- Uninstall, followed by verification that trust, env vars, and the
  auto-start entry are all genuinely gone.

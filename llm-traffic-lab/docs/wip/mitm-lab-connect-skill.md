# WIP: `mitm-lab-connect` skill — design notes (deferred)

**Status: paused.** Brainstormed most of the design, then hit a real open
question (Claude Desktop capture) that needs live testing, not more
discussion. Capturing decisions made so far and open questions here so the
next session can pick up without re-deriving any of it.

## Original ask (3 steps)

1. Connect the user to the mitm server — deploy the CA cert, set env vars
   and anything else needed, run a preflight to check prerequisites.
2. Make sure the user can access/query Postgres — install the relevant
   CLI, set basic config, validate the SSH key, run a test query/healthcheck.
3. Explain to the *agent* how to query the data — DB schema, what's kept
   and why, how to use the CLI, and guardrails (never read SSH key files).

## Decisions made so far

- **One combined skill**, not split into "connect" + "query reference."
  Fast state-check up front; if already connected, skip straight to the
  query-knowledge section.
- **Connection config**: a local, gitignored file — `.mitm-lab/connection.env`
  at the repo root — holding `MITM_LAB_HOST`, `MITM_LAB_SSH_USER`,
  `MITM_LAB_SSH_KEY` (path only, never contents), `MITM_LAB_PG_PASSWORD`.
  Skill reads it if present; if missing, gathers these once and writes it,
  with a clear reminder it's local-only and never committed.
- **Query mechanism**: SSH tunnel (`5432` + `8080`) + a locally-installed
  `psql`, not `ssh ... docker compose exec`. Matches how a human GUI client
  (DBeaver etc.) would connect too.
- **Fully autonomous**: the skill performs setup itself (subject to normal
  tool-permission prompts) — no "please run this yourself" steps for the
  user.
- **Global, not per-session**, on both Windows and macOS — supersedes an
  earlier idea of a per-session dot-sourced script
  (`scripts/use-mitm-remote.ps1`); that idea is dropped entirely.
- **Scoping mechanism**: not a literal global `HTTPS_PROXY`/`HTTP_PROXY`.
  Those are respected by CLI/dev tooling broadly (`git`, `npm`, `pip`,
  `curl`, ...) — not by most GUI apps (browsers use separate OS proxy
  settings, untouched by this) — but setting them process-wide would still
  silently reroute unrelated dev work (e.g. `npm install`) through the
  tunnel and make it depend on the tunnel being up. Instead: a **`claude`-only
  shell function/alias**, persisted in the PowerShell profile / `.zshrc`,
  that sets the proxy vars only for that one command's invocation:

  ```powershell
  function claude {
      $env:HTTPS_PROXY = "http://localhost:8080"
      $env:HTTP_PROXY  = "http://localhost:8080"
      $env:NO_PROXY    = "localhost,127.0.0.1"
      $env:NODE_EXTRA_CA_CERTS = "<path to mitm CA cert>"
      command claude @args
  }
  ```
  Always available in every new terminal (satisfies "global"), zero blast
  radius on git/npm/curl/anything else.
- **Helper scripts should be bundled, not generated.** Small, fixed,
  version-controlled scripts living in the skill directory
  (`.claude/skills/mitm-lab-connect/scripts/`, one PowerShell + one POSIX
  `.sh` variant for tunnel start/stop and profile setup), invoked by the
  skill rather than freehand-written by the agent each run. No secrets
  embedded — they read from the local gitignored config at runtime.
- **DB access guardrail**: read-only by default. `INSERT`/`UPDATE`/`DELETE`/DDL
  only when the user explicitly asks for it in that specific instance.
- **Never read the SSH private key file's contents** (no `Read`/`cat`) —
  reference it by path only, e.g. `ssh -i <path> ...`.
- **Secrets distribution**: each colleague generates their *own* SSH
  keypair locally — the private key never leaves their machine. Only the
  **public** key gets sent to the admin, to append to the VM's
  `authorized_keys`. The skill should offer to generate a keypair on first
  run if none exists, then print the public key for the user to hand off
  (safe to paste anywhere — Slack, email, whatever).
  What's actually left to distribute (e.g. via the org's Google Drive) is
  all low-sensitivity, none of it a private key: VM host/IP, SSH username,
  the Postgres password (defense-in-depth only — SSH is the real boundary,
  not this), and the mitm CA **certificate** (public by design — that's
  the point of a CA cert). **Still needs verifying**: exactly which files
  under `mitmproxy/certs/` are the public-cert-only files (safe to share)
  vs. which bundle the CA's *private* key internally (must never leave the
  VM) — check with `openssl` before writing real distribution instructions.
- **Cleanup/disconnect** must be a first-class skill mode: reverses the
  global env var / shell-profile changes and stops the tunnel, then
  **verifies** the removal (re-reads the registry/profile directly, rather
  than assuming the removal command succeeded) — symmetric on both OSes.

## Confirmed working (not open questions — verified this session)

- `HTTPS_PROXY`/`HTTP_PROXY`/`NO_PROXY` + `NODE_EXTRA_CA_CERTS` reliably
  works for the Claude Code **CLI**. Documented at
  `code.claude.com/docs/en/network-config`, and independently proven by
  every `claude -p` call made during this session's QA run (`alpha`,
  `beta`, the multi-turn session, `gamma`/`delta`/`zeta`/`epsilon` during
  the outage tests) — all landed correctly in Postgres with the right
  session/turn data.
- An already-running interactive Claude Code session is **never** affected
  by env vars set in a later subprocess call — env vars are read once at
  process startup; nothing can inject them into an already-running process
  from outside. Confirmed nothing about *this* conversation was ever
  captured by any of the testing done during it.

## Open questions — need live testing before resuming design

1. **Tunnel durability — never actually settled.** The question was
   interrupted by the Desktop scope change before an answer landed. Options
   still on the table:
   - (a) simple background `ssh -N` process — dies on logout/reboot, no
     self-heal, skill re-run brings it back.
   - (b) proper OS-registered auto-restarting service — Windows Task
     Scheduler / macOS `launchd` LaunchAgent — survives reboot, reconnects
     itself if the SSH connection drops.
   (b) matters more now that "global" + a `claude`-only wrapper is the
   confirmed direction, since a quietly-dead tunnel behind an always-there
   wrapper is easy to not notice.

2. **Claude Desktop capture — genuinely unresolved, and inconsistent
   between platforms.** All evidence below is community bug reports /
   blog posts, not official confirmed behavior — the official
   [network-config docs](https://code.claude.com/docs/en/network-config)
   don't distinguish Desktop from CLI at all. Could be stale,
   version-specific, or installer-specific.
   - **Windows (MSIX/Store install)**: per
     [GitHub #70394](https://github.com/anthropics/claude-code/issues/70394)
     — the Electron shell itself (chat UI, login) ignores
     `NODE_EXTRA_CA_CERTS`, the Windows system cert store, and even
     MSIX-sandboxed env vars entirely for its own network calls. Every
     workaround the reporter tried failed, including installing the CA
     into the Windows system trust store directly. The embedded
     `claude.exe` subprocess (the "Code tab") works fine — same mechanism
     as the standalone CLI.
   - **macOS**: per
     [GitHub #24916](https://github.com/anthropics/claude-code/issues/24916)
     — reportedly the *opposite* problem: the main chat UI generally
     honors `NODE_EXTRA_CA_CERTS`, but the embedded Code-pane subprocess
     doesn't inherit it properly from the parent process, so Chat connects
     while Code fails with certificate errors.
   - **Needs empirical testing, not more research**: install Desktop on an
     actual Windows machine and an actual Mac, point each at the mitm
     proxy (already running locally from this session), and observe
     directly — for both the main chat UI and the Code tab, on both
     platforms.

3. **Which host(s) does Desktop's chat traffic actually hit?** Official
   docs list `claude.ai` for account authentication and `api.anthropic.com`
   for API requests — need to confirm which one carries the actual
   message-send traffic we'd want captured. `addon.py`'s `HOST_FILTER` is
   currently hardcoded to `api.anthropic.com` only; if Desktop chat's real
   message traffic goes through `claude.ai` instead (or as well), that
   needs updating — see `mitmproxy/addon.py:30`.

4. **Does Desktop's request shape match what `db.py` expects?**
   `record_meta()` / `is_message_call()` (`mitmproxy/db.py`) currently
   assume the CLI's exact shape — `x-claude-code-session-id` header,
   `/v1/messages` path. If Desktop's traffic differs (different headers,
   different session-identifying mechanism, different path), captures
   might land with `session_id = NULL` or get mis-counted in
   `turn_count`. Needs checking against real captured Desktop traffic once
   any exists.

5. **Which cert files are actually safe to distribute?** `mitmproxy/certs/`
   holds several files (`mitmproxy-ca-cert.pem`, `mitmproxy-ca.pem`, `.p12`
   variants, `.cer`). Need to verify with `openssl x509` / `openssl pkcs12`
   which are public-cert-only (safe to hand out to colleagues) vs. which
   bundle the CA's private key (must never leave the VM) before writing
   real distribution instructions for question 1's Drive folder.

## Next step

Discuss which of the open questions to test first. Once Desktop's *real*
(not reported) behavior is known on at least one platform, resume the
skill design — or explicitly scope v1 to CLI-only (already proven, safe to
ship now) and carry Desktop support as a tracked, separate follow-up
rather than blocking on it.

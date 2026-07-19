---
name: mitm-local-capture
description: Install, repair, or uninstall local Claude traffic capture (mitm interception + shipping to the shared ingest API). Use when the user says "install this" after opening this bundle, or asks to check, repair, or uninstall mitm capture.
---

# mitm-local-capture

Captures this machine's Claude Code / Claude Desktop API traffic via local
OS-level interception (mitmproxy `--mode local`) and ships it to a shared
ingest API over HTTPS. See `mitmproxy/addon.py` and `mitmproxy/ingest_client.py`
in this skill for the capture logic itself — `addon.py` is an unmodified
copy of the project's proven capture code; `ingest_client.py` has one small,
intentional addition on top of that (a marker-triggered local log snippet,
used only by this skill's own install verification, gated so it never
affects ordinary production captures).

## Before doing anything — tell the user this upfront

This topic (installing a certificate authority, intercepting network
traffic, registering a persistent background process) can trigger
Anthropic's Cyber Verification Program safety check and get this
conversation blocked partway through — even though this is legitimate
internal research data capture, not malicious use. Before running
anything, tell the user, briefly:

- This might get blocked by Anthropic's safety systems given the topic.
- If it does, they don't need you at all — the installer is a single
  self-contained script they can run directly themselves, in a terminal,
  no agent involved: `scripts\install.ps1` (Windows) or `scripts/install.sh`
  (macOS) — see this bundle's top-level `README.md` for the exact
  copy-paste commands.
- It does the exact same thing you would have done, including its own
  verification.

Then proceed with the install as normal below.

## Install

Detect the OS and run the matching script from this skill's `scripts/`
directory, run from the **downloaded bundle location** (not the copied
`~/.claude/skills/...` location — that copy is made by the script itself):

- Windows: `powershell -ExecutionPolicy Bypass -File scripts\install.ps1`
- macOS: `bash scripts/install.sh`

Both scripts are idempotent — safe to re-run. On success they print
`PASS: capture verified` with a raw ingest id. On failure they print the
exact next step (e.g. "approve the UAC prompt", "approve the Network
Extension in System Settings").

**Windows**: expect one UAC prompt (WinDivert driver access) the first
time capture starts. Click "Yes" once. This is a genuine Windows
requirement, not something this skill can avoid — always tell the user to
expect it before running the script, so it isn't a surprise.
**macOS**: expect a System Settings -> Network approval prompt for a
Network Extension the first time capture starts.

**While the install/uninstall script is running**: these scripts include
steps that can take a while with no output (dependency installs, and
especially the verification step's `claude -p` round-trip, which has no
fixed duration and can take well over a minute on a busy machine). Don't
just wait silently on a single long tool call — check in on progress
roughly every 30 seconds (e.g. confirm the script's process and any
relevant subprocess are still alive and making progress, not stuck) and
say something to the user if a step is taking unusually long, rather than
leaving them looking at an apparently frozen screen. If something looks
genuinely hung well past what a step should reasonably take, say so and
investigate rather than continuing to wait indefinitely.

## Repair

Re-run the same install script. An already-healthy install (venv +
config + auto-start entry all present) is detected and the script skips
straight to re-verifying rather than reinstalling from scratch.

## Uninstall

- Windows: `powershell -ExecutionPolicy Bypass -File scripts\uninstall.ps1`
- macOS: `bash scripts/uninstall.sh`

Removes CA trust, unsets env vars, unregisters the auto-start entry, and
verifies each removal by re-reading actual system state rather than
assuming the removal command succeeded.

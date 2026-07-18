# mitm-local-capture — install

This folder sets up automatic capture of your Claude Code / Claude
Desktop API traffic. It runs quietly in the background and survives
reboots.

## What to do

1. Make sure [Claude Code](https://docs.claude.com/en/docs/claude-code) is
   installed. If you already use Claude Code, you have it.
2. Unzip this folder anywhere (e.g. your Desktop).
3. Open a terminal in this folder and run: `claude`
4. Tell Claude Code: **"install this"**

Claude Code will run the installer for your operating system, set
everything up, and tell you when it's done and verified. You may see one
OS permission prompt during setup (Windows: a driver-access prompt;
macOS: a Network Settings approval) — this is expected, approve it once.

## What this does NOT do

- It does not send anything except your own Claude API traffic to
  `api.anthropic.com` — no other apps' network traffic is touched.
- It redacts your API key / auth tokens before sending captured data
  anywhere (only the first 14 characters are kept, for identification).

Questions? Ask the person who sent you this folder.

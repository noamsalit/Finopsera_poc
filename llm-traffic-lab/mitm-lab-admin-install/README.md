# mitm-lab-admin — connect to the lab DB

This folder sets up read-only access to the captured Claude traffic data
so you can query, aggregate, and explore it however fits your analysis.

This downloaded/unzipped folder is a one-time installer bundle — step 2
below copies the skill to `~/.claude/skills/mitm-lab-admin` the first
time it runs, so it's available in any future Claude Code session. You
don't need to keep this folder around after that (though it's harmless
to leave it — re-running its scripts is safe and idempotent).

## What to do (recommended — no agent needed)

Every step here is a single, self-contained script. Running them
directly yourself is simpler than asking an agent to do it, and it
sidesteps a possible Anthropic safety block (see below).

1. Unzip this folder anywhere.
2. Open a terminal in this folder and run:
   - **Windows**: `powershell -ExecutionPolicy Bypass -File .claude\skills\mitm-lab-admin\scripts\setup-connection.ps1`
   - **macOS**: `bash .claude/skills/mitm-lab-admin/scripts/setup-connection.sh`
3. It prints your **public** SSH key — send it to the lab admin (Slack,
   email, whatever; it's safe to share, it's not a secret) and wait for
   them to confirm your access is granted.
4. Once approved, start the tunnel:
   - **Windows**: `powershell -ExecutionPolicy Bypass -File .claude\skills\mitm-lab-admin\scripts\start-tunnel.ps1`
   - **macOS**: `bash .claude/skills/mitm-lab-admin/scripts/start-tunnel.sh`
5. Connect with any Postgres client (e.g. `psql`) to `localhost:15432`,
   database `finops`, user `finops_readonly` — the password is in
   `.claude/skills/mitm-lab-admin/admin-config.env`.
6. When done: `scripts\stop-tunnel.ps1` (Windows) or
   `scripts/stop-tunnel.sh` (macOS).

See `.claude/skills/mitm-lab-admin/reference/querying-captured-data.md`
for the schema and example queries.

## Alternative: ask your agent to do it for you

If you'd rather not open a terminal, you can instead open Claude Code in
this folder and say **"connect me to the lab DB"** — it will run the
scripts above for you and can help you write and run queries directly.

**Heads-up — this can get blocked.** Because this topic (SSH key
generation, remote server access) looks like security-sensitive tooling,
Anthropic's models have a Cyber Verification Program safety check that
may flag and refuse to continue a conversation about this — even though
this is legitimate, narrowly-scoped read-only data access.

**If that happens, here's the complete fix — copy/paste and go:**

1. Don't argue with the agent or try to talk it past the block — it won't work, and isn't necessary.
2. Open a terminal yourself, in this unzipped folder.
3. Run the scripts directly (same commands as above, no agent involved).
4. Connect with `psql` or any Postgres client — no agent needed for that either, though your agent can still help you write queries once you paste it results, or you can ask it to connect via a fresh conversation once the block has passed.

## Your access can be revoked

This is shared lab infrastructure with a very small number of authorized
users. The lab admin can remove your SSH access at any time. Query
responsibly — this is real internal data.

Questions? Ask the person who sent you this folder.

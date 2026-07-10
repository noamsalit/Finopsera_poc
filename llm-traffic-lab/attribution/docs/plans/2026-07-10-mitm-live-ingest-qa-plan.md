# mitm live ingest — manual QA plan

Verifies the feature built in `2026-07-10-mitm-live-db-ingest.md` / spec
`08-mitm-live-ingest.md`: the mitm addon writing live to Postgres
(`sessions` + `raw_data` + `logs`), with JSONL as an error-path fallback
only.

**Deployment-independent.** This plan assumes some server is already up —
local Docker Desktop today, a cloud VM later — and only differs in the
"Prerequisites" values below (host/IP, cert path). Every scenario after
that runs identically either way.

## Prerequisites

Fill these in for whichever server you're testing against.

| Item | Local value (today) | Remote value (fill in later) |
|---|---|---|
| Stack up | `docker compose -f attribution/docker-compose.yml up -d` + `docker compose -f docker-compose.subscription.yml up -d --build`, both from `llm-traffic-lab/` | same, run on the VM |
| Postgres reachable at | `localhost:5432` (published `127.0.0.1:5432:5432`) | `localhost:5432` **through an SSH tunnel** — `ssh -L 5432:localhost:5432 -L 8080:localhost:8080 user@host` |
| mitm proxy reachable at | `localhost:8080` | `localhost:8080` (same tunnel) |
| Postgres creds | `finops` / `finops` / db `finops` | same (baked into compose) |
| CA cert | `mitmproxy/certs/mitmproxy-ca-cert.pem` (already generated in this worktree) | `scp` the same file off the VM first — see README "Deployment" section |
| `claude` CLI | installed, logged in with subscription (Pro/Max) OAuth | same |
| Node.js | needed — `claude` is a Node binary and reads `NODE_EXTRA_CA_CERTS` | same |
| `psql` or `docker compose exec` | either works; examples below use `docker compose exec` so no local `psql` install is required | same |

**Known gap:** the README (`llm-traffic-lab/README.md:141`) references
`scripts/use-mitm-subscription.ps1` to set the proxy env vars, but that
script does not exist in this branch/worktree (checked — not present
anywhere in the repo). Prerequisite setup below sets the env vars directly
instead of depending on it. Worth creating that script for real later, but
it's not blocking this QA pass.

### One-time setup per machine you QA from

```powershell
cd llm-traffic-lab
docker compose -f attribution/docker-compose.yml up -d
docker compose -f docker-compose.subscription.yml up -d --build

# Point Claude Code at the proxy, on your subscription (not API-key billing)
$env:HTTPS_PROXY = "http://localhost:8080"
$env:HTTP_PROXY  = "http://localhost:8080"
$env:NO_PROXY    = "localhost,127.0.0.1"
$env:NODE_EXTRA_CA_CERTS = (Resolve-Path .\mitmproxy\certs\mitmproxy-ca-cert.pem).Path
Remove-Item Env:ANTHROPIC_BASE_URL, Env:ANTHROPIC_API_KEY, Env:ANTHROPIC_AUTH_TOKEN -ErrorAction SilentlyContinue
```

Verify both containers are healthy before starting:

```powershell
docker compose -f attribution/docker-compose.yml ps
docker compose -f docker-compose.subscription.yml ps
docker compose -f docker-compose.subscription.yml logs --tail 20 mitm-subscription
```

Expect `finops-postgres` healthy, `mitm-subscription` running, and a log
line like `HTTP(S) proxy listening at *:8080.`.

### Query helper

Every "verify" step below uses this shape:

```powershell
docker compose -f attribution/docker-compose.yml exec -T postgres `
  psql -U finops -d finops -c "<query>"
```

---

## Scenario 1 — two fresh, separate sessions

**Goal:** confirm distinct headless invocations get distinct session IDs
and each lands its own `sessions` row.

```powershell
claude -p "Reply with exactly the word: alpha"
claude -p "Reply with exactly the word: beta"
```

**Verify:**
```sql
select session_id, account_user, turn_count, started_at, updated_at
from sessions
order by started_at desc
limit 5;
```
Expect **two distinct** `session_id` values, each `turn_count = 1`,
`account_user` populated (not null).

```sql
select session_id, path, captured_at
from raw_data
order by captured_at desc
limit 5;
```
Expect a `/v1/messages` row per session, `data` non-null.

---

## Scenario 2 — multi-turn within one session

**Goal:** confirm `turn_count` increments correctly and `started_at` stays
fixed while `updated_at` advances.

```powershell
claude -p "Remember the number 7. Reply OK."
claude -p "What number did I ask you to remember? Reply with just the number." --continue
claude -p "Add 1 to it and reply with just the result." --continue
```

**Verify:**
```sql
select session_id, turn_count, started_at, updated_at
from sessions
order by updated_at desc
limit 1;
```
Expect `turn_count = 3`, `started_at < updated_at` (same session row, not
three rows).

---

## Scenario 3 — prompt/response content integrity

**Goal:** confirm captured `raw_data.data` actually holds the real prompt
and response body, not a truncated/malformed capture.

```sql
select data->'request'->'body'->'messages'
from raw_data
order by captured_at desc
limit 1;
```
Expect your literal prompt text present in the JSON. Then check the
response side:
```sql
select data->'response'
from raw_data
order by captured_at desc
limit 1;
```
Expect a real body/SSE capture containing the model's actual reply text —
not empty, not truncated mid-JSON.

---

## Scenario 4 — duplicate delivery / idempotency

**Goal:** confirm re-ingesting the same record doesn't double-insert or
double-count.

Pick any `raw_data` row's `dedupe_key` from Scenario 1-3, then re-run the
exact same DB insert path against it a second time (simplest way: replay
one JSONL line from `data/mitm-subscription.jsonl` if one exists, or just
send the exact same prompt text twice in a row — Claude Code sets
`request-id` per-call so this won't naturally collide, so instead verify
idempotency at the code level is already covered by
`test_ingest_is_idempotent_on_duplicate_dedupe_key` in
`mitmproxy/tests/test_db.py` — treat this scenario as **re-running that
automated test live** rather than reproducing a duplicate by hand):

```powershell
cd mitmproxy
./.venv/Scripts/python.exe -m pytest tests/test_db.py -v
```
Expect all 8 tests passing against the live container.

---

## Scenario 5 — DB-down fallback

**Goal:** confirm capture never blocks the CLI when Postgres is
unreachable, and it falls back to JSONL.

```powershell
docker compose -f attribution/docker-compose.yml stop postgres
claude -p "Reply with exactly the word: gamma"
```
Expect: the CLI still returns a normal response (not blocked/erroring),
within a few seconds — `connect_timeout=3` caps the stall.

**Verify fallback file:**
```powershell
Get-Content data\mitm-subscription.jsonl -Tail 1
```
Expect the `gamma` prompt's record present as the last line.

**Bring Postgres back and verify logging captured the failure:**
```powershell
docker compose -f attribution/docker-compose.yml start postgres
```
Wait ~10s for healthcheck, then:
```sql
select ts, level, source, event, message
from logs
where event in ('reconnect', 'ingest_failed')
order by ts desc
limit 10;
```
Expect at least one `ingest_failed` (or `reconnect`) row with a timestamp
matching when Postgres was stopped.

**Confirm capture resumes normally:**
```powershell
claude -p "Reply with exactly the word: delta"
```
```sql
select session_id, turn_count from sessions order by updated_at desc limit 1;
```
Expect a normal new row/turn — no lingering broken state from the outage.

---

## Scenario 6 — logs table usefulness (eyeball check)

**Goal:** with everything above generating traffic, actually read the log
output and judge whether it's enough to debug a real problem later.

```sql
select ts, level, source, event, session_id, message, context
from logs
order by ts desc
limit 30;
```

Read through it together and answer:
- Can you tell, from `logs` alone, which session/request each row belongs to?
- Is `context` giving enough (path, dedupe_key, attempt #) to diagnose a
  failure without also needing the JSONL fallback file?
- Is anything **missing** you'd want logged that isn't today (e.g. session
  start, non-2xx responses that aren't message calls)?
- Is anything here noise you wouldn't want at this volume?

This is a judgment call, not a pass/fail — the outcome is a list of
follow-up tweaks (if any), not a checkbox.

---

## Scenario 7 — cert/proxy sanity (implicit)

If Scenarios 1-3 worked at all (the CLI returned real answers, not a TLS
error), the CA cert trust and proxy routing are already confirmed — no
separate step needed. If any `claude -p` call instead fails with a
certificate error, stop and re-check `NODE_EXTRA_CA_CERTS` before
continuing to later scenarios.

---

## Wrap-up

```sql
select count(*) from sessions;
select count(*) from raw_data;
select count(*) from logs;
```

Sanity totals to compare against what you expect from the scenarios you
ran (roughly: 2 + 1 + 1 + 1 = 5 sessions from Scenarios 1/2/5, ~7 `raw_data`
rows, and a `logs` row per ingest attempt plus the failure-path rows from
Scenario 5).

Once local QA passes, the same scenarios re-run unchanged against a cloud
deployment — only the Prerequisites table's remote column changes.

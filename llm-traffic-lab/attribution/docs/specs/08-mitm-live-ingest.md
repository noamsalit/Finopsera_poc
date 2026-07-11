# Step 8 — mitm live DB ingest (scoped: `sessions` + `raw_data` only)

Design for a slice of item #8 in `token-attribution-first-steps.md` ("full
live service — mitm proxy pushes directly, orchestrator runs live instead of
batch"), pulled forward and **deliberately scoped down**: this step makes
capture live for `sessions` and `raw_data` only. It does not touch
`token_counters` or `turn_classification`, and it does not depend on item #7's
orchestrator (still "design under discussion" per `HANDOVER.md`) — those stay
future work, populated by whatever the orchestrator becomes later.

Today's flow: mitmproxy addon captures traffic and appends one JSON line per
record to `data/mitm-subscription.jsonl`; a human runs
`attribution/loader/load.py` afterward, in batch, to load that file into
Postgres. This step removes the "remember to run the loader" gap by making
the addon itself the writer.

## Decision: the addon writes to Postgres directly, no separate server

**Considered and rejected: a standalone HTTP ingest server** between mitm and
Postgres (mitm POSTs each record, a small service does the insert). Adds a
process, a port, and a failure mode (server down) for no benefit here — the
addon already runs once per capture, already has every field the insert
needs, and there's exactly one writer either way. Collapsing the hop is
simpler and was the direction chosen after walking through both.

**Considered and rejected: keep JSONL as the routine path, add a tailer.** A
separate service watching the file and streaming rows in still adds a process
plus file-offset/checkpoint bookkeeping for no upside over writing directly
in the hook that already has the data in hand.

**Chosen:** `response()` in the mitm addon inserts into `sessions` and
`raw_data` directly (via `psycopg`, same driver `load.py` already uses,
`pip install`ed into the mitm image). JSONL capture becomes an **error-path
fallback only** — written when the DB insert fails, not on every record like
today. `attribution/loader/load.py` and `parse.py` are **kept, unmodified**,
as the tool to replay a fallback JSONL file into the DB if that ever
happens — detached from the routine flow, not deleted.

Per an earlier explicit call: the addon's DB logic is its **own, independent
copy**, not a refactor shared with `loader/load.py`. The two code paths
(live vs. batch-replay) can drift; that's an accepted tradeoff for keeping
this scoped and quick rather than refactoring working code.

## Architecture

```
Claude Code → mitmproxy (addon.py, in Docker)
                    │
                    ├─ response() hook fires per intercepted call
                    │
                    ├─ build `rec` (unchanged from today)
                    │
                    ├─ try: insert directly into Postgres
                    │         (ensure_session_and_touch, then insert_raw,
                    │          then bump_turn_count if applicable)
                    │
                    └─ except: append `rec` to mitm-subscription.jsonl
                               (same file/format as today — now an
                               error-path fallback, not the routine path)
```

## Components

### `llm-traffic-lab/mitmproxy/db.py` (new)

Standalone module, no dependency on `attribution/loader`.

- `connect()` — opens one `psycopg` connection when the addon loads
  (mitmproxy's `load()` hook), reused across every `response()` call.
  Reconnects once on a dead connection before the caller falls back to the
  file.
- `ensure_session_and_touch(cur, session_id, account_user, captured_at)` —
  insert-if-absent, then
  `UPDATE sessions SET account_user = COALESCE(account_user, %s), started_at = COALESCE(started_at, %s), updated_at = %s WHERE session_id = %s`.
  This replaces the batch loader's deferred `finalize()` step: account_user
  backfill and session timestamps happen per-record, live, instead of in a
  later batch pass over all rows.
- `insert_raw(cur, rec, meta)` — same shape as `load.py`'s version: insert on
  `dedupe_key` conflict do-nothing-meaningful, `returning id, (xmax = 0) as
  inserted`.
- `bump_turn_count(cur, session_id)` — called only when `insert_raw` reports
  a genuinely new row **and** the record is a `/v1/messages` 200 call (same
  `is_message_call` check `parse.py` uses today), so retried/duplicate
  captures never double-count. `token_counters`-based `turn_index` (today's
  `finalize()` ordinal) is explicitly out of scope here — that stays with
  `token_counters`, not built in this step.

### Operational logging (`db.py::log_event`, `attribution/sql/002_logs.sql`)

Added after the initial build, per manual QA. `ingest()` calls `log_event()`
at every outcome (success, reconnect, failure) with a `level`/`source`/
`event`/`context` shape, best-effort written to a new `logs` table (no FKs
to `sessions`/`raw_data` — a logging write must never fail because the row
it references doesn't exist).

**Revised after manual QA (2026-07-10):** the first version only wrote to
`logs` in Postgres, which meant a *total* DB outage — the scenario most
worth logging — left zero rows behind, since `log_event()` needed the same
connection it would have been reporting a failure on. Fixed by writing
every event unconditionally to a local rotating log file
(`$DATA_DIR/mitm-ingest.log`, JSON-per-line, 50 MB × 5 files via
`logging.handlers.RotatingFileHandler`) **before** attempting the
Postgres write — the file write never depends on the DB, so ingest
activity (including the DB being the problem) stays visible either way.
The `logs` table remains the primary, queryable record when Postgres is
up; the file is the fallback of record when it isn't.

### `llm-traffic-lab/mitmproxy/addon.py` (modified)

`response()` gains, after building `rec` as it does today:

1. Compute `meta` (`session_id`, `account_user`, `request_id`, `path`,
   `captured_at`, `dedupe_key`) directly from the `flow` object already in
   hand — no need to re-parse `rec` the way `loader/parse.py` does, since the
   addon is the one constructing it.
2. `try:` open a cursor, call `ensure_session_and_touch` →
   `insert_raw` → (conditionally) `bump_turn_count`, commit.
3. `except Exception:` fall back to `_write_jsonl(rec)` — the existing
   file-append logic, extracted into a small helper so both the fallback
   path and any future manual replay share one writer.

### `llm-traffic-lab/mitmproxy/Dockerfile` (new)

```dockerfile
FROM mitmproxy/mitmproxy:latest
RUN pip install "psycopg[binary]"
```

`docker-compose.subscription.yml` switches the `mitm-subscription` service
from `image: mitmproxy/mitmproxy:latest` to `build: ./mitmproxy`.

### Reaching Postgres from the mitm container

`postgres` (`attribution/docker-compose.yml`) and `mitm-subscription`
(`docker-compose.subscription.yml`) are two separate Compose projects in
different directories — no shared Docker network by default. **Revised
after whole-branch review** (the original design here connected via
`host.docker.internal:5432` with `extra_hosts: host-gateway`; that broke
once Postgres's published port was bound to `127.0.0.1` only for deployment
security — `host.docker.internal` resolving to a loopback-only port only
works via Docker Desktop's host-proxying, not on plain Linux Docker Engine,
which is exactly the deployment target). The two services now share an
explicit Docker network (`finops-net`, created by `attribution/docker-compose.yml`
and referenced as `external: true` by `docker-compose.subscription.yml`), so
the addon connects to Postgres by **service name** (`postgres:5432`) via
Docker's built-in DNS — identical behavior on Docker Desktop and plain Linux
Docker Engine, no bridge-gateway involved. `127.0.0.1:5432`/`127.0.0.1:8080`
stay published for the human SSH-tunnel path only. DSN pieces
(host/port/user/password/dbname/`connect_timeout=3`) passed as env vars on
the service, matching `load.py`'s `FINOPS_DSN` convention.

## Error handling & known limitations

- **DB write failure** (connection dead, insert exception, timeout) — the
  whole `try` block's exception falls back to `_write_jsonl(rec)`, identical
  in shape to today's unconditional write. Capture is never blocked by DB
  issues; the cost is that recovering a fallback file requires manually
  running `load.py` against it later — a rare-path step, not a routine one.
- **Duplicate delivery** (Claude Code retries, mitm redelivers) — handled the
  same way `insert_raw` already handles it today: `on conflict (dedupe_key)`
  keeps inserts idempotent; `bump_turn_count` only fires on a genuinely new
  row.
- **Blocking the event loop** — mitmproxy's `response()` hook runs on a
  single asyncio loop, so a synchronous DB insert briefly blocks other
  in-flight requests for its duration. Today's synchronous file write has
  the same property. Acceptable at single-developer traffic levels; revisit
  only if this ever serves multiple concurrent users. **Revised after
  whole-branch review:** the connection DSN now carries `connect_timeout=3`,
  so a DB host that drops packets (rather than fast-refusing) caps the
  block at ~3s per attempt (up to two attempts via the reconnect-once path)
  instead of the OS's much longer default TCP connect timeout.

## Testing

- `mitmproxy/tests/test_db.py` — integration tests for
  `ensure_session_and_touch`, `insert_raw`, `bump_turn_count`,
  `record_meta`, and `is_message_call` against the real `attribution`
  Postgres container (skip-if-unreachable), mirroring the existing pattern
  in `loader/tests/test_load.py`. **Revised after implementation:** real
  integration tests were used instead of a mocked cursor (a stronger
  guarantee, not a deviation worth reverting) — this line originally said
  "mocked cursor," which was inaccurate.
- Manual smoke test — run `mitmdump -s addon.py` locally, drive one real
  Claude Code turn through it, confirm a `sessions` row and a `raw_data` row
  appear; stop Postgres mid-session and confirm the fallback JSONL line
  appears instead.
- No automated integration test for the TLS interception itself
  (impractical in CI) — smoke test only.

## Deployment / access note (not built in this step)

When this stack is deployed to a real server (out of scope here — "I'll
deploy later"), Postgres should not be publicly exposed on 5432. Keep it
bound to `localhost` on that host and reach it via an SSH tunnel
(`ssh -L 5432:localhost:5432 user@host`) from a workstation — local tools
(DBeaver, `psql`, etc.) then keep working against `localhost:5432` exactly as
they do today. Requires SSH access to whatever host is chosen; not part of
this spec.

## Explicitly out of scope (this step)

- `token_counters` and `turn_classification` — untouched; still populated
  only by the batch loader today, live population is a later step.
- Item #7's orchestrator and any analysis-worker dispatch (`find_ticket_ids`,
  `ActivityClassifier`, `JiraFetcher`/`TicketCorrelator`,
  `fingerprint_tool_use`) — none of that is wired to this ingest path.
- Deleting `loader/load.py` / `loader/parse.py` — kept as the fallback-file
  replay tool.
- Any change to the raw-proxy / LiteLLM modes (`docker-compose.yml`,
  `raw-proxy/`, `litellm/`) — this step only touches the mitm-subscription
  mode.
- Actual deployment (server provisioning, SSH tunnel setup) — deferred per
  the user's own framing of this task.

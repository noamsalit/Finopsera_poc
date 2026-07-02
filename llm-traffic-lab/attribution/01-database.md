# Step 1 — Database & schema

Phase-1 detail plan for item #1 of `token-attribution-first-steps.md`
("Store proxy data in a DB, keyed by user → session"). Everything else in the
plan reads from this.

## Decision: PostgreSQL (single container)

**Why not Mongo:** the raw capture is document-shaped, but the *goal* of this
project — token attribution — is an aggregation/join workload (`SUM tokens
GROUP BY user × task × activity`). SQL is built for that; Mongo's aggregation
pipeline and multi-way joins are the weak spot.

**Why Postgres wins the hybrid:** `JSONB` gives Mongo-style document storage
*inside* a relational engine. We keep the raw record **verbatim** in a `jsonb`
column (GIN-indexed, queryable) **and** get relational analytics for the derived
layer. One engine, one container, both jobs.

## Data flow (end to end)

```
 Claude Code (your subscription)
        │  HTTPS via HTTPS_PROXY
        ▼
 mitmproxy addon  ──►  data/mitm-subscription.jsonl      [CAPTURE — already running]
                            │
                            ▼
 loader  (host Python, attribution/loader/load.py)       [LOAD — batch, you run it]
   reads JSONL → inserts raw_data + token_counters,
   upserts sessions;  connects to localhost:5432
                            │
                            ▼
 PostgreSQL  (Docker container + named volume)           [STORE]
                            │
                            ▼
 you query it with SQL                                    [FETCH]
```

1. **Capture** — mitmproxy addon (Mode D, already running) appends one JSON line
   per intercepted request/response to `data/mitm-subscription.jsonl`. This file
   is the raw capture artifact and stays as the on-disk source of truth.
2. **Load** — host Python script (`attribution/loader/load.py`) reads the JSONL;
   for each record inserts `raw_data` (verbatim jsonb), and for `/v1/messages`
   records parses `usage` into `token_counters` and upserts the `sessions` row.
   Connects to the container's published port `localhost:5432`. Batch (run to
   sync), idempotent (dedupe on `request_id`). Not live streaming, for now.
3. **Store** — PostgreSQL in a Docker container; data in a named volume.
4. **Fetch** — query Postgres directly with SQL. Postgres IS the read/update
   interface; no custom API in phase 1.
   - `docker compose exec postgres psql -U finops -d finops`
   - a GUI (DBeaver / pgAdmin / TablePlus) on `localhost:5432`
   - analysis scripts via `psycopg`

   *(A REST API / dashboard is a later step, added only when a live consumer
   needs it — e.g. proxy live-ingest or a UI. Alternative not chosen: proxy
   writes straight into Postgres, skipping JSONL.)*

## Attribution grains

- **Session classification** (activity type): column on the `sessions` row.
- **Per-turn classification** (activity type): its own table, one row per turn.
  Both kept — this is a lab, explore both granularities.
- **Task correlation** (which ticket/s): **per-session only**, a list of task IDs
  on the `sessions` row. Logic for choosing/splitting handled later.

---

## Schema (DDL) — the 4 core tables

### 1. sessions  (one row per session; PK = session id; upserted)
```sql
create table sessions (
  session_id     text primary key,            -- x-claude-code-session-id (NOT random)
  account_user   text,                          -- resolved user (account_uuid / proxy identity)
  started_at     timestamptz,
  updated_at     timestamptz,                   -- bumped each time the session gets a new turn
  turn_count     int default 0,
  classification jsonb,                          -- SESSION-level activity, general json (filled by step #3)
  task_ids       jsonb                           -- LIST of task IDs, general json (filled by steps #2/#4/#5)
);
```
New session → insert. New prompt/turn in an existing session → update
`updated_at` / `turn_count`. `classification` and `task_ids` are nullable,
populated by later analysis steps.

### 2. raw_data  (one row per captured record; verbatim)
```sql
create table raw_data (
  id           bigserial primary key,
  account_user text,                             -- lifted for filter
  session_id   text references sessions(session_id),
  captured_at  timestamptz,                       -- record ts
  request_id   text,                              -- response request-id header (dedupe key)
  path         text,                              -- /v1/messages, /api/eval, ... (lifted for filter)
  data         jsonb not null,                    -- THE RAW capture, verbatim {ts,request,response}
  ingested_at  timestamptz default now()
);
create index on raw_data using gin (data);
create index on raw_data (session_id);
create index on raw_data (request_id);
```
`data` holds the whole record unchanged — the "keep it raw as JSON"
requirement. The scalar columns are a cheap index over it; the JSONB stays
source of truth. (Kept `request_id`/`path`/`captured_at` beyond your minimal
`id/user/session_id/data` because the loader needs `request_id` for idempotent
dedupe and `path` to know which rows are turns.)

### 3. token_counters  (one row per turn = one /v1/messages call)
```sql
create table token_counters (
  id            bigserial primary key,
  raw_id        bigint references raw_data(id),  -- the turn's raw row
  session_id    text references sessions(session_id),
  turn_index    int,                              -- order within session
  ts            timestamptz,
  model         text,
  stop_reason   text,
  input_tokens          int default 0,            -- fresh (uncached) input
  output_tokens         int default 0,            -- incl. thinking tokens
  thinking_tokens       int default 0,            -- reasoning subset of output
  cache_read_tokens     int default 0,            -- ~0.1x weight
  cache_creation_tokens int default 0             -- ~1.25x weight
);
create index on token_counters (session_id, turn_index);
create index on token_counters (model);
```
Counters live **here only** (not duplicated onto the analysis tables). Five
counters kept **un-summed** so they can be weighted later without re-ingesting.

### 4. turn_classification  (one row per turn; per-turn activity)
```sql
create table turn_classification (
  id             bigserial primary key,
  raw_id         bigint references raw_data(id),  -- the turn
  session_id     text references sessions(session_id),
  classification jsonb not null,                   -- per-turn activity, general json
  created_at     timestamptz default now()
);
```

---

## Example rollups (what the schema is for)
```sql
-- per session: token burn (join counters -> sessions)
select s.session_id, s.account_user,
       sum(c.input_tokens)          as input,
       sum(c.output_tokens)         as output,
       sum(c.thinking_tokens)       as thinking,
       sum(c.cache_read_tokens)     as cache_read,
       sum(c.cache_creation_tokens) as cache_creation
from token_counters c join sessions s using (session_id)
group by s.session_id, s.account_user;

-- per-session view: tokens by task list + session activity
select s.session_id, s.task_ids, s.classification,
       sum(c.input_tokens + c.output_tokens) as tokens
from sessions s join token_counters c using (session_id)
group by s.session_id, s.task_ids, s.classification;

-- per-turn view: tokens by per-turn activity
select tc.classification, sum(c.input_tokens + c.output_tokens) as tokens
from turn_classification tc
join token_counters c on c.raw_id = tc.raw_id
group by tc.classification;
```

---

## Build tasks (this step only)

1. **Container** — `postgres` service in a compose file (`postgres:17`, named
   volume, port `5432` published, `POSTGRES_DB=finops`), `initdb/` mounting the
   DDL.
2. **DDL** — `attribution/sql/001_schema.sql` (the 4 tables above).
3. **Loader** — `attribution/loader/load.py` + `requirements.txt` (`psycopg`).
   Host Python. JSONL → `raw_data` (verbatim jsonb) + parse `usage` into
   `token_counters`, upsert `sessions`. Handles streaming (message_start +
   message_delta) and non-streaming usage. Idempotent on `request_id`.
4. **Smoke query** — run the per-session rollup; confirm totals match a manual
   count over the JSONL.

`classification` / `task_ids` / `turn_classification` are created now but
populated by later steps (#2–#5).

---

## Decisions (all resolved for phase 1)

1. **Tokens, not dollars.** Report token counts; five counters kept un-summed.
   Pricing/dollars reserved for later, not built now.
2. **Both per-session AND per-turn classification.** Lab — explore both;
   cost/implementation out of scope for now. Session activity on the `sessions`
   row; per-turn activity in `turn_classification`.
3. **Loader runs as host Python** (Python on global PATH). Only Postgres runs in
   Docker; loader connects over `localhost:5432`.
4. **Task correlation is per-session, a list of task IDs** (`sessions.task_ids`).
   Per-turn task correlation removed. Split/choice logic handled in a later step.
5. **Classification payload is general JSON** (no fixed activity enum yet) —
   discover the bucket schema empirically.

## Reserved for later (not built in step 1)
- Multi-vote / confidence-scored variants of classification & task (the plan's
  "combine signals later" note) — current tables hold a single value each.
- `ground_truth` eval table (branch+commit+ticket-agree) for grading signals.
- `model_pricing` (only if we ever move from tokens to dollars).
- A REST API / dashboard, and/or proxy-direct-to-DB ingest.

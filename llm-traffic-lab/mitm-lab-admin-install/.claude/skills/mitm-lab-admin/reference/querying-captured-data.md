# Querying captured Claude traffic data

This explains the data model so you (the agent) can help the user query,
aggregate, and explore it -- explain this conversationally rather than
dumping raw schema at them.

## What's actually populated

- **`sessions`** -- one row per Claude Code session. Columns:
  `session_id` (text, primary key), `account_user` (the Anthropic org
  identifier), `started_at`, `updated_at`, `turn_count`.
- **`raw_data`** -- one row per captured API call. The interesting column
  is `data` (jsonb) -- the full captured request/response, verbatim.
  Also has `session_id` (references `sessions`), `path`, `captured_at`,
  `request_id`.

## What's NOT populated -- don't be confused by empty results

- **`token_counters`** and **`turn_classification`** exist in the schema
  (built for a different, offline batch-processing pipeline) and are not
  kept up to date by the live capture path this data comes from.
  `turn_classification` is fully empty. `token_counters` is *not*
  empty -- it has a small legacy batch (a few dozen rows) from that
  pipeline's one-time early test run, covering only a couple of
  sessions, and hasn't grown since. Don't mistake that stale handful of
  rows for an actively-maintained token-usage table; it doesn't track
  the (much larger, still-growing) `raw_data` table.
- `sessions.classification` and `sessions.task_ids` (jsonb columns) are
  also unpopulated for the same reason.

## Reaching into `raw_data.data` (jsonb)

The shape is `{"ts": ..., "request": {...}, "response": {...}}`. Useful
paths:

```sql
-- the request path, e.g. '/v1/messages?beta=true'
data->'request'->>'path'

-- the HTTP method
data->'request'->>'method'

-- request headers (redacted -- see below)
data->'request'->'headers'

-- response status code
(data->'response'->>'status')::int

-- response body (present for non-streaming responses)
data->'response'->'body'

-- for streaming (SSE) responses, the parsed event list instead
data->'response'->'sse_events'
```

## Redaction -- expected, not a bug

`Authorization`, `x-api-key`, `Cookie`, and similar headers are already
truncated and redacted client-side before this data ever reached the
database (only the first 14 characters are kept, then an ellipsis and
`REDACTED`, e.g. `Bearer sk-ant-…REDACTED`). If a query surfaces a
header like this, that's the captured, correct value -- not missing
data.

## Starter queries

```sql
-- Most recent sessions
select session_id, account_user, turn_count, updated_at
from sessions
order by updated_at desc
limit 20;

-- Requests in the last 24 hours
select id, session_id, path, captured_at
from raw_data
where captured_at > now() - interval '24 hours'
order by captured_at desc;

-- Count of requests by path
select data->'request'->>'path' as path, count(*)
from raw_data
group by 1
order by 2 desc;

-- Response status code distribution
select (data->'response'->>'status')::int as status, count(*)
from raw_data
group by 1
order by 2 desc;

-- A single session's full turn-by-turn history
select id, captured_at, data->'request'->>'path' as path,
       (data->'response'->>'status')::int as status
from raw_data
where session_id = '<session_id>'
order by captured_at asc;
```

## This connection cannot write

The `finops_readonly` role has no `INSERT`/`UPDATE`/`DELETE`/DDL grants
at all -- any write attempt fails with a permissions error at the
database level, regardless of what's asked. Don't try to work around
this; it's intentional.

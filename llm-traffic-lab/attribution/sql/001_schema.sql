-- Token-attribution phase 1 schema. See attribution/docs/specs/01-database.md.

create table if not exists sessions (
  session_id     text primary key,           -- x-claude-code-session-id (NOT random)
  account_user   text,                        -- resolved identity (org uuid for now)
  started_at     timestamptz,
  updated_at     timestamptz,
  turn_count     int default 0,
  classification jsonb,                        -- SESSION-level activity (filled later)
  task_ids       jsonb                         -- LIST of task ids (filled later)
);

create table if not exists raw_data (
  id           bigserial primary key,
  dedupe_key   text not null unique,           -- request-id or sha1:<hash> (idempotency)
  account_user text,
  session_id   text references sessions(session_id),
  captured_at  timestamptz,
  request_id   text,
  path         text,
  data         jsonb not null,                 -- THE RAW capture, verbatim
  ingested_at  timestamptz default now()
);
create index if not exists raw_data_data_gin on raw_data using gin (data);
create index if not exists raw_data_session on raw_data (session_id);
create index if not exists raw_data_request_id on raw_data (request_id);

create table if not exists token_counters (
  id            bigserial primary key,
  raw_id        bigint not null references raw_data(id) unique,  -- one per turn
  session_id    text references sessions(session_id),
  turn_index    int,                            -- filled by finalize (window)
  ts            timestamptz,
  model         text,
  stop_reason   text,
  message_id    text,
  input_tokens          int default 0,
  output_tokens         int default 0,          -- INCLUDES thinking_tokens
  thinking_tokens       int default 0,          -- subset of output_tokens
  cache_read_tokens     int default 0,
  cache_creation_tokens int default 0
);
create index if not exists token_counters_session on token_counters (session_id, turn_index);

create table if not exists turn_classification (
  id             bigserial primary key,
  raw_id         bigint not null references raw_data(id),
  session_id     text references sessions(session_id),
  classification jsonb not null,
  created_at     timestamptz default now()
);

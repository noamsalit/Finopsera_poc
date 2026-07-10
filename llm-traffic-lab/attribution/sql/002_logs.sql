-- Operational logs for the live mitm ingest path (troubleshooting).
-- See attribution/docs/specs/08-mitm-live-ingest.md. Best-effort table: no
-- foreign keys to sessions/raw_data, so a logging write can never fail
-- because the row it references doesn't exist yet (or ever).

create table if not exists logs (
  id         bigserial primary key,
  ts         timestamptz default now(),
  level      text not null,              -- INFO / WARNING / ERROR
  source     text not null,              -- e.g. 'db.ingest'
  event      text not null,              -- short code, e.g. 'ingest_ok', 'ingest_failed', 'reconnect'
  session_id text,                       -- best-effort, no FK
  raw_id     bigint,                     -- best-effort, no FK
  message    text,
  context    jsonb                       -- arbitrary structured extra (exception text, path, attempt #, ...)
);
create index if not exists logs_ts on logs (ts);
create index if not exists logs_session on logs (session_id);
create index if not exists logs_level on logs (level);

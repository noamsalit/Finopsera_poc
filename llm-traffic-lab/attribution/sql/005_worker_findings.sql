-- llm-traffic-lab/attribution/sql/005_worker_findings.sql
-- Attribution Orchestrator (plan.md item #7) -- see
-- docs/superpowers/specs/2026-07-20-orchestrator-design.md

create table if not exists worker_findings (
  id          bigserial primary key,
  raw_id      bigint references raw_data(id),      -- null for session-scoped rows
  session_id  text references sessions(session_id) not null,
  scope       text not null check (scope in ('turn', 'session')),
  worker_name text not null,
  target      text not null,        -- 'task_ids' | 'classification'
  result      jsonb not null,       -- worker's raw output, unmodified
  created_at  timestamptz default now(),
  updated_at  timestamptz default now()   -- bumped only when a session-scoped row is replaced
);

-- turn-scoped: exactly one row per (raw_id, worker_name); never replaced
create unique index if not exists worker_findings_turn_uidx
  on worker_findings (raw_id, worker_name) where scope = 'turn';

-- session-scoped: exactly one CURRENT row per (session_id, worker_name); replaced on rerun
create unique index if not exists worker_findings_session_uidx
  on worker_findings (session_id, worker_name) where scope = 'session';

create index if not exists worker_findings_session_worker_idx
  on worker_findings (session_id, worker_name);

-- turn_classification is now written per-turn by the orchestrator with no
-- other duplicate guard. Dedupe first (keep the earliest id per raw_id) --
-- this is a no-op today (the table has never been written to), but must
-- run before the unique index in case that changes before this migration
-- is applied.
delete from turn_classification a
using turn_classification b
where a.raw_id = b.raw_id and a.id > b.id;

create unique index if not exists turn_classification_raw_id_uidx on turn_classification (raw_id);

-- sessions.task_ids is documented in 001_schema.sql as "LIST of task ids"
-- (a jsonb array). The orchestrator's passthrough write (Task 6) assumes
-- an OBJECT keyed by worker name instead, and jsonb_set with a text path
-- key raises on a jsonb array. This is safe only because task_ids is null
-- everywhere today -- if any session already has a populated array-shaped
-- task_ids before this ships, clear it first:
-- update sessions set task_ids = null where jsonb_typeof(task_ids) = 'array';

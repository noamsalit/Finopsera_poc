-- Ground-truth tagging for the Finops UI. See
-- docs/superpowers/specs/2026-07-28-finops-ui-design.md.

create table if not exists session_tags (
  id              bigserial primary key,
  session_id      text not null references sessions(session_id),
  activity_bucket text,
  task_id         text,
  notes           text,
  tagged_by       text not null,
  created_at      timestamptz default now(),
  updated_at      timestamptz default now(),
  -- Deliberately NOT unique on session_id alone: multiple taggers per session
  -- is the point -- inter-rater agreement is what tells you whether the
  -- 7-bucket taxonomy is reliably applicable at all.
  unique (session_id, tagged_by)
);

-- Placeholder. Created now so enabling turn-level tagging later needs no
-- migration -- same pattern as worker_findings pre-building scope='session'.
create table if not exists turn_tags (
  id              bigserial primary key,
  raw_id          bigint not null references raw_data(id),
  session_id      text not null references sessions(session_id),
  activity_bucket text,
  task_id         text,
  notes           text,
  tagged_by       text not null,
  created_at      timestamptz default now(),
  updated_at      timestamptz default now(),
  unique (raw_id, tagged_by)
);

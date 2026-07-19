-- Raw data redundancy elimination. See
-- docs/superpowers/specs/2026-07-19-raw-data-dedup-design.md.

alter table raw_data alter column data drop not null;
alter table raw_data add column if not exists request_meta jsonb;
alter table raw_data add column if not exists response_meta jsonb;
alter table raw_data add column if not exists history_upto_pos int;
alter table raw_data add column if not exists response_msg_pos int;
alter table raw_data add column if not exists dedup_complete boolean not null default false;

create table if not exists session_system_chunks (
  id                bigserial primary key,
  session_id        text not null references sessions(session_id),
  chunk_slot        int not null,
  content_hash      text not null,
  content           jsonb not null,
  first_seen_raw_id bigint not null references raw_data(id),
  first_seen_at     timestamptz not null default now(),
  unique (session_id, chunk_slot, content_hash)
);

create table if not exists session_tool_versions (
  id                bigserial primary key,
  session_id        text not null references sessions(session_id),
  tool_name         text not null,
  content_hash      text not null,
  content           jsonb not null,
  first_seen_raw_id bigint not null references raw_data(id),
  first_seen_at     timestamptz not null default now(),
  unique (session_id, tool_name, content_hash)
);

create table if not exists raw_data_system_refs (
  raw_id       bigint not null references raw_data(id),
  session_id   text not null,
  chunk_slot   int not null,
  content_hash text not null,
  primary key (raw_id, chunk_slot),
  foreign key (session_id, chunk_slot, content_hash)
    references session_system_chunks (session_id, chunk_slot, content_hash)
);

create table if not exists raw_data_tool_refs (
  raw_id       bigint not null references raw_data(id),
  session_id   text not null,
  tool_name    text not null,
  content_hash text not null,
  primary key (raw_id, tool_name),
  foreign key (session_id, tool_name, content_hash)
    references session_tool_versions (session_id, tool_name, content_hash)
);

create table if not exists session_messages (
  id                bigserial primary key,
  session_id        text not null references sessions(session_id),
  position          int not null,
  role              text not null,
  content           jsonb not null,
  content_hash      text not null,
  first_seen_raw_id bigint not null references raw_data(id),
  unique (session_id, position)
);
create index if not exists session_messages_session on session_messages (session_id, position);

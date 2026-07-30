-- Sub-agent scoping. See docs/superpowers/specs/2026-07-28-finops-ui-design.md.
--
-- A single x-claude-code-session-id covers MANY independent conversations:
-- Claude Code's sub-agents (web search, task agents, status monitors) run
-- inside the same CLI process and inherit the session header. One real
-- session was measured with 54 distinct agents across 3033 turns.
--
-- session_messages is an append-only log keyed on (session_id, position), so
-- the first conversation to arrive claims the positions and every other
-- conversation mismatches at position 0 -- read as "history divergence" and
-- dumped to the inline fallback, where the orchestrator never looks. That is
-- the bulk of the ~75% analysis gap.
--
-- x-claude-code-agent-id is the discriminator, and it is already present in
-- captured traffic; it was simply never lifted out of the raw JSON.
-- NULL means the main thread -- a real value, not a missing one. Main-thread
-- turns are 57% of billable spend.

alter table raw_data         add column if not exists agent_id text;
alter table session_messages add column if not exists agent_id text;
alter table token_counters   add column if not exists agent_id text;

create index if not exists raw_data_agent on raw_data (session_id, agent_id);
create index if not exists token_counters_agent on token_counters (session_id, agent_id);

-- The scoping fix. coalesce(agent_id,'') keeps NULL (main thread) as one
-- coherent group rather than letting NULLs bypass the constraint entirely --
-- in Postgres, NULLs in a unique index are all distinct, so without the
-- coalesce every main-thread message would be allowed to duplicate.
alter table session_messages drop constraint if exists session_messages_session_id_position_key;
drop index if exists session_messages_session_agent_position;
create unique index session_messages_session_agent_position
  on session_messages (session_id, coalesce(agent_id, ''), position);

create index if not exists session_messages_agent
  on session_messages (session_id, agent_id, position);

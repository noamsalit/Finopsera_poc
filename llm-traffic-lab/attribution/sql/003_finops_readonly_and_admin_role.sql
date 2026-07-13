-- attribution/sql/003_finops_readonly_and_admin_role.sql
-- Splits Postgres access: `finops_admin` becomes the only role that can
-- write (used by the ingest API's server-side config, and directly by
-- the lab admin); `finops_readonly` becomes genuinely read-only, safe to
-- give to anyone with SSH access to a future deployment host.
--
-- NOTE: this migration does NOT touch `finops` itself. `finops` is this
-- cluster's POSTGRES_USER, which the postgres:17 image makes the actual
-- initdb *bootstrap superuser* (pg_roles.oid = 10) -- not just "a
-- superuser that happens to own tables". Postgres unconditionally
-- refuses to strip the bootstrap superuser's SUPERUSER attribute and
-- refuses a blanket `reassign owned by finops` (it owns objects
-- "required by the database system"). Both are hard restrictions with
-- no SQL-level workaround -- confirmed by running exactly those two
-- statements against this project's live cluster. So instead of
-- demoting `finops`, this migration retires it as a live credential
-- (nothing in the new architecture is configured to use it going
-- forward) and introduces a brand-new role, `finops_readonly`, for
-- genuinely enforced read-only access. See
-- docs/specs/local-mitm-capture-and-ingest-api.md.

-- 1. Create the admin role if it doesn't already exist.
do $$
begin
  if not exists (select from pg_roles where rolname = 'finops_admin') then
    create role finops_admin with login password 'finops_admin_dev' superuser;
  end if;
end
$$;

-- 2. Move ownership of each existing app table (and its sequence) to
--    finops_admin individually. A blanket `reassign owned by finops`
--    fails here (see note above) because finops also owns cluster
--    objects reassignment can't touch -- but ordinary user tables and
--    sequences reassign individually without issue. Idempotent: a
--    no-op if already owned by finops_admin.
alter table public.sessions             owner to finops_admin;
alter table public.raw_data             owner to finops_admin;
alter table public.logs                 owner to finops_admin;
alter table public.token_counters       owner to finops_admin;
alter table public.turn_classification  owner to finops_admin;

alter sequence public.raw_data_id_seq             owner to finops_admin;
alter sequence public.logs_id_seq                 owner to finops_admin;
alter sequence public.token_counters_id_seq       owner to finops_admin;
alter sequence public.turn_classification_id_seq  owner to finops_admin;

-- 3. Also reassign ownership of the *database itself*. On Postgres 15+,
--    schema public is owned by the pseudo-role pg_database_owner, which
--    transparently grants the privileges of whoever owns the database --
--    so without this step, whoever owns the `finops` database would
--    still effectively own schema public (CREATE, DROP SCHEMA CASCADE)
--    regardless of every table-level grant below. Idempotent: a no-op
--    if already owned by finops_admin.
alter database finops owner to finops_admin;

-- 4. Create a genuinely fresh, never-superuser read-only role. Not
--    `finops` -- see the note at the top of this file for why that
--    role can't be reused here.
do $$
begin
  if not exists (select from pg_roles where rolname = 'finops_readonly') then
    create role finops_readonly with login password 'finops_readonly_dev';
  end if;
end
$$;

grant connect on database finops to finops_readonly;
grant usage on schema public to finops_readonly;
grant select on all tables in schema public to finops_readonly;
alter default privileges for role finops_admin in schema public
  grant select on tables to finops_readonly;

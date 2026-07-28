# Finops UI — Design

## Goal

A three-page web UI over the attribution data: a **dashboard** (read-only
visual summary), a **chat** page (natural-language questions answered by the
`claude` CLI against the DB), and a **tagging** page (internal ground-truth
capture). POC scope, single deployment on the existing Hetzner VM.

**Why now:** token data is complete (6,553 of 6,554 turns, all 64 sessions)
but nothing surfaces it. Classification is *not* complete (68 turns, ~1%), so
the UI must show token/session data as the primary content and treat
classification as a labelled-sparse overlay — never as if it covered
everything.

## POC mode — explicit quality tradeoff

The user has explicitly de-prioritised scalability, robustness and
maintainability for this build, in favour of speed. **Security is the one
non-negotiable.** Concretely, this build:

- hardcodes SQL and config rather than building query/filter abstractions
- shows **real** data on the dashboard (that is the deliverable) but hardcodes
  everything around it — model list, bucket list, palette, ranges
- ships no test suite (a deliberate departure from repo convention)
- stubs anything fiddly rather than building it properly

**What is NOT traded away:** the read-only role for chat SQL, the shared-password
gate, and binding to localhost only. Those are load-bearing and stay.

## Decisions taken (confirmed with the user)

| Decision | Choice |
|---|---|
| Headline metric | **Tokens only** — no $ estimate. Subscription billing means no per-token invoice to reconcile against; a $ figure would be fake precision. |
| Stack | **Python + server-rendered HTML** (Flask + Jinja2), charts via inlined JS. No node, no build step — matches the repo's "plain scripts over frameworks" convention. |
| Chat backend | **`claude` CLI + a skill file** carrying schema knowledge and example queries. |
| Auth | **Shared password**, one for the whole app. |
| Tag unit | **Session now; turn-level is a UI placeholder only** — turn tagging is deferred until classification work resumes. |
| Tag content | **Activity bucket + task ID** (both). |
| Task ID input | **Free text now, Jira dropdown later.** |
| Per-user | A **filter**, not the headline chart — see below. |

## Data reality this UI must respect

Measured 2026-07-28. These are not incidental; each one changes the design.

- **One `account_user` is 99.5% of all activity** (57 of 64 sessions, 6,496 of
  6,553 turns). A "tokens by user" bar chart would be one bar and two slivers.
  Per-user is therefore a **filter/selector**, plus a column in the sessions
  table — not a chart.
- **Cache dominates**: 1.02B cache-read vs 5.4M billable tokens (~188:1). This
  is the most interesting fact in the dataset and nothing currently shows it.
- **Classification covers ~1% of turns** (68 of 6,553) and `ticket_correlator_llm`
  has produced nothing at all. Any classification view carries an explicit
  coverage badge.
- **`token_counters` needs filtering**: 144 rows are `count_tokens`/web-app
  calls, not real turns. They are all zero-token so sums are unaffected, but
  `count(*)` overcounts. **Always join to `raw_data` and filter
  `split_part(path,'?',1) = '/v1/messages'`.**
- Only 4 models appear: `claude-sonnet-5` (5,875), `claude-haiku-4-5` (485),
  `claude-opus-4-8` (336), `claude-opus-5` (1). A fixed 4-hue categorical
  assignment covers the whole domain — no cycling, no generated hues.

## Page 1 — Dashboard

Filters in one row at the top: **user** (default "All users") and **time range**
(7d / 30d / All). Both apply to everything below.

### Stat tiles (not charts)

Five headline numbers, per `choosing-a-form.md`'s "single headline → stat tile":

`total tokens` · `turns` · `sessions` · `billable tokens` · `top model`

### Chart 1 — Tokens over time

Change-over-time → **line chart**, one line per model, x = day.

- 4 series → legend always present, and ≤ 4 so all are also direct-labeled.
- **One y-axis.** Cache-read and billable differ by ~200x; they do **not** share
  a chart. Cache-read gets its own tile/chart, never a second axis.
- 2px lines, ≥8px markers, recessive grid.

### Chart 2 — Cache efficiency

A single ratio → **stat tile with a meter**, not a pie. Shows cache-read as a
share of total tokens (~99.5%) with the raw 188:1 ratio as the hero number.

### Sessions table

The investigative surface and the bridge to the tagging page. Columns:
`session_id` · `user` (only when "All users" selected) · `started` · `turns` ·
`billable` · `cache read` · `activity` (or "—" when unclassified) · link to tag.
Sortable; click-through to a session detail view.

### Chart 3 — Activity breakdown

Categorical magnitude → **horizontal bar chart**, 7 buckets, sorted by value.

Carries a permanent coverage badge: **"68 of 6,553 turns classified (1%)"**.
The badge is part of the component, not an optional annotation — a 1% sample
must never render as if it were the population.

### Color

Follows `references/palette.md`'s categorical theme in fixed order for the four
models. **`scripts/validate_palette.js` must be run for both light and dark
surfaces before shipping**, and any FAIL fixed by snapping to a passing step —
not by eyeballing. Dark mode is selected from the same ramps, not an automatic
inversion.

## Page 2 — Chat

A single-turn (then conversational) box: question in, answer out, with the SQL
it ran shown collapsibly so answers are auditable.

**Backend:** reuse `orchestrator/claude_cli_client.py`'s subprocess approach —
already proven in production on this host — pointed at a new skill file that
carries the schema, the data-reality caveats above, and example queries.

**Safety:** the chat's DB connection uses the existing **`finops_readonly`**
role, so generated SQL cannot mutate anything regardless of what the model
writes. This is a role-level guarantee, not prompt instructions. The app's own
tag writes use a separate connection with write access — the two are never
shared.

Also bounded: statement timeout, row cap on results, and the CLI's existing
120s subprocess timeout.

## Page 3 — Tagging (ground truth)

The eval set `plan.md` has wanted since day one and which has never existed —
without it there's no way to answer "is the LLM classifier beating the free
tool-use fingerprint?"

**Flow:** list sessions (unlabelled first) → open one → read its messages →
assign **activity bucket** (7-way radio) + **task ID** (free text) + optional
notes → save → next.

**Turn-level tagging is a visible placeholder only** — the session detail view
lists turns with a disabled "tag this turn" affordance, so the shape is
established without building it. Deferred per the user's decision to revisit
after classification work resumes.

### Schema

```sql
create table if not exists session_tags (
  id              bigserial primary key,
  session_id      text not null references sessions(session_id),
  activity_bucket text,          -- one of the 7 ActivityBucket values
  task_id         text,          -- free text now; a Jira key later
  notes           text,
  tagged_by       text not null, -- tagger name; app-level, not a real account
  created_at      timestamptz default now(),
  updated_at      timestamptz default now(),
  unique (session_id, tagged_by) -- one tag per tagger per session
);

-- Placeholder, created now so enabling turn tagging needs no migration --
-- mirrors how worker_findings pre-built its scope='session' support.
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
```

`unique (session_id, tagged_by)` deliberately allows **multiple taggers per
session** — inter-rater agreement is the thing that tells you whether the
7-bucket taxonomy is even reliably applicable, and collapsing to one tag per
session would throw that away.

## Deployment

New `finops-ui` service, same VM, same `finops-net` network, its own compose
file (`docker-compose.ui.yml`) mirroring the ingest-api pattern. Port 8091.

**Access: SSH tunnel only — decided.** The service binds `127.0.0.1:8091` and
**port 8091 is never opened in the Hetzner firewall.** Taggers reach it with:

```bash
ssh -N -L 8091:localhost:8091 root@128.140.57.172
# then browse http://localhost:8091
```

This adds **zero** new internet-facing attack surface — it reuses exactly the
access path the read-only DB already uses. The shared password is then a second
layer behind SSH key auth, not the only thing standing between the internet and
the app. Plain HTTP is acceptable *specifically because* the transport is
already encrypted by SSH; this would not be acceptable on an open port.

The build context must be `llm-traffic-lab/` (same reason ingest-api's is) if
the UI imports anything from `attribution/`.

## Testing

**No automated tests in this build** — a deliberate POC tradeoff (see POC mode
above), and a departure from repo convention worth re-adding if this outlives
the POC.

Manual verification instead:
- every page redirects to login when unauthenticated
- the chat's connection genuinely rejects a mutating statement (run one and
  confirm the DB refuses it — do not take the prompt's word for it)
- `curl` from outside the VM to port 8091 is refused/times out
- dashboard totals match the same query run directly in `psql`

## Explicitly deferred

1. Turn-level tagging (UI placeholder only).
2. Jira dropdown for task IDs (free text until Jira creds are added).
3. Per-user real accounts — `tagged_by` is an app-level name, not an identity.
4. Any $ / cost modelling.
5. Consolidation of worker findings — the dashboard shows raw per-worker
   output; it does not adjudicate between workers.

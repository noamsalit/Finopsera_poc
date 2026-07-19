# Token Attribution — Handover

Status snapshot of `plan.md` ("Token attribution — first steps"), as of `main` @
`d7badc9`. Read `plan.md` first for the original intent behind each item; this
doc tracks what's actually been built against it.

## What exists today

**Storage (item #1 — done).** PostgreSQL in Docker (`llm-traffic-lab/docker-compose.yml`),
schema in `attribution/sql/001_schema.sql`, design in
`attribution/docs/specs/01-database.md`. Four tables:
- `sessions` — one row per session, upserted. `classification` and `task_ids`
  are nullable `jsonb`, populated by the analysis steps below.
- `raw_data` — one row per captured mitm record, verbatim `jsonb` (`data`
  column), plus lifted scalar columns (`session_id`, `request_id`, `path`,
  `captured_at`) for filtering/dedup. **`raw_data.id` is the canonical
  per-piece identifier (`raw_id`) used everywhere below** — chosen over
  `token_counters.turn_index` because it's available immediately on insert,
  with no dependency on a later finalize step.
- `token_counters` — one row per turn (`/v1/messages` call), five token
  counters kept un-summed (`input`, `output`, `thinking`, `cache_read`,
  `cache_creation`). `turn_index` is a computed ordinal, filled in by
  `finalize()` after load — an ordering convenience, not an identifier.
- `turn_classification` — one row per turn, `classification` jsonb, keyed by
  `raw_id`.

**Loader (item #1 — done, batch-only for now).** `attribution/loader/parse.py`
(pure JSONL→record parsing, streaming-usage extraction) +
`attribution/loader/load.py` (DB-facing: `ensure_session` → `insert_raw` →
`insert_counters` → `finalize()`). Host Python, run manually against
`data/mitm-subscription.jsonl`, idempotent on `request_id`/`dedupe_key`.

### raw_data dedup (live ingest path)

**Live ingest deduplication (planned → done).** The live ingest path
(`ingest-api/store.py`) now deduplicates `system`/`tools`/`messages`
per-session instead of storing verbatim JSON per turn. Content-identical
blocks are stored once per session, with `raw_data.data` pointing to a
content hash (`sha256`-derived hex string) instead of the verbatim JSON;
actual blocks are kept in the `system_chunks`, `tool_versions`, and
`messages` tables respectively, keyed by content hash. A per-session advisory
lock serializes ingest and dedup atomically. `token_counters` is now populated
by the live path (previously dormant), recording the five un-summed token
counters per turn. This is a forward-only migration — no backfill of
pre-cutover rows. Full design, system/tool/message hashing, SSE reconstruction,
dedup ordering, concurrency model, and divergence handling (history mismatch)
at `docs/superpowers/specs/2026-07-19-raw-data-dedup-design.md`.

**Workers built (items #2, #3, #4, #6 — all standalone, all merged to
`main`).** Every worker is deliberately lean: pure function or a small class
with an *injected* client, no DB access, no orchestration concerns. That's
all intentionally deferred to item #7 (below).

| # | Worker | File | Shape | Notes |
|---|---|---|---|---|
| 2 | `find_ticket_ids` | `workers/ticket_id.py` | pure function | Regex ticket-ID match over `(raw_id, text)` pieces. Patterns caller-supplied (env var). |
| 3 | `ActivityClassifier` | `workers/activity_classifier.py` | class, injected Anthropic client | LLM classification into a fixed 7-bucket `ActivityBucket` enum (research, development, debugging, planning_design, operations, administration, unclassified). Independent (non-normalized) confidence per bucket. Two-scope design: session-level (`context=""`, all pieces) or turn-level (`context=<rolling summary>`, last piece only) — caller's choice. |
| 4 | `JiraFetcher` + `TicketCorrelator` | `workers/jira_fetcher.py`, `workers/ticket_correlator.py` | classes, injected Jira/Anthropic clients | Two-worker split: fetch the user's candidate tickets from Jira, then LLM-correlate session pieces against that shortlist. Dynamic per-call Pydantic schema (fields named by candidate index, not ticket ID, since ticket IDs contain hyphens). |
| 6 | `fingerprint_tool_use` | `workers/tool_use_fingerprint.py` | pure function | LLM-free activity signal from the *distribution of tool calls* in a turn/session. Imports `ActivityBucket` from worker #3 (first cross-worker import) so the two mechanisms can never define different taxonomies. Confidence here is a true proportion (sums to 1) — a deliberate, documented semantic difference from #3's independent votes. |
| 5 | *(not built)* | — | — | Code→task correlation (git diff/commit matching). Explicitly deferred — "we'll get it last." |

Each worker has its own design spec under `attribution/docs/specs/0N-*.md` and
was built via spec → TDD plan → subagent-driven implementation → task review →
final whole-branch review, one PR per item, merged in order #1→#2→#3→#4→#6.

**Real-data grounding done for item #7's benefit:** two non-trivial shaping
problems were investigated against actual captured traffic and are documented
in the specs, not yet implemented:
- *History replay* (`02-ticket-correlation.md`): Claude Code resends full
  conversation history every turn, so "new content since last turn" must be
  computed by the caller — not built yet.
- *SSE tool-call reconstruction* (`06-tool-use-fingerprint.md`): streamed
  `tool_use` blocks arrive as a `content_block_start` shell plus
  `input_json_delta.partial_json` chunks that must be accumulated per
  content-block index before a real `{name, input}` exists. Verified
  end-to-end against a real captured Bash command.

## What's in progress

**Item #7 — Orchestrator.** Branch `feat/orchestrator` open (off `main` @
`d7badc9`), design under discussion, not yet written up or built. Working
direction so far (not finalized):
- Single transport-agnostic entry point, `Orchestrator.ingest(raw_record: dict)`,
  called once per captured record — same shape whether invoked by a batch
  loop over the JSONL today or by item #8's future live endpoint.
- `ingest()` does the raw insert (`ensure_session`→`insert_raw`→`insert_counters`,
  reusing `load.py`'s existing sequence) **synchronously first**, then
  dispatches analysis workers concurrently (leaning towards a thread pool) —
  this ordering is what avoids the race the user flagged (an analysis result
  arriving before the row it references exists).
- Concurrent writers into the same jsonb column (e.g. `sessions.classification`
  from both #3 and #6) need a merge strategy — leaning DB-level
  (`SELECT ... FOR UPDATE` + replace-by-source-key) over in-process locks, so
  it stays correct if the orchestrator ever runs as multiple processes.
- Proposed multi-vote shape for `sessions.task_ids`, `sessions.classification`,
  and `turn_classification.classification`: a jsonb list of
  `{"source": "<worker>", ...}` entries, one per contributing mechanism,
  matching `plan.md`'s cross-cutting note to keep outputs as
  confidence-scored votes rather than resolving a winner now.
- Still open, deliberately deferred rather than decided: combining #3 vs #6
  when they disagree; rolling-summary generation for #3's turn-scope calls;
  `JiraFetcher`/`TicketCorrelator`'s run cadence (not per-turn, since Jira
  tickets don't change turn-to-turn); `sessions.classification`'s session-level
  recompute trigger (no session-end rule exists yet).

No code has been written for item #7 yet — this is all still at the
architecture-discussion stage.

## What's not started

- **Item #5** (code→task correlation) — explicitly deferred by request.
- **Item #8** (full live service — mitm proxy pushes directly, orchestrator
  runs live instead of batch) — depends on item #7 existing first; the
  orchestrator's `ingest()` entry point is being shaped now so item #8 can
  wire a live caller into it later without redesigning the orchestrator.
- The cross-mechanism **combiner/confidence-scoring step** (plan.md's
  cross-cutting note) — no mechanism's output is being reconciled with
  another's yet; they'll coexist as separate votes until this is designed.
- A **ground-truth eval table** (branch+commit+ticket-agree cases) to grade
  the cheaper signals against — not built.

## Repo conventions worth knowing

- **Branching:** branch directly off current `main` for new work (all prior
  PRs are merged in linear order, verified via `git merge-base` before each
  PR); one worktree per independent task under `.worktrees/`.
- **Workers stay DB-free.** All fetch/shape/push and cross-worker
  coordination is the orchestrator's job, not the workers'.
- **Dependency injection**, not internal construction — every LLM/API client
  is passed into a worker's `__init__`, never built or read from env inside
  the worker itself.
- **Schema hardening over post-hoc validation** for LLM structured output —
  shape the Pydantic model so the required fields make incompleteness
  impossible to construct, rather than validating after the fact.
- Build cycle per item: spec doc → TDD plan → `subagent-driven-development`
  (implementer → task review → fix loop → final whole-branch review) → PR
  against `main` → merge.

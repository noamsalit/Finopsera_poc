# Token Attribution — Handover

Status snapshot of `plan.md` ("Token attribution — first steps"), as of `main` @
`332b58a` (2026-07-28). Read `plan.md` first for the original intent behind each
item; this doc tracks what's actually been built against it.

**The system is live.** Items #1–#4, #6 and #7 are built, merged, and running in
production on a Hetzner VM (`128.140.57.172`) that has been ingesting real
captured traffic for a week. See "Live deployment" below for what that actually
looks like in practice — including the parts that are deployed but not working.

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

**Real-data grounding done for item #7's benefit — both now implemented.** Two
non-trivial shaping problems were investigated against actual captured traffic,
documented in the specs, and have since been built:
- *History replay* (`02-ticket-correlation.md`): Claude Code resends full
  conversation history every turn, so "new content since last turn" must be
  computed by the caller. **Solved** by the dedup redesign plus
  `orchestrator/context.py`, which selects `session_messages` rows by
  `first_seen_raw_id = raw_id` — the turn that first introduced each row — so
  workers only ever see genuinely new content, with no diffing.
- *SSE tool-call reconstruction* (`06-tool-use-fingerprint.md`): streamed
  `tool_use` blocks arrive as a `content_block_start` shell plus
  `input_json_delta.partial_json` chunks that must be accumulated per
  content-block index before a real `{name, input}` exists. Verified
  end-to-end against a real captured Bash command. **Solved** in
  `ingest-api/sse_reconstruct.py`, on the ingest side rather than in the
  orchestrator, so what lands in `session_messages` is already reconstructed.

**Orchestrator (item #7 — done, merged, deployed).** Built as
`attribution/orchestrator/`, design at
`docs/superpowers/specs/2026-07-20-orchestrator-design.md`, implementation plan
at `docs/superpowers/plans/2026-07-20-orchestrator.md`. Note the plan's task
checkboxes are all still unticked despite every task being implemented and
committed — trust the code and `git log`, not the checkboxes.

The design landed differently from the direction sketched in the earlier version
of this doc, in two ways worth knowing:

- **Not a transport-agnostic `Orchestrator.ingest(raw_record)` entry point.**
  The orchestrator has no ingest path of its own. `ingest-api/store.py` already
  owns the raw insert, and it simply enqueues a `raw_id` onto an in-process
  bounded queue (`queue_state.ORCHESTRATOR_QUEUE`, `maxsize=50`) once that
  turn's `dedup_complete` is actually committed. A fixed pool of 3 long-lived
  threads (`pool.start_worker_pool()`) drains it. Enqueue-after-commit is
  load-bearing, not incidental: enqueueing earlier lets a redelivered turn
  double-append `sessions.task_ids`, which has no idempotency guard of its own.
- **No multi-vote `{"source": ...}` jsonb shape.** Findings go to a new
  normalized `worker_findings` table (one row per worker invocation, with
  `scope`/`worker_name`/`target`/`result`), which is the durable output. The
  writes into `turn_classification.classification` and `sessions.task_ids` are
  an explicit, naive, unconsolidated **stopgap** — jsonb-merged by worker name
  so two workers sharing a target column can't clobber each other, but not
  deduplicated and not reconciled. Consolidation remains unbuilt (below).

| Module | Role |
|---|---|
| `queue_state.py` | Leaf module holding only the queue + pool size — exists solely so `store.py` can enqueue without a circular import against `pool.py`, which imports `store`. |
| `context.py` | `fetch_turn_context(cur, raw_id)` → `(session_id, pieces, tool_calls)`, reading `session_messages` by `first_seen_raw_id` so only *this* turn's new content is analyzed — this is what solves the history-replay problem flagged earlier. |
| `findings.py` | The `worker_findings` write plus both passthrough writes. `write_turn_finding` returns whether it actually inserted; `process_turn` uses that to gate the passthrough, which is what makes reprocessing idempotent. |
| `registry.py` | Four adapters behind a uniform `.name`/`.target`/`.run(pieces, tool_calls, session_id)`, plus the `ACTIVE_WORKERS` list. Adding item #5 later means appending one adapter. |
| `pool.py` | `process_turn` + the worker pool. Each worker is wrapped in its own try/except with a `conn.rollback()` before logging, so one worker's failure can't poison the thread's connection for every later turn. |
| `claude_cli_client.py` | Shim satisfying the exact `client.messages.parse(...) -> .parsed_output` interface both LLM workers already call, by shelling out to `claude -p --output-format json`. Lets #3 and #4 run on subscription auth with **zero changes to either worker**. |
| `jira_client.py` | Lazy `JIRA` construction (must not run at import time) + a 1-hour TTL candidate cache. |

Schema added: `attribution/sql/005_worker_findings.sql` — the `worker_findings`
table with two partial unique indexes (turn-scoped rows never replaced,
session-scoped rows replaced on rerun), plus a `unique(raw_id)` index on
`turn_classification`. No session-scoped worker exists yet; the machinery is
there so adding one later needs no migration.

Still open and deliberately deferred, unchanged from before: combining #3 vs #6
when they disagree; rolling-summary context for #3's turn-scope calls (it runs
with `context=""` today, a known accuracy limitation);
`sessions.classification`'s session-level recompute trigger (no session-end rule
exists yet, so the column is left untouched entirely).

## Live deployment

Postgres + `ingest-api` run on a Hetzner CX23 VM (`128.140.57.172`, Ubuntu
24.04), deployed from `/opt/finops-mitm-lab` — an `scp`'d copy of the tree, not
a git checkout. Verified 2026-07-28: the deployed orchestrator, `store.py` and
`server.py` are byte-identical to `main` apart from CRLF line endings, and the
compose file is functionally identical. Capture runs on a separate machine and
ships to this VM's `/ingest`, satisfying the design's recursion-safety
precondition (no `mitmdump` on this host — re-check after any redeploy that
changes colocation).

The worker pool is gated behind `ORCHESTRATOR_ENABLED=1`, which is set. Numbers
as of 2026-07-28, since the orchestrator went live on 2026-07-20:

- 27.6k `raw_data` rows; 198 `worker_findings` rows across 68 distinct turns.
- **`ticket_correlator_llm` has never produced a single finding — 65/65
  failures.** The deployed `.env` has no `JIRA_URL`/`JIRA_USER`/`JIRA_API_TOKEN`
  at all, so it now fails fast with `KeyError: 'JIRA_URL'`. Earlier failures
  looked different (`HTTPConnectionPool(host='localhost', port=2990)`) because
  an empty-string env var made the `jira` SDK silently fall back to its own
  default and retry for minutes, stalling every later worker in the same turn —
  that's what commit `332b58a`'s `env_file` change fixed. The fix worked; the
  credentials were simply never added. **One of four workers has never run.**
- **75% of turns get no analysis at all.** Of 283 `/v1/messages` turns with a
  `session_id` since the orchestrator went live, 213 have no `session_messages`
  rows and were skipped via the inline-fallback path. The design lists this as
  a deferred edge case; in production it is the *majority* path, driven by
  history divergence. This is the largest gap between design intent and real
  behavior.
- `parse_issue` is logged at ERROR for ordinary Claude Desktop telemetry
  (`/api/organizations/.../usage`, `/api/event_logging/v2/batch`, plugin lists),
  which never had `model`/`usage` fields to begin with — 16.8k ERROR rows, ~61%
  of the `logs` table, growing unbounded, burying the 65 genuine worker
  failures.
- The `ClaudeCliClient` shim — the riskiest piece, since prompt-engineered JSON
  is meaningfully less reliable than the SDK's native structured output — is
  working in production, producing well-formed 7-bucket classifications.

Worth noting: `CLAUDE_CODE_OAUTH_TOKEN` and `INGEST_TOKEN` sit in cleartext in
the container environment, readable via `docker inspect`. Fine for a
single-user POC; revisit before anyone else gets shell access on that VM.

## What's not started

- **Item #5** (code→task correlation) — explicitly deferred by request. The
  `ACTIVE_WORKERS` registry has room for its adapter; nothing fills it.
- The cross-mechanism **combiner/confidence-scoring step** (plan.md's
  cross-cutting note) — still unbuilt, and now the main thing standing between
  `worker_findings` and a usable answer. The orchestrator deliberately stops at
  "raw per-worker findings are durably recorded"; the passthrough writes into
  `sessions.task_ids` / `turn_classification` are an acknowledged stopgap, not
  an answer. This is the piece the user is designing separately.
- **Session-level classification** — no session-scoped worker exists, so
  `sessions.classification` is never written. The `scope='session'` schema
  support exists specifically so this can be added without a migration. Open
  question unchanged: full session re-run vs. a cheap rollup over accumulated
  turn-level findings.
- A **ground-truth eval table** (branch+commit+ticket-agree cases) to grade
  the cheaper signals against — not built. Note this is now the blocker for
  answering "is the LLM classifier beating the free tool-use fingerprint?",
  which is exactly the comparison plan.md item #6 was designed to enable, and
  both workers are now producing directly comparable rows for 65 turns.
- **Item #8** (full live service) is **done** — it is no longer a future item.
  Capture ships from a separate machine to the remote `/ingest`, and the
  orchestrator runs live against each landed turn rather than a batch loop over
  JSONL. The batch loader (`attribution/loader/`) still exists and still works,
  but is no longer the primary path.

## Known problems worth fixing first

Ranked, from the live-deployment findings above:

1. **Add the Jira env vars** (`JIRA_URL`/`JIRA_USER`/`JIRA_API_TOKEN`) to the
   VM's `.env` — a two-minute change that takes a worker from 0% to running.
   `JIRA_STATUSES` is optional (defaults to `"In Progress"`).
2. **Close the inline-fallback recall gap** — 75% of turns currently produce
   nothing. Either reduce history divergence, or teach `fetch_turn_context` to
   read the inline `raw_data.data` shape. This one has real design work behind
   it, not just config.
3. **Downgrade `parse_issue` for non-message paths** — it should not be ERROR
   for telemetry that was never expected to carry `model`/`usage` fields.
4. **Widen `fetch_turn_context` extraction beyond `type == "text"`** — the
   design's deferred item #8. `thinking` blocks and `tool_result.content` are
   dropped, so a ticket ID appearing only in command output or a fetched Jira
   page is invisible to both ticket workers — a real recall gap for the
   cheapest, most reliable signal available.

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
- **`attribution/` and `ingest-api/` are sibling directories with no shared
  packaging config.** `attribution/workers/` and `attribution/orchestrator/`
  are only simultaneously importable when both directories are on `sys.path`,
  which is handled by two deliberate, minimal `sys.path` shims. This was a
  conscious choice over introducing a `pyproject.toml`/`setup.py`. Note
  `tool_use_fingerprint.py` imports `from workers.activity_classifier import
  ActivityBucket`, so the workers package must stay importable as top-level
  `workers` — it can't be flattened into the orchestrator package.
- **The ingest-api Docker build context is `llm-traffic-lab/`, not
  `ingest-api/`** — it has to reach `attribution/` as a sibling. That makes
  `llm-traffic-lab/.dockerignore` load-bearing: without it every build ships
  both `.venv`s, `data/`, and both install bundles to the daemon.
- **Deployment is an `scp`'d copy at `/opt/finops-mitm-lab` on the VM, not a
  git checkout.** There is no `git pull` to redeploy and nothing on the VM
  records which commit is running — verify by diffing against `main` (ignore
  CRLF; the copy came from Windows). Secrets live in `/opt/finops-mitm-lab/.env`,
  which is *not* in the repo, so a fresh copy of the tree will silently ship
  without the Jira vars, `ORCHESTRATOR_ENABLED`, or the ingest token.

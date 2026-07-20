# Attribution Orchestrator — Design

## Goal

Build the Orchestrator (item #7 of `plan.md`): the component that ties the
existing attribution workers (items #2, #3, #4, #6) together — fetching each
newly-landed conversation turn from Postgres, shaping it into whatever each
worker's `pieces`/`tool_calls` contract needs, calling every applicable
worker, and recording each worker's raw findings. Workers themselves stay
exactly as they are today: lean, stateless, DB-free, dependency-injected.
Item #5 (code→task correlation) has no worker yet; the orchestrator reserves
an extension point for it but does not build it.

**Explicitly out of scope for this build:** consolidating multiple workers'
findings into a single authoritative answer per session/turn. That
consolidation algorithm is being designed separately, by the user, as a
follow-on piece that will read from this design's `worker_findings` table.
This build's job ends at "raw per-worker findings are durably recorded,"
plus one naive stopgap write described below.

**Revision note (2026-07-20):** this version incorporates a review round
that caught two blockers and four correctness bugs against the actual
codebase and deployment model — see "Deployment & Recursion Safety",
"Trigger & Execution Model", "Piece/Tool-Call Extraction", and the
`worker_findings` write-path section, all revised below.

## Current Workers (unchanged by this design)

| Worker | Shape | Signature | Client needed |
|---|---|---|---|
| `find_ticket_ids` (`workers/ticket_id.py`) | pure function | `(pieces: list[(raw_id, text)], patterns) -> list[{ticket_id, count, first_raw_id}]` | none |
| `ActivityClassifier` (`workers/activity_classifier.py`) | class | `.classify(context: str, pieces: list[(raw_id, text)]) -> list[dict]` (7 fixed buckets, independent confidence scores) | Anthropic-shaped client (see below) |
| `JiraFetcher` (`workers/jira_fetcher.py`) | class | `.fetch_candidates(jira_user, statuses) -> list[{ticket_id, title, description}]` | Jira SDK client |
| `TicketCorrelator` (`workers/ticket_correlator.py`) | class | `.correlate(pieces: list[(raw_id, text)], candidates: list[dict]) -> list[dict]` | Anthropic-shaped client |
| `fingerprint_tool_use` (`workers/tool_use_fingerprint.py`) | pure function | `(tool_calls: list[{name, input}]) -> list[dict]` (7 buckets, proportional confidence) | none |

Both `ActivityClassifier.classify` and `TicketCorrelator.correlate` call
`self.client.messages.parse(model=..., max_tokens=4096, thinking={"type":
"adaptive"}, messages=[{"role": "user", "content": prompt}],
output_format=<PydanticModel>)` and read `response.parsed_output` (raising
`ValueError` if it's `None`). This exact call shape is the seam the
`ClaudeCliClient` shim (below) has to fill. Both workers build a single
`messages=[{"role": "user", "content": prompt}]` list — the shim asserts
this (`len(messages) == 1`) so a future change to multi-message prompts
fails loudly instead of silently truncating.

## Deployment & Recursion Safety

**Where this runs:** the orchestrator lives inside `ingest-api`'s existing
process (see Trigger & Execution Model below), on the remote server that
also hosts Postgres. This requires capture and ingest-api to run on
**separate machines** — capture (mitm-local-capture's OS-level `claude.exe`
interception, or any other capture mode) on one machine, shipping already-
captured records over the network to this server's `/ingest` endpoint,
while the orchestrator's own `claude` CLI calls happen on the other,
uncaptured machine.

**This is a deployment precondition, not yet a fact about the current
system — stating it as an already-true invariant in an earlier draft was
wrong.** Today, `mitmproxy/ingest_client.py` defaults `INGEST_URL` to
`https://localhost:8090/ingest`, and `docker-compose.ingest-api.yml` binds
`${INGEST_BIND:-127.0.0.1}` with its own comment noting this is "for
today's local validation, where this machine stands in for a future real
VM." That is exactly the co-located configuration that would close the
recursion loop. `install.ps1` already parameterizes the capture target host,
so separating them is achievable — but it is a **prerequisite this build
depends on and must be completed before the worker pool is enabled**, not a
property the system already has. Concretely, before turning on
`ORCHESTRATOR_POOL_SIZE` workers on a given host:

1. Confirm capture (`mitmdump`/`mitm-local-capture`) is configured to ship
   to a *different* host's `/ingest` endpoint, not `localhost`.
2. On the host that will run the orchestrator, verify no `mitmdump --mode
   local:...` (or equivalent) process is running — e.g. `Get-Process
   mitmdump` / `ps aux | grep mitmdump` coming back empty.
3. Re-verify after any redeploy that changes what's colocated on that host.

Violating this precondition doesn't fail loudly: it produces exponential
traffic amplification (the CLI's own calls get captured, re-ingested, and
re-orchestrated, each turn spawning more), not an error message — which is
exactly why it's written here as an explicit, checkable precondition rather
than an assumed property.

(An earlier draft of this design proposed stripping `HTTPS_PROXY`/
`NODE_EXTRA_CA_CERTS` from the CLI subprocess's environment as the guard
against this. That was wrong — `llm-traffic-lab/mitmproxy/addon.py`'s local
capture mode is OS-level, process-name-based interception, not proxy-based;
env vars have no effect on it. The real guard is the deployment invariant
above.)

Stripping `ANTHROPIC_API_KEY`/`ANTHROPIC_BASE_URL`/`ANTHROPIC_AUTH_TOKEN`
from the CLI subprocess's environment is still done, but purely as a
**billing control** (keeps the CLI on subscription OAuth instead of
accidentally falling back to per-token API billing if those vars happen to
be set on the host) — not a recursion control.

**CLI provisioning on the remote host** is a deployment prerequisite this
build depends on but does not automate: the `claude` CLI needs its own
login/subscription session set up on that server, independent of any local
machine's login. This is a manual one-time step (`claude` interactive login,
run once against the deployed container/host), not something
`ClaudeCliClient`'s code performs.

## Trigger & Execution Model

**Trigger:** `ingest-api/store.py`'s `ingest()` already computes
`already_complete` and, inside `if not already_complete:`, already branches
on `meta["session_id"] and is_message_call(meta["path"], meta["status"])`
(this is the exact condition that decides whether real dedup/session_messages
processing happens for this turn). The orchestrator hooks into that same,
already-correct condition — reusing it rather than introducing a new one:

```python
if not already_complete:
    ...
    if meta["session_id"] and is_message_call(meta["path"], meta["status"]):
        dedup_result = dedup.run_dedup_for_turn(...)   # its own transaction, commits internally
        ...
    else:
        ...
    with conn.cursor() as cur:
        if needs_inline_fallback:
            insert_inline_fallback(...)
        if is_message_call(meta["path"], meta["status"]):
            bump_turn_count(cur, meta["session_id"])
        finalize_dedup(...)   # writes dedup_complete=true
    conn.commit()

    # Enqueue AFTER this commit, not inside the branch above. Placing it
    # any earlier (e.g. right after run_dedup_for_turn) was an error caught
    # in review: if finalize_dedup or this commit then failed, ingest()
    # rolls back and re-raises with dedup_complete still false, but the
    # turn would already be queued and process_turn would already have run
    # on its own connection. Redelivery would then find already_complete
    # still False, re-enter this whole block, and enqueue again --
    # worker_findings and the turn_classification merge are idempotent, but
    # the sessions.task_ids append below is not, so that turn's ticket IDs
    # would land twice. Enqueueing only after dedup_complete is actually
    # committed makes any future redelivery short-circuit at the top of
    # ingest() (already_complete=True) before it ever reaches this point --
    # i.e. effectively exactly-once.
    if meta["session_id"] and is_message_call(meta["path"], meta["status"]):
        try:
            ORCHESTRATOR_QUEUE.put_nowait(raw_id)
        except queue.Full:
            log_event("WARNING", "ingest_api", "orchestrator_queue_full",
                       f"dropped orchestration for raw_id={raw_id}",
                       session_id=meta["session_id"], raw_id=raw_id)
```

This replaces an earlier, wrong design (`if inserted and is_message_call(...)`).
`store.py` has a standing comment explaining exactly why `bump_turn_count` is
deliberately **not** gated on `inserted`: a turn that crashes between commits
gets `inserted=False` on redelivery, and that redelivery is the attempt that
actually completes it. Gating orchestration on `inserted` would silently skip
orchestrating every crash-recovered turn — the same bug this codebase already
fixed once, reintroduced. Gating on `not already_complete` (already the
enclosing block) plus the existing `session_id`/`is_message_call` check
avoids both that bug and a crash on a session-less turn (`worker_findings.session_id`
is `not null` with an FK — `process_turn` would fail without this guard).

Reading `session_messages` from a separate connection/thread mid-turn is
safe: `run_dedup_for_turn` (`dedup.py:174`) wraps its work in one outer
`with conn.transaction():` that commits atomically on exit, so a worker-pool
thread can never observe a half-written turn.

**Bounded queue + fixed worker pool, not thread-per-turn.** The earlier
design spawned a new `threading.Thread` per turn. Combined with
`store.get_connection()`'s `threading.local()`-backed connection caching,
that leaks one never-closed Postgres connection per turn — `max_connections`
exhausts long before any other limit does, and an active session producing a
turn every few seconds vastly outpaces a `Semaphore(3)`-gated,
120-second-timeout CLI call. Fixed instead:

```python
ORCHESTRATOR_QUEUE: queue.Queue = queue.Queue(maxsize=50)
ORCHESTRATOR_POOL_SIZE = 3  # also the effective cap on concurrent claude CLI subprocesses

def _worker_loop():
    while True:
        raw_id = ORCHESTRATOR_QUEUE.get()
        try:
            process_turn(raw_id)
        except Exception as exc:
            log_event("ERROR", "ingest_api", "orchestrator_turn_failed", str(exc), raw_id=raw_id)

for _ in range(ORCHESTRATOR_POOL_SIZE):
    threading.Thread(target=_worker_loop, daemon=True).start()
```

**Module boundary, to avoid a circular import.** `store.ingest()` needs to
reach `ORCHESTRATOR_QUEUE` (to enqueue), but `process_turn`/`_worker_loop`
need `store.log_event` and `store.get_connection` — a naive "`store`
imports `orchestrator`, `orchestrator` imports `store`" pairing is a real
cycle, and whether it actually fails at import time depends on import
order and whether `from store import X` or `import store` is used where —
fragile enough that this design picks a shape rather than leaving it to
whoever implements it:

- `attribution/orchestrator/queue_state.py` — a tiny leaf module holding
  only `ORCHESTRATOR_QUEUE` and `ORCHESTRATOR_POOL_SIZE` (the code above,
  minus the thread-starting loop). No dependency on `store` or on the rest
  of `orchestrator` at all.
- `store.py` imports only this leaf module (`from orchestrator.queue_state
  import ORCHESTRATOR_QUEUE`) for its one `put_nowait` call — never
  imports the rest of `orchestrator`.
- `attribution/orchestrator/pool.py` holds `_worker_loop` and the
  thread-starting loop; it imports both `queue_state` (for the queue) and
  `store` (for `log_event`/`get_connection`) — a one-directional
  dependency, not a cycle, since `store.py` never imports `pool.py`.
- `ingest-api/server.py` (the process entrypoint, not `store.py`) is what
  actually starts the pool — one added line calling
  `orchestrator.pool.start_worker_pool()` once, before `httpd.serve_forever()`.

This keeps the dependency graph acyclic: `server.py → store.py` (existing),
`server.py → orchestrator.pool → store.py` (new), and both `store.py` and
`orchestrator.pool` depend on the leaf `queue_state` module — nothing
depends back on either of the two things that changed.

`ORCHESTRATOR_POOL_SIZE` long-lived worker threads are created once, at
process startup — not per turn. Each thread opens its Postgres connection
once (via the existing `threading.local` pattern) and reuses it for every
turn it ever processes, bounding total connections to `ORCHESTRATOR_POOL_SIZE`
regardless of traffic volume. The queue is bounded (`maxsize=50`); an
overflow is dropped with an explicit log line rather than growing without
bound — visible failure instead of a silent, ever-growing backlog. This also
means a single shared `Semaphore` around just the CLI subprocess call is no
longer needed — the fixed pool size already caps total concurrent
`ClaudeCliClient` calls (each turn does at most 2, sequentially, within its
own worker thread).

**No durability layer beyond the in-process queue.** If `ingest-api` crashes
or restarts, anything still in `ORCHESTRATOR_QUEUE` (in-memory) is lost, and
whatever's mid-`process_turn` on a worker thread is lost. Accepted for this
POC — same stance as the earlier draft, just re-affirmed given the queue is
now the more visible place this could happen.

**Per-turn scope, not session replay.** Each queued item is a single
newly-landed turn (`raw_id`), processed once. Nothing polls or re-scans
session history — `session_messages.first_seen_raw_id` already marks exactly
which rows a given turn introduced.

## Piece/Tool-Call Extraction

```python
def fetch_turn_context(raw_id: int) -> tuple[str, list, list]:
    session_id, pieces, tool_calls = _load_from_session_messages(raw_id)
    return session_id, pieces, tool_calls
```

Selects `session_messages` where `first_seen_raw_id = raw_id`, ordered by
`position`. Text pieces are concatenated per-turn (matching `find_ticket_ids`'s
existing "one piece per turn per stream, not per content-block" convention:
`(raw_id, concatenated_text)`). `tool_use` content blocks in the same rows
are extracted separately as `{name, input}` dicts for `fingerprint_tool_use`.

**Turns that hit the inline-fallback path never appear in `session_messages`.**
`store.ingest()` writes to `raw_data.data` instead of `session_messages`
whenever `needs_inline_fallback` is true (history divergence, or the
no-session-id/non-message-call branch) — so for those turns,
`fetch_turn_context` returns empty `pieces` and `tool_calls` by construction,
not by bug. **This build detects that and skips, rather than running workers
against nothing:**

```python
def process_turn(raw_id: int) -> None:
    session_id, pieces, tool_calls = fetch_turn_context(raw_id)
    if not pieces and not tool_calls:
        log_event("INFO", "ingest_api", "orchestrator_skipped_inline_fallback",
                   f"raw_id={raw_id} has no session_messages rows (inline fallback) — skipped",
                   session_id=session_id, raw_id=raw_id)
        return
    for worker in ACTIVE_WORKERS:
        ...
```

Without this check, `fingerprint_tool_use([])` returns `unclassified: 1.0`
and `find_ticket_ids([], ...)` returns `[]` — confident-looking findings
indistinguishable from "genuinely analyzed, found nothing." The skip is
logged explicitly instead. **Reading `raw_data.data`'s inline-fallback shape
so these turns get analyzed too is deferred** — noted in Deferred Items.

## Worker Registry

`ACTIVE_WORKERS` is a plain list of adapter objects, each wrapping one
worker behind a uniform interface: `.name`, `.target` (`"task_ids"` or
`"classification"`), and `.run(pieces, tool_calls, session_id) -> list[dict]`.
Adding item #5 later means writing its adapter and appending it to this
list — no change to `process_turn`'s loop itself.

`ACTIVE_WORKERS` for this build:
- `TicketIdRegexWorker` → wraps `find_ticket_ids`, target `task_ids`.
  `patterns` are static POC config (env var), matching the existing
  `find_ticket_ids` worker's own convention.
- `TicketCorrelatorWorker` → wraps `JiraFetcher` (cached candidates) +
  `TicketCorrelator`, target `task_ids`
- `ActivityClassifierWorker` → wraps `ActivityClassifier` (turn-level mode,
  `context=""` — see Deferred Items), target `classification`
- `ToolUseFingerprintWorker` → wraps `fingerprint_tool_use`, target
  `classification`

**Worker failure isolation:** each worker call is wrapped individually in
`process_turn`. A `TicketCorrelator` timeout or malformed Jira response
doesn't prevent `find_ticket_ids` or `fingerprint_tool_use` from still
writing their rows for that turn. Failures are logged to the existing `logs`
table (reused as-is — no new table needed for this).

## Schema: `worker_findings`

One normalized row per worker invocation. Chosen over a table-per-worker
design: a new worker is just a new `worker_name` value (zero migrations),
and every current worker's output is already the same shape
(`list[{label, confidence/count}]`) — a per-worker table would only pay for
itself if a worker's output needed genuinely distinct typed columns, which
none do today or are expected to soon. This also avoids repeating the
"reshape a jsonb blob every time a new signal arrives" pattern the
raw_data-dedup project just spent 11 tasks eliminating.

```sql
create table worker_findings (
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
create unique index worker_findings_turn_uidx
  on worker_findings (raw_id, worker_name) where scope = 'turn';

-- session-scoped: exactly one CURRENT row per (session_id, worker_name); replaced on rerun
create unique index worker_findings_session_uidx
  on worker_findings (session_id, worker_name) where scope = 'session';

create index worker_findings_session_worker_idx
  on worker_findings (session_id, worker_name);
```

**Turn-scoped rows are append-only** (each turn is final once processed —
nothing to replace): `insert into worker_findings (...) values (...) on
conflict (raw_id, worker_name) where scope = 'turn' do nothing` — the `on
conflict do nothing` is defense-in-depth alongside the queue's own
at-most-once-per-`raw_id` enqueue behavior.

**Session-scoped rows are replaced, not appended**, per explicit
requirement: a session-level worker rerunning produces one current row per
`(session_id, worker_name)`, not a growing log: `insert into
worker_findings (...) values (...) on conflict (session_id, worker_name)
where scope = 'session' do update set result = excluded.result, updated_at
= now()`. No session-scoped worker exists yet in this build (see Deferred
Items) — the schema supports it without a future migration.

**Fetch per worker per session** (the review/consolidation query this table
exists for):
```sql
select * from worker_findings
where session_id = 'DEMO-SESSION-2TURNS' and worker_name = 'activity_classifier_llm'
order by raw_id;
```

### Example rows

```jsonc
// find_ticket_ids
{
  "id": 9001, "raw_id": 5523, "session_id": "DEMO-SESSION-2TURNS",
  "scope": "turn", "worker_name": "ticket_id_regex", "target": "task_ids",
  "result": [{"ticket_id": "PROJ-482", "count": 1, "first_raw_id": 5523}],
  "created_at": "2026-07-20T06:22:51Z"
}

// TicketCorrelator (scored against the cached Jira candidate list)
{
  "id": 9002, "raw_id": 5523, "session_id": "DEMO-SESSION-2TURNS",
  "scope": "turn", "worker_name": "ticket_correlator_llm", "target": "task_ids",
  "result": [
    {"ticket_id": "PROJ-482", "confidence": 0.91},
    {"ticket_id": "PROJ-501", "confidence": 0.06},
    {"ticket_id": "PROJ-399", "confidence": 0.02}
  ],
  "created_at": "2026-07-20T06:22:52Z"
}

// ActivityClassifier (turn-level mode, context="" for now)
{
  "id": 9003, "raw_id": 5523, "session_id": "DEMO-SESSION-2TURNS",
  "scope": "turn", "worker_name": "activity_classifier_llm", "target": "classification",
  "result": [
    {"bucket": "development", "confidence": 0.82},
    {"bucket": "debugging", "confidence": 0.35},
    {"bucket": "research", "confidence": 0.10},
    {"bucket": "planning_design", "confidence": 0.08},
    {"bucket": "operations", "confidence": 0.02},
    {"bucket": "administration", "confidence": 0.01},
    {"bucket": "unclassified", "confidence": 0.01}
  ],
  "created_at": "2026-07-20T06:22:53Z"
}

// fingerprint_tool_use
{
  "id": 9004, "raw_id": 5597, "session_id": "DEMO-SESSION-TOOLUSE",
  "scope": "turn", "worker_name": "tool_use_fingerprint", "target": "classification",
  "result": [
    {"bucket": "research", "confidence": 1.0},
    {"bucket": "development", "confidence": 0.0},
    {"bucket": "debugging", "confidence": 0.0},
    {"bucket": "planning_design", "confidence": 0.0},
    {"bucket": "operations", "confidence": 0.0},
    {"bucket": "administration", "confidence": 0.0},
    {"bucket": "unclassified", "confidence": 0.0}
  ],
  "created_at": "2026-07-20T06:14:03Z"
}
```

`JiraFetcher` gets no row here — it produces a candidate list, not a scored
finding. Its output only lives in the in-memory TTL cache described below.

## Schema Change to an Existing Table

`turn_classification` gains a uniqueness constraint it doesn't have today:
```sql
-- dedupe any pre-existing duplicate raw_id rows FIRST, or this fails on a non-empty table
create unique index turn_classification_raw_id_uidx on turn_classification (raw_id);
```
Now that this table is written per-turn with no other built-in guard, this
is what prevents an accidental double-write from silently duplicating rows.
**This must run against the current table content first** — if duplicate
`raw_id` rows already exist, the `create unique index` statement fails; the
migration needs a dedupe step (e.g. keep the earliest `id` per `raw_id`,
delete the rest) before adding the constraint.

**Same category of migration caveat applies to `sessions.task_ids`:**
`attribution/sql/001_schema.sql` documents it as `-- LIST of task ids
(filled later)`, i.e. a jsonb *array*. The `jsonb_set` statement in the
passthrough write below assumes it's an *object* keyed by worker name
(`{"ticket_id_regex": [...], ...}`) — `jsonb_set` with a text path key
raises on a jsonb array. This is fine only because the column is empty
(`null`) everywhere today, so the first write per session establishes the
object shape cleanly; if any session already has a populated array-shaped
`task_ids` before this ships, that row needs migrating (or clearing) first,
same as `turn_classification`'s dedupe step above.

## Naive Passthrough Write (explicit stopgap, not consolidation)

In addition to `worker_findings`, each worker's result is also dropped,
unconsolidated, into the existing columns it targets — so they aren't
sitting empty while the real consolidation algorithm is designed. **Both
writes below must merge, not overwrite, since two workers share each
target column:**

**`turn_classification.classification`** — two workers
(`activity_classifier_llm`, `tool_use_fingerprint`) target this column for
the same row. A plain `on conflict (raw_id) do update set classification =
excluded.classification` would let whichever worker writes second silently
clobber the first (an error in the original draft, caught in review). Fixed
with a jsonb merge — safe regardless of which worker runs first, since
`||` is additive across distinct keys:
```sql
insert into turn_classification (raw_id, session_id, classification)
values (%(raw_id)s, %(session_id)s, jsonb_build_object(%(worker_name)s::text, %(result)s::jsonb))
on conflict (raw_id) do update
set classification = coalesce(turn_classification.classification, '{}'::jsonb) || excluded.classification;
```
(The `::text` cast on the key is required against psycopg3: `jsonb_build_object`
is declared `variadic "any"`, and the extended query protocol cannot infer
a bare parameter's type for it — confirmed empirically as `IndeterminateDatatype`
against the real DB. Caught during implementation, not during design review.)

**`sessions.task_ids`** — cumulative across the whole session, written by
two workers (`ticket_id_regex`, `ticket_correlator_llm`), and read by
potentially-concurrent turns of the *same* session (`ThreadingHTTPServer` +
multi-second LLM latency makes this a real, not theoretical, race — an
app-level read-modify-write here would silently drop one turn's append).
Fixed by doing the read-modify-write **inside a single atomic statement**,
computed server-side, instead of two round trips:
```sql
update sessions
set task_ids = jsonb_set(
  coalesce(task_ids, '{}'::jsonb),
  array[%(worker_name)s],
  coalesce(task_ids -> %(worker_name)s, '[]'::jsonb) || %(new_entries)s::jsonb,
  true
)
where session_id = %(session_id)s;
```
Appended as-is, **not deduplicated** — deduplication/reconciliation is
explicitly part of the consolidation algorithm being designed separately,
not this stopgap.

**`sessions.classification`** stays **untouched** in this build (see
Deferred Items — session-level classification isn't computed yet, so
there's nothing to pass through here).

This passthrough is expected to be replaced once the consolidation
algorithm exists; it is not meant to be a good final answer.

## LLM Client: `ClaudeCliClient` Shim

Both `ActivityClassifier` and `TicketCorrelator` are dependency-injected
with `client: Any` and only ever call `client.messages.parse(...)` /
read `.parsed_output` — so a shim satisfying that exact interface lets both
workers run against the user's Claude Code subscription (via the `claude`
CLI) with **zero changes to either worker**.

```python
class ClaudeCliClient:
    @property
    def messages(self):
        return self

    def parse(self, model, max_tokens, thinking, messages, output_format):
        assert len(messages) == 1, "ClaudeCliClient assumes a single-message prompt"
        prompt = messages[0]["content"]
        schema = output_format.model_json_schema()
        full_prompt = (
            f"{prompt}\n\nRespond with ONLY a single JSON object matching "
            f"this schema, no other text:\n{json.dumps(schema)}"
        )
        completed = subprocess.run(
            ["claude", "-p", full_prompt, "--output-format", "json", "--model", model],
            env=_cli_subprocess_env(),
            capture_output=True, text=True, timeout=120,
        )
        parsed_output = _extract_and_validate(completed.stdout, output_format)
        return SimpleNamespace(parsed_output=parsed_output)
```

No semaphore here — an earlier draft bound one to `ORCHESTRATOR_POOL_SIZE`
at construction time, but that's a constant imported across module
boundaries purely to stay in sync with a cap that already exists elsewhere.
Since the fixed worker pool (Trigger & Execution Model) is the real
concurrency ceiling — each pool thread calls this at most twice,
sequentially, per turn — a second cap here has nothing left to bound.

(`json.dumps(schema)` — the earlier draft f-string-interpolated the schema
dict directly, which renders as a Python repr (`{'type': ..., True}`), not
valid JSON. Caught in review, fixed here.)

`_cli_subprocess_env()` returns the parent process's environment **minus**
`ANTHROPIC_API_KEY`, `ANTHROPIC_BASE_URL`, `ANTHROPIC_AUTH_TOKEN` — a
billing control (see Deployment & Recursion Safety above), not a recursion
guard.

`_extract_and_validate(stdout, output_format)`: parses the CLI's JSON
envelope, takes its `result` field, strips markdown code fences if present,
then `output_format.model_validate_json(...)`. Any failure (bad JSON,
schema mismatch, non-zero exit, timeout) returns `None` — the workers
already treat a `None` `parsed_output` as a refusal/parse-failure and raise
`ValueError`, so no new error-handling path is needed in this build.

**Known, accepted fidelity gaps** (not solved by this design):
- `thinking={"type": "adaptive"}` has no CLI flag equivalent — silently
  unused.
- Prompt-engineered JSON is meaningfully less reliable than the SDK's
  native structured-output tool-call mechanism; defensive parsing
  mitigates but doesn't eliminate this.
- Each call spawns a full CLI process — much slower than a direct SDK HTTP
  call.
- `TicketCorrelator` hardcodes `model="claude-opus-4-8"`; the shim just
  forwards whatever model the worker requests to `claude --model`, with no
  override path. Not a bug, just noting the shim inherits the worker's
  model choice as-is.

## Container Changes

**The build context has to move up first, or this doesn't build at all.**
`docker-compose.ingest-api.yml` currently has `build: ./ingest-api`, so the
build context is that directory alone — the orchestrator's whole purpose is
to import `attribution/workers/*` (and live itself in `attribution/orchestrator/`
per this design), both of which sit **outside** that context. `COPY
../attribution/workers ...` is not legal Docker (a build can never reach
above its own context), and there's no volume mount standing in for it
either. Compounding this: `tool_use_fingerprint.py` does `from
workers.activity_classifier import ActivityBucket` — the workers package
must be importable specifically as top-level `workers`, so it can't be
flattened into the orchestrator package as a workaround.

The fix is to widen the build context to `llm-traffic-lab/` itself (the
directory that already contains both `ingest-api/` and `attribution/` as
siblings) — `docker-compose.ingest-api.yml` already lives there, so
`context: .` relative to the compose file is exactly this directory:

```yaml
services:
  ingest-api:
    build:
      context: .
      dockerfile: ingest-api/Dockerfile
```

**Widening the context makes `llm-traffic-lab/.dockerignore` load-bearing —
it doesn't exist today, anywhere in the tree, and now needs to.** Without
it, every build ships the whole directory to the Docker daemon:
`attribution/.venv` (56M), `ingest-api/.venv` (56M, previously invisible
to the build since the context was scoped to `./ingest-api` and Docker
doesn't read `.venv` specially — it's just another directory in the
context), `data/` (8.7M), plus both install bundles
(`mitm-lab-admin-install/`, `mitm-local-capture-install/`). This isn't only
a build-speed concern: `COPY attribution/workers/ workers/` would also drag
`workers/tests/`, `__pycache__/`, and `workers/requirements.txt` (confirmed
to be just `pydantic>=2.0`, already covered by `ingest-api/requirements.txt`
— dead weight, not a missing dependency) into the runtime image as-is,
since `.dockerignore` patterns apply context-wide, not per-`COPY`.

`llm-traffic-lab/.dockerignore`:
```
**/.venv
**/__pycache__
**/.pytest_cache
**/tests
**/logs
data/
mitm-lab-admin-install/
mitm-local-capture-install/
```
Written here as the concrete list this design's context-widening requires;
verify at implementation time whether anything else large and irrelevant to
the ingest-api image has been added to the tree since.

`ingest-api/Dockerfile` then needs Node.js + the `claude` CLI installed, a
persisted credential volume for its login session, and `COPY` paths updated
for the wider context (plus the `attribution/workers` → top-level `workers`
package requirement above):

```dockerfile
FROM python:3.12-slim

RUN apt-get update && apt-get install -y --no-install-recommends curl gnupg \
    && curl -fsSL https://deb.nodesource.com/setup_20.x | bash - \
    && apt-get install -y --no-install-recommends nodejs \
    && npm install -g @anthropic-ai/claude-code \
    && apt-get purge -y curl gnupg && apt-get autoremove -y && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY ingest-api/requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY ingest-api/store.py ingest-api/server.py ingest-api/dedup.py \
     ingest-api/models.py ingest-api/sse_reconstruct.py ingest-api/hashing.py .
COPY attribution/workers/ workers/
COPY attribution/orchestrator/ orchestrator/
CMD ["python", "server.py"]
```

**Exact package name/install steps for the `claude` CLI should be verified
against current install docs at implementation time** — written above as
best current understanding, not a guaranteed-correct command. Same caveat
for the credential storage path (`/root/.claude` assumed here, since the
image runs as root with no other user configured — verify against the CLI's
actual behavior).

`ingest-api/requirements.txt` also needs `jira` added — `JiraFetcher`
constructs a real Jira SDK client, and the current file (`psycopg[binary]`,
`pytest`, `pydantic` only) has no such dependency today.

**This also fixes a pre-existing, independent bug**, caught in review:
`COPY store.py server.py .` in the current Dockerfile never copied
`dedup.py`/`models.py`/`sse_reconstruct.py`/`hashing.py`, even though
`store.py` already imports all of them — confirmed all four exist and are
genuinely imported. As currently written, rebuilding this image would fail
at container startup with `ModuleNotFoundError`, independent of anything
this design adds. Worth fixing now since this Dockerfile is being touched
anyway.

`docker-compose.ingest-api.yml` needs a new volume for the credential
directory:
```yaml
volumes:
  - ./ingest-api/certs:/certs:ro
  - ./ingest-api/logs:/app/logs
  - ./ingest-api/claude-cli-credentials:/root/.claude
```
The one-time `claude` login (interactive) is a manual deployment step run
once against the built container — not something `ClaudeCliClient`'s code
performs.

## Jira Client & Candidate Cache

`JiraFetcher` is unaffected by the above — it still takes a real Jira SDK
client, constructed once at process startup from env vars
(`JIRA_URL`/`JIRA_USER`/`JIRA_API_TOKEN`). `jira_user` and `statuses` are
static POC config (env vars), not derived from `account_user` — this is a
single-user research lab today; an `account_user → jira_user` mapping is
future work if that changes.

In-memory TTL cache (1 hour), module-level, lock-guarded for concurrent
worker-pool threads:
```python
_jira_cache: dict[str, tuple[list[dict], float]] = {}
_jira_cache_lock = threading.Lock()

def get_jira_candidates(jira_user, statuses):
    now = time.time()
    with _jira_cache_lock:
        cached = _jira_cache.get(jira_user)
        if cached and now - cached[1] < 3600:
            return cached[0]
    candidates = JIRA_FETCHER.fetch_candidates(jira_user, statuses)
    with _jira_cache_lock:
        _jira_cache[jira_user] = (candidates, now)
    return candidates
```
Not persisted — resets on ingest-api restart, consistent with this
design's "no durability needed for this POC" stance elsewhere.

## Testing Approach

Following the repo's existing convention (workers are already tested with
injected fake/stub clients), orchestrator tests inject fake workers/clients
rather than calling real Anthropic/Jira/CLI, and use a real test Postgres
(matching `ingest-api/tests/test_store.py`'s existing pattern) for
DB-writing assertions.

- `process_turn(raw_id)`: given a seeded turn, assert the right
  `worker_findings` rows land (`scope`/`worker_name`/`target`/`result`),
  and the naive passthrough writes match — including that
  `turn_classification.classification` correctly merges both workers'
  keys regardless of write order.
- Inline-fallback turns: seed a turn with no `session_messages` rows
  (empty pieces/tool_calls); assert no worker is called and an
  `orchestrator_skipped_inline_fallback` log row is written instead of a
  confident-looking empty finding.
- Worker-failure isolation: one fake worker raises; assert the others still
  wrote their rows and a `logs` row records the failure.
- Idempotency: call `process_turn` twice for the same `raw_id`; assert
  **all three** write targets, not just `worker_findings` — turn-scoped
  `worker_findings` rows don't duplicate (`on conflict ... do nothing`),
  session-scoped rows replace (`on conflict ... do update`), **and
  `sessions.task_ids` ends up with each ticket ID appearing exactly once,
  not twice.** This last assertion is the one that would have caught the
  enqueue-placement bug described above — a test that only checks
  `worker_findings` passes even when `sessions.task_ids` is silently
  double-appending.
- Enqueue-after-commit regression: directly test that `ingest()` only
  enqueues once `dedup_complete` is actually committed — e.g. force
  `finalize_dedup` (or the final `conn.commit()`) to raise on the first
  call, redeliver the same record, and assert exactly one enqueue happened
  across both attempts (not one-per-attempt).
- Concurrent `sessions.task_ids` writes: two turns of the same session
  processed concurrently (e.g. two threads calling the write function at
  once) both land, none lost — proving the atomic `jsonb_set` avoids the
  lost-update race a naive read-modify-write would hit.
- `ClaudeCliClient`: unit-test `_extract_and_validate` against real CLI
  JSON-envelope shapes (well-formed, markdown-fenced, malformed, refusal);
  a separate test asserts `_cli_subprocess_env()` never contains
  `ANTHROPIC_API_KEY`/`ANTHROPIC_BASE_URL`/`ANTHROPIC_AUTH_TOKEN` even when
  the parent process env has them.
- Jira cache: monkeypatch the clock; a second call within the hour doesn't
  re-hit the fake Jira client, a call past the hour does.
- Extensibility: a test-only fake worker added to a test-local registry,
  confirming the loop calls it with no orchestrator core changes.
- Trigger wiring: assert `store.ingest()` enqueues `raw_id` (e.g. via a
  fake queue) only when `not already_complete` and
  `meta["session_id"] and is_message_call(...)` — not on an
  already-complete/redelivered turn, and not on a session-less or
  non-message-call turn.
- Queue overflow: fill the bounded queue to `maxsize`, assert the next
  enqueue attempt is dropped with an explicit log row rather than blocking
  or raising into `ingest()`.

## Explicitly Deferred / Open Items

Recorded here deliberately, not decided by this design:

1. **Session-level classification/correlation strategy** — full
   session-level re-run (`ActivityClassifier` with `context=""` + all
   turns, `TicketCorrelator` over the whole session) vs. a cheap rollup
   derived from accumulated turn-level `worker_findings` rows. Needs more
   thought before it's designed; the `scope='session'` machinery exists in
   the schema specifically so this can be added later without another
   migration.
2. **Rolling-summary context** for `ActivityClassifier`'s turn-level mode —
   using `context=""` for now (a known accuracy limitation, accepted).
   Likely entangled with item 1's eventual design.
3. **Consolidation algorithm** — the real merge of `worker_findings` into
   authoritative `sessions.task_ids` / `sessions.classification` /
   `turn_classification`. This design's passthrough write is an explicit,
   naive stopgap only; the real algorithm is separate, future work.
4. **Item #5** (code→task correlation) — no worker exists yet; the
   `ACTIVE_WORKERS` registry has room for it, nothing fills it.
5. **`account_user` → `jira_user` mapping** — static single-user config for
   now; revisit only if multiple real users are onboarded.
6. **No durability beyond the in-process queue** — a crash mid-processing,
   or while items sit in `ORCHESTRATOR_QUEUE`, silently drops that
   orchestration work. Accepted for this POC.
7. **Inline-fallback turns are skipped, not analyzed** — turns stored via
   `raw_data.data` (history divergence, no session_id, or non-message-call)
   never get worker findings in this build. Reading that blob's shape to
   analyze these turns too is future work.
8. **`fetch_turn_context` only extracts `type == "text"` content blocks** —
   `thinking` blocks and `tool_result.content` are dropped on the floor, so
   ticket IDs appearing only in command output, file contents, or a fetched
   Jira page (not in the assistant's own prose) are invisible to
   `find_ticket_ids`/`TicketCorrelator`. This is a real recall gap for
   exactly the signal that's cheapest and most reliable to mine. Accepted
   as a scope choice for this build; widening extraction to those block
   types is future work, not a bug to fix here.

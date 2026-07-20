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
`ClaudeCliClient` shim (below) has to fill.

## Architecture Overview

A new `attribution/orchestrator/` package, alongside `attribution/workers/`
and `attribution/loader/`. It imports the workers directly — no RPC/API
layer between them — and owns all DB fetch/write plus client construction.

**Trigger:** `ingest-api/store.py`'s `ingest()` function, immediately after
it commits a turn's `raw_data`/`session_messages` rows, spawns a background
thread:
```python
if inserted and is_message_call(meta["path"], meta["status"]):
    threading.Thread(target=orchestrator.process_turn, args=(raw_id,), daemon=True).start()
```
Gated on `inserted` so a redelivered/already-processed turn never re-triggers
orchestration. `ingest-api/server.py` is a synchronous `ThreadingHTTPServer`
(no asyncio loop, unlike mitmproxy's addon) — a background thread is the
direct equivalent of the fire-and-forget pattern mitmproxy already uses
against ingest-api, adapted to this process's concurrency model.

**No durability layer.** If ingest-api crashes/restarts while a background
thread is mid-run, that turn's orchestration is silently lost — no retry, no
outbox/queue. Accepted for this POC; revisit only if silent gaps turn out to
matter in practice.

**Per-turn scope, not session replay.** Each background run processes
exactly one newly-landed turn (`raw_id`). Nothing polls or re-scans session
history — `session_messages.first_seen_raw_id` already marks exactly which
rows a given turn introduced, so there's no risk of re-processing replayed
conversation history.

## Per-Turn Processing Flow

```python
def process_turn(raw_id: int) -> None:
    session_id, pieces, tool_calls = fetch_turn_context(raw_id)
    for worker in ACTIVE_WORKERS:
        try:
            result = worker.run(pieces=pieces, tool_calls=tool_calls, session_id=session_id)
        except Exception as exc:
            log_event("orchestrator_worker_failed", session_id, raw_id, worker=worker.name, error=str(exc))
            continue  # one worker's failure never blocks the others
        write_finding(raw_id, session_id, scope="turn", worker_name=worker.name, target=worker.target, result=result)
        passthrough_write(session_id, raw_id, worker.target, worker.name, result)
```

**`fetch_turn_context(raw_id)`:** selects `session_messages` where
`first_seen_raw_id = raw_id`, ordered by `position` — this turn's new
content only. Text pieces are concatenated per-turn (matching
`find_ticket_ids`'s existing "one piece per turn per stream, not per
content-block" convention: `(raw_id, concatenated_text)`). `tool_use`
content blocks in the same rows are extracted separately into
`{name, input}` dicts for `fingerprint_tool_use`.

**Worker failure isolation:** each worker call is wrapped individually. A
`TicketCorrelator` timeout or malformed Jira response doesn't prevent
`find_ticket_ids` or `fingerprint_tool_use` from still writing their rows
for that turn. Failures are logged to the existing `logs` table (reused
as-is — no new table needed for this).

**Worker registry (the item #5 extension point):** `ACTIVE_WORKERS` is a
plain list of adapter objects, each wrapping one worker behind a uniform
interface: `.name`, `.target` (`"task_ids"` or `"classification"`), and
`.run(pieces, tool_calls, session_id) -> list[dict]`. Adding item #5 later
means writing its adapter and appending it to this list — no change to
`process_turn` itself.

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
conflict do nothing` is defense-in-depth alongside the `inserted`-gated
trigger.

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
create unique index turn_classification_raw_id_uidx on turn_classification (raw_id);
```
Now that a background thread writes here per-turn with no other built-in
guard, this is what prevents an accidental double-write from silently
duplicating rows.

## Naive Passthrough Write (explicit stopgap, not consolidation)

In addition to `worker_findings`, each worker's result is also dropped,
unconsolidated, into the existing columns it targets — so they aren't
sitting empty while the real consolidation algorithm is designed:

- `turn_classification.classification` (one row per turn already, no
  merge needed): `{"activity_classifier_llm": [...7 buckets...],
  "tool_use_fingerprint": [...7 buckets...]}`.
- `sessions.task_ids` (cumulative across the session — read-modify-write):
  `{"ticket_id_regex": [...appended across turns...], "ticket_correlator_llm":
  [...appended across turns...]}`. Appended as-is, **not deduplicated** —
  deduplication/reconciliation is explicitly part of the consolidation
  algorithm being designed separately, not this stopgap.
- `sessions.classification` stays **untouched** in this build (see Deferred
  Items — session-level classification isn't computed yet, so there's
  nothing to pass through here).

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
    def __init__(self, concurrency_limit: int = 3):
        self._semaphore = threading.Semaphore(concurrency_limit)

    @property
    def messages(self):
        return self

    def parse(self, model, max_tokens, thinking, messages, output_format):
        prompt = messages[0]["content"]
        schema = output_format.model_json_schema()
        full_prompt = (
            f"{prompt}\n\nRespond with ONLY a single JSON object matching "
            f"this schema, no other text:\n{schema}"
        )
        with self._semaphore:
            completed = subprocess.run(
                ["claude", "-p", full_prompt, "--output-format", "json", "--model", model],
                env=_cli_subprocess_env(),
                capture_output=True, text=True, timeout=120,
            )
        parsed_output = _extract_and_validate(completed.stdout, output_format)
        return SimpleNamespace(parsed_output=parsed_output)
```

`_cli_subprocess_env()` returns the parent process's environment **minus**
`HTTPS_PROXY`, `HTTP_PROXY`, `NODE_EXTRA_CA_CERTS`, `ANTHROPIC_API_KEY`,
`ANTHROPIC_BASE_URL`, `ANTHROPIC_AUTH_TOKEN` — regardless of what's set on
ingest-api itself. This is a hard requirement, not a nice-to-have: if the
CLI subprocess inherited the mitm proxy env vars, its own calls would be
intercepted by mitmproxy and re-ingested as new sessions/turns — the
orchestrator would recursively analyze its own analysis traffic. Stripping
`ANTHROPIC_API_KEY`/`ANTHROPIC_BASE_URL`/`ANTHROPIC_AUTH_TOKEN` keeps the
CLI on subscription OAuth billing (this repo's existing "Mode D" pattern),
not per-token API billing.

`_extract_and_validate(stdout, output_format)`: parses the CLI's JSON
envelope, takes its `result` field, strips markdown code fences if present,
then `output_format.model_validate_json(...)`. Any failure (bad JSON,
schema mismatch, non-zero exit, timeout) returns `None` — the workers
already treat a `None` `parsed_output` as a refusal/parse-failure and raise
`ValueError`, so no new error-handling path is needed in this build.

**Concurrency:** bounded by `threading.Semaphore(3)`, shared across every
background thread's CLI calls — bounds subprocess/resource usage and
guards against bursty traffic tripping subscription-side rate limits.

**Known, accepted fidelity gaps** (not solved by this design):
- `thinking={"type": "adaptive"}` has no CLI flag equivalent — silently
  unused.
- Prompt-engineered JSON is meaningfully less reliable than the SDK's
  native structured-output tool-call mechanism; defensive parsing
  mitigates but doesn't eliminate this.
- Each call spawns a full CLI process — much slower than a direct SDK HTTP
  call.

## Jira Client & Candidate Cache

`JiraFetcher` is unaffected by the above — it still takes a real Jira SDK
client, constructed once at process startup from env vars
(`JIRA_URL`/`JIRA_USER`/`JIRA_API_TOKEN`). `jira_user` and `statuses` are
static POC config (env vars), not derived from `account_user` — this is a
single-user research lab today; an `account_user → jira_user` mapping is
future work if that changes.

In-memory TTL cache (1 hour), module-level, lock-guarded for concurrent
background threads:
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
  and the naive passthrough writes match.
- Worker-failure isolation: one fake worker raises; assert the others still
  wrote their rows and a `logs` row records the failure.
- Idempotency: call `process_turn` twice for the same `raw_id`; turn-scoped
  rows don't duplicate (`on conflict ... do nothing`), session-scoped rows
  replace (`on conflict ... do update`).
- `ClaudeCliClient`: unit-test `_extract_and_validate` against real CLI
  JSON-envelope shapes (well-formed, markdown-fenced, malformed, refusal);
  a separate test asserts `_cli_subprocess_env()` never contains the
  proxy/API-key vars even when the parent process env does.
- Jira cache: monkeypatch the clock; a second call within the hour doesn't
  re-hit the fake Jira client, a call past the hour does.
- Extensibility: a test-only fake worker added to a test-local registry,
  confirming the loop calls it with no orchestrator core changes.
- Trigger wiring: assert `store.ingest()` schedules `process_turn` (e.g.
  via a monkeypatched `threading.Thread`) only when `inserted` is true —
  not on a redelivered/already-processed turn.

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
6. **No durability for the trigger** — background-thread fire-and-forget;
   a crash mid-processing silently drops that turn's orchestration.
   Accepted for this POC.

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
also hosts Postgres. This server runs **no local capture mechanism of its
own** — capture (mitm-local-capture's OS-level `claude.exe` interception, or
any other capture mode) happens on a separate machine and ships already-
captured records to this server's `/ingest` endpoint over the network. This
is a **hard operational invariant this design depends on**, not something
enforced in code: if a local capture process (`mitmdump --mode
local:Claude,claude.exe` or equivalent) is ever run on the same host as the
orchestrator, its own `claude` CLI subprocess calls would be intercepted
and re-ingested as new sessions/turns — a recursive feedback loop. This must
stay true operationally; it is called out explicitly here so it isn't
silently violated by a future deployment change.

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

## Current Workers → Trigger & Execution Model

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
        dedup_result = dedup.run_dedup_for_turn(...)
        ...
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
values (%(raw_id)s, %(session_id)s, jsonb_build_object(%(worker_name)s, %(result)s::jsonb))
on conflict (raw_id) do update
set classification = coalesce(turn_classification.classification, '{}'::jsonb) || excluded.classification;
```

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
    def __init__(self, concurrency_limit: int = ORCHESTRATOR_POOL_SIZE):
        self._semaphore = threading.Semaphore(concurrency_limit)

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
        with self._semaphore:
            completed = subprocess.run(
                ["claude", "-p", full_prompt, "--output-format", "json", "--model", model],
                env=_cli_subprocess_env(),
                capture_output=True, text=True, timeout=120,
            )
        parsed_output = _extract_and_validate(completed.stdout, output_format)
        return SimpleNamespace(parsed_output=parsed_output)
```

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

**Concurrency:** the semaphore's limit is tied to `ORCHESTRATOR_POOL_SIZE`
(the same fixed worker-pool size from Trigger & Execution Model) rather than
an independently-chosen number — the worker pool is already the real
concurrency cap, so the semaphore is redundant defense, not a separate
control surface to tune.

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

`ingest-api/Dockerfile` needs Node.js + the `claude` CLI installed, and a
persisted credential volume for its login session (independent from the
existing `certs`/`logs` volumes):

```dockerfile
FROM python:3.12-slim

RUN apt-get update && apt-get install -y --no-install-recommends curl gnupg \
    && curl -fsSL https://deb.nodesource.com/setup_20.x | bash - \
    && apt-get install -y --no-install-recommends nodejs \
    && npm install -g @anthropic-ai/claude-code \
    && apt-get purge -y curl gnupg && apt-get autoremove -y && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY store.py server.py dedup.py models.py sse_reconstruct.py hashing.py .
COPY orchestrator/ orchestrator/
CMD ["python", "server.py"]
```

**Exact package name/install steps for the `claude` CLI should be verified
against current install docs at implementation time** — written above as
best current understanding, not a guaranteed-correct command. Same caveat
for the credential storage path (`/root/.claude` assumed here, since the
image runs as root with no other user configured — verify against the CLI's
actual behavior).

**This also fixes a pre-existing, independent bug**, caught in review:
`COPY store.py server.py .` in the current Dockerfile never copied
`dedup.py`/`models.py`/`sse_reconstruct.py`/`hashing.py`, even though
`store.py` already imports all of them. `docker-compose.ingest-api.yml`
builds this image directly (`build: ./ingest-api`, no source-mounting
volume override) — so as currently written, rebuilding this image would
fail at container startup with `ModuleNotFoundError`. Worth fixing now
since this Dockerfile is being touched anyway and an orchestrator import
would only add to the same problem.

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
- Idempotency: call `process_turn` twice for the same `raw_id`; turn-scoped
  rows don't duplicate (`on conflict ... do nothing`), session-scoped rows
  replace (`on conflict ... do update`).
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

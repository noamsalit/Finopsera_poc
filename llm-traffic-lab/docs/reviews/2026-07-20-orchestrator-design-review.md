# Review: Attribution Orchestrator Design (plan.md item #7)

**Date:** 2026-07-20
**Reviewed against:** `llm-traffic-lab/attribution/workers/*`, `llm-traffic-lab/ingest-api/store.py`,
`llm-traffic-lab/attribution/sql/001–004`, `llm-traffic-lab/mitm-local-capture-install/.../install.ps1`,
`llm-traffic-lab/ingest-api/Dockerfile`, `llm-traffic-lab/docker-compose.ingest-api.yml`

The design is well-organized and the deferral boundaries are honest. There are two
blockers that invalidate core claims, plus four correctness bugs and a capacity
mismatch.

---

## Blockers

### 1. The recursion guard doesn't work — capture is by process name, not by proxy env

The design's hard requirement rests on a false premise:

> if the CLI subprocess inherited the mitm proxy env vars, its own calls would be
> intercepted by mitmproxy

Capture isn't env-var driven. From `install.ps1:143`:

```
mitmdump.exe --mode "local:Claude,claude.exe" -s addon.py
```

and `addon.py:3` says it outright: *"OS-level interception, no HTTPS_PROXY needed"*.
Interception is keyed on the **process name `claude.exe`** — exactly what
`subprocess.run(["claude", ...])` spawns. `_cli_subprocess_env()` strips variables
that were never the mechanism.

The consequence isn't noise, it's a runaway loop. The shim's calls go to
`api.anthropic.com` (inside `CLAUDE_HOSTS`), carry `x-claude-code-session-id`, and
return 200 on `/v1/messages` — so `is_message_call()` passes, a `raw_data` row is
inserted with `inserted=True`, and orchestration fires. Each orchestrated turn makes
**2** CLI calls (classifier + correlator), each producing ≥1 new turn. Branching
factor ≥2 per generation. One real user turn detonates.

Stripping `ANTHROPIC_API_KEY`/`BASE_URL` for subscription-OAuth billing is still
correct and worth keeping — but label it as a *billing* control, not a recursion
control. The actual guard must be something interception can see: a distinct
process/binary path outside the `local:` filter, a sentinel header the addon drops,
or an allowlist exclusion in `addon.py`. Whatever is chosen belongs in the design as
a named mechanism with a test proving the loop can't close.

### 2. The design never says where the orchestrator runs — and both answers break

It's specified as living inside `ingest-api`'s process. But `ingest-api/Dockerfile`
is `python:3.12-slim` with `COPY store.py server.py .` — no Node, no `claude` binary,
and critically no subscription OAuth credentials (those live in the host user
profile, not the container). `ClaudeCliClient` cannot run there at all.

Run it on the host instead and you land squarely in blocker #1. This fork needs an
explicit answer before implementation, and it may push toward a separate orchestrator
process rather than an ingest-api thread.

Tangentially: that Dockerfile is already stale — `store.py` imports `dedup`, `models`,
`sse_reconstruct`, none of which are copied. Adding an `orchestrator` import
compounds an existing break.

---

## Correctness bugs

### 3. Gating the trigger on `inserted` repeats a bug this codebase already fixed

The design proposes `if inserted and is_message_call(...)`. But `store.py` has a long
comment explaining why `bump_turn_count` is *deliberately not* gated on `inserted`: a
turn that crashed between commits gets `inserted=False` on redelivery, and that
redelivery is the attempt that actually completes it. The same reasoning applies here
verbatim — gate on `inserted` and every crash-recovered turn silently never gets
orchestrated.

The correct gate is the block already guarded by `if not already_complete:`. Also add
a `meta["session_id"]` guard: `worker_findings.session_id` is `not null` with an FK,
so a session-less turn crashes `process_turn` on write.

### 4. `fetch_turn_context` misses every inline-fallback turn

It selects `session_messages where first_seen_raw_id = raw_id`. But `store.ingest()`
has two paths that write **no** `session_messages` rows and put content in
`raw_data.data` instead: history divergence, and any turn without a session_id. For
those, `fetch_turn_context` returns empty `pieces` — and the workers happily produce
output. `fingerprint_tool_use([])` returns `unclassified: 1.0`; `find_ticket_ids`
returns `[]`. Those get written as findings indistinguishable from a genuine
"analyzed, found nothing."

Either read the fallback blob too, or detect the empty case and record it explicitly
(skip + log) rather than manufacturing a confident null answer.

### 5. The two classification workers clobber each other in `turn_classification`

The design says *"one row per turn already, no merge needed"* — but `process_turn`
calls `passthrough_write` **per worker**, and two workers target `classification`. The
example output shows a merged dict
`{"activity_classifier_llm": ..., "tool_use_fingerprint": ...}`, which the described
write can't produce: with the new unique index and
`do update set classification = excluded.classification`, whichever runs second wins
alone.

Needs a jsonb merge:
`set classification = coalesce(turn_classification.classification, '{}'::jsonb) || excluded.classification`.

### 6. `sessions.task_ids` read-modify-write is a lost-update race

Two turns of the same session orchestrating concurrently (guaranteed —
`ThreadingHTTPServer`, thread-per-turn, multi-second LLM latency) will interleave
read/modify/write and drop one turn's append. Do the concat server-side in one
statement, or `select ... for update`.

---

## Capacity — the design's throughput doesn't match its trigger rate

Thread-per-turn with no cap, each thread blocking on `Semaphore(3)` around a
subprocess with a 120s timeout. Worst-case ceiling is ~3 turns per 120s. An active
Claude Code session produces a turn every few seconds. This doesn't degrade
gracefully; it accumulates a permanent, growing backlog.

Two compounding leaks: each background thread calls `store.get_connection()`, which is
backed by `threading.local` — so every turn opens a **new** Postgres connection that
is never closed and lives until the thread is GC'd. Default `max_connections=100`
gets exhausted well before the thread count does.

A bounded queue plus a small fixed worker pool, with explicit drop-and-log on
overflow, matches the design's stated "no durability needed" stance while making the
failure visible instead of silent.

Related: 2 LLM calls per captured turn on the user's subscription, contending for the
same rate limit as the user's actual Claude Code work — the tool degrades the thing it
measures. Worth at least skipping the classifier call for turns with empty text pieces.

---

## Smaller notes

- `f"...schema, no other text:\n{schema}"` interpolates a Python dict repr (single
  quotes, `True`), not JSON. Use `json.dumps(schema)`.
- `create unique index turn_classification_raw_id_uidx` fails if duplicate `raw_id`
  rows already exist — the migration should dedupe first, or the deploy breaks on a
  non-empty table.
- `messages[0]["content"]` silently assumes a single message. Both workers comply
  today; an assert makes the coupling explicit rather than a future silent truncation.
- `TicketCorrelator` hardcodes `model="claude-opus-4-8"`, which the shim forwards to
  `claude --model`. Fine — just noting the shim inherits the worker's model choice with
  no override path.
- The partial-index `ON CONFLICT ... WHERE` inference syntax is valid Postgres — that
  part checks out.

---

## Bottom line

The `worker_findings` schema, the adapter registry, the failure-isolation loop, and the
deferral list are all sound and worth keeping as-is. The trigger semantics (#3, #4),
the passthrough writes (#5, #6), and the execution model (capacity) need revision. But
#1 and #2 come first — until you know where this runs and how the CLI's own traffic is
kept out of the capture, the rest is downstream of an unanswered question.

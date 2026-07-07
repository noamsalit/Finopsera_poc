# Step 6 — Tool-use fingerprint worker (LLM-free activity signal)

Phase-1 detail for item #6 of `token-attribution-first-steps.md` ("Tool-use
fingerprint (LLM-free activity signal)") — **the worker only.** The
orchestrator that feeds it (reconstructing tool-call records from raw
captured traffic, deciding session-vs-turn scope, writing results back to
`sessions.classification` / `turn_classification.classification`, and
combining this signal with item #3's LLM classifier) is a separate, later
step — same scoping as items #2/#3/#4. See `plan.md`'s item 7 pointer.

Complements item #3 (`ActivityClassifier`) — same target (the 7-bucket
activity taxonomy), no model call. Both workers' outputs are meant to be
compared/combined later (plan.md's "Future: use it as the baseline the LLM
classifier must beat").

## Real data grounding

Verified against the actual captured traffic
(`llm-traffic-lab/data/mitm-subscription.jsonl`), not guessed:

- Tool calls appear as `tool_use` content blocks: `{"type": "tool_use",
  "id", "name", "input", "caller"}`. Real tool names observed: `Bash`,
  `PowerShell`, `Write`, `AskUserQuestion`, `Glob`, `Read`.
- In this capture, **every** tool-call response was streamed (SSE). A
  streamed `content_block_start` event only carries an empty/partial
  `input` shell — the real `input` (e.g. Bash's `command` string) is
  spread across subsequent `content_block_delta` events as
  `input_json_delta.partial_json` chunks, keyed by the block's `index`,
  and isn't complete until they're concatenated and JSON-parsed. Verified
  end-to-end: reconstructed a real Bash `command` string this way from a
  live captured record.
- **Consequence (deferred to the orchestrator, see below):** this
  reconstruction — accumulating deltas per content-block index into a
  finished `{"name", "input"}` record — is real, non-trivial work that has
  nothing to do with activity-bucket heuristics. It belongs entirely to
  whatever feeds this worker, the same way item #2's "history replay"
  problem was real but explicitly not the worker's concern.

## The worker: `fingerprint_tool_use` (pure function, no client, no I/O)

```
fingerprint_tool_use(tool_calls: list[dict]) -> list[dict]
```

- **Source-agnostic and scope-agnostic**, same spirit as `find_ticket_ids`:
  doesn't know or care whether `tool_calls` came from one turn or an
  entire session — that's the caller's concern.
- **`tool_calls`** is a list of already-reconstructed `{"name": str,
  "input": dict}` dicts. No `raw_id`/position tracking, unlike
  `find_ticket_ids`/`ActivityClassifier`'s `pieces` — this worker's output
  is a single aggregate score, not per-piece, so there's nothing to echo a
  position back for.
- **No injected client, no class.** Unlike `ActivityClassifier`, this
  mechanism never calls an LLM (per plan.md's "no model call"), so there's
  no dependency to inject — a plain function is the whole worker.
- **Imports `ActivityBucket` from `workers.activity_classifier`** rather
  than defining its own copy — a deliberate choice (over full
  independence) so the two mechanisms targeting the same taxonomy can
  never silently drift apart. This is the first cross-worker import in
  this project; every prior pair (`JiraFetcher`/`TicketCorrelator`) only
  shared a plain-dict shape, never a type.

### Categorization rules (fixed in code, not caller-configurable)

| Tool name(s) | Bucket |
|---|---|
| `Read`, `Grep`, `Glob`, `WebSearch`, `WebFetch` | `research` |
| `Write`, `Edit`, `NotebookEdit` | `development` |
| `Bash`, `PowerShell` with command starting with `git` or `gh` | `operations` |
| `Bash`, `PowerShell` (any other command) | `development` |
| tool name starting with `mcp__claude_ai_Gmail__` | `administration` |
| anything else | `unclassified` |

"Starting with `git`/`gh`" means the first whitespace-delimited word of
the command string, not a substring match anywhere (so `echo "gh done"`
does not count as an operations command).

### Known, documented blind spots (v1, not silently glossed over)

- **`debugging` has no dedicated positive signal.** The plan's own example
  ("repeated failing Bash + stack-trace reads ≈ debugging") needs
  failure/error detection (inspecting each tool call's paired
  `tool_result` for an error), which this step explicitly does not do —
  a successful or failing Bash call both fall into `development`/
  `operations` here. Failure-aware debugging detection is deferred to
  Future (see "Still open" below).
- **`planning_design` has no dedicated positive signal either.** A
  planning/brainstorming session (mostly conversation, maybe one `Write`
  for a spec doc) has no distinctive tool-call fingerprint separable from
  `development` or `unclassified` by tool name alone.
- **The operations keyword list is intentionally minimal** (`git`, `gh`
  only). Ticketing-system CLIs and deploy/infra commands aren't matched in
  v1.

### Output

Same list-of-dict shape as `ActivityClassifier.classify` — all 7 buckets
always present, sorted descending — but the **semantics of "confidence"
differ deliberately**: here it's `count_in_bucket / total_tool_calls`, a
true proportion (all 7 necessarily sum to 1, since every tool call is
assigned to exactly one bucket), not independent per-bucket votes like the
LLM classifier's output. Kept shape-compatible anyway so the two
mechanisms' outputs can be compared/combined later.

```python
[
    {"bucket": "development", "confidence": 0.6},
    {"bucket": "operations", "confidence": 0.2},
    {"bucket": "research", "confidence": 0.2},
    {"bucket": "debugging", "confidence": 0.0},
    {"bucket": "planning_design", "confidence": 0.0},
    {"bucket": "administration", "confidence": 0.0},
    {"bucket": "unclassified", "confidence": 0.0},
]
```

**Empty input:** `tool_calls == []` returns `unclassified: 1.0`, every
other bucket `0.0` — no tool-call evidence means no basis to classify.

No error handling needed: pure, deterministic, no I/O, no exceptions
expected beyond malformed input (not defended against — same
internal-trust-boundary convention as every other worker in this project).

## Deferred to the orchestrator (not this step)

- **Reconstructing tool-call records from raw captured traffic** —
  accumulating `input_json_delta` chunks per content-block index across
  SSE events (or reading `body.content` directly for non-streamed calls)
  into the finished `{"name", "input"}` shape this worker expects.
- **Session-vs-turn scope** — same two-scope idea as item #3 (whole
  session vs. one turn's tool calls), entirely the caller's choice of what
  list to pass in.
- **Combining with item #3's output** — plan.md item 6's own "open
  question (defer)": where the heuristic and the LLM classifier disagree,
  prefer one / combine them / route to `unclassified`. Not designed here.
- **Writing results back** to `sessions.classification` /
  `turn_classification.classification` — same tables item #3 targets.

## Still open / reserved for later

- Failure-aware debugging detection (correlating `tool_use` with its
  paired `tool_result`'s success/error state).
- Broader operations-keyword coverage (ticketing CLIs, deploy/infra
  commands) beyond `git`/`gh`.
- Using this worker's output as a feature for the eventual SLM/ML
  classifier, and as the baseline the LLM classifier (#3) must beat
  (plan.md's own "Future" note) — not built.
- The combiner/confidence-scoring step across all mechanisms' votes (the
  master plan's cross-cutting note) — not designed yet, shared with items
  #2/#3/#4.

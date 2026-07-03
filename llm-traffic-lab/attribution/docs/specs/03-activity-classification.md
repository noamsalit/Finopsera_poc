# Step 3 — Activity classification worker

Phase-1 detail for item #3 of `token-attribution-first-steps.md`
("prompt/conversation classification buckets") — **the classifying worker
only.** The orchestrator that feeds it (DB fetch, rolling-summary generation
for `context`, writing results back to `sessions.classification` /
`turn_classification.classification`) is a separate, later step — same
scoping as item #2's `find_ticket_ids`. See `plan.md`'s item 7 pointer.

## The worker: `ActivityClassifier` (a class, not a bare function)

Unlike `find_ticket_ids`, this worker is not a pure function — it makes a
real LLM call, so it needs to hold an API client. That's the one piece of
state it carries.

```python
class ActivityBucket(Enum):
    RESEARCH = "research"
    DEVELOPMENT = "development"
    DEBUGGING = "debugging"
    PLANNING_DESIGN = "planning_design"
    OPERATIONS = "operations"
    ADMINISTRATION = "administration"
    UNCLASSIFIED = "unclassified"

class ActivityClassifier:
    def __init__(self, client):
        self.client = client

    def classify(self, context: str, pieces: list[tuple[int, str]]) -> list[dict]:
        ...
```

### Bucket taxonomy (fixed in code, not caller-supplied)

Unlike `patterns` for the ticket-ID worker, the bucket list is **not** a
parameter — it's an `Enum` living inside this worker, with descriptions
baked into the class's internal prompt-building logic. There's no "where
does the taxonomy come from at runtime" question to defer to the
orchestrator (the way patterns were deferred to an env var) — the taxonomy
ships versioned with the worker's code.

| Bucket | Description |
|---|---|
| `research` | Reading docs/code, web search, exploring an unfamiliar codebase, or evaluating technologies/tools/platforms (databases, security products, CLI tools, etc.). Edits (notes, summaries, small exploratory changes) don't rule this out — judge from context whether the edit serves exploration vs. building/fixing something |
| `development` | Writing/editing code, building a feature, implementation work |
| `debugging` | Investigating a failure — stack traces, bisecting, iterating on a fix for something broken |
| `planning_design` | Brainstorming, writing specs/architecture docs, design discussion before code exists |
| `operations` | Git ops (branch/PR/merge), ticketing-system ops, deploy/infra tasks |
| `administration` | Email, calendar, scheduling, non-technical comms |
| `unclassified` | Doesn't fit any other bucket, or the model isn't confident enough to pick one |

### Contract

- **`classify(context, pieces)`** is the one public method.
- **`client`** is injected at construction — the orchestrator builds the
  Anthropic client (env-var auth, etc.) once and passes it in. The worker
  never reads env vars or constructs its own client. This also means unit
  tests can pass a fake/stub client directly to the constructor — no
  monkeypatching needed.
- **`pieces`** — `list[(raw_id, text)]`, the same convention as
  `find_ticket_ids` (see `docs/specs/02-ticket-correlation.md`): `raw_id` is
  the caller-supplied `raw_data.id` for the piece's source row, opaque to
  the worker. All relevant content within a turn is concatenated into one
  string per piece, same as the ticket worker.
- **`context`** is a plain string, entirely caller-prepared. The same method
  serves both classification scopes from the master plan:
  - **Session-level:** `context=""`, `pieces` = every turn in the session.
    One classification for the whole session (destined for
    `sessions.classification`).
  - **Turn-level:** `context=<rolling summary of everything before this
    turn>`, `pieces=[<the one new turn>]`. One classification for just that
    turn (destined for `turn_classification.classification`, keyed by that
    turn's `raw_id`).
  The worker has no opinion on how a rolling summary is produced or how
  cheap/expensive it is — that's the "open question (defer)" from
  plan.md item 3, still deferred to the orchestrator.
- **Output:** always all 7 buckets, every call — not sparse. Each bucket
  gets an **independent** confidence score (not required to sum to 1;
  multiple buckets can score high at once, e.g. a turn can be both
  `debugging`-heavy and `development`-heavy). Sorted **descending by
  confidence**.

  ```python
  [
      {"bucket": "development", "confidence": 0.7},
      {"bucket": "debugging", "confidence": 0.6},
      {"bucket": "research", "confidence": 0.2},
      {"bucket": "planning_design", "confidence": 0.1},
      {"bucket": "operations", "confidence": 0.05},
      {"bucket": "administration", "confidence": 0.0},
      {"bucket": "unclassified", "confidence": 0.0},
  ]
  ```

- **Structured output.** The LLM call uses a JSON-schema-constrained
  response (`output_config.format` / `.parse()`) so the shape above is
  guaranteed, not manually parsed out of free text.
- **Model and prompt template are internal to the worker** — not
  parameters. Default model: `claude-opus-4-8` (no cost considerations for
  this POC per the user).
- **No retry/fallback.** API errors propagate as exceptions; the caller
  decides what to do with them. Not this worker's concern.

## Deferred to the orchestrator (not this step)

- **Producing `context` cheaply.** Giving the classifier a rolling summary
  rather than the full history each turn is the plan.md item 3 "open
  question (defer)" — still unresolved, still not this worker's problem. The
  worker just accepts whatever string it's given.
- **Client construction and auth** (env vars, key rotation, etc.) — the
  orchestrator builds the client once and injects it.
- **Writing results back** — `sessions.classification` (session-level calls,
  keyed by `session_id`) vs. `turn_classification.classification` (turn-level
  calls, keyed by that turn's `raw_id`) are two different tables/keys; the
  orchestrator routes each call's output to the right place.
- **Where `pieces` and `raw_id` come from** — same as item #2: pulling turns
  and their `raw_id`s out of `raw_data`/`token_counters` is the
  orchestrator's fetch/shape step.

## Still open / reserved for later

- The combiner/confidence-scoring step from the master plan's cross-cutting
  note (this worker's independent per-bucket votes, plus item #6's
  tool-use-heuristic votes, feeding one final attribution) — not designed
  yet.
- Ground-truth eval table — still not built (shared with item #2).
- Replacing the LLM with an SLM/classic ML classifier, bootstrapped from
  this worker's own labels — plan.md item 3's "Future" note, unstarted.

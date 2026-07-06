# Step 4 — Ticket correlation (fetch + correlate workers)

Phase-1 detail for item #4 of `token-attribution-first-steps.md` ("Ticket
correlation (Jira / Notion)") — **two workers only.** The orchestrator that
feeds them (resolving the session's Jira identity, deciding when to call
this fallback, writing results back to `sessions.task_ids`) is a separate,
later step — same scoping as items #2 and #3. See `plan.md`'s item 7
pointer.

**Scope for this first build: Jira only.** The plan names "Jira / Notion"
together, but — same as item #2's regex worker shipping one pattern format
before others — this step builds and proves the shape against one real
system first. Notion is a deferred follow-up (see "Still open" below), not
a day-one requirement.

This step splits the plan's single "pull ticket data and use an LLM to
correlate" first step into **two workers**, anticipating the plan's own
"embedding-similarity shortlist" future step becoming its own component
rather than being bolted onto the LLM-adjudication worker later.

## Worker 1: `JiraFetcher` (no LLM, Jira API only)

```
class JiraFetcher:
    def __init__(self, client):
        self.client = client

    def fetch_candidates(self, jira_user: str, statuses: list[str]) -> list[dict]:
        ...
```

- **`client`** is injected — a raw Jira API client/SDK instance, not a
  custom adapter. This worker builds the JQL query itself from
  `(jira_user, statuses)` and calls the client to run it; the client is
  just transport, same relationship `ActivityClassifier` has with its
  injected Anthropic client. (Assumed interface: the widely-used `jira`
  PyPI package's `JIRA.search_issues(jql_str)` method — to be confirmed
  against that package's actual docs when the implementation plan is
  written, not guessed at implementation time.)
- **`jira_user`** and **`statuses`** are both caller-supplied parameters,
  not hardcoded — unlike `ActivityBucket` (a fixed taxonomy that
  conceptually belongs to the classifier itself), Jira status names and
  which user's tickets to look at are deployment-specific configuration,
  the same reasoning that kept `find_ticket_ids`'s `patterns`
  caller-supplied rather than baked into that worker.
- **Filter for this step:** tickets assigned to `jira_user` with a status
  in `statuses` (e.g. "In Progress", "To Do" — exact values are
  Jira-workflow-specific and configured by the caller, not this worker).
  No embedding-similarity ranking yet — that's explicitly deferred by the
  plan itself.
- **Output:** a list of candidate-ticket dicts, kept minimal —
  `{"ticket_id": str, "title": str, "description": str}`. No `status` or
  `updated_at` fields yet; those only matter for the "timing priors"
  feature the plan marks as **Future**, not this step.
- No DB access, no session/task concepts, no LLM call anywhere in this
  worker — purely a Jira-query-and-normalize step.

## Worker 2: `TicketCorrelator` (LLM-based, mirrors `ActivityClassifier`)

```
class TicketCorrelator:
    def __init__(self, client):
        self.client = client

    def correlate(self, pieces: list[tuple[int, str]], candidates: list[dict]) -> list[dict]:
        ...
```

- **`client`** is an injected Anthropic client — same dependency-injection
  pattern as `ActivityClassifier`: no env-var reads, no client
  construction inside the worker.
- **`pieces`** is `list[(raw_id, text)]`, the same convention as items #2
  and #3 — `raw_id` opaque to this worker, only `text` used.
- **`candidates`** is exactly what `JiraFetcher.fetch_candidates` returns —
  this worker takes it as a plain input, with no knowledge of Jira, JQL,
  or how the shortlist was built.
- **Output:** independent (non-normalized) confidence score for **every**
  candidate, sorted descending — same "confidence-scored vote" shape as
  items #2/#3: `[{"ticket_id": <str>, "confidence": <float>}, ...]`.
- **Schema hardening, continued from item #3's lesson:** the candidate set
  is variable-length (unlike `ActivityBucket`'s fixed 7 members), so the
  "one required field per key" trick is applied **dynamically** — build
  the Pydantic model at call time with one required `float` field per
  candidate, named by **index** (`ticket_0`, `ticket_1`, ...) via
  `pydantic.create_model`, not named after the candidate's `ticket_id`
  itself. Index-based naming is required because real ticket IDs (e.g.
  `PROJ-123`) contain characters like `-` that aren't valid Python
  identifiers, so they can't be used directly as Pydantic field names.
  This keeps the same structural guarantee (every candidate scored exactly
  once, enforced at parse time, no manual completeness checking) even
  though the field set isn't known until the call is made — the mapping
  back from each `ticket_N` field to its real `ticket_id` is carried by
  matching field order to candidate order (`zip`), not by the field name.
- **Empty-candidates short-circuit:** if `candidates` is empty, `correlate`
  returns `[]` immediately without calling the LLM — there's nothing to
  score, and a zero-field dynamic model would be a degenerate case not
  worth sending to the API.
- **No retry/fallback**, same as items #2/#3 — client/parse errors
  propagate unchanged. Same `parsed_output is None` guard as
  `ActivityClassifier` (a clear error instead of an opaque `AttributeError`
  further downstream).
- Model and prompt template are internal to the worker, not parameters —
  same reasoning as `ActivityClassifier`.

## Deferred to the orchestrator (not this step)

- **Resolving `jira_user`.** Mapping our internal `account_user` (the
  `sessions.account_user` identity) to whatever identifier Jira needs
  (account ID, email, username) is entirely the orchestrator's job —
  neither worker knows `account_user` exists.
- **Where `statuses` comes from for a real run** — deferred to an env
  var/config, same decision as patterns for item #2's worker.
- **Jira client construction and auth** (API token, base URL, etc.) — the
  orchestrator builds the client once and injects it into `JiraFetcher`,
  same as the Anthropic client for `ActivityClassifier`/`TicketCorrelator`.
- **Deciding when to run this fallback at all** — plan.md frames this
  mechanism as the fallback for when item #2 (regex ticket-ID) finds
  nothing in a session. Neither worker knows about that relationship;
  it's the orchestrator's call whether/when to invoke them.
- **Writing results back** to `sessions.task_ids` — same table item #2
  writes to; shape/merge behavior across mechanisms' votes into that one
  jsonb column is still undecided (recorded in plan.md item 7, not built).

## Still open / reserved for later

- **Notion support.** A second fetch worker (or a source-parameterized
  variant of `JiraFetcher`) for Notion, once the Jira shape is proven.
- **Embedding-similarity shortlisting**, per the plan's own open question —
  would likely become `JiraFetcher`'s filter logic evolving, or a separate
  ranking step between fetch and correlate.
- **Timing priors** (ticket moved to "In Progress" / worklog near session
  time) — plan.md's own "Future" note; would need `status`/`updated_at`
  added to the candidate shape.
- **Replacing LLM adjudication with embedding-ranking + a light reranker**
  — plan.md's own "Future" note for `TicketCorrelator`.
- The combiner/confidence-scoring step across all mechanisms' votes (the
  master plan's cross-cutting note) — not designed yet, shared with items
  #2/#3.
- Ground-truth eval table — still not built (shared with items #2/#3).

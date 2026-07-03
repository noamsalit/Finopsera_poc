# Step 2 — Ticket-ID regex worker

Phase-1 detail for item #2 of `token-attribution-first-steps.md` ("regex
ticket-ID correlation") — **the matching worker only.** The orchestrator that
feeds it (DB fetch, prose/tool extraction, writing results back to
`sessions.task_ids`) is a separate, later step — this scoping mirrors how the
loader itself was built: `parse.py` (pure, tested standalone) before
`load.py` (DB-facing) ever existed. See "Deferred to the orchestrator" below.

## The worker: `find_ticket_ids` (pure function, no DB)

```
find_ticket_ids(pieces: list[(turn_index: int, text: str)], patterns: list[re.Pattern]) -> list[{ticket_id, count, first_turn_index}]
```

- **Source-agnostic.** Doesn't know or care whether a `text` piece came from
  conversation prose or a tool call — that distinction is entirely the
  caller's concern. The worker just matches text.
- **One `(turn_index, text)` pair per turn per source-stream** it's called
  with — all relevant content within a turn is concatenated into one string,
  not split into one pair per content-block. `count` therefore means "number
  of turns this ticket appeared in", not raw regex-match occurrences (avoids
  inflation from a single turn repeating a ticket ID many times, e.g. a
  pasted log).
- **`ticket_id` normalized to uppercase** as the grouping/dedup key
  (`proj-123` and `PROJ-123` collapse into one entry).
- **`first_turn_index`** = the smallest `turn_index` among the pieces that
  matched. `turn_index` is caller-supplied — the worker has no opinion on
  where it comes from.
- **`patterns`** supplied by the caller, pre-compiled — supports multiple
  project-key formats at once (e.g. `PROJ-123`, `JIRA-4567`).
- No DB access, no session/task/classification concepts, no knowledge of
  "prose" vs "tool". Unit-testable with plain fixtures, same as `parse.py`.

## Deferred to the orchestrator (not this step)

Everything below is a real question, just not one this worker needs
answered — it belongs to whatever calls the worker, once that orchestrator
gets designed:

- **History replay.** Claude Code resends the full conversation history in
  every request body (stateless API), so a naive "all text in this turn's
  request" extraction would re-match old mentions on every later turn,
  inflating `count`. The orchestrator needs a rule for extracting only the
  *new* content per turn.
- **What counts as "prose" vs "tool" content** — which content-block types
  feed which stream (e.g. does the system prompt count as prose?).
- **Where `turn_index` actually comes from** — it only exists in
  `token_counters` (computed for `/v1/messages` rows), so pulling it
  requires a join, and there's a decision needed for `raw_data` rows that
  aren't message calls.
- **Where regex patterns come from for a real run** — decided: a quick env
  var for now (fast/good-enough for POC), read and compiled by whatever
  calls the worker.
- **Writing results into `sessions.task_ids`** — the column already exists
  (`jsonb`, per `01-database.md`), but the shape of what's stored inside it
  (a flat ticket-ID list vs. a list of `{ticket_id, source, count,
  first_turn_index}` vote objects) isn't decided.
- **Table-ownership mapping** for the other mechanisms (#3–#6) — still
  applies eventually; not drafted here since this doc is worker-scoped now.

## Still open / reserved for later

- The combiner/confidence-scoring step from the master plan's cross-cutting
  note (multiple mechanisms' votes → one attribution).
- Ground-truth eval table — still not built.

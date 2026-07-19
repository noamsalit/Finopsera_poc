# `raw_data` redundancy elimination — design

**Status: approved, ready for implementation planning.**

## Goal

`raw_data.data` currently stores each captured Claude Code turn as a full
verbatim JSON blob (`ingest-api/store.py`'s `ingest()` → `insert_raw()`).
Because Claude Code resends the entire conversation history, system
prompt, and tool roster on every single turn, this means near-total
duplication turn over turn within a session: in a real captured session
(`e3a95486…`), turn 5's 281KB request body was 99.9% byte-identical to
content already stored in earlier rows of the same session — only 305
bytes were genuinely new. This design replaces that verbatim-per-turn
storage with real, comparison-based deduplication, changing the live
ingest write path itself (not a downstream batch job), so the win applies
going forward from cutover. It directly unblocks `plan.md` item #7 (the
Orchestrator), which needs to read session state efficiently rather than
re-parsing redundant history on every turn.

This design's field-level scope (what to keep, trim, or drop) was
established through a full field-by-field review of a 15-session sample,
summarized in the Field Reference appendix below.

## Explicitly out of scope for this pass

- **Backfilling already-captured `raw_data` rows** into the new shape —
  forward-only; old rows stay in their current verbatim form. Revisit as
  a separate project if ever needed.
- **Cross-session (global) content-addressing** for `system`/`tools` —
  scoped to per-session for now, by explicit choice, until there's
  evidence the same content genuinely repeats *across* sessions enough to
  justify the added complexity of a shared/global store.
- **Keeping partner-facing (`mitm-lab-admin`) queries against
  `raw_data.data`'s old verbatim JSONB shape working unchanged** — not a
  concern for this design; those queries may need updating separately
  later.
- **Byte-perfect reconstruction of the original captured payload.**
  Reconstruction targets everything marked KEEP/NICE in the Field
  Reference appendix — fields marked DROP (tool `input_schema`,
  `cache_control`, thinking `signature`, raw SSE text, most headers, etc.)
  are gone for good. That trimming is the entire point of this project.
- **A branching/superseding model for history divergence** (see Edge
  Cases) — v1 detects and safely degrades, it does not attempt to merge
  or fork the append-only log.

## Data model

```
sessions                         (existing table, unchanged)

raw_data                         (existing table, slimmed down)
  id, dedupe_key, account_user, session_id, captured_at, request_id, path
  -- NEW columns replacing the old verbatim `data` jsonb:
  request_meta      jsonb   -- KEEP/NICE scalars: model, max_tokens, stream,
                               output_config.effort, context_management.edits,
                               diagnostics.previous_message_id, retry_count,
                               content_length, host, etc.
  response_meta     jsonb   -- status, usage (input/output/cache_read/
                               cache_creation/thinking tokens), stop_reason,
                               response message id, response model,
                               diagnostics.cache_miss_reason,
                               context_management.applied_edits
  history_upto_pos  int     -- last session_messages.position included in
                               this turn's request
  response_msg_pos  int     -- position assigned to this turn's own response

session_system_chunks            (NEW — per-session value history, system[] slots)
  id, session_id, chunk_slot (int, position in the system[] array),
  content_hash, content jsonb ({type, text}),
  first_seen_raw_id, first_seen_at
  unique (session_id, chunk_slot, content_hash)

session_tool_versions            (NEW — per-session value history, tools[] by name)
  id, session_id, tool_name,
  content_hash, content jsonb ({name, description}),
  first_seen_raw_id, first_seen_at
  unique (session_id, tool_name, content_hash)

raw_data_system_refs              (NEW — which chunk-version was active, per turn/slot)
  raw_id, chunk_slot, content_hash    primary key (raw_id, chunk_slot)

raw_data_tool_refs                (NEW — which tool version was active, per turn/tool)
  raw_id, tool_name, content_hash    primary key (raw_id, tool_name)

session_messages                  (NEW — append-only log, one row per unique message)
  id, session_id, position (0-based, strictly increasing), role,
  content jsonb (blocks: text/tool_use id+name+input/tool_result
                 tool_use_id+content+is_error kept; thinking kept as NICE;
                 signature/cache_control dropped),
  content_hash, first_seen_raw_id
  unique (session_id, position)
```

Messages need no join table: because `messages` is strictly append-only
(verified — turn N's history is byte-identical to turn N-1's history plus
1-2 new entries, in sessions without compaction/divergence), a turn's full
history is always the prefix `session_messages` positions
`0..history_upto_pos`. `system`/`tools` need explicit per-turn join tables
instead of a range, because a slot's active value can change and later
revert, or a new tool can appear anywhere in the roster — "up to position
N" doesn't capture that.

## Ingest algorithm

Per incoming captured record, in `ingest-api/store.py`:

1. **Parse** the raw record into Pydantic models (see Validation section).
   Never raises past this point. This step also performs **SSE
   reconstruction**: for streaming responses, `response.sse_events`
   arrives as deltas (`content_block_start`/`_delta`/`_stop`,
   `message_start`/`_delta`/`_stop`) that must be accumulated per
   content-block index into final `{type, text|thinking|...}` blocks —
   the same accumulation already documented in
   `attribution/docs/specs/06-tool-use-fingerprint.md` for `tool_use`
   blocks specifically, generalized here to every block type. Both the
   streaming (`sse_events`) and non-streaming (`body`) response shapes
   are normalized to one internal representation by this step, so every
   later step never needs to care which one arrived.
2. **Resolve `session_id`** (from the session header, as today). If
   absent, see Edge Cases.
3. **Insert the `raw_data` row first** (idempotent on `dedupe_key`, as
   today) to get a `raw_id`. If this is a re-delivery of an
   already-processed `dedupe_key`, skip everything below — already done.
4. **System chunks:** for each `system[i]`, hash it (after content-shape
   normalization, see Edge Cases). Hashing throughout this design is
   SHA-256 over the canonical form of the value (keys sorted, no
   incidental whitespace differences) — deterministic across runs, and
   across the string-vs-block-list normalization described in Edge Cases.
   If `(session_id, chunk_slot=i, hash)` already exists in
   `session_system_chunks`, reference it. If not, insert a new value row
   (`first_seen_raw_id` = this turn). Either way, insert a
   `raw_data_system_refs` row recording which hash was active this turn.
5. **Tools:** same pattern, keyed by `tool_name` (not array position —
   see Edge Cases on why).
6. **Messages:** try the `diagnostics.previous_message_id` fast path
   first — if it matches the last known message for this session,
   everything before it is already stored, just append what's new. If
   absent or it doesn't match, fall back to content-hash longest-common-
   prefix comparison against `session_messages`, appending whatever's
   beyond the match point.
7. **Append the response** itself as the next message
   (`role=assistant`, `position = history_upto_pos + 1`) — using the
   response as the source of truth for that message's content, not
   waiting for a hypothetical next turn to "confirm" it via resent history.
8. **Finalize** the `raw_data` row (`request_meta`, `response_meta`,
   `history_upto_pos`, `response_msg_pos`). Steps 4-7 are each
   independently fault-tolerant (own try/except, logs and continues) so a
   failure in one never blocks the others or the row itself.

## Validation and error handling

- **Pydantic models**, one per KEEP/NICE shape (`SystemChunk`, `ToolDef`,
  a discriminated union of `TextBlock`/`ThinkingBlock`/`ToolUseBlock`/
  `ToolResultBlock` on `type`, `Message`, `RequestMeta`, `Usage`,
  `ResponseMeta`).
- **Extra/unknown fields never break parsing** — Pydantic v2's default
  behavior (fields not explicitly declared `extra='forbid'`) already
  discards unrecognized fields silently. This is what makes the ingest
  path forward-compatible with vendor-side schema changes (Anthropic
  adding new fields) without any code change.
- **Missing data never breaks parsing either, but is always logged,
  severity-tiered by the field's KEEP/NICE tier:** every model field is
  declared `Optional` with a default, so validation always succeeds, at
  worst with some fields `None`. A post-parse completeness check walks
  the KEEP-tier fields specifically and logs (via the existing `logs`
  table / `log_event()` helper) any that are `None`, at **WARNING**
  severity generally, or **ERROR** for `Usage` specifically (the single
  most cost-critical field in the schema). Missing NICE-tier fields log
  at **INFO** or not at all.
- **A turn always gets a row, full stop** — regardless of how degraded
  the parse was. Every field across `request_meta`/`response_meta`/
  system-refs/tool-refs/message-position is independently
  nullable-tolerant; if nothing about a turn's system/tools/messages
  could be determined, the corresponding ref rows are simply absent for
  that turn rather than blocking the insert. Even a genuinely
  unparseable payload gets a minimal stub row (whatever identity
  fragments could be salvaged) plus a **CRITICAL** log entry. The only
  thing that can actually prevent a write is a real infrastructure
  failure (can't reach Postgres) — already handled by the existing
  retry-then-raise logic in `ingest()`, unchanged by this design.
  **Operating principle: shape/schema problems are always a logging
  event, never a dropped turn.**

## Edge cases

- **Missing `session_id`:** this whole mechanism is session-scoped, so
  with no session there's no scope to dedupe against. Fallback: store
  that turn's system/tools/messages inline/un-deduped rather than forcing
  it through the session-scoped tables — still a full row, just without
  dedup benefit.
- **Content-shape normalization:** a message's `content` can be
  represented as a plain string or as a single-item list of `{type:
  "text", text: ...}` — semantically identical, but byte-different.
  Confirmed in real data (session `e3a95486`, turn1 vs turn2's
  `messages[1]`). Hashing must normalize this shape first, or identical
  content gets spuriously flagged as changed.
- **`diagnostics.previous_message_id` is an unreliable sole mechanism**
  — verified as a genuine per-turn chain link when present (matches the
  prior turn's response id; explicit `null` on a session's first turn),
  but missing entirely (not null) on ~1/3 of sampled real turns, and also
  absent on the turn immediately following a compaction (see below). It
  is used only as a fast-path optimization; the content-hash
  longest-common-prefix fallback is the real mechanism and must not
  depend on it being present.
- **History divergence (`/compact`):** confirmed against real captured
  data (session `f0e70a23`) — a compaction event fully replaces the
  message history rather than editing or truncating it in place. Message
  count in that session went `946 → 946 → 2 → 948 → 2 → 950`; the "2"
  turns had `messages[1]` replaced with a synthesized
  `"This session is being continued from a previous conversation..."`
  summary, none of the original 946 messages present. `previous_message_id`
  was absent on that exact turn. The non-monotonic jump pattern
  (2 → 948, not 2 → growing-from-2) suggests possible concurrent/
  interleaved requests sharing one `session_id` around compaction — cause
  unconfirmed (no distinguishing sub-agent header found), flagged as an
  **open question**, not a blocker.
  **v1 handling regardless of cause:** when the longest-common-prefix
  fallback stops short of the full stored history (a mismatch found
  before reaching the end, not just new content beyond it), log at high
  severity with full context and store that turn's messages
  inline/degraded rather than corrupting or silently overwriting the
  append-only log. This intentionally sacrifices dedup benefit on
  post-compaction turns — exactly the long, expensive sessions this
  project most wants to shrink — but the logging gives real data to
  decide later whether a proper branch/supersede model is worth building.
- **Tool identity is by `name`, not array position** — deliberate:
  Anthropic's own cache-diagnostics documentation confirms tools can be
  reordered between turns without semantic change; keying by name means
  reordering never produces a spurious "new version."
  **System chunk identity is by array position** — the reverse tradeoff,
  based on only ~15 sessions of evidence that chunk order is stable. If
  chunk reordering (not just content change) ever turns out to happen,
  position-based identity would misfire as false "new version" noise.
  Flagged as a known limitation to monitor, not solved now.

## Testing

All integration and fault-injection tests run against a **dedicated
Postgres test container** (fresh schema/migrations applied per run), not
the shared dev/prod database — nothing in this test suite touches real
captured session data.

- **Parsing/completeness:** extra fields never raise; missing KEEP
  fields log at correct severity without raising; missing NICE fields
  log quietly or not at all.
- **Content normalization + hashing:** the string-vs-list-of-one-block
  regression case above; identical value → same hash → no new row;
  changed value → new row with correct `first_seen_turn`.
- **Message append logic:** fast path skips the scan when
  `previous_message_id` matches; fallback correctly finds the longest
  common prefix; a prefix that stops short of the full stored history is
  flagged as divergence, not silently merged.
- **Integration — replay a real captured session** (`e3a95486` turns
  1/2/5) through the full ingest path: `session_system_chunks`/
  `session_tool_versions` end up with one row each despite multiple
  turns referencing them; both reconstruction paths (full metadata,
  text-only) reproduce exactly the KEEP/NICE fields from the originals;
  total stored bytes for turn 5 are a small fraction of the original
  281KB.
- **Regression — the real `/compact` case** (`f0e70a23`'s 946→2
  collapse): replayed through the pipeline, must be detected as
  divergence, logged, and land in the degraded/inline fallback path.
- **Fault injection — "a turn always gets a row":** deliberately broken
  records (missing `session_id`, missing `usage`, malformed `system`
  array) must still produce a row, correct severity-tiered logs, and no
  500.
- **Idempotency:** the same `dedupe_key` delivered twice produces zero
  duplicate rows anywhere in the new tables, not just `raw_data`.

## Field Reference appendix — KEEP / NICE / DROP by section

Legend: **KEEP** (must persist) / **NICE** (persist if cheap, first to
cut under pressure) / **DROP** (not persisted going forward).

**Not observed in the 15-session sample, decided anyway:** `image`
content block NICE; `document` content block DROP (Claude Code reads
files via `Read`, not this native shape); `redacted_thinking` KEEP (still
billable tokens); `server_tool_use` DROP (Claude Code doesn't use
Anthropic's server-side tool mechanism); non-streaming `response.body`
shape KEEP (real, just rare).

**`request.headers`:** KEEP `X-Claude-Code-Session-Id`, `x-client-request-id`,
`X-Stainless-Retry-Count`, `Host` (future multi-vendor support). NICE
`anthropic-beta`, `User-Agent`, `anthropic-client-platform`/`-version`,
`Content-Length`. DROP everything else (static plumbing, redundant, or
account-wide state not caused by this turn).

**`request.body` scalars:** KEEP `model`. NICE `max_tokens`, `stream`.
DROP `temperature`, `stop_sequences`.

**`request.body.system`:** KEEP the content, deduped per-chunk (not
per-blob — one chunk changes every turn via an embedded billing header,
the rest are stable). DROP `system[].type`, all of `cache_control`.

**`request.body.messages`:** KEEP `role`, `content[].type`/`text`,
tool_use `id`/`name`/`input`, tool_result `tool_use_id`/`is_error`. NICE
`thinking`, `caller`, tool_result `content`. DROP `signature`,
`cache_control`.

**`request.body.tools`:** KEEP the roster + `name`, deduped per-tool (by
name, tolerant of reordering and mid-session growth). NICE `description`.
DROP `input_schema`, `eager_input_streaming`.

**`request.body.metadata`/`thinking`/`output_config`/`context_management`/
`diagnostics`:** KEEP `metadata.user_id.account_uuid`, `output_config.effort`,
`diagnostics.previous_message_id` (with the fallback caveat above). NICE
`thinking.type`, `output_config.format`, `context_management.edits`. DROP
`thinking.display`.

**`response` top-level + headers:** KEEP `status`, `request-id`,
`anthropic-organization-id`. NICE `is_stream`,
`anthropic-ratelimit-unified-*`. DROP `raw` (redundant with `sse_events`),
all CDN/transport headers.

**`response.sse_events`/`response.body`:** KEEP message `id`, `model`,
final reconstructed `content` (per the messages dispositions above),
`stop_reason`, `usage` (the single most important field in the schema),
`diagnostics.cache_miss_reason`. NICE `context_management.applied_edits`.
DROP static placeholders and raw streaming-reconstruction plumbing
(`content_block_start`/`_delta`/`_stop`, `ping`, `message_stop`) once
reconstructed into final content.

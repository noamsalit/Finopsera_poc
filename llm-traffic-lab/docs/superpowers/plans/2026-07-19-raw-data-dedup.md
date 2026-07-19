# `raw_data` Redundancy Elimination Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Replace `raw_data`'s per-turn verbatim JSON storage with real,
comparison-based deduplication of the `system`/`tools`/`messages` content
Claude Code resends on every turn, changing the live ingest write path
(`ingest-api/store.py`) itself.

**Architecture:** Four new pure/near-pure modules (`hashing.py`,
`models.py`, `sse_reconstruct.py`, `dedup.py`) plus a new Postgres schema
(`attribution/sql/004_dedup_schema.sql`), wired together by a rewritten
`store.ingest()`. Each new table's writes happen inside its own
`SAVEPOINT` so a failure in one never blocks the others — "a turn always
gets a row" is enforced structurally, not by convention.

**Tech Stack:** Python 3.12, psycopg3, Pydantic v2, pytest, Postgres 17
(via the existing `attribution/docker-compose.yml`).

## Global Constraints

- **Source of truth:** `llm-traffic-lab/docs/superpowers/specs/2026-07-19-raw-data-dedup-design.md`
  (fully approved, two rounds of review resolved). Every task below
  implements a specific section of it — do not deviate from its data
  model, algorithm, or field dispositions without checking back against it.
- **This is a POC.** Correctness and "a turn always gets a row, never
  silently dropped" are hard requirements. CPU/memory cost on the write
  path is explicitly NOT a concern — see the spec's accepted tradeoff.
  One deliberate simplification from this: **the `diagnostics.previous_message_id`
  fast path described in the spec's Ingest Algorithm step 7 is NOT
  implemented in this plan.** The longest-common-prefix (LCP) fallback
  alone is always used — it is fully sufficient for correctness (the spec
  calls it "the real mechanism," the fast path only an optimization), and
  implementing the fast path would require an additional schema field
  (a stored source message-id per assistant `session_messages` row) not
  in the approved data model. `previous_message_id` is still captured and
  stored in `request_meta` (KEEP tier) — just not used as a live
  optimization in this pass.
- **Out of scope, per the spec — do not implement:** backfilling existing
  `raw_data` rows, cross-session/global content-addressing, keeping
  `mitm-lab-admin` partner queries working against the old verbatim
  shape, byte-perfect reconstruction of DROP-tier fields, a
  branching/superseding model for history divergence.
- **Test convention, matching this repo's existing pattern** (`ingest-api/tests/test_store.py`,
  `attribution/tests/test_finops_readonly.py`): tests run against the
  real local Postgres from `attribution/docker-compose.yml`
  (`docker compose -f ../attribution/docker-compose.yml up -d`), not a
  mock. A `dsn`/`conn` fixture skips with a clear message if unreachable,
  and cleans up rows by a distinctive test session id before and after.
  This repo has no separate ephemeral-testcontainer tooling — don't
  introduce one; the local dev Postgres already serves this role and
  never touches the real deployed VM's captured data.
- **Migrations are applied manually**, matching `003_finops_readonly_and_admin_role.sql`'s
  established pattern (not auto-run — `docker-entrypoint-initdb.d` only
  fires on a fresh volume). Each task that needs the new schema assumes
  `004_dedup_schema.sql` has already been applied to the running dev
  Postgres (Task 1's own steps do this).
- **Hashing is SHA-256 over canonical JSON** (`json.dumps(..., sort_keys=True, separators=(",", ":"))`),
  applied to the Pydantic-model-validated (i.e. already KEEP/NICE-trimmed)
  representation of a value — never the raw untrimmed JSON. This is
  required, not incidental: since DROP-tier fields (e.g. `signature`,
  `cache_control`) aren't modeled fields, validating through Pydantic
  before hashing automatically strips them from both sides of every
  comparison. Hashing the raw untrimmed dict instead would make every
  hash comparison fail forever, since Claude Code's real resent history
  still includes those fields verbatim.

---

## File Structure

```
llm-traffic-lab/
  attribution/sql/
    004_dedup_schema.sql          NEW — schema migration (Task 1)
  ingest-api/
    hashing.py                    NEW — canonical JSON + SHA-256 + content-shape normalization (Task 2)
    models.py                     NEW — Pydantic models, parsing, completeness-check logging (Task 3)
    sse_reconstruct.py            NEW — SSE delta accumulation / non-stream normalization (Task 4)
    dedup.py                      NEW — per-session dedup: system chunks, tools, messages, orchestration (Tasks 5-8)
    store.py                      MODIFY — ingest() rewired to call the above (Task 9)
    requirements.txt              MODIFY — add pydantic (Task 3)
    tests/
      test_hashing.py             NEW (Task 2)
      test_models.py              NEW (Task 3)
      test_sse_reconstruct.py     NEW (Task 4)
      test_dedup.py               NEW (Tasks 5-8)
      test_store.py               MODIFY — extend with the spec's full Testing section (Task 10)
  HANDOVER.md                     MODIFY — status update (Task 11)
```

---

### Task 1: Schema migration

**Files:**
- Create: `attribution/sql/004_dedup_schema.sql`

**Interfaces:**
- Consumes: nothing from earlier tasks.
- Produces: the tables/columns every later task's Python code reads and
  writes — `raw_data.request_meta`/`response_meta`/`history_upto_pos`/`response_msg_pos`/`dedup_complete`,
  `session_system_chunks`, `session_tool_versions`, `raw_data_system_refs`,
  `raw_data_tool_refs`, `session_messages`. `token_counters` already
  exists (`attribution/sql/001_schema.sql`) — no schema change needed
  there, later tasks just start writing to it.

- [ ] **Step 1: Write the migration**

```sql
-- Raw data redundancy elimination. See
-- docs/superpowers/specs/2026-07-19-raw-data-dedup-design.md.

alter table raw_data alter column data drop not null;
alter table raw_data add column if not exists request_meta jsonb;
alter table raw_data add column if not exists response_meta jsonb;
alter table raw_data add column if not exists history_upto_pos int;
alter table raw_data add column if not exists response_msg_pos int;
alter table raw_data add column if not exists dedup_complete boolean not null default false;

create table if not exists session_system_chunks (
  id                bigserial primary key,
  session_id        text not null references sessions(session_id),
  chunk_slot        int not null,
  content_hash      text not null,
  content           jsonb not null,
  first_seen_raw_id bigint not null references raw_data(id),
  first_seen_at     timestamptz not null default now(),
  unique (session_id, chunk_slot, content_hash)
);

create table if not exists session_tool_versions (
  id                bigserial primary key,
  session_id        text not null references sessions(session_id),
  tool_name         text not null,
  content_hash      text not null,
  content           jsonb not null,
  first_seen_raw_id bigint not null references raw_data(id),
  first_seen_at     timestamptz not null default now(),
  unique (session_id, tool_name, content_hash)
);

create table if not exists raw_data_system_refs (
  raw_id       bigint not null references raw_data(id),
  session_id   text not null,
  chunk_slot   int not null,
  content_hash text not null,
  primary key (raw_id, chunk_slot),
  foreign key (session_id, chunk_slot, content_hash)
    references session_system_chunks (session_id, chunk_slot, content_hash)
);

create table if not exists raw_data_tool_refs (
  raw_id       bigint not null references raw_data(id),
  session_id   text not null,
  tool_name    text not null,
  content_hash text not null,
  primary key (raw_id, tool_name),
  foreign key (session_id, tool_name, content_hash)
    references session_tool_versions (session_id, tool_name, content_hash)
);

create table if not exists session_messages (
  id                bigserial primary key,
  session_id        text not null references sessions(session_id),
  position          int not null,
  role              text not null,
  content           jsonb not null,
  content_hash      text not null,
  first_seen_raw_id bigint not null references raw_data(id),
  unique (session_id, position)
);
create index if not exists session_messages_session on session_messages (session_id, position);
```

- [ ] **Step 2: Apply it to the local dev Postgres**

Run (from `llm-traffic-lab/`):
```bash
docker compose -f attribution/docker-compose.yml up -d
docker compose -f attribution/docker-compose.yml exec -T postgres \
  psql -U finops_admin -d finops < attribution/sql/004_dedup_schema.sql
```
Expected: a sequence of `ALTER TABLE`/`CREATE TABLE`/`CREATE INDEX`
confirmations, no errors.

- [ ] **Step 3: Verify the new shape**

Run: `docker compose -f attribution/docker-compose.yml exec -T postgres psql -U finops_admin -d finops -c "\d raw_data" -c "\d session_messages" -c "\d session_system_chunks" -c "\d session_tool_versions" -c "\d raw_data_system_refs" -c "\d raw_data_tool_refs"`
Expected: `raw_data.data` shows nullable; the five new tables show the
columns/constraints above, including both composite foreign keys on the
ref tables (confirms Task 1's fix for the review's unsatisfiable-FK
finding actually compiles).

- [ ] **Step 4: Commit**

```bash
git add attribution/sql/004_dedup_schema.sql
git commit -m "feat(attribution): add raw_data dedup schema (system chunks, tool versions, message log)"
```

---

### Task 2: `hashing.py` — canonical JSON, SHA-256, content-shape normalization

**Files:**
- Create: `ingest-api/hashing.py`
- Test: `ingest-api/tests/test_hashing.py`

**Interfaces:**
- Consumes: nothing (pure functions, no DB, no Pydantic dependency).
- Produces: `normalize_message_content(content) -> list[dict]`,
  `canonical_json(value) -> str`, `content_hash(value) -> str`. Tasks 3
  and 5-8 import and call these directly.

- [ ] **Step 1: Write the failing tests**

```python
# ingest-api/tests/test_hashing.py
import hashing


def test_content_hash_is_deterministic_regardless_of_key_order():
    a = hashing.content_hash({"type": "text", "text": "hello"})
    b = hashing.content_hash({"text": "hello", "type": "text"})
    assert a == b


def test_content_hash_differs_for_different_content():
    a = hashing.content_hash({"type": "text", "text": "hello"})
    b = hashing.content_hash({"type": "text", "text": "goodbye"})
    assert a != b


def test_normalize_message_content_string_form():
    assert hashing.normalize_message_content("hello") == [{"type": "text", "text": "hello"}]


def test_normalize_message_content_list_form_passthrough():
    blocks = [{"type": "text", "text": "hello"}]
    assert hashing.normalize_message_content(blocks) == blocks


def test_string_and_equivalent_block_list_hash_identically():
    # Regression case found against real captured data (session
    # e3a95486, turn1 vs turn2's messages[1]): the same logical message
    # arrives as a plain string in one turn and a single-item block list
    # in another. Both must normalize to the same hash.
    as_string = hashing.normalize_message_content("hello")
    as_list = hashing.normalize_message_content([{"type": "text", "text": "hello"}])
    assert hashing.content_hash(as_string) == hashing.content_hash(as_list)
```

- [ ] **Step 2: Run to verify failure**

Run: `cd ingest-api && python -m pytest tests/test_hashing.py -v`
Expected: FAIL — `ModuleNotFoundError: No module named 'hashing'`

- [ ] **Step 3: Implement**

```python
# ingest-api/hashing.py
"""Canonical-JSON hashing shared by every dedup mechanism (system
chunks, tool versions, messages). See
docs/superpowers/specs/2026-07-19-raw-data-dedup-design.md.

Callers must hash the Pydantic-model-validated (KEEP/NICE-trimmed) form
of a value, not the raw untrimmed JSON -- see this plan's Global
Constraints for why."""
from __future__ import annotations

import hashlib
import json
from typing import Any


def normalize_message_content(content: Any):
    """A message's `content` can arrive as a plain string or as an
    equivalent single-item list of {"type": "text", "text": ...} blocks
    -- same meaning, different bytes (confirmed against real captured
    data). Normalize both to the list form before hashing."""
    if isinstance(content, str):
        return [{"type": "text", "text": content}]
    return content


def canonical_json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


def content_hash(value: Any) -> str:
    return hashlib.sha256(canonical_json(value).encode("utf-8")).hexdigest()
```

- [ ] **Step 4: Run to verify pass**

Run: `cd ingest-api && python -m pytest tests/test_hashing.py -v`
Expected: 5 passed

- [ ] **Step 5: Commit**

```bash
git add ingest-api/hashing.py ingest-api/tests/test_hashing.py
git commit -m "feat(ingest-api): add canonical hashing + content-shape normalization"
```

---

### Task 3: `models.py` — Pydantic models, parsing, completeness-check logging

**Files:**
- Create: `ingest-api/models.py`
- Modify: `ingest-api/requirements.txt`
- Test: `ingest-api/tests/test_models.py`

**Interfaces:**
- Consumes: `hashing.normalize_message_content` (Task 2).
- Produces: `parse_record(rec: dict, log_fn) -> dict` returning
  `{"request_meta": dict, "response_meta": dict, "system_chunks": [dict],
  "tools": [dict], "messages": [dict]}` (all already KEEP/NICE-trimmed
  and `.model_dump(exclude_none=True)`-ed); `validate_usage(usage_raw: dict | None, log_fn) -> dict`;
  `trim_content_blocks(content) -> list[dict]` (public — Task 9 also
  applies this directly to the reconstructed *response* content before
  storing it, so both sides of every future round-trip comparison are
  trimmed identically; see that function's docstring).
  `log_fn` signature throughout: `log_fn(severity: str, message: str) -> None`.
  Task 9 wires `log_fn` to the existing `log_event()` in `store.py`.

- [ ] **Step 1: Add the dependency**

Edit `ingest-api/requirements.txt`, add a line:
```
pydantic>=2.0
```
(matches the version already used in `attribution/workers/requirements.txt`)

- [ ] **Step 2: Write the failing tests**

```python
# ingest-api/tests/test_models.py
import models


def test_parse_record_extracts_request_meta():
    rec = {
        "request": {
            "host": "api.anthropic.com",
            "headers": {"X-Stainless-Retry-Count": "0", "Content-Length": "100"},
            "body": {
                "model": "claude-sonnet-5",
                "max_tokens": 1024,
                "stream": True,
                "output_config": {"effort": "high"},
                "diagnostics": {"previous_message_id": "msg_prev"},
                "system": [],
                "tools": [],
                "messages": [],
            },
        },
        "response": {"status": 200},
    }
    parsed = models.parse_record(rec, log_fn=lambda sev, msg: None)
    assert parsed["request_meta"]["model"] == "claude-sonnet-5"
    assert parsed["request_meta"]["max_tokens"] == 1024
    assert parsed["request_meta"]["output_config_effort"] == "high"
    assert parsed["request_meta"]["previous_message_id"] == "msg_prev"
    assert parsed["response_meta"]["status"] == 200


def test_parse_record_header_lookup_is_case_insensitive():
    # Real captured headers vary in casing across the same field (e.g.
    # X-Stainless-Retry-Count vs x-stainless-retry-count) -- a
    # case-sensitive .get() would silently return None on real data.
    rec = {
        "request": {
            "headers": {"x-stainless-retry-count": "2", "content-length": "500"},
            "body": {"model": "m", "system": [], "tools": [], "messages": []},
        },
        "response": {"status": 200},
    }
    parsed = models.parse_record(rec, log_fn=lambda sev, msg: None)
    assert parsed["request_meta"]["retry_count"] == 2
    assert parsed["request_meta"]["content_length"] == 500


def test_parse_record_extracts_system_chunks_and_tools():
    rec = {
        "request": {
            "body": {
                "model": "m",
                "system": [{"type": "text", "text": "hello", "cache_control": {"type": "ephemeral"}}],
                "tools": [{"name": "Bash", "description": "runs bash", "input_schema": {"big": "schema"}}],
                "messages": [],
            }
        },
        "response": {"status": 200},
    }
    parsed = models.parse_record(rec, log_fn=lambda sev, msg: None)
    assert parsed["system_chunks"] == [{"type": "text", "text": "hello"}]
    assert parsed["tools"] == [{"name": "Bash", "description": "runs bash"}]


def test_parse_record_normalizes_and_trims_messages():
    rec = {
        "request": {
            "body": {
                "model": "m",
                "system": [],
                "tools": [],
                "messages": [
                    {"role": "user", "content": "hello"},
                    {"role": "assistant", "content": [
                        {"type": "tool_use", "id": "t1", "name": "Bash", "input": {"command": "ls"}},
                        {"type": "thinking", "thinking": "...", "signature": "SHOULD_BE_DROPPED"},
                    ]},
                ],
            }
        },
        "response": {"status": 200},
    }
    parsed = models.parse_record(rec, log_fn=lambda sev, msg: None)
    assert parsed["messages"][0]["content"] == [{"type": "text", "text": "hello"}]
    assert parsed["messages"][1]["content"][0] == {"type": "tool_use", "id": "t1", "name": "Bash", "input": {"command": "ls"}}
    assert "signature" not in parsed["messages"][1]["content"][1]


def test_parse_record_never_raises_on_missing_fields():
    parsed = models.parse_record({}, log_fn=lambda sev, msg: None)
    assert parsed["request_meta"] == {}
    assert parsed["system_chunks"] == []


def test_completeness_check_logs_missing_keep_field_as_warning():
    logged = []
    models.parse_record(
        {"request": {"body": {}}, "response": {"status": 200}},
        log_fn=lambda sev, msg: logged.append((sev, msg)),
    )
    assert ("WARNING", "RequestMeta.model missing (KEEP-tier field)") in logged


def test_validate_usage_logs_missing_field_as_error():
    logged = []
    result = models.validate_usage(None, log_fn=lambda sev, msg: logged.append((sev, msg)))
    assert result == {}
    assert ("ERROR", "Usage.input_tokens missing (KEEP-tier field)") in logged


def test_validate_usage_extracts_thinking_tokens_from_nested_details():
    result = models.validate_usage(
        {"input_tokens": 2, "output_tokens": 543,
         "cache_read_input_tokens": 100, "cache_creation_input_tokens": 0,
         "output_tokens_details": {"thinking_tokens": 200}},
        log_fn=lambda sev, msg: None,
    )
    assert result["thinking_tokens"] == 200
    assert result["output_tokens"] == 543
```

- [ ] **Step 3: Run to verify failure**

Run: `cd ingest-api && pip install -r requirements.txt && python -m pytest tests/test_models.py -v`
Expected: FAIL — `ModuleNotFoundError: No module named 'models'`

- [ ] **Step 4: Implement**

```python
# ingest-api/models.py
"""Pydantic models for the KEEP/NICE fields captured per turn, plus the
severity-tiered completeness-check logging described in
docs/superpowers/specs/2026-07-19-raw-data-dedup-design.md. Every field
is Optional -- parsing must never raise just because a field is
missing or of an unexpected shape; only a genuinely malformed top-level
payload (not a dict at all) would fail, and callers are expected to
have already handled that upstream (see server.py's _valid_shape)."""
from __future__ import annotations

from typing import Any, Optional

from pydantic import BaseModel, ConfigDict

import hashing


class ContentBlock(BaseModel):
    """One message content block. `type` distinguishes
    text/thinking/tool_use/tool_result; fields irrelevant to a given
    type are simply None. Deliberately NOT a strict Pydantic
    discriminated union -- an unrecognized `type` (e.g. `image`/`document`,
    NICE/DROP per the design) must still parse rather than fail the
    whole message. `signature` and `cache_control` are DROP-tier and
    intentionally have no field here at all -- that absence is what
    makes hashing this model's dumped output equivalent to Claude
    Code's real resent history for comparison purposes (see Global
    Constraints)."""
    model_config = ConfigDict(extra="ignore")

    type: Optional[str] = None
    text: Optional[str] = None                  # type == "text"
    thinking: Optional[str] = None               # type == "thinking" (NICE)
    id: Optional[str] = None                     # type == "tool_use"
    name: Optional[str] = None                   # type == "tool_use"
    input: Optional[dict] = None                 # type == "tool_use"
    tool_use_id: Optional[str] = None            # type == "tool_result"
    content: Optional[Any] = None                # type == "tool_result" (NICE)
    is_error: Optional[bool] = None              # type == "tool_result"


class Message(BaseModel):
    model_config = ConfigDict(extra="ignore")

    role: Optional[str] = None
    content: Optional[Any] = None


class SystemChunk(BaseModel):
    model_config = ConfigDict(extra="ignore")

    type: Optional[str] = None
    text: Optional[str] = None


class ToolDef(BaseModel):
    model_config = ConfigDict(extra="ignore")

    name: Optional[str] = None
    description: Optional[str] = None


class Usage(BaseModel):
    model_config = ConfigDict(extra="ignore")

    input_tokens: Optional[int] = None
    output_tokens: Optional[int] = None
    cache_read_input_tokens: Optional[int] = None
    cache_creation_input_tokens: Optional[int] = None
    output_tokens_details: Optional[dict] = None


class RequestMeta(BaseModel):
    model_config = ConfigDict(extra="ignore")

    model: Optional[str] = None
    max_tokens: Optional[int] = None
    stream: Optional[bool] = None
    output_config_effort: Optional[str] = None
    context_management_edits: Optional[Any] = None
    previous_message_id: Optional[str] = None
    retry_count: Optional[int] = None
    content_length: Optional[int] = None
    host: Optional[str] = None


class ResponseMeta(BaseModel):
    model_config = ConfigDict(extra="ignore")

    status: Optional[int] = None


KEEP_FIELDS = {
    "RequestMeta": ["model"],
    "ResponseMeta": ["status"],
    "Usage": ["input_tokens", "output_tokens", "cache_read_input_tokens", "cache_creation_input_tokens"],
}


def check_completeness(model_name: str, instance: BaseModel, log_fn) -> None:
    """Logs any KEEP-tier field that came back None. NICE-tier fields are
    intentionally excluded here -- missing NICE data doesn't warrant a
    log per the design."""
    severity = "ERROR" if model_name == "Usage" else "WARNING"
    for field in KEEP_FIELDS.get(model_name, []):
        if getattr(instance, field, None) is None:
            log_fn(severity, f"{model_name}.{field} missing (KEEP-tier field)")


def _header_get(headers: dict, name: str):
    """Case-insensitive header lookup -- captured header casing varies
    across real traffic (confirmed against real captures during design
    review: `X-Claude-Code-Session-Id`, `x-client-request-id`, and
    `X-Stainless-Retry-Count` all appear with different casing
    conventions on the same record). A plain `.get(name)` would silently
    return None on real data even though the header is present. Mirrors
    store.py's own `header_get` -- duplicated locally rather than
    imported to avoid a models.py <-> store.py circular import."""
    if not headers:
        return None
    low = name.lower()
    for k, v in headers.items():
        if k.lower() == low:
            return v
    return None


def _int_or_none(value):
    try:
        return int(value) if value is not None else None
    except (TypeError, ValueError):
        return None


def trim_content_blocks(content: Any) -> Any:
    """Normalizes (string vs. single-block-list) and KEEP/NICE-trims a
    message's content. Public because store.py must apply this exact
    same trimming to the RECONSTRUCTED RESPONSE content too, before it's
    hashed/stored -- otherwise the response as we store it and the same
    message as Claude Code resends it next turn (already trimmed the
    same way via parse_record) would carry different fields (e.g. an
    untrimmed `signature`) and never hash-match, breaking the append-only
    model's core assumption. See Task 9's round-trip-safe wiring."""
    normalized = hashing.normalize_message_content(content)
    if not isinstance(normalized, list):
        return normalized
    return [ContentBlock.model_validate(b or {}).model_dump(exclude_none=True) for b in normalized]


def parse_record(rec: dict, log_fn) -> dict:
    """Parses a raw captured record into the KEEP/NICE-trimmed shapes
    this design persists. Never raises. Returns a dict:
    {"request_meta": dict, "response_meta": dict, "system_chunks": [dict],
    "tools": [dict], "messages": [dict]}."""
    req = rec.get("request") or {}
    req_body = req.get("body") or {}
    req_headers = req.get("headers") or {}

    request_meta_raw = {
        "model": req_body.get("model"),
        "max_tokens": req_body.get("max_tokens"),
        "stream": req_body.get("stream"),
        "output_config_effort": (req_body.get("output_config") or {}).get("effort"),
        "context_management_edits": (req_body.get("context_management") or {}).get("edits"),
        "previous_message_id": (req_body.get("diagnostics") or {}).get("previous_message_id"),
        "retry_count": _int_or_none(_header_get(req_headers, "X-Stainless-Retry-Count")),
        "content_length": _int_or_none(_header_get(req_headers, "Content-Length")),
        "host": req.get("host"),
    }
    request_meta = RequestMeta.model_validate(request_meta_raw)
    check_completeness("RequestMeta", request_meta, log_fn)

    resp = rec.get("response") or {}
    response_meta = ResponseMeta.model_validate({"status": resp.get("status")})
    check_completeness("ResponseMeta", response_meta, log_fn)

    system_chunks = [
        SystemChunk.model_validate(chunk or {}).model_dump(exclude_none=True)
        for chunk in (req_body.get("system") or [])
    ]
    tools = [
        ToolDef.model_validate(tool or {}).model_dump(exclude_none=True)
        for tool in (req_body.get("tools") or [])
    ]
    messages = [
        Message.model_validate({
            "role": msg.get("role"),
            "content": trim_content_blocks(msg.get("content")),
        }).model_dump(exclude_none=True)
        for msg in (req_body.get("messages") or [])
    ]

    return {
        "request_meta": request_meta.model_dump(exclude_none=True),
        "response_meta": response_meta.model_dump(exclude_none=True),
        "system_chunks": system_chunks,
        "tools": tools,
        "messages": messages,
    }


def validate_usage(usage_raw: Optional[dict], log_fn) -> dict:
    usage = Usage.model_validate(usage_raw or {})
    check_completeness("Usage", usage, log_fn)
    dumped = usage.model_dump(exclude_none=True)
    details = dumped.pop("output_tokens_details", None)
    if details:
        dumped["thinking_tokens"] = details.get("thinking_tokens")
    return dumped
```

- [ ] **Step 5: Run to verify pass**

Run: `cd ingest-api && python -m pytest tests/test_models.py -v`
Expected: 8 passed

- [ ] **Step 6: Commit**

```bash
git add ingest-api/models.py ingest-api/requirements.txt ingest-api/tests/test_models.py
git commit -m "feat(ingest-api): add Pydantic parsing layer with severity-tiered completeness logging"
```

---

### Task 4: `sse_reconstruct.py` — normalize streaming and non-streaming responses

**Files:**
- Create: `ingest-api/sse_reconstruct.py`
- Test: `ingest-api/tests/test_sse_reconstruct.py`

**Interfaces:**
- Consumes: nothing (pure function, operates on the raw `response` dict
  from a captured record).
- Produces: `reconstruct_response(response: dict) -> dict` returning
  `{"id": str|None, "model": str|None, "content": [dict], "stop_reason": str|None,
  "usage": dict|None, "diagnostics": Any|None}`. Task 9 passes
  `reconstructed["content"]` into `dedup.append_response_message` and
  `reconstructed["usage"]` into `models.validate_usage`.

- [ ] **Step 1: Write the failing tests**

```python
# ingest-api/tests/test_sse_reconstruct.py
import sse_reconstruct


def test_reconstructs_non_streaming_body():
    response = {
        "body": {
            "id": "msg_1", "model": "claude-sonnet-5",
            "content": [{"type": "text", "text": "hi"}],
            "stop_reason": "end_turn",
            "usage": {"input_tokens": 5, "output_tokens": 2},
        }
    }
    result = sse_reconstruct.reconstruct_response(response)
    assert result["id"] == "msg_1"
    assert result["model"] == "claude-sonnet-5"
    assert result["content"] == [{"type": "text", "text": "hi"}]
    assert result["stop_reason"] == "end_turn"
    assert result["usage"] == {"input_tokens": 5, "output_tokens": 2}


def test_reconstructs_streaming_text_response():
    response = {
        "sse_events": [
            {"event": "message_start", "data": {"type": "message_start",
             "message": {"id": "msg_2", "model": "claude-sonnet-5", "diagnostics": None}}},
            {"event": "content_block_start", "data": {"index": 0,
             "content_block": {"type": "text", "text": ""}}},
            {"event": "content_block_delta", "data": {"index": 0,
             "delta": {"type": "text_delta", "text": "hel"}}},
            {"event": "content_block_delta", "data": {"index": 0,
             "delta": {"type": "text_delta", "text": "lo"}}},
            {"event": "content_block_stop", "data": {"index": 0}},
            {"event": "message_delta", "data": {"type": "message_delta",
             "delta": {"stop_reason": "end_turn"},
             "usage": {"input_tokens": 5, "output_tokens": 2}}},
            {"event": "message_stop", "data": {"type": "message_stop"}},
        ]
    }
    result = sse_reconstruct.reconstruct_response(response)
    assert result["id"] == "msg_2"
    assert result["model"] == "claude-sonnet-5"
    assert result["content"] == [{"type": "text", "text": "hello"}]
    assert result["stop_reason"] == "end_turn"
    assert result["usage"] == {"input_tokens": 5, "output_tokens": 2}


def test_reconstructs_streaming_tool_use_with_input_json_delta():
    response = {
        "sse_events": [
            {"event": "message_start", "data": {"message": {"id": "msg_3", "model": "m"}}},
            {"event": "content_block_start", "data": {"index": 0,
             "content_block": {"type": "tool_use", "id": "t1", "name": "Bash", "input": {}}}},
            {"event": "content_block_delta", "data": {"index": 0,
             "delta": {"type": "input_json_delta", "partial_json": '{"command"'}}},
            {"event": "content_block_delta", "data": {"index": 0,
             "delta": {"type": "input_json_delta", "partial_json": ': "ls"}'}}},
            {"event": "content_block_stop", "data": {"index": 0}},
            {"event": "message_delta", "data": {"delta": {"stop_reason": "tool_use"}, "usage": {}}},
        ]
    }
    result = sse_reconstruct.reconstruct_response(response)
    assert result["content"] == [{"type": "tool_use", "id": "t1", "name": "Bash", "input": {"command": "ls"}}]


def test_reconstructs_streaming_thinking_with_signature():
    response = {
        "sse_events": [
            {"event": "message_start", "data": {"message": {"id": "msg_4", "model": "m"}}},
            {"event": "content_block_start", "data": {"index": 0,
             "content_block": {"type": "thinking", "thinking": "", "signature": ""}}},
            {"event": "content_block_delta", "data": {"index": 0,
             "delta": {"type": "thinking_delta", "thinking": "reasoning..."}}},
            {"event": "content_block_delta", "data": {"index": 0,
             "delta": {"type": "signature_delta", "signature": "abc123"}}},
            {"event": "content_block_stop", "data": {"index": 0}},
            {"event": "message_delta", "data": {"delta": {"stop_reason": "end_turn"}, "usage": {}}},
        ]
    }
    result = sse_reconstruct.reconstruct_response(response)
    # signature is kept at this layer (raw fidelity) -- Task 3's ContentBlock
    # model is what strips it later, not this reconstruction step. Keeping
    # the two concerns (SSE accumulation vs. KEEP/NICE trimming) separate.
    assert result["content"][0]["thinking"] == "reasoning..."
    assert result["content"][0]["signature"] == "abc123"


def test_reconstructs_empty_response_gracefully():
    assert sse_reconstruct.reconstruct_response({}) == {
        "id": None, "model": None, "content": [], "stop_reason": None,
        "usage": None, "diagnostics": None,
    }
```

- [ ] **Step 2: Run to verify failure**

Run: `cd ingest-api && python -m pytest tests/test_sse_reconstruct.py -v`
Expected: FAIL — `ModuleNotFoundError: No module named 'sse_reconstruct'`

- [ ] **Step 3: Implement**

```python
# ingest-api/sse_reconstruct.py
"""Reconstructs a final Messages-API response from either shape
Anthropic sends: a single non-streaming body, or a stream of SSE events
that must be accumulated per content-block index. See
docs/superpowers/specs/2026-07-19-raw-data-dedup-design.md step 1 and
attribution/docs/specs/06-tool-use-fingerprint.md (the tool_use-specific
accumulation this generalizes to every block type).

Deliberately does NOT strip DROP-tier fields (e.g. `signature`) -- that
trimming is models.py's ContentBlock's job, kept as a separate concern
from SSE-delta accumulation."""
from __future__ import annotations

import json


def reconstruct_response(response: dict) -> dict:
    if response.get("sse_events"):
        return _reconstruct_from_sse(response["sse_events"])
    body = response.get("body") or {}
    return {
        "id": body.get("id"),
        "model": body.get("model"),
        "content": body.get("content") or [],
        "stop_reason": body.get("stop_reason"),
        "usage": body.get("usage"),
        "diagnostics": body.get("diagnostics"),
    }


def _reconstruct_from_sse(events: list) -> dict:
    message_id = None
    model = None
    stop_reason = None
    usage = None
    diagnostics = None
    blocks: dict[int, dict] = {}
    partial_json: dict[int, str] = {}

    for event in events:
        data = event.get("data") or {}
        etype = event.get("event")

        if etype == "message_start":
            message = data.get("message") or {}
            message_id = message.get("id")
            model = message.get("model")
            diagnostics = message.get("diagnostics")
        elif etype == "content_block_start":
            idx = data["index"]
            blocks[idx] = dict(data.get("content_block") or {})
        elif etype == "content_block_delta":
            idx = data["index"]
            delta = data.get("delta") or {}
            dtype = delta.get("type")
            if dtype == "text_delta":
                blocks[idx]["text"] = blocks[idx].get("text", "") + delta.get("text", "")
            elif dtype == "thinking_delta":
                blocks[idx]["thinking"] = blocks[idx].get("thinking", "") + delta.get("thinking", "")
            elif dtype == "signature_delta":
                blocks[idx]["signature"] = blocks[idx].get("signature", "") + delta.get("signature", "")
            elif dtype == "input_json_delta":
                partial_json[idx] = partial_json.get(idx, "") + delta.get("partial_json", "")
        elif etype == "message_delta":
            delta = data.get("delta") or {}
            if "stop_reason" in delta:
                stop_reason = delta["stop_reason"]
            if data.get("usage") is not None:
                usage = data["usage"]
            if diagnostics is None:
                diagnostics = data.get("diagnostics")

    for idx, raw in partial_json.items():
        blocks[idx]["input"] = json.loads(raw) if raw else {}

    content = [blocks[i] for i in sorted(blocks.keys())]

    return {
        "id": message_id,
        "model": model,
        "content": content,
        "stop_reason": stop_reason,
        "usage": usage,
        "diagnostics": diagnostics,
    }
```

- [ ] **Step 4: Run to verify pass**

Run: `cd ingest-api && python -m pytest tests/test_sse_reconstruct.py -v`
Expected: 5 passed

- [ ] **Step 5: Commit**

```bash
git add ingest-api/sse_reconstruct.py ingest-api/tests/test_sse_reconstruct.py
git commit -m "feat(ingest-api): add SSE/non-stream response reconstruction"
```

---

### Task 5: `dedup.py` — system chunk dedup

**Files:**
- Create: `ingest-api/dedup.py`
- Test: `ingest-api/tests/test_dedup.py`

**Interfaces:**
- Consumes: `hashing.content_hash` (Task 2). Requires the Task 1 schema
  applied to the local dev Postgres.
- Produces: `upsert_system_chunks(cur, session_id: str, raw_id: int, system_chunks: list[dict]) -> None`.
  Tasks 6-8 add more functions to this same file.

- [ ] **Step 1: Write the failing tests**

```python
# ingest-api/tests/test_dedup.py
import psycopg
import pytest
from psycopg.types.json import Jsonb

import dedup

DSN = "host=localhost port=5432 dbname=finops user=finops_admin password=finops_admin_dev connect_timeout=3"
SESSION = "TEST-SESSION-DEDUP"


def _cleanup(conn):
    with conn.cursor() as cur:
        cur.execute("delete from session_messages where session_id=%s", (SESSION,))
        cur.execute("delete from raw_data_tool_refs where session_id=%s", (SESSION,))
        cur.execute("delete from raw_data_system_refs where session_id=%s", (SESSION,))
        cur.execute("delete from session_tool_versions where session_id=%s", (SESSION,))
        cur.execute("delete from session_system_chunks where session_id=%s", (SESSION,))
        cur.execute("delete from token_counters where session_id=%s", (SESSION,))
        cur.execute("delete from raw_data where session_id=%s", (SESSION,))
        cur.execute("delete from sessions where session_id=%s", (SESSION,))
    conn.commit()


@pytest.fixture()
def conn():
    try:
        c = psycopg.connect(DSN)
    except Exception:
        pytest.skip("Postgres not reachable as finops_admin on localhost:5432 "
                     "(docker compose -f ../attribution/docker-compose.yml up -d, "
                     "attribution/sql/004_dedup_schema.sql applied)")
    _cleanup(c)
    yield c
    _cleanup(c)
    c.close()


def _insert_raw_stub(conn, dedupe_key):
    with conn.cursor() as cur:
        cur.execute(
            "insert into sessions (session_id) values (%s) on conflict (session_id) do nothing",
            (SESSION,),
        )
        cur.execute(
            "insert into raw_data (dedupe_key, session_id, request_meta, response_meta) "
            "values (%s, %s, %s, %s) returning id",
            (dedupe_key, SESSION, Jsonb({}), Jsonb({})),
        )
        raw_id = cur.fetchone()[0]
    conn.commit()
    return raw_id


def test_upsert_system_chunks_inserts_new_values_once(conn):
    raw_id = _insert_raw_stub(conn, "dk-1")
    chunks = [{"type": "text", "text": "static instructions"}]
    with conn.cursor() as cur:
        dedup.upsert_system_chunks(cur, SESSION, raw_id, chunks)
    conn.commit()
    with conn.cursor() as cur:
        cur.execute("select count(*) from session_system_chunks where session_id=%s", (SESSION,))
        assert cur.fetchone()[0] == 1
        cur.execute("select count(*) from raw_data_system_refs where raw_id=%s", (raw_id,))
        assert cur.fetchone()[0] == 1


def test_upsert_system_chunks_reuses_identical_value_across_turns(conn):
    raw_id_1 = _insert_raw_stub(conn, "dk-2a")
    raw_id_2 = _insert_raw_stub(conn, "dk-2b")
    chunks = [{"type": "text", "text": "static instructions"}]
    with conn.cursor() as cur:
        dedup.upsert_system_chunks(cur, SESSION, raw_id_1, chunks)
    conn.commit()
    with conn.cursor() as cur:
        dedup.upsert_system_chunks(cur, SESSION, raw_id_2, chunks)
    conn.commit()
    with conn.cursor() as cur:
        # one value row despite two turns referencing it
        cur.execute("select count(*) from session_system_chunks where session_id=%s", (SESSION,))
        assert cur.fetchone()[0] == 1
        cur.execute("select count(*) from raw_data_system_refs where session_id=%s", (SESSION,))
        assert cur.fetchone()[0] == 2


def test_upsert_system_chunks_detects_a_real_change(conn):
    raw_id_1 = _insert_raw_stub(conn, "dk-3a")
    raw_id_2 = _insert_raw_stub(conn, "dk-3b")
    with conn.cursor() as cur:
        dedup.upsert_system_chunks(cur, SESSION, raw_id_1, [{"type": "text", "text": "v1"}])
    conn.commit()
    with conn.cursor() as cur:
        dedup.upsert_system_chunks(cur, SESSION, raw_id_2, [{"type": "text", "text": "v2"}])
    conn.commit()
    with conn.cursor() as cur:
        cur.execute("select count(*) from session_system_chunks where session_id=%s", (SESSION,))
        assert cur.fetchone()[0] == 2  # both values preserved, not overwritten
```

- [ ] **Step 2: Run to verify failure**

Run: `cd ingest-api && python -m pytest tests/test_dedup.py -v`
Expected: FAIL — `ModuleNotFoundError: No module named 'dedup'`
(If it instead skips with "Postgres not reachable," run
`docker compose -f ../attribution/docker-compose.yml up -d` first.)

- [ ] **Step 3: Implement**

```python
# ingest-api/dedup.py
"""Per-session dedup mechanism for system[] chunks, tools[] versions,
and the append-only message log. See
docs/superpowers/specs/2026-07-19-raw-data-dedup-design.md."""
from __future__ import annotations

from psycopg.types.json import Jsonb

import hashing


def upsert_system_chunks(cur, session_id: str, raw_id: int, system_chunks: list) -> None:
    """system_chunks: list of already KEEP/NICE-trimmed {"type", "text"}
    dicts (see models.parse_record), one per position in the original
    system[] array -- position IS the identity (chunk_slot), per the
    design's Edge Cases. For each: reuse the value row if this exact
    content was already seen at this slot for this session, otherwise
    insert a new one; always record a per-turn ref."""
    for slot, chunk in enumerate(system_chunks):
        h = hashing.content_hash(chunk)
        cur.execute(
            """
            insert into session_system_chunks
              (session_id, chunk_slot, content_hash, content, first_seen_raw_id)
            values (%s, %s, %s, %s, %s)
            on conflict (session_id, chunk_slot, content_hash) do nothing
            """,
            (session_id, slot, h, Jsonb(chunk), raw_id),
        )
        cur.execute(
            """
            insert into raw_data_system_refs (raw_id, session_id, chunk_slot, content_hash)
            values (%s, %s, %s, %s)
            on conflict (raw_id, chunk_slot) do nothing
            """,
            (raw_id, session_id, slot, h),
        )
```

- [ ] **Step 4: Run to verify pass**

Run: `cd ingest-api && python -m pytest tests/test_dedup.py -v`
Expected: 3 passed

- [ ] **Step 5: Commit**

```bash
git add ingest-api/dedup.py ingest-api/tests/test_dedup.py
git commit -m "feat(ingest-api): dedup system[] chunks per-session, per-slot"
```

---

### Task 6: `dedup.py` — tool version dedup

**Files:**
- Modify: `ingest-api/dedup.py`
- Modify: `ingest-api/tests/test_dedup.py`

**Interfaces:**
- Consumes: same as Task 5.
- Produces: `upsert_tool_versions(cur, session_id: str, raw_id: int, tools: list[dict]) -> None`.

- [ ] **Step 1: Write the failing tests**

Append to `ingest-api/tests/test_dedup.py`:

```python
def test_upsert_tool_versions_inserts_new_values_once(conn):
    raw_id = _insert_raw_stub(conn, "dk-4")
    tools = [{"name": "Bash", "description": "runs bash"}]
    with conn.cursor() as cur:
        dedup.upsert_tool_versions(cur, SESSION, raw_id, tools)
    conn.commit()
    with conn.cursor() as cur:
        cur.execute("select count(*) from session_tool_versions where session_id=%s", (SESSION,))
        assert cur.fetchone()[0] == 1
        cur.execute("select count(*) from raw_data_tool_refs where raw_id=%s", (raw_id,))
        assert cur.fetchone()[0] == 1


def test_upsert_tool_versions_reuses_identical_value_across_turns(conn):
    raw_id_1 = _insert_raw_stub(conn, "dk-5a")
    raw_id_2 = _insert_raw_stub(conn, "dk-5b")
    tools = [{"name": "Bash", "description": "runs bash"}]
    with conn.cursor() as cur:
        dedup.upsert_tool_versions(cur, SESSION, raw_id_1, tools)
    conn.commit()
    with conn.cursor() as cur:
        dedup.upsert_tool_versions(cur, SESSION, raw_id_2, tools)
    conn.commit()
    with conn.cursor() as cur:
        cur.execute("select count(*) from session_tool_versions where session_id=%s", (SESSION,))
        assert cur.fetchone()[0] == 1


def test_upsert_tool_versions_tolerant_of_reordering(conn):
    # Anthropic's own docs confirm tools can be reordered between turns
    # without semantic change -- keying by name (not array position)
    # must mean reordering never produces a spurious "new version."
    raw_id_1 = _insert_raw_stub(conn, "dk-6a")
    raw_id_2 = _insert_raw_stub(conn, "dk-6b")
    with conn.cursor() as cur:
        dedup.upsert_tool_versions(cur, SESSION, raw_id_1,
            [{"name": "Bash", "description": "b"}, {"name": "Read", "description": "r"}])
    conn.commit()
    with conn.cursor() as cur:
        dedup.upsert_tool_versions(cur, SESSION, raw_id_2,
            [{"name": "Read", "description": "r"}, {"name": "Bash", "description": "b"}])
    conn.commit()
    with conn.cursor() as cur:
        cur.execute("select count(*) from session_tool_versions where session_id=%s", (SESSION,))
        assert cur.fetchone()[0] == 2  # not 4 -- reordering didn't create duplicates
```

- [ ] **Step 2: Run to verify failure**

Run: `cd ingest-api && python -m pytest tests/test_dedup.py -v`
Expected: 3 new FAILs — `AttributeError: module 'dedup' has no attribute 'upsert_tool_versions'`

- [ ] **Step 3: Implement**

Add to `ingest-api/dedup.py`:

```python
def upsert_tool_versions(cur, session_id: str, raw_id: int, tools: list) -> None:
    """tools: list of already-trimmed {"name", "description"} dicts.
    Identity is `name`, not array position -- tools are documented to be
    reorderable between turns without semantic change."""
    for tool in tools:
        name = tool.get("name")
        if not name:
            continue
        h = hashing.content_hash(tool)
        cur.execute(
            """
            insert into session_tool_versions
              (session_id, tool_name, content_hash, content, first_seen_raw_id)
            values (%s, %s, %s, %s, %s)
            on conflict (session_id, tool_name, content_hash) do nothing
            """,
            (session_id, name, h, Jsonb(tool), raw_id),
        )
        cur.execute(
            """
            insert into raw_data_tool_refs (raw_id, session_id, tool_name, content_hash)
            values (%s, %s, %s, %s)
            on conflict (raw_id, tool_name) do nothing
            """,
            (raw_id, session_id, name, h),
        )
```

- [ ] **Step 4: Run to verify pass**

Run: `cd ingest-api && python -m pytest tests/test_dedup.py -v`
Expected: 6 passed

- [ ] **Step 5: Commit**

```bash
git add ingest-api/dedup.py ingest-api/tests/test_dedup.py
git commit -m "feat(ingest-api): dedup tools[] per-session, keyed by name"
```

---

### Task 7: `dedup.py` — message append (longest-common-prefix)

**Files:**
- Modify: `ingest-api/dedup.py`
- Modify: `ingest-api/tests/test_dedup.py`

**Interfaces:**
- Consumes: same as Task 5.
- Produces: `append_messages(cur, session_id: str, raw_id: int, incoming_messages: list[dict]) -> tuple[int | None, bool]`
  returning `(last_matched_or_appended_position, divergence_detected)`.
  `append_response_message(cur, session_id: str, raw_id: int, history_upto_pos: int | None, response_content: list[dict]) -> int`
  returning the assigned position. Task 8's orchestrator and Task 9's
  `store.py` call both directly.
- **Note (Global Constraints):** no `previous_message_id` fast path —
  this always does the full LCP scan. Deliberate POC simplification, not
  an oversight.

- [ ] **Step 1: Write the failing tests**

Append to `ingest-api/tests/test_dedup.py`:

```python
def test_append_messages_first_turn_appends_everything_new(conn):
    raw_id = _insert_raw_stub(conn, "dk-7")
    incoming = [{"role": "user", "content": [{"type": "text", "text": "hi"}]}]
    with conn.cursor() as cur:
        pos, divergence = dedup.append_messages(cur, SESSION, raw_id, incoming)
    conn.commit()
    assert divergence is False
    assert pos == 0
    with conn.cursor() as cur:
        cur.execute("select position, role from session_messages where session_id=%s order by position", (SESSION,))
        assert cur.fetchall() == [(0, "user")]


def test_append_messages_second_turn_only_appends_the_new_ones(conn):
    raw_id_1 = _insert_raw_stub(conn, "dk-8a")
    raw_id_2 = _insert_raw_stub(conn, "dk-8b")
    msg0 = {"role": "user", "content": [{"type": "text", "text": "hi"}]}
    msg1 = {"role": "assistant", "content": [{"type": "text", "text": "hello"}]}
    msg2 = {"role": "user", "content": [{"type": "text", "text": "again"}]}
    with conn.cursor() as cur:
        dedup.append_messages(cur, SESSION, raw_id_1, [msg0])
    conn.commit()
    with conn.cursor() as cur:
        dedup.append_response_message(cur, SESSION, raw_id_1, 0, msg1["content"])
    conn.commit()
    with conn.cursor() as cur:
        pos, divergence = dedup.append_messages(cur, SESSION, raw_id_2, [msg0, msg1, msg2])
    conn.commit()
    assert divergence is False
    assert pos == 2
    with conn.cursor() as cur:
        cur.execute("select count(*) from session_messages where session_id=%s", (SESSION,))
        assert cur.fetchone()[0] == 3  # msg0, msg1 (response), msg2 -- not duplicated


def test_append_messages_detects_divergence(conn):
    raw_id_1 = _insert_raw_stub(conn, "dk-9a")
    raw_id_2 = _insert_raw_stub(conn, "dk-9b")
    msg0 = {"role": "user", "content": [{"type": "text", "text": "hi"}]}
    with conn.cursor() as cur:
        dedup.append_messages(cur, SESSION, raw_id_1, [msg0])
    conn.commit()
    # simulates a /compact: the resent history no longer contains msg0 at all
    replaced = {"role": "user", "content": [{"type": "text", "text": "continued from a previous conversation..."}]}
    with conn.cursor() as cur:
        pos, divergence = dedup.append_messages(cur, SESSION, raw_id_2, [replaced])
    conn.commit()
    assert divergence is True
    assert pos is None
    with conn.cursor() as cur:
        cur.execute("select count(*) from session_messages where session_id=%s", (SESSION,))
        assert cur.fetchone()[0] == 1  # nothing corrupted -- msg0 untouched, `replaced` not inserted here


def test_append_response_message_positions_after_history(conn):
    raw_id = _insert_raw_stub(conn, "dk-10")
    with conn.cursor() as cur:
        pos = dedup.append_response_message(cur, SESSION, raw_id, 0, [{"type": "text", "text": "reply"}])
    conn.commit()
    assert pos == 1
    with conn.cursor() as cur:
        cur.execute("select position, role from session_messages where session_id=%s and position=1", (SESSION,))
        assert cur.fetchone() == (1, "assistant")


def test_append_response_message_first_turn_positions_at_zero(conn):
    raw_id = _insert_raw_stub(conn, "dk-11")
    with conn.cursor() as cur:
        pos = dedup.append_response_message(cur, SESSION, raw_id, None, [{"type": "text", "text": "reply"}])
    conn.commit()
    assert pos == 0


def test_round_trip_reconstruction_matches_resent_history(conn):
    # The linchpin of the whole append-only model (per the design's
    # Testing section): a turn's reconstructed response, once stored,
    # must hash-match how the client resends that exact message as
    # history on the next turn -- verified once already against real
    # captured data (session e3a95486) during design review; this test
    # makes it permanent. Synthetic fixture mirroring that real
    # structure (thinking+signature, tool_use) rather than committing
    # actual private captured conversation content into the repo.
    import sse_reconstruct
    turn1_response = {
        "sse_events": [
            {"event": "message_start", "data": {"message": {"id": "msg_rt", "model": "m"}}},
            {"event": "content_block_start", "data": {"index": 0,
             "content_block": {"type": "thinking", "thinking": "", "signature": ""}}},
            {"event": "content_block_delta", "data": {"index": 0,
             "delta": {"type": "thinking_delta", "thinking": "reasoning"}}},
            {"event": "content_block_delta", "data": {"index": 0,
             "delta": {"type": "signature_delta", "signature": "sig123"}}},
            {"event": "content_block_stop", "data": {"index": 0}},
            {"event": "content_block_start", "data": {"index": 1,
             "content_block": {"type": "tool_use", "id": "t1", "name": "Bash", "input": {}}}},
            {"event": "content_block_delta", "data": {"index": 1,
             "delta": {"type": "input_json_delta", "partial_json": '{"command": "ls"}'}}},
            {"event": "content_block_stop", "data": {"index": 1}},
            {"event": "message_delta", "data": {"delta": {"stop_reason": "tool_use"}, "usage": {}}},
        ]
    }
    reconstructed = sse_reconstruct.reconstruct_response(turn1_response)

    # Trim through the exact same public function store.py's ingest() calls
    # (Task 9) before handing response content to dedup -- this test would
    # not have caught Task 9's original bug (passing untrimmed content,
    # signature included) if it used a different trimming path than
    # production code actually does.
    import models
    trimmed_content = models.trim_content_blocks(reconstructed["content"])

    raw_id_1 = _insert_raw_stub(conn, "dk-rt-1")
    with conn.cursor() as cur:
        response_pos = dedup.append_response_message(cur, SESSION, raw_id_1, None, trimmed_content)
    conn.commit()

    # Turn 2 resends that exact assistant message as history (Claude
    # Code's real behavior) -- same trimming applied on the way in, via
    # models.parse_record (simulated here directly).
    resent_message = {"role": "assistant", "content": trimmed_content}
    raw_id_2 = _insert_raw_stub(conn, "dk-rt-2")
    with conn.cursor() as cur:
        pos, divergence = dedup.append_messages(cur, SESSION, raw_id_2, [resent_message])
    conn.commit()

    assert divergence is False
    assert pos == response_pos  # matched, not appended again
    with conn.cursor() as cur:
        cur.execute("select count(*) from session_messages where session_id=%s", (SESSION,))
        assert cur.fetchone()[0] == 1  # confirms it matched rather than duplicated
```

- [ ] **Step 2: Run to verify failure**

Run: `cd ingest-api && python -m pytest tests/test_dedup.py -v`
Expected: 6 new FAILs — `AttributeError: module 'dedup' has no attribute 'append_messages'`

- [ ] **Step 3: Implement**

Add to `ingest-api/dedup.py`:

```python
def append_messages(cur, session_id: str, raw_id: int, incoming_messages: list):
    """incoming_messages: this turn's full resent history, already
    KEEP/NICE-trimmed (see models.parse_record). Finds the longest
    prefix of `incoming_messages` that matches what's already stored
    for this session (by content hash, in position order), appends
    whatever's new beyond that point, and returns
    (last_matched_or_appended_position, divergence_detected).

    divergence_detected is True when the match stops short WITHIN the
    overlapping range -- i.e. some position both `stored` and
    `incoming_messages` actually cover disagrees (e.g. a /compact
    replaced the history wholesale). This is deliberately NOT the same
    as "incoming is shorter than stored": a redelivery-repair call (see
    store.py's dedup_complete gating) legitimately resends only the
    REQUEST-side history, which is one message shorter than what's
    already stored once a prior attempt's response was committed --
    that must NOT be flagged as divergence, or every repair would
    falsely null out the turn's positions. Divergence is real only when
    the match stops before the end of *both* lists it could have
    reached. When True, the caller must NOT treat the returned position
    (None) as usable for reconstruction; this turn's messages should be
    stored degraded/inline instead (see store.py) rather than
    corrupting this append-only log."""
    cur.execute(
        "select position, content_hash from session_messages where session_id=%s order by position",
        (session_id,),
    )
    stored = cur.fetchall()

    incoming_hashes = [hashing.content_hash(m) for m in incoming_messages]

    match_len = 0
    for i in range(min(len(stored), len(incoming_hashes))):
        if stored[i][1] != incoming_hashes[i]:
            break
        match_len += 1

    if match_len < len(stored) and match_len < len(incoming_hashes):
        return None, True

    if not incoming_messages:
        return (stored[-1][0] if stored else None), False

    next_position = stored[-1][0] + 1 if stored else 0
    last_position = stored[match_len - 1][0] if match_len > 0 else None
    for i in range(match_len, len(incoming_messages)):
        msg = incoming_messages[i]
        # `last_position` advances unconditionally here, regardless of
        # whether the INSERT below actually wrote a new row or the
        # `on conflict ... do nothing` silently no-opped it. That's only
        # safe because Task 8's per-session advisory lock guarantees no
        # other turn for this session can be racing this same
        # read-modify-write concurrently -- the lock is the actual
        # correctness guarantee, not this function's own bookkeeping.
        # Do not weaken/remove the lock without revisiting this.
        cur.execute(
            """
            insert into session_messages (session_id, position, role, content, content_hash, first_seen_raw_id)
            values (%s, %s, %s, %s, %s, %s)
            on conflict (session_id, position) do nothing
            """,
            (session_id, next_position, msg.get("role"), Jsonb(msg), incoming_hashes[i], raw_id),
        )
        last_position = next_position
        next_position += 1

    return last_position, False


def append_response_message(cur, session_id: str, raw_id: int, history_upto_pos, response_content: list) -> int:
    """Appends the turn's own response as the next message
    (role=assistant), using the response itself as the source of truth
    rather than waiting for a hypothetical next turn to resend it."""
    position = (history_upto_pos + 1) if history_upto_pos is not None else 0
    msg = {"role": "assistant", "content": response_content}
    h = hashing.content_hash(msg)
    cur.execute(
        """
        insert into session_messages (session_id, position, role, content, content_hash, first_seen_raw_id)
        values (%s, %s, %s, %s, %s, %s)
        on conflict (session_id, position) do nothing
        """,
        (session_id, position, "assistant", Jsonb(msg), h, raw_id),
    )
    return position
```

- [ ] **Step 4: Run to verify pass**

Run: `cd ingest-api && python -m pytest tests/test_dedup.py -v`
Expected: 12 passed

- [ ] **Step 5: Commit**

```bash
git add ingest-api/dedup.py ingest-api/tests/test_dedup.py
git commit -m "feat(ingest-api): append-only message log with LCP divergence detection"
```

---

### Task 8: `dedup.py` — orchestration (advisory lock, per-step savepoints)

**Files:**
- Modify: `ingest-api/dedup.py`
- Modify: `ingest-api/tests/test_dedup.py`

**Interfaces:**
- Consumes: `upsert_system_chunks`, `upsert_tool_versions`,
  `append_messages`, `append_response_message` (Tasks 5-7).
- Produces: `run_dedup_for_turn(conn, session_id: str, raw_id: int, system_chunks: list[dict], tools: list[dict], messages: list[dict], response_content: list[dict], log_fn) -> dict`
  returning `{"history_upto_pos": int|None, "response_msg_pos": int|None, "divergence_detected": bool}`.
  Task 9's `store.ingest()` calls this directly; a `None` in either
  position field means that step failed and was logged, never raised.

- [ ] **Step 1: Write the failing tests**

Append to `ingest-api/tests/test_dedup.py`:

```python
def test_run_dedup_for_turn_happy_path(conn):
    raw_id = _insert_raw_stub(conn, "dk-12")
    result = dedup.run_dedup_for_turn(
        conn, SESSION, raw_id,
        system_chunks=[{"type": "text", "text": "static"}],
        tools=[{"name": "Bash", "description": "runs bash"}],
        messages=[{"role": "user", "content": [{"type": "text", "text": "hi"}]}],
        response_content=[{"type": "text", "text": "hello"}],
        log_fn=lambda sev, msg: None,
    )
    assert result["divergence_detected"] is False
    assert result["history_upto_pos"] == 0
    assert result["response_msg_pos"] == 1
    with conn.cursor() as cur:
        cur.execute("select count(*) from session_system_chunks where session_id=%s", (SESSION,))
        assert cur.fetchone()[0] == 1
        cur.execute("select count(*) from session_tool_versions where session_id=%s", (SESSION,))
        assert cur.fetchone()[0] == 1
        cur.execute("select count(*) from session_messages where session_id=%s", (SESSION,))
        assert cur.fetchone()[0] == 2


def test_run_dedup_for_turn_one_bad_step_does_not_block_the_others(conn):
    # A malformed tool entry (name is an int, not a string -- content_hash
    # will still succeed since hashing is shape-agnostic, so instead force
    # a real failure: a tool dict that can't be JSON-serialized).
    raw_id = _insert_raw_stub(conn, "dk-13")
    bad_tools = [{"name": "Bash", "description": object()}]  # not JSON-serializable
    logged = []
    result = dedup.run_dedup_for_turn(
        conn, SESSION, raw_id,
        system_chunks=[{"type": "text", "text": "static"}],
        tools=bad_tools,
        messages=[{"role": "user", "content": [{"type": "text", "text": "hi"}]}],
        response_content=[{"type": "text", "text": "hello"}],
        log_fn=lambda sev, msg: logged.append((sev, msg)),
    )
    # tools failed and was logged...
    assert any("tool" in msg.lower() for sev, msg in logged)
    # ...but system chunks and messages still committed
    assert result["history_upto_pos"] == 0
    assert result["response_msg_pos"] == 1
    with conn.cursor() as cur:
        cur.execute("select count(*) from session_system_chunks where session_id=%s", (SESSION,))
        assert cur.fetchone()[0] == 1
        cur.execute("select count(*) from session_tool_versions where session_id=%s", (SESSION,))
        assert cur.fetchone()[0] == 0  # the bad step rolled back, nothing partial
```

- [ ] **Step 2: Run to verify failure**

Run: `cd ingest-api && python -m pytest tests/test_dedup.py -v`
Expected: 2 new FAILs — `AttributeError: module 'dedup' has no attribute 'run_dedup_for_turn'`

- [ ] **Step 3: Implement**

Add to `ingest-api/dedup.py`:

```python
def run_dedup_for_turn(conn, session_id: str, raw_id: int, system_chunks: list,
                        tools: list, messages: list, response_content: list, log_fn) -> dict:
    """Runs the system-chunk/tool/message dedup steps for one turn.

    IMPORTANT psycopg3 nesting detail this depends on: `conn.transaction()`
    only compiles to a real `SAVEPOINT` when it is entered while ANOTHER
    `conn.transaction()` block from the same connection is still open --
    i.e. genuine Python nesting, not just sequential sibling calls.
    Sibling (non-nested) `with conn.transaction():` blocks are each an
    independent `BEGIN...COMMIT`. That's why everything below lives
    inside ONE outer `with conn.transaction():` for the whole function:
    it's what makes each step's inner `with conn.transaction():` a real
    SAVEPOINT (so a failure in one step rolls back only that step,
    without aborting the others -- the "logs and continues" fault model
    the design spec depends on), AND it's what makes the advisory lock
    actually span every step it's meant to protect, instead of being
    acquired and released before anything it should guard even runs."""
    result = {"history_upto_pos": None, "response_msg_pos": None, "divergence_detected": False}

    try:
        with conn.transaction():  # the ONE real transaction for this whole turn's dedup work
            with conn.cursor() as cur:
                acquire_session_lock(cur, session_id)  # held until this outer block exits

                try:
                    with conn.transaction():  # genuinely nested -> SAVEPOINT
                        upsert_system_chunks(cur, session_id, raw_id, system_chunks)
                except Exception as exc:
                    log_fn("WARNING", f"system chunk dedup failed for raw_id={raw_id}: {exc}")

                try:
                    with conn.transaction():
                        upsert_tool_versions(cur, session_id, raw_id, tools)
                except Exception as exc:
                    log_fn("WARNING", f"tool version dedup failed for raw_id={raw_id}: {exc}")

                # Tracked explicitly rather than inferred from
                # result["history_upto_pos"] being non-None: a legitimate
                # first-turn-with-empty-history call also returns
                # history_upto_pos=None with divergence=False (not an
                # error), so "is None" alone can't distinguish that from
                # a genuine append_messages exception -- only this flag can.
                message_step_succeeded = False
                try:
                    with conn.transaction():
                        history_upto_pos, divergence = append_messages(cur, session_id, raw_id, messages)
                        result["history_upto_pos"] = history_upto_pos
                        result["divergence_detected"] = divergence
                        message_step_succeeded = True
                except Exception as exc:
                    log_fn("ERROR", f"message append failed for raw_id={raw_id}: {exc}")

                if message_step_succeeded and not result["divergence_detected"]:
                    try:
                        with conn.transaction():
                            result["response_msg_pos"] = append_response_message(
                                cur, session_id, raw_id, result["history_upto_pos"], response_content)
                    except Exception as exc:
                        log_fn("ERROR", f"response append failed for raw_id={raw_id}: {exc}")
    except Exception as exc:
        # Catches a failure in acquiring the lock itself, or -- rarer but
        # real -- the OUTER transaction's own commit failing (e.g. a
        # dropped connection at exactly the wrong moment) after `result`
        # was already populated with positions computed during the (now
        # rolled-back) transaction. Those positions describe work that no
        # longer exists in the database, so they must not be trusted:
        # resetting the whole dict here, WITH divergence_detected forced
        # to True (not False), routes store.py into the same
        # already-tested inline-fallback path real divergence uses --
        # reusing that path rather than inventing a second one, and
        # critically avoiding silently losing this turn's content the
        # same way the missing-fallback bug from the prior review pass
        # did.
        log_fn("ERROR", f"dedup orchestration failed for session {session_id} raw_id={raw_id}: {exc}")
        result = {"history_upto_pos": None, "response_msg_pos": None, "divergence_detected": True}

    return result


def acquire_session_lock(cur, session_id: str) -> None:
    """Postgres advisory lock scoped to the current transaction (released
    automatically at commit/rollback), keyed by a hash of session_id.
    Serializes the message-position read-modify-write across concurrent
    turns for the same session -- concurrent same-session traffic is a
    real, previously-observed failure mode in this codebase (see
    store.py's connection-wedge history), not a hypothetical."""
    cur.execute("select pg_advisory_xact_lock(hashtext(%s))", (session_id,))
```

Note on the guard before the response-append step: it appends the
response whenever message-append **succeeded without raising** and did
NOT detect divergence — that covers both a real position and the
from-scratch-first-turn edge case (`history_upto_pos=None` with
`divergence_detected=False`, a valid non-error outcome, so the response
still gets appended starting at position 0). When divergence WAS
detected, or the message-append step itself raised, the response is
deliberately not appended here — `store.py` (Task 9) is responsible for
routing that turn's whole messages+response into the degraded/inline
fallback storage instead.

- [ ] **Step 4: Run to verify pass**

Run: `cd ingest-api && python -m pytest tests/test_dedup.py -v`
Expected: 14 passed

- [ ] **Step 5: Commit**

```bash
git add ingest-api/dedup.py ingest-api/tests/test_dedup.py
git commit -m "feat(ingest-api): orchestrate dedup steps with per-step savepoints and a session lock"
```

---

### Task 9: `store.py` — wire the new ingest path together

**Files:**
- Modify: `ingest-api/store.py`
- Modify: `ingest-api/tests/test_store.py` (existing tests updated for the new row shape)

**Interfaces:**
- Consumes: `models.parse_record`, `models.validate_usage` (Task 3);
  `sse_reconstruct.reconstruct_response` (Task 4); `dedup.run_dedup_for_turn` (Task 8).
- Produces: `store.ingest(rec: dict, dsn: str = DEFAULT_DSN) -> dict`
  (same public signature as today, same return shape
  `{"session_id", "raw_id", "inserted"}` — nothing outside `store.py`
  needs to change, `server.py` is untouched). Also
  `insert_inline_fallback(cur, raw_id, system_chunks, tools, messages, response_content) -> None`
  — the design's required fallback for a missing `session_id` or a
  detected message-history divergence: writes this turn's KEEP/NICE-trimmed
  content into `raw_data.data` directly rather than silently dropping it
  (the design's Edge Cases require this; it is not optional).

- [ ] **Step 1: Update the existing tests for the new row shape**

The current `test_store.py` asserts against columns that no longer carry
the verbatim payload the same way. Replace its contents:

```python
# ingest-api/tests/test_store.py
import psycopg
import pytest
from psycopg.types.json import Jsonb

import store

SESSION = "TEST-SESSION-INGEST-API"

FIRST_TURN = {
    "ts": 1782980000.0,
    "request": {
        "method": "POST",
        "url": "https://api.anthropic.com/v1/messages",
        "host": "api.anthropic.com",
        "path": "/v1/messages",
        "headers": {"x-claude-code-session-id": SESSION, "X-Stainless-Retry-Count": "0"},
        "body": {
            "model": "claude-opus-4-8",
            "system": [{"type": "text", "text": "instructions"}],
            "tools": [{"name": "Bash", "description": "runs bash"}],
            "messages": [{"role": "user", "content": "hello"}],
            "diagnostics": {"previous_message_id": None},
        },
    },
    "response": {
        "status": 200,
        "headers": {"request-id": "req_TEST_FIRST", "anthropic-organization-id": "org-test"},
        "is_stream": False,
        "body": {"id": "msg_1", "model": "claude-opus-4-8", "stop_reason": "end_turn",
                  "content": [{"type": "text", "text": "hi there"}],
                  # cache_read/creation included -- real Anthropic responses always
                  # carry these (as 0 when unused); omitting them here would make
                  # the happy path log spurious Usage-tier ERRORs on every ingest.
                  "usage": {"input_tokens": 10, "output_tokens": 5,
                            "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0}},
    },
}

SECOND_TURN = {
    "ts": 1782980010.0,
    "request": {
        "method": "POST",
        "url": "https://api.anthropic.com/v1/messages",
        "host": "api.anthropic.com",
        "path": "/v1/messages",
        "headers": {"x-claude-code-session-id": SESSION, "X-Stainless-Retry-Count": "0"},
        "body": {
            "model": "claude-opus-4-8",
            "system": [{"type": "text", "text": "instructions"}],
            "tools": [{"name": "Bash", "description": "runs bash"}],
            "messages": [
                {"role": "user", "content": "hello"},
                {"role": "assistant", "content": [{"type": "text", "text": "hi there"}]},
                {"role": "user", "content": "again"},
            ],
            "diagnostics": {"previous_message_id": "msg_1"},
        },
    },
    "response": {
        "status": 200,
        "headers": {"request-id": "req_TEST_SECOND", "anthropic-organization-id": "org-test"},
        "is_stream": False,
        "body": {"id": "msg_2", "model": "claude-opus-4-8", "stop_reason": "end_turn",
                  "content": [{"type": "text", "text": "hi again"}],
                  "usage": {"input_tokens": 20, "output_tokens": 8,
                            "cache_read_input_tokens": 5, "cache_creation_input_tokens": 0}},
    },
}


def _cleanup(dsn):
    with psycopg.connect(dsn) as conn, conn.cursor() as cur:
        cur.execute("delete from logs where session_id=%s", (SESSION,))
        cur.execute("delete from session_messages where session_id=%s", (SESSION,))
        cur.execute("delete from raw_data_tool_refs where session_id=%s", (SESSION,))
        cur.execute("delete from raw_data_system_refs where session_id=%s", (SESSION,))
        cur.execute("delete from session_tool_versions where session_id=%s", (SESSION,))
        cur.execute("delete from session_system_chunks where session_id=%s", (SESSION,))
        cur.execute("delete from token_counters where session_id=%s", (SESSION,))
        cur.execute("delete from raw_data where session_id=%s", (SESSION,))
        cur.execute("delete from sessions where session_id=%s", (SESSION,))
        conn.commit()


@pytest.fixture()
def dsn():
    d = store.DEFAULT_DSN
    try:
        psycopg.connect(d).close()
    except Exception:
        pytest.skip("Postgres not reachable as finops_admin on localhost:5432 "
                     "(docker compose -f ../attribution/docker-compose.yml up -d, "
                     "attribution/sql/004_dedup_schema.sql applied)")
    store._reset_connection()
    _cleanup(d)
    yield d
    store._reset_connection()
    _cleanup(d)


def test_ingest_creates_session_raw_row_and_dedup_rows(dsn):
    result = store.ingest(FIRST_TURN, dsn)
    assert result["inserted"] is True
    assert result["session_id"] == SESSION
    with psycopg.connect(dsn) as conn, conn.cursor() as cur:
        cur.execute("select account_user, turn_count from sessions where session_id=%s", (SESSION,))
        assert cur.fetchone() == ("org-test", 1)
        cur.execute("select data, dedup_complete, history_upto_pos, response_msg_pos "
                     "from raw_data where session_id=%s", (SESSION,))
        row = cur.fetchone()
        assert row[0] is None  # data stays null for new rows
        assert row[1] is True  # dedup_complete
        assert row[2] == 0     # history_upto_pos
        assert row[3] == 1     # response_msg_pos
        cur.execute("select count(*) from session_messages where session_id=%s", (SESSION,))
        assert cur.fetchone()[0] == 2  # the user message + the response


def test_ingest_populates_token_counters(dsn):
    store.ingest(FIRST_TURN, dsn)
    with psycopg.connect(dsn) as conn, conn.cursor() as cur:
        cur.execute("select input_tokens, output_tokens, model, stop_reason, message_id "
                     "from token_counters where session_id=%s", (SESSION,))
        assert cur.fetchone() == (10, 5, "claude-opus-4-8", "end_turn", "msg_1")


def test_ingest_second_turn_dedupes_system_and_tools(dsn):
    store.ingest(FIRST_TURN, dsn)
    store.ingest(SECOND_TURN, dsn)
    with psycopg.connect(dsn) as conn, conn.cursor() as cur:
        cur.execute("select count(*) from session_system_chunks where session_id=%s", (SESSION,))
        assert cur.fetchone()[0] == 1  # identical system[] both turns -- one value row
        cur.execute("select count(*) from session_tool_versions where session_id=%s", (SESSION,))
        assert cur.fetchone()[0] == 1
        cur.execute("select count(*) from session_messages where session_id=%s", (SESSION,))
        assert cur.fetchone()[0] == 4  # user, response1, user2, response2 -- no duplicates
        cur.execute("select turn_count from sessions where session_id=%s", (SESSION,))
        assert cur.fetchone()[0] == 2


def test_ingest_is_idempotent_on_duplicate_dedupe_key(dsn):
    store.ingest(FIRST_TURN, dsn)
    store.ingest(FIRST_TURN, dsn)
    with psycopg.connect(dsn) as conn, conn.cursor() as cur:
        cur.execute("select count(*) from raw_data where session_id=%s", (SESSION,))
        assert cur.fetchone()[0] == 1
        cur.execute("select turn_count from sessions where session_id=%s", (SESSION,))
        assert cur.fetchone()[0] == 1
        cur.execute("select count(*) from session_messages where session_id=%s", (SESSION,))
        assert cur.fetchone()[0] == 2  # not duplicated by the redelivery


def test_ingest_writes_a_logs_row_on_success(dsn):
    store.ingest(FIRST_TURN, dsn)
    with psycopg.connect(dsn) as conn, conn.cursor() as cur:
        cur.execute("select level, event from logs where session_id=%s and event=%s",
                     (SESSION, "ingest_ok"))
        assert cur.fetchone() == ("INFO", "ingest_ok")


def test_ingest_always_writes_a_row_even_with_missing_usage(dsn):
    broken = {
        "ts": 1782980020.0,
        "request": {
            "method": "POST", "host": "api.anthropic.com", "path": "/v1/messages",
            "headers": {"x-claude-code-session-id": SESSION},
            "body": {"model": "claude-opus-4-8", "messages": [{"role": "user", "content": "hi"}]},
        },
        "response": {
            "status": 200,
            "headers": {"request-id": "req_TEST_BROKEN"},
            "is_stream": False,
            "body": {"id": "msg_broken", "content": [{"type": "text", "text": "ok"}]},
            # usage deliberately absent
        },
    }
    result = store.ingest(broken, dsn)
    assert result["inserted"] is True
    with psycopg.connect(dsn) as conn, conn.cursor() as cur:
        cur.execute("select count(*) from raw_data where dedupe_key=%s", ("req_TEST_BROKEN",))
        assert cur.fetchone()[0] == 1  # row exists despite missing usage
        cur.execute("select level from logs where session_id=%s and event=%s order by id desc limit 5",
                     (SESSION, "parse_issue"))
        levels = [r[0] for r in cur.fetchall()]
        assert "ERROR" in levels  # missing Usage fields logged at ERROR


NO_SESSION_ID_TURN = {
    "ts": 1782980030.0,
    "request": {
        "method": "POST", "host": "api.anthropic.com", "path": "/v1/messages",
        "headers": {},  # deliberately no x-claude-code-session-id
        "body": {
            "model": "claude-opus-4-8",
            "system": [{"type": "text", "text": "instructions"}],
            "tools": [{"name": "Bash", "description": "runs bash"}],
            "messages": [{"role": "user", "content": "orphan turn"}],
        },
    },
    "response": {
        "status": 200,
        "headers": {"request-id": "req_TEST_NO_SESSION"},
        "is_stream": False,
        "body": {"id": "msg_orphan", "content": [{"type": "text", "text": "ok"}],
                  "usage": {"input_tokens": 1, "output_tokens": 1,
                            "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0}},
    },
}


def test_ingest_stores_content_inline_when_session_id_missing(dsn):
    # Per the design's Edge Cases: with no session_id there's no scope to
    # dedupe against, but the content must still be stored SOMEWHERE, not
    # silently dropped (the "never lose data" hard requirement).
    result = store.ingest(NO_SESSION_ID_TURN, dsn)
    assert result["session_id"] is None
    with psycopg.connect(dsn) as conn, conn.cursor() as cur:
        cur.execute("select id, data, dedup_complete from raw_data where dedupe_key=%s",
                     ("req_TEST_NO_SESSION",))
        raw_id, data, dedup_complete = cur.fetchone()
        assert dedup_complete is True
        assert data is not None
        assert data["messages"][0]["content"] == [{"type": "text", "text": "orphan turn"}]
        assert data["response_content"] == [{"type": "text", "text": "ok"}]
        # finalize_dedup always writes a token_counters row (raw_id FK,
        # no cascade in 001_schema.sql) regardless of session_id, and this
        # row's session_id is NULL so the standard _cleanup(dsn) fixture
        # (keyed on session_id=SESSION) never touches it -- delete the
        # referencing rows before the raw_data row itself, or this raises
        # a foreign-key violation instead of cleaning up.
        cur.execute("delete from token_counters where raw_id=%s", (raw_id,))
        cur.execute("delete from logs where raw_id=%s", (raw_id,))
        cur.execute("delete from raw_data where id=%s", (raw_id,))
        conn.commit()


def test_redelivery_after_partial_completion_repairs_rather_than_diverges(dsn):
    # Simulates a crash between run_dedup_for_turn succeeding (the
    # response message durably committed) and finalize_dedup's own
    # commit -- dedup_complete stays false. Verifies the redelivery path
    # (Task 9's is_dedup_complete gate) re-drives cleanly instead of
    # falsely detecting divergence (the bug the append_messages fix in
    # Task 7 addresses: a redelivered request's history is legitimately
    # ONE message shorter than what's already stored, since it doesn't
    # include its own not-yet-finalized response).
    with psycopg.connect(dsn) as conn, conn.cursor() as cur:
        cur.execute(
            "insert into sessions (session_id) values (%s) on conflict (session_id) do nothing",
            (SESSION,),
        )
        cur.execute(
            "insert into raw_data (dedupe_key, session_id, request_meta, response_meta) "
            "values (%s, %s, %s, %s) returning id",
            ("dk-repair", SESSION, Jsonb({}), Jsonb({})),
        )
        raw_id = cur.fetchone()[0]
        conn.commit()

    import dedup as dedup_module
    with psycopg.connect(dsn) as conn:
        dedup_result = dedup_module.run_dedup_for_turn(
            conn, SESSION, raw_id,
            system_chunks=[{"type": "text", "text": "instructions"}],
            tools=[{"name": "Bash", "description": "runs bash"}],
            messages=[{"role": "user", "content": [{"type": "text", "text": "hello"}]}],
            response_content=[{"type": "text", "text": "hi there"}],
            log_fn=lambda sev, msg: None,
        )
        # Simulated crash: dedup_complete is deliberately left false --
        # finalize_dedup is never called for this "first attempt."
        assert dedup_result["divergence_detected"] is False
        assert dedup_result["response_msg_pos"] == 1

    redelivered = {
        "ts": 1782980040.0,
        "request": {
            "method": "POST", "host": "api.anthropic.com", "path": "/v1/messages",
            "headers": {"x-claude-code-session-id": SESSION},
            "body": {
                "model": "claude-opus-4-8",
                "system": [{"type": "text", "text": "instructions"}],
                "tools": [{"name": "Bash", "description": "runs bash"}],
                "messages": [{"role": "user", "content": "hello"}],  # does NOT include the response
            },
        },
        "response": {
            "status": 200,
            "headers": {"request-id": "dk-repair"},  # same dedupe_key -> redelivery of the same turn
            "is_stream": False,
            "body": {"id": "msg_repair", "content": [{"type": "text", "text": "hi there"}],
                      "usage": {"input_tokens": 1, "output_tokens": 1,
                                "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0}},
        },
    }
    store.ingest(redelivered, dsn)

    with psycopg.connect(dsn) as conn, conn.cursor() as cur:
        cur.execute("select dedup_complete, history_upto_pos, response_msg_pos from raw_data where id=%s",
                     (raw_id,))
        dedup_complete, history_upto_pos, response_msg_pos = cur.fetchone()
        assert dedup_complete is True
        assert history_upto_pos == 0    # NOT None -- no false divergence
        assert response_msg_pos == 1    # matches the already-committed response, not re-appended
        cur.execute("select count(*) from session_messages where session_id=%s", (SESSION,))
        assert cur.fetchone()[0] == 2   # still just the original 2 rows -- no duplicate insert
```

- [ ] **Step 2: Run to verify failure**

Run: `cd ingest-api && python -m pytest tests/test_store.py -v`
Expected: FAILs — old `insert_raw` signature/columns don't match yet.

- [ ] **Step 3: Rewrite `store.py`**

Replace the file's contents (keeping `DEFAULT_DSN`, `get_connection`,
`_reset_connection`, `header_get`, `to_dt`, `is_message_call`,
`ensure_session_and_touch`, `bump_turn_count`, `log_event` exactly as
they are today):

```python
"""DB writer for the ingest API. Own copy -- not shared with
mitmproxy/db.py or attribution/loader (established project convention:
see attribution/docs/specs/08-mitm-live-ingest.md). Writes to
sessions + raw_data + the dedup tables (session_system_chunks,
session_tool_versions, raw_data_system_refs, raw_data_tool_refs,
session_messages) + token_counters (+ logs). See
docs/superpowers/specs/2026-07-19-raw-data-dedup-design.md."""
from __future__ import annotations

import hashlib
import json
import logging
import os
import threading
from datetime import datetime, timezone
from typing import Optional

import psycopg
from psycopg.types.json import Jsonb

import dedup
import models
import sse_reconstruct

DEFAULT_DSN = os.environ.get(
    "INGEST_DSN",
    "host=localhost port=5432 dbname=finops user=finops_admin password=finops_admin_dev connect_timeout=3",
)

_local = threading.local()


def get_connection(dsn: str = DEFAULT_DSN) -> "psycopg.Connection":
    conn = getattr(_local, "conn", None)
    if conn is None or conn.closed:
        conn = psycopg.connect(dsn)
        _local.conn = conn
    return conn


def _reset_connection() -> None:
    conn = getattr(_local, "conn", None)
    if conn is not None:
        try:
            conn.close()
        except Exception:
            pass
        _local.conn = None


def header_get(headers: dict, name: str) -> Optional[str]:
    if not headers:
        return None
    low = name.lower()
    for k, v in headers.items():
        if k.lower() == low:
            return v
    return None


def to_dt(ts) -> Optional[datetime]:
    if ts is None:
        return None
    return datetime.fromtimestamp(float(ts), tz=timezone.utc)


def is_message_call(path: Optional[str], status: Optional[int]) -> bool:
    base = (path or "").split("?", 1)[0]
    return base == "/v1/messages" and status == 200


def record_meta(rec: dict) -> dict:
    req = rec.get("request", {}) or {}
    resp = rec.get("response", {}) or {}
    req_headers = req.get("headers", {}) or {}
    resp_headers = resp.get("headers", {}) or {}
    request_id = header_get(resp_headers, "request-id")
    dedupe_key = request_id or (
        "sha1:" + hashlib.sha1(
            json.dumps(rec, sort_keys=True, default=str).encode("utf-8")
        ).hexdigest()
    )
    return {
        "session_id": header_get(req_headers, "x-claude-code-session-id"),
        "request_id": request_id,
        "account_user": header_get(resp_headers, "anthropic-organization-id"),
        "path": req.get("path"),
        "captured_at": to_dt(rec.get("ts")),
        "dedupe_key": dedupe_key,
        "status": resp.get("status"),
    }


def ensure_session_and_touch(cur, session_id, account_user, captured_at) -> None:
    if not session_id:
        return
    cur.execute(
        "insert into sessions (session_id, account_user) values (%s, %s) "
        "on conflict (session_id) do nothing",
        (session_id, account_user),
    )
    cur.execute(
        """
        update sessions
        set account_user = coalesce(account_user, %s),
            started_at = coalesce(started_at, %s),
            updated_at = %s
        where session_id = %s
        """,
        (account_user, captured_at, captured_at, session_id),
    )


def insert_raw_shell(cur, meta: dict, request_meta: dict, response_meta: dict) -> tuple[int, bool]:
    """Insert (or no-op update) the raw row shell -- `data` stays null for
    new rows (see the dedup design); request_meta/response_meta carry the
    KEEP/NICE scalars instead. Returns (id, inserted) where `inserted` is
    True only for a genuinely new row (xmax = 0 trick, same as before)."""
    cur.execute(
        """
        insert into raw_data
          (dedupe_key, account_user, session_id, captured_at, request_id, path,
           request_meta, response_meta)
        values (%s, %s, %s, %s, %s, %s, %s, %s)
        on conflict (dedupe_key) do update set ingested_at = raw_data.ingested_at
        returning id, (xmax = 0) as inserted
        """,
        (meta["dedupe_key"], meta["account_user"], meta["session_id"],
         meta["captured_at"], meta["request_id"], meta["path"],
         Jsonb(request_meta), Jsonb(response_meta)),
    )
    row = cur.fetchone()
    return row[0], row[1]


def is_dedup_complete(cur, raw_id: int) -> bool:
    cur.execute("select dedup_complete from raw_data where id=%s", (raw_id,))
    row = cur.fetchone()
    return bool(row and row[0])


def finalize_dedup(cur, raw_id: int, session_id: Optional[str], history_upto_pos, response_msg_pos,
                    ts, model: Optional[str], stop_reason: Optional[str], message_id: Optional[str],
                    usage: dict) -> None:
    cur.execute(
        "update raw_data set history_upto_pos=%s, response_msg_pos=%s, dedup_complete=true where id=%s",
        (history_upto_pos, response_msg_pos, raw_id),
    )
    turn_index = None
    if session_id:
        cur.execute("select turn_count from sessions where session_id=%s", (session_id,))
        row = cur.fetchone()
        turn_index = row[0] if row else None
    cur.execute(
        """
        insert into token_counters
          (raw_id, session_id, turn_index, ts, model, stop_reason, message_id,
           input_tokens, output_tokens, thinking_tokens, cache_read_tokens, cache_creation_tokens)
        values (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
        on conflict (raw_id) do nothing
        """,
        (raw_id, session_id, turn_index, ts, model, stop_reason, message_id,
         usage.get("input_tokens", 0), usage.get("output_tokens", 0),
         usage.get("thinking_tokens", 0), usage.get("cache_read_input_tokens", 0),
         usage.get("cache_creation_input_tokens", 0)),
    )


def insert_inline_fallback(cur, raw_id: int, system_chunks: list, tools: list,
                            messages: list, response_content: list) -> None:
    """Used when session-scoped dedup can't apply at all (no session_id
    to scope it to) or when append_messages detected history divergence
    for this turn -- per the design's Edge Cases, this turn's content
    must still be stored somewhere, just without dedup benefit, rather
    than silently dropped. Writes the turn's full KEEP/NICE-trimmed
    content into the now-nullable raw_data.data column as one plain
    JSON blob (this turn only -- not the whole session's history)."""
    cur.execute(
        "update raw_data set data=%s where id=%s",
        (Jsonb({
            "system_chunks": system_chunks,
            "tools": tools,
            "messages": messages,
            "response_content": response_content,
        }), raw_id),
    )


def bump_turn_count(cur, session_id: Optional[str]) -> None:
    if not session_id:
        return
    cur.execute(
        "update sessions set turn_count = turn_count + 1 where session_id = %s",
        (session_id,),
    )


def log_event(level: str, source: str, event: str, message: str = "",
              session_id: Optional[str] = None, raw_id: Optional[int] = None,
              context: Optional[dict] = None, dsn: str = DEFAULT_DSN) -> None:
    """Best-effort write to the `logs` table. Never raises."""
    try:
        conn = get_connection(dsn)
        with conn.cursor() as cur:
            cur.execute(
                """
                insert into logs (level, source, event, session_id, raw_id, message, context)
                values (%s, %s, %s, %s, %s, %s, %s)
                """,
                (level, source, event, session_id, raw_id, message,
                 Jsonb(context) if context is not None else None),
            )
        conn.commit()
    except Exception as exc:
        logging.warning("store.log_event: could not write to logs table (%s): "
                         "%s/%s/%s %s", exc, level, source, event, message)


def ingest(rec: dict, dsn: str = DEFAULT_DSN) -> dict:
    """Insert one captured record: sessions + raw_data shell + the dedup
    tables + token_counters. Never lets a shape/schema problem drop the
    turn -- see docs/superpowers/specs/2026-07-19-raw-data-dedup-design.md
    ("a turn always gets a row, full stop"). Raises only on a real DB
    connectivity failure, after one reconnect attempt, same as before."""
    meta = record_meta(rec)

    def _log(severity: str, message: str) -> None:
        log_event(severity, "ingest_api", "parse_issue", message,
                  session_id=meta["session_id"], dsn=dsn)

    parsed = models.parse_record(rec, log_fn=_log)
    reconstructed = sse_reconstruct.reconstruct_response(rec.get("response") or {})
    # Trim the response content through the SAME ContentBlock model that
    # request-side messages go through (models.parse_record does this via
    # trim_content_blocks internally). This is required, not cosmetic: the
    # next turn resends this exact message as history, already trimmed the
    # same way -- if we stored it untrimmed here (e.g. keeping `signature`),
    # the two sides would never hash-match and every turn would look like
    # divergence. See models.trim_content_blocks's docstring.
    trimmed_response_content = models.trim_content_blocks(reconstructed.get("content") or [])
    usage = models.validate_usage(reconstructed.get("usage"), log_fn=_log)
    response_meta = dict(parsed["response_meta"])
    response_meta["stop_reason"] = reconstructed.get("stop_reason")
    response_meta["message_id"] = reconstructed.get("id")
    response_meta["message_model"] = reconstructed.get("model")
    response_meta["cache_miss_reason"] = (reconstructed.get("diagnostics") or {}).get("cache_miss_reason") \
        if isinstance(reconstructed.get("diagnostics"), dict) else None

    last_exc: Optional[Exception] = None
    for attempt in (1, 2):
        conn = None
        try:
            conn = get_connection(dsn)
            with conn.cursor() as cur:
                ensure_session_and_touch(
                    cur, meta["session_id"], meta["account_user"], meta["captured_at"])
                raw_id, inserted = insert_raw_shell(cur, meta, parsed["request_meta"], response_meta)
                already_complete = (not inserted) and is_dedup_complete(cur, raw_id)
            conn.commit()

            if not already_complete:
                def _dedup_log(severity: str, message: str) -> None:
                    log_event(severity, "ingest_api", "dedup_issue", message,
                              session_id=meta["session_id"], raw_id=raw_id, dsn=dsn)

                if meta["session_id"]:
                    dedup_result = dedup.run_dedup_for_turn(
                        conn, meta["session_id"], raw_id,
                        parsed["system_chunks"], parsed["tools"], parsed["messages"],
                        trimmed_response_content,
                        log_fn=_dedup_log,
                    )
                    # Per the design's Edge Cases: divergence means the
                    # session-scoped append-only log couldn't safely
                    # accept this turn's messages -- it must still be
                    # stored (inline fallback), never silently dropped.
                    needs_inline_fallback = dedup_result["divergence_detected"]
                    if dedup_result["divergence_detected"]:
                        # The design spec requires this logged "at high
                        # severity with full context" -- without this,
                        # divergence is silently invisible in the logs
                        # table even though the content itself is safely
                        # preserved via the inline fallback below.
                        _dedup_log(
                            "WARNING",
                            f"history divergence detected for raw_id={raw_id} "
                            f"session_id={meta['session_id']}; stored inline instead of appended",
                        )
                else:
                    # No session_id at all -- there is no scope to dedupe
                    # against, so this turn's content can only be stored
                    # inline. Not an error case, just a different path.
                    dedup_result = {"history_upto_pos": None, "response_msg_pos": None,
                                     "divergence_detected": False}
                    needs_inline_fallback = True

                with conn.cursor() as cur:
                    if needs_inline_fallback:
                        insert_inline_fallback(
                            cur, raw_id, parsed["system_chunks"], parsed["tools"],
                            parsed["messages"], trimmed_response_content)
                    if inserted and is_message_call(meta["path"], meta["status"]):
                        bump_turn_count(cur, meta["session_id"])
                    finalize_dedup(
                        cur, raw_id, meta["session_id"],
                        dedup_result["history_upto_pos"], dedup_result["response_msg_pos"],
                        meta["captured_at"], parsed["request_meta"].get("model"),
                        reconstructed.get("stop_reason"), reconstructed.get("id"),
                        usage,
                    )
                conn.commit()

            log_event(
                "INFO", "ingest_api", "ingest_ok",
                f"attempt {attempt}", session_id=meta["session_id"], raw_id=raw_id,
                context={"path": meta["path"], "dedupe_key": meta["dedupe_key"],
                         "inserted": inserted, "attempt": attempt},
                dsn=dsn,
            )
            return {"session_id": meta["session_id"], "raw_id": raw_id, "inserted": inserted}
        except psycopg.OperationalError as exc:
            last_exc = exc
            _reset_connection()
            continue
        except Exception as exc:
            if conn is not None:
                conn.rollback()
            log_event(
                "ERROR", "ingest_api", "ingest_failed", str(exc),
                session_id=meta["session_id"],
                context={"path": meta["path"], "dedupe_key": meta["dedupe_key"], "attempt": attempt},
                dsn=dsn,
            )
            raise
    log_event(
        "ERROR", "ingest_api", "ingest_failed", str(last_exc),
        session_id=meta["session_id"],
        context={"path": meta["path"], "dedupe_key": meta["dedupe_key"], "attempt": "exhausted"},
        dsn=dsn,
    )
    raise last_exc
```

- [ ] **Step 4: Run to verify pass**

Run: `cd ingest-api && python -m pytest tests/test_store.py -v`
Expected: 8 passed

- [ ] **Step 5: Run the FULL ingest-api test suite to check for regressions**

Run: `cd ingest-api && python -m pytest tests/ -v`
Expected: all tests across `test_hashing.py`, `test_models.py`,
`test_sse_reconstruct.py`, `test_dedup.py`, `test_store.py`,
`test_server.py` pass.

- [ ] **Step 6: Commit**

```bash
git add ingest-api/store.py ingest-api/tests/test_store.py
git commit -m "feat(ingest-api): wire the dedup pipeline into store.ingest()"
```

---

### Task 10: Remaining spec-required tests — concurrency, compact regression, fault injection, storage-size proof

**Files:**
- Modify: `ingest-api/tests/test_store.py`

**Interfaces:**
- Consumes: everything from Tasks 1-9.
- Produces: no new production code — this task closes out the design
  spec's Testing section items not yet covered by Tasks 5-9's tests
  (concurrency, the real `/compact` regression shape, and the
  storage-size assertion proving the redesign's actual goal).

- [ ] **Step 1: Write the concurrency test**

Append to `ingest-api/tests/test_store.py`:

```python
import threading


def test_concurrent_turns_on_one_session_do_not_lose_or_corrupt_messages(dsn):
    # This codebase has a documented production incident from concurrent
    # same-session traffic (see store.py's connection-wedge history) --
    # there was previously no test for it.
    store.ingest(FIRST_TURN, dsn)

    def make_turn(n):
        return {
            "ts": 1782980100.0 + n,
            "request": {
                "method": "POST", "host": "api.anthropic.com", "path": "/v1/messages",
                "headers": {"x-claude-code-session-id": SESSION},
                "body": {
                    "model": "claude-opus-4-8",
                    "system": [{"type": "text", "text": "instructions"}],
                    "tools": [{"name": "Bash", "description": "runs bash"}],
                    "messages": [
                        {"role": "user", "content": "hello"},
                        {"role": "assistant", "content": [{"type": "text", "text": "hi there"}]},
                        {"role": "user", "content": f"concurrent-{n}"},
                    ],
                    "diagnostics": {"previous_message_id": "msg_1"},
                },
            },
            "response": {
                "status": 200,
                "headers": {"request-id": f"req_CONCURRENT_{n}"},
                "is_stream": False,
                "body": {"id": f"msg_concurrent_{n}", "content": [{"type": "text", "text": f"reply-{n}"}],
                          "usage": {"input_tokens": 1, "output_tokens": 1,
                                    "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0}},
            },
        }

    errors = []

    def run(n):
        try:
            store.ingest(make_turn(n), dsn)
        except Exception as exc:
            errors.append(exc)

    threads = [threading.Thread(target=run, args=(n,)) for n in (2, 3)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert errors == []  # no unique-constraint failure surfaced to the caller

    # What the lock actually guarantees is NOT "both turns cleanly append."
    # Both threads' incoming requests are built from the SAME pre-existing
    # 2-message history, each proposing a different "next" message with no
    # knowledge of the other. Under a working lock, whichever thread runs
    # second sees the FIRST thread's already-committed new message/response
    # in `session_messages` when it re-queries -- its own incoming history
    # no longer matches a full prefix of what's stored, which is a REAL
    # divergence (not a bug), and it correctly routes through the inline
    # fallback instead of corrupting the append-only log. So the correct
    # outcome is: exactly one turn appends cleanly, the other lands in the
    # inline fallback, neither is lost, nothing is left half-written.
    with psycopg.connect(dsn) as conn, conn.cursor() as cur:
        cur.execute(
            "select dedupe_key, data, dedup_complete, response_msg_pos "
            "from raw_data where dedupe_key in (%s, %s)",
            ("req_CONCURRENT_2", "req_CONCURRENT_3"),
        )
        by_key = {row[0]: row for row in cur.fetchall()}
        assert set(by_key) == {"req_CONCURRENT_2", "req_CONCURRENT_3"}  # both rows exist -- neither dropped

        clean = [k for k, row in by_key.items() if row[3] is not None]   # response_msg_pos set
        fallback = [k for k, row in by_key.items() if row[3] is None]    # routed to inline fallback

        assert len(clean) == 1 and len(fallback) == 1  # exactly one of each -- not both, not neither

        clean_row = by_key[clean[0]]
        fallback_row = by_key[fallback[0]]
        assert clean_row[2] is True and fallback_row[2] is True  # both dedup_complete -- "a turn always gets a row"
        assert clean_row[1] is None       # the clean one used the deduped path, not the fallback column
        assert fallback_row[1] is not None  # the diverged one's content is recoverable from `data`

        # Divergence was logged, not silently swallowed (see the Task 9
        # fix requiring divergence to log at WARNING).
        cur.execute("select count(*) from logs where session_id=%s and event=%s and level='WARNING'",
                     (SESSION, "dedup_issue"))
        assert cur.fetchone()[0] >= 1

        # session_messages grew by exactly one user+response pair (the
        # winner's), not two pairs and not zero.
        cur.execute("select position from session_messages where session_id=%s order by position", (SESSION,))
        positions = [r[0] for r in cur.fetchall()]
        assert positions == [0, 1, 2, 3]  # FIRST_TURN's 2 rows + the one winner's 2 rows
```

- [ ] **Step 2: Run it**

Run: `cd ingest-api && python -m pytest tests/test_store.py -v -k concurrent`
Expected: PASS. Under the append-only design, two concurrent turns that
each propose a *different* next message from the *same* pre-existing
history are never both a clean append — whichever thread's turn runs
second, under a correctly-held lock, will see the first thread's
already-committed message when it re-queries `session_messages`, which
is a genuine content mismatch (real divergence), not silently missed
data. So the correct, asserted outcome is exactly one clean append and
exactly one inline-fallback row, both `raw_data` rows present and
`dedup_complete`, `session_messages` growing by exactly one
user+response pair. If Task 8's advisory lock is genuinely held for the
whole `run_dedup_for_turn` call, this passes reliably. If the lock were
instead acquired-and-released before the steps it should protect (the
bug the first review pass caught), this test would instead show BOTH
rows as "clean" (each thread believing it was alone) with one of the two
turns' actual message content missing from `session_messages` entirely
— a silent loss that a weaker assertion (e.g. just checking position
contiguity) would not catch.

- [ ] **Step 3: Run it several times to check for flakiness**

Run: `cd ingest-api && for i in 1 2 3 4 5; do python -m pytest tests/test_store.py -v -k concurrent; done`
Expected: 5/5 passes. If any run fails, the issue is almost certainly
the advisory lock not being held for the full duration of the
message-position read-modify-write in `dedup.append_messages` — re-check
Task 8's `run_dedup_for_turn` acquires the lock via `conn.transaction()`
(not a bare `cur.execute` outside any transaction scope) before the
`append_messages` call.

- [ ] **Step 4: Write the `/compact` regression test**

Append to `ingest-api/tests/test_store.py`:

```python
def test_compact_style_history_replacement_is_detected_as_divergence_not_corruption(dsn):
    # Mirrors the real shape found in session f0e70a23 during design
    # review: a compaction fully replaces messages[] rather than
    # editing/truncating it in place -- none of the prior turn's
    # messages survive into the post-compact history.
    store.ingest(FIRST_TURN, dsn)
    store.ingest(SECOND_TURN, dsn)

    compacted_turn = {
        "ts": 1782980200.0,
        "request": {
            "method": "POST", "host": "api.anthropic.com", "path": "/v1/messages",
            "headers": {"x-claude-code-session-id": SESSION},
            "body": {
                "model": "claude-opus-4-8",
                "system": [{"type": "text", "text": "instructions"}],
                "tools": [{"name": "Bash", "description": "runs bash"}],
                "messages": [
                    {"role": "user", "content": "CLAUDE.md context"},
                    {"role": "user", "content": "This session is being continued from a previous conversation..."},
                ],
                # no previous_message_id -- matches the real observed shape
            },
        },
        "response": {
            "status": 200,
            "headers": {"request-id": "req_TEST_COMPACT"},
            "is_stream": False,
            "body": {"id": "msg_compact", "content": [{"type": "text", "text": "continuing..."}],
                      "usage": {"input_tokens": 1, "output_tokens": 1,
                                "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0}},
        },
    }
    store.ingest(compacted_turn, dsn)

    with psycopg.connect(dsn) as conn, conn.cursor() as cur:
        # the pre-compact messages are untouched, not corrupted or overwritten
        cur.execute("select count(*) from session_messages where session_id=%s", (SESSION,))
        count_before_response = cur.fetchone()[0]
        assert count_before_response == 4  # from FIRST_TURN + SECOND_TURN only
        # the compacted turn's row still exists (a turn always gets a row)
        cur.execute("select dedup_complete from raw_data where dedupe_key=%s", ("req_TEST_COMPACT",))
        assert cur.fetchone() is not None
        # and the divergence was logged at WARNING, not silently ignored
        # (this is what Task 9's explicit _dedup_log call on
        # divergence_detected produces -- before that fix, nothing in the
        # ingest path logged divergence at all, since only step
        # *exceptions* were logged, and a real divergence isn't one)
        cur.execute("select level from logs where session_id=%s and event=%s and level='WARNING'",
                     (SESSION, "dedup_issue"))
        assert len(cur.fetchall()) >= 1
```

- [ ] **Step 5: Run to verify pass**

Run: `cd ingest-api && python -m pytest tests/test_store.py -v -k compact`
Expected: PASS. (If `count_before_response` comes back higher than 4,
`run_dedup_for_turn`'s divergence branch in Task 8 is appending the
compacted turn's messages instead of skipping them — re-check the `if`
guard before the response-append call only fires when
`divergence_detected` is `False`.)

- [ ] **Step 6: Write the storage-size proof**

Append to `ingest-api/tests/test_store.py`:

```python
def test_repeated_turns_do_not_grow_dedup_tables_linearly(dsn):
    # The concrete proof this redesign achieves its goal: a third turn
    # reusing the same system/tools content adds no new value rows,
    # only cheap per-turn refs -- unlike the old verbatim-per-turn
    # storage, where turn 5 of a real session was 99.9% duplicate bytes.
    store.ingest(FIRST_TURN, dsn)
    store.ingest(SECOND_TURN, dsn)
    with psycopg.connect(dsn) as conn, conn.cursor() as cur:
        cur.execute("select count(*) from session_system_chunks where session_id=%s", (SESSION,))
        chunk_rows_after_two_turns = cur.fetchone()[0]
        cur.execute("select count(*) from session_tool_versions where session_id=%s", (SESSION,))
        tool_rows_after_two_turns = cur.fetchone()[0]

    third_turn = dict(SECOND_TURN)
    third_turn["ts"] = 1782980300.0
    third_turn["request"] = dict(SECOND_TURN["request"])
    third_turn["request"]["body"] = dict(SECOND_TURN["request"]["body"])
    third_turn["request"]["body"]["messages"] = SECOND_TURN["request"]["body"]["messages"] + [
        {"role": "assistant", "content": [{"type": "text", "text": "hi again"}]},
        {"role": "user", "content": "third message"},
    ]
    third_turn["response"] = dict(SECOND_TURN["response"])
    third_turn["response"]["headers"] = {"request-id": "req_TEST_THIRD"}
    third_turn["response"]["body"] = dict(SECOND_TURN["response"]["body"])
    third_turn["response"]["body"]["id"] = "msg_3"

    store.ingest(third_turn, dsn)
    with psycopg.connect(dsn) as conn, conn.cursor() as cur:
        cur.execute("select count(*) from session_system_chunks where session_id=%s", (SESSION,))
        assert cur.fetchone()[0] == chunk_rows_after_two_turns  # unchanged -- identical content reused
        cur.execute("select count(*) from session_tool_versions where session_id=%s", (SESSION,))
        assert cur.fetchone()[0] == tool_rows_after_two_turns  # unchanged
```

- [ ] **Step 7: Run the whole suite one final time**

Run: `cd ingest-api && python -m pytest tests/ -v`
Expected: all tests pass.

- [ ] **Step 8: Commit**

```bash
git add ingest-api/tests/test_store.py
git commit -m "test(ingest-api): concurrency, /compact-divergence, and storage-size regression coverage"
```

---

### Task 11: Docs update

**Files:**
- Modify: `llm-traffic-lab/HANDOVER.md`

**Interfaces:**
- Consumes: nothing.
- Produces: an updated status snapshot so a future session doesn't have
  to re-derive what changed from git history alone (matching this
  repo's own stated convention for this file).

- [ ] **Step 1: Update the "What exists today" section**

Read `llm-traffic-lab/HANDOVER.md` in full first, then add a new
subsection after the existing storage/loader description (exact
insertion point depends on the file's current state at implementation
time — add it as its own `###` heading, e.g. "raw_data dedup (live
ingest path)"), summarizing: the live ingest path
(`ingest-api/store.py`) now deduplicates `system`/`tools`/`messages`
per-session instead of storing verbatim JSON per turn; `token_counters`
is now populated by the live path (previously dormant); forward-only,
no backfill of pre-cutover rows; full design at
`docs/superpowers/specs/2026-07-19-raw-data-dedup-design.md`.

- [ ] **Step 2: Commit**

```bash
git add HANDOVER.md
git commit -m "docs: update HANDOVER.md for the raw_data dedup redesign"
```

---

## Self-Review

This plan went through a second adversarial review pass after the first
draft. Three real bugs were found and fixed directly in the tasks above
(not just noted): (1) the advisory lock in Task 8 was originally acquired
and released via a sibling `with conn.transaction():` block that exited
*before* the steps it was meant to protect even ran — psycopg3 only
compiles nested `conn.transaction()` calls to `SAVEPOINT`s when they are
genuinely, syntactically nested inside a still-open outer one; sibling
calls are each an independent `BEGIN...COMMIT`. Fixed by wrapping the
lock acquisition and all four dedup steps in one real outer transaction.
(2) Task 9 never actually implemented the design's required
inline-fallback storage for a missing `session_id` or a detected
history-divergence turn — both cases silently dropped the turn's
message/system/tool content while still reporting success. Fixed with a
new `insert_inline_fallback` function and unified branching logic, plus
dedicated tests. (3) `append_messages`'s divergence check
(`match_len < len(stored)`) falsely flagged the redelivery-repair path as
divergence, since a redelivered request's history is legitimately one
message shorter than what's already stored (it doesn't include its own
not-yet-finalized response) — fixed by requiring the mismatch to fall
within the *overlapping* range of both lists
(`match_len < len(stored) and match_len < len(incoming)`), with a
dedicated repair test.

The original Task 10 concurrency test was also strengthened once (asserting
position contiguity alone, which a lost `on conflict ... do nothing` write
would satisfy even while silently dropping an entire turn's content) —
and then a *third* review pass found that strengthened version was itself
asserting the wrong outcome: it required BOTH concurrent turns to append
cleanly, but under the append-only design, two turns proposing different
"next" messages from the same starting history are never both a clean
append once the lock genuinely serializes them — the second one
legitimately diverges (its incoming history no longer matches a full
prefix of what the first one just committed) and correctly routes through
the inline fallback. The test now asserts that actually-correct outcome:
exactly one clean append, exactly one inline-fallback row, both `raw_data`
rows present and complete, the divergence logged, nothing lost or
half-written. That third pass also found: divergence was never logged
anywhere in `store.ingest()` despite the design requiring it "at high
severity with full context" (fixed with an explicit `_dedup_log` call,
which is also what makes the `/compact` test's log assertion meaningful
rather than accidentally-passing); the missing-`session_id` test's cleanup
hit a real foreign-key violation deleting `raw_data` before the
`token_counters` row that references it; a stale expected-test-count in
Task 9; and a gap in `run_dedup_for_turn`'s outer exception handler where
a failure at the outer transaction's own commit (rare, but not
impossible) could leave `result` holding positions describing work that
had actually rolled back — fixed by resetting to an all-`None` result with
`divergence_detected` forced `True`, routing that case through the
same tested inline-fallback path rather than risking silent loss via a
different gap.

**Spec coverage:**
- Data model (all 6 new/modified tables) → Task 1.
- SSE reconstruction + non-stream normalization (step 1) → Task 4.
- Hashing/canonicalization + content-shape normalization (Edge Cases) → Task 2.
- Pydantic models, extra-ignored, missing-tolerant, severity-tiered
  completeness logging, case-insensitive header lookup → Task 3.
- System chunk dedup (per-slot, per-session) → Task 5.
- Tool version dedup (per-name, reorder-tolerant) → Task 6.
- Message append + LCP divergence detection (overlapping-range check) → Task 7.
- Per-step SAVEPOINTs genuinely nested inside one real outer transaction,
  per-session advisory lock actually held for the whole call,
  orchestration → Task 8.
- `store.ingest()` rewiring, `dedup_complete` gating/repair-on-redelivery,
  inline fallback for missing-session/divergent turns, "a turn always
  gets a row" → Task 9.
- token_counters wired up (Minor B from the design review) → Task 9's `finalize_dedup`.
- Round-trip test (linchpin of append-only model) → Task 7.
- Concurrency test (asserting actual content survival, not just
  contiguity) → Task 10.
- `/compact` divergence regression → Task 10.
- Storage-size proof (the actual goal of this whole project) → Task 10.
- Idempotency (repeat `dedupe_key`) → Task 9's test suite.
- Repair-after-partial-completion (redelivery with `dedup_complete=false`) → Task 9's test suite.
- Missing-`session_id` inline fallback → Task 9's test suite.
- Fault injection ("a turn always gets a row" with missing `usage`) → Task 9's test suite.
- `data` column nullable migration → Task 1.
- Documentation → Task 11.
- Explicitly-deferred fast path (`previous_message_id`) → noted in Global
  Constraints, not silently dropped.
- `response_meta`'s `context_management.applied_edits` (NICE-tier, per
  the design's Field Reference appendix) is deliberately NOT threaded
  through `sse_reconstruct`/`store.py` in this plan — cut under the
  NICE rule (POC scope, don't gold-plate a field explicitly marked "cut
  first under pressure") rather than an oversight. Noting this
  explicitly rather than silently claiming full coverage.

**Placeholder scan:** no TBD/TODO; every step has runnable code or an
exact command with an expected result stated.

**Type/naming consistency:** `dedup.run_dedup_for_turn`'s parameter names
and return dict keys (`history_upto_pos`, `response_msg_pos`,
`divergence_detected`) match exactly between Task 8's implementation and
Task 9's `store.py` usage. `models.parse_record`'s return dict keys
(`request_meta`, `response_meta`, `system_chunks`, `tools`, `messages`)
match exactly between Task 3 and Tasks 9-10's usage.
`models.trim_content_blocks` (public, renamed from the original
`_trim_content_blocks`) is called identically from `parse_record`
(Task 3) and `store.ingest()` (Task 9) — this is what makes the
round-trip test in Task 7 an accurate simulation of what production code
actually does, not a parallel implementation that could drift from it.
`sse_reconstruct.reconstruct_response`'s return keys (`id`, `model`,
`content`, `stop_reason`, `usage`, `diagnostics`) match between Task 4
and Task 9. `log_fn(severity, message)` signature is consistent across
Tasks 3, 8, and 9's wiring. `insert_inline_fallback`'s parameter order
matches its one call site in Task 9 exactly.

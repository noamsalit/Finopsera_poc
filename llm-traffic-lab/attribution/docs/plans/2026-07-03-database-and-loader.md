# Token-Attribution DB & Loader Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Stand up a PostgreSQL container and a host-Python loader that ingests the mitmproxy capture JSONL into a 4-table schema keyed by session → turn, storing raw records verbatim and per-turn token counters.

**Architecture:** One Postgres container (named volume, schema applied via initdb). A host Python package (`loader/`) with a pure parsing module (`parse.py`, unit-tested, no DB) and a DB I/O module (`load.py`, integration-tested). Loader reads `data/mitm-subscription.jsonl`, inserts every record verbatim into `raw_data`, extracts `usage` from `/v1/messages` records into `token_counters`, upserts `sessions`, then finalizes derived `turn_index` / session aggregates. Idempotent (re-runnable) via a `dedupe_key`.

**Tech Stack:** Docker Compose, PostgreSQL 17, Python 3.12 (installed via winget), psycopg 3, pytest — deps isolated in a project venv (Task 0).

**Design source:** `llm-traffic-lab/attribution/docs/specs/01-database.md` (decisions), verified against real records in `data/mitm-subscription.jsonl`.

## Global Constraints

- Postgres 17, single container. DB `finops`, user `finops`, password `finops`, port `5432` published, named volume `finops-pgdata`.
- Exactly 4 tables: `sessions`, `raw_data`, `token_counters`, `turn_classification`.
- Tokens, not dollars. Five counters stored **un-summed**: `input_tokens`, `output_tokens`, `thinking_tokens`, `cache_read_tokens`, `cache_creation_tokens`. `thinking_tokens` is a **subset** of `output_tokens` — never add it on top.
- Raw record stored **verbatim** in `raw_data.data jsonb`.
- Loader is **host Python**, connects to `localhost:5432`. Idempotent (safe to re-run) via `raw_data.dedupe_key` (= response `request-id`, else `sha1:<hash of raw line>`).
- **Interpreter:** Python 3.12.10 is installed (winget, user scope). In every task below, `python` means the project venv interpreter created in Task 0 — invoke it as `.\.venv\Scripts\python` (PowerShell) from the `attribution/` directory. Bare `python …` in a fresh terminal also works, but the venv is the source of truth for deps.
- Every record → one `raw_data` row. Only `/v1/messages` (status 200) records → one `token_counters` row.
- **Pure observation:** read the JSONL only; never modify the capture pipeline.
- `data/` holds real org identifiers and is gitignored — never commit capture data.
- Wire field paths (verified): streaming usage = `response.sse_events[event=message_delta].data.usage`; `thinking_tokens` at `usage.output_tokens_details.thinking_tokens`; stop = `message_delta.data.delta.stop_reason`; ids = `message_start.data.message.{id,model}`. Non-streaming usage = `response.body.usage`; stop = `response.body.stop_reason`; ids = `response.body.{id,model}`. Session header `X-Claude-Code-Session-Id`; response headers `request-id`, `anthropic-organization-id`. Top-level `ts` is epoch-seconds float.

## File Structure

- `attribution/docker-compose.yml` — Postgres service + volume. (Create)
- `attribution/sql/001_schema.sql` — the 4 tables + indexes. (Create; mounted to initdb)
- `attribution/loader/__init__.py` — marks package. (Create, empty)
- `attribution/loader/parse.py` — pure parsing helpers, no DB. (Create)
- `attribution/loader/load.py` — DB I/O + orchestration + CLI. (Create)
- `attribution/loader/requirements.txt` — psycopg, pytest. (Create in Task 0)
- `attribution/.venv/` — project virtualenv (Task 0; already covered by the repo's `.venv/` gitignore rule — not committed).
- `attribution/loader/tests/__init__.py` — (Create, empty)
- `attribution/loader/tests/fixtures.py` — sample records. (Create)
- `attribution/loader/tests/test_parse.py` — unit tests (no DB). (Create)
- `attribution/loader/tests/test_load.py` — integration test (needs container). (Create)

All Python commands run from the `attribution/` directory so `loader` is an importable package.

---

### Task 0: Python venv + dependencies

Python 3.12.10 is already installed (winget, user scope). This task isolates the
loader's dependencies in a project venv so nothing pollutes global site-packages.

**Files:**
- Create: `attribution/loader/requirements.txt`
- Create: `attribution/.venv/` (virtualenv; gitignored by the existing `.venv/` rule)

**Interfaces:**
- Consumes: nothing.
- Produces: `attribution/.venv/` with `psycopg` + `pytest` installed. All later tasks invoke `.\.venv\Scripts\python`.

- [ ] **Step 1: Confirm the real interpreter (bypass the Store stub)**

In this environment bare `python` resolves to the Microsoft Store stub (exits 49, does nothing). Use the absolute path to the winget-installed interpreter:
Run (from `attribution/`, PowerShell): `& "$env:LOCALAPPDATA\Programs\Python\Python312\python.exe" --version`
Expected: `Python 3.12.10`.

- [ ] **Step 2: Write the requirements file**

Create `attribution/loader/requirements.txt`:
```
psycopg[binary]>=3.1
pytest>=8.0
```

- [ ] **Step 3: Create the venv (use the absolute interpreter path)**

Run (from `attribution/`, PowerShell): `& "$env:LOCALAPPDATA\Programs\Python\Python312\python.exe" -m venv .venv`
Expected: `attribution/.venv/` is created (contains `Scripts\python.exe`). After this, always invoke `.\.venv\Scripts\python` — a real interpreter, independent of PATH.

- [ ] **Step 4: Install dependencies into the venv**

Run (from `attribution/`): `.\.venv\Scripts\python -m pip install -r loader/requirements.txt`
Expected: `psycopg` and `pytest` install successfully.

- [ ] **Step 5: Sanity-check the imports**

Run: `.\.venv\Scripts\python -c "import psycopg, pytest; print('ok')"`
Expected: prints `ok`.

- [ ] **Step 6: Commit**

```bash
git add attribution/loader/requirements.txt
git commit -m "chore(attribution): loader venv dependencies (psycopg, pytest)"
```
(`.venv/` is gitignored — only `requirements.txt` is committed.)

---

### Task 1: Postgres container + schema

**Files:**
- Create: `attribution/docker-compose.yml`
- Create: `attribution/sql/001_schema.sql`

**Interfaces:**
- Consumes: nothing.
- Produces: a running DB on `localhost:5432` (db/user/pass `finops`) with tables `sessions`, `raw_data`, `token_counters`, `turn_classification`. `raw_data.dedupe_key` is UNIQUE; `token_counters.raw_id` is UNIQUE. These uniqueness constraints are what later tasks rely on for idempotent `ON CONFLICT`.

- [ ] **Step 1: Write the compose file**

Create `attribution/docker-compose.yml`:
```yaml
services:
  postgres:
    image: postgres:17
    container_name: finops-postgres
    environment:
      POSTGRES_DB: finops
      POSTGRES_USER: finops
      POSTGRES_PASSWORD: finops
    ports:
      - "5432:5432"
    volumes:
      - finops-pgdata:/var/lib/postgresql/data
      - ./sql:/docker-entrypoint-initdb.d:ro
    healthcheck:
      test: ["CMD-SHELL", "pg_isready -U finops -d finops"]
      interval: 5s
      timeout: 3s
      retries: 10

volumes:
  finops-pgdata:
```

- [ ] **Step 2: Write the schema SQL**

Create `attribution/sql/001_schema.sql`:
```sql
-- Token-attribution phase 1 schema. See attribution/docs/specs/01-database.md.

create table if not exists sessions (
  session_id     text primary key,           -- x-claude-code-session-id (NOT random)
  account_user   text,                        -- resolved identity (org uuid for now)
  started_at     timestamptz,
  updated_at     timestamptz,
  turn_count     int default 0,
  classification jsonb,                        -- SESSION-level activity (filled later)
  task_ids       jsonb                         -- LIST of task ids (filled later)
);

create table if not exists raw_data (
  id           bigserial primary key,
  dedupe_key   text not null unique,           -- request-id or sha1:<hash> (idempotency)
  account_user text,
  session_id   text references sessions(session_id),
  captured_at  timestamptz,
  request_id   text,
  path         text,
  data         jsonb not null,                 -- THE RAW capture, verbatim
  ingested_at  timestamptz default now()
);
create index if not exists raw_data_data_gin on raw_data using gin (data);
create index if not exists raw_data_session on raw_data (session_id);
create index if not exists raw_data_request_id on raw_data (request_id);

create table if not exists token_counters (
  id            bigserial primary key,
  raw_id        bigint not null references raw_data(id) unique,  -- one per turn
  session_id    text references sessions(session_id),
  turn_index    int,                            -- filled by finalize (window)
  ts            timestamptz,
  model         text,
  stop_reason   text,
  message_id    text,
  input_tokens          int default 0,
  output_tokens         int default 0,          -- INCLUDES thinking_tokens
  thinking_tokens       int default 0,          -- subset of output_tokens
  cache_read_tokens     int default 0,
  cache_creation_tokens int default 0
);
create index if not exists token_counters_session on token_counters (session_id, turn_index);

create table if not exists turn_classification (
  id             bigserial primary key,
  raw_id         bigint not null references raw_data(id),
  session_id     text references sessions(session_id),
  classification jsonb not null,
  created_at     timestamptz default now()
);
```

> **initdb caveat:** the `./sql` mount at `/docker-entrypoint-initdb.d` runs **only when the `finops-pgdata` volume is empty** (first `up`). If you edit `001_schema.sql` later, `docker compose up` will **silently apply nothing**. To re-init: `docker compose down -v` (drops the volume) then `docker compose up -d`. Don't let this become a debugging trap.

- [ ] **Step 3: Bring the container up**

Run (from `attribution/`): `docker compose up -d`
Expected: `finops-postgres` starts; `docker compose ps` shows it `healthy` within ~15s.

- [ ] **Step 4: Verify the 4 tables exist**

Run: `docker compose exec -T postgres psql -U finops -d finops -c "\dt"`
Expected: lists exactly `sessions`, `raw_data`, `token_counters`, `turn_classification`.

- [ ] **Step 5: Verify token_counters columns**

Run: `docker compose exec -T postgres psql -U finops -d finops -c "\d token_counters"`
Expected: columns include `thinking_tokens`, `cache_read_tokens`, `cache_creation_tokens`, and `raw_id` shows a UNIQUE constraint.

- [ ] **Step 6: Commit**

```bash
git add attribution/docker-compose.yml attribution/sql/001_schema.sql
git commit -m "feat(attribution): postgres container + token-attribution schema"
```

---

### Task 2: Pure parsing module (`parse.py`)

**Files:**
- Create: `attribution/loader/__init__.py` (empty)
- Create: `attribution/loader/parse.py`
- Create: `attribution/loader/tests/__init__.py` (empty)
- Create: `attribution/loader/tests/fixtures.py`
- Test: `attribution/loader/tests/test_parse.py`
- (`requirements.txt` already created in Task 0.)

**Interfaces:**
- Consumes: nothing (pure functions over dicts).
- Produces (used by Task 3):
  - `iter_records(path: str) -> Iterator[tuple[str, dict]]` — `(raw_line, record)` per valid JSON line; malformed lines skipped.
  - `record_meta(rec: dict, raw_line: str) -> dict` — keys `session_id, request_id, account_user, path, captured_at (datetime|None), dedupe_key`.
  - `is_message_call(rec: dict) -> bool`.
  - `extract_usage(rec: dict) -> dict | None` — keys `input_tokens, output_tokens, thinking_tokens, cache_read_tokens, cache_creation_tokens, stop_reason, message_id, model`; `None` when not a usable message call.
  - `header_get(headers: dict, name: str) -> str | None` (case-insensitive).

- [ ] **Step 1: Create empty package markers**

Create `attribution/loader/__init__.py` (empty file) and `attribution/loader/tests/__init__.py` (empty file).

- [ ] **Step 2: Create test fixtures**

Create `attribution/loader/tests/fixtures.py`:
```python
"""Sample capture records, structurally faithful to real wire shapes."""

STREAM_MSG = {
    "ts": 1782974580.5,
    "request": {
        "path": "/v1/messages?beta=true",
        "headers": {"X-Claude-Code-Session-Id": "TEST-SESSION"},
        "body": {"model": "claude-opus-4-8"},
    },
    "response": {
        "status": 200,
        "is_stream": True,
        "headers": {"request-id": "req_TEST_STREAM", "anthropic-organization-id": "org-test"},
        "sse_events": [
            {"event": "message_start", "data": {"message": {
                "id": "msg_test1", "model": "claude-opus-4-8",
                # real shape carries extra keys we must ignore; output_tokens here is PARTIAL
                "usage": {"input_tokens": 4477, "cache_read_input_tokens": 21915,
                          "cache_creation_input_tokens": 4103, "output_tokens": 6,
                          "cache_creation": {"ephemeral_5m_input_tokens": 0,
                                             "ephemeral_1h_input_tokens": 4103},
                          "service_tier": "standard", "inference_geo": "not_available"}}}},
            {"event": "message_delta", "data": {
                "delta": {"stop_reason": "end_turn"},
                # message_delta carries the FINAL usage, plus extra keys (iterations, ...) we ignore
                "usage": {"input_tokens": 4477, "cache_read_input_tokens": 21915,
                          "cache_creation_input_tokens": 4103, "output_tokens": 229,
                          "output_tokens_details": {"thinking_tokens": 37},
                          "service_tier": "standard",
                          "iterations": [{"input_tokens": 4477, "output_tokens": 229,
                                          "type": "message"}]}}},
            {"event": "message_stop", "data": {}},
        ],
    },
}

NON_STREAM_MSG = {
    "ts": 1782974590.0,
    "request": {
        "path": "/v1/messages",
        "headers": {"X-Claude-Code-Session-Id": "TEST-SESSION"},
        "body": {"model": "claude-haiku-4-5-20251001"},
    },
    "response": {
        "status": 200,
        "is_stream": False,
        "headers": {"request-id": "req_TEST_NONSTREAM", "anthropic-organization-id": "org-test"},
        "body": {"id": "msg_test2", "model": "claude-haiku-4-5-20251001",
                 "stop_reason": "max_tokens",
                 "usage": {"input_tokens": 8, "cache_read_input_tokens": 0,
                           "cache_creation_input_tokens": 0, "output_tokens": 1}},
    },
}

NON_MESSAGE = {
    "ts": 1782974570.0,
    "request": {"path": "/api/eval", "headers": {"X-Claude-Code-Session-Id": "TEST-SESSION"}},
    "response": {"status": 200, "is_stream": False,
                 "headers": {"request-id": "req_TEST_OP"}, "body": {"flags": {}}},
}
```

- [ ] **Step 3: Write the failing tests for `parse.py`**

Create `attribution/loader/tests/test_parse.py`:
```python
from datetime import datetime, timezone

from loader import parse
from loader.tests.fixtures import STREAM_MSG, NON_STREAM_MSG, NON_MESSAGE


def test_extract_usage_streaming():
    u = parse.extract_usage(STREAM_MSG)
    assert u == {
        "input_tokens": 4477, "output_tokens": 229, "thinking_tokens": 37,
        "cache_read_tokens": 21915, "cache_creation_tokens": 4103,
        "stop_reason": "end_turn", "message_id": "msg_test1", "model": "claude-opus-4-8",
    }


def test_extract_usage_non_streaming():
    u = parse.extract_usage(NON_STREAM_MSG)
    assert u["input_tokens"] == 8
    assert u["output_tokens"] == 1
    assert u["thinking_tokens"] == 0
    assert u["stop_reason"] == "max_tokens"
    assert u["message_id"] == "msg_test2"


def test_extract_usage_non_message_returns_none():
    assert parse.extract_usage(NON_MESSAGE) is None
    assert parse.is_message_call(NON_MESSAGE) is False


def test_is_message_call_matches_base_path_only():
    # exact base path (query string allowed), but NOT sub-resources
    assert parse.is_message_call({"request": {"path": "/v1/messages?beta=true"},
                                  "response": {"status": 200}}) is True
    assert parse.is_message_call({"request": {"path": "/v1/messages/count_tokens"},
                                  "response": {"status": 200}}) is False
    assert parse.is_message_call({"request": {"path": "/v1/messages/batches"},
                                  "response": {"status": 200}}) is False


def test_header_get_is_case_insensitive():
    h = {"X-Claude-Code-Session-Id": "abc"}
    assert parse.header_get(h, "x-claude-code-session-id") == "abc"
    assert parse.header_get(h, "missing") is None


def test_record_meta_fields():
    m = parse.record_meta(STREAM_MSG, "rawline")
    assert m["session_id"] == "TEST-SESSION"
    assert m["request_id"] == "req_TEST_STREAM"
    assert m["account_user"] == "org-test"
    assert m["path"] == "/v1/messages?beta=true"
    assert m["dedupe_key"] == "req_TEST_STREAM"
    assert m["captured_at"] == datetime.fromtimestamp(1782974580.5, tz=timezone.utc)


def test_dedupe_key_falls_back_to_hash():
    rec = {"response": {"headers": {}}}
    assert parse.dedupe_key(rec, "the-raw-line").startswith("sha1:")
```

- [ ] **Step 4: Run the tests to verify they fail**

Run (from `attribution/`): `.\.venv\Scripts\python -m pytest loader/tests/test_parse.py -v`
Expected: FAIL — `ModuleNotFoundError: No module named 'loader.parse'` (or `AttributeError`).

- [ ] **Step 5: Implement `parse.py`**

Create `attribution/loader/parse.py`:
```python
"""Pure parsing helpers for the mitm capture JSONL. No DB access."""
from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from typing import Iterator, Optional


def iter_lines(path: str) -> Iterator[str]:
    with open(path, "r", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if line:
                yield line


def parse_line(line: str) -> Optional[dict]:
    try:
        obj = json.loads(line)
        return obj if isinstance(obj, dict) else None
    except (ValueError, TypeError):
        return None


def iter_records(path: str) -> Iterator[tuple[str, dict]]:
    """Yield (raw_line, record) for each valid JSON object line; skip malformed."""
    for line in iter_lines(path):
        rec = parse_line(line)
        if rec is not None:
            yield line, rec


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


def dedupe_key(rec: dict, raw_line: str) -> str:
    resp_headers = (rec.get("response", {}) or {}).get("headers", {}) or {}
    rid = header_get(resp_headers, "request-id")
    if rid:
        return rid
    return "sha1:" + hashlib.sha1(raw_line.encode("utf-8")).hexdigest()


def record_meta(rec: dict, raw_line: str) -> dict:
    req = rec.get("request", {}) or {}
    resp = rec.get("response", {}) or {}
    req_headers = req.get("headers", {}) or {}
    resp_headers = resp.get("headers", {}) or {}
    return {
        "session_id": header_get(req_headers, "x-claude-code-session-id"),
        "request_id": header_get(resp_headers, "request-id"),
        "account_user": header_get(resp_headers, "anthropic-organization-id"),
        "path": req.get("path"),
        "captured_at": to_dt(rec.get("ts")),
        "dedupe_key": dedupe_key(rec, raw_line),
    }


def is_message_call(rec: dict) -> bool:
    path = (rec.get("request", {}) or {}).get("path", "") or ""
    status = (rec.get("response", {}) or {}).get("status")
    base = path.split("?", 1)[0]  # strip query string
    # exact endpoint only — excludes /v1/messages/count_tokens, /v1/messages/batches
    return base == "/v1/messages" and status == 200


def _usage_row(usage: dict, stop_reason, message_id, model) -> dict:
    details = usage.get("output_tokens_details", {}) or {}
    return {
        "input_tokens": usage.get("input_tokens", 0) or 0,
        "output_tokens": usage.get("output_tokens", 0) or 0,
        "thinking_tokens": details.get("thinking_tokens", 0) or 0,
        "cache_read_tokens": usage.get("cache_read_input_tokens", 0) or 0,
        "cache_creation_tokens": usage.get("cache_creation_input_tokens", 0) or 0,
        "stop_reason": stop_reason,
        "message_id": message_id,
        "model": model,
    }


def extract_usage(rec: dict) -> Optional[dict]:
    if not is_message_call(rec):
        return None
    resp = rec.get("response", {}) or {}
    if resp.get("is_stream"):
        events = resp.get("sse_events", []) or []
        md = next((e for e in events if e.get("event") == "message_delta"), None)
        ms = next((e for e in events if e.get("event") == "message_start"), None)
        if md is None:
            return None
        usage = (md.get("data", {}) or {}).get("usage", {}) or {}
        stop = ((md.get("data", {}) or {}).get("delta", {}) or {}).get("stop_reason")
        msg = ((ms or {}).get("data", {}) or {}).get("message", {}) or {}
        return _usage_row(usage, stop, msg.get("id"), msg.get("model"))
    body = resp.get("body", {}) or {}
    usage = body.get("usage", {}) or {}
    if not usage:
        return None
    return _usage_row(usage, body.get("stop_reason"), body.get("id"), body.get("model"))
```

- [ ] **Step 6: Run the tests to verify they pass**

Run (from `attribution/`): `.\.venv\Scripts\python -m pytest loader/tests/test_parse.py -v`
Expected: PASS (7 passed).

- [ ] **Step 7: Commit**

```bash
git add attribution/loader/__init__.py attribution/loader/parse.py attribution/loader/tests/__init__.py attribution/loader/tests/fixtures.py attribution/loader/tests/test_parse.py
git commit -m "feat(attribution): pure JSONL parsing module with unit tests"
```

---

### Task 3: DB loader (`load.py`)

**Files:**
- Create: `attribution/loader/load.py`
- Test: `attribution/loader/tests/test_load.py`

**Interfaces:**
- Consumes: `loader.parse.{iter_records, record_meta, extract_usage}`; the schema/uniqueness from Task 1.
- Produces:
  - `load_file(path: str, dsn: str = DEFAULT_DSN) -> dict` — returns `{"records": int, "raw_inserted": int, "counters_inserted": int}` (records seen; rows **actually** inserted — 0 on an idempotent re-run). Idempotent.
  - `DEFAULT_DSN` — `host=localhost port=5432 dbname=finops user=finops password=finops` (overridable via env `FINOPS_DSN`).

- [ ] **Step 1: Write the failing integration test**

Create `attribution/loader/tests/test_load.py`:
```python
import json
import os

import psycopg
import pytest

from loader import load
from loader.tests.fixtures import STREAM_MSG, NON_STREAM_MSG, NON_MESSAGE

SESSION = "TEST-SESSION"


def _cleanup(dsn):
    with psycopg.connect(dsn) as conn, conn.cursor() as cur:
        cur.execute("delete from token_counters where session_id=%s", (SESSION,))
        cur.execute("delete from turn_classification where session_id=%s", (SESSION,))
        cur.execute("delete from raw_data where session_id=%s", (SESSION,))
        cur.execute("delete from sessions where session_id=%s", (SESSION,))
        conn.commit()


@pytest.fixture()
def dsn():
    d = load.DEFAULT_DSN
    try:
        psycopg.connect(d).close()
    except Exception:
        pytest.skip("Postgres not reachable on localhost:5432 (run docker compose up -d)")
    _cleanup(d)
    yield d
    _cleanup(d)


def _write_jsonl(tmp_path):
    p = tmp_path / "sample.jsonl"
    with open(p, "w", encoding="utf-8") as fh:
        for rec in (NON_MESSAGE, STREAM_MSG, NON_STREAM_MSG):
            fh.write(json.dumps(rec) + "\n")
    return str(p)


def test_load_inserts_expected_rows(dsn, tmp_path):
    path = _write_jsonl(tmp_path)
    load.load_file(path, dsn)
    with psycopg.connect(dsn) as conn, conn.cursor() as cur:
        cur.execute("select count(*) from raw_data where session_id=%s", (SESSION,))
        assert cur.fetchone()[0] == 3
        cur.execute("select count(*) from token_counters where session_id=%s", (SESSION,))
        assert cur.fetchone()[0] == 2
        cur.execute("select thinking_tokens, output_tokens from token_counters "
                    "where message_id='msg_test1'")
        assert cur.fetchone() == (37, 229)
        cur.execute("select turn_count from sessions where session_id=%s", (SESSION,))
        assert cur.fetchone()[0] == 2


def test_load_is_idempotent(dsn, tmp_path):
    path = _write_jsonl(tmp_path)
    load.load_file(path, dsn)
    second = load.load_file(path, dsn)  # second run must not duplicate
    # honest counts: the re-run inserts nothing new
    assert second["raw_inserted"] == 0
    assert second["counters_inserted"] == 0
    with psycopg.connect(dsn) as conn, conn.cursor() as cur:
        cur.execute("select count(*) from raw_data where session_id=%s", (SESSION,))
        assert cur.fetchone()[0] == 3
        cur.execute("select count(*) from token_counters where session_id=%s", (SESSION,))
        assert cur.fetchone()[0] == 2


def test_account_user_backfilled_when_first_record_lacks_org(dsn, tmp_path):
    # session whose FIRST record is a non-message call without the org header
    import json as _json
    first = {"ts": 1782974560.0,
             "request": {"path": "/api/eval", "headers": {"X-Claude-Code-Session-Id": SESSION}},
             "response": {"status": 200, "is_stream": False,
                          "headers": {"request-id": "req_TEST_FIRST"}, "body": {}}}
    p = tmp_path / "ordered.jsonl"
    with open(p, "w", encoding="utf-8") as fh:
        for rec in (first, STREAM_MSG):  # org header only arrives on the 2nd record
            fh.write(_json.dumps(rec) + "\n")
    load.load_file(str(p), dsn)
    with psycopg.connect(dsn) as conn, conn.cursor() as cur:
        cur.execute("select account_user from sessions where session_id=%s", (SESSION,))
        assert cur.fetchone()[0] == "org-test"  # backfilled, not NULL
```

- [ ] **Step 2: Run the test to verify it fails**

Run (from `attribution/`): `.\.venv\Scripts\python -m pytest loader/tests/test_load.py -v`
Expected: FAIL — `ModuleNotFoundError: No module named 'loader.load'`.

- [ ] **Step 3: Implement `load.py`**

Create `attribution/loader/load.py`:
```python
"""Load the mitm capture JSONL into Postgres. Host Python; idempotent."""
from __future__ import annotations

import os
import sys
from typing import Optional

import psycopg
from psycopg.types.json import Jsonb

from loader import parse

DEFAULT_DSN = os.environ.get(
    "FINOPS_DSN",
    "host=localhost port=5432 dbname=finops user=finops password=finops",
)


def ensure_session(cur, session_id: Optional[str], account_user: Optional[str]) -> None:
    if not session_id:
        return
    cur.execute(
        "insert into sessions (session_id, account_user) values (%s, %s) "
        "on conflict (session_id) do nothing",
        (session_id, account_user),
    )


def insert_raw(cur, rec: dict, meta: dict) -> tuple[int, bool]:
    """Insert (or no-op update) the raw row. Returns (id, inserted) where
    `inserted` is True only for a genuinely new row (xmax = 0 trick)."""
    cur.execute(
        """
        insert into raw_data
          (dedupe_key, account_user, session_id, captured_at, request_id, path, data)
        values (%s, %s, %s, %s, %s, %s, %s)
        on conflict (dedupe_key) do update set ingested_at = raw_data.ingested_at
        returning id, (xmax = 0) as inserted
        """,
        (meta["dedupe_key"], meta["account_user"], meta["session_id"],
         meta["captured_at"], meta["request_id"], meta["path"], Jsonb(rec)),
    )
    row = cur.fetchone()
    return row[0], row[1]


def insert_counters(cur, raw_id: int, session_id: Optional[str], usage: dict, captured_at) -> int:
    """Insert one counter row. Returns 1 if inserted, 0 if it already existed."""
    cur.execute(
        """
        insert into token_counters
          (raw_id, session_id, ts, model, stop_reason, message_id,
           input_tokens, output_tokens, thinking_tokens,
           cache_read_tokens, cache_creation_tokens)
        values (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
        on conflict (raw_id) do nothing
        """,
        (raw_id, session_id, captured_at, usage["model"], usage["stop_reason"],
         usage["message_id"], usage["input_tokens"], usage["output_tokens"],
         usage["thinking_tokens"], usage["cache_read_tokens"], usage["cache_creation_tokens"]),
    )
    return cur.rowcount


def finalize(cur) -> None:
    # Backfill account_user for sessions whose first record lacked the org header
    # (ensure_session uses DO NOTHING, so the first record's value sticks — this
    # makes identity order-independent).
    cur.execute("""
        update sessions se set account_user = coalesce(se.account_user, r.org)
        from (select session_id, max(account_user) org from raw_data
              where account_user is not null group by session_id) r
        where se.session_id = r.session_id and se.account_user is null
    """)
    cur.execute("""
        update token_counters tc set turn_index = s.rn
        from (select id, row_number() over (partition by session_id order by ts, id) rn
              from token_counters) s
        where tc.id = s.id
    """)
    cur.execute("""
        update sessions se set turn_count = coalesce(t.cnt, 0)
        from (select session_id, count(*) cnt from token_counters group by session_id) t
        where se.session_id = t.session_id
    """)
    cur.execute("""
        update sessions se set started_at = r.mn, updated_at = r.mx
        from (select session_id, min(captured_at) mn, max(captured_at) mx
              from raw_data where session_id is not null group by session_id) r
        where se.session_id = r.session_id
    """)


def load_file(path: str, dsn: str = DEFAULT_DSN) -> dict:
    counts = {"records": 0, "raw_inserted": 0, "counters_inserted": 0}
    with psycopg.connect(dsn) as conn:
        with conn.cursor() as cur:
            for raw_line, rec in parse.iter_records(path):
                counts["records"] += 1
                meta = parse.record_meta(rec, raw_line)
                ensure_session(cur, meta["session_id"], meta["account_user"])
                raw_id, inserted = insert_raw(cur, rec, meta)
                if inserted:
                    counts["raw_inserted"] += 1
                usage = parse.extract_usage(rec)
                if usage is not None:
                    counts["counters_inserted"] += insert_counters(
                        cur, raw_id, meta["session_id"], usage, meta["captured_at"])
            finalize(cur)
        conn.commit()
    return counts


if __name__ == "__main__":
    target = sys.argv[1] if len(sys.argv) > 1 else "../data/mitm-subscription.jsonl"
    print(load_file(target))
```

- [ ] **Step 4: Ensure the container is up, then run the test to verify it passes**

Run (from `attribution/`):
```bash
docker compose up -d
.\.venv\Scripts\python -m pytest loader/tests/test_load.py -v
```
Expected: PASS (3 passed). (If Postgres is unreachable the tests SKIP — bring the container up first.)

- [ ] **Step 5: Commit**

```bash
git add attribution/loader/load.py attribution/loader/tests/test_load.py
git commit -m "feat(attribution): idempotent Postgres loader with integration tests"
```

---

### Task 4: Load real capture + verify totals

**Files:** none created (verification task).

**Interfaces:**
- Consumes: `loader.load.load_file`, the running container, `data/mitm-subscription.jsonl`.
- Produces: a populated DB whose `sum(output_tokens)` matches an independent count over the JSONL.

- [ ] **Step 1: Run the loader over the real capture** (deps installed in Task 0)

Run (from `attribution/`): `.\.venv\Scripts\python -m loader.load ../data/mitm-subscription.jsonl`
Expected: prints a dict like `{'records': 108, 'raw_inserted': 108, 'counters_inserted': 39}` (numbers grow with capture; `counters_inserted` = number of `/v1/messages` calls). Run it a **second time** and confirm `{'raw_inserted': 0, 'counters_inserted': 0}` — proof of idempotency on real data.

- [ ] **Step 2: Independent count of output tokens from the JSONL (PowerShell)**

Run (PowerShell, from `attribution/`):
```powershell
$lines = Get-Content ..\data\mitm-subscription.jsonl
$sum = 0
foreach ($l in $lines) {
  try { $r = $l | ConvertFrom-Json } catch { continue }
  # mirror the loader's is_message_call EXACTLY (exact base path + 200) so this
  # oracle independently exercises the endpoint filter, not just the usage math
  $base = ($r.request.path -split '\?')[0]
  if ($base -ne '/v1/messages' -or $r.response.status -ne 200) { continue }
  if ($r.response.is_stream) {
    $md = $r.response.sse_events | Where-Object { $_.event -eq 'message_delta' } | Select-Object -First 1
    if ($md) { $sum += [int]$md.data.usage.output_tokens }
  } else {
    $sum += [int]$r.response.body.usage.output_tokens
  }
}
"JSONL output_tokens total = $sum"
```
Note the printed total.

- [ ] **Step 3: Compare against the DB total**

Run: `docker compose exec -T postgres psql -U finops -d finops -c "select sum(output_tokens) from token_counters;"`
Expected: equals the PowerShell total from Step 2. If they differ, debug `extract_usage` before proceeding (use superpowers:systematic-debugging).

- [ ] **Step 4: Eyeball the per-session rollup**

Run:
```bash
docker compose exec -T postgres psql -U finops -d finops -c "select session_id, turn_count, sum(c.output_tokens) out, sum(c.thinking_tokens) think, sum(c.cache_read_tokens) cread from token_counters c join sessions using (session_id) group by session_id, turn_count;"
```
Expected: one row per session with sane counts (thinking ≤ output; cache_read large relative to input).

---

## Self-Review (spec coverage)

- **DB in a container** → Task 1. ✓
- **4-table schema (sessions + classification + task_ids; raw verbatim; token_counters; per-turn classification)** → Task 1 DDL. ✓ (`classification`/`task_ids`/`turn_classification` created now, populated in later steps #2–#5.)
- **Keyed user → session → turn** → `sessions` PK, `raw_data.session_id`, `token_counters.turn_index`. ✓
- **Tokens un-summed, thinking as subset** → `token_counters` five columns; `_usage_row` maps `output_tokens_details.thinking_tokens`. ✓
- **Loader JSONL → DB, host Python, idempotent** → Tasks 2–3; `dedupe_key` + `ON CONFLICT`. ✓
- **Fetch via SQL** → Task 4 rollups over `psql`. ✓
- **Placeholder scan:** no TBD/TODO; every code step shows full code. ✓
- **Type consistency:** `extract_usage` keys match `insert_counters` params; `record_meta` keys match `insert_raw`/`ensure_session` args; `insert_raw -> (id, bool)` and `insert_counters -> int` are unpacked correctly in `load_file`. ✓

## Review fixes incorporated (2026-07-03 plan review)
- **Python setup** → Task 0 (venv + deps). The "Python not installed" blocker was resolved earlier this session (winget CPython 3.12.10); Task 0 now only isolates deps.
- **`account_user` order-dependence** → `finalize()` backfills it from any record in the session, made order-independent; covered by `test_account_user_backfilled_when_first_record_lacks_org`.
- **Honest re-run counts** → `insert_raw` reports real inserts via `xmax = 0`; `insert_counters` returns `rowcount`; `load_file` returns `raw_inserted`/`counters_inserted`; verified in `test_load_is_idempotent` and Task 4 Step 1 (2nd run).
- **initdb-only-on-empty-volume** → caveat noted in Task 1 (`down -v` to re-init).
- **`raw_data(request_id)` index** → restored (design fidelity).
- **`is_message_call` substring** → tightened to exact base path; excludes `/count_tokens` & `/batches`; covered by `test_is_message_call_matches_base_path_only`.
- **Fixture realism** → streaming fixture now carries the real extra usage keys (`service_tier`, nested `cache_creation`, `iterations`) to prove extraction ignores them.

## Known behavior (by design)
A truncated streaming turn (`message_start` present but no `message_delta` — stream
cut before final usage) stores its `raw_data` row but **no** `token_counters` row,
because no final usage exists to record. Such turns are therefore absent from token
totals. None occur in the current capture; noted so it isn't mistaken for a bug later.

## Out of scope (later steps)
Activity classification population (#3), ticket regex + Jira/git correlation (#2/#4/#5), ground-truth table, pricing/dollars, REST API / dashboard, proxy-direct-to-DB ingest. `classification`, `task_ids`, and `turn_classification` remain empty after this plan.

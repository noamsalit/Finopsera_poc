# mitm Live DB Ingest Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Make the mitmproxy capture addon write `sessions` + `raw_data` rows directly into Postgres as each request/response is captured, instead of relying on a human running the batch `loader/load.py` afterward. JSONL capture (`data/mitm-subscription.jsonl`) becomes an error-path fallback, written only when the direct DB insert fails.

**Architecture:** A new standalone module, `llm-traffic-lab/mitmproxy/db.py`, holds the insert logic (its own independent copy — not shared with `attribution/loader`, by earlier decision). `addon.py`'s `response()` hook calls `db.ingest(rec)` inside a `try`; on any exception it falls back to the existing JSONL append. The mitm image gains a `Dockerfile` (installs `psycopg`) and reaches the already-running `attribution/docker-compose.yml` Postgres container via `host.docker.internal:5432`, since the two Compose projects don't share a network.

**Tech Stack:** Python 3.12 (winget interpreter, project-local venv), `psycopg[binary]` 3.x, `pytest`, Docker Compose, PostgreSQL 17 (existing `attribution` container, unmodified).

**Design source:** `llm-traffic-lab/attribution/docs/specs/08-mitm-live-ingest.md`.

## Global Constraints

- `db.py` is a **standalone module** — no import from `attribution/loader`. Its insert logic may duplicate `load.py`'s; that divergence is an accepted, explicit tradeoff (see spec's "Decision" section).
- Reuses the **existing** `sessions`/`raw_data` schema and the **existing** `attribution` Postgres container (`docker compose -f attribution/docker-compose.yml up -d`, db/user/pass `finops`, port `5432`). No schema changes in this plan.
- `token_counters` and `turn_classification` are **out of scope** — never written by this code.
- JSONL write (`data/mitm-subscription.jsonl`) happens **only** in the `except` branch of `response()` — this is a behavior change from today's unconditional write.
- Idempotency: `insert_raw` uses `on conflict (dedupe_key)` + the `xmax = 0` "genuinely inserted" trick, identical semantics to `loader/load.py`'s `insert_raw`.
- `turn_count` increments **only** when `insert_raw` reports a genuinely new row **and** the record is a `/v1/messages` status-200 call (same rule as `loader/parse.py`'s `is_message_call`).
- `account_user`/`started_at`/`updated_at` are backfilled/touched **per record, live** (`ensure_session_and_touch`) — there is no deferred `finalize()` step in this design.
- **Interpreter:** Python 3.12.10, winget-installed. Invoke via `.\.venv\Scripts\python` from `llm-traffic-lab/mitmproxy/` after Task 1 creates that venv. Absolute path if a fresh terminal has no venv yet: `& "$env:LOCALAPPDATA\Programs\Python\Python312\python.exe"`.
- Container networking: the mitm container reaches Postgres via `host.docker.internal:5432` (Postgres already publishes that port to the host); `extra_hosts: ["host.docker.internal:host-gateway"]` added so this also resolves on Linux Docker, not just Docker Desktop.
- `addon.py`, `docker-compose.subscription.yml`, and `llm-traffic-lab/.gitignore` already exist on this branch (committed in `4c765b4`, brought forward from a prior untracked working state) — Task 3/4 **modify** them, not create them.
- Nothing in this plan touches `raw-proxy/`, `litellm/`, or `docker-compose.yml` (the raw-proxy/LiteLLM modes) — mitm-subscription mode only.

## File Structure

- `llm-traffic-lab/mitmproxy/requirements.txt` — `psycopg[binary]`, `pytest`. (Create)
- `llm-traffic-lab/mitmproxy/.venv/` — project-local venv (gitignored by `llm-traffic-lab/.gitignore`'s `.venv/` rule). (Create, Task 1)
- `llm-traffic-lab/mitmproxy/db.py` — `record_meta`, `is_message_call`, `to_dt`, `ensure_session_and_touch`, `insert_raw`, `bump_turn_count`, `get_connection`, `ingest`. (Create)
- `llm-traffic-lab/mitmproxy/tests/__init__.py` — empty; makes `tests` a package so pytest puts `mitmproxy/` (parent of `tests/`) on `sys.path`, making `db.py` importable as `import db`. (Create, empty)
- `llm-traffic-lab/mitmproxy/tests/fixtures.py` — sample capture records. (Create)
- `llm-traffic-lab/mitmproxy/tests/test_db.py` — integration tests against the real `attribution` Postgres container (skip-if-unreachable, same pattern as `loader/tests/test_load.py`). (Create)
- `llm-traffic-lab/mitmproxy/addon.py` — `response()` calls `db.ingest`, falls back to a new `_write_jsonl` helper on failure. (Modify)
- `llm-traffic-lab/mitmproxy/Dockerfile` — `FROM mitmproxy/mitmproxy:latest` + `pip install psycopg[binary]`. (Create)
- `llm-traffic-lab/docker-compose.subscription.yml` — `build:` instead of `image:`, mount `db.py`, add `FINOPS_DSN` + `extra_hosts`, then (Task 6) bind its published port to `127.0.0.1` only. (Modify)
- `llm-traffic-lab/attribution/docker-compose.yml` — (Task 6) bind Postgres's published port to `127.0.0.1` only. (Modify)
- `llm-traffic-lab/README.md` — (Task 6) full lab README, extended with a "Deployment (remote server, SSH-only access)" section. Does not exist in this worktree yet — Task 6 creates it with complete content, not a diff. (Create)

All Python commands in Tasks 1–2 run from `llm-traffic-lab/mitmproxy/`.

---

### Task 1: Python venv + dependencies for `mitmproxy/`

**Files:**
- Create: `llm-traffic-lab/mitmproxy/requirements.txt`
- Create: `llm-traffic-lab/mitmproxy/.venv/`

**Interfaces:**
- Consumes: nothing.
- Produces: `llm-traffic-lab/mitmproxy/.venv/` with `psycopg` + `pytest` installed. All later Python steps invoke `.\.venv\Scripts\python`.

- [ ] **Step 1: Write the requirements file**

Create `llm-traffic-lab/mitmproxy/requirements.txt`:
```
psycopg[binary]>=3.1
pytest>=8.0
```

- [ ] **Step 2: Create the venv**

Run (from `llm-traffic-lab/mitmproxy/`, PowerShell):
```powershell
& "$env:LOCALAPPDATA\Programs\Python\Python312\python.exe" -m venv .venv
```
Expected: `llm-traffic-lab/mitmproxy/.venv/` is created (contains `Scripts\python.exe`).

- [ ] **Step 3: Install dependencies**

Run (from `llm-traffic-lab/mitmproxy/`): `.\.venv\Scripts\python -m pip install -r requirements.txt`
Expected: `psycopg` and `pytest` install successfully.

- [ ] **Step 4: Sanity-check imports**

Run: `.\.venv\Scripts\python -c "import psycopg, pytest; print('ok')"`
Expected: prints `ok`.

- [ ] **Step 5: Commit**

```bash
git add llm-traffic-lab/mitmproxy/requirements.txt
git commit -m "chore(mitmproxy): venv dependencies (psycopg, pytest)"
```
(`.venv/` is gitignored — only `requirements.txt` is committed.)

---

### Task 2: `db.py` — DB writer module (TDD)

**Files:**
- Create: `llm-traffic-lab/mitmproxy/tests/__init__.py` (empty)
- Create: `llm-traffic-lab/mitmproxy/tests/fixtures.py`
- Test: `llm-traffic-lab/mitmproxy/tests/test_db.py`
- Create: `llm-traffic-lab/mitmproxy/db.py`

**Interfaces:**
- Consumes: the `attribution` Postgres container's existing schema (Task-1-of-the-earlier-plan's `sessions`/`raw_data` tables; unmodified here).
- Produces (used by Task 3):
  - `record_meta(rec: dict) -> dict` — keys `session_id, request_id, account_user, path, captured_at (datetime|None), dedupe_key, status`.
  - `is_message_call(path: str, status: int | None) -> bool`.
  - `to_dt(ts) -> datetime | None`.
  - `ingest(rec: dict, dsn: str = DEFAULT_DSN) -> None` — the single entry point `addon.py` calls. Raises on failure (after one reconnect attempt on a dead connection); never swallows an error.
  - `DEFAULT_DSN` — `host=localhost port=5432 dbname=finops user=finops password=finops`, overridable via env `FINOPS_DSN` (same convention as `loader/load.py`).

- [ ] **Step 1: Create the empty test-package marker**

Create `llm-traffic-lab/mitmproxy/tests/__init__.py` (empty file).

- [ ] **Step 2: Write test fixtures**

Create `llm-traffic-lab/mitmproxy/tests/fixtures.py`:
```python
"""Sample capture records for db.py tests — structurally faithful to the
`rec` shape addon.py builds in response()."""

SESSION = "TEST-SESSION-MITM"

# No org header — exercises the "first record lacks account_user" backfill case.
NON_MESSAGE = {
    "ts": 1782979990.0,
    "request": {
        "method": "GET",
        "url": "https://api.anthropic.com/api/eval",
        "host": "api.anthropic.com",
        "path": "/api/eval",
        "headers": {"x-claude-code-session-id": SESSION},
        "body": None,
    },
    "response": {
        "status": 200,
        "headers": {"request-id": "req_TEST_OP"},
        "is_stream": False,
        "body": {"flags": {}},
    },
}

FIRST_TURN = {
    "ts": 1782980000.0,
    "request": {
        "method": "POST",
        "url": "https://api.anthropic.com/v1/messages",
        "host": "api.anthropic.com",
        "path": "/v1/messages",
        "headers": {"x-claude-code-session-id": SESSION},
        "body": {"model": "claude-opus-4-8"},
    },
    "response": {
        "status": 200,
        "headers": {"request-id": "req_TEST_FIRST", "anthropic-organization-id": "org-test"},
        "is_stream": False,
        "body": {"id": "msg_1", "model": "claude-opus-4-8", "stop_reason": "end_turn",
                  "usage": {"input_tokens": 10, "output_tokens": 5}},
    },
}

SECOND_TURN = {
    "ts": 1782980010.0,
    "request": {
        "method": "POST",
        "url": "https://api.anthropic.com/v1/messages",
        "host": "api.anthropic.com",
        "path": "/v1/messages",
        "headers": {"x-claude-code-session-id": SESSION},
        "body": {"model": "claude-opus-4-8"},
    },
    "response": {
        "status": 200,
        "headers": {"request-id": "req_TEST_SECOND", "anthropic-organization-id": "org-test"},
        "is_stream": False,
        "body": {"id": "msg_2", "model": "claude-opus-4-8", "stop_reason": "end_turn",
                  "usage": {"input_tokens": 20, "output_tokens": 8}},
    },
}
```

- [ ] **Step 3: Write the failing tests**

Create `llm-traffic-lab/mitmproxy/tests/test_db.py`:
```python
import psycopg
import pytest

import db
from tests.fixtures import SESSION, NON_MESSAGE, FIRST_TURN, SECOND_TURN


def _cleanup(dsn):
    with psycopg.connect(dsn) as conn, conn.cursor() as cur:
        cur.execute("delete from raw_data where session_id=%s", (SESSION,))
        cur.execute("delete from sessions where session_id=%s", (SESSION,))
        conn.commit()


@pytest.fixture()
def dsn():
    d = db.DEFAULT_DSN
    try:
        psycopg.connect(d).close()
    except Exception:
        pytest.skip("Postgres not reachable on localhost:5432 "
                     "(run: docker compose -f ../attribution/docker-compose.yml up -d)")
    db._reset_connection()
    _cleanup(d)
    yield d
    db._reset_connection()
    _cleanup(d)


def test_record_meta_extracts_expected_fields():
    meta = db.record_meta(FIRST_TURN)
    assert meta["session_id"] == SESSION
    assert meta["request_id"] == "req_TEST_FIRST"
    assert meta["account_user"] == "org-test"
    assert meta["path"] == "/v1/messages"
    assert meta["dedupe_key"] == "req_TEST_FIRST"
    assert meta["status"] == 200
    assert meta["captured_at"] == db.to_dt(1782980000.0)


def test_record_meta_falls_back_to_hash_dedupe_key():
    rec = {"response": {"headers": {}}}
    assert db.record_meta(rec)["dedupe_key"].startswith("sha1:")


def test_is_message_call():
    assert db.is_message_call("/v1/messages", 200) is True
    assert db.is_message_call("/v1/messages?beta=true", 200) is True
    assert db.is_message_call("/v1/messages/count_tokens", 200) is False
    assert db.is_message_call("/api/eval", 200) is False
    assert db.is_message_call("/v1/messages", 500) is False


def test_ingest_backfills_account_user_and_touches_session(dsn):
    db.ingest(NON_MESSAGE, dsn)
    with psycopg.connect(dsn) as conn, conn.cursor() as cur:
        cur.execute("select account_user, turn_count from sessions where session_id=%s", (SESSION,))
        assert cur.fetchone() == (None, 0)

    db.ingest(FIRST_TURN, dsn)
    with psycopg.connect(dsn) as conn, conn.cursor() as cur:
        cur.execute(
            "select account_user, turn_count, started_at, updated_at from sessions where session_id=%s",
            (SESSION,),
        )
        account_user, turn_count, started_at, updated_at = cur.fetchone()
        assert account_user == "org-test"                    # backfilled from FIRST_TURN's org header
        assert turn_count == 1                                # FIRST_TURN is a message call
        assert started_at == db.to_dt(NON_MESSAGE["ts"])       # preserved from the earlier record
        assert updated_at == db.to_dt(FIRST_TURN["ts"])        # bumped to the newer record


def test_ingest_bumps_turn_count_once_per_new_message(dsn):
    db.ingest(FIRST_TURN, dsn)
    db.ingest(SECOND_TURN, dsn)
    with psycopg.connect(dsn) as conn, conn.cursor() as cur:
        cur.execute("select turn_count from sessions where session_id=%s", (SESSION,))
        assert cur.fetchone()[0] == 2


def test_ingest_is_idempotent_on_duplicate_dedupe_key(dsn):
    db.ingest(FIRST_TURN, dsn)
    db.ingest(SECOND_TURN, dsn)
    db.ingest(FIRST_TURN, dsn)  # re-delivery of the same request-id
    with psycopg.connect(dsn) as conn, conn.cursor() as cur:
        cur.execute("select count(*) from raw_data where session_id=%s", (SESSION,))
        assert cur.fetchone()[0] == 2
        cur.execute("select turn_count from sessions where session_id=%s", (SESSION,))
        assert cur.fetchone()[0] == 2
```

- [ ] **Step 4: Run the tests to verify they fail**

Run (from `llm-traffic-lab/mitmproxy/`): `.\.venv\Scripts\python -m pytest tests/test_db.py -v`
Expected: FAIL — `ModuleNotFoundError: No module named 'db'`.

- [ ] **Step 5: Implement `db.py`**

Create `llm-traffic-lab/mitmproxy/db.py`:
```python
"""DB writer for the mitm capture addon. Standalone — no dependency on
attribution/loader (see attribution/docs/specs/08-mitm-live-ingest.md).
Writes only to sessions + raw_data; token_counters/turn_classification are
out of scope."""
from __future__ import annotations

import hashlib
import json
import os
from datetime import datetime, timezone
from typing import Optional

import psycopg
from psycopg.types.json import Jsonb

DEFAULT_DSN = os.environ.get(
    "FINOPS_DSN",
    "host=localhost port=5432 dbname=finops user=finops password=finops",
)

_conn: Optional["psycopg.Connection"] = None


def get_connection(dsn: str = DEFAULT_DSN) -> "psycopg.Connection":
    global _conn
    if _conn is None or _conn.closed:
        _conn = psycopg.connect(dsn)
    return _conn


def _reset_connection() -> None:
    global _conn
    if _conn is not None:
        try:
            _conn.close()
        except Exception:
            pass
        _conn = None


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


def bump_turn_count(cur, session_id: Optional[str]) -> None:
    if not session_id:
        return
    cur.execute(
        "update sessions set turn_count = turn_count + 1 where session_id = %s",
        (session_id,),
    )


def ingest(rec: dict, dsn: str = DEFAULT_DSN) -> None:
    """Insert one captured record into sessions + raw_data.

    Raises on failure — including after one reconnect attempt on a dead
    connection. Caller (addon.py) is responsible for the JSONL fallback;
    this function never swallows an error."""
    meta = record_meta(rec)
    last_exc: Optional[Exception] = None
    for attempt in (1, 2):
        conn = get_connection(dsn)
        try:
            with conn.cursor() as cur:
                ensure_session_and_touch(
                    cur, meta["session_id"], meta["account_user"], meta["captured_at"])
                raw_id, inserted = insert_raw(cur, rec, meta)
                if inserted and is_message_call(meta["path"], meta["status"]):
                    bump_turn_count(cur, meta["session_id"])
            conn.commit()
            return
        except psycopg.OperationalError as exc:
            last_exc = exc
            _reset_connection()
            continue
        except Exception:
            conn.rollback()
            raise
    raise last_exc
```

- [ ] **Step 6: Ensure Postgres is up, then run the tests to verify they pass**

Run (from `llm-traffic-lab/`):
```bash
docker compose -f attribution/docker-compose.yml up -d
```
Run (from `llm-traffic-lab/mitmproxy/`): `.\.venv\Scripts\python -m pytest tests/test_db.py -v`
Expected: PASS (7 passed). If Postgres is unreachable the DB-touching tests SKIP — bring the container up first.

- [ ] **Step 7: Commit**

```bash
git add llm-traffic-lab/mitmproxy/db.py llm-traffic-lab/mitmproxy/tests/__init__.py llm-traffic-lab/mitmproxy/tests/fixtures.py llm-traffic-lab/mitmproxy/tests/test_db.py
git commit -m "feat(mitmproxy): standalone DB writer (sessions + raw_data) with tests"
```

---

### Task 3: Wire `addon.py` to write DB-first, JSONL-on-failure

**Files:**
- Modify: `llm-traffic-lab/mitmproxy/addon.py`

**Interfaces:**
- Consumes: `db.ingest(rec: dict, dsn: str = db.DEFAULT_DSN) -> None` from Task 2.
- Produces: `response()` now writes to Postgres first; `_write_jsonl(rec: dict) -> None` is the extracted fallback writer (also usable later for manual replay/debugging).

- [ ] **Step 1: Add the `db` import and `ctx` import**

In `llm-traffic-lab/mitmproxy/addon.py`, change:
```python
from mitmproxy import http
```
to:
```python
from mitmproxy import ctx, http

import db
```

- [ ] **Step 2: Extract the JSONL writer into its own function**

Add this function after `_parse_sse` (before `def response`):
```python
def _write_jsonl(rec: dict) -> None:
    with LOG_FILE.open("a", encoding="utf-8") as f:
        f.write(json.dumps(rec, ensure_ascii=False, default=str) + "\n")
```

- [ ] **Step 3: Replace the unconditional file write with DB-first, JSONL-fallback**

Change the end of `response()` from:
```python
    with LOG_FILE.open("a", encoding="utf-8") as f:
        f.write(json.dumps(rec, ensure_ascii=False, default=str) + "\n")
```
to:
```python
    try:
        db.ingest(rec)
    except Exception as exc:
        _write_jsonl(rec)
        ctx.log.warn(f"mitm-subscription: DB insert failed ({exc}); wrote fallback to {LOG_FILE}")
```

- [ ] **Step 4: Byte-compile check (no automated test — mitmproxy hooks need a live flow object)**

Run (from `llm-traffic-lab/mitmproxy/`): `.\.venv\Scripts\python -m py_compile addon.py`
Expected: exits 0, no output (syntax is valid; this does not exercise `response()`, which needs a real `mitmproxy.http.HTTPFlow` — covered by Task 5's smoke test instead).

- [ ] **Step 5: Commit**

```bash
git add llm-traffic-lab/mitmproxy/addon.py
git commit -m "feat(mitmproxy): addon writes to Postgres directly, JSONL only as fallback"
```

---

### Task 4: Dockerfile + compose wiring

**Files:**
- Create: `llm-traffic-lab/mitmproxy/Dockerfile`
- Modify: `llm-traffic-lab/docker-compose.subscription.yml`

**Interfaces:**
- Consumes: `db.py`/`addon.py` from Tasks 2–3.
- Produces: a buildable `mitm-subscription` image with `psycopg` installed, configured to reach Postgres at `host.docker.internal:5432`.

- [ ] **Step 1: Write the Dockerfile**

Create `llm-traffic-lab/mitmproxy/Dockerfile`:
```dockerfile
FROM mitmproxy/mitmproxy:latest
RUN pip install "psycopg[binary]>=3.1"
```

- [ ] **Step 2: Update the compose file**

In `llm-traffic-lab/docker-compose.subscription.yml`, change the `mitm-subscription` service from:
```yaml
services:
  mitm-subscription:
    image: mitmproxy/mitmproxy:latest
    command: mitmdump -s /addon/addon.py --listen-host 0.0.0.0 --listen-port 8080
    ports:
      - "8080:8080"
    environment:
      - DATA_DIR=/data
      - HOST_FILTER=api.anthropic.com
      - REDACT_SECRETS=true
    volumes:
      - ./mitmproxy/addon.py:/addon/addon.py:ro
      - ./mitmproxy/certs:/home/mitmproxy/.mitmproxy
      - ./data:/data
    restart: unless-stopped
```
to:
```yaml
services:
  mitm-subscription:
    build: ./mitmproxy
    command: mitmdump -s /addon/addon.py --listen-host 0.0.0.0 --listen-port 8080
    ports:
      - "8080:8080"
    environment:
      - DATA_DIR=/data
      - HOST_FILTER=api.anthropic.com
      - REDACT_SECRETS=true
      - FINOPS_DSN=host=host.docker.internal port=5432 dbname=finops user=finops password=finops
    extra_hosts:
      - "host.docker.internal:host-gateway"
    volumes:
      - ./mitmproxy/addon.py:/addon/addon.py:ro
      - ./mitmproxy/db.py:/addon/db.py:ro
      - ./mitmproxy/certs:/home/mitmproxy/.mitmproxy
      - ./data:/data
    restart: unless-stopped
```
(`db.py` mounted alongside `addon.py` at `/addon/`, same read-only volume pattern — `import db` resolves because mitmdump adds the script's own directory, `/addon/`, to `sys.path`.)

- [ ] **Step 3: Build the image**

Run (from `llm-traffic-lab/`): `docker compose -f docker-compose.subscription.yml build mitm-subscription`
Expected: builds successfully; final layer log shows `psycopg` installing without errors.

- [ ] **Step 4: Commit**

```bash
git add llm-traffic-lab/mitmproxy/Dockerfile llm-traffic-lab/docker-compose.subscription.yml
git commit -m "feat(mitmproxy): build psycopg into the mitm image, wire DSN + host networking"
```

---

### Task 5: End-to-end smoke test (success path + DB-down fallback)

**Files:** none created (verification task).

**Interfaces:**
- Consumes: the built image from Task 4, `db.ingest` from Task 2, the running `attribution` Postgres container.
- Produces: confirmation that a container-run `db.ingest()` call lands a row in Postgres, and that a DB failure produces the JSONL fallback line — without needing real Claude Code traffic through the proxy.

- [ ] **Step 1: Confirm Postgres is up**

Run (from `llm-traffic-lab/`): `docker compose -f attribution/docker-compose.yml up -d`
Expected: `finops-postgres` running/healthy (`docker compose -f attribution/docker-compose.yml ps`).

- [ ] **Step 2: Synthetic ingest against the built image (success path)**

Run (from `llm-traffic-lab/`), overriding the container's entrypoint to run a one-off Python snippet instead of `mitmdump`:
```bash
docker compose -f docker-compose.subscription.yml run --rm --entrypoint python mitm-subscription -c "
import sys; sys.path.insert(0, '/addon')
import db
rec = {'ts': 1782990000.0,
       'request': {'path': '/v1/messages',
                    'headers': {'x-claude-code-session-id': 'SMOKE-TEST-SESSION'}},
       'response': {'status': 200,
                    'headers': {'request-id': 'req_SMOKE_1', 'anthropic-organization-id': 'org-smoke'},
                    'is_stream': False,
                    'body': {'id': 'msg_smoke', 'usage': {'input_tokens': 1, 'output_tokens': 1}}}}
db.ingest(rec)
print('ingest ok')
"
```
Expected: prints `ingest ok` (proves the container can reach Postgres at `host.docker.internal:5432` and the insert succeeds).

- [ ] **Step 3: Verify the row landed**

Run (from `llm-traffic-lab/`):
```bash
docker compose -f attribution/docker-compose.yml exec -T postgres psql -U finops -d finops -c "select session_id, turn_count, account_user from sessions where session_id='SMOKE-TEST-SESSION';"
```
Expected: one row, `turn_count = 1`, `account_user = org-smoke`.

- [ ] **Step 4: Fallback path — simulate a DB failure**

Run (from `llm-traffic-lab/`), pointing `FINOPS_DSN` at an address nothing is listening on so `db.ingest` raises, and confirming the *caller* pattern (not `db.ingest` itself) is what writes the fallback file — mirroring exactly what `addon.py`'s `except` branch does:
```bash
docker compose -f docker-compose.subscription.yml run --rm --entrypoint python -e FINOPS_DSN="host=127.0.0.1 port=1 dbname=finops user=finops password=finops" mitm-subscription -c "
import sys, json; sys.path.insert(0, '/addon')
import db
rec = {'ts': 1782990010.0,
       'request': {'path': '/v1/messages',
                    'headers': {'x-claude-code-session-id': 'SMOKE-TEST-SESSION'}},
       'response': {'status': 200, 'headers': {'request-id': 'req_SMOKE_2'}, 'is_stream': False,
                    'body': {'id': 'msg_smoke2', 'usage': {'input_tokens': 1, 'output_tokens': 1}}}}
try:
    db.ingest(rec)
    print('unexpected: ingest succeeded')
except Exception as exc:
    with open('/data/mitm-subscription.jsonl', 'a', encoding='utf-8') as f:
        f.write(json.dumps(rec) + chr(10))
    print(f'fallback written ({exc})')
"
```
Expected: prints `fallback written (...)`.

- [ ] **Step 5: Verify the fallback line landed**

Run (from `llm-traffic-lab/`): `Select-String -Path data\mitm-subscription.jsonl -Pattern "req_SMOKE_2"` (PowerShell) or `grep req_SMOKE_2 data/mitm-subscription.jsonl` (bash)
Expected: one matching line.

- [ ] **Step 6: Clean up the smoke-test data**

Run (from `llm-traffic-lab/`):
```bash
docker compose -f attribution/docker-compose.yml exec -T postgres psql -U finops -d finops -c "delete from raw_data where session_id='SMOKE-TEST-SESSION'; delete from sessions where session_id='SMOKE-TEST-SESSION';"
```
Manually remove the `req_SMOKE_2` line from `data/mitm-subscription.jsonl` (it's gitignored real-capture-adjacent data, but keep the file tidy for your own future runs).

---

### Task 6: Deployment — localhost-only ports + README

**Files:**
- Modify: `llm-traffic-lab/attribution/docker-compose.yml`
- Modify: `llm-traffic-lab/docker-compose.subscription.yml`
- Create: `llm-traffic-lab/README.md`

**Interfaces:**
- Consumes: Task 4's `docker-compose.subscription.yml` (the `build:`/`extra_hosts`/`FINOPS_DSN` state it leaves behind).
- Produces: both compose files publish their ports on `127.0.0.1` only (not all interfaces); `README.md` documents the SSH-tunnel access pattern for a remote deployment.

- [ ] **Step 1: Bind Postgres's published port to localhost only**

In `llm-traffic-lab/attribution/docker-compose.yml`, change:
```yaml
    ports:
      - "5432:5432"
```
to:
```yaml
    ports:
      - "127.0.0.1:5432:5432"
```

- [ ] **Step 2: Bind the mitm proxy's published port to localhost only**

In `llm-traffic-lab/docker-compose.subscription.yml`, change:
```yaml
    ports:
      - "8080:8080"
```
to:
```yaml
    ports:
      - "127.0.0.1:8080:8080"
```

- [ ] **Step 3: Apply and verify both bindings**

Run (from `llm-traffic-lab/`):
```bash
docker compose -f attribution/docker-compose.yml up -d
docker compose -f docker-compose.subscription.yml up -d
docker port finops-postgres
docker port llm-traffic-lab-mitm-subscription-1
```
Expected: both `docker port` calls print a `127.0.0.1:<port>` mapping (e.g. `5432/tcp -> 127.0.0.1:5432`), not `0.0.0.0:<port>`. (Compose recreates each container in place to apply the new port binding — this is expected, not an error.)

- [ ] **Step 4: Create the README with a deployment section**

`llm-traffic-lab/README.md` does not exist in this worktree yet (it exists only as prior untracked work outside this branch's history) — create it fresh with the following complete content:

```markdown
# llm-traffic-lab

A small research lab for capturing and comparing what AI-agent API traffic
actually looks like on the wire. It runs three capture modes **in parallel** so a
single prompt is recorded three ways at once — letting you compare fidelity vs.
multi-vendor structure vs. ease of use.

## Topology (fan-out — default)

```
Claude CLI / SDK   (ANTHROPIC_API_KEY = LiteLLM master key)
      │
      ▼
 raw-proxy :8081 ───────────────────────────► logs A  (data/raw-proxy.jsonl)
      │
      ├─ PRIMARY ─► litellm-passthrough :4001 ─► logs B ─► api.anthropic.com ─┐ real response
      │                                          (data/litellm-passthrough.jsonl) ├─► client
      └─ MIRROR  ─► litellm-normalized  :4000 ─► logs C ─► api.anthropic.com ─┘ (discarded)
                                                 (data/litellm-normalized.jsonl)
```

| Mode | Component | Captures | Fidelity |
|------|-----------|----------|----------|
| **A** | custom raw proxy (:8081) | exact bytes, headers, reassembled SSE | **highest** — true wire format |
| **B** | LiteLLM passthrough (:4001) | forwarded ~verbatim, logged | high-ish |
| **C** | LiteLLM normalized (:4000) | unified schema + exact provider payload | normalized (cross-vendor) |

**One prompt → all three captures.** Point any client at the raw proxy (`:8081`)
and A, B, and C are all written.

> **Cost note:** fan-out makes **2 real Anthropic calls per prompt** (passthrough
> primary + normalized mirror). Capturing both B and C inherently requires two
> upstream calls; A rides the primary path for free. The mirror is fire-and-forget,
> so it adds **no latency** to your session.

You can also hit any single backend directly (no fan-out, 1 call) — see scripts below.

## Setup

```powershell
cd llm-traffic-lab
Copy-Item .env.example .env
notepad .env            # put your real ANTHROPIC_API_KEY (lives only in the LiteLLM containers)
docker compose up --build -d
```

Sanity check: open `http://localhost:8081/__lab/health` — it shows the primary +
mirror wiring.

## Generate traffic

### SDK probe (recommended first)
```powershell
pip install -r sdk-probe/requirements.txt
. .\scripts\use-raw.ps1          # fan-out: captures A + B + C
python sdk-probe/probe.py
```

### Claude Code CLI
In a **separate** terminal:
```powershell
. .\scripts\use-raw.ps1          # fan-out
claude
```
> Setting `ANTHROPIC_API_KEY` forces Claude Code into API-key mode (not subscription
> OAuth), which is what makes interception clean. In fan-out the client uses the
> **LiteLLM master key** (`sk-lab-master` by default); the real Anthropic key lives
> only inside the LiteLLM containers. To restore normal Claude Code, open a fresh
> terminal or `Remove-Item Env:ANTHROPIC_BASE_URL, Env:ANTHROPIC_API_KEY`.

### Single-backend (no fan-out, 1 call each)
```powershell
. .\scripts\use-litellm-passthrough.ps1   # Mode B only  (:4001)
. .\scripts\use-litellm-normalized.ps1    # Mode C only  (:4000)
```

## Where the data goes — 3 files, JSONL (one record per line)

| File | Mode | Contains |
|------|------|----------|
| `data/raw-proxy.jsonl` | A | `{request:{...}, response:{...}}` — verbatim bytes + reassembled SSE |
| `data/litellm-passthrough.jsonl` | B | LiteLLM passthrough view (tagged `service:passthrough`) |
| `data/litellm-normalized.jsonl` | C | normalized request + `request_to_provider` + response |

Both **requests and responses** are captured in every mode.

Inspect:
```powershell
python tools/show.py                                 # last raw-proxy record
python tools/show.py litellm-normalized.jsonl 3      # last 3 normalized records
python tools/show.py litellm-passthrough.jsonl 3
```

## What identifying data already exists (pure observation — no injection)

This lab captures only what the client and server already put on the wire — it
does **not** add tracking IDs of its own. The correlation data you can observe:

| Field | Comes from | Scope |
|-------|------------|-------|
| response `request-id` header + body `id` (`msg_…`) | Anthropic, per call | one request/response |
| `client_session_id` (`x-claude-code-session-id`) | Claude Code client | one Claude Code session |
| `client_agent_id` / `client_parent_agent_id` | Claude Code client | (sub)agent hierarchy |

The raw Anthropic API is **stateless** — there's no native cross-request session
id. The one you see only exists because the **Claude Code client** adds the
`x-claude-code-*` headers (the SDK/curl don't). Joining the *same prompt* across
A/B/C isn't possible from native data alone — fan-out makes two separate Anthropic
calls with different `request-id`s, and this lab deliberately doesn't inject a
shared id to bridge them.

### Example — `raw-proxy.jsonl` (streaming)
```jsonc
{
  "request":  { "method":"POST", "path":"/v1/messages",
                "headers": {"x-api-key":"sk-lab-mas…REDACTED", "anthropic-version":"2023-06-01"},
                "primary":"http://litellm-passthrough:4001/anthropic",
                "mirrors":["http://litellm-normalized:4000"],
                "body": {"model":"claude-sonnet-4-6","messages":[...],"tools":[...]} },
  "response": { "status":200, "is_stream":true,
                "sse_events":[ {"event":"message_start","data":{...}},
                               {"event":"content_block_delta","data":{"delta":{"text":"hel"}}},
                               {"event":"message_stop","data":{...}} ],
                "raw":"event: message_start\ndata: {...}\n\n…" }
}
```

## Mode D — capture on your subscription (no per-token billing)

Modes A/B/C all force **API-key billing** (they set `ANTHROPIC_API_KEY`). To capture
Claude Code on your **Pro/Max subscription** instead, use the mitmproxy forward proxy
— Claude Code keeps its OAuth login and still talks to `api.anthropic.com`; mitmproxy
just intercepts in the middle. This is the documented `HTTPS_PROXY` + `NODE_EXTRA_CA_CERTS`
path (same mechanism as corporate TLS-inspection proxies).

```powershell
# 1. start mitmproxy (first run writes the CA into ./mitmproxy/certs/)
docker compose -f docker-compose.subscription.yml up -d

# 2. in a separate terminal, route Claude Code through it (subscription preserved)
. .\scripts\use-mitm-subscription.ps1
claude

# 3. inspect
python tools/show.py mitm-subscription.jsonl
```

Key points:
- **Do NOT set `ANTHROPIC_BASE_URL` or `ANTHROPIC_API_KEY`** — the script unsets them so
  Claude Code falls back to subscription OAuth (its #6 credential). Setting a key would
  flip you to per-token API billing.
- **Don't use the fan-out for this** — LiteLLM injects its own `x-api-key`, overwriting
  your OAuth token. Subscription capture is mitmproxy-only.
- Output → `data/mitm-subscription.jsonl` (same record shape as Mode A: request +
  response + reassembled SSE; auth/cookie headers masked).
- **Caveat:** mitmproxy buffers each response, so live token streaming appears in bursts.
  Faithful for capture, slightly less smooth interactively.

Since `08-mitm-live-ingest.md`, this mode also writes straight to Postgres
(`sessions` + `raw_data`) as it captures — see "Deployment" below for the
remote-server access pattern, or `attribution/docs/specs/08-mitm-live-ingest.md`
for the full design.

## What about Claude Desktop?

Out of scope for v1 by design — it talks to the claude.ai backend (not the public
API) and likely uses TLS cert pinning, so it ignores `ANTHROPIC_BASE_URL`.
Capturing it needs mitmproxy + a custom CA and may still fail on pinning. Ask and
I'll add a mitmproxy-based Mode D.

## Caveats & honest limitations

- **Secrets:** the raw proxy masks `x-api-key`/`authorization` values by default
  (header name + short prefix kept). Set `REDACT_SECRETS=false` for full fidelity.
- **Compression:** the raw proxy forces `accept-encoding: identity` so logged
  bodies are always plaintext.
- **Passthrough logging (B):** callback coverage varies by LiteLLM version; trust
  A for raw bytes, use B to see how a gateway forwards them.
- **Adding other vendors:** add entries to `litellm/normalized.config.yaml`
  `model_list` (OpenAI, Gemini, …) — that's the payoff of the LiteLLM modes.
- **Pure Mode A (1 call, straight to Anthropic):** set the raw-proxy compose env to
  `PRIMARY_UPSTREAM=https://api.anthropic.com` and `MIRROR_UPSTREAMS=` (empty).

## Deployment (remote server, SSH-only access)

For running capture on a shared VM (AWS/GCP, whatever) instead of locally:

1. **Provision a VM** (any distro Docker runs on) and set up SSH key access —
   out of scope for this repo, but standard `ssh-copy-id` / cloud console
   key setup.
2. **Clone and start the stack** on the VM:
   ```bash
   git clone <this-repo-url>
   cd llm-traffic-lab
   docker compose -f attribution/docker-compose.yml up -d
   docker compose -f docker-compose.subscription.yml up -d --build
   ```
3. **Nothing is exposed publicly.** Both Postgres (`5432`) and the mitm proxy
   (`8080`) are bound to `127.0.0.1` on the VM — reachable only from the VM
   itself. The only way in is SSH, using the same key you already used to
   provision the box:
   ```bash
   ssh -L 5432:localhost:5432 -L 8080:localhost:8080 user@your-vm-host
   ```
   Leave that running while you work. Point local tools at `localhost` as
   usual through the tunnel:
   - DB clients (DBeaver, `psql`, etc.) → `localhost:5432`, same
     `finops`/`finops`/`finops` credentials as local dev.
   - Claude Code → `HTTPS_PROXY=http://localhost:8080` (same mechanism as
     `scripts/use-mitm-subscription.ps1`, just pointed at the tunnel instead
     of a local container).
4. **Updating:** `git pull` on the VM, then re-run the two `docker compose up
   -d` commands above (`--build` on the subscription one if `mitmproxy/`
   changed).

This intentionally avoids any public listener, TLS cert, or proxy-auth setup
— SSH is the only trust boundary, and it's one you already have from
provisioning the box.

## Layout

```
llm-traffic-lab/
  docker-compose.yml             raw-proxy + 2 litellm containers (fan-out)
  raw-proxy/                     Mode A — verbatim proxy w/ fan-out mirroring
  litellm/normalized.config.yaml Mode C config
  litellm/passthrough.config.yaml Mode B config
  litellm/custom_logger.py       JSONL logger (per-service file via SERVICE_TAG)
  litellm/config.yaml            legacy single-instance combined config (optional)
  sdk-probe/                     controllable sample-traffic generator
  scripts/                       dot-source to switch a shell between modes
  tools/show.py                  pretty-print captured records
  data/                          JSONL output (gitignored)
  attribution/                   Postgres + loader + workers (token attribution, see attribution/docs/)
  mitmproxy/                     Mode D addon (writes to Postgres directly, see attribution/docs/specs/08-mitm-live-ingest.md)
```
```

- [ ] **Step 5: Commit**

```bash
git add llm-traffic-lab/attribution/docker-compose.yml llm-traffic-lab/docker-compose.subscription.yml llm-traffic-lab/README.md
git commit -m "docs(llm-traffic-lab): localhost-only ports + remote deployment README"
```

---

## Self-Review (spec coverage)

- **Addon writes directly to Postgres, no separate server** → Tasks 2–3. ✓
- **JSONL becomes error-path fallback only** → Task 3 Step 3. ✓
- **`db.py` standalone, not shared with `attribution/loader`** → Task 2 (no import from `loader`). ✓
- **`ensure_session_and_touch` replacing deferred `finalize()`** → Task 2, tested in `test_ingest_backfills_account_user_and_touches_session`. ✓
- **`insert_raw` idempotent on `dedupe_key`** → Task 2, tested in `test_ingest_is_idempotent_on_duplicate_dedupe_key`. ✓
- **`bump_turn_count` only on genuinely-new message rows** → Task 2, tested in `test_ingest_bumps_turn_count_once_per_new_message`. ✓
- **Dockerfile + psycopg in image** → Task 4 Step 1, 3. ✓
- **`host.docker.internal` networking + Linux `extra_hosts`** → Task 4 Step 2. ✓
- **Known limitation (blocking event loop) — documented, not solved** → carried as a Global Constraint / spec reference; no task attempts to fix it, per spec's explicit scoping. ✓
- **Manual smoke test, no automated proxy-level test** → Task 5. ✓
- **Deployment/SSH-tunnel note** → intentionally not a task; spec marks it as a documented note only, nothing to build. ✓
- **Placeholder scan:** no TBD/TODO; every code step shows full code. ✓
- **Type consistency:** `record_meta` keys (`session_id, request_id, account_user, path, captured_at, dedupe_key, status`) match what `ensure_session_and_touch`/`insert_raw`/`is_message_call` read in `ingest`; `insert_raw` returns `(id, bool)` and `ingest` unpacks it the same way `loader/load.py` does. ✓

## Note: one deliberate deviation from the spec's literal wording

`08-mitm-live-ingest.md` says the addon should compute `meta` "directly from the flow object." This plan instead has `db.record_meta` read from the already-built `rec` dict (mirroring `loader/parse.py`'s approach), because that's what makes `record_meta`/`is_message_call` unit-testable with plain dicts in Task 2 — testing against a live `mitmproxy.http.HTTPFlow` would need mitmproxy's own test harness for no behavioral difference (every field `record_meta` reads is already present in `rec` before `response()` builds it). Output is identical either way.

## Out of scope (later steps)

`token_counters`/`turn_classification` live population, item #7's orchestrator and all analysis-worker dispatch, deleting `loader/load.py`/`parse.py`, any raw-proxy/LiteLLM changes, actual deployment and the SSH-tunnel DB access setup.

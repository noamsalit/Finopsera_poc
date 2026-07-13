# Local mitm capture + ingest API Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Capture Claude Code CLI *and* Claude Desktop (Chat/Cowork/Code pane) traffic locally on this machine via `mitmproxy --mode local`, ship it to a new small ingest API instead of writing to Postgres directly, and validate the whole pipeline end-to-end today.

**Architecture:** `mitmproxy --mode local:<claude processes>` runs **natively** on this machine (not Docker — OS-level packet hooks like WinDivert can't run inside a container) and calls a new `ingest_client` module that POSTs each captured record, asynchronously, to a new ingest API. The ingest API is the only thing holding a Postgres write credential; it validates, rate-limits, and writes via its own copy of the DB logic. Reads go through a new, genuinely read-only `finops_readonly` role at the database level (see Task 1's Context note for why the existing `finops` role couldn't be reused for this).

**Tech Stack:** Python stdlib only for the new services (`http.server` + `ssl` for the API, `urllib`/`asyncio` for the client) — no new dependencies beyond what's already in this repo (`psycopg`, `mitmproxy`, `pytest`).

## Global Constraints

- `mitmproxy --mode local` requires native execution with elevated privileges (Windows: WinDivert via admin elevation; macOS: Network Extension, one-time System Settings approval) — cannot run in Docker.
- Two separate, unrelated certs get distributed: the mitm CA (for local traffic interception) and the ingest API's own self-signed cert (for securing the upload path) — never conflate them in code or docs.
- The shared ingest token lives only in local, gitignored config — never hardcoded in committed source.
- Client never holds a Postgres credential of any kind. Only the ingest API (server-side config) and the human admin do.
- `finops_admin`/`finops_readonly` passwords used below (`finops_admin_dev`/`finops_readonly_dev`) are dev-only values, consistent with the existing `finops`/`finops` convention — not meant to survive a real remote deployment.
- Today's scope is local validation only: the ingest API and Postgres both run via Docker Compose *on this machine*, with `localhost` standing in for a future real VM's public IP. Actually deploying to a real cloud VM is explicitly out of scope for this plan.

---

### Task 1: Postgres role split — `finops_readonly` for reads, `finops_admin` for writes

**Files:**
- Create: `attribution/sql/003_finops_readonly_and_admin_role.sql`
- Test: `attribution/tests/test_finops_readonly.py`

**Interfaces:**
- Produces: a `finops_admin` role (login, password `finops_admin_dev`, superuser, owns all existing tables/sequences and the database itself) and a brand-new `finops_readonly` role (login, password `finops_readonly_dev`, `SELECT`-only, owns nothing). Later tasks' `INGEST_DSN` connects as `finops_admin`; the admin/read path uses `finops_readonly`. The original `finops` role is left untouched but retired — nothing in the new architecture is configured to use it going forward.

**Context — read this before writing the SQL:** The `postgres:17` image's `POSTGRES_USER` (`finops`) isn't just "a superuser that happens to own tables" — it's the cluster's actual **initdb bootstrap superuser** (`pg_roles.oid = 10`). This matters because Postgres imposes two *unconditional, non-negotiable* restrictions on that specific role that don't apply to ordinary superusers:
  - `reassign owned by finops` fails with `cannot reassign ownership of objects owned by role finops because they are required by the database system` — the bootstrap role owns cluster-level system objects a blanket REASSIGN can't touch, so it always errors even though the app tables themselves would reassign fine individually.
  - `alter role finops with nosuperuser` fails with `permission denied to alter role. DETAIL: The bootstrap superuser must have the SUPERUSER attribute.` — there is no SQL-level way to strip this, ever, for this specific role.
  This was discovered empirically (not theoretically) by running the originally-planned "strip finops down to read-only in place" migration against this project's actual `finops-postgres` container — it failed exactly as described above, leaving 3/4 tests passing and the one that mattered (`finops` still able to write) failing. **Do not attempt `reassign owned by finops` or `alter role finops with nosuperuser` — both are guaranteed to fail on this cluster.** The fix below works *with* this restriction instead of fighting it: reassign each app table/sequence individually (which Postgres allows), and create a fresh role — `finops_readonly` — for read-only access rather than trying to repurpose `finops` itself. `finops` keeps existing (its bootstrap role can't be deleted either) but simply becomes an unused, retired credential.

- [ ] **Step 1: Write the migration**

```sql
-- attribution/sql/003_finops_readonly_and_admin_role.sql
-- Splits Postgres access: `finops_admin` becomes the only role that can
-- write (used by the ingest API's server-side config, and directly by
-- the lab admin); `finops_readonly` becomes genuinely read-only, safe to
-- give to anyone with SSH access to a future deployment host.
--
-- NOTE: this migration does NOT touch `finops` itself. `finops` is this
-- cluster's POSTGRES_USER, which the postgres:17 image makes the actual
-- initdb *bootstrap superuser* (pg_roles.oid = 10) -- not just "a
-- superuser that happens to own tables". Postgres unconditionally
-- refuses to strip the bootstrap superuser's SUPERUSER attribute and
-- refuses a blanket `reassign owned by finops` (it owns objects
-- "required by the database system"). Both are hard restrictions with
-- no SQL-level workaround -- confirmed by running exactly those two
-- statements against this project's live cluster. So instead of
-- demoting `finops`, this migration retires it as a live credential
-- (nothing in the new architecture is configured to use it going
-- forward) and introduces a brand-new role, `finops_readonly`, for
-- genuinely enforced read-only access. See
-- docs/specs/local-mitm-capture-and-ingest-api.md.

-- 1. Create the admin role if it doesn't already exist.
do $$
begin
  if not exists (select from pg_roles where rolname = 'finops_admin') then
    create role finops_admin with login password 'finops_admin_dev' superuser;
  end if;
end
$$;

-- 2. Move ownership of each existing app table (and its sequence) to
--    finops_admin individually. A blanket `reassign owned by finops`
--    fails here (see note above) because finops also owns cluster
--    objects reassignment can't touch -- but ordinary user tables and
--    sequences reassign individually without issue. Idempotent: a
--    no-op if already owned by finops_admin.
alter table public.sessions             owner to finops_admin;
alter table public.raw_data             owner to finops_admin;
alter table public.logs                 owner to finops_admin;
alter table public.token_counters       owner to finops_admin;
alter table public.turn_classification  owner to finops_admin;

alter sequence public.raw_data_id_seq             owner to finops_admin;
alter sequence public.logs_id_seq                 owner to finops_admin;
alter sequence public.token_counters_id_seq       owner to finops_admin;
alter sequence public.turn_classification_id_seq  owner to finops_admin;

-- 3. Also reassign ownership of the *database itself*. On Postgres 15+,
--    schema public is owned by the pseudo-role pg_database_owner, which
--    transparently grants the privileges of whoever owns the database --
--    so without this step, whoever owns the `finops` database would
--    still effectively own schema public (CREATE, DROP SCHEMA CASCADE)
--    regardless of every table-level grant below. Idempotent: a no-op
--    if already owned by finops_admin.
alter database finops owner to finops_admin;

-- 4. Create a genuinely fresh, never-superuser read-only role. Not
--    `finops` -- see the note at the top of this file for why that
--    role can't be reused here.
do $$
begin
  if not exists (select from pg_roles where rolname = 'finops_readonly') then
    create role finops_readonly with login password 'finops_readonly_dev';
  end if;
end
$$;

grant connect on database finops to finops_readonly;
grant usage on schema public to finops_readonly;
grant select on all tables in schema public to finops_readonly;
alter default privileges for role finops_admin in schema public
  grant select on tables to finops_readonly;
```

- [ ] **Step 2: Apply it to the running local Postgres**

Run (from `llm-traffic-lab/`):
```powershell
docker compose -f attribution/docker-compose.yml exec -T postgres psql -U finops -d finops -f - < attribution/sql/003_finops_readonly_and_admin_role.sql
```
Expected: no errors; last line prints `ALTER DEFAULT PRIVILEGES`.

- [ ] **Step 3: Write the failing test**

```python
# attribution/tests/test_finops_readonly.py
import psycopg
import pytest

READONLY_DSN = "host=localhost port=5432 dbname=finops user=finops_readonly password=finops_readonly_dev connect_timeout=3"
ADMIN_DSN = "host=localhost port=5432 dbname=finops user=finops_admin password=finops_admin_dev connect_timeout=3"


@pytest.fixture()
def both_reachable():
    try:
        psycopg.connect(READONLY_DSN).close()
        psycopg.connect(ADMIN_DSN).close()
    except Exception:
        pytest.skip("Postgres not reachable with both roles on localhost:5432 "
                     "(apply attribution/sql/003_finops_readonly_and_admin_role.sql first)")


def test_finops_readonly_can_read(both_reachable):
    with psycopg.connect(READONLY_DSN) as conn, conn.cursor() as cur:
        cur.execute("select count(*) from sessions")
        assert cur.fetchone() is not None


def test_finops_readonly_cannot_write(both_reachable):
    with psycopg.connect(READONLY_DSN) as conn, conn.cursor() as cur:
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            cur.execute(
                "insert into sessions (session_id) values ('TEST-READONLY-CHECK')"
            )
        conn.rollback()


def test_finops_admin_can_write(both_reachable):
    with psycopg.connect(ADMIN_DSN) as conn, conn.cursor() as cur:
        cur.execute(
            "insert into sessions (session_id) values ('TEST-ADMIN-WRITE-CHECK') "
            "on conflict (session_id) do nothing"
        )
        conn.commit()
        cur.execute("delete from sessions where session_id = 'TEST-ADMIN-WRITE-CHECK'")
        conn.commit()


def test_finops_admin_owns_the_database_and_app_tables(both_reachable):
    # Table-level grants alone aren't enough: on Postgres 15+, schema
    # `public` is owned by the pseudo-role pg_database_owner, which
    # transparently grants the privileges of whoever owns the *database*.
    # finops_admin must own both the database and the app tables for
    # finops_readonly's grants (and the absence of any grant to write)
    # to actually mean what they appear to mean.
    with psycopg.connect(ADMIN_DSN) as conn, conn.cursor() as cur:
        cur.execute("select pg_get_userbyid(datdba) from pg_database where datname = 'finops'")
        assert cur.fetchone()[0] == "finops_admin"
        cur.execute(
            "select tableowner from pg_tables where schemaname = 'public' and tablename = 'sessions'"
        )
        assert cur.fetchone()[0] == "finops_admin"
```

Run: `pytest attribution/tests/test_finops_readonly.py -v` (before Step 2, or against a fresh DB without the migration applied)
Expected: FAIL/ERROR — `finops_readonly` role doesn't exist yet, so the `both_reachable` fixture skips or the connection fails, because the migration hasn't run yet.

- [ ] **Step 4: Confirm it passes after Step 2's migration is applied**

Run: `pytest attribution/tests/test_finops_readonly.py -v`
Expected: `4 passed`

- [ ] **Step 5: Commit**

```bash
git add attribution/sql/003_finops_readonly_and_admin_role.sql attribution/tests/test_finops_readonly.py
git commit -m "feat(attribution): split Postgres access into read-only finops_readonly + write-capable finops_admin"
```

---

### Task 2: Ingest API service

**Files:**
- Create: `ingest-api/requirements.txt`
- Create: `ingest-api/store.py`
- Create: `ingest-api/server.py`
- Create: `ingest-api/tests/__init__.py`
- Create: `ingest-api/tests/test_store.py`
- Create: `ingest-api/tests/test_server.py`

**Interfaces:**
- Consumes: `finops_admin` role from Task 1.
- Produces: `store.ingest(rec: dict, dsn: str = DEFAULT_DSN) -> dict` (returns `{"session_id", "raw_id", "inserted"}`, raises on failure) and a running HTTPS server on `POST /ingest` (bearer-token auth, JSON body = the same `rec` shape `addon.py` builds) + `GET /health`. Task 4's `ingest_client` sends to this exact endpoint/shape.

**Context:** Own independent copy of the DB-write logic — not shared with `mitmproxy/db.py` or `attribution/loader`, matching this project's established convention (see `attribution/docs/specs/08-mitm-live-ingest.md`: "the addon's DB logic is its own, independent copy"). This is genuinely a different deployment (a server, always has a live connection, never talks to a client-supplied dsn) so it's not just a copy-paste — the retry/reconnect logic is simplified accordingly.

- [ ] **Step 1: Dependencies**

```
# ingest-api/requirements.txt
psycopg[binary]>=3.1
pytest>=8.0
```

- [ ] **Step 2: Write the failing tests for `store.py`**

```python
# ingest-api/tests/test_store.py
import psycopg
import pytest

import store

SESSION = "TEST-SESSION-INGEST-API"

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


def _cleanup(dsn):
    with psycopg.connect(dsn) as conn, conn.cursor() as cur:
        cur.execute("delete from logs where session_id=%s", (SESSION,))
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
                     "then apply attribution/sql/003_finops_readonly_and_admin_role.sql)")
    store._reset_connection()
    _cleanup(d)
    yield d
    store._reset_connection()
    _cleanup(d)


def test_ingest_creates_session_and_raw_row(dsn):
    result = store.ingest(FIRST_TURN, dsn)
    assert result["inserted"] is True
    assert result["session_id"] == SESSION
    with psycopg.connect(dsn) as conn, conn.cursor() as cur:
        cur.execute("select account_user, turn_count from sessions where session_id=%s", (SESSION,))
        assert cur.fetchone() == ("org-test", 1)


def test_ingest_is_idempotent_on_duplicate_dedupe_key(dsn):
    store.ingest(FIRST_TURN, dsn)
    store.ingest(FIRST_TURN, dsn)
    with psycopg.connect(dsn) as conn, conn.cursor() as cur:
        cur.execute("select count(*) from raw_data where session_id=%s", (SESSION,))
        assert cur.fetchone()[0] == 1
        cur.execute("select turn_count from sessions where session_id=%s", (SESSION,))
        assert cur.fetchone()[0] == 1


def test_ingest_writes_a_logs_row_on_success(dsn):
    store.ingest(FIRST_TURN, dsn)
    with psycopg.connect(dsn) as conn, conn.cursor() as cur:
        cur.execute("select level, event from logs where session_id=%s", (SESSION,))
        assert cur.fetchone() == ("INFO", "ingest_ok")
```

Run: `cd ingest-api && python -m pytest tests/test_store.py -v`
Expected: FAIL with `ModuleNotFoundError: No module named 'store'` (file doesn't exist yet).

- [ ] **Step 3: Implement `store.py`**

```python
# ingest-api/store.py
"""DB writer for the ingest API. Own copy -- not shared with
mitmproxy/db.py or attribution/loader (established project convention:
see attribution/docs/specs/08-mitm-live-ingest.md). Writes only to
sessions + raw_data (+ logs); token_counters/turn_classification are out
of scope. See docs/specs/local-mitm-capture-and-ingest-api.md."""
from __future__ import annotations

import hashlib
import json
import logging
import os
from datetime import datetime, timezone
from typing import Optional

import psycopg
from psycopg.types.json import Jsonb

DEFAULT_DSN = os.environ.get(
    "INGEST_DSN",
    "host=localhost port=5432 dbname=finops user=finops_admin password=finops_admin_dev connect_timeout=3",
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


def log_event(level: str, source: str, event: str, message: str = "",
              session_id: Optional[str] = None, raw_id: Optional[int] = None,
              context: Optional[dict] = None, dsn: str = DEFAULT_DSN) -> None:
    """Best-effort write to the `logs` table. Never raises -- falls back
    to stdlib logging (captured in the server's own stdout/stderr) if the
    write itself fails, since there's no client-side fallback file
    concern here (this process always has the real DB credential)."""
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
    """Insert one captured record into sessions + raw_data. Raises on
    failure after one reconnect attempt -- server.py turns that into a
    500 response, and the client's own JSONL fallback catches it from
    there. Returns {"session_id", "raw_id", "inserted"} on success."""
    meta = record_meta(rec)
    last_exc: Optional[Exception] = None
    for attempt in (1, 2):
        conn = None
        try:
            conn = get_connection(dsn)
            with conn.cursor() as cur:
                ensure_session_and_touch(
                    cur, meta["session_id"], meta["account_user"], meta["captured_at"])
                raw_id, inserted = insert_raw(cur, rec, meta)
                if inserted and is_message_call(meta["path"], meta["status"]):
                    bump_turn_count(cur, meta["session_id"])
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

- [ ] **Step 4: Run store tests, verify they pass**

Run: `cd ingest-api && python -m pytest tests/test_store.py -v`
Expected: `3 passed` (skipped if Postgres/Task 1 migration isn't up yet — run Task 1 first if so).

- [ ] **Step 5: Write the failing tests for `server.py`**

```python
# ingest-api/tests/test_server.py
import server


def test_valid_shape_accepts_a_real_looking_record():
    rec = {
        "request": {"method": "POST", "host": "api.anthropic.com", "path": "/v1/messages"},
        "response": {"status": 200},
    }
    assert server._valid_shape(rec) is True


def test_valid_shape_rejects_missing_request():
    assert server._valid_shape({"response": {"status": 200}}) is False


def test_valid_shape_rejects_missing_response():
    assert server._valid_shape({"request": {"method": "POST", "host": "h", "path": "/p"}}) is False


def test_valid_shape_rejects_non_dict_payload():
    assert server._valid_shape("not a dict") is False
    assert server._valid_shape(["also", "not"]) is False


def test_rate_limited_allows_up_to_the_limit_then_blocks():
    server._rate_state.clear()
    server.RATE_LIMIT_PER_MINUTE = 3
    assert server._rate_limited("1.2.3.4") is False
    assert server._rate_limited("1.2.3.4") is False
    assert server._rate_limited("1.2.3.4") is False
    assert server._rate_limited("1.2.3.4") is True


def test_rate_limited_tracks_ips_independently():
    server._rate_state.clear()
    server.RATE_LIMIT_PER_MINUTE = 1
    assert server._rate_limited("1.1.1.1") is False
    assert server._rate_limited("2.2.2.2") is False
```

Run: `cd ingest-api && python -m pytest tests/test_server.py -v`
Expected: FAIL with `ModuleNotFoundError: No module named 'server'`.

- [ ] **Step 6: Implement `server.py`**

```python
# ingest-api/server.py
"""Ingest API -- small ingest-only HTTPS service that accepts captured
mitm records and writes them to Postgres. Holds the only Postgres write
credential in this system; clients never get one. See
docs/specs/local-mitm-capture-and-ingest-api.md."""
from __future__ import annotations

import hmac
import json
import logging
import os
import ssl
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import store

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

INGEST_TOKEN = os.environ.get("INGEST_TOKEN", "")
MAX_BODY_BYTES = int(os.environ.get("MAX_BODY_BYTES", 5 * 1024 * 1024))  # 5 MB
RATE_LIMIT_PER_MINUTE = int(os.environ.get("RATE_LIMIT_PER_MINUTE", 120))
LISTEN_PORT = int(os.environ.get("LISTEN_PORT", 8090))
CERT_FILE = os.environ.get("INGEST_TLS_CERT", "certs/ingest-api-cert.pem")
KEY_FILE = os.environ.get("INGEST_TLS_KEY", "certs/ingest-api-key.pem")

_rate_lock = threading.Lock()
_rate_state: dict[str, list] = {}


def _rate_limited(client_ip: str) -> bool:
    now = time.time()
    window_start = now - 60.0
    with _rate_lock:
        timestamps = _rate_state.setdefault(client_ip, [])
        timestamps[:] = [t for t in timestamps if t > window_start]
        if len(timestamps) >= RATE_LIMIT_PER_MINUTE:
            return True
        timestamps.append(now)
        return False


def _valid_shape(rec) -> bool:
    if not isinstance(rec, dict):
        return False
    req = rec.get("request")
    resp = rec.get("response")
    if not isinstance(req, dict) or not isinstance(resp, dict):
        return False
    return (
        isinstance(req.get("method"), str)
        and isinstance(req.get("host"), str)
        and isinstance(req.get("path"), str)
        and "status" in resp
    )


class IngestHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    timeout = 30  # socket-level read timeout -- a client that declares a
    # Content-Length under MAX_BODY_BYTES but then sends slowly or never
    # finishes would otherwise block this handler's thread indefinitely
    # (ThreadingHTTPServer has no thread cap, so repeated stalls exhaust
    # threads -- a real slow-loris risk for a service explicitly designed
    # around abuse prevention).

    def log_message(self, fmt, *args):
        logging.info("%s - %s", self.client_address[0], fmt % args)

    def _send(self, code: int, payload: dict) -> None:
        body = json.dumps(payload).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path == "/health":
            self._send(200, {"status": "ok"})
            return
        self._send(404, {"error": "not found"})

    def do_POST(self):
        if self.path != "/ingest":
            self._send(404, {"error": "not found"})
            return

        client_ip = self.client_address[0]
        if _rate_limited(client_ip):
            self._send(429, {"error": "rate limited"})
            return

        auth = self.headers.get("Authorization", "")
        expected = f"Bearer {INGEST_TOKEN}"
        if not INGEST_TOKEN or not hmac.compare_digest(auth, expected):
            self._send(401, {"error": "unauthorized"})
            return

        length = int(self.headers.get("Content-Length", 0))
        if length <= 0 or length > MAX_BODY_BYTES:
            self._send(413, {"error": "payload too large or empty"})
            return

        raw_body = self.rfile.read(length)
        try:
            rec = json.loads(raw_body)
        except Exception:
            self._send(400, {"error": "invalid JSON"})
            return

        if not _valid_shape(rec):
            self._send(400, {"error": "payload does not look like a captured record"})
            return

        try:
            result = store.ingest(rec)
        except Exception as exc:
            logging.warning("ingest failed: %s", exc)
            self._send(500, {"error": "ingest failed"})
            return

        self._send(200, {"status": "ok", **result})


def make_server() -> ThreadingHTTPServer:
    server = ThreadingHTTPServer(("0.0.0.0", LISTEN_PORT), IngestHandler)
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(certfile=CERT_FILE, keyfile=KEY_FILE)
    server.socket = ctx.wrap_socket(server.socket, server_side=True)
    return server


if __name__ == "__main__":
    httpd = make_server()
    logging.info("ingest API listening on 0.0.0.0:%d (TLS)", LISTEN_PORT)
    httpd.serve_forever()
```

- [ ] **Step 7: Run server tests, verify they pass**

Run: `cd ingest-api && python -m pytest tests/test_server.py -v`
Expected: `6 passed`

- [ ] **Step 8: Commit**

```bash
git add ingest-api/
git commit -m "feat(ingest-api): new ingest service -- own DB-write copy, auth, validation, rate limiting"
```

---

### Task 3: Client-side `ingest_client.py`

**Files:**
- Create: `mitmproxy/ingest_client.py`
- Test: `mitmproxy/tests/test_ingest_client.py`

**Interfaces:**
- Consumes: nothing from earlier tasks (talks to the ingest API over plain HTTP semantics; doesn't import `store.py`).
- Produces: `async def send(rec: dict) -> None` — Task 4's `addon.py` calls this from its `response()` hook via `asyncio.create_task(ingest_client.send(rec))`. Never raises; on any failure it writes `rec` to a local JSONL fallback file and logs the outcome to a local rotating log file — no Postgres credential involved anywhere in this module.

- [ ] **Step 1: Write the failing tests**

```python
# mitmproxy/tests/test_ingest_client.py
import json
import ssl
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

import ingest_client

REC = {
    "ts": 1782980000.0,
    "request": {"method": "POST", "host": "api.anthropic.com", "path": "/v1/messages", "headers": {}},
    "response": {"status": 200, "headers": {}, "is_stream": False, "body": {"id": "msg_1"}},
}


class _RecordingHandler(BaseHTTPRequestHandler):
    received = []

    def do_POST(self):
        length = int(self.headers.get("Content-Length", 0))
        body = self.rfile.read(length)
        _RecordingHandler.received.append(
            {"path": self.path, "auth": self.headers.get("Authorization"), "body": json.loads(body)}
        )
        self.send_response(200)
        self.send_header("Content-Length", "2")
        self.end_headers()
        self.wfile.write(b"{}")

    def log_message(self, *args):
        pass


@pytest.fixture()
def fake_server(tmp_path, monkeypatch):
    _RecordingHandler.received = []
    httpd = HTTPServer(("127.0.0.1", 0), _RecordingHandler)
    port = httpd.server_address[1]
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()

    monkeypatch.setattr(ingest_client, "INGEST_URL", f"http://127.0.0.1:{port}/ingest")
    monkeypatch.setattr(ingest_client, "INGEST_TOKEN", "test-token")
    monkeypatch.setattr(ingest_client, "DATA_DIR", tmp_path)
    monkeypatch.setattr(ingest_client, "JSONL_FALLBACK", tmp_path / "fallback.jsonl")
    monkeypatch.setattr(ingest_client, "LOG_FILE_PATH", tmp_path / "client.log")
    monkeypatch.setattr(ingest_client, "_file_logger", None)

    yield httpd
    httpd.shutdown()


@pytest.mark.asyncio
async def test_send_posts_the_record_with_bearer_auth(fake_server):
    await ingest_client.send(REC)
    assert len(_RecordingHandler.received) == 1
    call = _RecordingHandler.received[0]
    assert call["path"] == "/ingest"
    assert call["auth"] == "Bearer test-token"
    assert call["body"] == REC


@pytest.mark.asyncio
async def test_send_falls_back_to_jsonl_when_server_unreachable(monkeypatch, tmp_path):
    monkeypatch.setattr(ingest_client, "INGEST_URL", "http://127.0.0.1:1/ingest")  # nothing listens on port 1
    monkeypatch.setattr(ingest_client, "INGEST_TOKEN", "test-token")
    monkeypatch.setattr(ingest_client, "JSONL_FALLBACK", tmp_path / "fallback.jsonl")
    monkeypatch.setattr(ingest_client, "LOG_FILE_PATH", tmp_path / "client.log")
    monkeypatch.setattr(ingest_client, "_file_logger", None)
    monkeypatch.setattr(ingest_client, "REQUEST_TIMEOUT", 1.0)

    await ingest_client.send(REC)

    fallback_lines = (tmp_path / "fallback.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(fallback_lines) == 1
    assert json.loads(fallback_lines[0]) == REC

    log_lines = (tmp_path / "client.log").read_text(encoding="utf-8").splitlines()
    assert '"event": "ingest_failed"' in log_lines[-1]
```

Add to `mitmproxy/requirements.txt`:
```
pytest-asyncio>=0.24
```

Run: `cd mitmproxy && python -m pytest tests/test_ingest_client.py -v`
Expected: FAIL with `ModuleNotFoundError: No module named 'ingest_client'`.

- [ ] **Step 2: Implement `ingest_client.py`**

```python
# mitmproxy/ingest_client.py
"""Client-side ingest module for the local mitm addon. Builds the
outgoing HTTP POST to the ingest API and sends it asynchronously so the
mitm response() hook never blocks on network I/O. Holds no Postgres
credential -- that lives only on the ingest API. See
docs/specs/local-mitm-capture-and-ingest-api.md."""
from __future__ import annotations

import asyncio
import json
import logging
import os
import ssl
import urllib.error
import urllib.request
from datetime import datetime, timezone
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Optional

INGEST_URL = os.environ.get("INGEST_URL", "https://localhost:8090/ingest")
INGEST_TOKEN = os.environ.get("INGEST_TOKEN", "")
INGEST_API_CERT = os.environ.get("INGEST_API_CERT", "")
REQUEST_TIMEOUT = float(os.environ.get("INGEST_TIMEOUT", "5"))

DATA_DIR = Path(os.environ.get("DATA_DIR", "data"))
JSONL_FALLBACK = DATA_DIR / "mitm-local-capture.jsonl"

LOG_FILE_PATH = DATA_DIR / "mitm-ingest-client.log"
LOG_FILE_MAX_BYTES = 50 * 1024 * 1024
LOG_FILE_BACKUP_COUNT = 5

_file_logger: Optional[logging.Logger] = None


def _get_file_logger() -> logging.Logger:
    global _file_logger
    if _file_logger is None:
        LOG_FILE_PATH.parent.mkdir(parents=True, exist_ok=True)
        logger = logging.getLogger("ingest_client.file")
        logger.setLevel(logging.INFO)
        logger.propagate = False
        handler = RotatingFileHandler(
            LOG_FILE_PATH, maxBytes=LOG_FILE_MAX_BYTES,
            backupCount=LOG_FILE_BACKUP_COUNT, encoding="utf-8",
        )
        handler.setFormatter(logging.Formatter("%(message)s"))
        logger.addHandler(handler)
        _file_logger = logger
    return _file_logger


def _log_locally(level: str, event: str, message: str = "") -> None:
    try:
        _get_file_logger().info(json.dumps({
            "ts": datetime.now(timezone.utc).isoformat(),
            "level": level, "event": event, "message": message,
        }, default=str))
    except Exception as exc:
        logging.warning("ingest_client: could not write local log file (%s)", exc)


def _write_jsonl_fallback(rec: dict) -> None:
    JSONL_FALLBACK.parent.mkdir(parents=True, exist_ok=True)
    with JSONL_FALLBACK.open("a", encoding="utf-8") as f:
        f.write(json.dumps(rec, ensure_ascii=False, default=str) + "\n")


def _build_ssl_context() -> ssl.SSLContext:
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    if INGEST_API_CERT:
        ctx.load_verify_locations(cafile=INGEST_API_CERT)
    ctx.check_hostname = False  # pinning to the exact cert, not a hostname
    return ctx


def _send_sync(rec: dict) -> None:
    body = json.dumps(rec, default=str).encode("utf-8")
    req = urllib.request.Request(
        INGEST_URL,
        data=body,
        method="POST",
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {INGEST_TOKEN}",
        },
    )
    try:
        ctx = _build_ssl_context() if INGEST_URL.startswith("https://") else None
        with urllib.request.urlopen(req, timeout=REQUEST_TIMEOUT, context=ctx) as resp:
            if resp.status != 200:
                raise RuntimeError(f"ingest API returned {resp.status}")
        _log_locally("INFO", "ingest_ok")
    except Exception as exc:
        _write_jsonl_fallback(rec)
        _log_locally("ERROR", "ingest_failed", str(exc))


async def send(rec: dict) -> None:
    """Fire-and-forget: runs the blocking POST on a background thread so
    the mitm addon's response() hook never blocks on network I/O."""
    loop = asyncio.get_event_loop()
    await loop.run_in_executor(None, _send_sync, rec)
```

- [ ] **Step 3: Run tests, verify they pass**

Run: `cd mitmproxy && python -m pytest tests/test_ingest_client.py -v`
Expected: `2 passed`

- [ ] **Step 4: Commit**

```bash
git add mitmproxy/ingest_client.py mitmproxy/tests/test_ingest_client.py mitmproxy/requirements.txt
git commit -m "feat(mitmproxy): add ingest_client -- async POST to the ingest API, JSONL+log fallback on failure"
```

---

### Task 4: Rewire `addon.py` for local mode

**Files:**
- Modify: `mitmproxy/addon.py` (full rewrite of the `db`-using tail; hook logic otherwise unchanged)
- Delete: `mitmproxy/db.py`, `mitmproxy/tests/test_db.py` (client no longer talks to Postgres directly at all — this logic now lives at `ingest-api/store.py`, Task 2)

**Interfaces:**
- Consumes: `ingest_client.send(rec)` from Task 3.
- Produces: a `response()` hook usable by both `mitmdump -s addon.py` (old forward-proxy style, kept working for reference) and `mitmproxy --mode local -s addon.py` (Task 5's actual invocation).

- [ ] **Step 1: Remove the retired client-side DB module**

```bash
git rm mitmproxy/db.py mitmproxy/tests/test_db.py
```

- [ ] **Step 2: Rewrite `addon.py`**

```python
# mitmproxy/addon.py
"""
Local capture mode -- mitmproxy --mode local (OS-level interception, no
HTTPS_PROXY needed). Captures Claude Code CLI + Claude Desktop traffic on
this machine and ships it to the ingest API. See
docs/specs/local-mitm-capture-and-ingest-api.md.

Trust: this machine's CA must be trusted by each surface separately (OS
trust store for Chat's Chromium renderer; NODE_EXTRA_CA_CERTS +
SSL_CERT_FILE for the CLI and the Code pane's Bun subprocess) -- handled
by scripts/setup-local-capture.ps1 (Task 5), not this addon. The Electron
main process and the Cowork VM may still refuse regardless; that's an
accepted blind spot, not something this addon claims to solve.

Logs are handled entirely by ingest_client.py now -- this addon never
touches Postgres and never holds a DB credential.
"""
import asyncio
import json
import os
import time

from mitmproxy import http

import ingest_client

HOST_FILTER = os.environ.get("HOST_FILTER", "")  # empty = use the built-in Claude-host allowlist below
REDACT = os.environ.get("REDACT_SECRETS", "true").lower() != "false"

SENSITIVE = {"authorization", "x-api-key", "cookie", "set-cookie", "anthropic-auth-token"}
# Local mode sees every process's traffic on this machine; this allowlist
# keeps unrelated traffic (git, browsers, everything else) from ever
# reaching the ingest API, independent of how --mode local:<process> is
# scoped on the command line.
CLAUDE_HOSTS = ("anthropic.com", "claude.ai", "claudeusercontent.com")


def _headers(headers) -> dict:
    out = {}
    for k, v in headers.items():
        if REDACT and k.lower() in SENSITIVE and v:
            out[k] = v[:14] + "…REDACTED"
        else:
            out[k] = v
    return out


def _decode(raw: bytes):
    if not raw:
        return None
    try:
        return json.loads(raw)
    except Exception:
        try:
            return {"_text": raw.decode("utf-8", "replace")}
        except Exception:
            return {"_bytes": len(raw)}


def _parse_sse(text: str) -> list:
    events = []
    for block in text.split("\n\n"):
        block = block.strip("\n")
        if not block:
            continue
        name = None
        data_lines = []
        for line in block.split("\n"):
            if line.startswith("event:"):
                name = line[len("event:"):].strip()
            elif line.startswith("data:"):
                data_lines.append(line[len("data:"):].strip())
        joined = "\n".join(data_lines)
        try:
            data = json.loads(joined)
        except Exception:
            data = joined
        events.append({"event": name, "data": data})
    return events


def response(flow: http.HTTPFlow) -> None:
    host = flow.request.pretty_host
    if HOST_FILTER:
        if HOST_FILTER not in host:
            return
    elif not any(h in host for h in CLAUDE_HOSTS):
        return

    content_type = flow.response.headers.get("content-type", "")
    is_sse = "text/event-stream" in content_type
    body_text = flow.response.get_text(strict=False) or ""

    rec = {
        "ts": time.time(),
        "request": {
            "method": flow.request.method,
            "url": flow.request.pretty_url,
            "host": flow.request.pretty_host,
            "path": flow.request.path,
            "http_version": flow.request.http_version,
            "headers": _headers(flow.request.headers),
            "body": _decode(flow.request.content or b""),
        },
        "response": {
            "status": flow.response.status_code,
            "headers": _headers(flow.response.headers),
            "is_stream": is_sse,
        },
    }
    if is_sse:
        rec["response"]["sse_events"] = _parse_sse(body_text)
        rec["response"]["raw"] = body_text
    else:
        rec["response"]["body"] = _decode(flow.response.content or b"")

    asyncio.create_task(ingest_client.send(rec))
```

- [ ] **Step 3: Manual smoke test (no automated test for this step — it needs a live mitmproxy process, covered end-to-end in Task 7)**

Confirm the module at least imports cleanly and the removed files are gone:
```powershell
cd mitmproxy
python -c "import ast; ast.parse(open('addon.py').read())"
Test-Path db.py  # expect False
```
Expected: no syntax errors, `db.py` no longer exists.

- [ ] **Step 4: Commit**

```bash
git add mitmproxy/addon.py
git commit -m "refactor(mitmproxy): addon posts to the ingest API instead of writing Postgres directly"
```

---

### Task 5: Native local-mode capture setup (trust + invocation)

**Files:**
- Modify: `mitmproxy/requirements.txt` (add the `mitmproxy` package itself — needed to actually run `mitmproxy --mode local`, not just test `db.py` as before)
- Create: `scripts/generate-ingest-api-cert.ps1`
- Create: `scripts/setup-local-capture.ps1`
- Create: `.mitm-lab/` (gitignored — local secrets/config, created by the setup script, not committed)
- Modify: `.gitignore` (add `.mitm-lab/`)

**Interfaces:**
- Consumes: `mitmproxy/addon.py` + `mitmproxy/ingest_client.py` from Tasks 3-4; the ingest API's expected env vars from Task 2 (`INGEST_TOKEN`, `INGEST_TLS_CERT`, `INGEST_TLS_KEY`).
- Produces: a running native `mitmproxy --mode local` process with trust configured, ready for Task 7's test traffic.

**Context — real, unresolved risk worth stating plainly:** `mitmproxy --mode local` elevates via Windows' `runas`, which can trigger an interactive UAC consent dialog. If that happens, a script/subagent cannot click through it — a human has to approve it once. This step should be run with that expectation, not assumed to be fully unattended.

- [ ] **Step 1: Add `mitmproxy` to requirements**

```
# mitmproxy/requirements.txt
psycopg[binary]>=3.1
pytest>=8.0
pytest-asyncio>=0.24
mitmproxy>=10.2
```

- [ ] **Step 2: Create the venv and install**

```powershell
cd mitmproxy
python -m venv .venv
./.venv/Scripts/python.exe -m pip install -r requirements.txt
```
Expected: installs cleanly, `mitmproxy`, `mitmdump` show up under `.venv/Scripts/`.

- [ ] **Step 3: Write the self-signed ingest-API cert generator**

```powershell
# scripts/generate-ingest-api-cert.ps1
# Generates a self-signed cert for the ingest API's own TLS (separate from
# and unrelated to the mitm CA -- see docs/specs/local-mitm-capture-and-ingest-api.md).
# For today's local test, the SAN is 127.0.0.1; a real deployment would use
# the VM's actual public IP instead.
param(
    [string]$OutDir = "ingest-api/certs",
    [string]$SanIp = "127.0.0.1"
)

New-Item -ItemType Directory -Force -Path $OutDir | Out-Null

$opensslConfig = @"
[req]
distinguished_name = req_distinguished_name
x509_extensions = v3_req
prompt = no

[req_distinguished_name]
CN = $SanIp

[v3_req]
subjectAltName = IP:$SanIp
"@
$configPath = Join-Path $OutDir "openssl.cnf"
Set-Content -Path $configPath -Value $opensslConfig -Encoding ascii

openssl req -x509 -newkey rsa:2048 -nodes `
    -keyout (Join-Path $OutDir "ingest-api-key.pem") `
    -out (Join-Path $OutDir "ingest-api-cert.pem") `
    -days 825 -config $configPath -extensions v3_req

Write-Host "Wrote $OutDir/ingest-api-cert.pem and ingest-api-key.pem (SAN: $SanIp)"
```

- [ ] **Step 4: Run it**

```powershell
./scripts/generate-ingest-api-cert.ps1
```
Expected: prints the "Wrote ..." line; `ingest-api/certs/ingest-api-cert.pem` and `-key.pem` exist.

- [ ] **Step 5: Write the local-capture setup script**

```powershell
# scripts/setup-local-capture.ps1
# One-time-ish setup for local mitm capture: reads the shared ingest
# token from a file you were given (or generates one locally if you're
# testing solo, with no file to point at), stores local config -- host,
# token, and the ingest API's own cert path -- trusts the mitm CA (OS
# store + NODE_EXTRA_CA_CERTS + SSL_CERT_FILE), and prints the exact
# command to start capture. See docs/specs/local-mitm-capture-and-ingest-api.md.

$ErrorActionPreference = "Stop"
$configDir = ".mitm-lab"
New-Item -ItemType Directory -Force -Path $configDir | Out-Null
$configPath = Join-Path $configDir "connection.env"
$ingestCertPath = (Resolve-Path "ingest-api/certs/ingest-api-cert.pem" -ErrorAction SilentlyContinue)
if (-not $ingestCertPath) {
    throw "ingest-api/certs/ingest-api-cert.pem not found -- run scripts/generate-ingest-api-cert.ps1 first."
}

if (-not (Test-Path $configPath)) {
    Write-Host "No local config found -- creating $configPath"
    $ingestHost = Read-Host "Ingest API host/IP (today: 127.0.0.1)"
    $tokenFilePath = Read-Host "Path to the token file you were given (leave blank to generate one for solo local testing)"

    if ([string]::IsNullOrWhiteSpace($tokenFilePath)) {
        $ingestToken = -join ((1..48) | ForEach-Object { "{0:x}" -f (Get-Random -Maximum 16) })
        Write-Host "No token file given -- generated a local-only token for solo testing."
        Write-Host "This is NOT how real multi-user distribution works (spec: admin generates one, hands it out via Drive) -- fine for today's local validation only."
    } else {
        if (-not (Test-Path $tokenFilePath)) {
            throw "No file found at '$tokenFilePath' -- check the path and try again."
        }
        $ingestToken = (Get-Content -Path $tokenFilePath -Raw).Trim()
        if ([string]::IsNullOrWhiteSpace($ingestToken)) {
            throw "Token file at '$tokenFilePath' is empty."
        }
        Write-Host "Token read from $tokenFilePath -- the token file itself is no longer needed after this."
    }

    @"
INGEST_URL=https://$($ingestHost):8090/ingest
INGEST_TOKEN=$ingestToken
INGEST_API_CERT=$ingestCertPath
"@ | Set-Content -Path $configPath -Encoding ascii
    Write-Host "Wrote $configPath"
}

# mitmproxy needs one run to generate its CA before we can install/trust it.
$mitmCaDir = "$env:USERPROFILE\.mitmproxy"
$mitmCaCert = Join-Path $mitmCaDir "mitmproxy-ca-cert.pem"
if (-not (Test-Path $mitmCaCert)) {
    Write-Host "Bootstrapping the mitm CA (one quick mitmdump run)..."
    Start-Process -FilePath "mitmproxy\.venv\Scripts\mitmdump.exe" -ArgumentList "--mode", "local:nonexistent-bootstrap-process" -NoNewWindow -PassThru | ForEach-Object {
        Start-Sleep -Seconds 3
        Stop-Process -Id $_.Id -Force -ErrorAction SilentlyContinue
    }
}

if (Test-Path $mitmCaCert) {
    Write-Host "Installing mitm CA into the Windows trust store (Chat/Chromium reads this)..."
    Import-Certificate -FilePath $mitmCaCert -CertStoreLocation "Cert:\CurrentUser\Root" | Out-Null
} else {
    Write-Warning "mitm CA cert not found at $mitmCaCert -- local mode may not have run successfully. Check for a UAC prompt that needs approval."
}

[System.Environment]::SetEnvironmentVariable("NODE_EXTRA_CA_CERTS", $mitmCaCert, "User")
[System.Environment]::SetEnvironmentVariable("SSL_CERT_FILE", $mitmCaCert, "User")

Write-Host ""
Write-Host "Setup complete. Before starting capture, load $configPath into this shell session:"
Write-Host "  Get-Content $configPath | ForEach-Object { if (`$_ -match '^([^=]+)=(.*)$') { Set-Item -Path (`"env:`" + `$Matches[1]) -Value `$Matches[2] } }"
Write-Host "Then start capture:"
Write-Host "  mitmproxy\.venv\Scripts\mitmdump.exe --mode local:Claude,claude.exe -s mitmproxy\addon.py"
Write-Host ""
Write-Host "Note: this may trigger a Windows admin-elevation prompt (WinDivert driver access) -- approve it once."
```

- [ ] **Step 6: Gitignore the local config**

```
# .gitignore (append)
.mitm-lab/
ingest-api/certs/
```

- [ ] **Step 7: Run the setup script, verify it completes**

```powershell
./scripts/setup-local-capture.ps1
```
Expected: prompts for host/token once, creates `.mitm-lab/connection.env`, installs the mitm CA (approve any UAC/admin prompt if one appears), sets `NODE_EXTRA_CA_CERTS`/`SSL_CERT_FILE` persistently, and prints the `mitmdump` invocation command.

- [ ] **Step 8: Commit**

```bash
git add mitmproxy/requirements.txt scripts/generate-ingest-api-cert.ps1 scripts/setup-local-capture.ps1 .gitignore
git commit -m "feat(mitmproxy): native local-capture setup -- venv, ingest-API cert, mitm CA trust"
```

---

### Task 6: Docker Compose for the ingest API

**Files:**
- Create: `ingest-api/Dockerfile`
- Create: `docker-compose.ingest-api.yml`
- Delete: `docker-compose.subscription.yml` (retired — capture no longer runs on a server at all; see spec's "What's retired")

**Interfaces:**
- Consumes: `attribution/docker-compose.yml`'s `finops-net` network (same pattern as the retired subscription compose file) and Task 1's `finops_admin` role.

- [ ] **Step 1: Remove the retired compose file**

```bash
git rm docker-compose.subscription.yml
```

- [ ] **Step 2: Write the ingest API Dockerfile**

```dockerfile
# ingest-api/Dockerfile
FROM python:3.12-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY store.py server.py .
CMD ["python", "server.py"]
```

- [ ] **Step 3: Write the compose file**

```yaml
# docker-compose.ingest-api.yml
# Ingest API -- see docs/specs/local-mitm-capture-and-ingest-api.md.
# Bound to 127.0.0.1 for today's local validation, where this machine
# stands in for a future real VM. A real deployment would bind 0.0.0.0
# on that VM instead, since this service is meant to be genuinely public.
services:
  ingest-api:
    build: ./ingest-api
    ports:
      - "127.0.0.1:8090:8090"
    environment:
      - INGEST_DSN=host=postgres port=5432 dbname=finops user=finops_admin password=finops_admin_dev connect_timeout=3
      - INGEST_TOKEN=${INGEST_TOKEN}
      - INGEST_TLS_CERT=/certs/ingest-api-cert.pem
      - INGEST_TLS_KEY=/certs/ingest-api-key.pem
    volumes:
      - ./ingest-api/certs:/certs:ro
    networks:
      - finops-net
    restart: unless-stopped

networks:
  finops-net:
    external: true
```

- [ ] **Step 4: Bring it up and verify the health check**

```powershell
$env:INGEST_TOKEN = (Get-Content .mitm-lab/connection.env | Select-String "INGEST_TOKEN=(.*)").Matches.Groups[1].Value
docker compose -f docker-compose.ingest-api.yml up -d --build
Start-Sleep -Seconds 2
curl.exe -k https://localhost:8090/health
```
Expected: `{"status": "ok"}`

- [ ] **Step 5: Commit**

```bash
git add ingest-api/Dockerfile docker-compose.ingest-api.yml
git commit -m "feat(ingest-api): Docker Compose deployment, retire the old forward-proxy compose file"
```

---

### Task 7: End-to-end local test

**Files:** none created — this task drives the already-built pieces and verifies the result. Reuses the `MITMTEST-*` tag convention from `docs/wip/capture-scope-test-protocol.md`.

**Interfaces:**
- Consumes: everything from Tasks 1-6.

- [ ] **Step 1: Confirm the full local stack is up**

```powershell
docker compose -f attribution/docker-compose.yml ps      # finops-postgres: healthy
docker compose -f docker-compose.ingest-api.yml ps        # ingest-api: running
curl.exe -k https://localhost:8090/health                 # {"status": "ok"}
```

- [ ] **Step 2: Start local capture**

`ingest_client.py` reads `INGEST_URL`/`INGEST_TOKEN`/`INGEST_API_CERT` from the process environment at import time — `.mitm-lab/connection.env` (Task 5) is not auto-loaded by PowerShell, so load it into this shell **before** starting `mitmdump`, in the same terminal/session that will run it:

```powershell
Get-Content .mitm-lab\connection.env | ForEach-Object { if ($_ -match '^([^=]+)=(.*)$') { Set-Item -Path ("env:" + $Matches[1]) -Value $Matches[2] } }
mitmproxy\.venv\Scripts\mitmdump.exe --mode local:claude.exe,Claude.exe -s mitmproxy\addon.py
```
Leave running in its own terminal. If process-name scoping doesn't match anything (verify via Step 3), fall back to `--mode local` (no process filter — the addon's own `CLAUDE_HOSTS` allowlist still keeps unrelated traffic out of the ingest API) and note the working process-name syntax for later.

If a captured record doesn't show up in Step 4's query, check first whether it silently fell back to the local JSONL file (`data/mitm-local-capture.jsonl`) or the rotating log (`data/mitm-ingest-client.log`) — that means either the env vars above weren't actually loaded into *this* terminal, or `INGEST_API_CERT` doesn't point at a valid cert (both were real gaps caught in this plan's own review before implementation).

- [ ] **Step 3: Headless CLI capture (known-good baseline, matches last session's confirmed-working pattern)**

```powershell
claude -p "Reply with exactly the word: done. Tag: MITMTEST-LOCAL-1"
```

- [ ] **Step 4: Verify it landed via the new path**

```powershell
docker compose -f attribution/docker-compose.yml exec -T postgres psql -U finops_admin -d finops -c "select r.id, r.session_id, r.captured_at from raw_data r where r.data::text ilike '%MITMTEST-LOCAL-1%';"
```
Expected: one row.

- [ ] **Step 5: Interactive CLI + Desktop surfaces (manual, human-driven)**

Following the same fresh-process discipline established last session (a new terminal window inside an already-running host app does **not** pick up trust/env changes — must be a genuinely fresh process), test at minimum:
- A fresh interactive `claude` session (new terminal launched from the Start Menu)
- Desktop Chat (fully quit + relaunch Desktop first)
- Desktop Cowork
- Desktop Code pane

For each, send a prompt containing a unique tag (`MITMTEST-LOCAL-CHAT`, etc.) and re-run Step 4's query substituting the tag. This is where local-mode capture is expected to do better than the old forward-proxy design — Chat and Cowork previously showed **zero** connection attempts through the proxy at all; local-mode's OS-level hook doesn't require their cooperation, so this is the real test of whether that holds.

- [ ] **Step 6: Check the abuse-prevention layer actually works**

```powershell
curl.exe -k -X POST https://localhost:8090/ingest -H "Authorization: Bearer wrong-token" -d '{}'
```
Expected: `401`

```powershell
curl.exe -k -X POST https://localhost:8090/ingest -H "Authorization: Bearer $env:INGEST_TOKEN" -d '{"not": "a real record"}'
```
Expected: `400`

- [ ] **Step 7: Record results**

Update `docs/wip/capture-scope-test-protocol.md` (or a new dated results note) with what actually got captured through the new path, same as the prior session's results table — this is the evidence for whether local mode actually solved Chat/Cowork, not an assumption.

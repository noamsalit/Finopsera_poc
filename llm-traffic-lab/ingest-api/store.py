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
import threading
from datetime import datetime, timezone
from typing import Optional

import psycopg
from psycopg.types.json import Jsonb

DEFAULT_DSN = os.environ.get(
    "INGEST_DSN",
    "host=localhost port=5432 dbname=finops user=finops_admin password=finops_admin_dev connect_timeout=3",
)

# One connection per worker thread, not a single shared module-level
# connection -- server.py runs on ThreadingHTTPServer, which handles each
# request on its own thread, and a psycopg connection is not safe for
# concurrent use from multiple threads at once. A shared connection let
# two concurrent captures (routine under Desktop's bursty traffic, see
# addon.py) desync the connection's protocol state, hanging it and every
# later request that also landed on it -- this is what wedged the
# deployed server after ~15-27h of normal traffic.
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

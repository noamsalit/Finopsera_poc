"""DB writer for the mitm capture addon. Standalone — no dependency on
attribution/loader (see attribution/docs/specs/08-mitm-live-ingest.md).
Writes only to sessions + raw_data (+ logs for troubleshooting);
token_counters/turn_classification are out of scope."""
from __future__ import annotations

import hashlib
import json
import logging
import os
from datetime import datetime, timezone
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Optional

import psycopg
from psycopg.types.json import Jsonb

DEFAULT_DSN = os.environ.get(
    "FINOPS_DSN",
    "host=localhost port=5432 dbname=finops user=finops password=finops connect_timeout=3",
)

# Local rotating log file — written unconditionally, independent of Postgres,
# so ingest activity stays visible even during a full DB outage (when the
# `logs` table itself can't be written to).
LOG_FILE_PATH = Path(os.environ.get("DATA_DIR", "data")) / "mitm-ingest.log"
LOG_FILE_MAX_BYTES = 50 * 1024 * 1024
LOG_FILE_BACKUP_COUNT = 5

_conn: Optional["psycopg.Connection"] = None
_file_logger: Optional[logging.Logger] = None


def _get_file_logger() -> logging.Logger:
    global _file_logger
    if _file_logger is None:
        LOG_FILE_PATH.parent.mkdir(parents=True, exist_ok=True)
        logger = logging.getLogger("db.ingest.file")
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
    """Writes every event to a local rotating log file unconditionally, then
    best-effort writes the same event to the `logs` table. The file write
    never depends on Postgres, so ingest activity stays visible even during a
    full DB outage — exactly when the `logs` table itself goes blind. Never
    raises, on either path, so this can never crash the real capture path
    that calls it."""
    try:
        _get_file_logger().info(json.dumps({
            "ts": datetime.now(timezone.utc).isoformat(),
            "level": level, "source": source, "event": event,
            "session_id": session_id, "raw_id": raw_id,
            "message": message, "context": context,
        }, default=str))
    except Exception as exc:
        logging.warning("db.log_event: could not write local log file (%s)", exc)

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
        logging.warning("db.log_event: could not write to logs table (%s): "
                         "%s/%s/%s %s", exc, level, source, event, message)


def ingest(rec: dict, dsn: str = DEFAULT_DSN) -> None:
    """Insert one captured record into sessions + raw_data.

    Raises on failure — including after one reconnect attempt on a dead
    connection. Caller (addon.py) is responsible for the JSONL fallback;
    this function never swallows an error. Every outcome (success, reconnect,
    final failure) is best-effort logged to the `logs` table via log_event()
    for troubleshooting."""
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
                "INFO", "db.ingest", "ingest_ok",
                f"attempt {attempt}", session_id=meta["session_id"], raw_id=raw_id,
                context={"path": meta["path"], "dedupe_key": meta["dedupe_key"],
                         "inserted": inserted, "attempt": attempt},
                dsn=dsn,
            )
            return
        except psycopg.OperationalError as exc:
            last_exc = exc
            _reset_connection()
            log_event(
                "WARNING", "db.ingest", "reconnect", str(exc),
                session_id=meta["session_id"],
                context={"path": meta["path"], "dedupe_key": meta["dedupe_key"], "attempt": attempt},
                dsn=dsn,
            )
            continue
        except Exception as exc:
            if conn is not None:
                conn.rollback()
            log_event(
                "ERROR", "db.ingest", "ingest_failed", str(exc),
                session_id=meta["session_id"],
                context={"path": meta["path"], "dedupe_key": meta["dedupe_key"], "attempt": attempt},
                dsn=dsn,
            )
            raise
    log_event(
        "ERROR", "db.ingest", "ingest_failed", str(last_exc),
        session_id=meta["session_id"],
        context={"path": meta["path"], "dedupe_key": meta["dedupe_key"], "attempt": "exhausted"},
        dsn=dsn,
    )
    raise last_exc

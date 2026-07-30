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
import queue
import threading
from datetime import datetime, timezone
from typing import Optional

import psycopg
from psycopg.types.json import Jsonb

import pathlib
import sys

_ATTRIBUTION_DIR = pathlib.Path(__file__).resolve().parent.parent / "attribution"
if str(_ATTRIBUTION_DIR) not in sys.path:
    sys.path.insert(0, str(_ATTRIBUTION_DIR))

from orchestrator.queue_state import ORCHESTRATOR_QUEUE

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
        # One session_id covers MANY independent conversations: Claude Code's
        # sub-agents run in the same CLI process and inherit the session
        # header (one real session had 54 distinct agents). NULL here means
        # the main thread -- a real value, not a missing one; main-thread
        # turns are 57% of billable spend. Without this, every sub-agent's
        # history mismatches the main thread's at position 0, gets read as
        # "history divergence", and is dumped inline where the orchestrator
        # never looks.
        "agent_id": header_get(req_headers, "x-claude-code-agent-id"),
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
          (dedupe_key, account_user, session_id, agent_id, captured_at, request_id, path,
           request_meta, response_meta)
        values (%s, %s, %s, %s, %s, %s, %s, %s, %s)
        on conflict (dedupe_key) do update set ingested_at = raw_data.ingested_at
        returning id, (xmax = 0) as inserted
        """,
        (meta["dedupe_key"], meta["account_user"], meta["session_id"], meta["agent_id"],
         meta["captured_at"], meta["request_id"], meta["path"],
         Jsonb(request_meta), Jsonb(response_meta)),
    )
    row = cur.fetchone()
    return row[0], row[1]


def is_dedup_complete(cur, raw_id: int) -> bool:
    cur.execute("select dedup_complete from raw_data where id=%s", (raw_id,))
    row = cur.fetchone()
    return bool(row and row[0])


def finalize_dedup(cur, raw_id: int, history_upto_pos, response_msg_pos) -> None:
    """Marks this record's dedup work done. Runs for EVERY ingested record,
    including non-message telemetry -- which is exactly why the
    token_counters insert no longer lives here (see insert_token_counters)."""
    cur.execute(
        "update raw_data set history_upto_pos=%s, response_msg_pos=%s, dedup_complete=true where id=%s",
        (history_upto_pos, response_msg_pos, raw_id),
    )


def insert_token_counters(cur, raw_id: int, session_id: Optional[str],
                           agent_id: Optional[str], ts,
                           model: Optional[str], stop_reason: Optional[str],
                           message_id: Optional[str], usage: dict) -> None:
    """One row per real conversation turn. Caller MUST gate this on
    is_message_call() -- see the call site in ingest()."""
    turn_index = None
    if session_id:
        cur.execute("select turn_count from sessions where session_id=%s", (session_id,))
        row = cur.fetchone()
        turn_index = row[0] if row else None
    cur.execute(
        """
        insert into token_counters
          (raw_id, session_id, agent_id, turn_index, ts, model, stop_reason, message_id,
           input_tokens, output_tokens, thinking_tokens, cache_read_tokens, cache_creation_tokens)
        values (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
        on conflict (raw_id) do nothing
        """,
        (raw_id, session_id, agent_id, turn_index, ts, model, stop_reason, message_id,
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


def strip_nuls(value):
    """Remove NUL (\\u0000) characters from every string in a captured record.

    Postgres `text`/`jsonb` cannot represent \\u0000 -- it rejects the whole
    statement with `unsupported Unicode escape sequence: \\u0000 cannot be
    converted to text`. Real captured traffic contains them: a Read of a
    binary file lands verbatim in a tool_result, and one such turn poisons
    every write for that record.

    This is not cosmetic. Without it the turn's shell row is already
    committed while dedup then fails, so raw_data.data stays NULL and the
    content is stored NOWHERE -- and because dedup_complete is also still
    false, every redelivery re-enters the same block and fails identically.
    35 of 99 message turns were lost this way in a single day before this
    fix, silently: /ingest returned 500 and the row looked merely
    'incomplete'.

    Applied to the raw record at the very top of ingest(), which is the one
    choke point every downstream write flows through (parse_record,
    reconstruct_response, and all the Jsonb() writes read from `rec`).
    Strings without a NUL are returned unchanged, so the common path only
    pays the walk, not a copy.
    """
    if isinstance(value, str):
        return value.replace("\x00", "") if "\x00" in value else value
    if isinstance(value, dict):
        return {k: strip_nuls(v) for k, v in value.items()}
    if isinstance(value, list):
        return [strip_nuls(v) for v in value]
    return value


def ingest(rec: dict, dsn: str = DEFAULT_DSN) -> dict:
    """Insert one captured record: sessions + raw_data shell + the dedup
    tables + token_counters. Never lets a shape/schema problem drop the
    turn -- see docs/superpowers/specs/2026-07-19-raw-data-dedup-design.md
    ("a turn always gets a row, full stop"). Raises only on a real DB
    connectivity failure, after one reconnect attempt, same as before."""
    rec = strip_nuls(rec)
    meta = record_meta(rec)

    # Non-message traffic (Claude Desktop telemetry: usage polling, event
    # logging, plugin/skill lists) is parsed by the same code path as a real
    # turn, so it reports every /v1/messages field as "missing" -- model,
    # input_tokens, output_tokens, cache_read, cache_creation. Those fields
    # were never supposed to be there.
    #
    # Logged at the original severity this produced 20k ERROR rows: ~61% of the
    # logs table, growing without bound, and it buried the failures that
    # mattered -- three genuine production bugs hid in that noise.
    #
    # These rows are dropped rather than merely downgraded. log_event has no
    # level filter, so a DEBUG row costs exactly as much table growth as an
    # ERROR one; downgrading would fix how it reads while leaving the volume
    # problem untouched. Their information content is zero: telemetry having no
    # `model`/`usage` is true by construction, every time, for every such
    # record. The same issue on a real turn keeps its original severity,
    # because there it IS a defect.
    _is_real_turn = is_message_call(meta["path"], meta["status"])

    def _log(severity: str, message: str) -> None:
        if not _is_real_turn:
            return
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

                # A side-channel call is excluded here for the same reason a
                # count_tokens call is (review finding C1): it carries the
                # session/agent headers and a full messages[] history, but is
                # not a real conversation turn. Letting it through corrupts the
                # log from both ends -- an extra instruction block on the
                # request, and a 3-5 word summary response occupying the
                # position the real assistant message belongs at. It still gets
                # a raw_data row and token counters; it just does not define
                # the conversation.
                if (meta["session_id"] and is_message_call(meta["path"], meta["status"])
                        and not dedup.is_side_channel_call(parsed["messages"])):
                    dedup_result = dedup.run_dedup_for_turn(
                        conn, meta["session_id"], meta["agent_id"], raw_id,
                        parsed["system_chunks"], parsed["tools"], parsed["messages"],
                        trimmed_response_content,
                        log_fn=_dedup_log,
                    )
                    # Per the design's Edge Cases: divergence means the
                    # session-scoped append-only log couldn't safely
                    # accept this turn's messages -- it must still be
                    # stored (inline fallback), never silently dropped.
                    #
                    # Also fall back when response_msg_pos is still None
                    # despite no divergence: on every genuinely successful
                    # dedup completion, append_response_message always
                    # returns a real integer position. The ONLY ways
                    # response_msg_pos stays None are (a) the
                    # message-append step itself failed internally
                    # (message_step_succeeded stays False in dedup.py), or
                    # (b) the response-append step itself failed
                    # internally after a successful message append --
                    # both are isolated per-step failures caught by
                    # dedup.py's own inner try/except (logged there, not
                    # surfaced as divergence_detected), which otherwise
                    # would leave this turn's content unwritten to BOTH
                    # session_messages and raw_data.data while
                    # finalize_dedup still marks dedup_complete=true --
                    # silently losing it with no redelivery repair
                    # possible (review finding I3).
                    needs_inline_fallback = (
                        dedup_result["divergence_detected"]
                        or dedup_result["response_msg_pos"] is None
                    )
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
                    # Either no session_id at all (no scope to dedupe
                    # against) or a non-message-call record (count_tokens,
                    # a non-200 error/retry response, etc.) that still
                    # carries the session header and a messages[] body but
                    # is NOT a real conversation turn -- running it through
                    # the append-only dedup pipeline would insert a phantom
                    # entry at the next session_messages position and
                    # silently corrupt/drop the real next turn's append
                    # (see review finding C1). Both cases fall back to
                    # inline storage; not an error case, just a different
                    # path.
                    dedup_result = {"history_upto_pos": None, "response_msg_pos": None,
                                     "divergence_detected": False}
                    needs_inline_fallback = True

                with conn.cursor() as cur:
                    if needs_inline_fallback:
                        insert_inline_fallback(
                            cur, raw_id, parsed["system_chunks"], parsed["tools"],
                            parsed["messages"], trimmed_response_content)
                    # Deliberately NOT gated on `inserted`: this whole
                    # block already only runs inside `if not
                    # already_complete:`, so a redelivered retry of a row
                    # that crashed between run_dedup_for_turn's commit and
                    # this block's own commit (inserted=False on the
                    # retry, since insert_raw_shell hits `on conflict`)
                    # still bumps turn_count exactly once here -- on
                    # whichever attempt actually completes the turn, not
                    # only when completion and initial insertion happen
                    # to coincide. Once finalize_dedup below commits
                    # dedup_complete=true, any FUTURE redelivery finds
                    # already_complete=True at the top of ingest() and
                    # skips this whole block, so a normally-completing
                    # turn still only bumps once, exactly as before.
                    # bump_turn_count must run BEFORE insert_token_counters:
                    # the latter reads sessions.turn_count to derive
                    # turn_index, so it needs the post-bump value.
                    if is_message_call(meta["path"], meta["status"]):
                        bump_turn_count(cur, meta["session_id"])
                        # Gated on is_message_call for the same reason the
                        # bump above is: a token_counters row is only
                        # meaningful for a real conversation turn. This was
                        # previously done unconditionally inside
                        # finalize_dedup, which runs for EVERY ingested
                        # record (its job is marking dedup_complete) -- so
                        # every Claude Desktop telemetry ping
                        # (/api/event_logging/v2/batch, usage polling,
                        # plugin lists) wrote an all-zero, model-less,
                        # session-less counter row. That accumulated to 4156
                        # junk rows -- 89% of the table -- silently skewing
                        # any per-turn aggregate that didn't know to filter
                        # `model is not null`.
                        insert_token_counters(
                            cur, raw_id, meta["session_id"], meta["agent_id"],
                            meta["captured_at"],
                            parsed["request_meta"].get("model"),
                            reconstructed.get("stop_reason"), reconstructed.get("id"),
                            usage,
                        )
                    finalize_dedup(
                        cur, raw_id,
                        dedup_result["history_upto_pos"], dedup_result["response_msg_pos"],
                    )
                conn.commit()

                # Enqueue AFTER this commit, not inside the dedup branch above.
                # Placing it earlier would mean a later failure in this same
                # block (finalize_dedup or this commit itself) rolls back
                # dedup_complete while the turn has already been queued and
                # possibly processed on another connection -- redelivery would
                # then re-enqueue, double-appending sessions.task_ids (which
                # has no idempotency guard of its own). Enqueueing only after
                # dedup_complete is actually committed makes redelivery
                # short-circuit at the top of ingest() (already_complete=True)
                # before reaching this point -- i.e. effectively exactly-once.
                if meta["session_id"] and is_message_call(meta["path"], meta["status"]):
                    try:
                        ORCHESTRATOR_QUEUE.put_nowait(raw_id)
                    except queue.Full:
                        log_event(
                            "WARNING", "ingest_api", "orchestrator_queue_full",
                            f"dropped orchestration for raw_id={raw_id}",
                            session_id=meta["session_id"], raw_id=raw_id, dsn=dsn,
                        )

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

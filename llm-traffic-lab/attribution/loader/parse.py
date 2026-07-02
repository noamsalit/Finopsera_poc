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
        if not usage:
            return None
        stop = ((md.get("data", {}) or {}).get("delta", {}) or {}).get("stop_reason")
        msg = ((ms or {}).get("data", {}) or {}).get("message", {}) or {}
        return _usage_row(usage, stop, msg.get("id"), msg.get("model"))
    body = resp.get("body", {}) or {}
    usage = body.get("usage", {}) or {}
    if not usage:
        return None
    return _usage_row(usage, body.get("stop_reason"), body.get("id"), body.get("model"))

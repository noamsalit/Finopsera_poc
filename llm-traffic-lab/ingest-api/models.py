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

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
        if not isinstance(data, dict):
            # The mitmproxy addon deliberately emits a raw string for
            # `data` when an SSE `data:` line isn't valid JSON (e.g. a
            # truncated/partial flush). Nothing in this event is usable --
            # skip it rather than raising (see review finding I2).
            continue
        etype = event.get("event")

        if etype == "message_start":
            message = data.get("message") or {}
            message_id = message.get("id")
            model = message.get("model")
            diagnostics = message.get("diagnostics")
        elif etype == "content_block_start":
            idx = data.get("index")
            if idx is None:
                continue
            blocks[idx] = dict(data.get("content_block") or {})
        elif etype == "content_block_delta":
            idx = data.get("index")
            if idx is None:
                continue
            blocks.setdefault(idx, {})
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
        if idx not in blocks:
            continue
        if not raw:
            blocks[idx]["input"] = {}
            continue
        try:
            blocks[idx]["input"] = json.loads(raw)
        except (json.JSONDecodeError, TypeError):
            # Stream truncated/cancelled mid-tool-call, leaving incomplete
            # JSON -- best-effort reconstruction, not a raise (I2).
            blocks[idx]["input"] = {}

    content = [blocks[i] for i in sorted(blocks.keys())]

    return {
        "id": message_id,
        "model": model,
        "content": content,
        "stop_reason": stop_reason,
        "usage": usage,
        "diagnostics": diagnostics,
    }

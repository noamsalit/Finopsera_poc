"""
Mode D — subscription capture via mitmproxy (TLS interception).

Runs as a FORWARD proxy. Claude Code is pointed at it with HTTPS_PROXY and trusts
mitmproxy's CA via NODE_EXTRA_CA_CERTS, so it keeps talking to api.anthropic.com
with its normal subscription OAuth token. Billing stays on your Pro/Max plan and
we capture the traffic in transit — no ANTHROPIC_BASE_URL / ANTHROPIC_API_KEY.

Logs request + response (headers, body, reassembled SSE) to
data/mitm-subscription.jsonl. Auth/cookie headers are masked by default
(set REDACT_SECRETS=false to keep them).

Note: mitmproxy buffers each response before this hook fires, so Claude Code's
live token streaming will appear in bursts rather than token-by-token. Faithful
for capture; slightly less smooth for interactive use.
"""
import json
import logging
import os
import time
from pathlib import Path

from mitmproxy import http

import db

DATA_DIR = Path(os.environ.get("DATA_DIR", "/data"))
DATA_DIR.mkdir(parents=True, exist_ok=True)
LOG_FILE = DATA_DIR / "mitm-subscription.jsonl"
HOST_FILTER = os.environ.get("HOST_FILTER", "api.anthropic.com")
REDACT = os.environ.get("REDACT_SECRETS", "true").lower() != "false"

SENSITIVE = {"authorization", "x-api-key", "cookie", "set-cookie", "anthropic-auth-token"}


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


def _write_jsonl(rec: dict) -> None:
    with LOG_FILE.open("a", encoding="utf-8") as f:
        f.write(json.dumps(rec, ensure_ascii=False, default=str) + "\n")


def response(flow: http.HTTPFlow) -> None:
    if HOST_FILTER and HOST_FILTER not in flow.request.pretty_host:
        return

    content_type = flow.response.headers.get("content-type", "")
    is_sse = "text/event-stream" in content_type
    # .content is decompressed by mitmproxy (raw_content is on-the-wire bytes)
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

    try:
        db.ingest(rec)
    except Exception as exc:
        _write_jsonl(rec)
        logging.warning("mitm-subscription: DB insert failed (%s); wrote fallback to %s", exc, LOG_FILE)

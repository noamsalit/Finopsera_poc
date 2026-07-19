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

# asyncio.create_task() only holds a WEAK reference to the task it returns --
# if nothing else references it, the task can be garbage-collected before it
# ever runs (silently dropping the capture), especially under the bursty,
# many-concurrent-requests traffic Desktop generates. Holding a strong
# reference here, cleared via the done-callback, is the standard fix.
_background_tasks: set = set()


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

    task = asyncio.create_task(ingest_client.send(rec))
    _background_tasks.add(task)
    task.add_done_callback(_background_tasks.discard)

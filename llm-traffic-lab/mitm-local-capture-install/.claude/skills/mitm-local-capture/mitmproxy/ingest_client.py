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

# Must match, character-for-character, the prefix install.ps1's
# Invoke-Verification embeds at the start of its "claude -p" verification
# prompt (after this prefix it appends a per-run nonce). Only bodies
# containing this marker get a body snippet logged locally (see
# _send_sync) -- ordinary production requests never contain it, so they log
# no extra content, same as before commit 901128e.
VERIFICATION_MARKER = "mitm-local-capture-verify-marker:"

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
        # NOTE: this bundled copy intentionally diverges here from
        # mitmproxy/ingest_client.py (the production capture code this file
        # was originally packaged as a byte-identical copy of). install.ps1's
        # Invoke-Verification has no DB/SSH/remote access by design (see
        # docs/superpowers/specs/2026-07-13-endpoint-deployment-design.md,
        # "Verification"), so it can only confirm success from this local log
        # file. But local mode captures EVERY claude.exe process on the
        # machine, not just the one spawned for verification -- so a plain
        # "an ingest_ok line appeared" check can false-PASS on unrelated
        # concurrent Claude Code traffic. To let the caller confirm it saw
        # its *own* request, embed a snippet of the outgoing body in the log
        # line so a nonce placed in the "claude -p" verification prompt can
        # be grepped for.
        #
        # The snippet is a window AROUND the marker's actual byte offset in
        # `body`, not a blind prefix from byte 0. An earlier version of this
        # fix used `body[:2048]`, on the assumption that a single-turn
        # "claude -p" call's prompt text would land within the first ~1.5KB
        # (true for the fixture data it was checked against). Live testing
        # proved that assumption wrong: Claude Code's auto-memory feature
        # injects a "<system-reminder>" block (MEMORY.md contents) ahead of
        # the user's actual prompt text for EVERY call, including single-turn
        # "-p" invocations -- confirmed against a real captured record where
        # this preamble alone ran past 100KB, pushing the marker far beyond
        # any fixed prefix cap and silently breaking verification (the
        # request WAS captured and shipped correctly; only the local snippet
        # used to confirm it locally was wrong). Searching for the marker's
        # real position and windowing around it is correct regardless of how
        # much preamble precedes it.
        #
        # This snippet must NOT be logged for ordinary production requests --
        # doing so unconditionally would permanently retain real prompt
        # content in this plaintext rotating log (up to 250MB across the
        # 5x50MB backups) for every captured request on an installed
        # machine, which is a real increase in local at-rest exposure this
        # fix never intended to cause. So it's gated on VERIFICATION_MARKER,
        # which must match, character-for-character, the prefix install.ps1's
        # Invoke-Verification embeds in its "claude -p" verification prompt.
        # Ordinary user prompts essentially never contain this marker by
        # coincidence, so this keeps normal production ingest_ok lines
        # identical to pre-901128e (empty message) while still letting
        # Invoke-Verification reliably grep its own nonce, no matter how
        # much unrelated content precedes it in the body.
        marker_bytes = VERIFICATION_MARKER.encode("utf-8")
        marker_idx = body.find(marker_bytes)
        if marker_idx != -1:
            window_start = max(0, marker_idx - 50)
            window_end = min(len(body), marker_idx + 300)
            body_snippet = body[window_start:window_end].decode("utf-8", errors="replace")
            _log_locally("INFO", "ingest_ok", body_snippet)
        else:
            _log_locally("INFO", "ingest_ok")
    except Exception as exc:
        _write_jsonl_fallback(rec)
        _log_locally("ERROR", "ingest_failed", str(exc))


async def send(rec: dict) -> None:
    """Fire-and-forget: runs the blocking POST on a background thread so
    the mitm addon's response() hook never blocks on network I/O."""
    loop = asyncio.get_event_loop()
    await loop.run_in_executor(None, _send_sync, rec)

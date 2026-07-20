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
from logging.handlers import RotatingFileHandler

import store
from orchestrator.pool import start_worker_pool

INGEST_TOKEN = os.environ.get("INGEST_TOKEN", "")
MAX_BODY_BYTES = int(os.environ.get("MAX_BODY_BYTES", 5 * 1024 * 1024))  # 5 MB
RATE_LIMIT_PER_MINUTE = int(os.environ.get("RATE_LIMIT_PER_MINUTE", 120))
LISTEN_PORT = int(os.environ.get("LISTEN_PORT", 8090))
CERT_FILE = os.environ.get("INGEST_TLS_CERT", "certs/ingest-api-cert.pem")
KEY_FILE = os.environ.get("INGEST_TLS_KEY", "certs/ingest-api-key.pem")

# File handler is on top of Docker's own json-file log driver (also capped
# at 10m/5 in docker-compose.ingest-api.yml) -- this one lives at a plain
# path on the mounted volume so it can be tailed/grepped directly without
# going through `docker logs`.
LOG_FILE_PATH = os.environ.get("LOG_FILE_PATH", "logs/ingest-api.log")
LOG_FILE_MAX_BYTES = 10 * 1024 * 1024
LOG_FILE_BACKUP_COUNT = 5
_log_dir = os.path.dirname(LOG_FILE_PATH)
if _log_dir:
    os.makedirs(_log_dir, exist_ok=True)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
    handlers=[
        logging.StreamHandler(),
        RotatingFileHandler(LOG_FILE_PATH, maxBytes=LOG_FILE_MAX_BYTES, backupCount=LOG_FILE_BACKUP_COUNT),
    ],
)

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


class TLSThreadingHTTPServer(ThreadingHTTPServer):
    """Wraps each accepted connection in TLS inside its own worker thread,
    instead of wrapping the listening socket itself. Wrapping the listening
    socket makes the TLS handshake part of accept() on the single main
    accept-loop thread -- any client that opens a TCP connection and never
    completes the handshake (routine background noise for a public IP;
    port scanners do this constantly) blocks that thread forever, which
    wedges the entire server since no other connection can ever be
    accepted again. Handshaking per-connection, with a timeout, means a
    single bad handshake only drops that one connection."""

    def __init__(self, server_address, handler_class, ssl_context):
        super().__init__(server_address, handler_class)
        self._ssl_context = ssl_context

    def finish_request(self, request, client_address):
        request.settimeout(10)  # bound handshake time so a stalled client can't hold a thread forever
        try:
            tls_request = self._ssl_context.wrap_socket(request, server_side=True)
        except (ssl.SSLError, OSError) as exc:
            logging.info("TLS handshake failed from %s: %s", client_address[0], exc)
            request.close()
            return
        tls_request.settimeout(None)
        self.RequestHandlerClass(tls_request, client_address, self)


def make_server() -> TLSThreadingHTTPServer:
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(certfile=CERT_FILE, keyfile=KEY_FILE)
    return TLSThreadingHTTPServer(("0.0.0.0", LISTEN_PORT), IngestHandler, ctx)


if __name__ == "__main__":
    httpd = make_server()
    if os.environ.get("ORCHESTRATOR_ENABLED") == "1":
        start_worker_pool()
    else:
        logging.warning(
            "ORCHESTRATOR_ENABLED != '1' -- orchestrator worker pool NOT started. "
            "See Task 11's deployment preconditions before enabling."
        )
    logging.info("ingest API listening on 0.0.0.0:%d (TLS)", LISTEN_PORT)
    httpd.serve_forever()

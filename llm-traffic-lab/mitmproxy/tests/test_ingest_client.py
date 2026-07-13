import json
import ssl
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

import ingest_client

REC = {
    "ts": 1782980000.0,
    "request": {"method": "POST", "host": "api.anthropic.com", "path": "/v1/messages", "headers": {}},
    "response": {"status": 200, "headers": {}, "is_stream": False, "body": {"id": "msg_1"}},
}


class _RecordingHandler(BaseHTTPRequestHandler):
    received = []

    def do_POST(self):
        length = int(self.headers.get("Content-Length", 0))
        body = self.rfile.read(length)
        _RecordingHandler.received.append(
            {"path": self.path, "auth": self.headers.get("Authorization"), "body": json.loads(body)}
        )
        self.send_response(200)
        self.send_header("Content-Length", "2")
        self.end_headers()
        self.wfile.write(b"{}")

    def log_message(self, *args):
        pass


@pytest.fixture()
def fake_server(tmp_path, monkeypatch):
    _RecordingHandler.received = []
    httpd = HTTPServer(("127.0.0.1", 0), _RecordingHandler)
    port = httpd.server_address[1]
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()

    monkeypatch.setattr(ingest_client, "INGEST_URL", f"http://127.0.0.1:{port}/ingest")
    monkeypatch.setattr(ingest_client, "INGEST_TOKEN", "test-token")
    monkeypatch.setattr(ingest_client, "DATA_DIR", tmp_path)
    monkeypatch.setattr(ingest_client, "JSONL_FALLBACK", tmp_path / "fallback.jsonl")
    monkeypatch.setattr(ingest_client, "LOG_FILE_PATH", tmp_path / "client.log")
    monkeypatch.setattr(ingest_client, "_file_logger", None)

    yield httpd
    httpd.shutdown()


@pytest.mark.asyncio
async def test_send_posts_the_record_with_bearer_auth(fake_server):
    await ingest_client.send(REC)
    assert len(_RecordingHandler.received) == 1
    call = _RecordingHandler.received[0]
    assert call["path"] == "/ingest"
    assert call["auth"] == "Bearer test-token"
    assert call["body"] == REC


@pytest.mark.asyncio
async def test_send_falls_back_to_jsonl_when_server_unreachable(monkeypatch, tmp_path):
    monkeypatch.setattr(ingest_client, "INGEST_URL", "http://127.0.0.1:1/ingest")  # nothing listens on port 1
    monkeypatch.setattr(ingest_client, "INGEST_TOKEN", "test-token")
    monkeypatch.setattr(ingest_client, "JSONL_FALLBACK", tmp_path / "fallback.jsonl")
    monkeypatch.setattr(ingest_client, "LOG_FILE_PATH", tmp_path / "client.log")
    monkeypatch.setattr(ingest_client, "_file_logger", None)
    monkeypatch.setattr(ingest_client, "REQUEST_TIMEOUT", 1.0)

    await ingest_client.send(REC)

    fallback_lines = (tmp_path / "fallback.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(fallback_lines) == 1
    assert json.loads(fallback_lines[0]) == REC

    log_lines = (tmp_path / "client.log").read_text(encoding="utf-8").splitlines()
    assert '"event": "ingest_failed"' in log_lines[-1]

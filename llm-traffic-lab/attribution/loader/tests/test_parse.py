from datetime import datetime, timezone

from loader import parse
from loader.tests.fixtures import STREAM_MSG, NON_STREAM_MSG, NON_MESSAGE


def test_extract_usage_streaming():
    u = parse.extract_usage(STREAM_MSG)
    assert u == {
        "input_tokens": 4477, "output_tokens": 229, "thinking_tokens": 37,
        "cache_read_tokens": 21915, "cache_creation_tokens": 4103,
        "stop_reason": "end_turn", "message_id": "msg_test1", "model": "claude-opus-4-8",
    }


def test_extract_usage_non_streaming():
    u = parse.extract_usage(NON_STREAM_MSG)
    assert u["input_tokens"] == 8
    assert u["output_tokens"] == 1
    assert u["thinking_tokens"] == 0
    assert u["stop_reason"] == "max_tokens"
    assert u["message_id"] == "msg_test2"


def test_extract_usage_non_message_returns_none():
    assert parse.extract_usage(NON_MESSAGE) is None
    assert parse.is_message_call(NON_MESSAGE) is False


def test_is_message_call_matches_base_path_only():
    # exact base path (query string allowed), but NOT sub-resources
    assert parse.is_message_call({"request": {"path": "/v1/messages?beta=true"},
                                  "response": {"status": 200}}) is True
    assert parse.is_message_call({"request": {"path": "/v1/messages/count_tokens"},
                                  "response": {"status": 200}}) is False
    assert parse.is_message_call({"request": {"path": "/v1/messages/batches"},
                                  "response": {"status": 200}}) is False


def test_header_get_is_case_insensitive():
    h = {"X-Claude-Code-Session-Id": "abc"}
    assert parse.header_get(h, "x-claude-code-session-id") == "abc"
    assert parse.header_get(h, "missing") is None


def test_record_meta_fields():
    m = parse.record_meta(STREAM_MSG, "rawline")
    assert m["session_id"] == "TEST-SESSION"
    assert m["request_id"] == "req_TEST_STREAM"
    assert m["account_user"] == "org-test"
    assert m["path"] == "/v1/messages?beta=true"
    assert m["dedupe_key"] == "req_TEST_STREAM"
    assert m["captured_at"] == datetime.fromtimestamp(1782974580.5, tz=timezone.utc)


def test_dedupe_key_falls_back_to_hash():
    rec = {"response": {"headers": {}}}
    assert parse.dedupe_key(rec, "the-raw-line").startswith("sha1:")


def test_iter_records_skips_malformed_lines(tmp_path):
    p = tmp_path / "sample.jsonl"
    p.write_text(
        '{"ts": 1, "request": {"path": "/x"}}\n'
        '\n'
        'not-json-at-all\n'
        '{"ts": 2, "request": {"path": "/y"}}\n',
        encoding="utf-8",
    )
    out = list(parse.iter_records(str(p)))
    assert len(out) == 2                     # blank + malformed skipped
    raw0, rec0 = out[0]
    assert isinstance(rec0, dict) and rec0["ts"] == 1
    assert raw0 == '{"ts": 1, "request": {"path": "/x"}}'
    assert out[1][1]["ts"] == 2


def test_is_message_call_requires_200():
    assert parse.is_message_call({"request": {"path": "/v1/messages"},
                                  "response": {"status": 500}}) is False


def test_extract_usage_streaming_empty_usage_returns_none():
    rec = {"ts": 1, "request": {"path": "/v1/messages"},
           "response": {"status": 200, "is_stream": True, "sse_events": [
               {"event": "message_start", "data": {"message": {"id": "m", "model": "x", "usage": {}}}},
               {"event": "message_delta", "data": {"delta": {"stop_reason": "end_turn"}, "usage": {}}}]}}
    assert parse.extract_usage(rec) is None

"""Sample capture records, structurally faithful to real wire shapes."""

STREAM_MSG = {
    "ts": 1782974580.5,
    "request": {
        "path": "/v1/messages?beta=true",
        "headers": {"X-Claude-Code-Session-Id": "TEST-SESSION"},
        "body": {"model": "claude-opus-4-8"},
    },
    "response": {
        "status": 200,
        "is_stream": True,
        "headers": {"request-id": "req_TEST_STREAM", "anthropic-organization-id": "org-test"},
        "sse_events": [
            {"event": "message_start", "data": {"message": {
                "id": "msg_test1", "model": "claude-opus-4-8",
                # real shape carries extra keys we must ignore; output_tokens here is PARTIAL
                "usage": {"input_tokens": 4477, "cache_read_input_tokens": 21915,
                          "cache_creation_input_tokens": 4103, "output_tokens": 6,
                          "cache_creation": {"ephemeral_5m_input_tokens": 0,
                                             "ephemeral_1h_input_tokens": 4103},
                          "service_tier": "standard", "inference_geo": "not_available"}}}},
            {"event": "message_delta", "data": {
                "delta": {"stop_reason": "end_turn"},
                # message_delta carries the FINAL usage, plus extra keys (iterations, ...) we ignore
                "usage": {"input_tokens": 4477, "cache_read_input_tokens": 21915,
                          "cache_creation_input_tokens": 4103, "output_tokens": 229,
                          "output_tokens_details": {"thinking_tokens": 37},
                          "service_tier": "standard",
                          "iterations": [{"input_tokens": 4477, "output_tokens": 229,
                                          "type": "message"}]}}},
            {"event": "message_stop", "data": {}},
        ],
    },
}

NON_STREAM_MSG = {
    "ts": 1782974590.0,
    "request": {
        "path": "/v1/messages",
        "headers": {"X-Claude-Code-Session-Id": "TEST-SESSION"},
        "body": {"model": "claude-haiku-4-5-20251001"},
    },
    "response": {
        "status": 200,
        "is_stream": False,
        "headers": {"request-id": "req_TEST_NONSTREAM", "anthropic-organization-id": "org-test"},
        "body": {"id": "msg_test2", "model": "claude-haiku-4-5-20251001",
                 "stop_reason": "max_tokens",
                 "usage": {"input_tokens": 8, "cache_read_input_tokens": 0,
                           "cache_creation_input_tokens": 0, "output_tokens": 1}},
    },
}

NON_MESSAGE = {
    "ts": 1782974570.0,
    "request": {"path": "/api/eval", "headers": {"X-Claude-Code-Session-Id": "TEST-SESSION"}},
    "response": {"status": 200, "is_stream": False,
                 "headers": {"request-id": "req_TEST_OP"}, "body": {"flags": {}}},
}

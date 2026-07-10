"""Sample capture records for db.py tests — structurally faithful to the
`rec` shape addon.py builds in response()."""

SESSION = "TEST-SESSION-MITM"

# No org header — exercises the "first record lacks account_user" backfill case.
NON_MESSAGE = {
    "ts": 1782979990.0,
    "request": {
        "method": "GET",
        "url": "https://api.anthropic.com/api/eval",
        "host": "api.anthropic.com",
        "path": "/api/eval",
        "headers": {"x-claude-code-session-id": SESSION},
        "body": None,
    },
    "response": {
        "status": 200,
        "headers": {"request-id": "req_TEST_OP"},
        "is_stream": False,
        "body": {"flags": {}},
    },
}

FIRST_TURN = {
    "ts": 1782980000.0,
    "request": {
        "method": "POST",
        "url": "https://api.anthropic.com/v1/messages",
        "host": "api.anthropic.com",
        "path": "/v1/messages",
        "headers": {"x-claude-code-session-id": SESSION},
        "body": {"model": "claude-opus-4-8"},
    },
    "response": {
        "status": 200,
        "headers": {"request-id": "req_TEST_FIRST", "anthropic-organization-id": "org-test"},
        "is_stream": False,
        "body": {"id": "msg_1", "model": "claude-opus-4-8", "stop_reason": "end_turn",
                  "usage": {"input_tokens": 10, "output_tokens": 5}},
    },
}

SECOND_TURN = {
    "ts": 1782980010.0,
    "request": {
        "method": "POST",
        "url": "https://api.anthropic.com/v1/messages",
        "host": "api.anthropic.com",
        "path": "/v1/messages",
        "headers": {"x-claude-code-session-id": SESSION},
        "body": {"model": "claude-opus-4-8"},
    },
    "response": {
        "status": 200,
        "headers": {"request-id": "req_TEST_SECOND", "anthropic-organization-id": "org-test"},
        "is_stream": False,
        "body": {"id": "msg_2", "model": "claude-opus-4-8", "stop_reason": "end_turn",
                  "usage": {"input_tokens": 20, "output_tokens": 8}},
    },
}

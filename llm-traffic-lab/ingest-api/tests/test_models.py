import models


def test_parse_record_extracts_request_meta():
    rec = {
        "request": {
            "host": "api.anthropic.com",
            "headers": {"X-Stainless-Retry-Count": "0", "Content-Length": "100"},
            "body": {
                "model": "claude-sonnet-5",
                "max_tokens": 1024,
                "stream": True,
                "output_config": {"effort": "high"},
                "diagnostics": {"previous_message_id": "msg_prev"},
                "system": [],
                "tools": [],
                "messages": [],
            },
        },
        "response": {"status": 200},
    }
    parsed = models.parse_record(rec, log_fn=lambda sev, msg: None)
    assert parsed["request_meta"]["model"] == "claude-sonnet-5"
    assert parsed["request_meta"]["max_tokens"] == 1024
    assert parsed["request_meta"]["output_config_effort"] == "high"
    assert parsed["request_meta"]["previous_message_id"] == "msg_prev"
    assert parsed["response_meta"]["status"] == 200


def test_parse_record_header_lookup_is_case_insensitive():
    # Real captured headers vary in casing across the same field (e.g.
    # X-Stainless-Retry-Count vs x-stainless-retry-count) -- a
    # case-sensitive .get() would silently return None on real data.
    rec = {
        "request": {
            "headers": {"x-stainless-retry-count": "2", "content-length": "500"},
            "body": {"model": "m", "system": [], "tools": [], "messages": []},
        },
        "response": {"status": 200},
    }
    parsed = models.parse_record(rec, log_fn=lambda sev, msg: None)
    assert parsed["request_meta"]["retry_count"] == 2
    assert parsed["request_meta"]["content_length"] == 500


def test_parse_record_extracts_system_chunks_and_tools():
    rec = {
        "request": {
            "body": {
                "model": "m",
                "system": [{"type": "text", "text": "hello", "cache_control": {"type": "ephemeral"}}],
                "tools": [{"name": "Bash", "description": "runs bash", "input_schema": {"big": "schema"}}],
                "messages": [],
            }
        },
        "response": {"status": 200},
    }
    parsed = models.parse_record(rec, log_fn=lambda sev, msg: None)
    assert parsed["system_chunks"] == [{"type": "text", "text": "hello"}]
    assert parsed["tools"] == [{"name": "Bash", "description": "runs bash"}]


def test_parse_record_normalizes_and_trims_messages():
    rec = {
        "request": {
            "body": {
                "model": "m",
                "system": [],
                "tools": [],
                "messages": [
                    {"role": "user", "content": "hello"},
                    {"role": "assistant", "content": [
                        {"type": "tool_use", "id": "t1", "name": "Bash", "input": {"command": "ls"}},
                        {"type": "thinking", "thinking": "...", "signature": "SHOULD_BE_DROPPED"},
                    ]},
                ],
            }
        },
        "response": {"status": 200},
    }
    parsed = models.parse_record(rec, log_fn=lambda sev, msg: None)
    assert parsed["messages"][0]["content"] == [{"type": "text", "text": "hello"}]
    assert parsed["messages"][1]["content"][0] == {"type": "tool_use", "id": "t1", "name": "Bash", "input": {"command": "ls"}}
    assert "signature" not in parsed["messages"][1]["content"][1]


def test_parse_record_never_raises_on_missing_fields():
    parsed = models.parse_record({}, log_fn=lambda sev, msg: None)
    assert parsed["request_meta"] == {}
    assert parsed["system_chunks"] == []


def test_completeness_check_logs_missing_keep_field_as_warning():
    logged = []
    models.parse_record(
        {"request": {"body": {}}, "response": {"status": 200}},
        log_fn=lambda sev, msg: logged.append((sev, msg)),
    )
    assert ("WARNING", "RequestMeta.model missing (KEEP-tier field)") in logged


def test_validate_usage_logs_missing_field_as_error():
    logged = []
    result = models.validate_usage(None, log_fn=lambda sev, msg: logged.append((sev, msg)))
    assert result == {}
    assert ("ERROR", "Usage.input_tokens missing (KEEP-tier field)") in logged


def test_validate_usage_extracts_thinking_tokens_from_nested_details():
    result = models.validate_usage(
        {"input_tokens": 2, "output_tokens": 543,
         "cache_read_input_tokens": 100, "cache_creation_input_tokens": 0,
         "output_tokens_details": {"thinking_tokens": 200}},
        log_fn=lambda sev, msg: None,
    )
    assert result["thinking_tokens"] == 200
    assert result["output_tokens"] == 543

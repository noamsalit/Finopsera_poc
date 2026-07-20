import sse_reconstruct


def test_reconstructs_non_streaming_body():
    response = {
        "body": {
            "id": "msg_1", "model": "claude-sonnet-5",
            "content": [{"type": "text", "text": "hi"}],
            "stop_reason": "end_turn",
            "usage": {"input_tokens": 5, "output_tokens": 2},
        }
    }
    result = sse_reconstruct.reconstruct_response(response)
    assert result["id"] == "msg_1"
    assert result["model"] == "claude-sonnet-5"
    assert result["content"] == [{"type": "text", "text": "hi"}]
    assert result["stop_reason"] == "end_turn"
    assert result["usage"] == {"input_tokens": 5, "output_tokens": 2}


def test_reconstructs_streaming_text_response():
    response = {
        "sse_events": [
            {"event": "message_start", "data": {"type": "message_start",
             "message": {"id": "msg_2", "model": "claude-sonnet-5", "diagnostics": None}}},
            {"event": "content_block_start", "data": {"index": 0,
             "content_block": {"type": "text", "text": ""}}},
            {"event": "content_block_delta", "data": {"index": 0,
             "delta": {"type": "text_delta", "text": "hel"}}},
            {"event": "content_block_delta", "data": {"index": 0,
             "delta": {"type": "text_delta", "text": "lo"}}},
            {"event": "content_block_stop", "data": {"index": 0}},
            {"event": "message_delta", "data": {"type": "message_delta",
             "delta": {"stop_reason": "end_turn"},
             "usage": {"input_tokens": 5, "output_tokens": 2}}},
            {"event": "message_stop", "data": {"type": "message_stop"}},
        ]
    }
    result = sse_reconstruct.reconstruct_response(response)
    assert result["id"] == "msg_2"
    assert result["model"] == "claude-sonnet-5"
    assert result["content"] == [{"type": "text", "text": "hello"}]
    assert result["stop_reason"] == "end_turn"
    assert result["usage"] == {"input_tokens": 5, "output_tokens": 2}


def test_reconstructs_streaming_tool_use_with_input_json_delta():
    response = {
        "sse_events": [
            {"event": "message_start", "data": {"message": {"id": "msg_3", "model": "m"}}},
            {"event": "content_block_start", "data": {"index": 0,
             "content_block": {"type": "tool_use", "id": "t1", "name": "Bash", "input": {}}}},
            {"event": "content_block_delta", "data": {"index": 0,
             "delta": {"type": "input_json_delta", "partial_json": '{"command"'}}},
            {"event": "content_block_delta", "data": {"index": 0,
             "delta": {"type": "input_json_delta", "partial_json": ': "ls"}'}}},
            {"event": "content_block_stop", "data": {"index": 0}},
            {"event": "message_delta", "data": {"delta": {"stop_reason": "tool_use"}, "usage": {}}},
        ]
    }
    result = sse_reconstruct.reconstruct_response(response)
    assert result["content"] == [{"type": "tool_use", "id": "t1", "name": "Bash", "input": {"command": "ls"}}]


def test_reconstructs_streaming_thinking_with_signature():
    response = {
        "sse_events": [
            {"event": "message_start", "data": {"message": {"id": "msg_4", "model": "m"}}},
            {"event": "content_block_start", "data": {"index": 0,
             "content_block": {"type": "thinking", "thinking": "", "signature": ""}}},
            {"event": "content_block_delta", "data": {"index": 0,
             "delta": {"type": "thinking_delta", "thinking": "reasoning..."}}},
            {"event": "content_block_delta", "data": {"index": 0,
             "delta": {"type": "signature_delta", "signature": "abc123"}}},
            {"event": "content_block_stop", "data": {"index": 0}},
            {"event": "message_delta", "data": {"delta": {"stop_reason": "end_turn"}, "usage": {}}},
        ]
    }
    result = sse_reconstruct.reconstruct_response(response)
    # signature is kept at this layer (raw fidelity) -- Task 3's ContentBlock
    # model is what strips it later, not this reconstruction step. Keeping
    # the two concerns (SSE accumulation vs. KEEP/NICE trimming) separate.
    assert result["content"][0]["thinking"] == "reasoning..."
    assert result["content"][0]["signature"] == "abc123"


def test_reconstructs_empty_response_gracefully():
    assert sse_reconstruct.reconstruct_response({}) == {
        "id": None, "model": None, "content": [], "stop_reason": None,
        "usage": None, "diagnostics": None,
    }


def test_malformed_string_data_on_content_block_delta_does_not_raise():
    # Review finding I2: the mitmproxy addon deliberately emits a raw
    # string for `data` when an SSE `data:` line isn't valid JSON (e.g. a
    # truncated/partial flush). `.get(...)` on a string would raise
    # AttributeError -- the malformed event must be skipped, not crash
    # the whole reconstruction.
    response = {
        "sse_events": [
            {"event": "message_start", "data": {"message": {"id": "msg_5", "model": "m"}}},
            {"event": "content_block_start", "data": {"index": 0,
             "content_block": {"type": "text", "text": ""}}},
            {"event": "content_block_delta", "data": {"index": 0,
             "delta": {"type": "text_delta", "text": "hel"}}},
            # malformed: data is a raw string, not a dict (truncated flush)
            {"event": "content_block_delta", "data": "not-json-truncated-flush"},
            {"event": "content_block_delta", "data": {"index": 0,
             "delta": {"type": "text_delta", "text": "lo"}}},
            {"event": "message_delta", "data": {"delta": {"stop_reason": "end_turn"}, "usage": {}}},
        ]
    }
    result = sse_reconstruct.reconstruct_response(response)
    assert result["id"] == "msg_5"
    # the malformed event contributed nothing, but the surrounding valid
    # deltas still accumulated correctly
    assert result["content"] == [{"type": "text", "text": "hello"}]
    assert result["stop_reason"] == "end_turn"


def test_truncated_input_json_delta_yields_empty_input_not_a_raise():
    # Review finding I2: json.loads on accumulated input_json_delta
    # partial JSON raises if the stream was truncated/cancelled
    # mid-tool-call. Must degrade to input={} rather than raising.
    response = {
        "sse_events": [
            {"event": "message_start", "data": {"message": {"id": "msg_6", "model": "m"}}},
            {"event": "content_block_start", "data": {"index": 0,
             "content_block": {"type": "tool_use", "id": "t1", "name": "Bash", "input": {}}}},
            {"event": "content_block_delta", "data": {"index": 0,
             "delta": {"type": "input_json_delta", "partial_json": '{"command": "l'}}},
            # stream cut off here -- partial_json never forms valid JSON
            {"event": "message_delta", "data": {"delta": {"stop_reason": "tool_use"}, "usage": {}}},
        ]
    }
    result = sse_reconstruct.reconstruct_response(response)
    assert result["content"] == [{"type": "tool_use", "id": "t1", "name": "Bash", "input": {}}]


def test_content_block_start_missing_index_is_skipped_other_blocks_reconstruct():
    # Review finding I2: data["index"] raises KeyError if a malformed
    # content_block_start/content_block_delta event is missing the
    # `index` key. Must skip that event, not crash the whole response --
    # and other, well-formed blocks must still reconstruct normally.
    response = {
        "sse_events": [
            {"event": "message_start", "data": {"message": {"id": "msg_7", "model": "m"}}},
            # malformed: no "index" key at all
            {"event": "content_block_start", "data": {"content_block": {"type": "text", "text": ""}}},
            {"event": "content_block_start", "data": {"index": 0,
             "content_block": {"type": "text", "text": ""}}},
            {"event": "content_block_delta", "data": {"index": 0,
             "delta": {"type": "text_delta", "text": "still works"}}},
            {"event": "message_delta", "data": {"delta": {"stop_reason": "end_turn"}, "usage": {}}},
        ]
    }
    result = sse_reconstruct.reconstruct_response(response)
    assert result["content"] == [{"type": "text", "text": "still works"}]
    assert result["stop_reason"] == "end_turn"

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

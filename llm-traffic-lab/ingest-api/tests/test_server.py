import server


def test_valid_shape_accepts_a_real_looking_record():
    rec = {
        "request": {"method": "POST", "host": "api.anthropic.com", "path": "/v1/messages"},
        "response": {"status": 200},
    }
    assert server._valid_shape(rec) is True


def test_valid_shape_rejects_missing_request():
    assert server._valid_shape({"response": {"status": 200}}) is False


def test_valid_shape_rejects_missing_response():
    assert server._valid_shape({"request": {"method": "POST", "host": "h", "path": "/p"}}) is False


def test_valid_shape_rejects_non_dict_payload():
    assert server._valid_shape("not a dict") is False
    assert server._valid_shape(["also", "not"]) is False


def test_rate_limited_allows_up_to_the_limit_then_blocks():
    server._rate_state.clear()
    server.RATE_LIMIT_PER_MINUTE = 3
    assert server._rate_limited("1.2.3.4") is False
    assert server._rate_limited("1.2.3.4") is False
    assert server._rate_limited("1.2.3.4") is False
    assert server._rate_limited("1.2.3.4") is True


def test_rate_limited_tracks_ips_independently():
    server._rate_state.clear()
    server.RATE_LIMIT_PER_MINUTE = 1
    assert server._rate_limited("1.1.1.1") is False
    assert server._rate_limited("2.2.2.2") is False

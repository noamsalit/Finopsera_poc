import json
import os
from unittest.mock import patch, MagicMock

from pydantic import BaseModel

from orchestrator.claude_cli_client import ClaudeCliClient, _cli_subprocess_env, _extract_and_validate


class _Result(BaseModel):
    value: float


def test_extract_and_validate_parses_well_formed_json():
    stdout = json.dumps({"result": json.dumps({"value": 0.5})})
    parsed = _extract_and_validate(stdout, _Result)
    assert parsed == _Result(value=0.5)


def test_extract_and_validate_strips_markdown_fences():
    inner = "```json\n" + json.dumps({"value": 0.9}) + "\n```"
    stdout = json.dumps({"result": inner})
    parsed = _extract_and_validate(stdout, _Result)
    assert parsed == _Result(value=0.9)


def test_extract_and_validate_returns_none_on_malformed_json():
    stdout = json.dumps({"result": "not json at all"})
    assert _extract_and_validate(stdout, _Result) is None


def test_extract_and_validate_returns_none_on_schema_mismatch():
    stdout = json.dumps({"result": json.dumps({"wrong_field": 1})})
    assert _extract_and_validate(stdout, _Result) is None


def test_extract_and_validate_returns_none_on_non_json_stdout():
    assert _extract_and_validate("not even an envelope", _Result) is None


def test_cli_subprocess_env_strips_billing_and_proxy_related_vars():
    fake_env = dict(os.environ)
    fake_env["ANTHROPIC_API_KEY"] = "sk-should-be-stripped"
    fake_env["ANTHROPIC_BASE_URL"] = "https://should-be-stripped"
    fake_env["ANTHROPIC_AUTH_TOKEN"] = "should-be-stripped"
    with patch.dict(os.environ, fake_env, clear=True):
        env = _cli_subprocess_env()
    assert "ANTHROPIC_API_KEY" not in env
    assert "ANTHROPIC_BASE_URL" not in env
    assert "ANTHROPIC_AUTH_TOKEN" not in env


def test_parse_asserts_single_message():
    client = ClaudeCliClient()
    try:
        client.parse(model="m", max_tokens=1, thinking={}, messages=[{"role": "user", "content": "a"}, {"role": "user", "content": "b"}], output_format=_Result)
        assert False, "expected AssertionError"
    except AssertionError:
        pass


def test_parse_invokes_cli_and_returns_parsed_output():
    client = ClaudeCliClient()
    fake_completed = MagicMock(stdout=json.dumps({"result": json.dumps({"value": 0.7})}))
    with patch("orchestrator.claude_cli_client.subprocess.run", return_value=fake_completed) as run:
        response = client.parse(
            model="claude-opus-4-8", max_tokens=4096, thinking={"type": "adaptive"},
            messages=[{"role": "user", "content": "classify this"}], output_format=_Result,
        )
    assert response.parsed_output == _Result(value=0.7)
    called_args = run.call_args.args[0]
    assert called_args[:2] == ["claude", "-p"]
    assert "--model" in called_args and "claude-opus-4-8" in called_args
    # The prompt must go on STDIN, never argv: as an argument it raises
    # `[Errno 7] Argument list too long` once it exceeds ARG_MAX (~128KB),
    # which a single turn's conversation text routinely does -- 22% of turns
    # in a backfill over real historical data. Assert both halves, since
    # passing it in BOTH places would still blow up.
    assert "classify this" in run.call_args.kwargs["input"]
    assert not any("classify this" in a for a in called_args)


def test_messages_property_returns_self():
    client = ClaudeCliClient()
    assert client.messages is client

"""Shim over the `claude` CLI that satisfies the exact interface
ActivityClassifier/TicketCorrelator already call
(client.messages.parse(...) -> response.parsed_output), so both workers
run unmodified against the user's Claude Code subscription instead of the
Anthropic SDK. See docs/superpowers/specs/2026-07-20-orchestrator-design.md
("LLM Client: ClaudeCliClient Shim")."""
import json
import os
import subprocess
from types import SimpleNamespace

_STRIPPED_ENV_VARS = ("ANTHROPIC_API_KEY", "ANTHROPIC_BASE_URL", "ANTHROPIC_AUTH_TOKEN")


def _cli_subprocess_env() -> dict:
    env = dict(os.environ)
    for var in _STRIPPED_ENV_VARS:
        env.pop(var, None)
    return env


def _extract_and_validate(stdout: str, output_format):
    try:
        envelope = json.loads(stdout)
        raw_result = envelope["result"]
    except Exception:
        return None
    text = raw_result.strip()
    if text.startswith("```"):
        text = text.split("\n", 1)[1] if "\n" in text else text
        if text.endswith("```"):
            text = text.rsplit("```", 1)[0]
        text = text.strip()
        if text.startswith("json"):
            text = text[4:].strip()
    try:
        return output_format.model_validate_json(text)
    except Exception:
        return None


class ClaudeCliClient:
    @property
    def messages(self):
        return self

    def parse(self, model, max_tokens, thinking, messages, output_format):
        assert len(messages) == 1, "ClaudeCliClient assumes a single-message prompt"
        prompt = messages[0]["content"]
        schema = output_format.model_json_schema()
        full_prompt = (
            f"{prompt}\n\nRespond with ONLY a single JSON object matching "
            f"this schema, no other text:\n{json.dumps(schema)}"
        )
        # The prompt goes on STDIN, not argv. Passing it as a command-line
        # argument raises `[Errno 7] Argument list too long` once the prompt
        # exceeds the OS ARG_MAX (~128KB on Linux) -- and a single turn's
        # conversation text routinely does: a backfill over historical turns
        # hit this on 44 of 200 turns (22%). It had not yet fired in
        # production only because the orchestrator had processed just 84
        # turns, all small deduped session_messages rows. It would have
        # started failing silently as soon as coverage grew.
        completed = subprocess.run(
            ["claude", "-p", "--output-format", "json", "--model", model],
            input=full_prompt,
            env=_cli_subprocess_env(),
            capture_output=True, text=True, timeout=120,
        )
        parsed_output = _extract_and_validate(completed.stdout, output_format)
        return SimpleNamespace(parsed_output=parsed_output)

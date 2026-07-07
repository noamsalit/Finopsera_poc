import pytest

from workers.tool_use_fingerprint import fingerprint_tool_use


def _confidence_map(result):
    return {entry["bucket"]: entry["confidence"] for entry in result}


def test_research_tools_score_research_bucket():
    tool_calls = [{"name": "Read", "input": {}}, {"name": "Grep", "input": {}}]
    scores = _confidence_map(fingerprint_tool_use(tool_calls))
    assert scores["research"] == 1.0
    assert scores["development"] == 0.0


def test_development_tools_score_development_bucket():
    tool_calls = [{"name": "Write", "input": {}}, {"name": "Edit", "input": {}}]
    scores = _confidence_map(fingerprint_tool_use(tool_calls))
    assert scores["development"] == 1.0


def test_bash_without_git_prefix_scores_development():
    tool_calls = [{"name": "Bash", "input": {"command": "pytest tests/"}}]
    scores = _confidence_map(fingerprint_tool_use(tool_calls))
    assert scores["development"] == 1.0
    assert scores["operations"] == 0.0


def test_git_command_scores_operations():
    tool_calls = [{"name": "Bash", "input": {"command": "git commit -m 'fix bug'"}}]
    scores = _confidence_map(fingerprint_tool_use(tool_calls))
    assert scores["operations"] == 1.0
    assert scores["development"] == 0.0


def test_gh_command_scores_operations():
    tool_calls = [{"name": "PowerShell", "input": {"command": "gh pr create --title x"}}]
    scores = _confidence_map(fingerprint_tool_use(tool_calls))
    assert scores["operations"] == 1.0


def test_gmail_tool_scores_administration():
    tool_calls = [{"name": "mcp__claude_ai_Gmail__create_draft", "input": {}}]
    scores = _confidence_map(fingerprint_tool_use(tool_calls))
    assert scores["administration"] == 1.0


def test_unknown_tool_scores_unclassified():
    tool_calls = [{"name": "SomeRandomTool", "input": {}}]
    scores = _confidence_map(fingerprint_tool_use(tool_calls))
    assert scores["unclassified"] == 1.0


def test_mixed_tools_produce_proportional_scores_sorted_descending():
    tool_calls = [
        {"name": "Read", "input": {}},
        {"name": "Read", "input": {}},
        {"name": "Write", "input": {}},
    ]
    result = fingerprint_tool_use(tool_calls)
    assert len(result) == 7
    confidences = [entry["confidence"] for entry in result]
    assert confidences == sorted(confidences, reverse=True)
    scores = _confidence_map(result)
    assert scores["research"] == pytest.approx(2 / 3)
    assert scores["development"] == pytest.approx(1 / 3)


def test_empty_tool_calls_returns_unclassified_full_confidence():
    result = fingerprint_tool_use([])
    scores = _confidence_map(result)
    assert scores["unclassified"] == 1.0
    assert sum(scores.values()) == pytest.approx(1.0)
    assert len(result) == 7


def test_git_substring_not_matched_unless_leading_word():
    tool_calls = [{"name": "Bash", "input": {"command": 'echo "gh done"'}}]
    scores = _confidence_map(fingerprint_tool_use(tool_calls))
    assert scores["operations"] == 0.0
    assert scores["development"] == 1.0


def test_missing_input_key_defaults_to_empty_command():
    tool_calls = [{"name": "Bash"}]
    scores = _confidence_map(fingerprint_tool_use(tool_calls))
    assert scores["development"] == 1.0
    assert scores["operations"] == 0.0

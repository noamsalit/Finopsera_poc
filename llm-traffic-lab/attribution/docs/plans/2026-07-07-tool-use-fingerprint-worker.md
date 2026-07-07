# Tool-Use Fingerprint Worker Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Implement `fingerprint_tool_use`, a pure function that scores a list of tool calls against the 7-bucket activity taxonomy using deterministic name/command heuristics — no LLM, no I/O.

**Architecture:** One new module, `workers/tool_use_fingerprint.py`, containing a fixed tool-name-to-bucket lookup table, a small command-string check for Bash/PowerShell, and the aggregation function itself. It imports `ActivityBucket` from `workers/activity_classifier.py` (the first cross-worker import in this project) so the heuristic and the LLM classifier can never define different taxonomies. This is a single, self-contained deliverable — unlike item #4, there's no natural second independent unit to parallelize here.

**Tech Stack:** Python 3.12 (existing `.venv` at `llm-traffic-lab/attribution/.venv`, already has `pytest`). No new dependencies — this module only needs the standard library plus the existing `workers.activity_classifier` import.

## Global Constraints

- **Design source:** `llm-traffic-lab/attribution/docs/specs/06-tool-use-fingerprint.md` — this plan implements the worker contract from that doc exactly. If anything here conflicts with that doc, the doc wins.
- `fingerprint_tool_use(tool_calls: list[dict]) -> list[dict]` is the only public function. `tool_calls` is a list of `{"name": str, "input": dict}` dicts, already fully reconstructed by the caller — this worker does no SSE/streaming reconstruction.
- Categorization table (fixed in code, not caller-configurable):
  - `Read`, `Grep`, `Glob`, `WebSearch`, `WebFetch` → `research`
  - `Write`, `Edit`, `NotebookEdit` → `development`
  - `Bash`, `PowerShell` with command's first whitespace-delimited word being `git` or `gh` → `operations`
  - `Bash`, `PowerShell` (any other command, including missing/empty `input`) → `development`
  - tool name starting with `mcp__claude_ai_Gmail__` → `administration`
  - anything else → `unclassified`
- "Starts with `git`/`gh`" means the command's first whitespace-delimited word only — not a substring match anywhere in the command (e.g. `echo "gh done"` must NOT count as operations).
- Output: same list-of-dict shape as `ActivityClassifier.classify` — all 7 `ActivityBucket` values always present, sorted descending by confidence. Confidence here is `count_in_bucket / total_tool_calls` (a true proportion — all 7 sum to 1), not independent votes.
- Empty `tool_calls` (`[]`) returns `unclassified: 1.0`, every other bucket `0.0`.
- No error handling, no retries, no defensive validation beyond the `input` key possibly being missing (default to treating the command as empty in that case) — pure deterministic function, no I/O.
- No DB access, no imports of `psycopg`, no reference to `session_id`/`sessions`/`raw_data`/`turn_classification`.
- Do not build the orchestrator (SSE-delta reconstruction, session/turn scope decisions, table writes, combining with item #3's output) in this task — explicitly deferred per the spec doc.

---

### Task 1: `fingerprint_tool_use` worker + tests

**Files:**
- Create: `llm-traffic-lab/attribution/workers/tool_use_fingerprint.py`
- Create: `llm-traffic-lab/attribution/workers/tests/test_tool_use_fingerprint.py`

**Interfaces:**
- Produces: `fingerprint_tool_use(tool_calls: list[dict]) -> list[dict]` — the only public symbol this task creates. No other task in this plan consumes it (single-task plan).

- [ ] **Step 1: Write the failing test file**

Create `llm-traffic-lab/attribution/workers/tests/test_tool_use_fingerprint.py`:

```python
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
```

- [ ] **Step 2: Run tests to verify they fail**

From `llm-traffic-lab/attribution`, run:

```
.venv\Scripts\python.exe -m pytest workers/tests/test_tool_use_fingerprint.py -v
```

Expected: collection error / `ModuleNotFoundError: No module named 'workers.tool_use_fingerprint'`. All 11 tests fail or error out.

- [ ] **Step 3: Implement `fingerprint_tool_use`**

Create `llm-traffic-lab/attribution/workers/tool_use_fingerprint.py`:

```python
"""Tool-use fingerprint worker (plan item #6, LLM-free activity signal).

Pure function, no I/O, no injected client - see
docs/specs/06-tool-use-fingerprint.md for the full contract and for what
is deliberately deferred to a future orchestrator.
"""

from workers.activity_classifier import ActivityBucket

NAME_TO_BUCKET = {
    "Read": ActivityBucket.RESEARCH,
    "Grep": ActivityBucket.RESEARCH,
    "Glob": ActivityBucket.RESEARCH,
    "WebSearch": ActivityBucket.RESEARCH,
    "WebFetch": ActivityBucket.RESEARCH,
    "Write": ActivityBucket.DEVELOPMENT,
    "Edit": ActivityBucket.DEVELOPMENT,
    "NotebookEdit": ActivityBucket.DEVELOPMENT,
}

SHELL_TOOL_NAMES = ("Bash", "PowerShell")
OPERATIONS_COMMAND_WORDS = ("git", "gh")
GMAIL_TOOL_PREFIX = "mcp__claude_ai_Gmail__"


def fingerprint_tool_use(tool_calls: list[dict]) -> list[dict]:
    counts = {bucket: 0 for bucket in ActivityBucket}
    for tool_call in tool_calls:
        counts[_categorize(tool_call)] += 1

    total = len(tool_calls)
    if total == 0:
        counts[ActivityBucket.UNCLASSIFIED] = 1
        total = 1

    scores = [
        {"bucket": bucket.value, "confidence": count / total}
        for bucket, count in counts.items()
    ]
    scores.sort(key=lambda entry: entry["confidence"], reverse=True)
    return scores


def _categorize(tool_call: dict) -> ActivityBucket:
    name = tool_call.get("name")
    if name in NAME_TO_BUCKET:
        return NAME_TO_BUCKET[name]
    if name in SHELL_TOOL_NAMES:
        command = (tool_call.get("input") or {}).get("command", "")
        return (
            ActivityBucket.OPERATIONS
            if _is_operations_command(command)
            else ActivityBucket.DEVELOPMENT
        )
    if name and name.startswith(GMAIL_TOOL_PREFIX):
        return ActivityBucket.ADMINISTRATION
    return ActivityBucket.UNCLASSIFIED


def _is_operations_command(command: str) -> bool:
    stripped = command.strip()
    if not stripped:
        return False
    first_word = stripped.split(maxsplit=1)[0]
    return first_word in OPERATIONS_COMMAND_WORDS
```

- [ ] **Step 4: Run tests to verify they pass**

From `llm-traffic-lab/attribution`, run:

```
.venv\Scripts\python.exe -m pytest workers/tests/test_tool_use_fingerprint.py -v
```

Expected: all 11 tests `PASS`.

- [ ] **Step 5: Commit**

```bash
git add llm-traffic-lab/attribution/workers/tool_use_fingerprint.py llm-traffic-lab/attribution/workers/tests/test_tool_use_fingerprint.py
git commit -m "feat(attribution): add tool-use fingerprint worker with tests"
```

Note: add these exact paths only — do not use `git add -A` or `git add .`.

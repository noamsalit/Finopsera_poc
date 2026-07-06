# Activity Classification Worker Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Implement `ActivityClassifier`, a small class that scores a conversation's activity against a fixed 7-bucket taxonomy by calling an injected Anthropic client with structured output, returning independent (non-normalized) confidence scores for every bucket, sorted descending.

**Architecture:** One new module, `workers/activity_classifier.py`, containing the `ActivityBucket` enum (with descriptions baked in), the Pydantic models used for structured output, and the `ActivityClassifier` class itself. Unlike `find_ticket_ids` (a pure function), this worker is a class because it holds an injected API client — but it stays just as lean: no DB access, no env-var reading, no knowledge of where `pieces`/`context` came from or where its output gets written. That's all the orchestrator's job (not built yet).

**Tech Stack:** Python 3.12 (existing `.venv` at `llm-traffic-lab/attribution/.venv`, already has `pytest` via `loader/requirements.txt`). New dependency: `pydantic` (for the structured-output schema classes). No `anthropic` SDK import needed in this module — the client is injected as a duck-typed object; only tests need a fake stand-in with a `.messages.parse(...)` method.

## Global Constraints

- **Design source:** `llm-traffic-lab/attribution/docs/specs/03-activity-classification.md` — this plan implements the worker contract from that doc exactly. If anything here conflicts with that doc, the doc wins and the conflict should be flagged, not silently resolved.
- `ActivityBucket` is a fixed `Enum` living inside this module — 7 members: `RESEARCH`, `DEVELOPMENT`, `DEBUGGING`, `PLANNING_DESIGN`, `OPERATIONS`, `ADMINISTRATION`, `UNCLASSIFIED`. Not a constructor/method parameter anywhere.
- `ActivityClassifier.__init__(self, client)` — the Anthropic client is injected by the caller. This class must never construct its own client and must never read any environment variable.
- `classify(self, context: str, pieces: list[tuple[int, str]]) -> list[dict]` is the only public method. `pieces` is `(raw_id, text)` tuples — `raw_id` is opaque to this worker (never inspected, never echoed back in the output); only `text` is used to build the prompt.
- Output is always all 7 buckets, every call — never sparse. Each entry is `{"bucket": <str>, "confidence": <float>}`. Confidences are **independent scores, not a normalized distribution** — they do not need to sum to 1. The list is sorted **descending by confidence**.
- The LLM call uses Anthropic **structured output** (`client.messages.parse(..., output_format=<PydanticModel>)`), not manual JSON parsing of free text.
- Model is hardcoded inside the worker: `"claude-opus-4-8"`. Not a parameter.
- **No retry/fallback logic.** If `client.messages.parse(...)` raises, `classify` must let that exception propagate unchanged — do not catch it anywhere in this module.
- No DB access, no imports of `psycopg`, no reference to `session_id`, `sessions`, `raw_data`, `turn_classification`, or any other DB concept anywhere in `workers/activity_classifier.py`.
- Do not build a caller/orchestrator, a rolling-summary generator, or any table-writing logic in this task — those are explicitly deferred to a later step per `docs/specs/03-activity-classification.md`.

---

### Task 1: `ActivityClassifier` worker + tests

**Files:**
- Create: `llm-traffic-lab/attribution/workers/requirements.txt`
- Create: `llm-traffic-lab/attribution/workers/activity_classifier.py`
- Create: `llm-traffic-lab/attribution/workers/tests/test_activity_classifier.py`

**Interfaces:**
- Produces: `ActivityBucket` (str `Enum`, 7 members listed above), `ClassificationResult` (Pydantic `BaseModel` with fields for each bucket: `research`, `development`, `debugging`, `planning_design`, `operations`, `administration`, `unclassified` all `float`), and `ActivityClassifier.classify(self, context: str, pieces: list[tuple[int, str]]) -> list[dict]`. No other task in this plan consumes these (single-task plan); they're a standalone deliverable, same shape as item #2's `find_ticket_ids`.

- [ ] **Step 1: Add the new dependency and install it**

Create `llm-traffic-lab/attribution/workers/requirements.txt`:

```
pydantic>=2.0
```

From `llm-traffic-lab/attribution`, run:

```
.venv\Scripts\python.exe -m pip install -r workers/requirements.txt
```

Expected: pydantic installs successfully into the existing venv (or reports already satisfied).

- [ ] **Step 2: Write the failing test file**

Create `llm-traffic-lab/attribution/workers/tests/test_activity_classifier.py`:

```python
import pydantic
import pytest

from workers.activity_classifier import (
    ActivityBucket,
    ActivityClassifier,
    ClassificationResult,
)


class _FakeResponse:
    def __init__(self, parsed_output):
        self.parsed_output = parsed_output


class FakeMessages:
    def __init__(self, parsed_output):
        self._parsed_output = parsed_output
        self.last_call_kwargs = None

    def parse(self, **kwargs):
        self.last_call_kwargs = kwargs
        return _FakeResponse(self._parsed_output)


class FakeClient:
    def __init__(self, parsed_output):
        self.messages = FakeMessages(parsed_output)


class RaisingMessages:
    def parse(self, **kwargs):
        raise RuntimeError("API call failed")


class RaisingClient:
    def __init__(self):
        self.messages = RaisingMessages()


def _result_with(overrides: dict) -> ClassificationResult:
    """Build a ClassificationResult covering all 7 buckets, defaulting
    every bucket to 0.1 confidence except the ones in `overrides`."""
    values = {bucket.value: overrides.get(bucket, 0.1) for bucket in ActivityBucket}
    return ClassificationResult(**values)


def test_returns_all_seven_buckets_sorted_descending_by_confidence():
    parsed = _result_with({
        ActivityBucket.DEVELOPMENT: 0.7,
        ActivityBucket.DEBUGGING: 0.6,
        ActivityBucket.RESEARCH: 0.2,
    })
    classifier = ActivityClassifier(FakeClient(parsed))

    result = classifier.classify("", [(1, "fixed the null pointer bug")])

    assert len(result) == 7
    confidences = [entry["confidence"] for entry in result]
    assert confidences == sorted(confidences, reverse=True)
    assert result[0] == {"bucket": "development", "confidence": 0.7}
    assert result[1] == {"bucket": "debugging", "confidence": 0.6}


def test_confidences_are_independent_not_normalized():
    parsed = _result_with({
        ActivityBucket.DEVELOPMENT: 0.8,
        ActivityBucket.DEBUGGING: 0.8,
    })
    classifier = ActivityClassifier(FakeClient(parsed))

    result = classifier.classify("", [(1, "some text")])

    by_bucket = {entry["bucket"]: entry["confidence"] for entry in result}
    assert by_bucket["development"] == 0.8
    assert by_bucket["debugging"] == 0.8


def test_prompt_includes_context_when_provided():
    client = FakeClient(_result_with({}))
    classifier = ActivityClassifier(client)

    classifier.classify(
        "earlier the user set up a Postgres schema",
        [(5, "now writing the loader")],
    )

    prompt = client.messages.last_call_kwargs["messages"][0]["content"]
    assert "earlier the user set up a Postgres schema" in prompt
    assert "now writing the loader" in prompt


def test_prompt_omits_context_section_when_empty():
    client = FakeClient(_result_with({}))
    classifier = ActivityClassifier(client)

    classifier.classify("", [(1, "full conversation text")])

    prompt = client.messages.last_call_kwargs["messages"][0]["content"]
    assert "Context (summary of earlier turns):" not in prompt


def test_uses_opus_model_and_structured_output_format():
    client = FakeClient(_result_with({}))
    classifier = ActivityClassifier(client)

    classifier.classify("", [(1, "text")])

    kwargs = client.messages.last_call_kwargs
    assert kwargs["model"] == "claude-opus-4-8"
    assert kwargs["output_format"] is ClassificationResult


def test_propagates_client_errors_without_retry():
    classifier = ActivityClassifier(RaisingClient())

    with pytest.raises(RuntimeError, match="API call failed"):
        classifier.classify("", [(1, "text")])


def test_classification_result_requires_all_seven_buckets():
    incomplete = {
        bucket.value: 0.1
        for bucket in ActivityBucket
        if bucket != ActivityBucket.UNCLASSIFIED
    }
    with pytest.raises(pydantic.ValidationError):
        ClassificationResult(**incomplete)


def test_raises_clear_error_when_parsed_output_is_none():
    client = FakeClient(None)
    classifier = ActivityClassifier(client)

    with pytest.raises(ValueError, match="parsed output"):
        classifier.classify("", [(1, "text")])
```

- [ ] **Step 3: Run tests to verify they fail**

From `llm-traffic-lab/attribution`, run:

```
.venv\Scripts\python.exe -m pytest workers/tests/test_activity_classifier.py -v
```

Expected: collection error / `ModuleNotFoundError: No module named 'workers.activity_classifier'` (the module doesn't exist yet). All 6 tests fail or error out.

- [ ] **Step 4: Implement `ActivityClassifier`**

Create `llm-traffic-lab/attribution/workers/activity_classifier.py`:

```python
"""LLM-based activity-classification worker (plan item #3).

Scores a conversation's activity against a fixed bucket taxonomy by
calling an injected Anthropic client with structured output. No DB access,
no env-var reading, no session/orchestration concepts — see
docs/specs/03-activity-classification.md for the full contract and for
what is deliberately deferred to a future orchestrator.
"""

from enum import Enum
from typing import Any

from pydantic import BaseModel, Field


class ActivityBucket(str, Enum):
    RESEARCH = "research"
    DEVELOPMENT = "development"
    DEBUGGING = "debugging"
    PLANNING_DESIGN = "planning_design"
    OPERATIONS = "operations"
    ADMINISTRATION = "administration"
    UNCLASSIFIED = "unclassified"


BUCKET_DESCRIPTIONS = {
    ActivityBucket.RESEARCH: (
        "Reading docs/code, web search, exploring an unfamiliar codebase, "
        "or evaluating technologies/tools/platforms (databases, security "
        "products, CLI tools, etc.). Edits (notes, summaries, small "
        "exploratory changes) don't rule this out - judge from context "
        "whether the edit serves exploration vs. building/fixing something."
    ),
    ActivityBucket.DEVELOPMENT: (
        "Writing/editing code, building a feature, implementation work."
    ),
    ActivityBucket.DEBUGGING: (
        "Investigating a failure - stack traces, bisecting, iterating on "
        "a fix for something broken."
    ),
    ActivityBucket.PLANNING_DESIGN: (
        "Brainstorming, writing specs/architecture docs, design discussion "
        "before code exists."
    ),
    ActivityBucket.OPERATIONS: (
        "Git ops (branch/PR/merge), ticketing-system ops, deploy/infra tasks."
    ),
    ActivityBucket.ADMINISTRATION: (
        "Email, calendar, scheduling, non-technical comms."
    ),
    ActivityBucket.UNCLASSIFIED: (
        "Doesn't fit any other bucket, or the model isn't confident enough "
        "to pick one."
    ),
}


class ClassificationResult(BaseModel):
    research: float = Field(ge=0.0, le=1.0)
    development: float = Field(ge=0.0, le=1.0)
    debugging: float = Field(ge=0.0, le=1.0)
    planning_design: float = Field(ge=0.0, le=1.0)
    operations: float = Field(ge=0.0, le=1.0)
    administration: float = Field(ge=0.0, le=1.0)
    unclassified: float = Field(ge=0.0, le=1.0)


class ActivityClassifier:
    """Scores conversation activity against the ActivityBucket taxonomy.

    The Anthropic client is injected by the caller (the orchestrator) -
    this class never reads env vars or constructs its own client.
    """

    def __init__(self, client: Any):
        self.client = client

    def classify(self, context: str, pieces: list[tuple[int, str]]) -> list[dict]:
        prompt = self._build_prompt(context, pieces)
        response = self.client.messages.parse(
            model="claude-opus-4-8",
            max_tokens=4096,
            thinking={"type": "adaptive"},
            messages=[{"role": "user", "content": prompt}],
            output_format=ClassificationResult,
        )
        result = response.parsed_output
        if result is None:
            raise ValueError(
                "classification response had no parsed output (refusal or parse failure)"
            )
        classifications = [
            {"bucket": bucket.value, "confidence": getattr(result, bucket.value)}
            for bucket in ActivityBucket
        ]
        classifications.sort(key=lambda entry: entry["confidence"], reverse=True)
        return classifications

    def _build_prompt(self, context: str, pieces: list[tuple[int, str]]) -> str:
        bucket_lines = "\n".join(
            f"- {bucket.value}: {BUCKET_DESCRIPTIONS[bucket]}"
            for bucket in ActivityBucket
        )
        turns_text = "\n\n".join(text for _, text in pieces)
        context_section = (
            f"Context (summary of earlier turns):\n{context}\n\n" if context else ""
        )
        return (
            "Classify the following conversation activity against these "
            "buckets. Give each bucket an independent confidence score "
            "from 0.0 to 1.0 - scores are independent votes, not a "
            "distribution, so multiple buckets can score high at once and "
            "they do not need to sum to 1.\n\n"
            f"{bucket_lines}\n\n"
            f"{context_section}"
            f"Conversation:\n{turns_text}"
        )
```

- [ ] **Step 5: Run tests to verify they pass**

From `llm-traffic-lab/attribution`, run:

```
.venv\Scripts\python.exe -m pytest workers/tests/test_activity_classifier.py -v
```

Expected: all 6 tests `PASS`.

- [ ] **Step 6: Commit**

```bash
git add llm-traffic-lab/attribution/workers/requirements.txt llm-traffic-lab/attribution/workers/activity_classifier.py llm-traffic-lab/attribution/workers/tests/test_activity_classifier.py
git commit -m "feat(attribution): add LLM-based activity classification worker with tests"
```

Note: add these exact paths only - do not use `git add -A` or `git add .`. There is an unrelated uncommitted change to the root `plan.md` in the working tree that must not be swept into this commit.

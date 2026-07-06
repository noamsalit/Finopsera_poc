# Jira Ticket Correlation Workers Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Implement `JiraFetcher` (fetches a candidate-ticket shortlist from Jira for a user/status filter) and `TicketCorrelator` (scores those candidates against a conversation via an LLM), the two workers for plan item #4.

**Architecture:** Two independent, single-purpose worker classes, each in its own file. `JiraFetcher` has zero LLM code — it only talks to an injected Jira client and normalizes results into plain dicts. `TicketCorrelator` has zero Jira code — it only talks to an injected Anthropic client and takes candidate dicts as plain input, with no idea where they came from. They're built in the same plan because they're two halves of one plan item, but neither imports the other — a plain `list[dict]` is the interface between them.

**Tech Stack:** Python 3.12 (existing `.venv` at `llm-traffic-lab/attribution/.venv`). `TicketCorrelator` needs `pydantic` (`create_model`, `Field`) — already present in `workers/requirements.txt` from item #3, no new dependency to add. `JiraFetcher` needs no new dependency (the Jira client is injected; this worker never imports the `jira` package itself, same as `ActivityClassifier` never imports `anthropic`).

## Global Constraints

- **Design source:** `llm-traffic-lab/attribution/docs/specs/04-jira-notion-correlation.md` — this plan implements both worker contracts from that doc exactly. If anything here conflicts with that doc, the doc wins and the conflict should be flagged, not silently resolved.
- Both workers take their external client injected via `__init__(self, client)`. Neither reads environment variables or constructs its own client.
- `JiraFetcher.fetch_candidates(self, jira_user: str, statuses: list[str]) -> list[dict]` is the only public method. `jira_user` and `statuses` are caller-supplied, not hardcoded. Output candidate shape is exactly `{"ticket_id": str, "title": str, "description": str}` — no other keys.
- Verified Jira SDK interface (via the `jira` PyPI package's own docs, not guessed): `client.search_issues(jql_str)` returns an iterable of issue objects; each has `.key` (the ticket ID, e.g. `"PROJ-123"`), `.fields.summary` (title), `.fields.description` (may be `None` — must default to `""`).
- `TicketCorrelator.correlate(self, pieces: list[tuple[int, str]], candidates: list[dict]) -> list[dict]` is the only public method. `pieces` is `(raw_id, text)` tuples, same convention as items #2/#3 — `raw_id` opaque, only `text` used. `candidates` is exactly what `JiraFetcher.fetch_candidates` returns (a plain `list[dict]`, no import coupling between the two workers).
- If `candidates` is empty, `correlate` returns `[]` immediately without calling the LLM client at all.
- Output is independent (non-normalized) confidence for **every** candidate, sorted descending: `[{"ticket_id": <str>, "confidence": <float>}, ...]`.
- The LLM call uses Anthropic structured output (`client.messages.parse(..., output_format=<PydanticModel>)`). Because the candidate set is variable-length (unlike `ActivityBucket`'s fixed 7 members), the Pydantic model must be built **dynamically per call** via `pydantic.create_model`, with one required `float` field (bounded `Field(ge=0.0, le=1.0)`) per candidate, named by index (`ticket_0`, `ticket_1`, ...) — this keeps "every candidate scored exactly once" a structural guarantee, same lesson as item #3's schema hardening, applied to a variable-length case.
- Model hardcoded inside `TicketCorrelator`: `"claude-opus-4-8"`. Not a parameter.
- No retry/fallback logic in either worker. If a client call raises, the method must let that exception propagate unchanged. `TicketCorrelator` must raise a clear `ValueError` (not let an opaque `AttributeError` occur downstream) if `response.parsed_output` is `None` — same guard as `ActivityClassifier`.
- No DB access, no imports of `psycopg`, no reference to `session_id`, `sessions`, `raw_data`, `turn_classification`, or any other DB concept anywhere in either worker file.
- `JiraFetcher` must not import the `anthropic` package or contain any LLM/prompt code. `TicketCorrelator` must not import the `jira` package or contain any JQL/Jira-specific code.
- Do not build a caller/orchestrator, Jira-identity resolution, or table-writing logic in this task — those are explicitly deferred per `docs/specs/04-jira-notion-correlation.md`.

---

### Task 1: `JiraFetcher` worker + tests

**Files:**
- Create: `llm-traffic-lab/attribution/workers/jira_fetcher.py`
- Create: `llm-traffic-lab/attribution/workers/tests/test_jira_fetcher.py`

**Interfaces:**
- Produces: `JiraFetcher.fetch_candidates(self, jira_user: str, statuses: list[str]) -> list[dict]`, returning `{"ticket_id": str, "title": str, "description": str}` dicts. Task 2 does not import this — it's documented here so both tasks agree on the candidate shape.

- [ ] **Step 1: Write the failing test file**

Create `llm-traffic-lab/attribution/workers/tests/test_jira_fetcher.py`:

```python
from workers.jira_fetcher import JiraFetcher


class _FakeFields:
    def __init__(self, summary, description):
        self.summary = summary
        self.description = description


class _FakeIssue:
    def __init__(self, key, summary, description):
        self.key = key
        self.fields = _FakeFields(summary, description)


class FakeJiraClient:
    def __init__(self, issues):
        self._issues = issues
        self.last_jql = None

    def search_issues(self, jql):
        self.last_jql = jql
        return self._issues


def test_fetch_candidates_maps_issue_fields_to_candidate_dicts():
    issues = [
        _FakeIssue("PROJ-1", "Fix login bug", "Users can't log in"),
        _FakeIssue("PROJ-2", "Add dark mode", "Theme support"),
    ]
    client = FakeJiraClient(issues)
    fetcher = JiraFetcher(client)

    result = fetcher.fetch_candidates("alice", ["In Progress"])

    assert result == [
        {"ticket_id": "PROJ-1", "title": "Fix login bug", "description": "Users can't log in"},
        {"ticket_id": "PROJ-2", "title": "Add dark mode", "description": "Theme support"},
    ]


def test_fetch_candidates_builds_jql_with_assignee_and_statuses():
    client = FakeJiraClient([])
    fetcher = JiraFetcher(client)

    fetcher.fetch_candidates("alice", ["In Progress", "To Do"])

    assert 'assignee = "alice"' in client.last_jql
    assert '"In Progress"' in client.last_jql
    assert '"To Do"' in client.last_jql


def test_fetch_candidates_returns_empty_list_when_no_issues():
    client = FakeJiraClient([])
    fetcher = JiraFetcher(client)

    result = fetcher.fetch_candidates("alice", ["In Progress"])

    assert result == []


def test_fetch_candidates_defaults_missing_description_to_empty_string():
    issues = [_FakeIssue("PROJ-3", "No description ticket", None)]
    client = FakeJiraClient(issues)
    fetcher = JiraFetcher(client)

    result = fetcher.fetch_candidates("alice", ["In Progress"])

    assert result == [
        {"ticket_id": "PROJ-3", "title": "No description ticket", "description": ""}
    ]
```

- [ ] **Step 2: Run tests to verify they fail**

From `llm-traffic-lab/attribution`, run:

```
.venv\Scripts\python.exe -m pytest workers/tests/test_jira_fetcher.py -v
```

Expected: collection error / `ModuleNotFoundError: No module named 'workers.jira_fetcher'`. All 4 tests fail or error out.

- [ ] **Step 3: Implement `JiraFetcher`**

Create `llm-traffic-lab/attribution/workers/jira_fetcher.py`:

```python
"""Jira ticket-shortlist worker (plan item #4, first half).

Fetches candidate tickets from an injected Jira API client. No LLM call,
no DB access, no session/orchestration concepts - see
docs/specs/04-jira-notion-correlation.md for the full contract and for
what is deliberately deferred to a future orchestrator.
"""


class JiraFetcher:
    """Fetches candidate tickets assigned to a user in given statuses.

    The Jira client is injected by the caller (the orchestrator) - this
    class never reads env vars or constructs its own client. `jira_user`
    and `statuses` are caller-supplied - this worker has no opinion on
    where they come from or what Jira workflow statuses exist.
    """

    def __init__(self, client):
        self.client = client

    def fetch_candidates(self, jira_user: str, statuses: list[str]) -> list[dict]:
        jql = self._build_jql(jira_user, statuses)
        issues = self.client.search_issues(jql)
        return [
            {
                "ticket_id": issue.key,
                "title": issue.fields.summary,
                "description": issue.fields.description or "",
            }
            for issue in issues
        ]

    @staticmethod
    def _build_jql(jira_user: str, statuses: list[str]) -> str:
        status_list = ", ".join(f'"{status}"' for status in statuses)
        return f'assignee = "{jira_user}" AND status in ({status_list})'
```

- [ ] **Step 4: Run tests to verify they pass**

From `llm-traffic-lab/attribution`, run:

```
.venv\Scripts\python.exe -m pytest workers/tests/test_jira_fetcher.py -v
```

Expected: all 4 tests `PASS`.

- [ ] **Step 5: Commit**

```bash
git add llm-traffic-lab/attribution/workers/jira_fetcher.py llm-traffic-lab/attribution/workers/tests/test_jira_fetcher.py
git commit -m "feat(attribution): add Jira ticket-shortlist fetch worker with tests"
```

Note: add these exact paths only — do not use `git add -A` or `git add .`.

---

### Task 2: `TicketCorrelator` worker + tests

**Files:**
- Create: `llm-traffic-lab/attribution/workers/ticket_correlator.py`
- Create: `llm-traffic-lab/attribution/workers/tests/test_ticket_correlator.py`

**Interfaces:**
- Consumes: candidate dicts shaped `{"ticket_id": str, "title": str, "description": str}` — the same shape Task 1's `JiraFetcher.fetch_candidates` produces (no code import between tasks; this is a plain-dict interface).
- Produces: `TicketCorrelator.correlate(self, pieces: list[tuple[int, str]], candidates: list[dict]) -> list[dict]`, returning `{"ticket_id": str, "confidence": float}` dicts, one per candidate, sorted descending by confidence. No other task in this plan consumes this.

- [ ] **Step 1: Write the failing test file**

Create `llm-traffic-lab/attribution/workers/tests/test_ticket_correlator.py`:

```python
import pytest

from workers.ticket_correlator import TicketCorrelator


class _FakeResponse:
    def __init__(self, parsed_output):
        self.parsed_output = parsed_output


class FakeMessages:
    def __init__(self, confidences):
        self._confidences = confidences
        self.last_call_kwargs = None

    def parse(self, **kwargs):
        self.last_call_kwargs = kwargs
        model = kwargs["output_format"]
        field_names = list(model.model_fields.keys())
        values = dict(zip(field_names, self._confidences))
        return _FakeResponse(model(**values))


class FakeClient:
    def __init__(self, confidences):
        self.messages = FakeMessages(confidences)


class NoneMessages:
    def parse(self, **kwargs):
        return _FakeResponse(None)


class NoneClient:
    def __init__(self):
        self.messages = NoneMessages()


class RaisingMessages:
    def parse(self, **kwargs):
        raise RuntimeError("API call failed")


class RaisingClient:
    def __init__(self):
        self.messages = RaisingMessages()


CANDIDATES = [
    {"ticket_id": "PROJ-1", "title": "Fix login bug", "description": "Users can't log in"},
    {"ticket_id": "PROJ-2", "title": "Add dark mode", "description": "Theme support"},
]


def test_returns_confidence_for_every_candidate_sorted_descending():
    client = FakeClient([0.3, 0.8])
    correlator = TicketCorrelator(client)

    result = correlator.correlate([(1, "working on the login issue")], CANDIDATES)

    assert result == [
        {"ticket_id": "PROJ-2", "confidence": 0.8},
        {"ticket_id": "PROJ-1", "confidence": 0.3},
    ]


def test_confidences_are_independent_not_normalized():
    client = FakeClient([0.8, 0.8])
    correlator = TicketCorrelator(client)

    result = correlator.correlate([(1, "text")], CANDIDATES)

    confidences = {entry["ticket_id"]: entry["confidence"] for entry in result}
    assert confidences["PROJ-1"] == 0.8
    assert confidences["PROJ-2"] == 0.8


def test_returns_empty_list_for_empty_candidates_without_calling_client():
    client = FakeClient([])
    correlator = TicketCorrelator(client)

    result = correlator.correlate([(1, "text")], [])

    assert result == []
    assert client.messages.last_call_kwargs is None


def test_builds_dynamic_schema_with_one_field_per_candidate():
    client = FakeClient([0.1, 0.2])
    correlator = TicketCorrelator(client)

    correlator.correlate([(1, "text")], CANDIDATES)

    model = client.messages.last_call_kwargs["output_format"]
    assert set(model.model_fields.keys()) == {"ticket_0", "ticket_1"}


def test_uses_opus_model():
    client = FakeClient([0.1, 0.2])
    correlator = TicketCorrelator(client)

    correlator.correlate([(1, "text")], CANDIDATES)

    assert client.messages.last_call_kwargs["model"] == "claude-opus-4-8"


def test_prompt_includes_candidate_titles_and_conversation_text():
    client = FakeClient([0.1, 0.2])
    correlator = TicketCorrelator(client)

    correlator.correlate([(1, "working on the login issue")], CANDIDATES)

    prompt = client.messages.last_call_kwargs["messages"][0]["content"]
    assert "Fix login bug" in prompt
    assert "Add dark mode" in prompt
    assert "working on the login issue" in prompt


def test_propagates_client_errors_without_retry():
    correlator = TicketCorrelator(RaisingClient())

    with pytest.raises(RuntimeError, match="API call failed"):
        correlator.correlate([(1, "text")], CANDIDATES)


def test_raises_clear_error_when_parsed_output_is_none():
    correlator = TicketCorrelator(NoneClient())

    with pytest.raises(ValueError, match="parsed output"):
        correlator.correlate([(1, "text")], CANDIDATES)
```

- [ ] **Step 2: Run tests to verify they fail**

From `llm-traffic-lab/attribution`, run:

```
.venv\Scripts\python.exe -m pytest workers/tests/test_ticket_correlator.py -v
```

Expected: collection error / `ModuleNotFoundError: No module named 'workers.ticket_correlator'`. All 8 tests fail or error out.

- [ ] **Step 3: Implement `TicketCorrelator`**

Create `llm-traffic-lab/attribution/workers/ticket_correlator.py`:

```python
"""LLM-based ticket-correlation worker (plan item #4, second half).

Scores candidate Jira tickets against a conversation by calling an
injected Anthropic client with structured output. No DB access, no
env-var reading, no session/orchestration concepts, no knowledge of
Jira/JQL - see docs/specs/04-jira-notion-correlation.md for the full
contract and for what is deliberately deferred to a future orchestrator.
"""

from pydantic import Field, create_model


class TicketCorrelator:
    """Scores conversation activity against a caller-supplied ticket shortlist.

    The Anthropic client is injected by the caller (the orchestrator) -
    this class never reads env vars or constructs its own client. The
    candidate list is exactly what JiraFetcher.fetch_candidates returns -
    this worker has no knowledge of Jira, JQL, or how the shortlist was
    built.
    """

    def __init__(self, client):
        self.client = client

    def correlate(self, pieces: list[tuple[int, str]], candidates: list[dict]) -> list[dict]:
        if not candidates:
            return []

        field_names = [self._field_name(i) for i in range(len(candidates))]
        result_model = self._build_result_model(field_names)
        prompt = self._build_prompt(pieces, candidates, field_names)

        response = self.client.messages.parse(
            model="claude-opus-4-8",
            max_tokens=4096,
            thinking={"type": "adaptive"},
            messages=[{"role": "user", "content": prompt}],
            output_format=result_model,
        )
        result = response.parsed_output
        if result is None:
            raise ValueError(
                "correlation response had no parsed output (refusal or parse failure)"
            )

        correlations = [
            {"ticket_id": candidate["ticket_id"], "confidence": getattr(result, field_name)}
            for candidate, field_name in zip(candidates, field_names)
        ]
        correlations.sort(key=lambda entry: entry["confidence"], reverse=True)
        return correlations

    @staticmethod
    def _field_name(index: int) -> str:
        return f"ticket_{index}"

    @staticmethod
    def _build_result_model(field_names: list[str]):
        fields = {name: (float, Field(ge=0.0, le=1.0)) for name in field_names}
        return create_model("TicketCorrelationResult", **fields)

    def _build_prompt(self, pieces: list[tuple[int, str]], candidates: list[dict], field_names: list[str]) -> str:
        candidate_lines = "\n".join(
            f'- {field_name} ({candidate["ticket_id"]}): "{candidate["title"]}" - {candidate["description"]}'
            for field_name, candidate in zip(field_names, candidates)
        )
        turns_text = "\n\n".join(text for _, text in pieces)
        return (
            "Score each candidate ticket's likelihood of being what this "
            "conversation relates to. Give each an independent confidence "
            "score from 0.0 to 1.0 - scores are independent votes, not a "
            "distribution, so multiple candidates can score high at once "
            "and they do not need to sum to 1. Respond using the exact "
            "field name shown for each candidate.\n\n"
            f"Candidates:\n{candidate_lines}\n\n"
            f"Conversation:\n{turns_text}"
        )
```

- [ ] **Step 4: Run tests to verify they pass**

From `llm-traffic-lab/attribution`, run:

```
.venv\Scripts\python.exe -m pytest workers/tests/test_ticket_correlator.py -v
```

Expected: all 8 tests `PASS`.

- [ ] **Step 5: Commit**

```bash
git add llm-traffic-lab/attribution/workers/ticket_correlator.py llm-traffic-lab/attribution/workers/tests/test_ticket_correlator.py
git commit -m "feat(attribution): add LLM-based ticket correlation worker with tests"
```

Note: add these exact paths only — do not use `git add -A` or `git add .`.

# Attribution Orchestrator Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Build the Orchestrator (plan.md item #7): fetch each newly-landed
conversation turn, run the four existing attribution workers against it,
and durably record each worker's raw findings — without building the
cross-worker consolidation algorithm, session-level classification, or the
item #5 worker, all of which are explicitly deferred to future work.

**Architecture:** A new `attribution/orchestrator/` package (queue,
per-turn context extraction, findings write-path, worker adapters, worker
pool) is triggered by `ingest-api/store.py` enqueueing a `raw_id` once a
turn's dedup work is actually committed. A fixed pool of 3 long-lived
worker threads drains the queue, calling each worker in turn and writing
results to a new `worker_findings` table plus an explicit, unconsolidated
passthrough into the existing `turn_classification`/`sessions.task_ids`
columns.

**Tech Stack:** Python 3.12, psycopg3, pytest, PostgreSQL (jsonb), the
`jira` PyPI package, the `claude` CLI (subprocess, subscription auth).

## Global Constraints

- **Spec of record:** `llm-traffic-lab/docs/superpowers/specs/2026-07-20-orchestrator-design.md`. Every task below implements a specific section of it; do not deviate from documented signatures, SQL, or file layout without re-reading that section first.
- **No consolidation algorithm.** `worker_findings` is the only durable, structured output this build guarantees. The passthrough writes to `turn_classification`/`sessions.task_ids` are an explicit, naive stopgap (unconsolidated, not deduplicated) — do not add merge/reconciliation logic beyond the jsonb `||`/`jsonb_set` operations specified.
- **No session-level workers, no item #5, no `account_user`→`jira_user` mapping.** The `worker_findings` schema supports `scope='session'` rows and the `ACTIVE_WORKERS` registry supports new adapters, but nothing in this build populates either.
- **`context=""` for `ActivityClassifier`'s turn-level mode** — no rolling-summary mechanism is built.
- **Every DB write from the orchestrator package must be idempotent** under redelivery: turn-scoped `worker_findings` rows use `on conflict ... do nothing`; session-scoped rows (unused this build, but the index exists) use `on conflict ... do update`; `sessions.task_ids` and `turn_classification.classification` are single-statement, server-side jsonb operations — never an application-level read-then-write.
- **No new Anthropic SDK dependency.** `ActivityClassifier`/`TicketCorrelator` are called through `ClaudeCliClient`, which shells out to the `claude` CLI (subscription auth) — do not add `anthropic` to `requirements.txt`.
- **Cross-directory imports are real in this repo.** `attribution/` and `ingest-api/` are sibling directories with no shared packaging config; `attribution/workers/` and `attribution/orchestrator/` are only simultaneously importable when both `attribution/` and `ingest-api/` are on `sys.path`. Task 2 and Task 9 each add one explicit, minimal `sys.path` shim for this — do not skip them, and do not introduce a build system (`pyproject.toml`/`setup.py`) to solve it instead, which would be a much larger, unrequested change.

---

## Task 1: `worker_findings` schema migration

**Files:**
- Create: `llm-traffic-lab/attribution/sql/005_worker_findings.sql`

**Interfaces:**
- Produces: `worker_findings` table (`id, raw_id, session_id, scope, worker_name, target, result, created_at, updated_at`) with two partial unique indexes (`(raw_id, worker_name) where scope='turn'`, `(session_id, worker_name) where scope='session'`) and a lookup index `(session_id, worker_name)`. Also produces a `unique(raw_id)` index on the existing `turn_classification` table.

- [ ] **Step 1: Write the migration file**

```sql
-- llm-traffic-lab/attribution/sql/005_worker_findings.sql
-- Attribution Orchestrator (plan.md item #7) -- see
-- docs/superpowers/specs/2026-07-20-orchestrator-design.md

create table if not exists worker_findings (
  id          bigserial primary key,
  raw_id      bigint references raw_data(id),      -- null for session-scoped rows
  session_id  text references sessions(session_id) not null,
  scope       text not null check (scope in ('turn', 'session')),
  worker_name text not null,
  target      text not null,        -- 'task_ids' | 'classification'
  result      jsonb not null,       -- worker's raw output, unmodified
  created_at  timestamptz default now(),
  updated_at  timestamptz default now()   -- bumped only when a session-scoped row is replaced
);

-- turn-scoped: exactly one row per (raw_id, worker_name); never replaced
create unique index if not exists worker_findings_turn_uidx
  on worker_findings (raw_id, worker_name) where scope = 'turn';

-- session-scoped: exactly one CURRENT row per (session_id, worker_name); replaced on rerun
create unique index if not exists worker_findings_session_uidx
  on worker_findings (session_id, worker_name) where scope = 'session';

create index if not exists worker_findings_session_worker_idx
  on worker_findings (session_id, worker_name);

-- turn_classification is now written per-turn by the orchestrator with no
-- other duplicate guard. Dedupe first (keep the earliest id per raw_id) --
-- this is a no-op today (the table has never been written to), but must
-- run before the unique index in case that changes before this migration
-- is applied.
delete from turn_classification a
using turn_classification b
where a.raw_id = b.raw_id and a.id > b.id;

create unique index if not exists turn_classification_raw_id_uidx on turn_classification (raw_id);

-- sessions.task_ids is documented in 001_schema.sql as "LIST of task ids"
-- (a jsonb array). The orchestrator's passthrough write (Task 6) assumes
-- an OBJECT keyed by worker name instead, and jsonb_set with a text path
-- key raises on a jsonb array. This is safe only because task_ids is null
-- everywhere today -- if any session already has a populated array-shaped
-- task_ids before this ships, clear it first:
-- update sessions set task_ids = null where jsonb_typeof(task_ids) = 'array';
```

- [ ] **Step 2: Apply it and verify**

Run (adjust host/port/creds to match your local `attribution/docker-compose.yml` setup):
```bash
docker compose -f attribution/docker-compose.yml exec -T postgres \
  psql -U finops_admin -d finops -f - < attribution/sql/005_worker_findings.sql
```
Expected: no errors. Then verify:
```bash
docker compose -f attribution/docker-compose.yml exec -T postgres \
  psql -U finops_admin -d finops -c "\d worker_findings" -c "\d turn_classification"
```
Expected: `worker_findings` shows all 9 columns and both partial unique
indexes plus the lookup index; `turn_classification` shows the new
`turn_classification_raw_id_uidx`.

- [ ] **Step 3: Commit**

```bash
git add attribution/sql/005_worker_findings.sql
git commit -m "feat(orchestrator): add worker_findings table and turn_classification uniqueness"
```

---

## Task 2: Orchestrator package scaffolding + queue leaf module

**Files:**
- Create: `llm-traffic-lab/attribution/orchestrator/__init__.py`
- Create: `llm-traffic-lab/attribution/orchestrator/queue_state.py`
- Create: `llm-traffic-lab/attribution/orchestrator/tests/__init__.py`
- Create: `llm-traffic-lab/attribution/orchestrator/tests/conftest.py`
- Test: `llm-traffic-lab/attribution/orchestrator/tests/test_queue_state.py`

**Interfaces:**
- Produces: `orchestrator.queue_state.ORCHESTRATOR_QUEUE` (a `queue.Queue(maxsize=50)`), `orchestrator.queue_state.ORCHESTRATOR_POOL_SIZE` (`int`, `3`). This module has zero dependencies on `store` or anything else in `orchestrator` — every later task that needs the queue imports only this file.
- Produces: `attribution/orchestrator/tests/conftest.py`'s `sys.path` fix, which every later orchestrator test file needing `import store` (Task 6 onward) relies on.

- [ ] **Step 1: Create the package**

```python
# llm-traffic-lab/attribution/orchestrator/__init__.py
```
(empty — just marks `orchestrator` as a package, matching the existing `attribution/workers/__init__.py` convention)

- [ ] **Step 2: Write the leaf queue module**

```python
# llm-traffic-lab/attribution/orchestrator/queue_state.py
"""Leaf module: the orchestration work queue and pool size. No
dependency on `store` or the rest of `orchestrator` -- this is what lets
store.py enqueue work without a circular import against the orchestrator
package that (via pool.py) imports store. See
docs/superpowers/specs/2026-07-20-orchestrator-design.md's "Module
boundary" note."""
import queue

ORCHESTRATOR_QUEUE: "queue.Queue[int]" = queue.Queue(maxsize=50)
ORCHESTRATOR_POOL_SIZE = 3
```

- [ ] **Step 3: Write the cross-directory test fixture**

`attribution/` and `ingest-api/` are sibling directories with no shared
packaging config. Later orchestrator tests (Task 6 onward) need `import
store` (from `ingest-api/`) to work when pytest is run with `attribution/`
as the rootdir (the same way `attribution/workers/tests/` already run
today) — this conftest makes that resolve:

```python
# llm-traffic-lab/attribution/orchestrator/tests/__init__.py
```
(empty, matches `attribution/workers/tests/__init__.py`'s convention)

```python
# llm-traffic-lab/attribution/orchestrator/tests/conftest.py
import pathlib
import sys

_INGEST_API_DIR = pathlib.Path(__file__).resolve().parents[3] / "ingest-api"
if str(_INGEST_API_DIR) not in sys.path:
    sys.path.insert(0, str(_INGEST_API_DIR))
```

- [ ] **Step 4: Write the failing test**

```python
# llm-traffic-lab/attribution/orchestrator/tests/test_queue_state.py
import queue

from orchestrator import queue_state


def test_queue_is_bounded_at_fifty():
    assert queue_state.ORCHESTRATOR_QUEUE.maxsize == 50


def test_pool_size_is_three():
    assert queue_state.ORCHESTRATOR_POOL_SIZE == 3


def test_queue_raises_full_when_at_capacity():
    q = queue.Queue(maxsize=1)
    q.put_nowait(1)
    try:
        q.put_nowait(2)
        assert False, "expected queue.Full"
    except queue.Full:
        pass
```

- [ ] **Step 5: Run the tests to verify they pass**

`queue_state.py` is a two-constant leaf module — there's no behavior for a
red-then-green cycle to drive, so this task skips the usual "verify it
fails first" step (the documented right-sizing exception for trivial
scaffolding; see writing-plans's Task Right-Sizing note). The test in
Step 4 exists to pin the two values `ORCHESTRATOR_QUEUE`/`ORCHESTRATOR_POOL_SIZE`
so a later accidental change is caught.

Run: `pytest orchestrator/tests/test_queue_state.py -v`
Expected: 3 passed

- [ ] **Step 6: Commit**

```bash
git add attribution/orchestrator/__init__.py attribution/orchestrator/queue_state.py \
        attribution/orchestrator/tests/__init__.py attribution/orchestrator/tests/conftest.py \
        attribution/orchestrator/tests/test_queue_state.py
git commit -m "feat(orchestrator): scaffold package and add the leaf queue module"
```

---

## Task 3: `ClaudeCliClient` shim

**Files:**
- Create: `llm-traffic-lab/attribution/orchestrator/claude_cli_client.py`
- Test: `llm-traffic-lab/attribution/orchestrator/tests/test_claude_cli_client.py`

**Interfaces:**
- Consumes: nothing from earlier tasks.
- Produces: `orchestrator.claude_cli_client.ClaudeCliClient` — a class with `.messages` (property returning `self`) and `.parse(model, max_tokens, thinking, messages, output_format) -> SimpleNamespace(parsed_output=...)`, matching exactly the interface `ActivityClassifier`/`TicketCorrelator` already call (`self.client.messages.parse(...)`, `response.parsed_output`). Also produces `_cli_subprocess_env()` and `_extract_and_validate(stdout, output_format)`, both used only internally but tested directly.

- [ ] **Step 1: Write the failing tests**

```python
# llm-traffic-lab/attribution/orchestrator/tests/test_claude_cli_client.py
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


def test_messages_property_returns_self():
    client = ClaudeCliClient()
    assert client.messages is client
```

- [ ] **Step 2: Run the tests to verify they fail**

Run (from `llm-traffic-lab/attribution/`): `pytest orchestrator/tests/test_claude_cli_client.py -v`
Expected: FAIL with `ModuleNotFoundError: No module named 'orchestrator.claude_cli_client'`

- [ ] **Step 3: Write the implementation**

```python
# llm-traffic-lab/attribution/orchestrator/claude_cli_client.py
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
        completed = subprocess.run(
            ["claude", "-p", full_prompt, "--output-format", "json", "--model", model],
            env=_cli_subprocess_env(),
            capture_output=True, text=True, timeout=120,
        )
        parsed_output = _extract_and_validate(completed.stdout, output_format)
        return SimpleNamespace(parsed_output=parsed_output)
```

- [ ] **Step 4: Run the tests to verify they pass**

Run: `pytest orchestrator/tests/test_claude_cli_client.py -v`
Expected: 9 passed

- [ ] **Step 5: Commit**

```bash
git add attribution/orchestrator/claude_cli_client.py attribution/orchestrator/tests/test_claude_cli_client.py
git commit -m "feat(orchestrator): add ClaudeCliClient shim over the claude CLI"
```

---

## Task 4: Jira client construction + candidate TTL cache

**Files:**
- Create: `llm-traffic-lab/attribution/orchestrator/requirements.txt`
- Create: `llm-traffic-lab/attribution/orchestrator/jira_client.py`
- Test: `llm-traffic-lab/attribution/orchestrator/tests/test_jira_client.py`

**Interfaces:**
- Consumes: `workers.jira_fetcher.JiraFetcher` (existing, unchanged).
- Produces: `orchestrator.jira_client.get_jira_fetcher() -> JiraFetcher` (lazy singleton — constructing the real Jira SDK client requires env vars and makes a network call, so this must not run at import time) and `orchestrator.jira_client.get_jira_candidates(jira_user, statuses) -> list[dict]` (1-hour TTL cache wrapping `get_jira_fetcher().fetch_candidates(...)`).

- [ ] **Step 0: Add the `jira` dependency to the venv this task's tests run in**

`attribution/.venv` (shared by `workers/`, `loader/`, and now
`orchestrator/`, per this repo's existing per-package-`requirements.txt`
convention) does not have the `jira` PyPI package installed. `jira_client.py`
does `from jira import JIRA` at module scope, and `registry.py` (Task 7)
imports `jira_client`, so both task's test files would die at collection
with `ModuleNotFoundError` before any test runs — `patch("orchestrator.jira_client.JIRA")`
cannot help, since the import has already failed by the time a test body
runs. `ingest-api/requirements.txt` (the container's dependency list, added
in Task 10) is a separate venv and does not fix this.

```python
# llm-traffic-lab/attribution/orchestrator/requirements.txt
jira>=3.5
```

Run (from `llm-traffic-lab/attribution/`, Git Bash — forward slashes work
directly against the Windows venv):
```bash
.venv/Scripts/python.exe -m pip install -r orchestrator/requirements.txt
```
Expected: `jira` and its dependencies install successfully.

- [ ] **Step 1: Write the failing tests**

```python
# llm-traffic-lab/attribution/orchestrator/tests/test_jira_client.py
from unittest.mock import patch

from orchestrator import jira_client


def test_get_jira_fetcher_is_lazy_and_cached(monkeypatch):
    monkeypatch.setenv("JIRA_URL", "https://example.atlassian.net")
    monkeypatch.setenv("JIRA_USER", "bot@example.com")
    monkeypatch.setenv("JIRA_API_TOKEN", "token")
    jira_client._jira_fetcher = None
    with patch("orchestrator.jira_client.JIRA") as fake_jira_cls:
        fake_jira_cls.return_value = "fake-jira-instance"
        first = jira_client.get_jira_fetcher()
        second = jira_client.get_jira_fetcher()
    assert first is second
    fake_jira_cls.assert_called_once()


def test_get_jira_candidates_hits_fetcher_once_within_ttl(monkeypatch):
    calls = []

    class FakeFetcher:
        def fetch_candidates(self, jira_user, statuses):
            calls.append((jira_user, statuses))
            return [{"ticket_id": "PROJ-1", "title": "t", "description": "d"}]

    monkeypatch.setattr(jira_client, "get_jira_fetcher", lambda: FakeFetcher())
    jira_client._jira_cache.clear()
    now = [1000.0]
    monkeypatch.setattr(jira_client.time, "time", lambda: now[0])

    first = jira_client.get_jira_candidates("bot@example.com", ["In Progress"])
    now[0] += 60  # 1 minute later, well within the 1-hour TTL
    second = jira_client.get_jira_candidates("bot@example.com", ["In Progress"])

    assert first == second
    assert len(calls) == 1


def test_get_jira_candidates_refetches_after_ttl_expires(monkeypatch):
    calls = []

    class FakeFetcher:
        def fetch_candidates(self, jira_user, statuses):
            calls.append((jira_user, statuses))
            return [{"ticket_id": f"PROJ-{len(calls)}", "title": "t", "description": "d"}]

    monkeypatch.setattr(jira_client, "get_jira_fetcher", lambda: FakeFetcher())
    jira_client._jira_cache.clear()
    now = [1000.0]
    monkeypatch.setattr(jira_client.time, "time", lambda: now[0])

    jira_client.get_jira_candidates("bot@example.com", ["In Progress"])
    now[0] += 3601  # just past the 1-hour TTL
    jira_client.get_jira_candidates("bot@example.com", ["In Progress"])

    assert len(calls) == 2
```

- [ ] **Step 2: Run the tests to verify they fail**

Run (from `llm-traffic-lab/attribution/`): `pytest orchestrator/tests/test_jira_client.py -v`
Expected: FAIL with `ModuleNotFoundError: No module named 'orchestrator.jira_client'`

- [ ] **Step 3: Write the implementation**

```python
# llm-traffic-lab/attribution/orchestrator/jira_client.py
"""Jira SDK client construction (lazy -- requires env vars and makes a
network call, so it must not run at import time) plus a 1-hour TTL cache
over JiraFetcher.fetch_candidates. See
docs/superpowers/specs/2026-07-20-orchestrator-design.md ("Jira Client &
Candidate Cache")."""
import os
import threading
import time

from jira import JIRA

from workers.jira_fetcher import JiraFetcher

_jira_fetcher_lock = threading.Lock()
_jira_fetcher = None


def get_jira_fetcher() -> JiraFetcher:
    global _jira_fetcher
    with _jira_fetcher_lock:
        if _jira_fetcher is None:
            client = JIRA(
                server=os.environ["JIRA_URL"],
                basic_auth=(os.environ["JIRA_USER"], os.environ["JIRA_API_TOKEN"]),
            )
            _jira_fetcher = JiraFetcher(client)
        return _jira_fetcher


_jira_cache: dict = {}
_jira_cache_lock = threading.Lock()
_TTL_SECONDS = 3600


def get_jira_candidates(jira_user, statuses) -> list:
    now = time.time()
    with _jira_cache_lock:
        cached = _jira_cache.get(jira_user)
        if cached and now - cached[1] < _TTL_SECONDS:
            return cached[0]
    candidates = get_jira_fetcher().fetch_candidates(jira_user, statuses)
    with _jira_cache_lock:
        _jira_cache[jira_user] = (candidates, now)
    return candidates
```

- [ ] **Step 4: Run the tests to verify they pass**

Run: `pytest orchestrator/tests/test_jira_client.py -v`
Expected: 3 passed

- [ ] **Step 5: Commit**

```bash
git add attribution/orchestrator/requirements.txt attribution/orchestrator/jira_client.py attribution/orchestrator/tests/test_jira_client.py
git commit -m "feat(orchestrator): add lazy Jira client and candidate TTL cache"
```

---

## Task 5: Per-turn context extraction

**Files:**
- Create: `llm-traffic-lab/attribution/orchestrator/context.py`
- Test: `llm-traffic-lab/attribution/orchestrator/tests/test_context.py`

**Interfaces:**
- Consumes: nothing from earlier orchestrator tasks; reads the `session_messages` table directly via a psycopg cursor.
- Produces: `orchestrator.context.fetch_turn_context(cur, raw_id: int) -> tuple[str, list[tuple[int, str]], list[dict]]` — returns `(session_id, pieces, tool_calls)`. `pieces` is `[(raw_id, concatenated_text)]` (empty list if no session_messages rows for this raw_id — the inline-fallback case). `tool_calls` is `[{"name": ..., "input": ...}]` extracted from any `tool_use` content blocks in the same rows.

- [ ] **Step 1: Write the failing tests**

```python
# llm-traffic-lab/attribution/orchestrator/tests/test_context.py
import psycopg
import pytest
from psycopg.types.json import Jsonb

from orchestrator.context import fetch_turn_context

TEST_DSN = "host=localhost port=5432 dbname=finops user=finops_admin password=finops_admin_dev connect_timeout=3"
SESSION = "TEST-SESSION-ORCHESTRATOR-CONTEXT"


def _cleanup(conn):
    with conn.cursor() as cur:
        cur.execute("delete from session_messages where session_id=%s", (SESSION,))
        cur.execute("delete from raw_data where session_id=%s", (SESSION,))
        cur.execute("delete from sessions where session_id=%s", (SESSION,))
    conn.commit()


@pytest.fixture()
def conn():
    try:
        c = psycopg.connect(TEST_DSN)
    except Exception:
        pytest.skip("Postgres not reachable as finops_admin on localhost:5432")
    _cleanup(c)
    yield c
    _cleanup(c)
    c.close()


def _seed_session_and_raw(cur, raw_id):
    cur.execute(
        "insert into sessions (session_id, account_user) values (%s, %s) on conflict do nothing",
        (SESSION, "test-user"),
    )
    cur.execute(
        """insert into raw_data (id, session_id, path, dedupe_key, captured_at)
           overriding system value
           values (%s, %s, '/v1/messages', %s, now())
           on conflict (id) do nothing""",
        (raw_id, SESSION, f"dedupe-{raw_id}"),
    )


def test_returns_empty_pieces_and_tool_calls_for_inline_fallback_turn(conn):
    with conn.cursor() as cur:
        _seed_session_and_raw(cur, 90001)
    conn.commit()

    session_id, pieces, tool_calls = fetch_turn_context(conn.cursor(), 90001)

    assert session_id == SESSION
    assert pieces == []
    assert tool_calls == []


def test_concatenates_text_pieces_for_the_turn(conn):
    with conn.cursor() as cur:
        _seed_session_and_raw(cur, 90002)
        cur.execute(
            """insert into session_messages (session_id, position, role, content, content_hash, first_seen_raw_id)
               values (%s, 0, 'user', %s, 'h0', 90002), (%s, 1, 'assistant', %s, 'h1', 90002)""",
            (
                SESSION,
                Jsonb({"role": "user", "content": [{"type": "text", "text": "What does foo.py do?"}]}),
                SESSION,
                Jsonb({"role": "assistant", "content": [{"type": "text", "text": "It parses logs."}]}),
            ),
        )
    conn.commit()

    session_id, pieces, tool_calls = fetch_turn_context(conn.cursor(), 90002)

    assert session_id == SESSION
    assert pieces == [(90002, "What does foo.py do?\n\nIt parses logs.")]
    assert tool_calls == []


def test_extracts_tool_use_blocks_as_tool_calls(conn):
    with conn.cursor() as cur:
        _seed_session_and_raw(cur, 90003)
        cur.execute(
            """insert into session_messages (session_id, position, role, content, content_hash, first_seen_raw_id)
               values (%s, 0, 'assistant', %s, 'h0', 90003)""",
            (
                SESSION,
                Jsonb({"role": "assistant", "content": [
                    {"type": "tool_use", "id": "toolu_1", "name": "Read", "input": {"path": "foo.py"}},
                ]}),
            ),
        )
    conn.commit()

    session_id, pieces, tool_calls = fetch_turn_context(conn.cursor(), 90003)

    assert tool_calls == [{"name": "Read", "input": {"path": "foo.py"}}]
    assert pieces == []


def test_only_returns_rows_first_seen_by_this_raw_id(conn):
    with conn.cursor() as cur:
        _seed_session_and_raw(cur, 90004)
        _seed_session_and_raw(cur, 90005)
        cur.execute(
            """insert into session_messages (session_id, position, role, content, content_hash, first_seen_raw_id)
               values (%s, 0, 'user', %s, 'h0', 90004), (%s, 1, 'user', %s, 'h1', 90005)""",
            (
                SESSION,
                Jsonb({"role": "user", "content": [{"type": "text", "text": "turn one"}]}),
                SESSION,
                Jsonb({"role": "user", "content": [{"type": "text", "text": "turn two"}]}),
            ),
        )
    conn.commit()

    _, pieces, _ = fetch_turn_context(conn.cursor(), 90005)

    assert pieces == [(90005, "turn two")]
```

- [ ] **Step 2: Run the tests to verify they fail**

Run (from `llm-traffic-lab/attribution/`): `pytest orchestrator/tests/test_context.py -v`
Expected: FAIL with `ModuleNotFoundError: No module named 'orchestrator.context'`

- [ ] **Step 3: Write the implementation**

```python
# llm-traffic-lab/attribution/orchestrator/context.py
"""Turns a newly-landed raw_id into what each worker's pieces/tool_calls
contract needs, using session_messages.first_seen_raw_id to isolate
exactly this turn's new content -- no session-history replay. See
docs/superpowers/specs/2026-07-20-orchestrator-design.md
("Piece/Tool-Call Extraction")."""


def _extract_text(content_blocks: list) -> str:
    return "\n".join(
        block["text"] for block in content_blocks
        if isinstance(block, dict) and block.get("type") == "text"
    )


def fetch_turn_context(cur, raw_id: int):
    cur.execute(
        """select sm.session_id, sm.role, sm.content
           from session_messages sm
           where sm.first_seen_raw_id = %s
           order by sm.position""",
        (raw_id,),
    )
    rows = cur.fetchall()

    cur.execute("select session_id from raw_data where id = %s", (raw_id,))
    raw_row = cur.fetchone()
    session_id = raw_row[0] if raw_row else (rows[0][0] if rows else None)

    text_parts = []
    tool_calls = []
    for _, _role, content in rows:
        blocks = content.get("content") if isinstance(content, dict) else None
        if not isinstance(blocks, list):
            continue
        text = _extract_text(blocks)
        if text:
            text_parts.append(text)
        for block in blocks:
            if isinstance(block, dict) and block.get("type") == "tool_use":
                tool_calls.append({"name": block.get("name"), "input": block.get("input")})

    pieces = [(raw_id, "\n\n".join(text_parts))] if text_parts else []
    return session_id, pieces, tool_calls
```

- [ ] **Step 4: Run the tests to verify they pass**

Run: `pytest orchestrator/tests/test_context.py -v`
Expected: 4 passed (skipped if Postgres isn't reachable locally — start it first: `docker compose -f attribution/docker-compose.yml up -d`, apply migrations through `005_worker_findings.sql`)

- [ ] **Step 5: Commit**

```bash
git add attribution/orchestrator/context.py attribution/orchestrator/tests/test_context.py
git commit -m "feat(orchestrator): extract per-turn pieces and tool_calls from session_messages"
```

---

## Task 6: `worker_findings` write path + passthrough writes

**Files:**
- Create: `llm-traffic-lab/attribution/orchestrator/findings.py`
- Test: `llm-traffic-lab/attribution/orchestrator/tests/test_findings.py`

**Interfaces:**
- Consumes: nothing from earlier orchestrator tasks (plain psycopg cursor operations).
- Produces:
  - `orchestrator.findings.write_turn_finding(cur, raw_id, session_id, worker_name, target, result) -> bool` — returns `True` if this call actually inserted a new row, `False` if `(raw_id, worker_name)` already had a turn-scoped finding (the `on conflict ... do nothing` fired). `process_turn` (Task 8) uses this to skip the passthrough writes on a repeat call for the same turn/worker, so `process_turn` is idempotent on its own — not solely dependent on `store.py`'s enqueue-after-commit fix (Task 9) never re-delivering.
  - `orchestrator.findings.write_passthrough_classification(cur, raw_id, session_id, worker_name, result) -> None`
  - `orchestrator.findings.write_passthrough_task_ids(cur, session_id, worker_name, new_entries) -> None`

- [ ] **Step 1: Write the failing tests**

```python
# llm-traffic-lab/attribution/orchestrator/tests/test_findings.py
import threading

import psycopg
import pytest

from orchestrator.findings import (
    write_turn_finding,
    write_passthrough_classification,
    write_passthrough_task_ids,
)

TEST_DSN = "host=localhost port=5432 dbname=finops user=finops_admin password=finops_admin_dev connect_timeout=3"
SESSION = "TEST-SESSION-ORCHESTRATOR-FINDINGS"


def _cleanup(conn):
    with conn.cursor() as cur:
        cur.execute("delete from worker_findings where session_id=%s", (SESSION,))
        cur.execute("delete from turn_classification where session_id=%s", (SESSION,))
        cur.execute("delete from raw_data where session_id=%s", (SESSION,))
        cur.execute("delete from sessions where session_id=%s", (SESSION,))
    conn.commit()


@pytest.fixture()
def conn():
    try:
        c = psycopg.connect(TEST_DSN)
    except Exception:
        pytest.skip("Postgres not reachable as finops_admin on localhost:5432")
    _cleanup(c)
    yield c
    _cleanup(c)
    c.close()


def _seed(cur, raw_id):
    cur.execute(
        "insert into sessions (session_id, account_user) values (%s, %s) on conflict do nothing",
        (SESSION, "test-user"),
    )
    cur.execute(
        """insert into raw_data (id, session_id, path, dedupe_key, captured_at)
           overriding system value
           values (%s, %s, '/v1/messages', %s, now())
           on conflict (id) do nothing""",
        (raw_id, SESSION, f"dedupe-{raw_id}"),
    )


def test_write_turn_finding_inserts_a_row_and_reports_true(conn):
    with conn.cursor() as cur:
        _seed(cur, 91001)
        inserted = write_turn_finding(cur, 91001, SESSION, "ticket_id_regex", "task_ids", [{"ticket_id": "X-1"}])
    conn.commit()

    assert inserted is True
    with conn.cursor() as cur:
        cur.execute("select scope, worker_name, target, result from worker_findings where raw_id=%s", (91001,))
        row = cur.fetchone()
    assert row == ("turn", "ticket_id_regex", "task_ids", [{"ticket_id": "X-1"}])


def test_write_turn_finding_is_idempotent_on_conflict_and_reports_false(conn):
    with conn.cursor() as cur:
        _seed(cur, 91002)
        first = write_turn_finding(cur, 91002, SESSION, "ticket_id_regex", "task_ids", [{"ticket_id": "X-1"}])
        second = write_turn_finding(cur, 91002, SESSION, "ticket_id_regex", "task_ids", [{"ticket_id": "X-1"}])
    conn.commit()

    assert first is True
    assert second is False
    with conn.cursor() as cur:
        cur.execute(
            "select count(*) from worker_findings where raw_id=%s and worker_name=%s",
            (91002, "ticket_id_regex"),
        )
        count = cur.fetchone()[0]
    assert count == 1


def test_passthrough_classification_merges_two_workers_regardless_of_order(conn):
    with conn.cursor() as cur:
        _seed(cur, 91003)
        write_passthrough_classification(cur, 91003, SESSION, "tool_use_fingerprint", [{"bucket": "research", "confidence": 1.0}])
        write_passthrough_classification(cur, 91003, SESSION, "activity_classifier_llm", [{"bucket": "development", "confidence": 0.8}])
    conn.commit()

    with conn.cursor() as cur:
        cur.execute("select classification from turn_classification where raw_id=%s", (91003,))
        classification = cur.fetchone()[0]
    assert classification == {
        "tool_use_fingerprint": [{"bucket": "research", "confidence": 1.0}],
        "activity_classifier_llm": [{"bucket": "development", "confidence": 0.8}],
    }


def test_passthrough_task_ids_appends_under_worker_key(conn):
    with conn.cursor() as cur:
        _seed(cur, 91004)
        write_passthrough_task_ids(cur, SESSION, "ticket_id_regex", [{"ticket_id": "PROJ-1"}])
        write_passthrough_task_ids(cur, SESSION, "ticket_id_regex", [{"ticket_id": "PROJ-2"}])
    conn.commit()

    with conn.cursor() as cur:
        cur.execute("select task_ids from sessions where session_id=%s", (SESSION,))
        task_ids = cur.fetchone()[0]
    assert task_ids == {"ticket_id_regex": [{"ticket_id": "PROJ-1"}, {"ticket_id": "PROJ-2"}]}


def test_passthrough_task_ids_survives_concurrent_writes_same_session(conn):
    with conn.cursor() as cur:
        _seed(cur, 91005)
    conn.commit()

    def _write(entry):
        c = psycopg.connect(TEST_DSN)
        with c.cursor() as cur:
            write_passthrough_task_ids(cur, SESSION, "ticket_id_regex", [entry])
        c.commit()
        c.close()

    threads = [threading.Thread(target=_write, args=({"ticket_id": f"PROJ-{i}"},)) for i in range(5)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    with conn.cursor() as cur:
        cur.execute("select task_ids from sessions where session_id=%s", (SESSION,))
        task_ids = cur.fetchone()[0]
    assert len(task_ids["ticket_id_regex"]) == 5
```

- [ ] **Step 2: Run the tests to verify they fail**

Run (from `llm-traffic-lab/attribution/`): `pytest orchestrator/tests/test_findings.py -v`
Expected: FAIL with `ModuleNotFoundError: No module named 'orchestrator.findings'`

- [ ] **Step 3: Write the implementation**

```python
# llm-traffic-lab/attribution/orchestrator/findings.py
"""Write path for worker output: the durable, per-worker worker_findings
table, plus the naive unconsolidated passthrough into
turn_classification.classification and sessions.task_ids. See
docs/superpowers/specs/2026-07-20-orchestrator-design.md ("Schema:
worker_findings", "Naive Passthrough Write")."""
from psycopg.types.json import Jsonb


def write_turn_finding(cur, raw_id, session_id, worker_name, target, result) -> bool:
    cur.execute(
        """insert into worker_findings (raw_id, session_id, scope, worker_name, target, result)
           values (%s, %s, 'turn', %s, %s, %s)
           on conflict (raw_id, worker_name) where scope = 'turn' do nothing
           returning id""",
        (raw_id, session_id, worker_name, target, Jsonb(result)),
    )
    return cur.fetchone() is not None


def write_passthrough_classification(cur, raw_id, session_id, worker_name, result) -> None:
    # jsonb_build_object is declared variadic "any" -- psycopg3's extended
    # query protocol can't infer a bare %s placeholder's type for it
    # (raises IndeterminateDatatype), confirmed against the real DB.
    # Casting the key param to ::text resolves it; the value param already
    # has an explicit ::jsonb cast.
    cur.execute(
        """insert into turn_classification (raw_id, session_id, classification)
           values (%s, %s, jsonb_build_object(%s::text, %s::jsonb))
           on conflict (raw_id) do update
           set classification = coalesce(turn_classification.classification, '{}'::jsonb) || excluded.classification""",
        (raw_id, session_id, worker_name, Jsonb(result)),
    )


def write_passthrough_task_ids(cur, session_id, worker_name, new_entries) -> None:
    cur.execute(
        """update sessions
           set task_ids = jsonb_set(
             coalesce(task_ids, '{}'::jsonb),
             array[%s],
             coalesce(task_ids -> %s, '[]'::jsonb) || %s::jsonb,
             true
           )
           where session_id = %s""",
        (worker_name, worker_name, Jsonb(new_entries), session_id),
    )
```

- [ ] **Step 4: Run the tests to verify they pass**

Run: `pytest orchestrator/tests/test_findings.py -v`
Expected: 5 passed

- [ ] **Step 5: Commit**

```bash
git add attribution/orchestrator/findings.py attribution/orchestrator/tests/test_findings.py
git commit -m "feat(orchestrator): add worker_findings and passthrough write path"
```

---

## Task 7: Worker adapters + `ACTIVE_WORKERS` registry

**Files:**
- Create: `llm-traffic-lab/attribution/orchestrator/registry.py`
- Test: `llm-traffic-lab/attribution/orchestrator/tests/test_registry.py`

**Interfaces:**
- Consumes: `workers.ticket_id.find_ticket_ids`, `workers.activity_classifier.ActivityClassifier`, `workers.jira_fetcher.JiraFetcher` (via `orchestrator.jira_client.get_jira_candidates`), `workers.ticket_correlator.TicketCorrelator`, `workers.tool_use_fingerprint.fingerprint_tool_use` (all existing, unchanged) and `orchestrator.claude_cli_client.ClaudeCliClient` (Task 3).
- Produces: `orchestrator.registry.ACTIVE_WORKERS: list` — each item has `.name: str`, `.target: str`, `.run(pieces, tool_calls, session_id) -> list[dict]`. This is the extension point for a future item #5 adapter.

- [ ] **Step 1: Write the failing tests**

```python
# llm-traffic-lab/attribution/orchestrator/tests/test_registry.py
from unittest.mock import patch

from orchestrator import registry


def test_active_workers_have_the_uniform_interface():
    for worker in registry.ACTIVE_WORKERS:
        assert isinstance(worker.name, str) and worker.name
        assert worker.target in ("task_ids", "classification")
        assert callable(worker.run)


def test_active_workers_cover_all_four_existing_workers():
    names = {w.name for w in registry.ACTIVE_WORKERS}
    assert names == {"ticket_id_regex", "ticket_correlator_llm", "activity_classifier_llm", "tool_use_fingerprint"}


def test_ticket_id_regex_worker_finds_a_ticket(monkeypatch):
    monkeypatch.setenv("TICKET_ID_REGEX", r"\bPROJ-\d+\b")
    worker = registry.TicketIdRegexWorker()
    result = worker.run(pieces=[(1, "fixing PROJ-42 today")], tool_calls=[], session_id="s")
    assert result == [{"ticket_id": "PROJ-42", "count": 1, "first_raw_id": 1}]


def test_ticket_id_regex_worker_default_pattern_rejects_embedded_token(monkeypatch):
    monkeypatch.delenv("TICKET_ID_REGEX", raising=False)
    worker = registry.TicketIdRegexWorker()
    # Matches workers/tests/test_ticket_id.py's own word-boundary check:
    # "SUBPROJ-123X" has no separator on either side, so the \b-anchored
    # default must not carve "PROJ-123" out of the middle of it. This does
    # NOT make the default safe against all false positives -- see the
    # required-env-var note in Task 11: UTF-8/SHA-1/claude-4-shaped tokens
    # still match a generic key-shaped default, anchored or not, which is
    # why a real deployment must override TICKET_ID_REGEX with the actual
    # project key rather than rely on this default.
    result = worker.run(
        pieces=[(1, "see SUBPROJ-123X in the logs")],
        tool_calls=[], session_id="s",
    )
    assert result == []


def test_tool_use_fingerprint_worker_wraps_the_pure_function():
    worker = registry.ToolUseFingerprintWorker()
    result = worker.run(pieces=[], tool_calls=[{"name": "Read", "input": {}}], session_id="s")
    by_bucket = {r["bucket"]: r["confidence"] for r in result}
    assert by_bucket["research"] == 1.0


def test_activity_classifier_worker_uses_empty_context():
    worker = registry.ActivityClassifierWorker()
    with patch.object(worker._classifier, "classify", return_value=[{"bucket": "development", "confidence": 0.9}]) as classify:
        worker.run(pieces=[(1, "some text")], tool_calls=[], session_id="s")
    classify.assert_called_once_with(context="", pieces=[(1, "some text")])


def test_ticket_correlator_worker_fetches_candidates_and_correlates(monkeypatch):
    worker = registry.TicketCorrelatorWorker()
    fake_candidates = [{"ticket_id": "PROJ-1", "title": "t", "description": "d"}]
    monkeypatch.setattr(registry, "get_jira_candidates", lambda user, statuses: fake_candidates)
    with patch.object(worker._correlator, "correlate", return_value=[{"ticket_id": "PROJ-1", "confidence": 0.5}]) as correlate:
        result = worker.run(pieces=[(1, "text")], tool_calls=[], session_id="s")
    correlate.assert_called_once_with([(1, "text")], fake_candidates)
    assert result == [{"ticket_id": "PROJ-1", "confidence": 0.5}]


def test_extensibility_a_new_worker_can_be_appended_without_core_changes():
    class FakeItem5Worker:
        name = "code_task_correlation"
        target = "task_ids"

        def run(self, pieces, tool_calls, session_id):
            return [{"ticket_id": "FAKE-1"}]

    fake = FakeItem5Worker()
    registry.ACTIVE_WORKERS.append(fake)
    try:
        assert fake in registry.ACTIVE_WORKERS
        assert fake.run([], [], "s") == [{"ticket_id": "FAKE-1"}]
    finally:
        registry.ACTIVE_WORKERS.remove(fake)
```

- [ ] **Step 2: Run the tests to verify they fail**

Run (from `llm-traffic-lab/attribution/`): `pytest orchestrator/tests/test_registry.py -v`
Expected: FAIL with `ModuleNotFoundError: No module named 'orchestrator.registry'`

- [ ] **Step 3: Write the implementation**

```python
# llm-traffic-lab/attribution/orchestrator/registry.py
"""Adapters wrapping each existing worker behind a uniform
.name/.target/.run(pieces, tool_calls, session_id) interface, plus the
ACTIVE_WORKERS list process_turn iterates. Adding item #5 later means
writing its adapter and appending it here -- no change to process_turn
itself. See docs/superpowers/specs/2026-07-20-orchestrator-design.md
("Worker Registry")."""
import os
import re

from orchestrator.claude_cli_client import ClaudeCliClient
from orchestrator.jira_client import get_jira_candidates
from workers.activity_classifier import ActivityClassifier
from workers.ticket_correlator import TicketCorrelator
from workers.ticket_id import find_ticket_ids
from workers.tool_use_fingerprint import fingerprint_tool_use

_CLAUDE_CLIENT = ClaudeCliClient()


class TicketIdRegexWorker:
    name = "ticket_id_regex"
    target = "task_ids"

    def __init__(self):
        # Matches the established convention in workers/tests/test_ticket_id.py:
        # one uppercase letter, 1-9 more uppercase-letter-or-digit characters, a
        # hyphen, then digits, anchored with \b. This default is a fallback
        # only -- see Task 11: a real deployment must set TICKET_ID_REGEX to
        # the actual project key, since a generic pattern (anchored or not)
        # still matches non-ticket tokens like "UTF-8" or "SHA-1".
        pattern = os.environ.get("TICKET_ID_REGEX", r"\b[A-Z][A-Z0-9]{1,9}-\d+\b")
        self._patterns = [re.compile(pattern, re.IGNORECASE)]

    def run(self, pieces, tool_calls, session_id):
        return find_ticket_ids(pieces, self._patterns)


class TicketCorrelatorWorker:
    name = "ticket_correlator_llm"
    target = "task_ids"

    def __init__(self):
        self._correlator = TicketCorrelator(_CLAUDE_CLIENT)

    def run(self, pieces, tool_calls, session_id):
        jira_user = os.environ.get("JIRA_USER", "")
        statuses = [s.strip() for s in os.environ.get("JIRA_STATUSES", "In Progress").split(",")]
        candidates = get_jira_candidates(jira_user, statuses)
        return self._correlator.correlate(pieces, candidates)


class ActivityClassifierWorker:
    name = "activity_classifier_llm"
    target = "classification"

    def __init__(self):
        self._classifier = ActivityClassifier(_CLAUDE_CLIENT)

    def run(self, pieces, tool_calls, session_id):
        return self._classifier.classify(context="", pieces=pieces)


class ToolUseFingerprintWorker:
    name = "tool_use_fingerprint"
    target = "classification"

    def run(self, pieces, tool_calls, session_id):
        return fingerprint_tool_use(tool_calls)


ACTIVE_WORKERS = [
    TicketIdRegexWorker(),
    TicketCorrelatorWorker(),
    ActivityClassifierWorker(),
    ToolUseFingerprintWorker(),
]
```

- [ ] **Step 4: Run the tests to verify they pass**

Run: `pytest orchestrator/tests/test_registry.py -v`
Expected: 8 passed

- [ ] **Step 5: Commit**

```bash
git add attribution/orchestrator/registry.py attribution/orchestrator/tests/test_registry.py
git commit -m "feat(orchestrator): add worker adapters and the ACTIVE_WORKERS registry"
```

---

## Task 8: Worker pool, `process_turn`, and `server.py` wiring

**Files:**
- Create: `llm-traffic-lab/attribution/orchestrator/pool.py`
- Modify: `llm-traffic-lab/ingest-api/server.py`
- Test: `llm-traffic-lab/attribution/orchestrator/tests/test_pool.py`

**Interfaces:**
- Consumes: `orchestrator.queue_state.ORCHESTRATOR_QUEUE`/`ORCHESTRATOR_POOL_SIZE` (Task 2), `orchestrator.context.fetch_turn_context` (Task 5), `orchestrator.findings.write_turn_finding`/`write_passthrough_classification`/`write_passthrough_task_ids` (Task 6), `orchestrator.registry.ACTIVE_WORKERS` (Task 7), `store.get_connection`/`store.log_event` (existing, unmodified).
- Produces: `orchestrator.pool.process_turn(raw_id: int) -> None`, `orchestrator.pool.start_worker_pool() -> None` (starts `ORCHESTRATOR_POOL_SIZE` daemon threads, idempotent to call once at process startup).

- [ ] **Step 1: Write the failing tests**

```python
# llm-traffic-lab/attribution/orchestrator/tests/test_pool.py
import psycopg
import pytest
from psycopg.types.json import Jsonb

import store
from orchestrator import pool, registry

TEST_DSN = store.DEFAULT_DSN
SESSION = "TEST-SESSION-ORCHESTRATOR-POOL"


def _cleanup(dsn):
    with psycopg.connect(dsn) as conn, conn.cursor() as cur:
        cur.execute("delete from logs where session_id=%s", (SESSION,))
        cur.execute("delete from worker_findings where session_id=%s", (SESSION,))
        cur.execute("delete from turn_classification where session_id=%s", (SESSION,))
        cur.execute("delete from session_messages where session_id=%s", (SESSION,))
        cur.execute("delete from raw_data where session_id=%s", (SESSION,))
        cur.execute("delete from sessions where session_id=%s", (SESSION,))
        conn.commit()


@pytest.fixture()
def dsn():
    try:
        psycopg.connect(TEST_DSN).close()
    except Exception:
        pytest.skip("Postgres not reachable as finops_admin on localhost:5432")
    store._reset_connection()
    _cleanup(TEST_DSN)
    yield TEST_DSN
    store._reset_connection()
    _cleanup(TEST_DSN)


class _FakeWorker:
    def __init__(self, name, target, result=None, raises=False):
        self.name = name
        self.target = target
        self._result = result or []
        self._raises = raises
        self.calls = []

    def run(self, pieces, tool_calls, session_id):
        self.calls.append((pieces, tool_calls, session_id))
        if self._raises:
            raise RuntimeError("boom")
        return self._result


def _seed_turn_with_text(cur, raw_id, text):
    cur.execute(
        "insert into sessions (session_id, account_user) values (%s, %s) on conflict do nothing",
        (SESSION, "test-user"),
    )
    cur.execute(
        """insert into raw_data (id, session_id, path, dedupe_key, captured_at)
           overriding system value
           values (%s, %s, '/v1/messages', %s, now())
           on conflict (id) do nothing""",
        (raw_id, SESSION, f"dedupe-{raw_id}"),
    )
    cur.execute(
        """insert into session_messages (session_id, position, role, content, content_hash, first_seen_raw_id)
           values (%s, 0, 'user', %s, 'h0', %s)""",
        (SESSION, Jsonb({"role": "user", "content": [{"type": "text", "text": text}]}), raw_id),
    )


def test_process_turn_writes_findings_for_every_worker(dsn, monkeypatch):
    conn = store.get_connection(dsn)
    with conn.cursor() as cur:
        _seed_turn_with_text(cur, 92001, "hello world")
    conn.commit()

    fake = _FakeWorker("fake_worker", "classification", result=[{"bucket": "research", "confidence": 1.0}])
    monkeypatch.setattr(registry, "ACTIVE_WORKERS", [fake])

    pool.process_turn(92001)

    with conn.cursor() as cur:
        cur.execute("select worker_name, result from worker_findings where raw_id=%s", (92001,))
        rows = cur.fetchall()
    assert rows == [("fake_worker", [{"bucket": "research", "confidence": 1.0}])]
    assert fake.calls == [([(92001, "hello world")], [], SESSION)]


def test_process_turn_skips_inline_fallback_turns_with_explicit_log(dsn, monkeypatch):
    conn = store.get_connection(dsn)
    with conn.cursor() as cur:
        cur.execute(
            "insert into sessions (session_id, account_user) values (%s, %s) on conflict do nothing",
            (SESSION, "test-user"),
        )
        cur.execute(
            """insert into raw_data (id, session_id, path, dedupe_key, captured_at)
               overriding system value
               values (%s, %s, '/v1/messages', %s, now())
               on conflict (id) do nothing""",
            (92002, SESSION, "dedupe-92002"),
        )
    conn.commit()

    fake = _FakeWorker("fake_worker", "classification")
    monkeypatch.setattr(registry, "ACTIVE_WORKERS", [fake])

    pool.process_turn(92002)

    assert fake.calls == []
    with conn.cursor() as cur:
        cur.execute(
            "select event from logs where raw_id=%s and event=%s", (92002, "orchestrator_skipped_inline_fallback"),
        )
        assert cur.fetchone() is not None


def test_process_turn_isolates_one_worker_failure_from_the_rest(dsn, monkeypatch):
    conn = store.get_connection(dsn)
    with conn.cursor() as cur:
        _seed_turn_with_text(cur, 92003, "hello world")
    conn.commit()

    failing = _FakeWorker("failing_worker", "classification", raises=True)
    ok = _FakeWorker("ok_worker", "classification", result=[{"bucket": "research", "confidence": 1.0}])
    monkeypatch.setattr(registry, "ACTIVE_WORKERS", [failing, ok])

    pool.process_turn(92003)

    with conn.cursor() as cur:
        cur.execute("select worker_name from worker_findings where raw_id=%s", (92003,))
        names = {row[0] for row in cur.fetchall()}
        cur.execute(
            "select event from logs where raw_id=%s and event=%s", (92003, "orchestrator_worker_failed"),
        )
        logged = cur.fetchone() is not None
    assert names == {"ok_worker"}
    assert logged


def test_process_turn_is_idempotent_across_worker_findings_and_task_ids(dsn, monkeypatch):
    conn = store.get_connection(dsn)
    with conn.cursor() as cur:
        _seed_turn_with_text(cur, 92004, "hello world")
    conn.commit()

    fake = _FakeWorker("ticket_id_regex", "task_ids", result=[{"ticket_id": "PROJ-1"}])
    monkeypatch.setattr(registry, "ACTIVE_WORKERS", [fake])

    pool.process_turn(92004)
    pool.process_turn(92004)

    with conn.cursor() as cur:
        cur.execute("select count(*) from worker_findings where raw_id=%s", (92004,))
        finding_count = cur.fetchone()[0]
        cur.execute("select task_ids from sessions where session_id=%s", (SESSION,))
        task_ids = cur.fetchone()[0]
    assert finding_count == 1
    # process_turn is idempotent on its own: write_turn_finding's on-conflict
    # signals (via its bool return, Task 6) that this (raw_id, worker_name)
    # pair was already recorded, so the second call skips the task_ids
    # passthrough write entirely -- the ticket ID appears exactly once, not
    # twice. This matches the spec's Testing Approach and this plan's Global
    # Constraints ("every DB write from the orchestrator package must be
    # idempotent under redelivery"); it does not depend on store.py's
    # enqueue-after-commit fix (Task 9) to hold.
    assert task_ids == {"ticket_id_regex": [{"ticket_id": "PROJ-1"}]}


class _NullNameWorker:
    """Server-side failure: worker_name is NOT NULL in worker_findings, so
    this INSERT is rejected by Postgres itself (a NotNullViolation) and
    leaves the connection's transaction aborted (INERROR). A client-side
    failure -- e.g. a non-JSON-serializable result blowing up inside
    Jsonb's dumper, in Python, before any bytes reach the server -- never
    aborts the transaction (confirmed empirically: transaction_status stays
    INTRANS and the next statement succeeds). A test built on a
    client-side failure would pass identically with or without the
    rollback fix below, so this worker exists specifically to trigger the
    server-side kind."""
    name = None
    target = "task_ids"

    def run(self, pieces, tool_calls, session_id):
        return [{"ticket_id": "PROJ-1"}]


def test_process_turn_recovers_after_a_write_failure_via_rollback(dsn, monkeypatch):
    conn = store.get_connection(dsn)
    with conn.cursor() as cur:
        _seed_turn_with_text(cur, 92005, "hello world")
        _seed_turn_with_text(cur, 92006, "hello again")
    conn.commit()

    monkeypatch.setattr(registry, "ACTIVE_WORKERS", [_NullNameWorker()])
    pool.process_turn(92005)  # write fails server-side -- must not leave conn in an aborted transaction

    ok = _FakeWorker("ok_worker", "classification", result=[{"bucket": "research", "confidence": 1.0}])
    monkeypatch.setattr(registry, "ACTIVE_WORKERS", [ok])
    pool.process_turn(92006)  # same thread-local connection as above -- must still succeed

    with conn.cursor() as cur:
        # This log row is the load-bearing assertion, not the worker_findings
        # one below: log_event reuses this same thread-local connection, so
        # if the rollback above were missing, log_event's own insert would
        # also fail (InFailedSqlTransaction) and get silently swallowed into
        # logging.warning -- this row would simply not exist.
        cur.execute(
            "select event from logs where raw_id=%s and event=%s", (92005, "orchestrator_worker_failed"),
        )
        assert cur.fetchone() is not None
        cur.execute("select worker_name from worker_findings where raw_id=%s", (92006,))
        assert cur.fetchone() == ("ok_worker",)
```

- [ ] **Step 2: Run the tests to verify they fail**

Run (from `llm-traffic-lab/attribution/`): `pytest orchestrator/tests/test_pool.py -v`
Expected: FAIL with `ModuleNotFoundError: No module named 'orchestrator.pool'`

- [ ] **Step 3: Write the implementation**

```python
# llm-traffic-lab/attribution/orchestrator/pool.py
"""process_turn (the per-turn pipeline: fetch context, run every active
worker, record findings + passthrough) and the fixed worker pool that
drains ORCHESTRATOR_QUEUE. See
docs/superpowers/specs/2026-07-20-orchestrator-design.md ("Trigger &
Execution Model", "Worker Registry")."""
import threading

import store
from orchestrator import context, findings, registry
from orchestrator.queue_state import ORCHESTRATOR_QUEUE, ORCHESTRATOR_POOL_SIZE


def process_turn(raw_id: int) -> None:
    conn = store.get_connection()
    with conn.cursor() as cur:
        session_id, pieces, tool_calls = context.fetch_turn_context(cur, raw_id)
    # Commit (there's nothing to roll back -- this was a read) immediately,
    # rather than leaving this transaction open across every worker call
    # below. TicketCorrelatorWorker/ActivityClassifierWorker each shell out
    # to a claude CLI subprocess with a 120s timeout; holding the
    # connection idle-in-transaction for that long, on all three pool
    # threads at once, blocks autovacuum on session_messages/raw_data --
    # the hottest tables in this schema.
    conn.commit()

    if not pieces and not tool_calls:
        store.log_event(
            "INFO", "ingest_api", "orchestrator_skipped_inline_fallback",
            f"raw_id={raw_id} has no session_messages rows (inline fallback) - skipped",
            session_id=session_id, raw_id=raw_id,
        )
        return

    for worker in registry.ACTIVE_WORKERS:
        try:
            result = worker.run(pieces=pieces, tool_calls=tool_calls, session_id=session_id)
            with conn.cursor() as cur:
                inserted = findings.write_turn_finding(cur, raw_id, session_id, worker.name, worker.target, result)
                # Only run the passthrough write when write_turn_finding actually
                # inserted a new row. This is what makes process_turn idempotent
                # on repeated calls for the same (raw_id, worker) pair -- not just
                # store.py's enqueue-after-commit fix (which prevents most
                # redelivery from reaching here at all, but process_turn should
                # not depend on that alone per this plan's Global Constraints).
                if inserted:
                    if worker.target == "classification":
                        findings.write_passthrough_classification(cur, raw_id, session_id, worker.name, result)
                    else:
                        findings.write_passthrough_task_ids(cur, session_id, worker.name, result)
            conn.commit()
        except Exception as exc:
            # A failure anywhere in this worker's block -- run() itself, or
            # either write below it -- leaves this connection's transaction
            # aborted (psycopg3 raises InFailedSqlTransaction on every
            # subsequent statement until a rollback). Roll back before
            # log_event, which reuses this same thread-local connection
            # (store.get_connection()) -- without it, log_event's own
            # insert would also fail and get silently swallowed into
            # logging.warning (store.py's own log_event catches broadly),
            # so nothing would land in the logs table at all. This mirrors
            # store.py:ingest()'s own except handler, which does the same
            # rollback-before-log_event for the same reason.
            conn.rollback()
            store.log_event(
                "ERROR", "ingest_api", "orchestrator_worker_failed", str(exc),
                session_id=session_id, raw_id=raw_id, context={"worker_name": worker.name},
            )
            continue


def _worker_loop() -> None:
    while True:
        raw_id = ORCHESTRATOR_QUEUE.get()
        try:
            process_turn(raw_id)
        except Exception as exc:
            # Anything that escapes process_turn entirely (e.g. fetch_turn_context
            # itself raising, before the per-worker try/except is even reached)
            # can still leave this thread's connection aborted. Roll back before
            # log_event for the same reason as above -- and swallow a rollback
            # failure itself, since the connection may already be unusable.
            try:
                store.get_connection().rollback()
            except Exception:
                pass
            store.log_event("ERROR", "ingest_api", "orchestrator_turn_failed", str(exc), raw_id=raw_id)


def start_worker_pool() -> None:
    for _ in range(ORCHESTRATOR_POOL_SIZE):
        threading.Thread(target=_worker_loop, daemon=True).start()
```

- [ ] **Step 4: Run the tests to verify they pass**

Run (from `llm-traffic-lab/attribution/`): `pytest orchestrator/tests/test_pool.py -v`
Expected: 5 passed

- [ ] **Step 5: Wire `start_worker_pool()` into `server.py`, gated behind an env var**

In `llm-traffic-lab/ingest-api/server.py`, add the import near the existing
`import store` line and the start call right before `serve_forever()`.

**Addendum (post-implementation, from the final whole-branch review):**
unconditionally starting the pool means deploying the image *is* enabling
orchestration -- there's no way to run this container anywhere (including
for unrelated testing) without also risking the exact silent-amplification
scenario the spec's "Deployment & Recursion Safety" section warns about, if
that host ever turns out to be co-located with capture. Task 11's manual
checklist is supposed to be satisfied *before* the pool is enabled, but an
unconditional call gives it nothing to gate on. Fix: gate `start_worker_pool()`
behind `ORCHESTRATOR_ENABLED=1`, defaulting OFF, with Task 11's checklist
setting it as the final step once the preconditions are verified:

```python
import os

import store
from orchestrator.pool import start_worker_pool
```

```python
if __name__ == "__main__":
    httpd = make_server()
    if os.environ.get("ORCHESTRATOR_ENABLED") == "1":
        start_worker_pool()
    else:
        logging.warning(
            "ORCHESTRATOR_ENABLED != '1' -- orchestrator worker pool NOT started. "
            "See Task 11's deployment preconditions before enabling."
        )
    logging.info("ingest API listening on 0.0.0.0:%d (TLS)", LISTEN_PORT)
    httpd.serve_forever()
```

- [ ] **Step 6: Smoke-test the wiring locally**

`from orchestrator.pool import start_worker_pool` only resolves once
`attribution/` is on `sys.path` — Task 9 adds that shim to `store.py`,
which `server.py` already imports before this new line runs. Until Task 9
lands, this import will fail if you try to run `server.py` directly; that
is expected and resolved by Task 9's step. For now, verify the plain
Python syntax is valid:
```bash
python -m py_compile ingest-api/server.py
```
Expected: no output (compiles cleanly).

- [ ] **Step 7: Commit**

```bash
git add attribution/orchestrator/pool.py attribution/orchestrator/tests/test_pool.py ingest-api/server.py
git commit -m "feat(orchestrator): add process_turn, the worker pool, and server.py wiring"
```

---

## Task 9: `store.py` trigger fix — enqueue after commit, cross-directory import shim

**Files:**
- Modify: `llm-traffic-lab/ingest-api/store.py`
- Test: `llm-traffic-lab/ingest-api/tests/test_store.py`

**Interfaces:**
- Consumes: `orchestrator.queue_state.ORCHESTRATOR_QUEUE` (Task 2).
- Produces: `store.ingest()` enqueues `raw_id` into `ORCHESTRATOR_QUEUE` exactly once per turn that is a real, session-scoped message call — only after `dedup_complete` is actually committed, never before.

- [ ] **Step 1: Write the failing tests**

Add to `llm-traffic-lab/ingest-api/tests/test_store.py` (reuses this
file's existing `dsn` fixture, `SESSION`, `FIRST_TURN`/`SECOND_TURN`
fixtures already defined above in the file):

```python
import queue as queue_module

from orchestrator.queue_state import ORCHESTRATOR_QUEUE


def _drain_queue():
    drained = []
    while True:
        try:
            drained.append(ORCHESTRATOR_QUEUE.get_nowait())
        except queue_module.Empty:
            break
    return drained


def test_ingest_enqueues_raw_id_for_a_real_message_call(dsn):
    _drain_queue()
    result = store.ingest(FIRST_TURN, dsn)
    assert _drain_queue() == [result["raw_id"]]


def test_ingest_does_not_enqueue_when_dedup_complete_never_commits(dsn, monkeypatch):
    _drain_queue()
    original_finalize = store.finalize_dedup
    calls = {"n": 0}

    def _finalize_then_raise(*args, **kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("simulated crash before commit")
        return original_finalize(*args, **kwargs)

    monkeypatch.setattr(store, "finalize_dedup", _finalize_then_raise)

    with pytest.raises(RuntimeError):
        store.ingest(FIRST_TURN, dsn)
    assert _drain_queue() == []  # crashed before the commit -- must not have enqueued

    monkeypatch.setattr(store, "finalize_dedup", original_finalize)
    result = store.ingest(FIRST_TURN, dsn)  # redelivery, now succeeds
    assert _drain_queue() == [result["raw_id"]]  # exactly one enqueue total, not two


def test_ingest_does_not_enqueue_for_non_message_call(dsn):
    non_message_rec = {
        "ts": 1782980020.0,
        "request": {
            "method": "POST", "url": "https://api.anthropic.com/v1/count_tokens",
            "host": "api.anthropic.com", "path": "/v1/count_tokens",
            "headers": {"x-claude-code-session-id": SESSION},
            "body": {"model": "claude-opus-4-8", "messages": [{"role": "user", "content": "hi"}]},
        },
        "response": {"status": 200, "headers": {"request-id": "req_TEST_COUNT"}, "is_stream": False,
                      "body": {"input_tokens": 5}},
    }
    _drain_queue()
    store.ingest(non_message_rec, dsn)
    assert _drain_queue() == []
```

(These use `pytest` already imported at the top of `test_store.py`; add
`import pytest` there if it isn't already present.)

- [ ] **Step 2: Run the tests to verify they fail**

Run (from `llm-traffic-lab/ingest-api/`): `pytest tests/test_store.py -k enqueue -v`
Expected: FAIL — either `ModuleNotFoundError: No module named 'orchestrator'`, or the enqueue not happening at all yet (store.py hasn't been modified), or (for the crash test) an enqueue happening before the fix is applied.

- [ ] **Step 3: Add the cross-directory import shim and the enqueue**

At the top of `llm-traffic-lab/ingest-api/store.py`, before the existing
`import dedup` / `import models` / `import sse_reconstruct` lines, add:

```python
import pathlib
import sys

_ATTRIBUTION_DIR = pathlib.Path(__file__).resolve().parent.parent / "attribution"
if str(_ATTRIBUTION_DIR) not in sys.path:
    sys.path.insert(0, str(_ATTRIBUTION_DIR))

from orchestrator.queue_state import ORCHESTRATOR_QUEUE
```

Note: inside the Task 10 container, this shim is a no-op. The Dockerfile's
flattened `/app/` layout (`COPY ... .`, `COPY attribution/orchestrator/
orchestrator/`) already puts `store.py` and `orchestrator/` in the same
directory, which Python adds to `sys.path` automatically when running
`python server.py` — so `import orchestrator.queue_state` resolves there
without this shim doing anything (the computed `_ATTRIBUTION_DIR` doesn't
even exist inside the container). This shim exists only for running
`ingest-api/`'s tests and `server.py` locally outside the container, where
`attribution/` really is a separate sibling directory.

Then, in `ingest()`, move the trigger to after the block's own
`conn.commit()` (the one that follows `finalize_dedup`) — do **not** place
it inside the `if meta["session_id"] and is_message_call(...):` branch
where `dedup_result` is computed; it must come after everything in this
turn's `if not already_complete:` work, including the final `conn.commit()`,
has succeeded:

```python
                    finalize_dedup(
                        cur, raw_id, meta["session_id"],
                        dedup_result["history_upto_pos"], dedup_result["response_msg_pos"],
                        meta["captured_at"], parsed["request_meta"].get("model"),
                        reconstructed.get("stop_reason"), reconstructed.get("id"),
                        usage,
                    )
                conn.commit()

                # Enqueue AFTER this commit, not inside the dedup branch above.
                # Placing it earlier would mean a later failure in this same
                # block (finalize_dedup or this commit itself) rolls back
                # dedup_complete while the turn has already been queued and
                # possibly processed on another connection -- redelivery would
                # then re-enqueue, double-appending sessions.task_ids (which
                # has no idempotency guard of its own). Enqueueing only after
                # dedup_complete is actually committed makes redelivery
                # short-circuit at the top of ingest() (already_complete=True)
                # before reaching this point -- i.e. effectively exactly-once.
                if meta["session_id"] and is_message_call(meta["path"], meta["status"]):
                    try:
                        ORCHESTRATOR_QUEUE.put_nowait(raw_id)
                    except queue.Full:
                        log_event(
                            "WARNING", "ingest_api", "orchestrator_queue_full",
                            f"dropped orchestration for raw_id={raw_id}",
                            session_id=meta["session_id"], raw_id=raw_id, dsn=dsn,
                        )
```

This requires `import queue` (the stdlib module, for `queue.Full`) added
alongside `store.py`'s other stdlib imports near the top of the file.

- [ ] **Step 4: Run the tests to verify they pass**

Run (from `llm-traffic-lab/ingest-api/`): `pytest tests/test_store.py -v`
Expected: all tests pass, including the 3 new ones and the full pre-existing suite (confirms this change didn't regress dedup/finalize behavior).

- [ ] **Step 5: Commit**

```bash
git add ingest-api/store.py ingest-api/tests/test_store.py
git commit -m "fix(orchestrator): enqueue orchestration only after dedup_complete commits"
```

---

## Task 10: Container changes — build context, `.dockerignore`, Node/claude CLI, dependencies

**Files:**
- Create: `llm-traffic-lab/.dockerignore`
- Modify: `llm-traffic-lab/docker-compose.ingest-api.yml`
- Modify: `llm-traffic-lab/ingest-api/Dockerfile`
- Modify: `llm-traffic-lab/ingest-api/requirements.txt`

**Interfaces:**
- Produces: an ingest-api image that actually builds, contains everything `store.py`/`orchestrator/`/`workers/` need, and has the `claude` CLI installed with a persisted credential volume.

- [ ] **Step 1: Add `.dockerignore`**

```
# llm-traffic-lab/.dockerignore
**/.venv
**/__pycache__
**/.pytest_cache
**/tests
**/logs
data/
mitm-lab-admin-install/
mitm-local-capture-install/
```

- [ ] **Step 2: Widen the build context**

In `llm-traffic-lab/docker-compose.ingest-api.yml`, replace:
```yaml
  ingest-api:
    build: ./ingest-api
```
with:
```yaml
  ingest-api:
    build:
      context: .
      dockerfile: ingest-api/Dockerfile
```

Add the credential volume alongside the existing `certs`/`logs` mounts:
```yaml
    volumes:
      - ./ingest-api/certs:/certs:ro
      - ./ingest-api/logs:/app/logs
      - ./ingest-api/claude-cli-credentials:/root/.claude
```

**Addendum (post-implementation, found during live deployment):** the
`environment:` block also needs `env_file: - .env`, so `TICKET_ID_REGEX`,
`JIRA_URL`/`JIRA_USER`/`JIRA_API_TOKEN`/`JIRA_STATUSES`,
`ORCHESTRATOR_ENABLED`, and `CLAUDE_CODE_OAUTH_TOKEN` actually reach the
container. This was missing entirely from the original plan — none of
these ever reached the container until this was added. Do NOT list them as
`environment:` entries with a `${VAR:-}` default instead: that sets the
var to a present-but-empty string even when truly unset in `.env`, and
`get_jira_fetcher()`'s bare `os.environ["JIRA_URL"]` only raises `KeyError`
(the intended fast-fail path for a misconfigured/unconfigured Jira worker)
when the var is genuinely absent — an empty string doesn't raise, and gets
passed straight to the `jira` SDK, which silently falls back to its own
hardcoded `localhost:2990` and retries for real, stalling that worker (and
every worker after it in the same turn, since `ACTIVE_WORKERS` runs
sequentially) for minutes. `env_file` only forwards vars actually present
in the file, so this is the fix:
```yaml
    env_file:
      - .env
```
placed right before the existing `environment:` block.

- [ ] **Step 3: Add `jira` to requirements**

In `llm-traffic-lab/ingest-api/requirements.txt`, add:
```
jira>=3.5
```
(full file becomes `psycopg[binary]>=3.1`, `pytest>=8.0`, `pydantic>=2.0`, `jira>=3.5`)

- [ ] **Step 4: Rewrite the Dockerfile for the wider context**

```dockerfile
# llm-traffic-lab/ingest-api/Dockerfile
FROM python:3.12-slim

RUN apt-get update && apt-get install -y --no-install-recommends curl gnupg \
    && curl -fsSL https://deb.nodesource.com/setup_20.x | bash - \
    && apt-get install -y --no-install-recommends nodejs \
    && npm install -g @anthropic-ai/claude-code \
    && apt-get purge -y curl gnupg && apt-get autoremove -y && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY ingest-api/requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY ingest-api/store.py ingest-api/server.py ingest-api/dedup.py \
     ingest-api/models.py ingest-api/sse_reconstruct.py ingest-api/hashing.py .
COPY attribution/workers/ workers/
COPY attribution/orchestrator/ orchestrator/
CMD ["python", "server.py"]
```

**Verify the `claude` CLI package name/install command against current
install docs before running this** — `@anthropic-ai/claude-code` is this
plan's best current understanding, not confirmed against a live install at
plan-writing time. If it differs, update this step and re-run.

- [ ] **Step 5: Build and verify**

Run (from `llm-traffic-lab/`):
```bash
docker compose -f docker-compose.ingest-api.yml build ingest-api
```
Expected: build succeeds — no `ModuleNotFoundError` on container start
(verify with Step 6), and no error about `COPY` paths not existing.

- [ ] **Step 6: Verify the container actually starts and imports resolve**

```bash
docker compose -f docker-compose.ingest-api.yml up -d ingest-api
docker compose -f docker-compose.ingest-api.yml logs ingest-api
```
Expected: `ingest API listening on 0.0.0.0:8090 (TLS)` in the logs, no
traceback. Then:
```bash
docker compose -f docker-compose.ingest-api.yml exec ingest-api python -c "import store; import orchestrator.pool; import workers.activity_classifier; print('ok')"
```
Expected: `ok` (confirms the flattened `/app/` layout resolves all three
previously-cross-directory imports inside the container).

- [ ] **Step 7: Commit**

Run from `llm-traffic-lab/` (matching every other command in this task —
all four paths below are relative to that directory):
```bash
git add .dockerignore docker-compose.ingest-api.yml ingest-api/Dockerfile ingest-api/requirements.txt
git commit -m "feat(orchestrator): widen ingest-api build context, add claude CLI, fix missing-COPY bug"
```

---

## Task 11: Manual deployment preconditions (non-code checklist)

This task has no code changes. It exists so the recursion-safety
precondition from the spec's "Deployment & Recursion Safety" section is
followed as an explicit, verified operational step — not silently assumed
true, and not something a code task tries to automate.

- [ ] **Confirm capture and the orchestrator host are genuinely separate.**
  On whichever machine will run this `ingest-api` image with the worker
  pool enabled, verify capture is NOT also running there:
  ```bash
  # Windows
  Get-Process mitmdump -ErrorAction SilentlyContinue
  # Linux/macOS
  ps aux | grep mitmdump
  ```
  Expected: no matching process. If one is found, do not proceed until
  capture is moved to a different machine.

- [ ] **Confirm capture ships to the orchestrator's host, not `localhost`.**
  Wherever capture actually runs, confirm `INGEST_URL` (or the
  `mitm-local-capture` equivalent) points at the orchestrator host's
  `/ingest` endpoint, not `https://localhost:8090/ingest` — the default in
  `mitmproxy/ingest_client.py` is exactly the co-located configuration this
  precondition exists to rule out.

- [ ] **Provision the `claude` CLI login on the orchestrator host.**
  One-time, interactive, against the running container:
  ```bash
  docker compose -f docker-compose.ingest-api.yml exec ingest-api claude
  ```
  Complete the login flow. This session's credentials persist in the
  `./ingest-api/claude-cli-credentials` volume across container restarts —
  confirm by restarting the container and checking `ClaudeCliClient` calls
  don't prompt for login again.

- [ ] **Set the remaining required env vars** on the `ingest-api` service:
  `JIRA_URL`, `JIRA_USER`, `JIRA_API_TOKEN` (Task 4); `JIRA_STATUSES`
  (Task 7, optional — defaults to `"In Progress"`).
  **`TICKET_ID_REGEX` (Task 7) — treat as required, not optional.** It has
  a code default (`\b[A-Z][A-Z0-9]{1,9}-\d+\b`), but that default is a
  generic key-shaped pattern with no dedup or filtering downstream — it
  will match non-ticket tokens (`UTF-8`, `SHA-1`, `claude-4`, etc.) and
  write them straight into `sessions.task_ids` from turn one. Set it
  explicitly to the real project's key pattern before this runs against
  live traffic, e.g. `\bPROJ-\d+\b`.

- [ ] **Set `ORCHESTRATOR_ENABLED=1` on the `ingest-api` service — only
  after every step above is verified.** This is the final step, not one to
  set alongside the others. The pool does not start without it (defaults
  OFF per Task 8's addendum); setting it is the explicit signal that this
  host has actually been confirmed safe, not just configured.

- [ ] **Re-verify after any redeploy** that changes what's colocated on the
  orchestrator's host — this precondition is not a one-time check. If host
  colocation ever changes, unset `ORCHESTRATOR_ENABLED` before
  re-verifying, not after.

---

## Self-Review Notes

- **Spec coverage:** every named section of the design doc (Deployment &
  Recursion Safety, Trigger & Execution Model, Piece/Tool-Call Extraction,
  Worker Registry, `worker_findings` schema, the `turn_classification`
  uniqueness fix, Naive Passthrough Write, `ClaudeCliClient` Shim,
  Container Changes including `.dockerignore` and the circular-import
  module boundary, Jira Client & Candidate Cache) has a corresponding task
  above. The "Explicitly Deferred / Open Items" section has no task,
  by design.
- **No placeholders:** every step above contains complete, runnable code
  or an exact command with its expected output.
- **Type/signature consistency:** `fetch_turn_context(cur, raw_id) ->
  (session_id, pieces, tool_calls)` (Task 5) is called with that exact
  signature and return shape in Task 8's `process_turn`. `write_turn_finding`
  (Task 6) returns `bool`, and Task 8's `process_turn` uses that return
  value to gate the passthrough writes; `write_passthrough_classification`
  / `write_passthrough_task_ids` (Task 6) are called with matching argument
  order and types in Task 8. `ACTIVE_WORKERS` items'
  `.run(pieces, tool_calls, session_id)` (Task 7) matches exactly how
  Task 8's `process_turn` calls them.
- **Idempotency resolved, not just asserted:** an earlier draft of Task 8's
  idempotency test asserted `sessions.task_ids` double-appends across two
  `process_turn` calls, defended as "store.py's job, not process_turn's" —
  this directly contradicted the Global Constraints line above and the
  spec's own Testing Approach section (which requires `sessions.task_ids`
  to end up with each ticket ID exactly once after two `process_turn`
  calls). Resolved by making `write_turn_finding`'s insert result gate the
  passthrough write (Task 6/8 above), so `process_turn` is idempotent
  without relying solely on Task 9's enqueue-after-commit fix.
- **Poisoned-connection fix:** an earlier draft of Task 8's `process_turn`
  wrapped only `worker.run(...)` in a try/except, leaving the
  `write_turn_finding`/passthrough block underneath it unprotected. A write
  failure there (a bad jsonb value, an FK miss) would abort the
  thread-local connection with no `rollback()` anywhere in `pool.py` —
  every subsequent turn on that pool thread would then fail with
  `InFailedSqlTransaction`, and even `store.log_event`'s own write would
  silently fail into `logging.warning` instead of the `logs` table (same
  connection, same aborted transaction), so nothing in Postgres would
  record that orchestration had stopped. Fixed by moving the write block
  inside the per-worker `try`, adding `conn.rollback()` before `log_event`
  in both that handler and `_worker_loop`'s outer handler — mirroring
  `store.py:ingest()`'s own existing `except: conn.rollback()` pattern —
  and covered by
  `test_process_turn_recovers_after_a_write_failure_via_rollback`. Also
  added `conn.commit()` immediately after `fetch_turn_context` returns, so
  the read-only transaction it opens doesn't sit idle-in-transaction across
  every worker's up-to-120s CLI subprocess call.

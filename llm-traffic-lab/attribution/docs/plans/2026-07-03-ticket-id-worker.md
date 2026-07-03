# Ticket-ID Regex Worker Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Implement `find_ticket_ids`, a small pure function that scans caller-supplied conversation-turn text for ticket-key patterns (e.g. `PROJ-123`) and returns which ticket IDs appeared, how many distinct turns each appeared in, and the earliest raw_data row (`raw_id`) each first appeared in.

**Architecture:** One new module, `workers/ticket_id.py`, containing a single function with zero DB/session/classification knowledge — it only knows about `(raw_id, text)` pairs and regex patterns. This mirrors the loader's existing split of pure logic (`loader/parse.py`) from DB-facing code (`loader/load.py`): this task builds the pure half only. The DB-facing orchestrator that will feed this worker real data is explicitly out of scope — see `docs/specs/02-ticket-correlation.md`.

**Tech Stack:** Python 3.12 (existing `.venv` at `llm-traffic-lab/attribution/.venv`, already has `pytest` installed via `loader/requirements.txt` — no new dependencies needed), standard library `re`.

## Global Constraints

- **Design source:** `llm-traffic-lab/attribution/docs/specs/02-ticket-correlation.md` — this plan implements the worker contract from that doc exactly. If anything here conflicts with that doc, the doc wins and the conflict should be flagged, not silently resolved.
- Function signature: `find_ticket_ids(pieces: list[tuple[int, str]], patterns: list[re.Pattern]) -> list[dict]`.
- `pieces` is a list of `(raw_id, text)` tuples — **not required to be sorted** by `raw_id`. The function must not assume input order. `raw_id` is the caller-supplied `raw_data.id` this piece of text came from — an opaque row identifier, not an ordinal/turn-position.
- Each returned entry is a `dict` with exactly three keys: `"ticket_id"`, `"count"`, `"first_raw_id"`.
- `ticket_id` is the **uppercased** form of the matched text (e.g. `proj-123` and `PROJ-123` both become `"PROJ-123"` and collapse into one entry). The returned `ticket_id` is always this normalized uppercase form — original casing is not preserved separately.
- `count` = the number of **distinct pieces (turns)** a ticket ID appeared in — not the number of raw regex matches. If the same ticket ID appears 3 times within one piece's text, that piece contributes 1 to `count`, not 3.
- `first_raw_id` = the minimum `raw_id` among all pieces where that ticket ID appeared.
- The result list is sorted ascending by `first_raw_id`. Ties (two ticket IDs first appearing via the same `raw_id`) keep the order they were first encountered while scanning `pieces` in the order given.
- `patterns` are supplied by the caller **already compiled** (`re.Pattern` objects) — the function never compiles a pattern itself. Multiple patterns may be supplied at once (e.g. one for `PROJ-\d+`, one for `JIRA-\d+`); a match from any pattern counts.
- No DB access, no imports of `psycopg`, no reference to `session_id`, `sessions`, `raw_data`, or any other DB concept anywhere in `workers/ticket_id.py`.
- Do not build a caller/orchestrator, a CLI entry point, or any pattern-loading (env var, config file) logic in this task — those are explicitly deferred to a later step per `docs/specs/02-ticket-correlation.md`.

---

### Task 1: `find_ticket_ids` worker + tests

**Files:**
- Create: `llm-traffic-lab/attribution/workers/__init__.py`
- Create: `llm-traffic-lab/attribution/workers/ticket_id.py`
- Create: `llm-traffic-lab/attribution/workers/tests/__init__.py`
- Create: `llm-traffic-lab/attribution/workers/tests/test_ticket_id.py`

**Interfaces:**
- Produces: `find_ticket_ids(pieces: list[tuple[int, str]], patterns: list[re.Pattern]) -> list[dict]` — the only public symbol this task creates. No other task in this plan consumes it (single-task plan); it's a standalone deliverable.

- [ ] **Step 1: Create the package skeleton**

Create `llm-traffic-lab/attribution/workers/__init__.py` — empty file.

Create `llm-traffic-lab/attribution/workers/tests/__init__.py` — empty file.

- [ ] **Step 2: Write the failing test file**

Create `llm-traffic-lab/attribution/workers/tests/test_ticket_id.py`:

```python
import re

from workers.ticket_id import find_ticket_ids

# A generic ticket-key pattern used by most tests: one uppercase letter,
# 1-9 more uppercase-letter-or-digit characters, a hyphen, then digits.
# Anchored with \b on both ends so it doesn't match inside a larger token.
PATTERN = re.compile(r"\b[A-Z][A-Z0-9]{1,9}-\d+\b", re.IGNORECASE)


def test_single_match_single_turn():
    pieces = [(1, "Let's fix PROJ-123 today.")]
    result = find_ticket_ids(pieces, [PATTERN])
    assert result == [{"ticket_id": "PROJ-123", "count": 1, "first_raw_id": 1}]


def test_no_match_returns_empty_list():
    pieces = [(1, "nothing ticket-shaped here")]
    result = find_ticket_ids(pieces, [PATTERN])
    assert result == []


def test_empty_pieces_returns_empty_list():
    result = find_ticket_ids([], [PATTERN])
    assert result == []


def test_case_normalized_for_dedup():
    pieces = [(1, "working on proj-123"), (2, "still on PROJ-123")]
    result = find_ticket_ids(pieces, [PATTERN])
    assert result == [{"ticket_id": "PROJ-123", "count": 2, "first_raw_id": 1}]


def test_count_is_distinct_turns_not_raw_occurrences():
    pieces = [(1, "PROJ-123 PROJ-123 PROJ-123 all in one turn")]
    result = find_ticket_ids(pieces, [PATTERN])
    assert result == [{"ticket_id": "PROJ-123", "count": 1, "first_raw_id": 1}]


def test_multiple_distinct_tickets_sorted_by_first_raw_id():
    pieces = [
        (3, "mentions JIRA-42 here"),
        (1, "starts with PROJ-9"),
        (5, "JIRA-42 again"),
    ]
    result = find_ticket_ids(pieces, [PATTERN])
    assert result == [
        {"ticket_id": "PROJ-9", "count": 1, "first_raw_id": 1},
        {"ticket_id": "JIRA-42", "count": 2, "first_raw_id": 3},
    ]


def test_first_raw_id_correct_with_out_of_order_pieces():
    pieces = [(10, "PROJ-1 from raw_data row 10"), (2, "PROJ-1 from raw_data row 2")]
    result = find_ticket_ids(pieces, [PATTERN])
    assert result == [{"ticket_id": "PROJ-1", "count": 2, "first_raw_id": 2}]


def test_multiple_patterns_supported_at_once():
    jira_pattern = re.compile(r"\bJIRA-\d+\b")
    proj_pattern = re.compile(r"\bPROJ-\d+\b")
    pieces = [(1, "JIRA-7 and PROJ-8 both mentioned")]
    result = find_ticket_ids(pieces, [jira_pattern, proj_pattern])
    assert result == [
        {"ticket_id": "JIRA-7", "count": 1, "first_raw_id": 1},
        {"ticket_id": "PROJ-8", "count": 1, "first_raw_id": 1},
    ]


def test_word_boundary_pattern_rejects_embedded_token():
    # "SUBPROJ-123X" has no separator on either side, so a \b-anchored
    # pattern must not carve "PROJ-123" out of the middle of it.
    pieces = [(1, "see SUBPROJ-123X in the logs")]
    result = find_ticket_ids(pieces, [PATTERN])
    assert result == []
```

- [ ] **Step 3: Run tests to verify they fail**

From `llm-traffic-lab/attribution`, run:

```
.venv\Scripts\python.exe -m pytest workers/tests/test_ticket_id.py -v
```

Expected: collection error / `ModuleNotFoundError: No module named 'workers.ticket_id'` (the module doesn't exist yet). All 9 tests fail or error out.

- [ ] **Step 4: Implement `find_ticket_ids`**

Create `llm-traffic-lab/attribution/workers/ticket_id.py`:

```python
"""Pure regex matcher for ticket-ID correlation (plan item #2).

No DB access, no session/orchestration concepts — see
docs/specs/02-ticket-correlation.md for the full contract and for what is
deliberately deferred to a future orchestrator.
"""


def find_ticket_ids(pieces, patterns):
    """Match ticket-key patterns against caller-supplied conversation pieces.

    pieces: list of (raw_id: int, text: str) — not required to be sorted.
        `raw_id` is the caller-supplied `raw_data.id` this piece of text came
        from. It's an opaque row identifier, not an ordinal/turn-position —
        the worker only uses it as a sortable, comparable value.
    patterns: list of pre-compiled re.Pattern objects.

    Returns a list of {"ticket_id", "count", "first_raw_id"} dicts,
    sorted ascending by first_raw_id. `count` is the number of distinct
    pieces (turns) the ticket appeared in, not raw regex-match occurrences.
    `ticket_id` is uppercased for grouping/dedup.
    """
    seen = {}

    for raw_id, text in pieces:
        matched_this_piece = []
        for pattern in patterns:
            for match in pattern.finditer(text):
                ticket_id = match.group(0).upper()
                if ticket_id not in matched_this_piece:
                    matched_this_piece.append(ticket_id)

        for ticket_id in matched_this_piece:
            if ticket_id not in seen:
                seen[ticket_id] = {"count": 0, "first_raw_id": raw_id}
            seen[ticket_id]["count"] += 1
            if raw_id < seen[ticket_id]["first_raw_id"]:
                seen[ticket_id]["first_raw_id"] = raw_id

    results = [
        {
            "ticket_id": ticket_id,
            "count": data["count"],
            "first_raw_id": data["first_raw_id"],
        }
        for ticket_id, data in seen.items()
    ]
    results.sort(key=lambda entry: entry["first_raw_id"])
    return results
```

- [ ] **Step 5: Run tests to verify they pass**

From `llm-traffic-lab/attribution`, run:

```
.venv\Scripts\python.exe -m pytest workers/tests/test_ticket_id.py -v
```

Expected: all 9 tests `PASS`.

- [ ] **Step 6: Commit**

```bash
git add llm-traffic-lab/attribution/workers/__init__.py llm-traffic-lab/attribution/workers/ticket_id.py llm-traffic-lab/attribution/workers/tests/__init__.py llm-traffic-lab/attribution/workers/tests/test_ticket_id.py
git commit -m "feat(attribution): add pure ticket-ID regex worker with tests"
```

Note: add these exact paths only — do not use `git add -A` or `git add .`. There are unrelated pending doc-reorg changes in the working tree that must not be swept into this commit.

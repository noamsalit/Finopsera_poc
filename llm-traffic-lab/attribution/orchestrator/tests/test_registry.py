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

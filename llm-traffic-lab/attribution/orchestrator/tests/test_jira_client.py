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

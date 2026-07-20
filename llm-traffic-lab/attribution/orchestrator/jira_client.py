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

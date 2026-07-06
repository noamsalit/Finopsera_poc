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

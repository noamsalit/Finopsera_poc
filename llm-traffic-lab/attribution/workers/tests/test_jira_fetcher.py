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

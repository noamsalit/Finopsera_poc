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
        # "In Progress" alone was too narrow to be a useful default: on a board
        # where work is picked up straight from the backlog, every open ticket
        # sits in "To Do", the shortlist comes back empty, and correlate()
        # short-circuits to [] -- so the feature silently does nothing rather
        # than failing visibly. Verified against the live instance: assignee +
        # "In Progress" returned 0 candidates, assignee + "To Do" returned 13.
        # Override via JIRA_STATUSES.
        statuses = [s.strip() for s in
                    os.environ.get("JIRA_STATUSES", "To Do,In Progress").split(",")]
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

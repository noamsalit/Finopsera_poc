import re

from workers.ticket_id import find_ticket_ids

# A generic ticket-key pattern used by most tests: one uppercase letter,
# 1-9 more uppercase-letter-or-digit characters, a hyphen, then digits.
# Anchored with \b on both ends so it doesn't match inside a larger token.
PATTERN = re.compile(r"\b[A-Z][A-Z0-9]{1,9}-\d+\b", re.IGNORECASE)


def test_single_match_single_turn():
    pieces = [(1, "Let's fix PROJ-123 today.")]
    result = find_ticket_ids(pieces, [PATTERN])
    assert result == [{"ticket_id": "PROJ-123", "count": 1, "first_turn_index": 1}]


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
    assert result == [{"ticket_id": "PROJ-123", "count": 2, "first_turn_index": 1}]


def test_count_is_distinct_turns_not_raw_occurrences():
    pieces = [(1, "PROJ-123 PROJ-123 PROJ-123 all in one turn")]
    result = find_ticket_ids(pieces, [PATTERN])
    assert result == [{"ticket_id": "PROJ-123", "count": 1, "first_turn_index": 1}]


def test_multiple_distinct_tickets_sorted_by_first_turn_index():
    pieces = [
        (3, "mentions JIRA-42 here"),
        (1, "starts with PROJ-9"),
        (5, "JIRA-42 again"),
    ]
    result = find_ticket_ids(pieces, [PATTERN])
    assert result == [
        {"ticket_id": "PROJ-9", "count": 1, "first_turn_index": 1},
        {"ticket_id": "JIRA-42", "count": 2, "first_turn_index": 3},
    ]


def test_first_turn_index_correct_with_out_of_order_pieces():
    pieces = [(10, "PROJ-1 mentioned late"), (2, "PROJ-1 mentioned early")]
    result = find_ticket_ids(pieces, [PATTERN])
    assert result == [{"ticket_id": "PROJ-1", "count": 2, "first_turn_index": 2}]


def test_multiple_patterns_supported_at_once():
    jira_pattern = re.compile(r"\bJIRA-\d+\b")
    proj_pattern = re.compile(r"\bPROJ-\d+\b")
    pieces = [(1, "JIRA-7 and PROJ-8 both mentioned")]
    result = find_ticket_ids(pieces, [jira_pattern, proj_pattern])
    assert result == [
        {"ticket_id": "JIRA-7", "count": 1, "first_turn_index": 1},
        {"ticket_id": "PROJ-8", "count": 1, "first_turn_index": 1},
    ]


def test_word_boundary_pattern_rejects_embedded_token():
    # "SUBPROJ-123X" has no separator on either side, so a \b-anchored
    # pattern must not carve "PROJ-123" out of the middle of it.
    pieces = [(1, "see SUBPROJ-123X in the logs")]
    result = find_ticket_ids(pieces, [PATTERN])
    assert result == []

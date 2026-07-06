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


def test_multiple_pieces_joined_in_order_with_blank_line_separator():
    client = FakeClient([0.1, 0.2])
    correlator = TicketCorrelator(client)

    correlator.correlate(
        [(1, "first turn text"), (2, "second turn text"), (3, "third turn text")],
        CANDIDATES,
    )

    prompt = client.messages.last_call_kwargs["messages"][0]["content"]
    assert "first turn text\n\nsecond turn text\n\nthird turn text" in prompt


def test_pieces_order_preserved_regardless_of_raw_id_values():
    client = FakeClient([0.1, 0.2])
    correlator = TicketCorrelator(client)

    correlator.correlate(
        [(99, "later raw_id but listed first"), (2, "earlier raw_id but listed second")],
        CANDIDATES,
    )

    prompt = client.messages.last_call_kwargs["messages"][0]["content"]
    first_index = prompt.index("later raw_id but listed first")
    second_index = prompt.index("earlier raw_id but listed second")
    assert first_index < second_index


def test_empty_pieces_with_nonempty_candidates_still_calls_client():
    client = FakeClient([0.1, 0.2])
    correlator = TicketCorrelator(client)

    result = correlator.correlate([], CANDIDATES)

    assert client.messages.last_call_kwargs is not None
    assert len(result) == 2


def test_empty_string_piece_text_does_not_break_prompt_building():
    client = FakeClient([0.1, 0.2])
    correlator = TicketCorrelator(client)

    result = correlator.correlate([(1, ""), (2, "actual content")], CANDIDATES)

    prompt = client.messages.last_call_kwargs["messages"][0]["content"]
    assert "actual content" in prompt
    assert len(result) == 2

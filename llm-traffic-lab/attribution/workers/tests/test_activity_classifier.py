import pydantic
import pytest

from workers.activity_classifier import (
    ActivityBucket,
    ActivityClassifier,
    ClassificationResult,
)


class _FakeResponse:
    def __init__(self, parsed_output):
        self.parsed_output = parsed_output


class FakeMessages:
    def __init__(self, parsed_output):
        self._parsed_output = parsed_output
        self.last_call_kwargs = None

    def parse(self, **kwargs):
        self.last_call_kwargs = kwargs
        return _FakeResponse(self._parsed_output)


class FakeClient:
    def __init__(self, parsed_output):
        self.messages = FakeMessages(parsed_output)


class RaisingMessages:
    def parse(self, **kwargs):
        raise RuntimeError("API call failed")


class RaisingClient:
    def __init__(self):
        self.messages = RaisingMessages()


def _result_with(overrides: dict) -> ClassificationResult:
    """Build a ClassificationResult covering all 7 buckets, defaulting
    every bucket to 0.1 confidence except the ones in `overrides`."""
    values = {bucket.value: overrides.get(bucket, 0.1) for bucket in ActivityBucket}
    return ClassificationResult(**values)


def test_returns_all_seven_buckets_sorted_descending_by_confidence():
    parsed = _result_with({
        ActivityBucket.DEVELOPMENT: 0.7,
        ActivityBucket.DEBUGGING: 0.6,
        ActivityBucket.RESEARCH: 0.2,
    })
    classifier = ActivityClassifier(FakeClient(parsed))

    result = classifier.classify("", [(1, "fixed the null pointer bug")])

    assert len(result) == 7
    confidences = [entry["confidence"] for entry in result]
    assert confidences == sorted(confidences, reverse=True)
    assert result[0] == {"bucket": "development", "confidence": 0.7}
    assert result[1] == {"bucket": "debugging", "confidence": 0.6}


def test_confidences_are_independent_not_normalized():
    parsed = _result_with({
        ActivityBucket.DEVELOPMENT: 0.8,
        ActivityBucket.DEBUGGING: 0.8,
    })
    classifier = ActivityClassifier(FakeClient(parsed))

    result = classifier.classify("", [(1, "some text")])

    by_bucket = {entry["bucket"]: entry["confidence"] for entry in result}
    assert by_bucket["development"] == 0.8
    assert by_bucket["debugging"] == 0.8


def test_prompt_includes_context_when_provided():
    client = FakeClient(_result_with({}))
    classifier = ActivityClassifier(client)

    classifier.classify(
        "earlier the user set up a Postgres schema",
        [(5, "now writing the loader")],
    )

    prompt = client.messages.last_call_kwargs["messages"][0]["content"]
    assert "earlier the user set up a Postgres schema" in prompt
    assert "now writing the loader" in prompt


def test_prompt_omits_context_section_when_empty():
    client = FakeClient(_result_with({}))
    classifier = ActivityClassifier(client)

    classifier.classify("", [(1, "full conversation text")])

    prompt = client.messages.last_call_kwargs["messages"][0]["content"]
    assert "Context (summary of earlier turns):" not in prompt


def test_uses_opus_model_and_structured_output_format():
    client = FakeClient(_result_with({}))
    classifier = ActivityClassifier(client)

    classifier.classify("", [(1, "text")])

    kwargs = client.messages.last_call_kwargs
    assert kwargs["model"] == "claude-opus-4-8"
    assert kwargs["output_format"] is ClassificationResult


def test_propagates_client_errors_without_retry():
    classifier = ActivityClassifier(RaisingClient())

    with pytest.raises(RuntimeError, match="API call failed"):
        classifier.classify("", [(1, "text")])


def test_classification_result_requires_all_seven_buckets():
    incomplete = {
        bucket.value: 0.1
        for bucket in ActivityBucket
        if bucket != ActivityBucket.UNCLASSIFIED
    }
    with pytest.raises(pydantic.ValidationError):
        ClassificationResult(**incomplete)


def test_raises_clear_error_when_parsed_output_is_none():
    client = FakeClient(None)
    classifier = ActivityClassifier(client)

    with pytest.raises(ValueError, match="parsed output"):
        classifier.classify("", [(1, "text")])

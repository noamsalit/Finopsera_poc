"""LLM-based activity-classification worker (plan item #3).

Scores a conversation's activity against a fixed bucket taxonomy by
calling an injected Anthropic client with structured output. No DB access,
no env-var reading, no session/orchestration concepts — see
docs/specs/03-activity-classification.md for the full contract and for
what is deliberately deferred to a future orchestrator.
"""

from enum import Enum
from typing import Any

from pydantic import BaseModel, Field


class ActivityBucket(str, Enum):
    RESEARCH = "research"
    DEVELOPMENT = "development"
    DEBUGGING = "debugging"
    PLANNING_DESIGN = "planning_design"
    OPERATIONS = "operations"
    ADMINISTRATION = "administration"
    UNCLASSIFIED = "unclassified"


BUCKET_DESCRIPTIONS = {
    ActivityBucket.RESEARCH: (
        "Reading docs/code, web search, exploring an unfamiliar codebase, "
        "or evaluating technologies/tools/platforms (databases, security "
        "products, CLI tools, etc.). Edits (notes, summaries, small "
        "exploratory changes) don't rule this out - judge from context "
        "whether the edit serves exploration vs. building/fixing something."
    ),
    ActivityBucket.DEVELOPMENT: (
        "Writing/editing code, building a feature, implementation work."
    ),
    ActivityBucket.DEBUGGING: (
        "Investigating a failure - stack traces, bisecting, iterating on "
        "a fix for something broken."
    ),
    ActivityBucket.PLANNING_DESIGN: (
        "Brainstorming, writing specs/architecture docs, design discussion "
        "before code exists."
    ),
    ActivityBucket.OPERATIONS: (
        "Git ops (branch/PR/merge), ticketing-system ops, deploy/infra tasks."
    ),
    ActivityBucket.ADMINISTRATION: (
        "Email, calendar, scheduling, non-technical comms."
    ),
    ActivityBucket.UNCLASSIFIED: (
        "Doesn't fit any other bucket, or the model isn't confident enough "
        "to pick one."
    ),
}


class ClassificationResult(BaseModel):
    research: float = Field(ge=0.0, le=1.0)
    development: float = Field(ge=0.0, le=1.0)
    debugging: float = Field(ge=0.0, le=1.0)
    planning_design: float = Field(ge=0.0, le=1.0)
    operations: float = Field(ge=0.0, le=1.0)
    administration: float = Field(ge=0.0, le=1.0)
    unclassified: float = Field(ge=0.0, le=1.0)


class ActivityClassifier:
    """Scores conversation activity against the ActivityBucket taxonomy.

    The Anthropic client is injected by the caller (the orchestrator) -
    this class never reads env vars or constructs its own client.
    """

    def __init__(self, client: Any):
        self.client = client

    def classify(self, context: str, pieces: list[tuple[int, str]]) -> list[dict]:
        prompt = self._build_prompt(context, pieces)
        response = self.client.messages.parse(
            model="claude-opus-4-8",
            max_tokens=4096,
            thinking={"type": "adaptive"},
            messages=[{"role": "user", "content": prompt}],
            output_format=ClassificationResult,
        )
        result = response.parsed_output
        if result is None:
            raise ValueError(
                "classification response had no parsed output (refusal or parse failure)"
            )
        classifications = [
            {"bucket": bucket.value, "confidence": getattr(result, bucket.value)}
            for bucket in ActivityBucket
        ]
        classifications.sort(key=lambda entry: entry["confidence"], reverse=True)
        return classifications

    def _build_prompt(self, context: str, pieces: list[tuple[int, str]]) -> str:
        bucket_lines = "\n".join(
            f"- {bucket.value}: {BUCKET_DESCRIPTIONS[bucket]}"
            for bucket in ActivityBucket
        )
        turns_text = "\n\n".join(text for _, text in pieces)
        context_section = (
            f"Context (summary of earlier turns):\n{context}\n\n" if context else ""
        )
        return (
            "Classify the following conversation activity against these "
            "buckets. Give each bucket an independent confidence score "
            "from 0.0 to 1.0 - scores are independent votes, not a "
            "distribution, so multiple buckets can score high at once and "
            "they do not need to sum to 1.\n\n"
            f"{bucket_lines}\n\n"
            f"{context_section}"
            f"Conversation:\n{turns_text}"
        )

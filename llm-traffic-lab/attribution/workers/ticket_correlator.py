"""LLM-based ticket-correlation worker (plan item #4, second half).

Scores candidate Jira tickets against a conversation by calling an
injected Anthropic client with structured output. No DB access, no
env-var reading, no session/orchestration concepts, no knowledge of
Jira/JQL - see docs/specs/04-jira-notion-correlation.md for the full
contract and for what is deliberately deferred to a future orchestrator.
"""

from pydantic import Field, create_model


class TicketCorrelator:
    """Scores conversation activity against a caller-supplied ticket shortlist.

    The Anthropic client is injected by the caller (the orchestrator) -
    this class never reads env vars or constructs its own client. The
    candidate list is exactly what JiraFetcher.fetch_candidates returns -
    this worker has no knowledge of Jira, JQL, or how the shortlist was
    built.
    """

    def __init__(self, client):
        self.client = client

    def correlate(self, pieces: list[tuple[int, str]], candidates: list[dict]) -> list[dict]:
        if not candidates:
            return []

        field_names = [self._field_name(i) for i in range(len(candidates))]
        result_model = self._build_result_model(field_names)
        prompt = self._build_prompt(pieces, candidates, field_names)

        response = self.client.messages.parse(
            model="claude-opus-4-8",
            max_tokens=4096,
            thinking={"type": "adaptive"},
            messages=[{"role": "user", "content": prompt}],
            output_format=result_model,
        )
        result = response.parsed_output
        if result is None:
            raise ValueError(
                "correlation response had no parsed output (refusal or parse failure)"
            )

        correlations = [
            {"ticket_id": candidate["ticket_id"], "confidence": getattr(result, field_name)}
            for candidate, field_name in zip(candidates, field_names)
        ]
        correlations.sort(key=lambda entry: entry["confidence"], reverse=True)
        return correlations

    @staticmethod
    def _field_name(index: int) -> str:
        return f"ticket_{index}"

    @staticmethod
    def _build_result_model(field_names: list[str]):
        fields = {name: (float, Field(ge=0.0, le=1.0)) for name in field_names}
        return create_model("TicketCorrelationResult", **fields)

    def _build_prompt(self, pieces: list[tuple[int, str]], candidates: list[dict], field_names: list[str]) -> str:
        candidate_lines = "\n".join(
            f'- {field_name} ({candidate["ticket_id"]}): "{candidate["title"]}" - {candidate["description"]}'
            for field_name, candidate in zip(field_names, candidates)
        )
        turns_text = "\n\n".join(text for _, text in pieces)
        return (
            "Score each candidate ticket's likelihood of being what this "
            "conversation relates to. Give each an independent confidence "
            "score from 0.0 to 1.0 - scores are independent votes, not a "
            "distribution, so multiple candidates can score high at once "
            "and they do not need to sum to 1. Respond using the exact "
            "field name shown for each candidate.\n\n"
            f"Candidates:\n{candidate_lines}\n\n"
            f"Conversation:\n{turns_text}"
        )

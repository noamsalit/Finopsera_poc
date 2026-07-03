"""Pure regex matcher for ticket-ID correlation (plan item #2).

No DB access, no session/orchestration concepts — see
docs/specs/02-ticket-correlation.md for the full contract and for what is
deliberately deferred to a future orchestrator.
"""


def find_ticket_ids(pieces, patterns):
    """Match ticket-key patterns against caller-supplied conversation pieces.

    pieces: list of (turn_index: int, text: str) — not required to be sorted.
    patterns: list of pre-compiled re.Pattern objects.

    Returns a list of {"ticket_id", "count", "first_turn_index"} dicts,
    sorted ascending by first_turn_index. `count` is the number of distinct
    pieces (turns) the ticket appeared in, not raw regex-match occurrences.
    `ticket_id` is uppercased for grouping/dedup.
    """
    seen = {}

    for turn_index, text in pieces:
        matched_this_piece = []
        for pattern in patterns:
            for match in pattern.finditer(text):
                ticket_id = match.group(0).upper()
                if ticket_id not in matched_this_piece:
                    matched_this_piece.append(ticket_id)

        for ticket_id in matched_this_piece:
            if ticket_id not in seen:
                seen[ticket_id] = {"count": 0, "first_turn_index": turn_index}
            seen[ticket_id]["count"] += 1
            if turn_index < seen[ticket_id]["first_turn_index"]:
                seen[ticket_id]["first_turn_index"] = turn_index

    results = [
        {
            "ticket_id": ticket_id,
            "count": data["count"],
            "first_turn_index": data["first_turn_index"],
        }
        for ticket_id, data in seen.items()
    ]
    results.sort(key=lambda entry: entry["first_turn_index"])
    return results

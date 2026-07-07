"""Tool-use fingerprint worker (plan item #6, LLM-free activity signal).

Pure function, no I/O, no injected client - see
docs/specs/06-tool-use-fingerprint.md for the full contract and for what
is deliberately deferred to a future orchestrator.
"""

from workers.activity_classifier import ActivityBucket

NAME_TO_BUCKET = {
    "Read": ActivityBucket.RESEARCH,
    "Grep": ActivityBucket.RESEARCH,
    "Glob": ActivityBucket.RESEARCH,
    "WebSearch": ActivityBucket.RESEARCH,
    "WebFetch": ActivityBucket.RESEARCH,
    "Write": ActivityBucket.DEVELOPMENT,
    "Edit": ActivityBucket.DEVELOPMENT,
    "NotebookEdit": ActivityBucket.DEVELOPMENT,
}

SHELL_TOOL_NAMES = ("Bash", "PowerShell")
OPERATIONS_COMMAND_WORDS = ("git", "gh")
GMAIL_TOOL_PREFIX = "mcp__claude_ai_Gmail__"


def fingerprint_tool_use(tool_calls: list[dict]) -> list[dict]:
    counts = {bucket: 0 for bucket in ActivityBucket}
    for tool_call in tool_calls:
        counts[_categorize(tool_call)] += 1

    total = len(tool_calls)
    if total == 0:
        counts[ActivityBucket.UNCLASSIFIED] = 1
        total = 1

    scores = [
        {"bucket": bucket.value, "confidence": count / total}
        for bucket, count in counts.items()
    ]
    scores.sort(key=lambda entry: entry["confidence"], reverse=True)
    return scores


def _categorize(tool_call: dict) -> ActivityBucket:
    name = tool_call.get("name")
    if name in NAME_TO_BUCKET:
        return NAME_TO_BUCKET[name]
    if name in SHELL_TOOL_NAMES:
        command = (tool_call.get("input") or {}).get("command", "")
        return (
            ActivityBucket.OPERATIONS
            if _is_operations_command(command)
            else ActivityBucket.DEVELOPMENT
        )
    if name and name.startswith(GMAIL_TOOL_PREFIX):
        return ActivityBucket.ADMINISTRATION
    return ActivityBucket.UNCLASSIFIED


def _is_operations_command(command: str) -> bool:
    stripped = command.strip()
    if not stripped:
        return False
    first_word = stripped.split(maxsplit=1)[0]
    return first_word in OPERATIONS_COMMAND_WORDS

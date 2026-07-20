"""Turns a newly-landed raw_id into what each worker's pieces/tool_calls
contract needs, using session_messages.first_seen_raw_id to isolate
exactly this turn's new content -- no session-history replay. See
docs/superpowers/specs/2026-07-20-orchestrator-design.md
("Piece/Tool-Call Extraction")."""


def _extract_text(content_blocks: list) -> str:
    return "\n".join(
        block["text"] for block in content_blocks
        if isinstance(block, dict) and block.get("type") == "text"
    )


def fetch_turn_context(cur, raw_id: int):
    cur.execute(
        """select sm.session_id, sm.role, sm.content
           from session_messages sm
           where sm.first_seen_raw_id = %s
           order by sm.position""",
        (raw_id,),
    )
    rows = cur.fetchall()

    cur.execute("select session_id from raw_data where id = %s", (raw_id,))
    raw_row = cur.fetchone()
    session_id = raw_row[0] if raw_row else (rows[0][0] if rows else None)

    text_parts = []
    tool_calls = []
    for _, _role, content in rows:
        blocks = content.get("content") if isinstance(content, dict) else None
        if not isinstance(blocks, list):
            continue
        text = _extract_text(blocks)
        if text:
            text_parts.append(text)
        for block in blocks:
            if isinstance(block, dict) and block.get("type") == "tool_use":
                tool_calls.append({"name": block.get("name"), "input": block.get("input")})

    pieces = [(raw_id, "\n\n".join(text_parts))] if text_parts else []
    return session_id, pieces, tool_calls

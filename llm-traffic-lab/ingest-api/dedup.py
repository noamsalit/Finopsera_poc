"""Per-session dedup mechanism for system[] chunks, tools[] versions,
and the append-only message log. See
docs/superpowers/specs/2026-07-19-raw-data-dedup-design.md."""
from __future__ import annotations

from psycopg.types.json import Jsonb

import hashing


def upsert_system_chunks(cur, session_id: str, raw_id: int, system_chunks: list) -> None:
    """system_chunks: list of already KEEP/NICE-trimmed {"type", "text"}
    dicts (see models.parse_record), one per position in the original
    system[] array -- position IS the identity (chunk_slot), per the
    design's Edge Cases. For each: reuse the value row if this exact
    content was already seen at this slot for this session, otherwise
    insert a new one; always record a per-turn ref."""
    for slot, chunk in enumerate(system_chunks):
        h = hashing.content_hash(chunk)
        cur.execute(
            """
            insert into session_system_chunks
              (session_id, chunk_slot, content_hash, content, first_seen_raw_id)
            values (%s, %s, %s, %s, %s)
            on conflict (session_id, chunk_slot, content_hash) do nothing
            """,
            (session_id, slot, h, Jsonb(chunk), raw_id),
        )
        cur.execute(
            """
            insert into raw_data_system_refs (raw_id, session_id, chunk_slot, content_hash)
            values (%s, %s, %s, %s)
            on conflict (raw_id, chunk_slot) do nothing
            """,
            (raw_id, session_id, slot, h),
        )


def upsert_tool_versions(cur, session_id: str, raw_id: int, tools: list) -> None:
    """tools: list of already-trimmed {"name", "description"} dicts.
    Identity is `name`, not array position -- tools are documented to be
    reorderable between turns without semantic change."""
    for tool in tools:
        name = tool.get("name")
        if not name:
            continue
        h = hashing.content_hash(tool)
        cur.execute(
            """
            insert into session_tool_versions
              (session_id, tool_name, content_hash, content, first_seen_raw_id)
            values (%s, %s, %s, %s, %s)
            on conflict (session_id, tool_name, content_hash) do nothing
            """,
            (session_id, name, h, Jsonb(tool), raw_id),
        )
        cur.execute(
            """
            insert into raw_data_tool_refs (raw_id, session_id, tool_name, content_hash)
            values (%s, %s, %s, %s)
            on conflict (raw_id, tool_name) do nothing
            """,
            (raw_id, session_id, name, h),
        )


def append_messages(cur, session_id: str, raw_id: int, incoming_messages: list):
    """incoming_messages: this turn's full resent history, already
    KEEP/NICE-trimmed (see models.parse_record). Finds the longest
    prefix of `incoming_messages` that matches what's already stored
    for this session (by content hash, in position order), appends
    whatever's new beyond that point, and returns
    (last_matched_or_appended_position, divergence_detected).

    divergence_detected is True when the match stops short WITHIN the
    overlapping range -- i.e. some position both `stored` and
    `incoming_messages` actually cover disagrees (e.g. a /compact
    replaced the history wholesale). This is deliberately NOT the same
    as "incoming is shorter than stored": a redelivery-repair call (see
    store.py's dedup_complete gating) legitimately resends only the
    REQUEST-side history, which is one message shorter than what's
    already stored once a prior attempt's response was committed --
    that must NOT be flagged as divergence, or every repair would
    falsely null out the turn's positions. Divergence is real only when
    the match stops before the end of *both* lists it could have
    reached. When True, the caller must NOT treat the returned position
    (None) as usable for reconstruction; this turn's messages should be
    stored degraded/inline instead (see store.py) rather than
    corrupting this append-only log."""
    cur.execute(
        "select position, content_hash from session_messages where session_id=%s order by position",
        (session_id,),
    )
    stored = cur.fetchall()

    incoming_hashes = [hashing.content_hash(m) for m in incoming_messages]

    match_len = 0
    for i in range(min(len(stored), len(incoming_hashes))):
        if stored[i][1] != incoming_hashes[i]:
            break
        match_len += 1

    if match_len < len(stored) and match_len < len(incoming_hashes):
        return None, True

    if not incoming_messages:
        return (stored[-1][0] if stored else None), False

    next_position = stored[-1][0] + 1 if stored else 0
    last_position = stored[match_len - 1][0] if match_len > 0 else None
    for i in range(match_len, len(incoming_messages)):
        msg = incoming_messages[i]
        # `last_position` advances unconditionally here, regardless of
        # whether the INSERT below actually wrote a new row or the
        # `on conflict ... do nothing` silently no-opped it. That's only
        # safe because Task 8's per-session advisory lock guarantees no
        # other turn for this session can be racing this same
        # read-modify-write concurrently -- the lock is the actual
        # correctness guarantee, not this function's own bookkeeping.
        # Do not weaken/remove the lock without revisiting this.
        cur.execute(
            """
            insert into session_messages (session_id, position, role, content, content_hash, first_seen_raw_id)
            values (%s, %s, %s, %s, %s, %s)
            on conflict (session_id, position) do nothing
            """,
            (session_id, next_position, msg.get("role"), Jsonb(msg), incoming_hashes[i], raw_id),
        )
        last_position = next_position
        next_position += 1

    return last_position, False


def append_response_message(cur, session_id: str, raw_id: int, history_upto_pos, response_content: list) -> int:
    """Appends the turn's own response as the next message
    (role=assistant), using the response itself as the source of truth
    rather than waiting for a hypothetical next turn to resend it."""
    position = (history_upto_pos + 1) if history_upto_pos is not None else 0
    msg = {"role": "assistant", "content": response_content}
    h = hashing.content_hash(msg)
    cur.execute(
        """
        insert into session_messages (session_id, position, role, content, content_hash, first_seen_raw_id)
        values (%s, %s, %s, %s, %s, %s)
        on conflict (session_id, position) do nothing
        """,
        (session_id, position, "assistant", Jsonb(msg), h, raw_id),
    )
    return position

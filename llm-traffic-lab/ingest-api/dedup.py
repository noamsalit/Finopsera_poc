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

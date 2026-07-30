"""Re-run message dedup over historical turns that were stored inline.

Deterministic and local: re-hashes stored messages and writes session_messages
rows. No LLM, no network, no quota.

Why these turns are inline in the first place: session_messages used to be
keyed on (session_id, position) alone, but one session_id covers many
independent conversations -- Claude Code's sub-agents inherit the session
header. The main thread claimed the positions and every sub-agent turn
mismatched at position 0, was misread as "history divergence", and got dumped
into raw_data.data. Now that dedup is scoped by agent_id (007_agent_id.sql),
those turns can be appended into their own per-agent position sequence.

Two stored shapes, handled differently:
  * verbatim ({request, response})  -- pre-dedup-cutover. Messages are RAW, so
    they must go through models.parse_record/trim_content_blocks exactly as
    live ingest does. Skipping the trim would produce hashes that never match
    a future turn's resent history, recreating permanent divergence.
  * inline fallback ({system_chunks, tools, messages, response_content}) --
    already trimmed by the ingest path that wrote it; used as-is.

raw_data.data is deliberately NOT cleared afterwards. It is the only copy of
this content, and clearing it to reclaim space is a separate, reversible-only-
by-restore decision -- not something a reprocessing script should do silently.

Run:  python -m loader.rededup [--limit N] [--dry-run]
"""
from __future__ import annotations

import argparse
import os
import sys

import psycopg

sys.path.insert(0, "/app")

import dedup  # noqa: E402
import models  # noqa: E402
import sse_reconstruct  # noqa: E402

TARGETS = """
    select r.id, r.session_id, r.agent_id
    from raw_data r
    where r.data is not null
      and r.session_id is not null
      and split_part(r.path, '?', 1) = '/v1/messages'
    order by r.id
"""


def shape(data):
    """-> (system_chunks, tools, messages, response_content) or None."""
    if not isinstance(data, dict):
        return None
    if "messages" in data and "response_content" in data:
        return (data.get("system_chunks") or [], data.get("tools") or [],
                data.get("messages") or [], data.get("response_content") or [])
    if "request" in data:
        parsed = models.parse_record(data, log_fn=lambda *a, **k: None)
        reconstructed = sse_reconstruct.reconstruct_response(data.get("response") or {})
        response_content = models.trim_content_blocks(reconstructed.get("content") or [])
        return (parsed["system_chunks"], parsed["tools"], parsed["messages"], response_content)
    return None


def run(dsn, limit=None, dry_run=False):
    counts = {"scanned": 0, "appended": 0, "diverged": 0, "unparseable": 0, "errors": 0}
    with psycopg.connect(dsn) as conn:
        with conn.cursor() as cur:
            cur.execute(TARGETS)
            rows = cur.fetchall()
        if limit:
            rows = rows[:limit]
        print(f"{len(rows)} turns to reprocess", flush=True)

        for n, (raw_id, session_id, agent_id) in enumerate(rows, 1):
            counts["scanned"] += 1
            with conn.cursor() as cur:
                cur.execute("select data from raw_data where id=%s", (raw_id,))
                row = cur.fetchone()
            parts = shape(row[0] if row else None)
            if parts is None:
                counts["unparseable"] += 1
                continue
            system_chunks, tools, messages, response_content = parts
            # Mirror store.ingest()'s exclusion. This script calls
            # run_dedup_for_turn directly, so without this it re-pollutes the
            # log with the very side-channel calls the ingest path now keeps
            # out -- which is exactly what happened: deleting the polluted rows
            # and re-running reproduced byte-identical counts, because the
            # rerun put them straight back.
            if dedup.is_side_channel_call(messages):
                counts["side_channel_skipped"] = counts.get("side_channel_skipped", 0) + 1
                continue
            if dry_run:
                continue
            try:
                result = dedup.run_dedup_for_turn(
                    conn, session_id, agent_id, raw_id,
                    system_chunks, tools, messages, response_content,
                    log_fn=lambda sev, msg: None,
                )
                if result["divergence_detected"] or result["response_msg_pos"] is None:
                    counts["diverged"] += 1
                else:
                    counts["appended"] += 1
            except Exception:
                # run_dedup_for_turn owns its own transaction; a failure here
                # leaves this connection usable, so keep going rather than
                # aborting the whole backlog for one bad turn.
                counts["errors"] += 1
            if n % 500 == 0:
                print(f"  {n}/{len(rows)} — {counts['appended']} appended, "
                      f"{counts['diverged']} still diverged, {counts['errors']} errors", flush=True)
    return counts


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--limit", type=int)
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--dsn", default=os.environ.get("FINOPS_DSN"))
    args = ap.parse_args()
    print(run(args.dsn, args.limit, args.dry_run))

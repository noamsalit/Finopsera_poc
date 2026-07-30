"""Backfill worker findings over historical turns.

Unlike backfill_counters.py, this does not merely re-parse stored data --
classification has to be COMPUTED. That splits the job in two:

* tool_use_fingerprint is a pure function, no LLM, no cost. Backfilled over
  every turn.
* activity_classifier_llm costs one `claude` CLI subprocess per turn (~15s)
  and burns subscription quota, so it is sampled (--llm-limit), not run over
  all 6.5k turns.

The orchestrator only ever reads session_messages, which exists for just 84
turns. Content for the rest lives in two other shapes, so this script
extracts from all three:

  1. session_messages rows            (post-cutover, cleanly deduped)
  2. raw_data.data verbatim record    (pre-cutover: {request, response})
  3. raw_data.data inline fallback    ({system_chunks, tools, messages,
                                        response_content})

Run:  python -m loader.backfill_findings [--llm-limit N] [--dry-run]
"""
from __future__ import annotations

import argparse
import os
import sys

import psycopg
from psycopg.types.json import Jsonb

sys.path.insert(0, "/app")  # ingest-api modules live at the image root

import sse_reconstruct  # noqa: E402
from workers.tool_use_fingerprint import fingerprint_tool_use  # noqa: E402


MAX_TEXT_CHARS = 30000


def _blocks_of(msg):
    if not isinstance(msg, dict):
        return []
    c = msg.get("content")
    return c if isinstance(c, list) else []


def _split(blocks):
    """-> (text, tool_calls) from a list of content blocks."""
    text, tools = [], []
    for b in blocks:
        if not isinstance(b, dict):
            continue
        if b.get("type") == "text" and b.get("text"):
            text.append(b["text"])
        elif b.get("type") == "tool_use":
            tools.append({"name": b.get("name"), "input": b.get("input")})
    return text, tools


def extract(cur, raw_id, data):
    """Returns (pieces, tool_calls) for a turn, from whichever of the three
    shapes this turn actually stored."""
    text, tools = [], []

    # Shape 1: deduped session_messages (only ~84 turns have these)
    cur.execute("select content from session_messages where first_seen_raw_id=%s order by position",
                (raw_id,))
    for (content,) in cur.fetchall():
        t, tc = _split(_blocks_of(content))
        text += t
        tools += tc

    if not text and not tools and isinstance(data, dict):
        if "request" in data:
            # Shape 2: verbatim capture. The turn's OWN tool calls are in its
            # response; reconstruct_response handles streamed and non-streamed.
            body = (data.get("request") or {}).get("body") or {}
            msgs = body.get("messages") or []
            if msgs:
                t, tc = _split(_blocks_of(msgs[-1]))
                text += t
                tools += tc
            try:
                resp = sse_reconstruct.reconstruct_response(data.get("response") or {})
                t, tc = _split(resp.get("content") or [])
                text += t
                tools += tc
            except Exception:
                pass
        elif "messages" in data:
            # Shape 3: inline fallback
            msgs = data.get("messages") or []
            if msgs:
                t, tc = _split(_blocks_of(msgs[-1]))
                text += t
                tools += tc
            t, tc = _split(data.get("response_content") or [])
            text += t
            tools += tc

    joined = "\n\n".join(text)
    # Cap the text handed to the LLM classifier. Historical turns are not
    # per-turn deltas -- a pre-cutover verbatim record carries the whole
    # replayed conversation, up to ~395k chars (~100k tokens) for a single
    # raw_id. At that size the CLI returns nothing parseable and the worker
    # raises "no parsed output", which is what 27 of the failures in the
    # second backfill pass were. Verified on one such turn: the full text
    # fails, while 8k and 30k both succeed AND agree (planning_design 0.92 /
    # 0.95) -- so the activity signal is stable well below the cap and
    # nothing meaningful is lost by truncating.
    if len(joined) > MAX_TEXT_CHARS:
        joined = joined[:MAX_TEXT_CHARS]
    pieces = [(raw_id, joined)] if joined else []
    return pieces, tools


def write_finding(cur, raw_id, session_id, worker_name, target, result):
    cur.execute(
        """insert into worker_findings (raw_id, session_id, scope, worker_name, target, result)
           values (%s,%s,'turn',%s,%s,%s)
           on conflict (raw_id, worker_name) where scope='turn' do nothing
           returning id""",
        (raw_id, session_id, worker_name, target, Jsonb(result)))
    return cur.fetchone() is not None


# IDs only. Selecting r.data here and fetchall()-ing it OOM-kills the
# process: ~6.5k pre-cutover rows at ~88KB of jsonb each is >500MB resident.
# Each row's data is loaded individually in the loop below instead.
TARGETS = """
    select r.id, r.session_id
    from raw_data r
    join token_counters tc on tc.raw_id = r.id
    where r.session_id is not null
      and not exists (select 1 from worker_findings wf
                      where wf.raw_id = r.id and wf.worker_name = %s)
    order by r.id
"""


def run(dsn, worker_name, limit=None, dry_run=False):
    made, empty = 0, 0
    with psycopg.connect(dsn) as conn:
        with conn.cursor() as cur:
            cur.execute(TARGETS, (worker_name,))
            rows = cur.fetchall()
        if limit:
            rows = rows[-limit:]  # most recent N -- freshest, most relevant turns
        print(f"{worker_name}: {len(rows)} turns to process", flush=True)
        for n, (raw_id, session_id) in enumerate(rows, 1):
            with conn.cursor() as cur:
                cur.execute("select data from raw_data where id=%s", (raw_id,))
                row = cur.fetchone()
                data = row[0] if row else None
                pieces, tools = extract(cur, raw_id, data)
                # Skip turns with nothing to analyse. fingerprint_tool_use([])
                # returns a confident unclassified:1.0 -- indistinguishable
                # from a real finding, which is exactly the false-confidence
                # the orchestrator design warns about.
                if not tools:
                    empty += 1
                    continue
                if not dry_run:
                    if write_finding(cur, raw_id, session_id, worker_name,
                                     "classification", fingerprint_tool_use(tools)):
                        made += 1
            if not dry_run and n % 250 == 0:
                conn.commit()
                print(f"  {n}/{len(rows)} — {made} written, {empty} skipped (no tool calls)", flush=True)
        if not dry_run:
            conn.commit()
    return {"written": made, "skipped_no_tools": empty}


def run_llm(dsn, limit, dry_run=False):
    """activity_classifier_llm: one claude CLI subprocess per turn (~15-30s).
    Sampled, never run over all 6.5k turns -- that is ~9 hours of wall clock
    and a meaningful bite out of the weekly subscription quota."""
    from orchestrator.claude_cli_client import ClaudeCliClient
    from workers.activity_classifier import ActivityClassifier

    classifier = ActivityClassifier(ClaudeCliClient())
    made = fail = empty = 0
    with psycopg.connect(dsn) as conn:
        with conn.cursor() as cur:
            cur.execute(TARGETS, ("activity_classifier_llm",))
            rows = cur.fetchall()[-limit:]
        print(f"activity_classifier_llm: {len(rows)} turns (sampled)", flush=True)
        for n, (raw_id, session_id) in enumerate(rows, 1):
            with conn.cursor() as cur:
                cur.execute("select data from raw_data where id=%s", (raw_id,))
                row = cur.fetchone()
                pieces, _tools = extract(cur, raw_id, row[0] if row else None)
                if not pieces or not pieces[0][1].strip():
                    empty += 1
                    continue
                try:
                    result = classifier.classify(context="", pieces=pieces)
                except Exception as exc:
                    fail += 1
                    print(f"  raw_id={raw_id} failed: {str(exc)[:120]}", flush=True)
                    conn.rollback()
                    continue
                if not dry_run and write_finding(cur, raw_id, session_id,
                                                 "activity_classifier_llm",
                                                 "classification", result):
                    made += 1
            if not dry_run:
                conn.commit()
            if n % 10 == 0:
                print(f"  {n}/{len(rows)} — {made} written, {fail} failed, {empty} no text", flush=True)
    return {"written": made, "failed": fail, "no_text": empty}


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--limit", type=int)
    ap.add_argument("--llm", action="store_true", help="run the sampled LLM classifier instead")
    ap.add_argument("--dsn", default=os.environ.get("FINOPS_DSN"))
    args = ap.parse_args()
    if args.llm:
        print(run_llm(args.dsn, args.limit or 200, args.dry_run))
    else:
        print(run(args.dsn, "tool_use_fingerprint", args.limit, args.dry_run))

"""Backfill token_counters from raw_data for turns captured before the live
ingest path started writing them.

The live ingest API originally scoped token_counters out entirely (see
ingest-api/store.py's docstring at commit d976dcf, 2026-07-13); that reversed
on 2026-07-20 (e8d64ca). Turns captured in between have complete raw capture
and no derived counters.

Nothing is re-fetched: raw_data.data holds the verbatim record dict --
exactly what parse.extract_usage() already takes -- so the existing parser
runs unchanged. Idempotent (insert_counters is `on conflict (raw_id) do
nothing`), so this is safe to re-run or resume after an interruption.

Run:  python -m loader.backfill_counters [--dry-run] [--batch N]
"""
from __future__ import annotations

import argparse
import os
import sys

import psycopg

from loader import load, parse

# Only rows whose `data` is a verbatim capture can be parsed. Post-cutover
# rows are either dedup'd (data is null) or hold the inline-fallback shape
# ({system_chunks, tools, messages, response_content}), which has no
# "request" key -- extract_usage would return None for them anyway, but
# filtering here avoids streaming ~2GB of rows we know we cannot use.
TARGET_SQL = """
    select r.id, r.session_id, r.captured_at, r.data
    from raw_data r
    where r.data ? 'request'
      and split_part(r.path, '?', 1) = '/v1/messages'
      and not exists (select 1 from token_counters tc where tc.raw_id = r.id)
    order by r.id
"""

COUNT_SQL = """
    select count(*) from raw_data r
    where r.data ? 'request'
      and split_part(r.path, '?', 1) = '/v1/messages'
      and not exists (select 1 from token_counters tc where tc.raw_id = r.id)
"""


def backfill(dsn: str, batch_size: int = 200, dry_run: bool = False) -> dict:
    counts = {"scanned": 0, "inserted": 0, "no_usage": 0}
    with psycopg.connect(dsn) as conn:
        with conn.cursor() as cur:
            cur.execute(COUNT_SQL)
            total = cur.fetchone()[0]
        print(f"target rows: {total}", flush=True)

        # Server-side (named) cursor: individual rows are large -- the raw
        # capture is ~88KB/row pre-cutover -- so a client-side fetchall()
        # would pull gigabytes into memory at once.
        #
        # Writes go through a SEPARATE connection, deliberately. A named
        # cursor lives inside its connection's transaction, so committing on
        # the same connection mid-iteration destroys it -- the loop then dies
        # with `InvalidCursorName: cursor "backfill_scan" does not exist`.
        # (A dry run never commits, so it does not surface this.) Splitting
        # read from write lets the scan hold one long read transaction while
        # writes commit in batches independently.
        with psycopg.connect(dsn) as wconn:
            with conn.cursor(name="backfill_scan") as scan, wconn.cursor() as write:
                scan.itersize = batch_size
                scan.execute(TARGET_SQL)
                for raw_id, session_id, captured_at, rec in scan:
                    counts["scanned"] += 1
                    usage = parse.extract_usage(rec)
                    if usage is None:
                        counts["no_usage"] += 1
                        continue
                    if not dry_run:
                        counts["inserted"] += load.insert_counters(
                            write, raw_id, session_id, usage, captured_at
                        )
                    if counts["scanned"] % batch_size == 0:
                        if not dry_run:
                            wconn.commit()
                        print(f"  {counts['scanned']}/{total} scanned, "
                              f"{counts['inserted']} inserted", flush=True)
            if not dry_run:
                wconn.commit()

        # Deliberately NOT calling load.finalize(): its turn_count statement
        # recomputes sessions.turn_count from token_counters rows, which would
        # clobber the value the live path maintains via bump_turn_count (that
        # counts message calls, a different definition). Only turn_index is
        # recomputed here, and only for rows that lack it -- so live-path rows
        # that already have a correct turn_index are left alone.
        if not dry_run:
            with conn.cursor() as cur:
                cur.execute("""
                    update token_counters tc set turn_index = s.rn
                    from (select id, row_number() over (
                              partition by session_id order by ts, id) rn
                          from token_counters where session_id is not null) s
                    where tc.id = s.id and tc.turn_index is null
                """)
                counts["turn_index_filled"] = cur.rowcount
            conn.commit()
    return counts


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--batch", type=int, default=200)
    ap.add_argument("--dsn", default=os.environ.get("FINOPS_DSN", load.DEFAULT_DSN))
    args = ap.parse_args()
    result = backfill(args.dsn, batch_size=args.batch, dry_run=args.dry_run)
    print(result)
    sys.exit(0)

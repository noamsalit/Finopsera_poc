"""Load the mitm capture JSONL into Postgres. Host Python; idempotent."""
from __future__ import annotations

import os
import sys
from typing import Optional

import psycopg
from psycopg.types.json import Jsonb

from loader import parse

DEFAULT_DSN = os.environ.get(
    "FINOPS_DSN",
    "host=localhost port=5432 dbname=finops user=finops password=finops",
)


def ensure_session(cur, session_id: Optional[str], account_user: Optional[str]) -> None:
    if not session_id:
        return
    cur.execute(
        "insert into sessions (session_id, account_user) values (%s, %s) "
        "on conflict (session_id) do nothing",
        (session_id, account_user),
    )


def insert_raw(cur, rec: dict, meta: dict) -> tuple[int, bool]:
    """Insert (or no-op update) the raw row. Returns (id, inserted) where
    `inserted` is True only for a genuinely new row (xmax = 0 trick)."""
    cur.execute(
        """
        insert into raw_data
          (dedupe_key, account_user, session_id, captured_at, request_id, path, data)
        values (%s, %s, %s, %s, %s, %s, %s)
        on conflict (dedupe_key) do update set ingested_at = raw_data.ingested_at
        returning id, (xmax = 0) as inserted
        """,
        (meta["dedupe_key"], meta["account_user"], meta["session_id"],
         meta["captured_at"], meta["request_id"], meta["path"], Jsonb(rec)),
    )
    row = cur.fetchone()
    return row[0], row[1]


def insert_counters(cur, raw_id: int, session_id: Optional[str], usage: dict, captured_at) -> int:
    """Insert one counter row. Returns 1 if inserted, 0 if it already existed."""
    cur.execute(
        """
        insert into token_counters
          (raw_id, session_id, ts, model, stop_reason, message_id,
           input_tokens, output_tokens, thinking_tokens,
           cache_read_tokens, cache_creation_tokens)
        values (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
        on conflict (raw_id) do nothing
        """,
        (raw_id, session_id, captured_at, usage["model"], usage["stop_reason"],
         usage["message_id"], usage["input_tokens"], usage["output_tokens"],
         usage["thinking_tokens"], usage["cache_read_tokens"], usage["cache_creation_tokens"]),
    )
    return cur.rowcount


def finalize(cur) -> None:
    # Backfill account_user for sessions whose first record lacked the org header
    # (ensure_session uses DO NOTHING, so the first record's value sticks — this
    # makes identity order-independent).
    cur.execute("""
        update sessions se set account_user = coalesce(se.account_user, r.org)
        from (select session_id, max(account_user) org from raw_data
              where account_user is not null group by session_id) r
        where se.session_id = r.session_id and se.account_user is null
    """)
    cur.execute("""
        update token_counters tc set turn_index = s.rn
        from (select id, row_number() over (partition by session_id order by ts, id) rn
              from token_counters) s
        where tc.id = s.id
    """)
    cur.execute("""
        update sessions se set turn_count = coalesce(t.cnt, 0)
        from (select session_id, count(*) cnt from token_counters group by session_id) t
        where se.session_id = t.session_id
    """)
    cur.execute("""
        update sessions se set started_at = r.mn, updated_at = r.mx
        from (select session_id, min(captured_at) mn, max(captured_at) mx
              from raw_data where session_id is not null group by session_id) r
        where se.session_id = r.session_id
    """)


def load_file(path: str, dsn: str = DEFAULT_DSN) -> dict:
    counts = {"records": 0, "raw_inserted": 0, "counters_inserted": 0}
    with psycopg.connect(dsn) as conn:
        with conn.cursor() as cur:
            for raw_line, rec in parse.iter_records(path):
                counts["records"] += 1
                meta = parse.record_meta(rec, raw_line)
                ensure_session(cur, meta["session_id"], meta["account_user"])
                raw_id, inserted = insert_raw(cur, rec, meta)
                if inserted:
                    counts["raw_inserted"] += 1
                usage = parse.extract_usage(rec)
                if usage is not None:
                    counts["counters_inserted"] += insert_counters(
                        cur, raw_id, meta["session_id"], usage, meta["captured_at"])
            finalize(cur)
        conn.commit()
    return counts


if __name__ == "__main__":
    target = sys.argv[1] if len(sys.argv) > 1 else "../data/mitm-subscription.jsonl"
    print(load_file(target))

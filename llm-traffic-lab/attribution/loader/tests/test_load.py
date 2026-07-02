import json

import psycopg
import pytest

from loader import load
from loader.tests.fixtures import STREAM_MSG, NON_STREAM_MSG, NON_MESSAGE

SESSION = "TEST-SESSION"


def _cleanup(dsn):
    with psycopg.connect(dsn) as conn, conn.cursor() as cur:
        cur.execute("delete from token_counters where session_id=%s", (SESSION,))
        cur.execute("delete from turn_classification where session_id=%s", (SESSION,))
        cur.execute("delete from raw_data where session_id=%s", (SESSION,))
        cur.execute("delete from sessions where session_id=%s", (SESSION,))
        conn.commit()


@pytest.fixture()
def dsn():
    d = load.DEFAULT_DSN
    try:
        psycopg.connect(d).close()
    except Exception:
        pytest.skip("Postgres not reachable on localhost:5432 (run docker compose up -d)")
    _cleanup(d)
    yield d
    _cleanup(d)


def _write_jsonl(tmp_path):
    p = tmp_path / "sample.jsonl"
    with open(p, "w", encoding="utf-8") as fh:
        for rec in (NON_MESSAGE, STREAM_MSG, NON_STREAM_MSG):
            fh.write(json.dumps(rec) + "\n")
    return str(p)


def test_load_inserts_expected_rows(dsn, tmp_path):
    path = _write_jsonl(tmp_path)
    load.load_file(path, dsn)
    with psycopg.connect(dsn) as conn, conn.cursor() as cur:
        cur.execute("select count(*) from raw_data where session_id=%s", (SESSION,))
        assert cur.fetchone()[0] == 3
        cur.execute("select count(*) from token_counters where session_id=%s", (SESSION,))
        assert cur.fetchone()[0] == 2
        cur.execute("select thinking_tokens, output_tokens from token_counters "
                    "where message_id='msg_test1'")
        assert cur.fetchone() == (37, 229)
        cur.execute("select turn_count from sessions where session_id=%s", (SESSION,))
        assert cur.fetchone()[0] == 2
        cur.execute("select message_id, turn_index from token_counters "
                    "where session_id=%s order by turn_index", (SESSION,))
        assert cur.fetchall() == [("msg_test1", 1), ("msg_test2", 2)]


def test_load_is_idempotent(dsn, tmp_path):
    path = _write_jsonl(tmp_path)
    load.load_file(path, dsn)
    second = load.load_file(path, dsn)  # second run must not duplicate
    # honest counts: the re-run inserts nothing new
    assert second["raw_inserted"] == 0
    assert second["counters_inserted"] == 0
    with psycopg.connect(dsn) as conn, conn.cursor() as cur:
        cur.execute("select count(*) from raw_data where session_id=%s", (SESSION,))
        assert cur.fetchone()[0] == 3
        cur.execute("select count(*) from token_counters where session_id=%s", (SESSION,))
        assert cur.fetchone()[0] == 2


def test_account_user_backfilled_when_first_record_lacks_org(dsn, tmp_path):
    # session whose FIRST record is a non-message call without the org header
    import json as _json
    first = {"ts": 1782974560.0,
             "request": {"path": "/api/eval", "headers": {"X-Claude-Code-Session-Id": SESSION}},
             "response": {"status": 200, "is_stream": False,
                          "headers": {"request-id": "req_TEST_FIRST"}, "body": {}}}
    p = tmp_path / "ordered.jsonl"
    with open(p, "w", encoding="utf-8") as fh:
        for rec in (first, STREAM_MSG):  # org header only arrives on the 2nd record
            fh.write(_json.dumps(rec) + "\n")
    load.load_file(str(p), dsn)
    with psycopg.connect(dsn) as conn, conn.cursor() as cur:
        cur.execute("select account_user from sessions where session_id=%s", (SESSION,))
        assert cur.fetchone()[0] == "org-test"  # backfilled, not NULL

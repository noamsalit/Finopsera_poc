import psycopg
import pytest

import store

SESSION = "TEST-SESSION-INGEST-API"

FIRST_TURN = {
    "ts": 1782980000.0,
    "request": {
        "method": "POST",
        "url": "https://api.anthropic.com/v1/messages",
        "host": "api.anthropic.com",
        "path": "/v1/messages",
        "headers": {"x-claude-code-session-id": SESSION},
        "body": {"model": "claude-opus-4-8"},
    },
    "response": {
        "status": 200,
        "headers": {"request-id": "req_TEST_FIRST", "anthropic-organization-id": "org-test"},
        "is_stream": False,
        "body": {"id": "msg_1", "model": "claude-opus-4-8", "stop_reason": "end_turn",
                  "usage": {"input_tokens": 10, "output_tokens": 5}},
    },
}


def _cleanup(dsn):
    with psycopg.connect(dsn) as conn, conn.cursor() as cur:
        cur.execute("delete from logs where session_id=%s", (SESSION,))
        cur.execute("delete from raw_data where session_id=%s", (SESSION,))
        cur.execute("delete from sessions where session_id=%s", (SESSION,))
        conn.commit()


@pytest.fixture()
def dsn():
    d = store.DEFAULT_DSN
    try:
        psycopg.connect(d).close()
    except Exception:
        pytest.skip("Postgres not reachable as finops_admin on localhost:5432 "
                     "(docker compose -f ../attribution/docker-compose.yml up -d, "
                     "then apply attribution/sql/003_finops_readonly_and_admin_role.sql)")
    store._reset_connection()
    _cleanup(d)
    yield d
    store._reset_connection()
    _cleanup(d)


def test_ingest_creates_session_and_raw_row(dsn):
    result = store.ingest(FIRST_TURN, dsn)
    assert result["inserted"] is True
    assert result["session_id"] == SESSION
    with psycopg.connect(dsn) as conn, conn.cursor() as cur:
        cur.execute("select account_user, turn_count from sessions where session_id=%s", (SESSION,))
        assert cur.fetchone() == ("org-test", 1)


def test_ingest_is_idempotent_on_duplicate_dedupe_key(dsn):
    store.ingest(FIRST_TURN, dsn)
    store.ingest(FIRST_TURN, dsn)
    with psycopg.connect(dsn) as conn, conn.cursor() as cur:
        cur.execute("select count(*) from raw_data where session_id=%s", (SESSION,))
        assert cur.fetchone()[0] == 1
        cur.execute("select turn_count from sessions where session_id=%s", (SESSION,))
        assert cur.fetchone()[0] == 1


def test_ingest_writes_a_logs_row_on_success(dsn):
    store.ingest(FIRST_TURN, dsn)
    with psycopg.connect(dsn) as conn, conn.cursor() as cur:
        cur.execute("select level, event from logs where session_id=%s", (SESSION,))
        assert cur.fetchone() == ("INFO", "ingest_ok")

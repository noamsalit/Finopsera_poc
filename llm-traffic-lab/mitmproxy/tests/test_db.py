import psycopg
import pytest

import db
from tests.fixtures import SESSION, NON_MESSAGE, FIRST_TURN, SECOND_TURN


def _cleanup(dsn):
    with psycopg.connect(dsn) as conn, conn.cursor() as cur:
        cur.execute("delete from raw_data where session_id=%s", (SESSION,))
        cur.execute("delete from sessions where session_id=%s", (SESSION,))
        conn.commit()


@pytest.fixture()
def dsn():
    d = db.DEFAULT_DSN
    try:
        psycopg.connect(d).close()
    except Exception:
        pytest.skip("Postgres not reachable on localhost:5432 "
                     "(run: docker compose -f ../attribution/docker-compose.yml up -d)")
    db._reset_connection()
    _cleanup(d)
    yield d
    db._reset_connection()
    _cleanup(d)


def test_record_meta_extracts_expected_fields():
    meta = db.record_meta(FIRST_TURN)
    assert meta["session_id"] == SESSION
    assert meta["request_id"] == "req_TEST_FIRST"
    assert meta["account_user"] == "org-test"
    assert meta["path"] == "/v1/messages"
    assert meta["dedupe_key"] == "req_TEST_FIRST"
    assert meta["status"] == 200
    assert meta["captured_at"] == db.to_dt(1782980000.0)


def test_record_meta_falls_back_to_hash_dedupe_key():
    rec = {"response": {"headers": {}}}
    assert db.record_meta(rec)["dedupe_key"].startswith("sha1:")


def test_is_message_call():
    assert db.is_message_call("/v1/messages", 200) is True
    assert db.is_message_call("/v1/messages?beta=true", 200) is True
    assert db.is_message_call("/v1/messages/count_tokens", 200) is False
    assert db.is_message_call("/api/eval", 200) is False
    assert db.is_message_call("/v1/messages", 500) is False


def test_ingest_backfills_account_user_and_touches_session(dsn):
    db.ingest(NON_MESSAGE, dsn)
    with psycopg.connect(dsn) as conn, conn.cursor() as cur:
        cur.execute("select account_user, turn_count from sessions where session_id=%s", (SESSION,))
        assert cur.fetchone() == (None, 0)

    db.ingest(FIRST_TURN, dsn)
    with psycopg.connect(dsn) as conn, conn.cursor() as cur:
        cur.execute(
            "select account_user, turn_count, started_at, updated_at from sessions where session_id=%s",
            (SESSION,),
        )
        account_user, turn_count, started_at, updated_at = cur.fetchone()
        assert account_user == "org-test"                    # backfilled from FIRST_TURN's org header
        assert turn_count == 1                                # FIRST_TURN is a message call
        assert started_at == db.to_dt(NON_MESSAGE["ts"])       # preserved from the earlier record
        assert updated_at == db.to_dt(FIRST_TURN["ts"])        # bumped to the newer record


def test_ingest_bumps_turn_count_once_per_new_message(dsn):
    db.ingest(FIRST_TURN, dsn)
    db.ingest(SECOND_TURN, dsn)
    with psycopg.connect(dsn) as conn, conn.cursor() as cur:
        cur.execute("select turn_count from sessions where session_id=%s", (SESSION,))
        assert cur.fetchone()[0] == 2


def test_ingest_is_idempotent_on_duplicate_dedupe_key(dsn):
    db.ingest(FIRST_TURN, dsn)
    db.ingest(SECOND_TURN, dsn)
    db.ingest(FIRST_TURN, dsn)  # re-delivery of the same request-id
    with psycopg.connect(dsn) as conn, conn.cursor() as cur:
        cur.execute("select count(*) from raw_data where session_id=%s", (SESSION,))
        assert cur.fetchone()[0] == 2
        cur.execute("select turn_count from sessions where session_id=%s", (SESSION,))
        assert cur.fetchone()[0] == 2

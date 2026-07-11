import json

import psycopg
import pytest

import db
from tests.fixtures import SESSION, NON_MESSAGE, FIRST_TURN, SECOND_TURN


def _cleanup(dsn):
    with psycopg.connect(dsn) as conn, conn.cursor() as cur:
        cur.execute("delete from logs where session_id=%s", (SESSION,))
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


def test_ingest_writes_an_info_log_row_on_success(dsn):
    db.ingest(FIRST_TURN, dsn)
    with psycopg.connect(dsn) as conn, conn.cursor() as cur:
        cur.execute(
            "select level, source, event, session_id, raw_id, context "
            "from logs where session_id=%s",
            (SESSION,),
        )
        rows = cur.fetchall()
        assert len(rows) == 1
        level, source, event, session_id, raw_id, context = rows[0]
        assert level == "INFO"
        assert source == "db.ingest"
        assert event == "ingest_ok"
        assert session_id == SESSION
        assert raw_id is not None
        assert context["dedupe_key"] == "req_TEST_FIRST"
        assert context["inserted"] is True


def test_log_event_writes_to_the_rotating_log_file():
    db.log_event("INFO", "test", "file_logger_test_event", "hello file",
                 session_id=SESSION, context={"marker": "file_logger_test_event"})
    lines = db.LOG_FILE_PATH.read_text(encoding="utf-8").splitlines()
    matches = [json.loads(line) for line in lines if "file_logger_test_event" in line]
    assert len(matches) >= 1
    entry = matches[-1]
    assert entry["level"] == "INFO"
    assert entry["source"] == "test"
    assert entry["event"] == "file_logger_test_event"
    assert entry["session_id"] == SESSION
    assert entry["context"]["marker"] == "file_logger_test_event"


def test_log_event_never_raises_on_a_bad_connection():
    # get_connection() reuses any already-cached connection regardless of the
    # dsn argument, so force a fresh connection attempt against the bad DSN
    # by clearing the cache first -- otherwise this would silently reuse a
    # working connection from an earlier test and never exercise the failure
    # path at all.
    db._reset_connection()
    # An unreachable DSN must not propagate -- log_event degrades to stdout.
    db.log_event("ERROR", "test", "unreachable_db_test", "should not raise",
                 context={"marker": "unreachable_db_test"},
                 dsn="host=127.0.0.1 port=1 dbname=finops user=finops password=finops connect_timeout=1")
    db._reset_connection()  # leave a clean slate for any test that runs after this one

    # The file write must never depend on the DB -- this is the fix for the
    # "logs table is blind during a full DB outage" QA finding: even though
    # the insert above failed, the event must still land in the local file.
    lines = db.LOG_FILE_PATH.read_text(encoding="utf-8").splitlines()
    matches = [json.loads(line) for line in lines if "unreachable_db_test" in line]
    assert len(matches) >= 1


def test_ingest_logs_to_file_even_when_no_connection_can_ever_be_established():
    # Reproduces the real outage: no cached connection exists at all (unlike
    # the test above, which only proves log_event() itself is safe). Here
    # get_connection() must fail on the *first* line inside ingest()'s retry
    # loop, before any cursor work -- this caught a real bug where that call
    # sat outside the loop's try/except and skipped every log_event() call,
    # including the final catch-all, leaving zero trace anywhere.
    db._reset_connection()
    bad_dsn = "host=127.0.0.1 port=1 dbname=finops user=finops password=finops connect_timeout=1"
    with pytest.raises(psycopg.OperationalError):
        db.ingest(FIRST_TURN, bad_dsn)
    db._reset_connection()

    lines = db.LOG_FILE_PATH.read_text(encoding="utf-8").splitlines()
    matches = [
        json.loads(line) for line in lines
        if SESSION in line and '"db.ingest"' in line
        and ('"reconnect"' in line or '"ingest_failed"' in line)
    ]
    assert len(matches) >= 1
    assert matches[-1]["level"] == "ERROR"
    assert matches[-1]["event"] == "ingest_failed"

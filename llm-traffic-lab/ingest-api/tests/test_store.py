import psycopg
import pytest
from psycopg.types.json import Jsonb

import store

SESSION = "TEST-SESSION-INGEST-API"

FIRST_TURN = {
    "ts": 1782980000.0,
    "request": {
        "method": "POST",
        "url": "https://api.anthropic.com/v1/messages",
        "host": "api.anthropic.com",
        "path": "/v1/messages",
        "headers": {"x-claude-code-session-id": SESSION, "X-Stainless-Retry-Count": "0"},
        "body": {
            "model": "claude-opus-4-8",
            "system": [{"type": "text", "text": "instructions"}],
            "tools": [{"name": "Bash", "description": "runs bash"}],
            "messages": [{"role": "user", "content": "hello"}],
            "diagnostics": {"previous_message_id": None},
        },
    },
    "response": {
        "status": 200,
        "headers": {"request-id": "req_TEST_FIRST", "anthropic-organization-id": "org-test"},
        "is_stream": False,
        "body": {"id": "msg_1", "model": "claude-opus-4-8", "stop_reason": "end_turn",
                  "content": [{"type": "text", "text": "hi there"}],
                  # cache_read/creation included -- real Anthropic responses always
                  # carry these (as 0 when unused); omitting them here would make
                  # the happy path log spurious Usage-tier ERRORs on every ingest.
                  "usage": {"input_tokens": 10, "output_tokens": 5,
                            "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0}},
    },
}

SECOND_TURN = {
    "ts": 1782980010.0,
    "request": {
        "method": "POST",
        "url": "https://api.anthropic.com/v1/messages",
        "host": "api.anthropic.com",
        "path": "/v1/messages",
        "headers": {"x-claude-code-session-id": SESSION, "X-Stainless-Retry-Count": "0"},
        "body": {
            "model": "claude-opus-4-8",
            "system": [{"type": "text", "text": "instructions"}],
            "tools": [{"name": "Bash", "description": "runs bash"}],
            "messages": [
                {"role": "user", "content": "hello"},
                {"role": "assistant", "content": [{"type": "text", "text": "hi there"}]},
                {"role": "user", "content": "again"},
            ],
            "diagnostics": {"previous_message_id": "msg_1"},
        },
    },
    "response": {
        "status": 200,
        "headers": {"request-id": "req_TEST_SECOND", "anthropic-organization-id": "org-test"},
        "is_stream": False,
        "body": {"id": "msg_2", "model": "claude-opus-4-8", "stop_reason": "end_turn",
                  "content": [{"type": "text", "text": "hi again"}],
                  "usage": {"input_tokens": 20, "output_tokens": 8,
                            "cache_read_input_tokens": 5, "cache_creation_input_tokens": 0}},
    },
}


def _cleanup(dsn):
    with psycopg.connect(dsn) as conn, conn.cursor() as cur:
        cur.execute("delete from logs where session_id=%s", (SESSION,))
        cur.execute("delete from session_messages where session_id=%s", (SESSION,))
        cur.execute("delete from raw_data_tool_refs where session_id=%s", (SESSION,))
        cur.execute("delete from raw_data_system_refs where session_id=%s", (SESSION,))
        cur.execute("delete from session_tool_versions where session_id=%s", (SESSION,))
        cur.execute("delete from session_system_chunks where session_id=%s", (SESSION,))
        cur.execute("delete from token_counters where session_id=%s", (SESSION,))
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
                     "attribution/sql/004_dedup_schema.sql applied)")
    store._reset_connection()
    _cleanup(d)
    yield d
    store._reset_connection()
    _cleanup(d)


def test_ingest_creates_session_raw_row_and_dedup_rows(dsn):
    result = store.ingest(FIRST_TURN, dsn)
    assert result["inserted"] is True
    assert result["session_id"] == SESSION
    with psycopg.connect(dsn) as conn, conn.cursor() as cur:
        cur.execute("select account_user, turn_count from sessions where session_id=%s", (SESSION,))
        assert cur.fetchone() == ("org-test", 1)
        cur.execute("select data, dedup_complete, history_upto_pos, response_msg_pos "
                     "from raw_data where session_id=%s", (SESSION,))
        row = cur.fetchone()
        assert row[0] is None  # data stays null for new rows
        assert row[1] is True  # dedup_complete
        assert row[2] == 0     # history_upto_pos
        assert row[3] == 1     # response_msg_pos
        cur.execute("select count(*) from session_messages where session_id=%s", (SESSION,))
        assert cur.fetchone()[0] == 2  # the user message + the response


def test_ingest_populates_token_counters(dsn):
    store.ingest(FIRST_TURN, dsn)
    with psycopg.connect(dsn) as conn, conn.cursor() as cur:
        cur.execute("select input_tokens, output_tokens, model, stop_reason, message_id "
                     "from token_counters where session_id=%s", (SESSION,))
        assert cur.fetchone() == (10, 5, "claude-opus-4-8", "end_turn", "msg_1")


def test_ingest_second_turn_dedupes_system_and_tools(dsn):
    store.ingest(FIRST_TURN, dsn)
    store.ingest(SECOND_TURN, dsn)
    with psycopg.connect(dsn) as conn, conn.cursor() as cur:
        cur.execute("select count(*) from session_system_chunks where session_id=%s", (SESSION,))
        assert cur.fetchone()[0] == 1  # identical system[] both turns -- one value row
        cur.execute("select count(*) from session_tool_versions where session_id=%s", (SESSION,))
        assert cur.fetchone()[0] == 1
        cur.execute("select count(*) from session_messages where session_id=%s", (SESSION,))
        assert cur.fetchone()[0] == 4  # user, response1, user2, response2 -- no duplicates
        cur.execute("select turn_count from sessions where session_id=%s", (SESSION,))
        assert cur.fetchone()[0] == 2


def test_ingest_is_idempotent_on_duplicate_dedupe_key(dsn):
    store.ingest(FIRST_TURN, dsn)
    store.ingest(FIRST_TURN, dsn)
    with psycopg.connect(dsn) as conn, conn.cursor() as cur:
        cur.execute("select count(*) from raw_data where session_id=%s", (SESSION,))
        assert cur.fetchone()[0] == 1
        cur.execute("select turn_count from sessions where session_id=%s", (SESSION,))
        assert cur.fetchone()[0] == 1
        cur.execute("select count(*) from session_messages where session_id=%s", (SESSION,))
        assert cur.fetchone()[0] == 2  # not duplicated by the redelivery


def test_ingest_writes_a_logs_row_on_success(dsn):
    store.ingest(FIRST_TURN, dsn)
    with psycopg.connect(dsn) as conn, conn.cursor() as cur:
        cur.execute("select level, event from logs where session_id=%s and event=%s",
                     (SESSION, "ingest_ok"))
        assert cur.fetchone() == ("INFO", "ingest_ok")


def test_ingest_always_writes_a_row_even_with_missing_usage(dsn):
    broken = {
        "ts": 1782980020.0,
        "request": {
            "method": "POST", "host": "api.anthropic.com", "path": "/v1/messages",
            "headers": {"x-claude-code-session-id": SESSION},
            "body": {"model": "claude-opus-4-8", "messages": [{"role": "user", "content": "hi"}]},
        },
        "response": {
            "status": 200,
            "headers": {"request-id": "req_TEST_BROKEN"},
            "is_stream": False,
            "body": {"id": "msg_broken", "content": [{"type": "text", "text": "ok"}]},
            # usage deliberately absent
        },
    }
    result = store.ingest(broken, dsn)
    assert result["inserted"] is True
    with psycopg.connect(dsn) as conn, conn.cursor() as cur:
        cur.execute("select count(*) from raw_data where dedupe_key=%s", ("req_TEST_BROKEN",))
        assert cur.fetchone()[0] == 1  # row exists despite missing usage
        cur.execute("select level from logs where session_id=%s and event=%s order by id desc limit 5",
                     (SESSION, "parse_issue"))
        levels = [r[0] for r in cur.fetchall()]
        assert "ERROR" in levels  # missing Usage fields logged at ERROR


NO_SESSION_ID_TURN = {
    "ts": 1782980030.0,
    "request": {
        "method": "POST", "host": "api.anthropic.com", "path": "/v1/messages",
        "headers": {},  # deliberately no x-claude-code-session-id
        "body": {
            "model": "claude-opus-4-8",
            "system": [{"type": "text", "text": "instructions"}],
            "tools": [{"name": "Bash", "description": "runs bash"}],
            "messages": [{"role": "user", "content": "orphan turn"}],
        },
    },
    "response": {
        "status": 200,
        "headers": {"request-id": "req_TEST_NO_SESSION"},
        "is_stream": False,
        "body": {"id": "msg_orphan", "content": [{"type": "text", "text": "ok"}],
                  "usage": {"input_tokens": 1, "output_tokens": 1,
                            "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0}},
    },
}


def test_ingest_stores_content_inline_when_session_id_missing(dsn):
    # Per the design's Edge Cases: with no session_id there's no scope to
    # dedupe against, but the content must still be stored SOMEWHERE, not
    # silently dropped (the "never lose data" hard requirement).
    result = store.ingest(NO_SESSION_ID_TURN, dsn)
    assert result["session_id"] is None
    with psycopg.connect(dsn) as conn, conn.cursor() as cur:
        cur.execute("select id, data, dedup_complete from raw_data where dedupe_key=%s",
                     ("req_TEST_NO_SESSION",))
        raw_id, data, dedup_complete = cur.fetchone()
        assert dedup_complete is True
        assert data is not None
        assert data["messages"][0]["content"] == [{"type": "text", "text": "orphan turn"}]
        assert data["response_content"] == [{"type": "text", "text": "ok"}]
        # finalize_dedup always writes a token_counters row (raw_id FK,
        # no cascade in 001_schema.sql) regardless of session_id, and this
        # row's session_id is NULL so the standard _cleanup(dsn) fixture
        # (keyed on session_id=SESSION) never touches it -- delete the
        # referencing rows before the raw_data row itself, or this raises
        # a foreign-key violation instead of cleaning up.
        cur.execute("delete from token_counters where raw_id=%s", (raw_id,))
        cur.execute("delete from logs where raw_id=%s", (raw_id,))
        cur.execute("delete from raw_data where id=%s", (raw_id,))
        conn.commit()


def test_redelivery_after_partial_completion_repairs_rather_than_diverges(dsn):
    # Simulates a crash between run_dedup_for_turn succeeding (the
    # response message durably committed) and finalize_dedup's own
    # commit -- dedup_complete stays false. Verifies the redelivery path
    # (Task 9's is_dedup_complete gate) re-drives cleanly instead of
    # falsely detecting divergence (the bug the append_messages fix in
    # Task 7 addresses: a redelivered request's history is legitimately
    # ONE message shorter than what's already stored, since it doesn't
    # include its own not-yet-finalized response).
    with psycopg.connect(dsn) as conn, conn.cursor() as cur:
        cur.execute(
            "insert into sessions (session_id) values (%s) on conflict (session_id) do nothing",
            (SESSION,),
        )
        cur.execute(
            "insert into raw_data (dedupe_key, session_id, request_meta, response_meta) "
            "values (%s, %s, %s, %s) returning id",
            ("dk-repair", SESSION, Jsonb({}), Jsonb({})),
        )
        raw_id = cur.fetchone()[0]
        conn.commit()

    import dedup as dedup_module
    with psycopg.connect(dsn) as conn:
        dedup_result = dedup_module.run_dedup_for_turn(
            conn, SESSION, raw_id,
            system_chunks=[{"type": "text", "text": "instructions"}],
            tools=[{"name": "Bash", "description": "runs bash"}],
            messages=[{"role": "user", "content": [{"type": "text", "text": "hello"}]}],
            response_content=[{"type": "text", "text": "hi there"}],
            log_fn=lambda sev, msg: None,
        )
        # Simulated crash: dedup_complete is deliberately left false --
        # finalize_dedup is never called for this "first attempt."
        assert dedup_result["divergence_detected"] is False
        assert dedup_result["response_msg_pos"] == 1

    redelivered = {
        "ts": 1782980040.0,
        "request": {
            "method": "POST", "host": "api.anthropic.com", "path": "/v1/messages",
            "headers": {"x-claude-code-session-id": SESSION},
            "body": {
                "model": "claude-opus-4-8",
                "system": [{"type": "text", "text": "instructions"}],
                "tools": [{"name": "Bash", "description": "runs bash"}],
                "messages": [{"role": "user", "content": "hello"}],  # does NOT include the response
            },
        },
        "response": {
            "status": 200,
            "headers": {"request-id": "dk-repair"},  # same dedupe_key -> redelivery of the same turn
            "is_stream": False,
            "body": {"id": "msg_repair", "content": [{"type": "text", "text": "hi there"}],
                      "usage": {"input_tokens": 1, "output_tokens": 1,
                                "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0}},
        },
    }
    store.ingest(redelivered, dsn)

    with psycopg.connect(dsn) as conn, conn.cursor() as cur:
        cur.execute("select dedup_complete, history_upto_pos, response_msg_pos from raw_data where id=%s",
                     (raw_id,))
        dedup_complete, history_upto_pos, response_msg_pos = cur.fetchone()
        assert dedup_complete is True
        assert history_upto_pos == 0    # NOT None -- no false divergence
        assert response_msg_pos == 1    # matches the already-committed response, not re-appended
        cur.execute("select count(*) from session_messages where session_id=%s", (SESSION,))
        assert cur.fetchone()[0] == 2   # still just the original 2 rows -- no duplicate insert

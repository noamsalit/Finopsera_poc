import threading

import psycopg
import pytest
import queue as queue_module
from psycopg.types.json import Jsonb

import dedup
import store

from orchestrator.queue_state import ORCHESTRATOR_QUEUE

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
        # insert_token_counters still writes a row here (raw_id FK, no
        # cascade in 001_schema.sql): it's gated on is_message_call, not on
        # session_id, and this IS a real /v1/messages turn -- it just has no
        # session header. A token-consuming turn is worth counting even when
        # it can't be attributed to a session. This row's session_id is NULL
        # so the standard _cleanup(dsn) fixture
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
            conn, SESSION, None, raw_id,   # None agent_id = main thread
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


def test_concurrent_turns_on_one_session_do_not_lose_or_corrupt_messages(dsn):
    # This codebase has a documented production incident from concurrent
    # same-session traffic (see store.py's connection-wedge history) --
    # there was previously no test for it.
    store.ingest(FIRST_TURN, dsn)

    def make_turn(n):
        return {
            "ts": 1782980100.0 + n,
            "request": {
                "method": "POST", "host": "api.anthropic.com", "path": "/v1/messages",
                "headers": {"x-claude-code-session-id": SESSION},
                "body": {
                    "model": "claude-opus-4-8",
                    "system": [{"type": "text", "text": "instructions"}],
                    "tools": [{"name": "Bash", "description": "runs bash"}],
                    "messages": [
                        {"role": "user", "content": "hello"},
                        {"role": "assistant", "content": [{"type": "text", "text": "hi there"}]},
                        {"role": "user", "content": f"concurrent-{n}"},
                    ],
                    "diagnostics": {"previous_message_id": "msg_1"},
                },
            },
            "response": {
                "status": 200,
                "headers": {"request-id": f"req_CONCURRENT_{n}"},
                "is_stream": False,
                "body": {"id": f"msg_concurrent_{n}", "content": [{"type": "text", "text": f"reply-{n}"}],
                          "usage": {"input_tokens": 1, "output_tokens": 1,
                                    "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0}},
            },
        }

    errors = []

    def run(n):
        try:
            store.ingest(make_turn(n), dsn)
        except Exception as exc:
            errors.append(exc)

    threads = [threading.Thread(target=run, args=(n,)) for n in (2, 3)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert errors == []  # no unique-constraint failure surfaced to the caller

    # What the lock actually guarantees is NOT "both turns cleanly append."
    # Both threads' incoming requests are built from the SAME pre-existing
    # 2-message history, each proposing a different "next" message with no
    # knowledge of the other. Under a working lock, whichever thread runs
    # second sees the FIRST thread's already-committed new message/response
    # in `session_messages` when it re-queries -- its own incoming history
    # no longer matches a full prefix of what's stored, which is a REAL
    # divergence (not a bug), and it correctly routes through the inline
    # fallback instead of corrupting the append-only log. So the correct
    # outcome is: exactly one turn appends cleanly, the other lands in the
    # inline fallback, neither is lost, nothing is left half-written.
    with psycopg.connect(dsn) as conn, conn.cursor() as cur:
        cur.execute(
            "select dedupe_key, data, dedup_complete, response_msg_pos "
            "from raw_data where dedupe_key in (%s, %s)",
            ("req_CONCURRENT_2", "req_CONCURRENT_3"),
        )
        by_key = {row[0]: row for row in cur.fetchall()}
        assert set(by_key) == {"req_CONCURRENT_2", "req_CONCURRENT_3"}  # both rows exist -- neither dropped

        clean = [k for k, row in by_key.items() if row[3] is not None]   # response_msg_pos set
        fallback = [k for k, row in by_key.items() if row[3] is None]    # routed to inline fallback

        assert len(clean) == 1 and len(fallback) == 1  # exactly one of each -- not both, not neither

        clean_row = by_key[clean[0]]
        fallback_row = by_key[fallback[0]]
        assert clean_row[2] is True and fallback_row[2] is True  # both dedup_complete -- "a turn always gets a row"
        assert clean_row[1] is None       # the clean one used the deduped path, not the fallback column
        assert fallback_row[1] is not None  # the diverged one's content is recoverable from `data`

        # Divergence was logged, not silently swallowed (see the Task 9
        # fix requiring divergence to log at WARNING).
        cur.execute("select count(*) from logs where session_id=%s and event=%s and level='WARNING'",
                     (SESSION, "dedup_issue"))
        assert cur.fetchone()[0] >= 1

        # session_messages grew by exactly one user+response pair (the
        # winner's), not two pairs and not zero.
        cur.execute("select position from session_messages where session_id=%s order by position", (SESSION,))
        positions = [r[0] for r in cur.fetchall()]
        assert positions == [0, 1, 2, 3]  # FIRST_TURN's 2 rows + the one winner's 2 rows


def test_compact_style_history_replacement_is_detected_as_divergence_not_corruption(dsn):
    # Mirrors the real shape found in session f0e70a23 during design
    # review: a compaction fully replaces messages[] rather than
    # editing/truncating it in place -- none of the prior turn's
    # messages survive into the post-compact history.
    store.ingest(FIRST_TURN, dsn)
    store.ingest(SECOND_TURN, dsn)

    compacted_turn = {
        "ts": 1782980200.0,
        "request": {
            "method": "POST", "host": "api.anthropic.com", "path": "/v1/messages",
            "headers": {"x-claude-code-session-id": SESSION},
            "body": {
                "model": "claude-opus-4-8",
                "system": [{"type": "text", "text": "instructions"}],
                "tools": [{"name": "Bash", "description": "runs bash"}],
                "messages": [
                    {"role": "user", "content": "CLAUDE.md context"},
                    {"role": "user", "content": "This session is being continued from a previous conversation..."},
                ],
                # no previous_message_id -- matches the real observed shape
            },
        },
        "response": {
            "status": 200,
            "headers": {"request-id": "req_TEST_COMPACT"},
            "is_stream": False,
            "body": {"id": "msg_compact", "content": [{"type": "text", "text": "continuing..."}],
                      "usage": {"input_tokens": 1, "output_tokens": 1,
                                "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0}},
        },
    }
    store.ingest(compacted_turn, dsn)

    with psycopg.connect(dsn) as conn, conn.cursor() as cur:
        # the pre-compact messages are untouched, not corrupted or overwritten
        cur.execute("select count(*) from session_messages where session_id=%s", (SESSION,))
        count_before_response = cur.fetchone()[0]
        assert count_before_response == 4  # from FIRST_TURN + SECOND_TURN only
        # the compacted turn's row still exists (a turn always gets a row)
        cur.execute("select dedup_complete from raw_data where dedupe_key=%s", ("req_TEST_COMPACT",))
        assert cur.fetchone() is not None
        # and the divergence was logged at WARNING, not silently ignored
        # (this is what Task 9's explicit _dedup_log call on
        # divergence_detected produces -- before that fix, nothing in the
        # ingest path logged divergence at all, since only step
        # *exceptions* were logged, and a real divergence isn't one)
        cur.execute("select level from logs where session_id=%s and event=%s and level='WARNING'",
                     (SESSION, "dedup_issue"))
        assert len(cur.fetchall()) >= 1

        # The whole point of Task 9's review finding: this is the first
        # test exercising a TRUE end-to-end divergence through
        # store.ingest() (not just adjacent non-divergent redelivery, and
        # not just unit-level dedup.append_messages divergence). Confirm
        # the compacted turn's own content is actually recoverable via
        # the inline fallback -- not just that a row exists.
        cur.execute("select data from raw_data where dedupe_key=%s", ("req_TEST_COMPACT",))
        data = cur.fetchone()[0]
        assert data is not None
        assert data["messages"][0]["content"] == [{"type": "text", "text": "CLAUDE.md context"}]
        assert data["messages"][1]["content"] == [
            {"type": "text", "text": "This session is being continued from a previous conversation..."}
        ]
        assert data["response_content"] == [{"type": "text", "text": "continuing..."}]


def test_repeated_turns_do_not_grow_dedup_tables_linearly(dsn):
    # The concrete proof this redesign achieves its goal: a third turn
    # reusing the same system/tools content adds no new value rows,
    # only cheap per-turn refs -- unlike the old verbatim-per-turn
    # storage, where turn 5 of a real session was 99.9% duplicate bytes.
    store.ingest(FIRST_TURN, dsn)
    store.ingest(SECOND_TURN, dsn)
    with psycopg.connect(dsn) as conn, conn.cursor() as cur:
        cur.execute("select count(*) from session_system_chunks where session_id=%s", (SESSION,))
        chunk_rows_after_two_turns = cur.fetchone()[0]
        cur.execute("select count(*) from session_tool_versions where session_id=%s", (SESSION,))
        tool_rows_after_two_turns = cur.fetchone()[0]

    third_turn = dict(SECOND_TURN)
    third_turn["ts"] = 1782980300.0
    third_turn["request"] = dict(SECOND_TURN["request"])
    third_turn["request"]["body"] = dict(SECOND_TURN["request"]["body"])
    third_turn["request"]["body"]["messages"] = SECOND_TURN["request"]["body"]["messages"] + [
        {"role": "assistant", "content": [{"type": "text", "text": "hi again"}]},
        {"role": "user", "content": "third message"},
    ]
    third_turn["response"] = dict(SECOND_TURN["response"])
    third_turn["response"]["headers"] = {"request-id": "req_TEST_THIRD"}
    third_turn["response"]["body"] = dict(SECOND_TURN["response"]["body"])
    third_turn["response"]["body"]["id"] = "msg_3"

    store.ingest(third_turn, dsn)
    with psycopg.connect(dsn) as conn, conn.cursor() as cur:
        cur.execute("select count(*) from session_system_chunks where session_id=%s", (SESSION,))
        assert cur.fetchone()[0] == chunk_rows_after_two_turns  # unchanged -- identical content reused
        cur.execute("select count(*) from session_tool_versions where session_id=%s", (SESSION,))
        assert cur.fetchone()[0] == tool_rows_after_two_turns  # unchanged


COUNT_TOKENS_TURN = {
    # Real mitmproxy captures forward /v1/messages/count_tokens calls too --
    # same session header, a messages[] history in the request body -- but
    # the response body has no `content` at all (just a token estimate),
    # so it is NOT a real message-producing turn (review finding C1).
    "ts": 1782980005.0,
    "request": {
        "method": "POST", "host": "api.anthropic.com", "path": "/v1/messages/count_tokens",
        "headers": {"x-claude-code-session-id": SESSION},
        "body": {
            "model": "claude-opus-4-8",
            "system": [{"type": "text", "text": "instructions"}],
            "tools": [{"name": "Bash", "description": "runs bash"}],
            "messages": [
                {"role": "user", "content": "hello"},
                {"role": "assistant", "content": [{"type": "text", "text": "hi there"}]},
                {"role": "user", "content": "again"},
            ],
        },
    },
    "response": {
        "status": 200,
        "headers": {"request-id": "req_TEST_COUNT_TOKENS"},
        "is_stream": False,
        "body": {"input_tokens": 42},  # no "content" key -- count_tokens shape
    },
}


def test_count_tokens_call_bypasses_dedup_and_does_not_phantom_append(dsn):
    # Review finding C1: a count_tokens call (or a non-200 error/retry
    # response) carries the session header and a messages[] history just
    # like a real turn, but must NOT run through the dedup/append
    # pipeline. Before the fix, `reconstruct_response` would return
    # content=[] for it, append_response_message would insert an empty
    # phantom assistant message at the next session_messages position,
    # and the REAL next turn's append would then silently no-op via
    # `on conflict (session_id, position) do nothing` -- permanently
    # losing that turn's content and diverging every turn after it.
    store.ingest(FIRST_TURN, dsn)
    count_result = store.ingest(COUNT_TOKENS_TURN, dsn)
    store.ingest(SECOND_TURN, dsn)

    assert count_result["session_id"] == SESSION

    with psycopg.connect(dsn) as conn, conn.cursor() as cur:
        # exactly the two real turns' messages -- no phantom entry
        # inserted by the count_tokens call in between
        cur.execute(
            "select position from session_messages where session_id=%s order by position",
            (SESSION,),
        )
        assert [r[0] for r in cur.fetchall()] == [0, 1, 2, 3]

        # SECOND_TURN's response appended cleanly -- not falsely flagged
        # as diverged just because a count_tokens call happened in between
        cur.execute(
            "select data, dedup_complete, response_msg_pos from raw_data where dedupe_key=%s",
            ("req_TEST_SECOND",),
        )
        data, dedup_complete, response_msg_pos = cur.fetchone()
        assert dedup_complete is True
        assert response_msg_pos == 3       # clean append position, not re-routed
        assert data is None                # clean append, NOT inline fallback

        # the count_tokens call itself still produced a raw_data row via
        # the inline-fallback path -- never-drop-a-turn still holds for it
        cur.execute(
            "select data, dedup_complete, response_msg_pos from raw_data where dedupe_key=%s",
            ("req_TEST_COUNT_TOKENS",),
        )
        ct_data, ct_dedup_complete, ct_response_msg_pos = cur.fetchone()
        assert ct_dedup_complete is True
        assert ct_response_msg_pos is None  # never touched session_messages
        assert ct_data is not None
        assert ct_data["messages"][-1]["content"] == [{"type": "text", "text": "again"}]
        assert ct_data["response_content"] == []  # count_tokens response has no content

        # turn_count only bumps for real message-producing turns
        cur.execute("select turn_count from sessions where session_id=%s", (SESSION,))
        assert cur.fetchone()[0] == 2  # FIRST_TURN + SECOND_TURN only, not the count_tokens call

        # ...and neither does token_counters. finalize_dedup runs for EVERY
        # ingested record (it marks dedup_complete), and it used to do the
        # token_counters insert unconditionally too -- so every non-message
        # record wrote an all-zero, model-less counter row. In production
        # that reached 4156 junk rows, 89% of the table, quietly skewing any
        # aggregate that didn't filter `model is not null`. The insert now
        # lives in insert_token_counters, gated on is_message_call.
        cur.execute(
            "select count(*) from token_counters tc join raw_data r on r.id = tc.raw_id "
            "where r.dedupe_key = %s",
            ("req_TEST_COUNT_TOKENS",),
        )
        assert cur.fetchone()[0] == 0

        # the two real turns still get theirs -- the gate must not over-reach
        cur.execute(
            "select count(*) from token_counters tc join raw_data r on r.id = tc.raw_id "
            "where r.dedupe_key in ('req_TEST_FIRST', 'req_TEST_SECOND')"
        )
        assert cur.fetchone()[0] == 2


def test_isolated_message_append_failure_falls_back_to_inline_not_silently_lost(dsn, monkeypatch):
    # Review finding I3: dedup.append_messages can raise internally --
    # caught by dedup.py's OWN inner try/except (logged there, not
    # surfaced via divergence_detected, which stays False). Before this
    # fix, needs_inline_fallback was only ever set from
    # divergence_detected, so an isolated append_messages failure meant
    # this turn's content was written to NEITHER session_messages (the
    # append never happened) NOR raw_data.data (no fallback triggered) --
    # while finalize_dedup still marked dedup_complete=true, permanently
    # losing the turn with no redelivery repair possible.
    def _boom(*args, **kwargs):
        raise RuntimeError("simulated append failure")

    monkeypatch.setattr(dedup, "append_messages", _boom)

    result = store.ingest(FIRST_TURN, dsn)
    assert result["inserted"] is True

    with psycopg.connect(dsn) as conn, conn.cursor() as cur:
        cur.execute(
            "select data, dedup_complete, response_msg_pos from raw_data where session_id=%s",
            (SESSION,),
        )
        data, dedup_complete, response_msg_pos = cur.fetchone()
        assert dedup_complete is True  # a turn always gets a row, marked complete
        assert response_msg_pos is None  # the append never actually happened
        assert data is not None  # recoverable via inline fallback, not silently lost
        assert data["messages"][0]["content"] == [{"type": "text", "text": "hello"}]
        assert data["response_content"] == [{"type": "text", "text": "hi there"}]
        # the append_messages failure means session_messages never got this turn's rows
        cur.execute("select count(*) from session_messages where session_id=%s", (SESSION,))
        assert cur.fetchone()[0] == 0


def test_turn_count_bumps_exactly_once_across_crash_and_redelivery(dsn, monkeypatch):
    # Metadata-only finding: simulates a crash between run_dedup_for_turn's
    # own internal commit (the append-only log work is already durable)
    # and this raw_data row's own finalize_dedup commit. Before the fix,
    # `if inserted and is_message_call(...)` meant the redelivered retry
    # (inserted=False, since insert_raw_shell hits `on conflict`) never
    # bumped turn_count for a genuine, real message-producing turn being
    # completed for the first time -- permanently under-counting.
    calls = []
    original_finalize = store.finalize_dedup

    def _finalize_wrapper(*args, **kwargs):
        if not calls:
            calls.append(1)
            raise RuntimeError("simulated crash before finalize_dedup's commit")
        return original_finalize(*args, **kwargs)

    monkeypatch.setattr(store, "finalize_dedup", _finalize_wrapper)

    # First attempt "crashes": RuntimeError is not psycopg.OperationalError,
    # so ingest()'s retry loop does NOT retry it -- it rolls back (undoing
    # the in-progress turn_count bump attempt from this same transaction)
    # and re-raises immediately.
    with pytest.raises(RuntimeError):
        store.ingest(FIRST_TURN, dsn)

    with psycopg.connect(dsn) as conn, conn.cursor() as cur:
        cur.execute("select dedup_complete from raw_data where session_id=%s", (SESSION,))
        assert cur.fetchone()[0] is False  # finalize never committed
        cur.execute("select turn_count from sessions where session_id=%s", (SESSION,))
        assert cur.fetchone()[0] == 0  # rolled back, not bumped by the crashed attempt
        # but the dedup work itself (run_dedup_for_turn's own transaction)
        # already committed durably before the simulated crash point
        cur.execute("select count(*) from session_messages where session_id=%s", (SESSION,))
        assert cur.fetchone()[0] == 2

    # Real capture client redelivers the exact same record after the crash.
    store.ingest(FIRST_TURN, dsn)

    with psycopg.connect(dsn) as conn, conn.cursor() as cur:
        cur.execute("select dedup_complete from raw_data where session_id=%s", (SESSION,))
        assert cur.fetchone()[0] is True
        cur.execute("select turn_count from sessions where session_id=%s", (SESSION,))
        assert cur.fetchone()[0] == 1  # bumped exactly once -- not 0, not 2
        cur.execute("select count(*) from session_messages where session_id=%s", (SESSION,))
        assert cur.fetchone()[0] == 2  # redelivery repaired cleanly, no duplicate rows


def _drain_queue():
    drained = []
    while True:
        try:
            drained.append(ORCHESTRATOR_QUEUE.get_nowait())
        except queue_module.Empty:
            break
    return drained


def test_ingest_enqueues_raw_id_for_a_real_message_call(dsn):
    _drain_queue()
    result = store.ingest(FIRST_TURN, dsn)
    assert _drain_queue() == [result["raw_id"]]


def test_ingest_does_not_enqueue_when_dedup_complete_never_commits(dsn, monkeypatch):
    _drain_queue()
    original_finalize = store.finalize_dedup
    calls = {"n": 0}

    def _finalize_then_raise(*args, **kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("simulated crash before commit")
        return original_finalize(*args, **kwargs)

    monkeypatch.setattr(store, "finalize_dedup", _finalize_then_raise)

    with pytest.raises(RuntimeError):
        store.ingest(FIRST_TURN, dsn)
    assert _drain_queue() == []  # crashed before the commit -- must not have enqueued

    monkeypatch.setattr(store, "finalize_dedup", original_finalize)
    result = store.ingest(FIRST_TURN, dsn)  # redelivery, now succeeds
    assert _drain_queue() == [result["raw_id"]]  # exactly one enqueue total, not two


def test_ingest_does_not_enqueue_for_non_message_call(dsn):
    non_message_rec = {
        "ts": 1782980020.0,
        "request": {
            "method": "POST", "url": "https://api.anthropic.com/v1/count_tokens",
            "host": "api.anthropic.com", "path": "/v1/count_tokens",
            "headers": {"x-claude-code-session-id": SESSION},
            "body": {"model": "claude-opus-4-8", "messages": [{"role": "user", "content": "hi"}]},
        },
        "response": {"status": 200, "headers": {"request-id": "req_TEST_COUNT"}, "is_stream": False,
                      "body": {"input_tokens": 5}},
    }
    _drain_queue()
    store.ingest(non_message_rec, dsn)
    assert _drain_queue() == []


def test_nul_bytes_in_captured_content_do_not_lose_the_turn(dsn):
    """Real traffic contains \\u0000 -- a Read of a binary file lands verbatim
    in a tool_result. Postgres cannot store it in text/jsonb, and before
    strip_nuls that rejected the whole write: the shell row was already
    committed, dedup then failed, so raw_data.data stayed NULL and the content
    was stored nowhere. dedup_complete stayed false too, so every redelivery
    failed identically -- a permanent loss, not a retryable one. 35 of 99
    message turns were lost this way in a single day."""
    import copy
    rec = copy.deepcopy(FIRST_TURN)
    rec["response"]["headers"]["request-id"] = "req_TEST_NUL"
    rec["request"]["body"]["messages"][0]["content"] = "before\x00after"

    result = store.ingest(rec, dsn)

    with psycopg.connect(dsn) as conn, conn.cursor() as cur:
        cur.execute("select dedup_complete from raw_data where id=%s", (result["raw_id"],))
        assert cur.fetchone()[0] is True, "turn must complete, not fail on the NUL"
        cur.execute(
            "select content::text from session_messages where first_seen_raw_id=%s order by position",
            (result["raw_id"],))
        stored = " ".join(r[0] for r in cur.fetchall())
    assert "beforeafter" in stored   # NUL stripped, surrounding text kept
    assert "\\u0000" not in stored


def test_sub_agent_history_does_not_collide_with_main_thread(dsn):
    """One x-claude-code-session-id covers MANY independent conversations:
    sub-agents run in the same CLI process and inherit the session header
    (one real session had 54 distinct agents). Before agent_id scoping,
    session_messages was keyed on (session_id, position) alone, so the main
    thread claimed the positions and every sub-agent turn mismatched at
    position 0 -- misread as "history divergence" and dumped to the inline
    fallback, where the orchestrator never looks. That was the bulk of the
    ~75% analysis gap."""
    import copy
    store.ingest(FIRST_TURN, dsn)   # main thread, no agent header

    sub = copy.deepcopy(FIRST_TURN)
    sub["request"]["headers"]["x-claude-code-agent-id"] = "agent_TEST_1"
    sub["response"]["headers"]["request-id"] = "req_TEST_SUBAGENT"
    # A genuinely different conversation -- shares nothing with the main thread.
    sub["request"]["body"]["messages"] = [
        {"role": "user", "content": "Perform a web search for the query: X"}]
    sub["response"]["body"]["content"] = [{"type": "text", "text": "search done"}]

    result = store.ingest(sub, dsn)

    with psycopg.connect(dsn) as conn, conn.cursor() as cur:
        # The sub-agent turn must be dedup'd normally, NOT dumped inline.
        cur.execute("select data, dedup_complete, agent_id from raw_data where id=%s",
                    (result["raw_id"],))
        data, complete, agent_id = cur.fetchone()
        assert agent_id == "agent_TEST_1"
        assert complete is True
        assert data is None, "sub-agent turn must not fall back to inline storage"

        # Each conversation keeps its own position sequence from 0.
        cur.execute(
            "select coalesce(agent_id,'main'), array_agg(position order by position) "
            "from session_messages where session_id=%s group by 1 order by 1",
            (SESSION,))
        by_agent = dict(cur.fetchall())
    assert by_agent["agent_TEST_1"] == [0, 1]
    assert by_agent["main"] == [0, 1]


def test_client_filled_tool_defaults_repair_instead_of_diverging(dsn):
    """We store the assistant message from the RESPONSE stream, where the model
    emits only the tool parameters it set. The client replays that same message
    with omitted optional parameters filled in (e.g. replace_all: False). One
    extra key changes the hash, so the prefix match stopped at the last stored
    position and the turn diverged -- and because the log then stopped growing,
    every later turn in that session diverged too. A permanent cascade from a
    single filled-in default. The stored row is now rewritten to the client's
    canonical form, which is what all future turns will resend."""
    import copy
    first = copy.deepcopy(FIRST_TURN)
    first["response"]["body"]["content"] = [
        {"type": "tool_use", "id": "toolu_1", "name": "Edit",
         "input": {"file_path": "a.py", "old_string": "x", "new_string": "y"}},
    ]
    store.ingest(first, dsn)

    second = copy.deepcopy(SECOND_TURN)
    second["request"]["body"]["messages"] = [
        {"role": "user", "content": "hello"},
        # the client's replay -- same tool call, plus the default it filled in
        {"role": "assistant", "content": [
            {"type": "tool_use", "id": "toolu_1", "name": "Edit",
             "input": {"file_path": "a.py", "old_string": "x", "new_string": "y",
                       "replace_all": False}}]},
        {"role": "user", "content": "again"},
    ]
    result = store.ingest(second, dsn)

    with psycopg.connect(dsn) as conn, conn.cursor() as cur:
        cur.execute("select data, response_msg_pos from raw_data where id=%s", (result["raw_id"],))
        data, response_msg_pos = cur.fetchone()
        assert data is None, "must append cleanly, not fall back to inline"
        assert response_msg_pos == 3
        # the stored message was rewritten to the client's canonical form
        cur.execute("select content from session_messages where session_id=%s and position=1",
                    (SESSION,))
        stored = cur.fetchone()[0]
        assert stored["content"][0]["input"]["replace_all"] is False
        cur.execute("select count(*) from session_messages where session_id=%s", (SESSION,))
        assert cur.fetchone()[0] == 4      # no duplicate, no phantom row


def test_a_genuinely_changed_tool_input_still_diverges(dsn):
    """The repair above must not swallow real divergence: a CHANGED value is
    not a filled-in default."""
    import copy
    first = copy.deepcopy(FIRST_TURN)
    first["response"]["body"]["content"] = [
        {"type": "tool_use", "id": "toolu_1", "name": "Edit",
         "input": {"file_path": "a.py", "old_string": "x"}},
    ]
    store.ingest(first, dsn)

    second = copy.deepcopy(SECOND_TURN)
    second["request"]["body"]["messages"] = [
        {"role": "user", "content": "hello"},
        {"role": "assistant", "content": [
            {"type": "tool_use", "id": "toolu_1", "name": "Edit",
             "input": {"file_path": "COMPLETELY-DIFFERENT.py", "old_string": "x"}}]},
        {"role": "user", "content": "again"},
    ]
    result = store.ingest(second, dsn)

    with psycopg.connect(dsn) as conn, conn.cursor() as cur:
        cur.execute("select data from raw_data where id=%s", (result["raw_id"],))
        assert cur.fetchone()[0] is not None, "real divergence must still go inline"


def test_parse_issues_on_non_message_traffic_are_not_errors(dsn):
    """Claude Desktop telemetry (usage polling, event logging, plugin lists)
    goes through the same parser as a real turn, so it reports every
    /v1/messages field as missing -- fields it was never supposed to have.
    At ERROR that produced 16.8k rows: ~61% of the logs table, unbounded, and
    it buried three genuine production bugs found the same day. Expected
    absences on non-message traffic are DEBUG; the same issue on a real turn
    keeps its severity, because there it is a defect."""
    telemetry = {
        "ts": 1782980099.0,
        "request": {"method": "POST", "host": "api.anthropic.com",
                     "path": "/api/event_logging/v2/batch",
                     "headers": {"x-claude-code-session-id": SESSION}, "body": {}},
        "response": {"status": 200, "headers": {"request-id": "req_TEST_TELEMETRY"},
                      "is_stream": False, "body": {"ok": True}},
    }
    store.ingest(telemetry, dsn)
    store.ingest(FIRST_TURN, dsn)

    with psycopg.connect(dsn) as conn, conn.cursor() as cur:
        cur.execute(
            "select count(*) from logs where session_id=%s and event='parse_issue' "
            "and level in ('ERROR','WARNING')", (SESSION,))
        noisy = cur.fetchone()[0]
        cur.execute(
            "select count(*) from logs where session_id=%s and event='parse_issue'",
            (SESSION,))
        total = cur.fetchone()[0]
    assert total == 0, "telemetry parse issues must not be written at all"
    assert noisy == 0


SIDE_CHANNEL_INSTR = ("Describe your most recent action in 3-5 words using present "
                       "tense (-ing). Name the file or function, not the tool.")


def test_side_channel_polluted_history_is_repaired_not_diverged(dsn):
    """Claude Code makes side-channel calls (e.g. the status-line summary) that
    resend the SAME conversation with an instruction glued onto the last user
    message. That polluted copy lands in the append-only log first; every later
    real turn sends the clean version, mismatches mid-history, and diverges.
    173 of 200 sampled unrecoverable turns had exactly this shape."""
    import copy
    side = copy.deepcopy(FIRST_TURN)
    side["response"]["headers"]["request-id"] = "req_TEST_SIDECHANNEL"
    side["request"]["body"]["messages"] = [
        {"role": "user", "content": [
            {"type": "text", "text": "hello"},
            {"type": "text", "text": SIDE_CHANNEL_INSTR}]},
    ]
    store.ingest(side, dsn)

    real = copy.deepcopy(SECOND_TURN)
    real["request"]["body"]["messages"] = [
        {"role": "user", "content": [{"type": "text", "text": "hello"}]},   # clean
        {"role": "assistant", "content": [{"type": "text", "text": "hi there"}]},
        {"role": "user", "content": "again"},
    ]
    result = store.ingest(real, dsn)

    with psycopg.connect(dsn) as conn, conn.cursor() as cur:
        cur.execute("select data from raw_data where id=%s", (result["raw_id"],))
        assert cur.fetchone()[0] is None, "must append cleanly, not fall back to inline"
        cur.execute("select content from session_messages where session_id=%s and position=0",
                    (SESSION,))
        stored = cur.fetchone()[0]
    texts = [b.get("text") for b in stored["content"]]
    assert texts == ["hello"], f"injected instruction should be gone, got {texts}"


def test_a_real_extra_user_message_block_still_diverges(dsn):
    """The repair must not swallow a genuine difference: extra text that is NOT
    a known side-channel instruction is real divergence."""
    import copy
    first = copy.deepcopy(FIRST_TURN)
    first["request"]["body"]["messages"] = [
        {"role": "user", "content": [
            {"type": "text", "text": "hello"},
            {"type": "text", "text": "and something the user really typed"}]},
    ]
    store.ingest(first, dsn)

    second = copy.deepcopy(SECOND_TURN)
    second["request"]["body"]["messages"] = [
        {"role": "user", "content": [{"type": "text", "text": "hello"}]},
        {"role": "assistant", "content": [{"type": "text", "text": "hi there"}]},
        {"role": "user", "content": "again"},
    ]
    result = store.ingest(second, dsn)

    with psycopg.connect(dsn) as conn, conn.cursor() as cur:
        cur.execute("select data from raw_data where id=%s", (result["raw_id"],))
        assert cur.fetchone()[0] is not None, "real divergence must still go inline"


def test_side_channel_call_never_enters_the_log(dsn):
    """The durable fix: a side-channel call is kept out of session_messages
    entirely, like a count_tokens call. Repairing after the fact only fixed the
    request half -- its 3-5 word summary RESPONSE still occupied the position
    the real assistant message belongs at, which kept the session diverged."""
    import copy
    store.ingest(FIRST_TURN, dsn)

    side = copy.deepcopy(SECOND_TURN)
    side["response"]["headers"]["request-id"] = "req_TEST_SC_EXCLUDED"
    side["request"]["body"]["messages"] = [
        {"role": "user", "content": "hello"},
        {"role": "assistant", "content": [{"type": "text", "text": "hi there"}]},
        {"role": "user", "content": [{"type": "text", "text": SIDE_CHANNEL_INSTR}]},
    ]
    side["response"]["body"]["content"] = [{"type": "text", "text": "Editing analysis.py"}]
    result = store.ingest(side, dsn)

    with psycopg.connect(dsn) as conn, conn.cursor() as cur:
        cur.execute("select data, response_msg_pos from raw_data where id=%s", (result["raw_id"],))
        data, pos = cur.fetchone()
        assert data is not None, "side-channel call must be stored inline"
        assert pos is None, "it must not claim a session_messages position"
        # the log still holds only the real turn's two messages
        cur.execute("select count(*) from session_messages where session_id=%s", (SESSION,))
        assert cur.fetchone()[0] == 2
        # ...but it is still counted for tokens
        cur.execute("select count(*) from token_counters where raw_id=%s", (result["raw_id"],))
        assert cur.fetchone()[0] == 1, "a side-channel call still consumes tokens"

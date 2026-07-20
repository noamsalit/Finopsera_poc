import psycopg
import pytest
from psycopg.types.json import Jsonb

from orchestrator.context import fetch_turn_context

TEST_DSN = "host=localhost port=5432 dbname=finops user=finops_admin password=finops_admin_dev connect_timeout=3"
SESSION = "TEST-SESSION-ORCHESTRATOR-CONTEXT"


def _cleanup(conn):
    with conn.cursor() as cur:
        cur.execute("delete from session_messages where session_id=%s", (SESSION,))
        cur.execute("delete from raw_data where session_id=%s", (SESSION,))
        cur.execute("delete from sessions where session_id=%s", (SESSION,))
    conn.commit()


@pytest.fixture()
def conn():
    try:
        c = psycopg.connect(TEST_DSN)
    except Exception:
        pytest.skip("Postgres not reachable as finops_admin on localhost:5432")
    _cleanup(c)
    yield c
    _cleanup(c)
    c.close()


def _seed_session_and_raw(cur, raw_id):
    cur.execute(
        "insert into sessions (session_id, account_user) values (%s, %s) on conflict do nothing",
        (SESSION, "test-user"),
    )
    cur.execute(
        """insert into raw_data (id, session_id, path, dedupe_key, captured_at)
           overriding system value
           values (%s, %s, '/v1/messages', %s, now())
           on conflict (id) do nothing""",
        (raw_id, SESSION, f"dedupe-{raw_id}"),
    )


def test_returns_empty_pieces_and_tool_calls_for_inline_fallback_turn(conn):
    with conn.cursor() as cur:
        _seed_session_and_raw(cur, 90001)
    conn.commit()

    session_id, pieces, tool_calls = fetch_turn_context(conn.cursor(), 90001)

    assert session_id == SESSION
    assert pieces == []
    assert tool_calls == []


def test_concatenates_text_pieces_for_the_turn(conn):
    with conn.cursor() as cur:
        _seed_session_and_raw(cur, 90002)
        cur.execute(
            """insert into session_messages (session_id, position, role, content, content_hash, first_seen_raw_id)
               values (%s, 0, 'user', %s, 'h0', 90002), (%s, 1, 'assistant', %s, 'h1', 90002)""",
            (
                SESSION,
                Jsonb({"role": "user", "content": [{"type": "text", "text": "What does foo.py do?"}]}),
                SESSION,
                Jsonb({"role": "assistant", "content": [{"type": "text", "text": "It parses logs."}]}),
            ),
        )
    conn.commit()

    session_id, pieces, tool_calls = fetch_turn_context(conn.cursor(), 90002)

    assert session_id == SESSION
    assert pieces == [(90002, "What does foo.py do?\n\nIt parses logs.")]
    assert tool_calls == []


def test_extracts_tool_use_blocks_as_tool_calls(conn):
    with conn.cursor() as cur:
        _seed_session_and_raw(cur, 90003)
        cur.execute(
            """insert into session_messages (session_id, position, role, content, content_hash, first_seen_raw_id)
               values (%s, 0, 'assistant', %s, 'h0', 90003)""",
            (
                SESSION,
                Jsonb({"role": "assistant", "content": [
                    {"type": "tool_use", "id": "toolu_1", "name": "Read", "input": {"path": "foo.py"}},
                ]}),
            ),
        )
    conn.commit()

    session_id, pieces, tool_calls = fetch_turn_context(conn.cursor(), 90003)

    assert tool_calls == [{"name": "Read", "input": {"path": "foo.py"}}]
    assert pieces == []


def test_only_returns_rows_first_seen_by_this_raw_id(conn):
    with conn.cursor() as cur:
        _seed_session_and_raw(cur, 90004)
        _seed_session_and_raw(cur, 90005)
        cur.execute(
            """insert into session_messages (session_id, position, role, content, content_hash, first_seen_raw_id)
               values (%s, 0, 'user', %s, 'h0', 90004), (%s, 1, 'user', %s, 'h1', 90005)""",
            (
                SESSION,
                Jsonb({"role": "user", "content": [{"type": "text", "text": "turn one"}]}),
                SESSION,
                Jsonb({"role": "user", "content": [{"type": "text", "text": "turn two"}]}),
            ),
        )
    conn.commit()

    _, pieces, _ = fetch_turn_context(conn.cursor(), 90005)

    assert pieces == [(90005, "turn two")]

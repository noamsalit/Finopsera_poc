import psycopg
import pytest
from psycopg.types.json import Jsonb

import dedup

DSN = "host=localhost port=5432 dbname=finops user=finops_admin password=finops_admin_dev connect_timeout=3"
SESSION = "TEST-SESSION-DEDUP"


def _cleanup(conn):
    with conn.cursor() as cur:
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
def conn():
    try:
        c = psycopg.connect(DSN)
    except Exception:
        pytest.skip("Postgres not reachable as finops_admin on localhost:5432 "
                     "(docker compose -f ../attribution/docker-compose.yml up -d, "
                     "attribution/sql/004_dedup_schema.sql applied)")
    _cleanup(c)
    yield c
    _cleanup(c)
    c.close()


def _insert_raw_stub(conn, dedupe_key):
    with conn.cursor() as cur:
        cur.execute(
            "insert into sessions (session_id) values (%s) on conflict (session_id) do nothing",
            (SESSION,),
        )
        cur.execute(
            "insert into raw_data (dedupe_key, session_id, request_meta, response_meta) "
            "values (%s, %s, %s, %s) returning id",
            (dedupe_key, SESSION, Jsonb({}), Jsonb({})),
        )
        raw_id = cur.fetchone()[0]
    conn.commit()
    return raw_id


def test_upsert_system_chunks_inserts_new_values_once(conn):
    raw_id = _insert_raw_stub(conn, "dk-1")
    chunks = [{"type": "text", "text": "static instructions"}]
    with conn.cursor() as cur:
        dedup.upsert_system_chunks(cur, SESSION, raw_id, chunks)
    conn.commit()
    with conn.cursor() as cur:
        cur.execute("select count(*) from session_system_chunks where session_id=%s", (SESSION,))
        assert cur.fetchone()[0] == 1
        cur.execute("select count(*) from raw_data_system_refs where raw_id=%s", (raw_id,))
        assert cur.fetchone()[0] == 1


def test_upsert_system_chunks_reuses_identical_value_across_turns(conn):
    raw_id_1 = _insert_raw_stub(conn, "dk-2a")
    raw_id_2 = _insert_raw_stub(conn, "dk-2b")
    chunks = [{"type": "text", "text": "static instructions"}]
    with conn.cursor() as cur:
        dedup.upsert_system_chunks(cur, SESSION, raw_id_1, chunks)
    conn.commit()
    with conn.cursor() as cur:
        dedup.upsert_system_chunks(cur, SESSION, raw_id_2, chunks)
    conn.commit()
    with conn.cursor() as cur:
        # one value row despite two turns referencing it
        cur.execute("select count(*) from session_system_chunks where session_id=%s", (SESSION,))
        assert cur.fetchone()[0] == 1
        cur.execute("select count(*) from raw_data_system_refs where session_id=%s", (SESSION,))
        assert cur.fetchone()[0] == 2


def test_upsert_system_chunks_detects_a_real_change(conn):
    raw_id_1 = _insert_raw_stub(conn, "dk-3a")
    raw_id_2 = _insert_raw_stub(conn, "dk-3b")
    with conn.cursor() as cur:
        dedup.upsert_system_chunks(cur, SESSION, raw_id_1, [{"type": "text", "text": "v1"}])
    conn.commit()
    with conn.cursor() as cur:
        dedup.upsert_system_chunks(cur, SESSION, raw_id_2, [{"type": "text", "text": "v2"}])
    conn.commit()
    with conn.cursor() as cur:
        cur.execute("select count(*) from session_system_chunks where session_id=%s", (SESSION,))
        assert cur.fetchone()[0] == 2  # both values preserved, not overwritten


def test_upsert_tool_versions_inserts_new_values_once(conn):
    raw_id = _insert_raw_stub(conn, "dk-4")
    tools = [{"name": "Bash", "description": "runs bash"}]
    with conn.cursor() as cur:
        dedup.upsert_tool_versions(cur, SESSION, raw_id, tools)
    conn.commit()
    with conn.cursor() as cur:
        cur.execute("select count(*) from session_tool_versions where session_id=%s", (SESSION,))
        assert cur.fetchone()[0] == 1
        cur.execute("select count(*) from raw_data_tool_refs where raw_id=%s", (raw_id,))
        assert cur.fetchone()[0] == 1


def test_upsert_tool_versions_reuses_identical_value_across_turns(conn):
    raw_id_1 = _insert_raw_stub(conn, "dk-5a")
    raw_id_2 = _insert_raw_stub(conn, "dk-5b")
    tools = [{"name": "Bash", "description": "runs bash"}]
    with conn.cursor() as cur:
        dedup.upsert_tool_versions(cur, SESSION, raw_id_1, tools)
    conn.commit()
    with conn.cursor() as cur:
        dedup.upsert_tool_versions(cur, SESSION, raw_id_2, tools)
    conn.commit()
    with conn.cursor() as cur:
        cur.execute("select count(*) from session_tool_versions where session_id=%s", (SESSION,))
        assert cur.fetchone()[0] == 1


def test_upsert_tool_versions_tolerant_of_reordering(conn):
    # Anthropic's own docs confirm tools can be reordered between turns
    # without semantic change -- keying by name (not array position)
    # must mean reordering never produces a spurious "new version."
    raw_id_1 = _insert_raw_stub(conn, "dk-6a")
    raw_id_2 = _insert_raw_stub(conn, "dk-6b")
    with conn.cursor() as cur:
        dedup.upsert_tool_versions(cur, SESSION, raw_id_1,
            [{"name": "Bash", "description": "b"}, {"name": "Read", "description": "r"}])
    conn.commit()
    with conn.cursor() as cur:
        dedup.upsert_tool_versions(cur, SESSION, raw_id_2,
            [{"name": "Read", "description": "r"}, {"name": "Bash", "description": "b"}])
    conn.commit()
    with conn.cursor() as cur:
        cur.execute("select count(*) from session_tool_versions where session_id=%s", (SESSION,))
        assert cur.fetchone()[0] == 2  # not 4 -- reordering didn't create duplicates


def test_append_messages_first_turn_appends_everything_new(conn):
    raw_id = _insert_raw_stub(conn, "dk-7")
    incoming = [{"role": "user", "content": [{"type": "text", "text": "hi"}]}]
    with conn.cursor() as cur:
        pos, divergence = dedup.append_messages(cur, SESSION, raw_id, incoming)
    conn.commit()
    assert divergence is False
    assert pos == 0
    with conn.cursor() as cur:
        cur.execute("select position, role from session_messages where session_id=%s order by position", (SESSION,))
        assert cur.fetchall() == [(0, "user")]


def test_append_messages_second_turn_only_appends_the_new_ones(conn):
    raw_id_1 = _insert_raw_stub(conn, "dk-8a")
    raw_id_2 = _insert_raw_stub(conn, "dk-8b")
    msg0 = {"role": "user", "content": [{"type": "text", "text": "hi"}]}
    msg1 = {"role": "assistant", "content": [{"type": "text", "text": "hello"}]}
    msg2 = {"role": "user", "content": [{"type": "text", "text": "again"}]}
    with conn.cursor() as cur:
        dedup.append_messages(cur, SESSION, raw_id_1, [msg0])
    conn.commit()
    with conn.cursor() as cur:
        dedup.append_response_message(cur, SESSION, raw_id_1, 0, msg1["content"])
    conn.commit()
    with conn.cursor() as cur:
        pos, divergence = dedup.append_messages(cur, SESSION, raw_id_2, [msg0, msg1, msg2])
    conn.commit()
    assert divergence is False
    assert pos == 2
    with conn.cursor() as cur:
        cur.execute("select count(*) from session_messages where session_id=%s", (SESSION,))
        assert cur.fetchone()[0] == 3  # msg0, msg1 (response), msg2 -- not duplicated


def test_append_messages_detects_divergence(conn):
    raw_id_1 = _insert_raw_stub(conn, "dk-9a")
    raw_id_2 = _insert_raw_stub(conn, "dk-9b")
    msg0 = {"role": "user", "content": [{"type": "text", "text": "hi"}]}
    with conn.cursor() as cur:
        dedup.append_messages(cur, SESSION, raw_id_1, [msg0])
    conn.commit()
    # simulates a /compact: the resent history no longer contains msg0 at all
    replaced = {"role": "user", "content": [{"type": "text", "text": "continued from a previous conversation..."}]}
    with conn.cursor() as cur:
        pos, divergence = dedup.append_messages(cur, SESSION, raw_id_2, [replaced])
    conn.commit()
    assert divergence is True
    assert pos is None
    with conn.cursor() as cur:
        cur.execute("select count(*) from session_messages where session_id=%s", (SESSION,))
        assert cur.fetchone()[0] == 1  # nothing corrupted -- msg0 untouched, `replaced` not inserted here


def test_append_response_message_positions_after_history(conn):
    raw_id = _insert_raw_stub(conn, "dk-10")
    with conn.cursor() as cur:
        pos = dedup.append_response_message(cur, SESSION, raw_id, 0, [{"type": "text", "text": "reply"}])
    conn.commit()
    assert pos == 1
    with conn.cursor() as cur:
        cur.execute("select position, role from session_messages where session_id=%s and position=1", (SESSION,))
        assert cur.fetchone() == (1, "assistant")


def test_append_response_message_first_turn_positions_at_zero(conn):
    raw_id = _insert_raw_stub(conn, "dk-11")
    with conn.cursor() as cur:
        pos = dedup.append_response_message(cur, SESSION, raw_id, None, [{"type": "text", "text": "reply"}])
    conn.commit()
    assert pos == 0


def test_round_trip_reconstruction_matches_resent_history(conn):
    # The linchpin of the whole append-only model (per the design's
    # Testing section): a turn's reconstructed response, once stored,
    # must hash-match how the client resends that exact message as
    # history on the next turn -- verified once already against real
    # captured data (session e3a95486) during design review; this test
    # makes it permanent. Synthetic fixture mirroring that real
    # structure (thinking+signature, tool_use) rather than committing
    # actual private captured conversation content into the repo.
    import sse_reconstruct
    turn1_response = {
        "sse_events": [
            {"event": "message_start", "data": {"message": {"id": "msg_rt", "model": "m"}}},
            {"event": "content_block_start", "data": {"index": 0,
             "content_block": {"type": "thinking", "thinking": "", "signature": ""}}},
            {"event": "content_block_delta", "data": {"index": 0,
             "delta": {"type": "thinking_delta", "thinking": "reasoning"}}},
            {"event": "content_block_delta", "data": {"index": 0,
             "delta": {"type": "signature_delta", "signature": "sig123"}}},
            {"event": "content_block_stop", "data": {"index": 0}},
            {"event": "content_block_start", "data": {"index": 1,
             "content_block": {"type": "tool_use", "id": "t1", "name": "Bash", "input": {}}}},
            {"event": "content_block_delta", "data": {"index": 1,
             "delta": {"type": "input_json_delta", "partial_json": '{"command": "ls"}'}}},
            {"event": "content_block_stop", "data": {"index": 1}},
            {"event": "message_delta", "data": {"delta": {"stop_reason": "tool_use"}, "usage": {}}},
        ]
    }
    reconstructed = sse_reconstruct.reconstruct_response(turn1_response)

    # Trim through the exact same public function store.py's ingest() calls
    # (Task 9) before handing response content to dedup -- this test would
    # not have caught Task 9's original bug (passing untrimmed content,
    # signature included) if it used a different trimming path than
    # production code actually does.
    import models
    trimmed_content = models.trim_content_blocks(reconstructed["content"])

    raw_id_1 = _insert_raw_stub(conn, "dk-rt-1")
    with conn.cursor() as cur:
        response_pos = dedup.append_response_message(cur, SESSION, raw_id_1, None, trimmed_content)
    conn.commit()

    # Turn 2 resends that exact assistant message as history (Claude
    # Code's real behavior) -- same trimming applied on the way in, via
    # models.parse_record (simulated here directly).
    resent_message = {"role": "assistant", "content": trimmed_content}
    raw_id_2 = _insert_raw_stub(conn, "dk-rt-2")
    with conn.cursor() as cur:
        pos, divergence = dedup.append_messages(cur, SESSION, raw_id_2, [resent_message])
    conn.commit()

    assert divergence is False
    assert pos == response_pos  # matched, not appended again
    with conn.cursor() as cur:
        cur.execute("select count(*) from session_messages where session_id=%s", (SESSION,))
        assert cur.fetchone()[0] == 1  # confirms it matched rather than duplicated


def test_run_dedup_for_turn_happy_path(conn):
    raw_id = _insert_raw_stub(conn, "dk-12")
    result = dedup.run_dedup_for_turn(
        conn, SESSION, raw_id,
        system_chunks=[{"type": "text", "text": "static"}],
        tools=[{"name": "Bash", "description": "runs bash"}],
        messages=[{"role": "user", "content": [{"type": "text", "text": "hi"}]}],
        response_content=[{"type": "text", "text": "hello"}],
        log_fn=lambda sev, msg: None,
    )
    assert result["divergence_detected"] is False
    assert result["history_upto_pos"] == 0
    assert result["response_msg_pos"] == 1
    with conn.cursor() as cur:
        cur.execute("select count(*) from session_system_chunks where session_id=%s", (SESSION,))
        assert cur.fetchone()[0] == 1
        cur.execute("select count(*) from session_tool_versions where session_id=%s", (SESSION,))
        assert cur.fetchone()[0] == 1
        cur.execute("select count(*) from session_messages where session_id=%s", (SESSION,))
        assert cur.fetchone()[0] == 2


def test_run_dedup_for_turn_one_bad_step_does_not_block_the_others(conn):
    # A malformed tool entry (name is an int, not a string -- content_hash
    # will still succeed since hashing is shape-agnostic, so instead force
    # a real failure: a tool dict that can't be JSON-serialized).
    raw_id = _insert_raw_stub(conn, "dk-13")
    bad_tools = [{"name": "Bash", "description": object()}]  # not JSON-serializable
    logged = []
    result = dedup.run_dedup_for_turn(
        conn, SESSION, raw_id,
        system_chunks=[{"type": "text", "text": "static"}],
        tools=bad_tools,
        messages=[{"role": "user", "content": [{"type": "text", "text": "hi"}]}],
        response_content=[{"type": "text", "text": "hello"}],
        log_fn=lambda sev, msg: logged.append((sev, msg)),
    )
    # tools failed and was logged...
    assert any("tool" in msg.lower() for sev, msg in logged)
    # ...but system chunks and messages still committed
    assert result["history_upto_pos"] == 0
    assert result["response_msg_pos"] == 1
    with conn.cursor() as cur:
        cur.execute("select count(*) from session_system_chunks where session_id=%s", (SESSION,))
        assert cur.fetchone()[0] == 1
        cur.execute("select count(*) from session_tool_versions where session_id=%s", (SESSION,))
        assert cur.fetchone()[0] == 0  # the bad step rolled back, nothing partial

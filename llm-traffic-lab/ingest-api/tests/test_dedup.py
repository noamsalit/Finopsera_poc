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

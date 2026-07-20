import threading

import psycopg
import pytest

from orchestrator.findings import (
    write_turn_finding,
    write_passthrough_classification,
    write_passthrough_task_ids,
)

TEST_DSN = "host=localhost port=5432 dbname=finops user=finops_admin password=finops_admin_dev connect_timeout=3"
SESSION = "TEST-SESSION-ORCHESTRATOR-FINDINGS"


def _cleanup(conn):
    with conn.cursor() as cur:
        cur.execute("delete from worker_findings where session_id=%s", (SESSION,))
        cur.execute("delete from turn_classification where session_id=%s", (SESSION,))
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


def _seed(cur, raw_id):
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


def test_write_turn_finding_inserts_a_row_and_reports_true(conn):
    with conn.cursor() as cur:
        _seed(cur, 91001)
        inserted = write_turn_finding(cur, 91001, SESSION, "ticket_id_regex", "task_ids", [{"ticket_id": "X-1"}])
    conn.commit()

    assert inserted is True
    with conn.cursor() as cur:
        cur.execute("select scope, worker_name, target, result from worker_findings where raw_id=%s", (91001,))
        row = cur.fetchone()
    assert row == ("turn", "ticket_id_regex", "task_ids", [{"ticket_id": "X-1"}])


def test_write_turn_finding_is_idempotent_on_conflict_and_reports_false(conn):
    with conn.cursor() as cur:
        _seed(cur, 91002)
        first = write_turn_finding(cur, 91002, SESSION, "ticket_id_regex", "task_ids", [{"ticket_id": "X-1"}])
        second = write_turn_finding(cur, 91002, SESSION, "ticket_id_regex", "task_ids", [{"ticket_id": "X-1"}])
    conn.commit()

    assert first is True
    assert second is False
    with conn.cursor() as cur:
        cur.execute(
            "select count(*) from worker_findings where raw_id=%s and worker_name=%s",
            (91002, "ticket_id_regex"),
        )
        count = cur.fetchone()[0]
    assert count == 1


def test_passthrough_classification_merges_two_workers_regardless_of_order(conn):
    with conn.cursor() as cur:
        _seed(cur, 91003)
        write_passthrough_classification(cur, 91003, SESSION, "tool_use_fingerprint", [{"bucket": "research", "confidence": 1.0}])
        write_passthrough_classification(cur, 91003, SESSION, "activity_classifier_llm", [{"bucket": "development", "confidence": 0.8}])
    conn.commit()

    with conn.cursor() as cur:
        cur.execute("select classification from turn_classification where raw_id=%s", (91003,))
        classification = cur.fetchone()[0]
    assert classification == {
        "tool_use_fingerprint": [{"bucket": "research", "confidence": 1.0}],
        "activity_classifier_llm": [{"bucket": "development", "confidence": 0.8}],
    }


def test_passthrough_task_ids_appends_under_worker_key(conn):
    with conn.cursor() as cur:
        _seed(cur, 91004)
        write_passthrough_task_ids(cur, SESSION, "ticket_id_regex", [{"ticket_id": "PROJ-1"}])
        write_passthrough_task_ids(cur, SESSION, "ticket_id_regex", [{"ticket_id": "PROJ-2"}])
    conn.commit()

    with conn.cursor() as cur:
        cur.execute("select task_ids from sessions where session_id=%s", (SESSION,))
        task_ids = cur.fetchone()[0]
    assert task_ids == {"ticket_id_regex": [{"ticket_id": "PROJ-1"}, {"ticket_id": "PROJ-2"}]}


def test_passthrough_task_ids_survives_concurrent_writes_same_session(conn):
    with conn.cursor() as cur:
        _seed(cur, 91005)
    conn.commit()

    def _write(entry):
        c = psycopg.connect(TEST_DSN)
        with c.cursor() as cur:
            write_passthrough_task_ids(cur, SESSION, "ticket_id_regex", [entry])
        c.commit()
        c.close()

    threads = [threading.Thread(target=_write, args=({"ticket_id": f"PROJ-{i}"},)) for i in range(5)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    with conn.cursor() as cur:
        cur.execute("select task_ids from sessions where session_id=%s", (SESSION,))
        task_ids = cur.fetchone()[0]
    assert len(task_ids["ticket_id_regex"]) == 5

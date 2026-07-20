import psycopg
import pytest
from psycopg.types.json import Jsonb

import store
from orchestrator import pool, registry

TEST_DSN = store.DEFAULT_DSN
SESSION = "TEST-SESSION-ORCHESTRATOR-POOL"


def _cleanup(dsn):
    with psycopg.connect(dsn) as conn, conn.cursor() as cur:
        cur.execute("delete from logs where session_id=%s", (SESSION,))
        cur.execute("delete from worker_findings where session_id=%s", (SESSION,))
        cur.execute("delete from turn_classification where session_id=%s", (SESSION,))
        cur.execute("delete from session_messages where session_id=%s", (SESSION,))
        cur.execute("delete from raw_data where session_id=%s", (SESSION,))
        cur.execute("delete from sessions where session_id=%s", (SESSION,))
        conn.commit()


@pytest.fixture()
def dsn():
    try:
        psycopg.connect(TEST_DSN).close()
    except Exception:
        pytest.skip("Postgres not reachable as finops_admin on localhost:5432")
    store._reset_connection()
    _cleanup(TEST_DSN)
    yield TEST_DSN
    store._reset_connection()
    _cleanup(TEST_DSN)


class _FakeWorker:
    def __init__(self, name, target, result=None, raises=False):
        self.name = name
        self.target = target
        self._result = result or []
        self._raises = raises
        self.calls = []

    def run(self, pieces, tool_calls, session_id):
        self.calls.append((pieces, tool_calls, session_id))
        if self._raises:
            raise RuntimeError("boom")
        return self._result


def _seed_turn_with_text(cur, raw_id, text, position=0):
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
    cur.execute(
        """insert into session_messages (session_id, position, role, content, content_hash, first_seen_raw_id)
           values (%s, %s, 'user', %s, 'h0', %s)""",
        (SESSION, position, Jsonb({"role": "user", "content": [{"type": "text", "text": text}]}), raw_id),
    )


def test_process_turn_writes_findings_for_every_worker(dsn, monkeypatch):
    conn = store.get_connection(dsn)
    with conn.cursor() as cur:
        _seed_turn_with_text(cur, 92001, "hello world")
    conn.commit()

    fake = _FakeWorker("fake_worker", "classification", result=[{"bucket": "research", "confidence": 1.0}])
    monkeypatch.setattr(registry, "ACTIVE_WORKERS", [fake])

    pool.process_turn(92001)

    with conn.cursor() as cur:
        cur.execute("select worker_name, result from worker_findings where raw_id=%s", (92001,))
        rows = cur.fetchall()
    assert rows == [("fake_worker", [{"bucket": "research", "confidence": 1.0}])]
    assert fake.calls == [([(92001, "hello world")], [], SESSION)]


def test_process_turn_skips_inline_fallback_turns_with_explicit_log(dsn, monkeypatch):
    conn = store.get_connection(dsn)
    with conn.cursor() as cur:
        cur.execute(
            "insert into sessions (session_id, account_user) values (%s, %s) on conflict do nothing",
            (SESSION, "test-user"),
        )
        cur.execute(
            """insert into raw_data (id, session_id, path, dedupe_key, captured_at)
               overriding system value
               values (%s, %s, '/v1/messages', %s, now())
               on conflict (id) do nothing""",
            (92002, SESSION, "dedupe-92002"),
        )
    conn.commit()

    fake = _FakeWorker("fake_worker", "classification")
    monkeypatch.setattr(registry, "ACTIVE_WORKERS", [fake])

    pool.process_turn(92002)

    assert fake.calls == []
    with conn.cursor() as cur:
        cur.execute(
            "select event from logs where raw_id=%s and event=%s", (92002, "orchestrator_skipped_inline_fallback"),
        )
        assert cur.fetchone() is not None


def test_process_turn_isolates_one_worker_failure_from_the_rest(dsn, monkeypatch):
    conn = store.get_connection(dsn)
    with conn.cursor() as cur:
        _seed_turn_with_text(cur, 92003, "hello world")
    conn.commit()

    failing = _FakeWorker("failing_worker", "classification", raises=True)
    ok = _FakeWorker("ok_worker", "classification", result=[{"bucket": "research", "confidence": 1.0}])
    monkeypatch.setattr(registry, "ACTIVE_WORKERS", [failing, ok])

    pool.process_turn(92003)

    with conn.cursor() as cur:
        cur.execute("select worker_name from worker_findings where raw_id=%s", (92003,))
        names = {row[0] for row in cur.fetchall()}
        cur.execute(
            "select event from logs where raw_id=%s and event=%s", (92003, "orchestrator_worker_failed"),
        )
        logged = cur.fetchone() is not None
    assert names == {"ok_worker"}
    assert logged


def test_process_turn_is_idempotent_across_worker_findings_and_task_ids(dsn, monkeypatch):
    conn = store.get_connection(dsn)
    with conn.cursor() as cur:
        _seed_turn_with_text(cur, 92004, "hello world")
    conn.commit()

    fake = _FakeWorker("ticket_id_regex", "task_ids", result=[{"ticket_id": "PROJ-1"}])
    monkeypatch.setattr(registry, "ACTIVE_WORKERS", [fake])

    pool.process_turn(92004)
    pool.process_turn(92004)

    with conn.cursor() as cur:
        cur.execute("select count(*) from worker_findings where raw_id=%s", (92004,))
        finding_count = cur.fetchone()[0]
        cur.execute("select task_ids from sessions where session_id=%s", (SESSION,))
        task_ids = cur.fetchone()[0]
    assert finding_count == 1
    # process_turn is idempotent on its own: write_turn_finding's on-conflict
    # signals (via its bool return, Task 6) that this (raw_id, worker_name)
    # pair was already recorded, so the second call skips the task_ids
    # passthrough write entirely -- the ticket ID appears exactly once, not
    # twice. This matches the spec's Testing Approach and this plan's Global
    # Constraints ("every DB write from the orchestrator package must be
    # idempotent under redelivery"); it does not depend on store.py's
    # enqueue-after-commit fix (Task 9) to hold.
    assert task_ids == {"ticket_id_regex": [{"ticket_id": "PROJ-1"}]}


class _NullNameWorker:
    """Server-side failure: worker_name is NOT NULL in worker_findings, so
    this INSERT is rejected by Postgres itself (a NotNullViolation) and
    leaves the connection's transaction aborted (INERROR). A client-side
    failure -- e.g. a non-JSON-serializable result blowing up inside
    Jsonb's dumper, in Python, before any bytes reach the server -- never
    aborts the transaction (confirmed empirically: transaction_status stays
    INTRANS and the next statement succeeds). A test built on a
    client-side failure would pass identically with or without the
    rollback fix below, so this worker exists specifically to trigger the
    server-side kind."""
    name = None
    target = "task_ids"

    def run(self, pieces, tool_calls, session_id):
        return [{"ticket_id": "PROJ-1"}]


def test_process_turn_recovers_after_a_write_failure_via_rollback(dsn, monkeypatch):
    conn = store.get_connection(dsn)
    with conn.cursor() as cur:
        _seed_turn_with_text(cur, 92005, "hello world", position=0)
        _seed_turn_with_text(cur, 92006, "hello again", position=1)
    conn.commit()

    monkeypatch.setattr(registry, "ACTIVE_WORKERS", [_NullNameWorker()])
    pool.process_turn(92005)  # write fails server-side -- must not leave conn in an aborted transaction

    ok = _FakeWorker("ok_worker", "classification", result=[{"bucket": "research", "confidence": 1.0}])
    monkeypatch.setattr(registry, "ACTIVE_WORKERS", [ok])
    pool.process_turn(92006)  # same thread-local connection as above -- must still succeed

    with conn.cursor() as cur:
        # This log row is the load-bearing assertion, not the worker_findings
        # one below: log_event reuses this same thread-local connection, so
        # if the rollback above were missing, log_event's own insert would
        # also fail (InFailedSqlTransaction) and get silently swallowed into
        # logging.warning -- this row would simply not exist.
        cur.execute(
            "select event from logs where raw_id=%s and event=%s", (92005, "orchestrator_worker_failed"),
        )
        assert cur.fetchone() is not None
        cur.execute("select worker_name from worker_findings where raw_id=%s", (92006,))
        assert cur.fetchone() == ("ok_worker",)

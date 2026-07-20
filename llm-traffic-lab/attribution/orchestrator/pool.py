"""process_turn (the per-turn pipeline: fetch context, run every active
worker, record findings + passthrough) and the fixed worker pool that
drains ORCHESTRATOR_QUEUE. See
docs/superpowers/specs/2026-07-20-orchestrator-design.md ("Trigger &
Execution Model", "Worker Registry")."""
import threading

import store
from orchestrator import context, findings, registry
from orchestrator.queue_state import ORCHESTRATOR_QUEUE, ORCHESTRATOR_POOL_SIZE


def process_turn(raw_id: int) -> None:
    conn = store.get_connection()
    with conn.cursor() as cur:
        session_id, pieces, tool_calls = context.fetch_turn_context(cur, raw_id)
    # Commit (there's nothing to roll back -- this was a read) immediately,
    # rather than leaving this transaction open across every worker call
    # below. TicketCorrelatorWorker/ActivityClassifierWorker each shell out
    # to a claude CLI subprocess with a 120s timeout; holding the
    # connection idle-in-transaction for that long, on all three pool
    # threads at once, blocks autovacuum on session_messages/raw_data --
    # the hottest tables in this schema.
    conn.commit()

    if not pieces and not tool_calls:
        store.log_event(
            "INFO", "ingest_api", "orchestrator_skipped_inline_fallback",
            f"raw_id={raw_id} has no session_messages rows (inline fallback) - skipped",
            session_id=session_id, raw_id=raw_id,
        )
        return

    for worker in registry.ACTIVE_WORKERS:
        try:
            result = worker.run(pieces=pieces, tool_calls=tool_calls, session_id=session_id)
            with conn.cursor() as cur:
                inserted = findings.write_turn_finding(cur, raw_id, session_id, worker.name, worker.target, result)
                # Only run the passthrough write when write_turn_finding actually
                # inserted a new row. This is what makes process_turn idempotent
                # on repeated calls for the same (raw_id, worker) pair -- not just
                # store.py's enqueue-after-commit fix (which prevents most
                # redelivery from reaching here at all, but process_turn should
                # not depend on that alone per this plan's Global Constraints).
                if inserted:
                    if worker.target == "classification":
                        findings.write_passthrough_classification(cur, raw_id, session_id, worker.name, result)
                    else:
                        findings.write_passthrough_task_ids(cur, session_id, worker.name, result)
            conn.commit()
        except Exception as exc:
            # A failure anywhere in this worker's block -- run() itself, or
            # either write below it -- leaves this connection's transaction
            # aborted (psycopg3 raises InFailedSqlTransaction on every
            # subsequent statement until a rollback). Roll back before
            # log_event, which reuses this same thread-local connection
            # (store.get_connection()) -- without it, log_event's own
            # insert would also fail and get silently swallowed into
            # logging.warning (store.py's own log_event catches broadly),
            # so nothing would land in the logs table at all. This mirrors
            # store.py:ingest()'s own except handler, which does the same
            # rollback-before-log_event for the same reason.
            conn.rollback()
            store.log_event(
                "ERROR", "ingest_api", "orchestrator_worker_failed", str(exc),
                session_id=session_id, raw_id=raw_id, context={"worker_name": worker.name},
            )
            continue


def _worker_loop() -> None:
    while True:
        raw_id = ORCHESTRATOR_QUEUE.get()
        try:
            process_turn(raw_id)
        except Exception as exc:
            # Anything that escapes process_turn entirely (e.g. fetch_turn_context
            # itself raising, before the per-worker try/except is even reached)
            # can still leave this thread's connection aborted. Roll back before
            # log_event for the same reason as above -- and swallow a rollback
            # failure itself, since the connection may already be unusable.
            try:
                store.get_connection().rollback()
            except Exception:
                pass
            store.log_event("ERROR", "ingest_api", "orchestrator_turn_failed", str(exc), raw_id=raw_id)


def start_worker_pool() -> None:
    for _ in range(ORCHESTRATOR_POOL_SIZE):
        threading.Thread(target=_worker_loop, daemon=True).start()

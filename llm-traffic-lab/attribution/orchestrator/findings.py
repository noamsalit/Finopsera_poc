"""Write path for worker output: the durable, per-worker worker_findings
table, plus the naive unconsolidated passthrough into
turn_classification.classification and sessions.task_ids. See
docs/superpowers/specs/2026-07-20-orchestrator-design.md ("Schema:
worker_findings", "Naive Passthrough Write")."""
from psycopg.types.json import Jsonb


def write_turn_finding(cur, raw_id, session_id, worker_name, target, result) -> bool:
    cur.execute(
        """insert into worker_findings (raw_id, session_id, scope, worker_name, target, result)
           values (%s, %s, 'turn', %s, %s, %s)
           on conflict (raw_id, worker_name) where scope = 'turn' do nothing
           returning id""",
        (raw_id, session_id, worker_name, target, Jsonb(result)),
    )
    return cur.fetchone() is not None


def write_passthrough_classification(cur, raw_id, session_id, worker_name, result) -> None:
    cur.execute(
        """insert into turn_classification (raw_id, session_id, classification)
           values (%s, %s, jsonb_build_object(%s::text, %s::jsonb))
           on conflict (raw_id) do update
           set classification = coalesce(turn_classification.classification, '{}'::jsonb) || excluded.classification""",
        (raw_id, session_id, worker_name, Jsonb(result)),
    )


def write_passthrough_task_ids(cur, session_id, worker_name, new_entries) -> None:
    cur.execute(
        """update sessions
           set task_ids = jsonb_set(
             coalesce(task_ids, '{}'::jsonb),
             array[%s],
             coalesce(task_ids -> %s, '[]'::jsonb) || %s::jsonb,
             true
           )
           where session_id = %s""",
        (worker_name, worker_name, Jsonb(new_entries), session_id),
    )

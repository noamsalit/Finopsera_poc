"""Leaf module: the orchestration work queue and pool size. No
dependency on `store` or the rest of `orchestrator` -- this is what lets
store.py enqueue work without a circular import against the orchestrator
package that (via pool.py) imports store. See
docs/superpowers/specs/2026-07-20-orchestrator-design.md's "Module
boundary" note."""
import queue

ORCHESTRATOR_QUEUE: "queue.Queue[int]" = queue.Queue(maxsize=50)
ORCHESTRATOR_POOL_SIZE = 3

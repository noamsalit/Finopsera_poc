"""Shared queue and pool-size constants for orchestrator workers.

This module defines the queue and worker-pool size that are used by both
ingest-api/store.py (when dispatching work) and orchestrator/pool.py
(when consuming work). Placing them here avoids circular imports between
those modules.

No dependencies beyond stdlib—this is a leaf constant module.
"""

import queue

ORCHESTRATOR_QUEUE: queue.Queue = queue.Queue()
ORCHESTRATOR_POOL_SIZE: int = 4

"""Tests for orchestrator.queue_state constants.

Verifies that the shared queue and pool-size constants are properly defined
and have the expected types.
"""

import queue

from orchestrator.queue_state import ORCHESTRATOR_QUEUE, ORCHESTRATOR_POOL_SIZE


def test_orchestrator_queue_is_queue_instance():
    """Verify ORCHESTRATOR_QUEUE is a queue.Queue instance."""
    assert isinstance(ORCHESTRATOR_QUEUE, queue.Queue)


def test_orchestrator_pool_size_is_int():
    """Verify ORCHESTRATOR_POOL_SIZE is an integer."""
    assert isinstance(ORCHESTRATOR_POOL_SIZE, int)


def test_orchestrator_pool_size_is_positive():
    """Verify ORCHESTRATOR_POOL_SIZE is a positive integer."""
    assert ORCHESTRATOR_POOL_SIZE > 0

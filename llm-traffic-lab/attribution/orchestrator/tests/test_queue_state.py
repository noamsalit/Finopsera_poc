import queue

from orchestrator import queue_state


def test_queue_is_bounded_at_fifty():
    assert queue_state.ORCHESTRATOR_QUEUE.maxsize == 50


def test_pool_size_is_three():
    assert queue_state.ORCHESTRATOR_POOL_SIZE == 3


def test_queue_raises_full_when_at_capacity():
    q = queue.Queue(maxsize=1)
    q.put_nowait(1)
    try:
        q.put_nowait(2)
        assert False, "expected queue.Full"
    except queue.Full:
        pass

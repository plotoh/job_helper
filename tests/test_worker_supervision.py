# tests/test_worker_supervision.py
"""Fail-fast супервизора Worker: падение задачи останавливает воркер."""
import asyncio

from app.scheduler.worker import Worker


async def test_successful_task_does_not_stop_worker():
    worker = Worker()

    async def ok():
        return 1

    task = asyncio.create_task(ok(), name="ok-task")
    task.add_done_callback(worker._on_task_done)
    await asyncio.gather(task)
    await asyncio.sleep(0)

    assert not worker.stop_event.is_set()
    assert worker.fatal_error is None


async def test_failed_task_sets_stop_event_and_fatal_error():
    worker = Worker()

    async def boom():
        raise RuntimeError("boom")

    task = asyncio.create_task(boom(), name="boom-task")
    task.add_done_callback(worker._on_task_done)
    await asyncio.gather(task, return_exceptions=True)
    await asyncio.sleep(0)

    assert worker.stop_event.is_set()
    assert isinstance(worker.fatal_error, RuntimeError)


async def test_first_fatal_error_is_preserved():
    worker = Worker()
    first = RuntimeError("first")

    async def boom_first():
        raise first

    async def boom_second():
        raise ValueError("second")

    t1 = asyncio.create_task(boom_first(), name="t1")
    t1.add_done_callback(worker._on_task_done)
    await asyncio.gather(t1, return_exceptions=True)
    await asyncio.sleep(0)

    t2 = asyncio.create_task(boom_second(), name="t2")
    t2.add_done_callback(worker._on_task_done)
    await asyncio.gather(t2, return_exceptions=True)
    await asyncio.sleep(0)

    assert worker.fatal_error is first


async def test_cancelled_task_does_not_stop_worker():
    worker = Worker()

    async def long_sleep():
        await asyncio.sleep(60)

    task = asyncio.create_task(long_sleep(), name="long-task")
    task.add_done_callback(worker._on_task_done)
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    await asyncio.sleep(0)

    assert not worker.stop_event.is_set()
    assert worker.fatal_error is None

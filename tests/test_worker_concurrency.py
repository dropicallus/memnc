"""MAX_CONCURRENCY: one worker process, several tasks in flight at once.

The serving layer (llama-server) holds N parallel slots; a worker that runs
one task at a time leaves N-1 of them idle. These tests pin the bookkeeping
that lets a single process fill them without breaking the single-task fields
the roster/heartbeat still read (_busy, _current_task).
"""

import asyncio
from types import SimpleNamespace

import pytest

from memnc.worker import Worker


def _worker(max_concurrency: int = 2) -> Worker:
    worker = Worker.__new__(Worker)
    worker.settings = SimpleNamespace(max_concurrency=max_concurrency)
    worker._active = set()
    worker._active_ids = {}
    worker._slots = asyncio.Semaphore(max_concurrency)
    return worker


async def test_idle_worker_reports_not_busy():
    worker = _worker()
    assert worker._busy is False
    assert worker._current_task is None
    assert worker._at_capacity() is False


@pytest.mark.asyncio
async def test_start_marks_busy_until_task_finishes():
    worker = _worker()
    release = asyncio.Event()

    async def work():
        await release.wait()

    worker._start("task-1", work())
    await asyncio.sleep(0)
    assert worker._busy is True
    assert worker._current_task == "task-1"

    release.set()
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    assert worker._busy is False
    assert worker._current_task is None


@pytest.mark.asyncio
async def test_two_tasks_run_concurrently_up_to_the_limit():
    worker = _worker(max_concurrency=2)
    started: list[str] = []
    release = asyncio.Event()

    def make(name: str):
        async def work():
            started.append(name)
            await release.wait()

        return work

    worker._start("a", make("a")())
    worker._start("b", make("b")())
    await asyncio.sleep(0)
    await asyncio.sleep(0)

    assert sorted(started) == ["a", "b"], "both tasks must be in flight"
    assert worker._at_capacity() is True
    assert worker._current_task == "b", "newest task wins the legacy field"

    # A third task waits on the semaphore instead of running.
    worker._start("c", make("c")())
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    assert "c" not in started

    release.set()
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    assert "c" in started


@pytest.mark.asyncio
async def test_at_capacity_gate_blocks_claiming_when_full():
    worker = _worker(max_concurrency=1)
    release = asyncio.Event()

    async def work():
        await release.wait()

    assert worker._at_capacity() is False
    worker._start("only", work())
    await asyncio.sleep(0)
    assert worker._at_capacity() is True

    release.set()
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    assert worker._at_capacity() is False


@pytest.mark.asyncio
async def test_crashed_task_frees_its_slot():
    worker = _worker(max_concurrency=1)

    async def boom():
        raise RuntimeError("harness exploded")

    worker._start("bad", boom())
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    assert worker._busy is False
    assert worker._current_task is None

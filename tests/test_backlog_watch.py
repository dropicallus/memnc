"""Backlog watcher terminal events: only task.* finalize, never state.*."""

import asyncio
import json
from unittest.mock import AsyncMock, MagicMock

import memnc.cli as cli
from memnc.backlog import BacklogTask
from memnc.cli import _TERMINAL_EVENTS, _backlog_watch


def test_terminal_events() -> None:
    assert "state.failed" not in _TERMINAL_EVENTS
    assert "state.done" in _TERMINAL_EVENTS
    assert "task.done" in _TERMINAL_EVENTS


def _subscription(events: list[str]):
    class Sub:
        def __init__(self) -> None:
            self._queue = list(events)

        async def next_msg(self, timeout: float):
            if not self._queue:
                raise TimeoutError("no more events")
            msg = MagicMock()
            import json as _json

            msg.data = _json.dumps({"payload": {"event": self._queue.pop(0)}}).encode()
            return msg

        async def unsubscribe(self) -> None:
            pass

    return Sub()


def test_watcher_ignores_state_failed_then_sees_done() -> None:
    events = ["state.planning", "state.failed", "state.coding", "task.done"]
    client = MagicMock()
    client.jetstream = MagicMock(
        return_value=MagicMock(subscribe=AsyncMock(return_value=_subscription(events)))
    )

    async def run() -> str:
        return await _backlog_watch(client, "t1")

    assert asyncio.run(run()) == "task.done"


def test_watcher_done_via_state_event_maps_to_done() -> None:
    events = ["state.coding", "state.done"]
    client = MagicMock()
    client.jetstream = MagicMock(
        return_value=MagicMock(subscribe=AsyncMock(return_value=_subscription(events)))
    )

    async def run() -> str:
        return await _backlog_watch(client, "t1")

    assert asyncio.run(run()) == "state.done"


def test_watcher_still_fails_on_final_task_failed() -> None:
    events = ["state.coding", "task.failed"]
    client = MagicMock()
    client.jetstream = MagicMock(
        return_value=MagicMock(subscribe=AsyncMock(return_value=_subscription(events)))
    )

    async def run() -> str:
        return await _backlog_watch(client, "t1")

    assert asyncio.run(run()) == "task.failed"


# --- T3.20: a watch timeout is not a task failure -------------------------


def _silent_client(state: str | None):
    """Client whose event stream never delivers, so the watch runs to timeout.

    ``state`` is what the direct KV state read answers; ``None`` makes the
    read fail (unknown/unreadable task id).
    """

    async def _next_msg(timeout: float):
        # Yield to the event loop first, so wait_for can cancel the watch.
        await asyncio.sleep(timeout)
        raise TimeoutError("silent stream")

    sub = MagicMock()
    sub.next_msg = _next_msg
    sub.unsubscribe = AsyncMock()
    kv = MagicMock()
    if state is None:
        kv.get = AsyncMock(side_effect=KeyError("no record"))
    else:
        entry = MagicMock()
        entry.value = json.dumps({"state": state}).encode()
        kv.get = AsyncMock(return_value=entry)
    js = MagicMock()
    js.subscribe = AsyncMock(return_value=sub)
    js.key_value = AsyncMock(return_value=kv)
    client = MagicMock()
    client.jetstream = MagicMock(return_value=js)
    return client


class _FakeStore:
    def __init__(self, task: BacklogTask) -> None:
        self.task = task
        self.marks: list[tuple] = []
        self.puts: list[tuple] = []

    async def get(self, backlog_id: str):
        return self.task

    async def mark(self, backlog_id: str, status: str, mesh_task_id: str | None = None) -> None:
        self.marks.append((backlog_id, status, mesh_task_id))

    async def _ensure_kv(self):
        kv = MagicMock()
        kv.put = AsyncMock(side_effect=lambda *a, **k: self.puts.append((a, k)))
        return kv


def _watch_with_timeout(client, store, task, mesh_task_id: str) -> str:
    settings = MagicMock()
    settings.kv_bucket = "bucket"
    old = cli.BACKLOG_WATCH_TIMEOUT_S
    cli.BACKLOG_WATCH_TIMEOUT_S = 0.05
    try:
        return asyncio.run(
            cli._backlog_watch_result(client, settings, "drv", store, task, mesh_task_id)
        )
    finally:
        cli.BACKLOG_WATCH_TIMEOUT_S = old


def test_watch_timeout_running_state_stalls_without_spending_attempt() -> None:
    task = BacklogTask(title="t", status="claimed", mesh_task_id="m1", attempts=2)
    store = _FakeStore(task)
    result = _watch_with_timeout(_silent_client("RUNNING"), store, task, "m1")
    assert result == "stalled"
    assert store.marks == []  # no terminal record while the mesh task is alive
    assert task.status == "stalled"
    assert task.mesh_task_id == "m1"  # mesh id kept for the re-watch
    assert task.attempts == 2  # no attempt spent
    assert store.puts  # the stalled entry was persisted


def test_watch_timeout_terminal_failed_state_records_failed() -> None:
    task = BacklogTask(title="t", status="claimed", mesh_task_id="m1", attempts=1)
    store = _FakeStore(task)
    result = _watch_with_timeout(_silent_client("FAILED"), store, task, "m1")
    assert result == "failed"
    assert store.marks == [(task.id, "failed", "m1")]


def test_watch_timeout_unknown_id_records_failed() -> None:
    task = BacklogTask(title="t", status="claimed", mesh_task_id="m1", attempts=1)
    store = _FakeStore(task)
    result = _watch_with_timeout(_silent_client(None), store, task, "m1")
    assert result == "failed"
    assert store.marks == [(task.id, "failed", "m1")]


def test_driver_cycle_rewatches_stalled_instead_of_resubmitting() -> None:
    task = BacklogTask(title="t", status="stalled", mesh_task_id="m1", attempts=1)
    store = MagicMock()
    store.list = AsyncMock(return_value=[task])
    store.next_claimable = AsyncMock()
    watch = AsyncMock(return_value="done")

    async def run() -> bool:
        old_store, old_watch = cli._backlog_store, cli._backlog_watch_result
        cli._backlog_store = AsyncMock(return_value=store)
        cli._backlog_watch_result = watch
        try:
            return await cli._driver_cycle(MagicMock(), MagicMock(), "drv")
        finally:
            cli._backlog_store, cli._backlog_watch_result = old_store, old_watch

    assert asyncio.run(run()) is True
    watch.assert_awaited_once()
    assert watch.await_args.args[4] is task
    assert watch.await_args.args[5] == "m1"
    store.next_claimable.assert_not_awaited()  # re-watched, never resubmitted

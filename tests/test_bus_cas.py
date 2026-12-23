"""Snapshot compare-and-swap semantics for Bus.put_snapshot / put_snapshot_cas."""

from __future__ import annotations

import asyncio

import pytest

from memnc.bus import Bus, SnapshotConflict, put_snapshot_cas
from memnc.config import Settings
from memnc.schema import TaskSnapshot, TaskState


class FakeEntry:
    def __init__(self, value: bytes, revision: int):
        self.value = value
        self.revision = revision


class FakeKV:
    """Minimal KV bucket: put/get only, no NATS server needed."""

    def __init__(self):
        self.data: dict[str, tuple[bytes, int]] = {}
        self._rev = 0

    async def put(self, key: str, value: bytes):
        self._rev += 1
        self.data[key] = (value, self._rev)

    async def get(self, key: str):
        if key not in self.data:
            raise KeyError(key)
        value, rev = self.data[key]
        return FakeEntry(value, rev)


def _bus_with_kv() -> Bus:
    bus = Bus(Settings())
    # attach the fake bucket directly (skip NATS connect)
    bus.kv = FakeKV()  # type: ignore[assignment]
    return bus


def _snapshot(task_id: str, **fields) -> TaskSnapshot:
    return TaskSnapshot(task_id=task_id, trace_id="tr-1", task="do a thing", **fields)


def test_unconditional_write_bumps_revision():
    bus = _bus_with_kv()
    snap = _snapshot("t1")
    asyncio.run(bus.put_snapshot(snap))  # new key -> revision 1
    assert snap.revision == 1
    stored = asyncio.run(bus.get_snapshot("t1"))
    assert stored is not None and stored.revision == 1

    snap.revisions = 1
    asyncio.run(bus.put_snapshot(snap))  # unconditional -> stored + 1
    assert snap.revision == 2


def test_expected_revision_zero_creates_key():
    bus = _bus_with_kv()
    snap = _snapshot("t1")
    asyncio.run(bus.put_snapshot(snap, expected_revision=0))
    assert snap.revision == 1


def test_stale_expected_revision_raises_conflict():
    bus = _bus_with_kv()
    stored = _snapshot("t1", state=TaskState.CODING)
    asyncio.run(bus.put_snapshot(stored))  # revision 1

    stale = _snapshot("t1", state=TaskState.DONE)
    with pytest.raises(SnapshotConflict) as excinfo:
        asyncio.run(bus.put_snapshot(stale, expected_revision=99))
    conflict = excinfo.value
    assert conflict.task_id == "t1"
    assert conflict.expected_revision == 99
    assert conflict.current is not None
    assert conflict.current.revision == 1
    assert conflict.current.state == TaskState.CODING
    # the conflicting snapshot was not written
    read_back = asyncio.run(bus.get_snapshot("t1"))
    assert read_back is not None and read_back.state == TaskState.CODING


def test_matching_expected_revision_writes_and_bumps():
    bus = _bus_with_kv()
    asyncio.run(bus.put_snapshot(_snapshot("t1")))  # revision 1
    nxt = _snapshot("t1", state=TaskState.DONE)
    asyncio.run(bus.put_snapshot(nxt, expected_revision=1))
    assert nxt.revision == 2


def test_cas_retries_on_conflict_and_succeeds():
    bus = _bus_with_kv()
    asyncio.run(bus.put_snapshot(_snapshot("t1")))  # revision 1

    calls = {"n": 0}
    applied: list[TaskSnapshot | None] = []
    real_put = bus.put_snapshot

    def mutate(current: TaskSnapshot | None) -> TaskSnapshot:
        snap = _snapshot("t1", state=TaskState.CODING)
        if current is not None:
            snap.attempt = current.attempt + 1
        applied.append(snap)
        return snap

    async def racing_put(snapshot, expected_revision=None):
        calls["n"] += 1
        if calls["n"] == 1:
            # lose the race once: pretend the store moved under us
            raise SnapshotConflict("t1", expected_revision, None)
        return await real_put(snapshot, expected_revision=expected_revision)

    bus.put_snapshot = racing_put  # type: ignore[method-assign]

    written = asyncio.run(put_snapshot_cas(bus, _snapshot("t1"), mutate, max_retries=3))
    assert calls["n"] == 2
    assert len(applied) == 2  # mutation re-applied after the re-read
    assert written.revision == 2
    read_back = asyncio.run(bus.get_snapshot("t1"))
    assert read_back is not None and read_back.state == TaskState.CODING


def test_cas_raises_after_exhausting_retries():
    bus = _bus_with_kv()
    asyncio.run(bus.put_snapshot(_snapshot("t1")))  # revision 1

    async def always_conflict(snapshot, expected_revision=None):
        raise SnapshotConflict("t1", expected_revision, None)

    bus.put_snapshot = always_conflict  # type: ignore[method-assign]

    with pytest.raises(SnapshotConflict):
        asyncio.run(
            put_snapshot_cas(bus, _snapshot("t1"), lambda current: current, max_retries=3)
        )


def test_cas_creates_key_when_absent():
    bus = _bus_with_kv()
    snap = _snapshot("t2", state=TaskState.RECEIVED)
    written = asyncio.run(put_snapshot_cas(bus, snap, lambda current: snap))
    assert written.revision == 1
    read_back = asyncio.run(bus.get_snapshot("t2"))
    assert read_back is not None and read_back.state == TaskState.RECEIVED
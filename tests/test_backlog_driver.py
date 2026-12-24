"""Backlog driver watch-timeout handling: a watch timeout is not a task failure.

Covers the four acceptance cases of roadmap T3.20 with a fake NATS client and
a monkeypatched watch timeout (no real NATS, no 30-minute waits):

1. watch timeout + mesh state RUNNING  -> entry stalled, attempts unchanged,
   mesh task id retained;
2. watch timeout + mesh state FAILED   -> entry failed (attempt spent);
3. watch timeout + unknown mesh id     -> entry failed;
4. a stalled entry is re-watched (watch called again), never resubmitted.
"""

from __future__ import annotations

import asyncio
import json
from unittest.mock import AsyncMock, MagicMock

from nats.js.errors import NotFoundError

from memnc import cli
from memnc.backlog import BACKLOG_BUCKET, MAX_ATTEMPTS, BacklogStore
from memnc.config import Settings


class FakeEntry:
    def __init__(self, value: bytes, revision: int) -> None:
        self.value = value
        self.revision = revision


class FakeKV:
    """Minimal KV: get/put/update with revision counting (CAS semantics)."""

    def __init__(self) -> None:
        self.data: dict[str, tuple[bytes, int]] = {}
        self._rev = 0

    async def get(self, key: str) -> FakeEntry:
        if key not in self.data:
            raise NotFoundError()
        value, rev = self.data[key]
        return FakeEntry(value, rev)

    async def put(self, key: str, value: bytes) -> int:
        self._rev += 1
        self.data[key] = (value, self._rev)
        return self._rev

    async def keys(self) -> list[str]:
        return list(self.data)

    async def update(self, key: str, value: bytes, last: int | None = None) -> int:
        if last is not None and key in self.data and self.data[key][1] != last:
            raise RuntimeError("CAS conflict")
        return await self.put(key, value)

    async def delete(self, key: str) -> None:
        self.data.pop(key, None)


class FakeSubscription:
    """Events never arrive: the watcher window expires and wait_for cancels."""

    async def next_msg(self, timeout: float):
        await asyncio.sleep(3600)
        raise AssertionError("unreachable: watch must be cancelled by the timeout")

    async def unsubscribe(self) -> None:
        pass


class FakeNats:
    """Fake client: JetStream KV + subscribe + submit request, no network."""

    def __init__(self, mesh_states: dict[str, str]) -> None:
        self.kvs: dict[str, FakeKV] = {}
        self.mesh_states = mesh_states
        self.watch_calls: list[str] = []
        self.submit_calls: list[str] = []

    def jetstream(self):
        js = MagicMock()
        js.key_value = AsyncMock(side_effect=self._key_value)
        js.subscribe = AsyncMock(side_effect=self._subscribe)
        return js

    async def _key_value(self, bucket: str):
        kv = self.kvs.setdefault(bucket, FakeKV())
        if bucket != BACKLOG_BUCKET:
            # Seed mesh task snapshots into the task-state bucket.
            for task_id, state in self.mesh_states.items():
                kv.data.setdefault(
                    f"task.{task_id}", (json.dumps({"state": state}).encode(), 0)
                )
        return kv

    async def _subscribe(self, subject: str, **kwargs):
        self.watch_calls.append(subject)
        return FakeSubscription()

    async def request(self, subject: str, payload: bytes, timeout: float | None = None):
        self.submit_calls.append(subject)
        response = MagicMock()
        response.data = json.dumps({"task_id": "mesh-1"}).encode()
        return response

    async def close(self) -> None:
        pass


def _settings() -> Settings:
    # Host-independent: node_name is pinned per the repo quality gates.
    return Settings(node_name="test-driver")


def prompt_for(title: str) -> str:
    # Plain text: no roadmap section refs, no bare-id reference expansion.
    return f"Deliverable for: {title}"


async def _add_exhausted(store: BacklogStore, title: str) -> str:
    """Add an entry one attempt short of the budget: a failed mark then stays
    failed (status only flips back to planned while budget lasts)."""
    task = await store.add(title=title, prompt=prompt_for(title))
    task.attempts = MAX_ATTEMPTS - 1
    kv = await store._ensure_kv()
    await kv.put(task.id, task.model_dump_json().encode())
    return task.id


async def _run_cycle(monkeypatch, client: FakeNats) -> None:
    """One driver cycle with an instant watch timeout (no 30-minute wait)."""
    monkeypatch.setattr(cli, "BACKLOG_WATCH_TIMEOUT_S", 0.05)
    await cli._driver_cycle(client, _settings(), "test-driver")


def test_watch_timeout_running_marks_stalled(monkeypatch) -> None:
    """Case 1: timeout + mesh RUNNING -> stalled, attempts unchanged, mesh id kept."""
    client = FakeNats(mesh_states={"mesh-1": "RUNNING"})

    async def run() -> str:
        store = BacklogStore(client.jetstream())
        task = await store.add(title="slow but alive", prompt=prompt_for("slow but alive"))
        await _run_cycle(monkeypatch, client)
        return task.id

    entry_id = asyncio.run(run())
    store = BacklogStore(client.jetstream())
    entry = asyncio.run(store.get(entry_id))
    assert entry is not None
    assert entry.status == "stalled"
    assert entry.attempts == 0  # a watch timeout spends no attempt
    assert entry.mesh_task_id == "mesh-1"  # mesh id retained for the re-watch


def test_watch_timeout_failed_marks_failed(monkeypatch) -> None:
    """Case 2: timeout + mesh FAILED -> the attempt is spent (failed semantics)."""
    client = FakeNats(mesh_states={"mesh-1": "FAILED"})

    async def run() -> str:
        store = BacklogStore(client.jetstream())
        entry_id = await _add_exhausted(store, "already dead")
        await _run_cycle(monkeypatch, client)
        return entry_id

    entry_id = asyncio.run(run())
    store = BacklogStore(client.jetstream())
    entry = asyncio.run(store.get(entry_id))
    assert entry is not None
    assert entry.attempts == MAX_ATTEMPTS
    assert entry.status == "failed"  # budget exhausted: terminally failed
    assert entry.mesh_task_id == "mesh-1"


def test_watch_timeout_unknown_mesh_id_marks_failed(monkeypatch) -> None:
    """Case 3: timeout + unknown mesh id -> failed (nothing left to re-watch)."""
    client = FakeNats(mesh_states={})  # no snapshot for mesh-1: id is unknown

    async def run() -> str:
        store = BacklogStore(client.jetstream())
        entry_id = await _add_exhausted(store, "ghost task")
        await _run_cycle(monkeypatch, client)
        return entry_id

    entry_id = asyncio.run(run())
    store = BacklogStore(client.jetstream())
    entry = asyncio.run(store.get(entry_id))
    assert entry is not None
    assert entry.attempts == MAX_ATTEMPTS
    assert entry.status == "failed"  # unknown id: nothing left to re-watch


def test_stalled_entry_is_rewatched_not_resubmitted(monkeypatch) -> None:
    """Case 4: a stalled entry is claimed again and re-watched, never resubmitted."""
    client = FakeNats(mesh_states={"mesh-1": "RUNNING"})

    async def run() -> None:
        store = BacklogStore(client.jetstream())
        task = await store.add(title="parked work", prompt=prompt_for("parked work"))
        # First cycle: submit + watch timeout -> stalled with mesh id kept.
        await _run_cycle(monkeypatch, client)
        first_submits = len(client.submit_calls)
        first_watches = len(client.watch_calls)
        assert first_submits == 1
        assert first_watches == 1
        entry = await store.get(task.id)
        assert entry is not None and entry.status == "stalled"
        # Second cycle: the stalled entry must be re-watched, not resubmitted.
        await _run_cycle(monkeypatch, client)
        assert len(client.submit_calls) == first_submits  # no second run started
        assert len(client.watch_calls) == first_watches + 1  # watch called again
        entry = await store.get(task.id)
        assert entry is not None
        assert entry.status == "stalled"  # still alive, still parked
        assert entry.attempts == 0
        assert entry.mesh_task_id == "mesh-1"

    asyncio.run(run())

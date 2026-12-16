"""The worker half of step liveness: it must actually beat.

The orchestrator side (``claim.stalled``) is only worth anything if a running
step publishes ``mesh.step.<task_id>`` while it works. Beat failures are
swallowed by design — a metrics ping must never kill a coder run — so this
test pins both the happy path and the swallow.
"""

from __future__ import annotations

import asyncio

import memnc.worker as worker_mod
from memnc.config import Settings
from memnc.schema import Envelope, Kind, Role, TaskSnapshot, TaskState
from memnc.worker import Worker


class RecordingBus:
    def __init__(self) -> None:
        self.published: list[tuple[str, Envelope]] = []

    async def publish_envelope(self, subject, envelope):
        self.published.append((subject, envelope))


class ExplodingBus(RecordingBus):
    async def publish_envelope(self, subject, envelope):
        raise RuntimeError("nats went away")


def _worker(bus) -> Worker:
    worker = object.__new__(Worker)
    worker.bus = bus
    worker.settings = Settings(node_name="node-a", role=Role.CODER)
    return worker


def _pair():
    envelope = Envelope(task_id="t-beat", trace_id="tr-beat", kind=Kind.COMMAND, role=Role.CODER)
    snapshot = TaskSnapshot(
        task_id="t-beat", trace_id="tr-beat", task="x", state=TaskState.CODING
    )
    return envelope, snapshot


def _run_beats(worker: Worker, beats: int = 3) -> None:
    async def go():
        task = asyncio.create_task(worker._beat_while_running(*_pair()))
        await asyncio.sleep(0.01 * beats + 0.02)
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass

    asyncio.run(go())


def test_a_running_step_publishes_beats_on_its_own_subject(monkeypatch):
    monkeypatch.setattr(worker_mod, "STEP_HEARTBEAT_S", 0.01)
    bus = RecordingBus()
    _run_beats(_worker(bus), beats=2)

    assert bus.published, "the step never beat"
    subject, envelope = bus.published[0]
    assert subject == "mesh.step.t-beat"
    assert envelope.task_id == "t-beat"
    assert envelope.node == "node-a"
    assert envelope.payload["role"] == "coder"
    assert envelope.payload["claimed_by"].startswith("node-a~coder~")


def test_a_failing_beat_does_not_kill_the_step(monkeypatch):
    monkeypatch.setattr(worker_mod, "STEP_HEARTBEAT_S", 0.01)
    # survives several failing beats instead of raising out of the loop
    _run_beats(_worker(ExplodingBus()), beats=3)


def test_the_beat_stops_when_the_step_returns(monkeypatch):
    monkeypatch.setattr(worker_mod, "STEP_HEARTBEAT_S", 0.01)
    bus = RecordingBus()
    worker = _worker(bus)

    async def short_step(envelope, snapshot):
        return "result"

    worker._run = short_step  # type: ignore[method-assign]
    envelope, snapshot = _pair()

    result = asyncio.run(worker._run_with_beats(envelope, snapshot))
    count = len(bus.published)
    asyncio.run(asyncio.sleep(0.05))

    assert result == "result"
    assert len(bus.published) == count, "the heartbeat outlived its step"

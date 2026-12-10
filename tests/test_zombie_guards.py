"""Zombie guards: fanout deadlines, orphan requeue, and the reap cap."""

from __future__ import annotations

import asyncio
import time
from datetime import UTC, datetime, timedelta

from memnc.config import Settings
from memnc.orchestrator import Orchestrator
from memnc.schema import TaskSnapshot, TaskState


def _old_iso(seconds: float) -> str:
    return (datetime.now(UTC) - timedelta(seconds=seconds)).isoformat()


def _snapshot(task_id: str, **fields) -> TaskSnapshot:
    fields.setdefault("updated_at", _old_iso(5000))
    return TaskSnapshot(task_id=task_id, trace_id="tr-zombie", task="do a thing", **fields)


class ZombieBus:
    def __init__(self, snapshots):
        self._snapshots = list(snapshots)
        self.events: list[tuple[str, str]] = []
        self.requeued: list[str] = []
        self.published: list[str] = []

    async def list_tasks(self):
        return self._snapshots

    async def get_snapshot(self, task_id):
        return next(snap for snap in self._snapshots if snap.task_id == task_id)

    async def requeue_orphan(self, task_id, reason):
        self.requeued.append(task_id)
        snapshot = await self.get_snapshot(task_id)
        snapshot.reaps += 1
        snapshot.claimable = True
        return snapshot

    async def release_claim(self, task_id, reason):
        snapshot = await self.get_snapshot(task_id)
        snapshot.claimed_by = ""
        snapshot.reaps += 1
        snapshot.claimable = True
        return snapshot

    async def publish_envelope(self, subject, envelope):
        self.published.append(subject)

    async def emit_event(self, snapshot, event, detail=""):
        self.events.append((event, detail))

    async def put_snapshot(self, snapshot):
        return None


def _orchestrator(bus) -> Orchestrator:
    return Orchestrator(  # type: ignore[arg-type]
        settings=Settings(node_name="orchestrator"), bus=bus
    )


def test_fanout_park_carries_a_deadline_so_the_reaper_can_fail_it():
    snapshot = _snapshot("p1", state=TaskState.CODING)
    orch = _orchestrator(ZombieBus([snapshot]))

    asyncio.run(orch._park_fanout(snapshot))

    parked = snapshot.last_action
    assert parked is not None
    assert parked["role"] == "fanout-wait"
    assert parked["at_epoch"] <= time.time()
    assert float(parked["timeout_s"]) > 0

    applied: list[TaskSnapshot] = []

    async def apply(snapshot, event):
        applied.append(snapshot)

    orch._apply = apply  # type: ignore[method-assign]
    assert snapshot.last_action is not None
    snapshot.last_action["at_epoch"] = time.time() - 10_000
    asyncio.run(orch._reap_timeouts())
    assert [snapshot.task_id for snapshot in applied] == ["p1"]


def test_orphan_requeue_picks_up_the_task_no_reaper_matched():
    orphan = _snapshot(
        "o1", state=TaskState.CODING, claimable=False, claimed_by="", reaps=2
    )
    bus = ZombieBus([orphan])
    orch = _orchestrator(bus)
    applied: list[TaskSnapshot] = []

    async def apply(snapshot, event):
        applied.append(snapshot)

    orch._apply = apply  # type: ignore[method-assign]
    asyncio.run(orch._reap_orphans())

    assert bus.requeued == ["o1"]
    assert applied == []
    assert any(event == "claim.reaped" for event, _ in bus.events)
    assert bus.published == ["mesh.task.o1.requeue"]


def test_orphan_reaper_leaves_fanout_parents_and_human_waits_alone():
    parent = _snapshot(
        "p1",
        state=TaskState.CODING,
        claimable=False,
        claimed_by="",
        last_action={"role": "fanout-wait", "at_epoch": time.time() - 5000},
    )
    human = _snapshot("h1", state=TaskState.WAIT_INPUT, claimable=False, claimed_by="")
    bus = ZombieBus([parent, human])
    orch = _orchestrator(bus)

    asyncio.run(orch._reap_orphans())

    assert bus.requeued == []


def test_orphan_past_the_cap_fails_instead_of_requeueing_again():
    orphan = _snapshot(
        "o2",
        state=TaskState.CODING,
        claimable=False,
        claimed_by="",
        reaps=6,
    )
    bus = ZombieBus([orphan])
    orch = _orchestrator(bus)
    applied: list[tuple[str, str]] = []

    async def apply(snapshot, event):
        applied.append((snapshot.task_id, event.reason))

    orch._apply = apply  # type: ignore[method-assign]
    asyncio.run(orch._reap_orphans())

    assert bus.requeued == []
    assert applied and applied[0][0] == "o2"
    assert "without progress" in applied[0][1]


def test_stale_claim_past_the_cap_fails_instead_of_requeueing_again():
    stale = _snapshot(
        "s1",
        state=TaskState.CODING,
        claimable=False,
        claimed_by="node-c-coder",
        reaps=6,
        last_action={"role": "coder", "at_epoch": time.time() - 10_000, "timeout_s": 60},
    )
    bus = ZombieBus([stale])
    orch = _orchestrator(bus)
    applied: list[tuple[str, str]] = []

    async def apply(snapshot, event):
        applied.append((snapshot.task_id, event.reason))

    orch._apply = apply  # type: ignore[method-assign]
    asyncio.run(orch._reap_stale_claims())

    assert applied and applied[0][0] == "s1"
    assert "without progress" in applied[0][1]

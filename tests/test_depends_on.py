"""Cross-task ordering: a submission can wait for another task (`--after`).

Covers the three outcomes of the dependency sweep:
- prerequisite DONE  -> dependent released (claimable restored, claim event)
- prerequisite FAILED -> dependent failed with the blocking id, no retry burn
- prerequisite still running -> dependent stays parked

Pure in-process: FakeBus only, no NATS, no orchestrator process.
"""

from __future__ import annotations

import asyncio

from memnc.config import get_settings
from memnc.orchestrator import Orchestrator
from memnc.schema import (
    Envelope,
    TaskSnapshot,
    TaskState,
    TaskSubmission,
)


class FakeBus:
    def __init__(self, snaps: list[TaskSnapshot]) -> None:
        self.snaps = {s.task_id: s for s in snaps}
        self.events: list[tuple[str, str, str]] = []
        self.dead: list[tuple[str, str]] = []

    async def list_tasks(self) -> list[TaskSnapshot]:
        return list(self.snaps.values())

    async def get_snapshot(self, task_id: str) -> TaskSnapshot | None:
        return self.snaps.get(task_id)

    async def put_snapshot(self, snapshot: TaskSnapshot) -> None:
        self.snaps[snapshot.task_id] = snapshot

    async def emit_event(self, snapshot: TaskSnapshot, event: str, detail: str) -> None:
        self.events.append((snapshot.task_id, event, detail))

    async def dead_letter(self, envelope: Envelope, reason: str) -> None:
        self.dead.append((envelope.task_id, reason))


def _snap(task_id: str, state: TaskState, **kw) -> TaskSnapshot:
    return TaskSnapshot(
        task_id=task_id,
        trace_id=f"tr-{task_id}",
        task=f"task {task_id}",
        state=state,
        origin_node=get_settings().node_name,
        **kw,
    )


def _orch(bus: FakeBus) -> Orchestrator:
    orch = object.__new__(Orchestrator)
    orch.bus = bus  # type: ignore[assignment]
    orch.settings = get_settings()
    return orch


def _events(bus: FakeBus, task_id: str) -> list[str]:
    return [e for tid, e, _ in bus.events if tid == task_id]


def test_schema_defaults_hold_no_dependency():
    sub = TaskSubmission(task="do a thing")
    assert sub.depends_on == []
    snap = _snap("t", TaskState.RECEIVED)
    assert snap.waiting_on == []
    assert snap.release_claimable is False


def test_dependent_released_once_prerequisite_is_done():
    dep = _snap("dep", TaskState.DONE)
    task = _snap(
        "child",
        TaskState.RECEIVED,
        claimable=False,
        release_claimable=True,
        waiting_on=["dep"],
    )
    bus = FakeBus([dep, task])
    asyncio.run(_orch(bus)._release_dependents())

    released = bus.snaps["child"]
    assert released.waiting_on == []
    assert released.claimable is True
    assert released.next_role == "planner"  # self_pipeline is on by default
    assert _events(bus, "child") == ["task.released", "task.claimable"]
    assert bus.dead == []


def test_dependent_stays_parked_while_prerequisite_runs():
    dep = _snap("dep", TaskState.CODING)
    task = _snap(
        "child",
        TaskState.RECEIVED,
        claimable=False,
        release_claimable=True,
        waiting_on=["dep"],
    )
    bus = FakeBus([dep, task])
    asyncio.run(_orch(bus)._release_dependents())

    parked = bus.snaps["child"]
    assert parked.state is TaskState.RECEIVED
    assert parked.waiting_on == ["dep"]
    assert parked.claimable is False
    assert _events(bus, "child") == []


def test_failed_prerequisite_fails_the_dependent_without_dispatch():
    dep = _snap("dep", TaskState.FAILED)
    task = _snap(
        "child",
        TaskState.RECEIVED,
        claimable=False,
        release_claimable=True,
        waiting_on=["dep"],
    )
    bus = FakeBus([dep, task])
    asyncio.run(_orch(bus)._release_dependents())

    failed = bus.snaps["child"]
    assert failed.state is TaskState.FAILED
    assert failed.error == "blocked by dependency dep"
    assert _events(bus, "child") == ["task.failed"]
    assert bus.dead and bus.dead[0][0] == "child"


def test_cancelled_prerequisite_also_blocks():
    dep = _snap("dep", TaskState.CANCELLED)
    task = _snap(
        "child",
        TaskState.RECEIVED,
        claimable=False,
        release_claimable=True,
        waiting_on=["dep"],
    )
    bus = FakeBus([dep, task])
    asyncio.run(_orch(bus)._release_dependents())
    assert bus.snaps["child"].state is TaskState.FAILED


def test_unknown_dependency_is_reported_at_release_time():
    task = _snap(
        "child",
        TaskState.RECEIVED,
        claimable=False,
        release_claimable=True,
        waiting_on=["ghost"],
    )
    bus = FakeBus([task])
    asyncio.run(_orch(bus)._release_dependents())
    # Replica lag must not fail the task: it stays parked.
    assert bus.snaps["child"].state is TaskState.RECEIVED
    assert bus.snaps["child"].waiting_on == ["ghost"]


def _accept(orch: Orchestrator, bus: FakeBus, submission: TaskSubmission):
    async def _noop(snapshot):
        return None

    orch._save_background = _noop  # type: ignore[method-assign]
    orch._maybe_request_model = _noop  # type: ignore[method-assign]
    return asyncio.run(orch._accept_submission(submission))


def test_submit_with_after_parks_the_task_until_the_dependency_is_done():
    dep = _snap("dep", TaskState.CODING)
    bus = FakeBus([dep])
    orch = _orch(bus)

    snap = _accept(orch, bus, TaskSubmission(task="write the test", depends_on=["dep"], claimable=True))

    assert snap.task_id in bus.snaps
    assert snap.waiting_on == ["dep"]
    assert snap.claimable is False
    assert snap.next_role == ""
    assert snap.release_claimable is True
    assert _events(bus, snap.task_id) == ["task.received", "task.blocked"]


def test_submit_with_after_on_a_done_dependency_runs_immediately():
    dep = _snap("dep", TaskState.DONE)
    bus = FakeBus([dep])
    snap = _accept(
        _orch(bus), bus, TaskSubmission(task="write the test", depends_on=["dep"], claimable=True)
    )
    assert snap.waiting_on == []
    assert snap.claimable is True
    assert _events(bus, snap.task_id) == ["task.received", "task.claimable"]


def test_submit_with_unknown_dependency_is_rejected():
    bus = FakeBus([])
    try:
        _accept(_orch(bus), bus, TaskSubmission(task="orphan", depends_on=["nope"]))
    except ValueError as exc:
        assert "unknown dependency" in str(exc)
    else:  # pragma: no cover - the gate must raise
        raise AssertionError("unknown dependency was accepted")
    assert bus.snaps == {}

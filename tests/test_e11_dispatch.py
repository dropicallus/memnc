"""E11: attempt-id command matching and workflow-state pruning."""

from __future__ import annotations

from test_trust_fake import FakeKV

from memnc.bus import Bus
from memnc.config import Settings
from memnc.schema import Envelope, Kind, TaskSnapshot, TaskState


def _bus(kv: FakeKV) -> Bus:
    """A Bus wired to the fake KV only — no NATS connection needed."""
    bus = Bus(Settings())
    bus.kv = kv
    return bus


def _snapshot(
    task_id: str,
    *,
    state: TaskState = TaskState.RECEIVED,
    attempt: int = 0,
) -> TaskSnapshot:
    return TaskSnapshot(
        task_id=task_id,
        trace_id=f"trace-{task_id}",
        task=f"do {task_id}",
        state=state,
        attempt=attempt,
    )


def _envelope(task_id: str, attempt: int) -> Envelope:
    return Envelope(
        task_id=task_id,
        trace_id=f"trace-{task_id}",
        kind=Kind.COMMAND,
        attempt=attempt,
        payload={"cmd": "run"},
    )


async def test_stale_attempt_command_acked_but_not_executed() -> None:
    kv = FakeKV()
    bus = _bus(kv)
    await bus.put_snapshot(_snapshot("t1", attempt=2))

    executed: list[Envelope] = []

    def handler(env: Envelope) -> str:
        executed.append(env)
        return "ran"

    result = await bus.dispatch_command(_envelope("t1", attempt=1), handler)
    assert result is None  # acked (message dropped), nothing executed
    assert executed == []


async def test_current_attempt_command_executes() -> None:
    kv = FakeKV()
    bus = _bus(kv)
    await bus.put_snapshot(_snapshot("t1", attempt=2))

    executed: list[Envelope] = []

    def handler(env: Envelope) -> str:
        executed.append(env)
        return "ran"

    result = await bus.dispatch_command(_envelope("t1", attempt=2), handler)
    assert result == "ran"
    assert [e.attempt for e in executed] == [2]


async def test_unknown_task_command_runs_as_matching() -> None:
    # No stored snapshot: the command's own attempt is the only reference.
    bus = _bus(FakeKV())
    ran = await bus.dispatch_command(
        _envelope("ghost", attempt=0), lambda env: "ran"
    )
    assert ran == "ran"


async def test_prune_workflow_state_removes_terminal_keeps_live() -> None:
    kv = FakeKV()
    bus = _bus(kv)
    await bus.put_snapshot(_snapshot("done-1", state=TaskState.DONE))
    await bus.put_snapshot(_snapshot("failed-1", state=TaskState.FAILED))
    await bus.put_snapshot(_snapshot("cancelled-1", state=TaskState.CANCELLED))
    await bus.put_snapshot(_snapshot("coding-1", state=TaskState.CODING))
    await bus.put_snapshot(_snapshot("received-1", state=TaskState.RECEIVED))
    await bus.put_snapshot(_snapshot("waiting-1", state=TaskState.WAIT_INPUT))
    await kv.put("bg.companion", b"{}")  # non-task key must survive pruning

    pruned = await bus.prune_workflow_state()

    assert sorted(pruned) == ["cancelled-1", "done-1", "failed-1"]
    for task_id in ("coding-1", "received-1", "waiting-1"):
        assert await bus.get_snapshot(task_id) is not None
    for task_id in ("done-1", "failed-1", "cancelled-1"):
        assert await bus.get_snapshot(task_id) is None
    assert "bg.companion" in kv._store

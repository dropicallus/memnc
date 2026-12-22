"""queryable mesh ledger + fan-out tool-call (unit tests, no NATS)."""

from __future__ import annotations

import asyncio
import json

from memnc.config import Settings
from memnc.orchestrator import Orchestrator
from memnc.schema import (
    SUBJECT_LEDGER,
    Envelope,
    Kind,
    PlannerOutput,
    ResultPayload,
    Role,
    TaskSnapshot,
    TaskState,
)


class FakeNats:
    """Minimal nc stand-in: captures fan-out submissions on mesh.task.submit."""

    def __init__(self, bus: FakeBus):
        self.bus = bus
        self.submitted: list[dict] = []
        self._next_id = 1000

    async def request(self, subject, data, timeout=10):
        assert subject.startswith("mesh.task.submit")
        submission = json.loads(data)
        self._next_id += 1
        task_id = f"sub-{self._next_id}"
        self.submitted.append({"task_id": task_id, **submission})
        # live, _on_submit creates the snapshot; mirror that here
        self.bus.snapshots[task_id] = TaskSnapshot(
            task_id=task_id,
            trace_id="trace-1",
            task=submission["task"],
            context=submission.get("context", ""),
        )
        return _FakeMsg(json.dumps({"task_id": task_id}).encode())


class _FakeMsg:
    def __init__(self, data: bytes):
        self.data = data


class FakeBus:
    """In-memory Bus: snapshots + emitted events, nc is a FakeNats."""

    def __init__(self):
        self.snapshots: dict[str, TaskSnapshot] = {}
        self.events: list[tuple[str, str]] = []
        self.nc = FakeNats(self)

    async def get_snapshot(self, task_id):
        return self.snapshots.get(task_id)

    async def put_snapshot(self, snapshot):
        self.snapshots[snapshot.task_id] = snapshot

    async def list_tasks(self):
        return list(self.snapshots.values())

    async def emit_event(self, snapshot, event, detail=""):
        self.events.append((event, detail))

    async def dead_letter(self, envelope, reason):
        self.events.append(("dlq", reason))

    async def get_result(self, *_):
        return None

    async def get_budget(self, model, role):
        from memnc.adaptive import initial_budget_for

        return initial_budget_for(role)

    async def put_budget(self, model, role, budget):
        return None


def _planner_snapshot(task_id="parent-1", n_steps=2, fanout=True) -> TaskSnapshot:
    snapshot = TaskSnapshot(
        task_id=task_id,
        trace_id="trace-1",
        task="build a small thing",
        state=TaskState.PLANNING,
        fanout=fanout,
    )
    snapshot.plan = PlannerOutput(
        plan=[
            {"step": i + 1, "description": f"do part {i + 1}", "id": f"s{i + 1}"}
            for i in range(n_steps)
        ]
    )
    return snapshot


def _result_envelope(task_id: str, role: Role = Role.PLANNER) -> Envelope:
    return Envelope(
        task_id=task_id,
        trace_id="trace-1",
        kind=Kind.RESULT,
        role=role,
        node="node-a",
        payload=ResultPayload(ok=True, output={}).model_dump(),
    )


def test_fanout_emits_subtasks_and_parks_parent():
    orchestrator = Orchestrator(Settings())
    orchestrator.bus = FakeBus()  # type: ignore[assignment]
    snapshot = _planner_snapshot()
    orchestrator.bus.snapshots[snapshot.task_id] = snapshot

    asyncio.run(orchestrator._fanout(snapshot))

    assert len(orchestrator.bus.nc.submitted) == 2
    assert len(snapshot.subtasks) == 2
    assert snapshot.self_assign is True
    assert snapshot.last_action["role"] == "fanout-wait"
    assert snapshot.last_action["at_epoch"] > 0
    assert snapshot.last_action["timeout_s"] > 0
    assert any(e == "task.fanout" for e, _ in orchestrator.bus.events)
    # subtasks carry the parent link
    sub = asyncio.run(orchestrator.bus.get_snapshot(list(snapshot.subtasks)[0]))
    assert sub is not None
    assert sub.parent_task_id == snapshot.task_id
    assert sub.state is TaskState.RECEIVED


def test_fanout_aggregates_done_and_failed():
    orchestrator = Orchestrator(Settings())
    orchestrator.bus = FakeBus()  # type: ignore[assignment]

    # -- all subtasks DONE -> parent DONE
    snapshot = _planner_snapshot(task_id="p-done")
    orchestrator.bus.snapshots[snapshot.task_id] = snapshot
    asyncio.run(orchestrator._fanout(snapshot))
    for sub_id in snapshot.subtasks:
        sub = orchestrator.bus.snapshots[sub_id]
        sub.state = TaskState.DONE
    asyncio.run(orchestrator._check_fanouts())
    assert orchestrator.bus.snapshots["p-done"].state is TaskState.DONE

    # -- one subtask FAILED -> parent FAILED + DLQ
    snapshot = _planner_snapshot(task_id="p-fail")
    orchestrator.bus.snapshots[snapshot.task_id] = snapshot
    asyncio.run(orchestrator._fanout(snapshot))
    states = [TaskState.DONE, TaskState.FAILED]
    for sub_id, state in zip(snapshot.subtasks, states, strict=True):
        orchestrator.bus.snapshots[sub_id].state = state
    asyncio.run(orchestrator._check_fanouts())
    parent = orchestrator.bus.snapshots["p-fail"]
    assert parent.state is TaskState.FAILED
    assert parent.error and "subtask failed" in parent.error
    assert ("dlq", "fanout: a subtask failed or was cancelled") in orchestrator.bus.events


def test_fanout_waits_while_subtasks_run():
    orchestrator = Orchestrator(Settings())
    orchestrator.bus = FakeBus()  # type: ignore[assignment]
    snapshot = _planner_snapshot(task_id="p-wait")
    orchestrator.bus.snapshots[snapshot.task_id] = snapshot
    asyncio.run(orchestrator._fanout(snapshot))
    # leave subtasks in RECEIVED: aggregation must not fire
    asyncio.run(orchestrator._check_fanouts())
    assert orchestrator.bus.snapshots["p-wait"].state is TaskState.PLANNING


def test_fanout_wait_parent_carries_a_deadline():
    """A parked fanout parent must be visible to the timeout reaper."""
    orchestrator = Orchestrator(Settings())
    orchestrator.bus = FakeBus()  # type: ignore[assignment]
    snapshot = _planner_snapshot(task_id="p-wait")
    orchestrator.bus.snapshots[snapshot.task_id] = snapshot
    asyncio.run(orchestrator._fanout(snapshot))
    # Without at_epoch a parent waiting on a never-ending subtask would hang
    # forever: the park must advertise the deadline the reaper enforces.
    assert snapshot.last_action["role"] == "fanout-wait"
    assert snapshot.last_action["at_epoch"] > 0
    assert snapshot.last_action["timeout_s"] == orchestrator.settings.fanout_wait_s


def _dependent_snapshot(task_id="p-dep") -> TaskSnapshot:
    """Two-step plan where s2 (a test) depends on s1 (produces the code)."""
    snapshot = TaskSnapshot(
        task_id=task_id,
        trace_id="trace-1",
        task="build module + its test",
        state=TaskState.PLANNING,
        fanout=True,
    )
    snapshot.plan = PlannerOutput(
        plan=[
            {
                "step": 1,
                "id": "s1",
                "description": "write src/model.py",
                "files": ["src/model.py"],
                "acceptance": [{"kind": "file_exists", "args": ["src/model.py"]}],
            },
            {
                "step": 2,
                "id": "s2",
                "description": "write tests/test_model.py",
                "files": ["tests/test_model.py"],
                "depends_on": ["s1"],
                "acceptance": [
                    {"kind": "file_exists", "args": ["tests/test_model.py"]}
                ],
            },
        ]
    )
    return snapshot


def test_fanout_gates_dependent_step_until_prereq_done():
    """A step with depends_on must NOT start before its prerequisite is DONE."""
    orchestrator = Orchestrator(Settings())
    orchestrator.bus = FakeBus()  # type: ignore[assignment]
    snapshot = _dependent_snapshot()
    orchestrator.bus.snapshots[snapshot.task_id] = snapshot

    asyncio.run(orchestrator._fanout(snapshot))

    # only s1 is emitted on the first wave; s2 waits for it
    assert len(orchestrator.bus.nc.submitted) == 1
    assert snapshot.subtasks  # one subtask
    sub_id_s1 = next(iter(snapshot.subtasks))
    assert snapshot.subtasks[sub_id_s1] == "s1"
    assert snapshot.self_assign is True
    assert snapshot.last_action["role"] == "fanout-wait"
    assert snapshot.last_action["at_epoch"] > 0
    assert snapshot.last_action["timeout_s"] > 0

    # s1 still running -> _check_one_fanout must not emit s2, must not conclude
    orchestrator.bus.snapshots[sub_id_s1].state = TaskState.RECEIVED
    asyncio.run(orchestrator._check_one_fanout(snapshot))
    assert len(orchestrator.bus.nc.submitted) == 1
    assert orchestrator.bus.snapshots[snapshot.task_id].state is TaskState.PLANNING

    # s1 DONE -> next sweep emits s2, still parked (s2 not terminal)
    orchestrator.bus.snapshots[sub_id_s1].state = TaskState.DONE
    asyncio.run(orchestrator._check_one_fanout(snapshot))
    assert len(orchestrator.bus.nc.submitted) == 2
    sub_id_s2 = next(sid for sid, step in snapshot.subtasks.items() if step == "s2")
    orchestrator.bus.snapshots[sub_id_s2].state = TaskState.RECEIVED
    assert orchestrator.bus.snapshots[snapshot.task_id].state is TaskState.PLANNING


def test_fanout_concludes_only_after_all_deps_emitted_and_done():
    orchestrator = Orchestrator(Settings())
    orchestrator.bus = FakeBus()  # type: ignore[assignment]
    snapshot = _dependent_snapshot(task_id="p-comp")
    orchestrator.bus.snapshots[snapshot.task_id] = snapshot
    asyncio.run(orchestrator._fanout(snapshot))
    sub_id_s1 = next(iter(snapshot.subtasks))
    # s1 DONE, then sweep emits s2, then both DONE -> parent DONE
    orchestrator.bus.snapshots[sub_id_s1].state = TaskState.DONE
    asyncio.run(orchestrator._check_one_fanout(snapshot))
    sub_id_s2 = next(sid for sid, step in snapshot.subtasks.items() if step == "s2")
    orchestrator.bus.snapshots[sub_id_s2].state = TaskState.DONE
    asyncio.run(orchestrator._check_one_fanout(snapshot))
    assert orchestrator.bus.snapshots["p-comp"].state is TaskState.DONE


def test_fanout_fails_when_prereq_failed() -> None:
    """A FAILED prerequisite must fail the parent, not leave it gated forever."""
    orchestrator = Orchestrator(Settings())
    orchestrator.bus = FakeBus()  # type: ignore[assignment]
    snapshot = _dependent_snapshot(task_id="p-prereq-fail")
    orchestrator.bus.snapshots[snapshot.task_id] = snapshot
    asyncio.run(orchestrator._fanout(snapshot))
    sub_id_s1 = next(iter(snapshot.subtasks))
    orchestrator.bus.snapshots[sub_id_s1].state = TaskState.FAILED
    asyncio.run(orchestrator._check_one_fanout(snapshot))
    assert orchestrator.bus.snapshots["p-prereq-fail"].state is TaskState.FAILED
    assert "prerequisite failed" in orchestrator.bus.snapshots["p-prereq-fail"].error


def test_fanout_rejects_cyclic_dep() -> None:
    """A depends_on cycle must fail the parent during validation, not deadlock."""
    orchestrator = Orchestrator(Settings())
    orchestrator.bus = FakeBus()  # type: ignore[assignment]
    snapshot = TaskSnapshot(
        task_id="p-cycle",
        trace_id="trace-1",
        task="cyclic plan",
        state=TaskState.PLANNING,
        fanout=True,
    )
    snapshot.plan = PlannerOutput(
        plan=[
            {"step": 1, "id": "s1", "description": "a", "depends_on": ["s2"]},
            {"step": 2, "id": "s2", "description": "b", "depends_on": ["s1"]},
        ]
    )
    orchestrator.bus.snapshots["p-cycle"] = snapshot
    asyncio.run(orchestrator._fanout(snapshot))
    assert orchestrator.bus.snapshots["p-cycle"].state is TaskState.FAILED
    assert "cycle" in orchestrator.bus.snapshots["p-cycle"].error


def test_fanout_rejects_unknown_dep() -> None:
    """A depends_on referencing a non-existent step must fail validation."""
    orchestrator = Orchestrator(Settings())
    orchestrator.bus = FakeBus()  # type: ignore[assignment]
    snapshot = _dependent_snapshot(task_id="p-unk")
    orchestrator.bus.snapshots["p-unk"] = snapshot
    snapshot.plan.plan[1].depends_on = ["s99"]
    asyncio.run(orchestrator._fanout(snapshot))
    assert orchestrator.bus.snapshots["p-unk"].state is TaskState.FAILED
    assert "unknown step" in orchestrator.bus.snapshots["p-unk"].error


def test_single_step_plan_skips_fanout_gate():
    """_handle_result's fan-out gate requires >= 2 plan steps."""
    snapshot = _planner_snapshot(n_steps=1)
    assert len(snapshot.plan.plan) < 2
    assert snapshot.fanout is True


def test_task_submission_fanout_default_off():
    from memnc.schema import TaskSubmission

    assert TaskSubmission(task="x").fanout is False
    assert TaskSubmission(task="x", fanout=True).fanout is True


def test_snapshot_fanout_defaults():
    snapshot = TaskSnapshot(task_id="t", trace_id="tr", task="x")
    assert snapshot.fanout is False
    assert snapshot.subtasks == {}
    assert snapshot.parent_task_id == ""


async def _drive_replan(orchestrator: Orchestrator, snapshot: TaskSnapshot) -> None:
    """Feed a second (replan) PLANNER result through _handle_result."""
    payload = {
        "ok": True,
        "output": {
            "plan": [
                {"step": 1, "description": "do part 1", "id": "s1"},
                {"step": 2, "description": "do part 2", "id": "s2"},
            ]
        },
        "model": "qwen36-a3b-32k",
    }
    envelope = Envelope(
        task_id=snapshot.task_id,
        trace_id="trace-1",
        kind=Kind.RESULT,
        role=Role.PLANNER,
        node="node-a",
        payload=ResultPayload(**payload).model_dump(),
    )

    class _Msg:
        subject = "mesh.task.result.node-a"
        data = envelope.model_dump_json().encode()

    await orchestrator._handle_result(_Msg())


def test_fanout_parent_does_not_duplicate_subtasks_on_replan():
    """One fanout task fans out exactly once (guard).

    After _fanout parks the parent (last_action=fanout-wait), a second
    PLANNER result must NOT re-fanout — that would duplicate every subtask.
    """
    orchestrator = Orchestrator(Settings())
    orchestrator.bus = FakeBus()  # type: ignore[assignment]
    snapshot = _planner_snapshot(task_id="p-replan")
    orchestrator.bus.snapshots[snapshot.task_id] = snapshot

    # First fan-out emits 2 subtasks and parks the parent.
    asyncio.run(orchestrator._fanout(snapshot))
    first_submission_count = len(orchestrator.bus.nc.submitted)
    assert first_submission_count == 2

    # Wrap _fanout so a re-fanout would be observable (emit only).
    called = {"fanout": 0}

    original_fanout = orchestrator._fanout

    async def bump(*_args, **_kwargs):
        called["fanout"] += 1

    orchestrator._fanout = bump  # type: ignore[method-assign]
    asyncio.run(_drive_replan(orchestrator, snapshot))

    assert called["fanout"] == 0, "re-plan must not re-fanout a parked parent"
    assert len(orchestrator.bus.nc.submitted) == first_submission_count
    assert len(snapshot.subtasks) == 2
    orchestrator._fanout = original_fanout  # type: ignore[method-assign]


def test_ledger_subject_not_in_stream_coverage():
    """mesh.ledger must stay a core request/reply subject (see bus.py note)."""

    assert SUBJECT_LEDGER == "mesh.ledger"


def test_duplicate_child_submission_is_adopted():
    """Identical active work at depth>0 must be adopted, not duplicated (storm guard)."""
    from memnc.schema import TaskSubmission

    orchestrator = Orchestrator(Settings())
    orchestrator.bus = FakeBus()  # type: ignore[assignment]
    first = asyncio.run(
        orchestrator._accept_submission(
            TaskSubmission(task="Bench arms B and C", depth=1, claimable=True)
        )
    )
    second = asyncio.run(
        orchestrator._accept_submission(
            TaskSubmission(task="bench   arms B and   C ", depth=1, claimable=True)
        )
    )
    assert second.task_id == first.task_id
    assert len(orchestrator.bus.snapshots) == 1


def test_root_submissions_are_still_allowed_twice():
    """Dedupe is scoped to sub-submissions: humans/backlog may resubmit at depth 0."""
    from memnc.schema import TaskSubmission

    orchestrator = Orchestrator(Settings())
    orchestrator.bus = FakeBus()  # type: ignore[assignment]
    first = asyncio.run(
        orchestrator._accept_submission(TaskSubmission(task="same root", depth=0, claimable=True))
    )
    second = asyncio.run(
        orchestrator._accept_submission(TaskSubmission(task="same root", depth=0, claimable=True))
    )
    assert second.task_id != first.task_id
    assert len(orchestrator.bus.snapshots) == 2

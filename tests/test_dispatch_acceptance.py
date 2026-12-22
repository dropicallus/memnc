"""The coder must receive plan criteria, not the previous gate evidence."""

from __future__ import annotations

import asyncio

from memnc.config import Settings
from memnc.orchestrator import Orchestrator
from memnc.schema import PlannerOutput, PlanStep, Role, TaskSnapshot


class _CaptureBus:
    def __init__(self) -> None:
        self.published: list = []

    async def put_snapshot(self, snapshot) -> None:
        pass

    async def publish_envelope(self, subject, envelope) -> None:
        self.published.append((subject, envelope))

    async def emit_event(self, snapshot, event, detail="") -> None:
        pass


def _dispatch(snap: TaskSnapshot, role: Role = Role.CODER):
    bus = _CaptureBus()
    orch = Orchestrator(Settings())
    orch.bus = bus  # type: ignore[assignment]
    asyncio.run(orch._dispatch(snap, role))
    assert bus.published
    return bus.published[0][1].payload


def test_coder_gets_plan_criteria_not_acceptance_evidence():
    snap = TaskSnapshot(
        task_id="t1",
        trace_id="t1",
        task="change a file",
        acceptance="[PASS] file_contains a.py X\n[FAIL] command pytest -q",
        plan=PlannerOutput(
            plan=[
                PlanStep(
                    step=1,
                    description="one",
                    acceptance=[{"kind": "file_exists", "args": ["a.py"]}],
                    changes=True,
                ),
                PlanStep(
                    step=2,
                    description="two",
                    acceptance=[{"kind": "file_contains", "args": ["a.py", "X"]}],
                    changes=True,
                ),
            ]
        ),
    )
    payload = _dispatch(snap)
    assert payload["acceptance"] == "file_exists a.py\nfile_contains a.py X"
    assert "[PASS]" not in payload["acceptance"]
    assert "[FAIL]" not in payload["acceptance"]


def test_coder_does_not_inherit_evidence_without_a_plan():
    snap = TaskSnapshot(
        task_id="t2",
        trace_id="t2",
        task="retry on a clean tree",
        acceptance="[PASS] file_exists a.py\n[FAIL] command pytest -q",
    )
    assert _dispatch(snap)["acceptance"] == ""


def test_coder_falls_back_to_top_level_criteria_without_a_plan():
    snap = TaskSnapshot(
        task_id="t3",
        trace_id="t3",
        task="subtask with a contract",
        acceptance_criteria=[{"kind": "file_exists", "args": ["out.txt"]}],
    )
    assert _dispatch(snap)["acceptance"] == "file_exists out.txt"

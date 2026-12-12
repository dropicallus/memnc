"""A parked deadlock escalation ends the step in WAIT_INPUT.

The ladder already put an ask on the bus; running the gates afterwards and
handing the FSM a ``result`` event would start another revision underneath the
open question. The worker must not retry once ``escalate_stuck`` parked.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

from test_m10 import FakeBus, _result_envelope

from memnc import escalation
from memnc import worker as worker_mod
from memnc.config import Settings
from memnc.escalation import EscalationResult
from memnc.schema import ResultPayload, Role, TaskSnapshot, TaskState
from memnc.worker import Worker


def test_parked_deadlock_escalation_parks_the_task(monkeypatch):
    settings = Settings(
        role="critic",
        node_name="node-a",
        deadlock_streak_threshold=1,
        max_attempts=3,
    )
    bus = FakeBus()
    worker = Worker(settings, bus=bus)

    async def fake_feedback(coder_model, critic_model, *, verdict_rejected=None):
        rep = SimpleNamespace(consecutive_rejections=0, retired=False, critic_streak=1)
        return rep, rep

    bus.record_critic_feedback = fake_feedback

    ladder_calls: list[str] = []

    async def fake_escalate(
        bus_, snapshot, reason, *, settings=None, kind="", feedback=""
    ):
        ladder_calls.append(kind)
        return EscalationResult(rung=3, parked=True, events=3)

    monkeypatch.setattr(worker_mod.escalation, "escalate_stuck", fake_escalate)

    consult_rounds: list[str] = []

    async def fake_start(bus_, settings_, snapshot_):
        consult_rounds.append(snapshot_.task_id)

    monkeypatch.setattr(worker_mod.clarify, "start", fake_start)

    gates: list[str] = []

    def gate(name):
        async def run(snapshot):
            gates.append(name)

        return run

    for name in ("_acceptance_gate", "_test_gate", "_verify_gate", "_debate_round"):
        monkeypatch.setattr(worker, name, gate(name))

    snapshot = TaskSnapshot(
        task_id="deadlock-1", trace_id="t-1", task="x", state=TaskState.CRITIQUE
    )
    bus.snapshots[snapshot.task_id] = snapshot
    envelope = _result_envelope(snapshot.task_id, role=Role.CRITIC)
    result = ResultPayload(
        ok=True,
        output={"approved": False, "summary": "still broken"},
        model="critic",
    )

    asyncio.run(worker._advance(snapshot, envelope, result))

    assert ladder_calls == [escalation.DEADLOCK_ESCALATION]
    assert gates == []
    assert snapshot.state is TaskState.WAIT_INPUT

"""Step liveness: a live node holding a claim that makes no progress.

The node heartbeat proves the *process* lives; it says nothing about the step.
A coder stuck on a dead backend therefore looked identical to one that thinks
for an hour — the claim sat until its TTL (``silence_s: null`` in the run of
2026-12-16). These tests pin the second signal: a per-step beat, and a
``claim.stalled`` event that never reaps and never bumps the attempt.
"""

from __future__ import annotations

import asyncio
import json
import time

from memnc.config import Settings
from memnc.orchestrator import Orchestrator
from memnc.schema import STEP_STALL_S, SUBJECT_STEP, Envelope, Kind, Role, TaskSnapshot, TaskState


def _snapshot(task_id: str, **fields) -> TaskSnapshot:
    return TaskSnapshot(task_id=task_id, trace_id="tr-step", task="do a thing", **fields)


class ClaimBus:
    """Just enough bus for the reaper: list, get, release, emit."""

    def __init__(self, snapshots):
        self._snapshots = list(snapshots)
        self.events: list[tuple[str, str]] = []
        self.released: list[tuple[str, str]] = []

    async def list_tasks(self):
        return self._snapshots

    async def get_snapshot(self, task_id):
        return next(snap for snap in self._snapshots if snap.task_id == task_id)

    async def emit_event(self, snapshot, event, detail=""):
        self.events.append((event, detail))

    async def release_claim(self, task_id, reason, role=None):
        self.released.append((task_id, reason))
        return None


def _orchestrator(bus, **settings) -> Orchestrator:
    return Orchestrator(
        settings=Settings(node_name="orchestrator", **settings), bus=bus  # type: ignore[arg-type]
    )


def _beat_message(
    task_id: str,
    role: Role = Role.CODER,
    node: str = "node-a",
    claimed_by: str = "",
) -> object:
    payload: dict = {"role": role.value, "elapsed_s": 42}
    if claimed_by:
        payload["claimed_by"] = claimed_by
    envelope = Envelope(
        task_id=task_id,
        trace_id="tr-step",
        kind=Kind.EVENT,
        role=role,
        node=node,
        payload=payload,
    )
    return type("Msg", (), {"data": json.dumps(envelope.model_dump(mode="json")).encode()})()


def _claimed(
    task_id: str, age_s: float, claimed_by: str = "node-a:coder", **fields
) -> TaskSnapshot:
    return _snapshot(
        task_id,
        state=TaskState.CODING,
        claimed_by=claimed_by,
        claimed_at_epoch=time.time() - age_s,
        **fields,
    )


def test_step_beat_is_recorded_under_the_claim_identity():
    orch = _orchestrator(ClaimBus([]))

    asyncio.run(orch._on_step_beat(_beat_message("t-beat")))

    beat_at, elapsed = orch._step_beats[("t-beat", "node-a:coder")]
    assert time.time() - beat_at < 5
    assert elapsed == 42


def test_malformed_step_beat_is_discarded():
    orch = _orchestrator(ClaimBus([]))

    asyncio.run(orch._on_step_beat(type("Msg", (), {"data": b"not json"})()))

    assert orch._step_beats == {}
    assert orch._stall_announced == {}


def test_live_but_stalled_claim_is_announced_and_not_reaped():
    bus = ClaimBus([_claimed("t-stall", 400)])
    orch = _orchestrator(bus, claim_ttl_s=7200)
    orch._step_beats[("t-stall", "node-a:coder")] = (time.time() - 400, 300)

    asyncio.run(orch._reap_stale_claims())

    assert bus.released == []
    assert [event for event, _ in bus.events] == ["claim.stalled"]
    assert "no step progress" in bus.events[0][1]
    assert SUBJECT_STEP.format(task_id="t-stall") == "mesh.step.t-stall"


def test_a_stall_is_announced_once_per_claim():
    bus = ClaimBus([_claimed("t-once", 400)])
    orch = _orchestrator(bus, claim_ttl_s=7200)
    orch._step_beats[("t-once", "node-a:coder")] = (time.time() - 400, 300)

    asyncio.run(orch._reap_stale_claims())
    asyncio.run(orch._reap_stale_claims())

    assert [event for event, _ in bus.events] == ["claim.stalled"]


def test_a_beat_from_another_task_does_not_mark_a_fresh_claim():
    bus = ClaimBus([_claimed("t-new", 400)])
    orch = _orchestrator(bus, claim_ttl_s=7200)
    orch._step_beats[("t-previous", "node-a:coder")] = (time.time() - 400, 0)

    asyncio.run(orch._reap_stale_claims())

    assert bus.events == []


def test_a_fresh_step_beat_keeps_the_claim_quiet():
    bus = ClaimBus([_claimed("t-fresh", 400)])
    orch = _orchestrator(bus, claim_ttl_s=7200)
    orch._step_beats[("t-stall", "node-a:coder")] = (time.time(), 10)

    asyncio.run(orch._reap_stale_claims())

    assert bus.events == []
    assert bus.released == []


def test_without_a_step_beat_the_ttl_path_is_unchanged():
    bus = ClaimBus([_claimed("t-quiet", STEP_STALL_S + 100)])
    orch = _orchestrator(bus, claim_ttl_s=7200)

    asyncio.run(orch._reap_stale_claims())

    assert bus.events == []
    assert bus.released == []


def test_a_stalled_claim_is_still_reaped_once_the_ttl_expires():
    bus = ClaimBus([_claimed("t-old", 3000)])
    orch = _orchestrator(bus, claim_ttl_s=1800)
    orch._step_beats[("t-old", "node-a:coder")] = (time.time() - 3000, 0)

    asyncio.run(orch._reap_stale_claims())

    assert [task_id for task_id, _ in bus.released] == ["t-old"]
    assert "older than" in bus.released[0][1]


def test_releasing_a_claim_forgets_its_step_marker():
    bus = ClaimBus([_claimed("t-forget", 3000)])
    orch = _orchestrator(bus, claim_ttl_s=1800)
    orch._step_beats[("t-forget", "node-a:coder")] = (time.time() - 3000, 0)

    # a releasing bus so the reaper reaches the cleanup branch
    async def release(task_id, reason, role=None):
        bus.released.append((task_id, reason))
        return object()

    bus.release_claim = release  # type: ignore[method-assign]
    asyncio.run(orch._reap_stale_claims())

    assert orch._step_beats == {}
    assert orch._stall_announced == {}


def test_a_worker_beat_is_keyed_by_its_claim_identity():
    # the worker sends host~role~model~harness; that is what try_claim stores
    orch = _orchestrator(ClaimBus([]))
    claimant = "node-a~coder~qwen3-coder~codex"

    asyncio.run(orch._on_step_beat(_beat_message("t-real", claimed_by=claimant)))

    assert ("t-real", claimant) in orch._step_beats


def test_a_beat_without_any_identity_is_dropped():
    orch = _orchestrator(ClaimBus([]))
    envelope = Envelope(
        task_id="t-nobody",
        trace_id="tr-step",
        kind=Kind.EVENT,
        role=Role.CODER,
        node="",
        payload={"elapsed_s": 3},
    )

    asyncio.run(orch._on_step_beat(type("Msg", (), {"data": envelope.model_dump_json().encode()})()))

    assert orch._step_beats == {}


def test_a_worker_beat_keeps_its_own_claim_from_being_reported():
    claimed = "node-a~coder~qwen3-coder~codex"
    bus = ClaimBus([_claimed("t-alive", 400, claimed_by=claimed)])
    orch = _orchestrator(bus, claim_ttl_s=7200)

    asyncio.run(orch._on_step_beat(_beat_message("t-alive", claimed_by=claimed)))
    asyncio.run(orch._reap_stale_claims())

    assert bus.events == []

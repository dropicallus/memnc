"""Slice A: worker-driven pipeline recycles the claim on a hard model fault.

A dead backend/model (transport error, HTTP 404/5xx, timeout) must not fail
the task terminal — the claim is released back into the pool and the
remaining instances re-claim it. Content/budget failures keep the normal FSM
path. See docs/instance-pool-fallback.md.
"""

from __future__ import annotations

import asyncio
import time

import httpx
from test_m11_claim import _snapshot
from test_m14 import SilentBus

from memnc.config import Settings
from memnc.schema import Envelope, ResultPayload, TaskSnapshot, TaskState
from memnc.worker import Worker, is_model_fault


def _worker(bus: SilentBus, output: ResultPayload, **settings_overrides) -> Worker:
    settings = Settings(
        role="planner",
        mesh_claim=True,
        self_pipeline=True,
        apply_artifacts=False,
        **settings_overrides,
    )
    w = Worker(settings, bus=bus)

    async def fake_run(envelope: Envelope, snapshot: TaskSnapshot) -> ResultPayload:
        return output

    w._run = fake_run  # type: ignore[method-assign]
    return w


# -- classification ---------------------------------------------------------


def test_is_model_fault_classifies_hard_faults():
    assert is_model_fault(httpx.ConnectError("refused"))
    assert is_model_fault(httpx.TimeoutException("read timeout"))
    assert is_model_fault(httpx.HTTPStatusError("404", request=httpx.Request("GET", "http://x"), response=httpx.Response(404)))
    assert is_model_fault(RuntimeError("HTTP 500 from http://localhost:4000/v1: boom"))
    assert is_model_fault(RuntimeError("HTTP 504 from http://localhost:4000/v1: timeout"))


def test_is_model_fault_ignores_content_budget_and_context():
    assert not is_model_fault(ValueError("invalid planner output: list index"))
    assert not is_model_fault(RuntimeError("worker exceeded tool step limit"))
    assert not is_model_fault(RuntimeError("HTTP 400 from http://x: context length exceeded"))
    assert not is_model_fault(RuntimeError("HTTP 400 from http://x: prompt exceeds max context"))
    assert not is_model_fault(AssertionError("artifact apply failed"))


# -- recycle path (fault="model") -------------------------------------------


def test_model_fault_releases_claim_and_stands_down():
    bus = SilentBus(Settings())
    snap = _snapshot(
        "t-fault-1",
        state=TaskState.RECEIVED,
        claimable=True,
        next_role="planner",
    )
    asyncio.run(bus.put_snapshot(snap))
    w = _worker(bus, ResultPayload(ok=False, error="HTTP 500 from backend", fault="model"))

    claimed = asyncio.run(bus.try_claim("t-fault-1", "b:planner", role="planner"))
    assert claimed is not None
    asyncio.run(w._self_pipeline(claimed))

    after = asyncio.run(bus.get_snapshot("t-fault-1"))
    assert after is not None
    # back in the pool, same role, claimable — NOT terminal
    assert after.state is TaskState.PLANNING
    assert after.next_role == "planner"
    assert after.claimable and after.claimed_by == ""
    assert after.reaps == 1
    # recycle event emitted instead of a result envelope
    assert any(e == "claim.recycled" for e, _ in bus.events)
    assert not any(e == "state.done" for e, _ in bus.events)
    # this worker stands down for the cooldown
    assert w._model_fault_until > time.time()
    assert not w._busy and w._current_task is None


def test_model_fault_keeps_attempt_untouched():
    bus = SilentBus(Settings())
    snap = _snapshot(
        "t-fault-2",
        state=TaskState.PLANNING,
        claimable=False,
        claimed_by="b:planner",
        next_role="planner",
        attempt=2,
    )
    asyncio.run(bus.put_snapshot(snap))
    w = _worker(bus, ResultPayload(ok=False, error="connect refused", fault="model"))

    # already-claimed snapshot: run the pipeline directly (try_claim would
    # refuse a claimable=False task).
    asyncio.run(w._self_pipeline(snap))

    after = asyncio.run(bus.get_snapshot("t-fault-2"))
    assert after is not None
    assert after.reaps == 1
    assert after.attempt == 2  # infra death must not consume the weak->strong budget


def test_recycle_disabled_keeps_old_terminal_path():
    bus = SilentBus(Settings())
    snap = _snapshot(
        "t-fault-3",
        state=TaskState.RECEIVED,
        claimable=True,
        next_role="planner",
    )
    asyncio.run(bus.put_snapshot(snap))
    w = _worker(
        bus,
        ResultPayload(ok=False, error="HTTP 500 from backend", fault="model"),
        model_fault_recycle=False,
    )

    claimed = asyncio.run(bus.try_claim("t-fault-3", "b:planner", role="planner"))
    assert claimed is not None
    asyncio.run(w._self_pipeline(claimed))

    # old behavior: FSM path — no recycle event, no cooldown
    assert not any(e == "claim.recycled" for e, _ in bus.events)
    assert w._model_fault_until == 0.0


# -- non-fault failure keeps the normal FSM path -----------------------------


def test_content_failure_does_not_recycle():
    bus = SilentBus(Settings())
    snap = _snapshot(
        "t-fault-4",
        state=TaskState.RECEIVED,
        claimable=True,
        next_role="planner",
    )
    asyncio.run(bus.put_snapshot(snap))
    w = _worker(bus, ResultPayload(ok=False, error="invalid planner output"))

    claimed = asyncio.run(bus.try_claim("t-fault-4", "b:planner", role="planner"))
    assert claimed is not None
    asyncio.run(w._self_pipeline(claimed))

    assert not any(e == "claim.recycled" for e, _ in bus.events)
    assert w._model_fault_until == 0.0
    after = asyncio.run(bus.get_snapshot("t-fault-4"))
    assert after is not None
    # the normal FSM path: REVISE hands the task back claimable for the same
    # role — but WITHOUT release_claim, so reaps stays 0 and no recycle
    # event is emitted. That is the difference to the fault path.
    assert after.reaps == 0
    assert after.claimed_by == ""

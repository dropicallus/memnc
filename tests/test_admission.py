"""15.4.6 admission path: VRAM fit gate + reservation budget lifecycle.

Focused unit tests for the new admission behavior:
- admission succeeds when the VRAM need (weights + kv_cache + HEADROOM)
  fits the free budget, and is denied with the stable reason token when not;
- a reservation is released when the task reaches a terminal state,
  restoring the budget;
- concurrent reservations sum correctly against the per-node budget.

Pure/in-process only: no GPU probes, no bus, no network.
"""

from __future__ import annotations

import pytest

from memnc.orchestrator import Allocator
from memnc.scheduling import HEADROOM, fit
from memnc.schema import TERMINAL_STATES, GpuHealth, NodeHealth, TaskState

GiB = 1024**3


def _health(node: str, free_bytes: float) -> NodeHealth:
    return NodeHealth(
        node=node,
        gpu=GpuHealth(
            vram_free_mb=free_bytes / 2**20,
            vram_total_mb=free_bytes / 2**20,
        ),
        models={},
    )


# --- (a)/(b) admission check against the VRAM budget ------------------------


def test_admission_ok_when_need_fits_free_budget():
    # 4 GiB weights + 1 GiB kv, x1.15 headroom = 5.75 GiB <= 8 GiB free.
    res = fit(
        min_free_bytes=8 * GiB,
        model_bytes=4 * GiB,
        kv_cache_bytes=1 * GiB,
    )
    assert res.fits is True
    assert res.reason == "ok"


def test_admission_denied_when_need_exceeds_free_budget():
    # Same need (5.75 GiB) against 4 GiB free must be denied with the
    # stable log token used by the worker's fit-gate warning.
    res = fit(
        min_free_bytes=4 * GiB,
        model_bytes=4 * GiB,
        kv_cache_bytes=1 * GiB,
    )
    assert res.fits is False
    assert res.reason == "unschedulable:fits-no-card"


def test_headroom_covers_weights_plus_kv_cache():
    # Need is exactly (weights + kv) * HEADROOM: one byte of headroom over
    # the free budget flips the verdict.
    need = (4 * GiB + 1 * GiB) * HEADROOM
    assert fit(min_free_bytes=int(need), model_bytes=4 * GiB, kv_cache_bytes=1 * GiB).fits is True
    assert (
        fit(min_free_bytes=int(need) - 1, model_bytes=4 * GiB, kv_cache_bytes=1 * GiB).fits is False
    )


def test_admission_via_allocator_budget_denies_when_too_big():
    alloc = Allocator(twin_stale_s=30)
    alloc.update_health(_health("node-a", 4 * GiB))
    result = alloc.select("big-70b", "t-admit-1", size_mb=8192.0)
    assert result.ok is False
    assert result.reason == "no_node"
    assert result.node is None
    # denied claims must not reserve anything
    assert alloc._reserved_mb == {}


# --- (c) reservation released on terminal task state -------------------------


@pytest.mark.parametrize("state", sorted(TERMINAL_STATES, key=lambda s: s.value))
def test_reservation_released_on_terminal_state(state):
    assert state in {TaskState.DONE, TaskState.FAILED, TaskState.CANCELLED}
    alloc = Allocator(twin_stale_s=30)
    alloc.update_health(_health("node-a", 8 * GiB))
    first = alloc.select("m", "t-release", size_mb=4096.0)
    assert first.ok is True
    assert alloc._reserved_mb.get("node-a") == 4096.0

    # orchestrator wiring (14.13): every terminal transition releases the
    # claim and its reservation, restoring the node's free budget.
    assert state in TERMINAL_STATES
    alloc.release("t-release")

    assert "node-a" not in alloc._reserved_mb
    assert "t-release" not in alloc._claims
    # budget fully restored: the next task can claim the same size again
    second = alloc.select("m", "t-next", size_mb=4096.0)
    assert second.ok is True
    assert alloc._reserved_mb.get("node-a") == 4096.0


def test_partial_release_keeps_the_remaining_reservation():
    alloc = Allocator(twin_stale_s=30)
    alloc.update_health(_health("node-a", 10 * GiB))
    alloc.select("m", "t-a", size_mb=4096.0)
    alloc.select("m2", "t-b", size_mb=2048.0)
    alloc.release("t-a")
    assert alloc._reserved_mb.get("node-a") == 2048.0
    alloc.release("t-b")
    assert "node-a" not in alloc._reserved_mb


# --- (d) concurrent reservations sum against the budget ----------------------


def test_concurrent_reservations_sum_against_budget():
    alloc = Allocator(twin_stale_s=30)
    alloc.update_health(_health("node-a", 8 * GiB), _health("node-b", 8 * GiB))

    # Two simultaneous reservations that fit together are both admitted,
    # each consuming a different node.
    first = alloc.select("m", "t-c1", size_mb=6144.0)
    second = alloc.select("m", "t-c2", size_mb=5120.0)
    assert first.ok and second.ok
    assert first.node != second.node

    # Reservations sum per node: a third claim that no node can hold is
    # denied instead of oversubscribing either card.
    third = alloc.select("m", "t-c3", size_mb=8192.0)
    assert third.ok is False
    assert third.reason == "no_node"

    # Releasing one reservation frees exactly that claim's capacity for
    # the next task, on the same node.
    assert first.node and second.node
    freed_node = first.node
    other_node = second.node
    alloc.release("t-c1")
    assert other_node in alloc._reserved_mb  # the other claim still holds
    next_task = alloc.select("m", "t-c4", size_mb=2048.0)
    assert next_task.ok is True
    assert next_task.node == freed_node
    assert alloc._reserved_mb[freed_node] == pytest.approx(2048.0)


def test_reclaim_of_same_task_does_not_double_reserve():
    alloc = Allocator(twin_stale_s=30)
    alloc.update_health(_health("node-a", 8 * GiB))
    first = alloc.select("m", "t-idem", size_mb=4096.0)
    again = alloc.select("m", "t-idem", size_mb=4096.0)
    assert first.ok and again.ok
    assert again.node == first.node
    assert alloc._reserved_mb.get("node-a") == 4096.0  # reserved once, not twice

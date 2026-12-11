"""T1.6: VRAM as a schedulable resource on the admission path (§15.4.6).

Admission reads the per-node VRAM budget, checks the task's estimated
requirement against the free capacity (minus live reservations) before the
task is routed, denies with a typed reason when capacity is insufficient,
and releases the reservation once the task reaches a terminal state.
"""

from __future__ import annotations

from memnc.orchestrator import Allocator
from memnc.scheduling import fit
from memnc.schema import GpuHealth, ModelEntry, NodeHealth


def _health(node: str, free_mb: float, loaded: dict[str, ModelEntry] | None = None) -> NodeHealth:
    return NodeHealth(
        node=node,
        gpu=GpuHealth(vram_free_mb=free_mb, vram_total_mb=16384.0),
        models=loaded or {},
    )


def test_admission_succeeds_when_vram_fits():
    alloc = Allocator(twin_stale_s=30)
    alloc.update_health(_health("node-a", 8000.0), _health("node-b", 4000.0))
    result = alloc.select("coder-7b", "t1", size_mb=3000.0)
    assert result.ok is True
    assert result.node is not None  # the node with the most free VRAM wins


def test_admission_denied_when_capacity_insufficient():
    alloc = Allocator(twin_stale_s=30)
    alloc.update_health(_health("node-a", 4000.0))
    result = alloc.select("huge-70b", "t2", size_mb=9000.0)
    assert result.ok is False
    assert result.node is None
    assert result.reason == "no_node"  # typed denial reason


def test_reservation_released_when_task_terminal():
    alloc = Allocator(twin_stale_s=30)
    alloc.update_health(_health("node-a", 8000.0))
    first = alloc.select("m", "t3", size_mb=6000.0)
    assert first.ok and first.node == "node-a"
    assert alloc._reserved_mb["node-a"] == 6000.0
    # terminal state → reservation freed, capacity visible again
    alloc.release("t3")
    assert "node-a" not in alloc._reserved_mb
    second = alloc.select("m", "t4", size_mb=7000.0)
    assert second.ok and second.node == "node-a"


def test_concurrent_reservations_sum_against_budget():
    alloc = Allocator(twin_stale_s=30)
    alloc.update_health(_health("node-a", 10000.0), _health("node-b", 10000.0))
    a = alloc.select("m", "t5", size_mb=6000.0)  # takes node-a (tie → stable pick)
    b = alloc.select("m", "t6", size_mb=6000.0)  # node-a has only 4000 left
    assert a.ok and b.ok
    assert a.node != b.node  # second claim cannot double-book node-a
    c = alloc.select("m", "t7", size_mb=5000.0)  # no node has 5000 free now
    assert c.ok is False


def test_releasing_one_claim_frees_capacity_for_the_next():
    alloc = Allocator(twin_stale_s=30)
    alloc.update_health(_health("node-a", 10000.0))
    alloc.select("m", "t8", size_mb=6000.0)
    blocked = alloc.select("m", "t9", size_mb=6000.0)
    assert blocked.ok is False
    alloc.release("t8")
    retry = alloc.select("m", "t9", size_mb=6000.0)
    assert retry.ok and retry.node == "node-a"


def test_fit_gate_rejects_before_admission():
    """The §15.4.6 fit() gate rejects a load that fits no card, deterministically."""
    result = fit(min_free_bytes=4000, model_bytes=9000)
    assert result.fits is False
    assert result.reason == "unschedulable:fits-no-card"
    ok = fit(min_free_bytes=12000, model_bytes=8000, kv_cache_bytes=1000)
    assert ok.fits is True  # 9000 * HEADROOM <= 12000


def test_loaded_model_admitted_without_new_reservation():
    alloc = Allocator(twin_stale_s=30)
    alloc.update_health(_health("node-a", 2000.0, {"coder-7b": ModelEntry(loaded=True, vram_mb=6000.0)}))
    result = alloc.select("coder-7b", "t10", size_mb=6000.0)
    assert result.ok is True
    assert result.node == "node-a"
    assert alloc._reserved_mb == {}  # already loaded → no new VRAM claim

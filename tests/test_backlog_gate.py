"""Deferred roadmaps must never reach the mesh: the driver gate.

Regression: T5.3 / T6.3 were on the roadmap as ⏸ DEFERRED, but their backlog
entries stayed ``planned`` forever (roadmap-sync only adds, never reconciles),
so the driver claimed them and spawned W_proj fanout subtasks against
non-existent paths (the ``wait_input`` ghosts). This locks the gate at the
claim boundary where the host still has the ROADMAP document and the backlog
store — a deterministic check, not a planner prompt the model may ignore.
"""
from __future__ import annotations

from memnc import cli


def _roadmap(with_rows: str) -> str:
    return (
        "## E1\n"
        "| ID | Task | State | Evidence |\n"
        "|---|---|---|---|\n"
        + with_rows
    )


def test_open_row_is_not_gated():
    text = _roadmap("| T1.1 | Build thing | ☐ | |\n")
    assert cli._roadmap_claim_block("some title [T1.1] here", text) is None


def test_in_progress_row_is_gated():
    text = _roadmap("| T1.1 | Build thing | 🟡 | feeder owns the row |\n")
    reason = cli._roadmap_claim_block("some title [T1.1] here", text)
    assert reason == "roadmap WORKING"


def test_deferred_row_blocks_with_reason():
    text = _roadmap("| T6.3 | Cold start W_proj | ⏸ | P7.2 ·  |\n")
    reason = cli._roadmap_claim_block("some title [T6.3] here", text)
    assert reason is not None and "DEFERRED" in reason


def test_cancelled_row_blocks():
    text = _roadmap("| T5.3 | Deterministic gates | 🗑 | dropped |\n")
    reason = cli._roadmap_claim_block("some title [T5.3] here", text)
    assert reason is not None and "CANCELED" in reason


def test_completed_row_blocks():
    text = _roadmap("| T1.1 | Build thing | ✅ | done |\n")
    reason = cli._roadmap_claim_block("some title [T1.1] here", text)
    assert reason is not None and "COMPLETED" in reason


def test_no_roadmap_marker_is_not_gated():
    assert cli._roadmap_claim_block("free-form task with no marker", "irrelevant") is None


def test_unknown_task_id_is_not_gated():
    text = _roadmap("| T1.1 | Build thing | ☐ | |\n")
    assert cli._roadmap_claim_block("some title [T99.9] here", text) is None
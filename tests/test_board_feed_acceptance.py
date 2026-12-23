"""Board feeder: DONE only becomes COMPLETED with recorded acceptance evidence."""

from __future__ import annotations

import asyncio

from test_board_feed import FakeBoard, FakeMesh, feeder, rows, snap

from memnc.board_feed import has_acceptance_evidence
from memnc.schema import TaskState


def in_flight(feed, board_id, task_id):
    """Seed the feeder bookkeeping so reconcile sees the task as started."""
    state = feed.store.load()
    state["in_flight"][board_id] = {"task_id": task_id, "submitted": 0.0}
    feed.store.save(state)


def test_evidence_true_only_with_pass_and_no_fail():
    assert has_acceptance_evidence("pytest [PASS] all green") is True
    assert has_acceptance_evidence("[PASS] and [FAIL] in one text") is False
    assert has_acceptance_evidence("[FAIL] one failure") is False
    assert has_acceptance_evidence("no markers at all") is False
    assert has_acceptance_evidence("") is False
    assert has_acceptance_evidence(None) is False


def test_done_with_passing_acceptance_completes(tmp_path):
    board = FakeBoard(rows(("T1.1", "Alpha", "WORKING", "P0")))
    mesh = FakeMesh()
    mesh.snapshots["task-1"] = snap("task-1", TaskState.DONE, acceptance="[PASS] pytest -q")
    feed = feeder(tmp_path, board, mesh)
    in_flight(feed, "T1.1", "task-1")
    result = asyncio.run(feed.tick())
    assert result.completed == ["T1.1"]
    assert ("T1.1", "COMPLETED") in board.writes


def test_done_without_acceptance_requeues(tmp_path):
    board = FakeBoard(rows(("T1.1", "Alpha", "WORKING", "P0")))
    mesh = FakeMesh()
    mesh.snapshots["task-1"] = snap("task-1", TaskState.DONE)
    feed = feeder(tmp_path, board, mesh)
    in_flight(feed, "T1.1", "task-1")
    result = asyncio.run(feed.tick())
    assert result.requeued == ["T1.1"]
    assert result.completed == []
    assert ("T1.1", "SUBMITTED") in board.writes
    store = feed.store.load()
    assert store["attempts"].get("T1.1") == 1
    assert "T1.1" not in store["in_flight"]


def test_done_without_acceptance_defers_at_max_attempts(tmp_path):
    board = FakeBoard(rows(("T1.1", "Alpha", "WORKING", "P0")))
    mesh = FakeMesh()
    mesh.snapshots["task-1"] = snap(
        "task-1", TaskState.DONE, acceptance="[FAIL] criteria not met"
    )
    feed = feeder(tmp_path, board, mesh, max_attempts=2)
    in_flight(feed, "T1.1", "task-1")
    # First attempt: requeue (attempts becomes 1).
    asyncio.run(feed.tick())
    # Resume the same board row as in flight so reconcile gates it again.
    state = feed.store.load()
    state["in_flight"]["T1.1"] = {"task_id": "task-2", "submitted": 0.0}
    feed.store.save(state)
    board.rows[0]["state"] = "WORKING"
    mesh.snapshots["task-2"] = snap("task-2", TaskState.DONE)
    result = asyncio.run(feed.tick())
    assert result.deferred == ["T1.1"]
    assert result.requeued == []
    assert ("T1.1", "DEFERRED") in board.writes
    assert feed.store.load()["attempts"]["T1.1"] == 2


def test_done_with_fail_marker_requeues(tmp_path):
    board = FakeBoard(rows(("T1.1", "Alpha", "WORKING", "P0")))
    mesh = FakeMesh()
    mesh.snapshots["task-1"] = snap(
        "task-1", TaskState.DONE, acceptance="[PASS] one [FAIL] two"
    )
    feed = feeder(tmp_path, board, mesh)
    in_flight(feed, "T1.1", "task-1")
    result = asyncio.run(feed.tick())
    assert result.requeued == ["T1.1"]
    assert result.completed == []

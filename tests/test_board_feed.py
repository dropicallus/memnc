"""Board feeder: reconcile mesh results onto the board and fill free lanes."""

from __future__ import annotations

import asyncio
import logging

import pytest

from memnc.board_feed import (
    BoardFeeder,
    FeedStore,
    InProcessBoard,
    board_tasks,
    open_tasks,
    task_text,
)
from memnc.schema import TaskSnapshot, TaskState

FIXTURE = """# Roadmap

<!-- board:start -->
old block
<!-- board:end -->

## Part I — Plan

## E1 Core

| ID | Task | Status | Evidence |
|---|---|---|---|
| T1.1 | Alpha | ☐ | **P0** · first |
| T1.2 | `Beta` | ☐ | **P1** · second |
| T1.3 | Gamma | ✅ | done |
| T1.4 | Delta | ☐ | no priority |

## Part II — Log

Log text that must never change.
"""


class FakeBoard:
    """BoardSource over an in-memory row list; records every write."""

    def __init__(self, rows):
        self.rows = [dict(row) for row in rows]
        self.writes: list[tuple[str, str]] = []
        self.fail_writes = False

    def _row(self, task_id):
        for row in self.rows:
            if row["id"] == task_id:
                return row
        raise KeyError(task_id)

    async def list(self, state: str = "") -> list[dict]:
        return [dict(row) for row in self.rows if not state or row["state"] == state]

    async def get(self, task_id: str) -> dict:
        return dict(self._row(task_id))

    async def set_state(self, task_id: str, state: str) -> dict:
        if self.fail_writes:
            return {"error": "writes are disabled"}
        self._row(task_id)["state"] = state
        self.writes.append((task_id, state))
        return {"id": task_id, "state": state}


class FakeMesh:
    """submit + snapshot hooks; snapshot returns whatever was scripted."""

    def __init__(self):
        self.submitted: list = []
        self.snapshots: dict[str, TaskSnapshot] = {}
        self.fail_submit = False
        self.counter = 0

    async def submit(self, item) -> str:
        if self.fail_submit:
            raise RuntimeError("nats down")
        self.counter += 1
        task_id = f"task-{self.counter}"
        self.submitted.append(item)
        return task_id

    async def snapshot(self, task_id: str) -> TaskSnapshot | None:
        return self.snapshots.get(task_id)


def rows(*specs):
    return [{"id": i, "title": t, "state": s, "priority": p} for i, t, s, p in specs]


def feeder(tmp_path, board, mesh, capacity=1, max_attempts=3, projects=None):
    return BoardFeeder(
        board=board,
        submit=mesh.submit,
        snapshot=mesh.snapshot,
        store=FeedStore(tmp_path / "feed.json"),
        capacity=capacity,
        max_attempts=max_attempts,
        projects=projects,
    )


def snap(task_id, state, **fields):
    return TaskSnapshot(task_id=task_id, trace_id="tr", task="t", state=state, **fields)


def test_open_tasks_filters_and_orders_by_priority():
    board = rows(
        ("T2", "no prio", "SUBMITTED", ""),
        ("T1", "later", "SUBMITTED", "P2"),
        ("T3", "first", "SUBMITTED", "P0"),
        ("T4", "done", "COMPLETED", "P0"),
    )
    assert [task.id for task in open_tasks(board)] == ["T3", "T1", "T2"]


def test_board_tasks_ignores_error_rows():
    assert board_tasks([{"error": "nope"}, {"id": "T1", "title": "a", "state": "SUBMITTED"}]) == [
        board_tasks([{"id": "T1", "title": "a", "state": "SUBMITTED"}])[0]
    ]


def test_task_text_names_the_board_id_and_forbids_self_editing():
    text = task_text(
        board_tasks([{"id": "T1.1", "title": "Alpha", "state": "SUBMITTED", "priority": "P0"}])[0]
    )
    assert "[Board T1.1] Alpha" in text
    assert "Do not edit the board" in text
    assert "P0" in text


def test_tick_starts_one_task_and_marks_it_working(tmp_path):
    board = FakeBoard(rows(("T1", "a", "SUBMITTED", "P0")))
    mesh = FakeMesh()
    feed = feeder(tmp_path, board, mesh)

    result = asyncio.run(feed.tick())

    assert result.started == ["T1"]
    assert board.writes == [("T1", "WORKING")]
    assert mesh.submitted and "[Board T1]" in mesh.submitted[0].text


def test_capacity_blocks_second_task_until_the_first_finishes(tmp_path):
    board = FakeBoard(rows(("T1", "a", "SUBMITTED", "P0"), ("T2", "b", "SUBMITTED", "P1")))
    mesh = FakeMesh()
    feed = feeder(tmp_path, board, mesh, capacity=1)

    first = asyncio.run(feed.tick())
    assert first.started == ["T1"]

    mesh.snapshots["task-1"] = snap("task-1", TaskState.CODING)
    second = asyncio.run(feed.tick())
    assert second.started == []
    assert [entry["board"] for entry in second.running] == ["T1"]

    mesh.snapshots["task-1"] = snap("task-1", TaskState.DONE, acceptance="[PASS] tests green")
    third = asyncio.run(feed.tick())
    assert third.completed == ["T1"]
    assert third.started == ["T2"]
    assert ("T1", "COMPLETED") in board.writes


def test_state_survives_a_restart(tmp_path):
    board = FakeBoard(rows(("T1", "a", "SUBMITTED", "P0")))
    mesh = FakeMesh()
    asyncio.run(feeder(tmp_path, board, mesh).tick())

    again = feeder(tmp_path, board, mesh)
    mesh.snapshots["task-1"] = snap("task-1", TaskState.CODING)
    result = asyncio.run(again.tick())

    assert result.started == []  # still tracked, not submitted twice
    assert len(mesh.submitted) == 1


def test_failed_task_goes_back_to_the_board(tmp_path):
    board = FakeBoard(rows(("T1", "a", "SUBMITTED", "P0")))
    mesh = FakeMesh()
    feed = feeder(tmp_path, board, mesh, capacity=1)
    asyncio.run(feed.tick())

    mesh.snapshots["task-1"] = snap("task-1", TaskState.FAILED)
    result = asyncio.run(feed.tick())

    assert result.requeued == ["T1"]
    assert board.rows[0]["state"] == "SUBMITTED"


def test_task_is_deferred_after_max_attempts(tmp_path):
    board = FakeBoard(rows(("T1", "a", "SUBMITTED", "P0")))
    mesh = FakeMesh()
    feed = feeder(tmp_path, board, mesh, max_attempts=2)

    result = None
    for attempt in range(2):
        asyncio.run(feed.tick())
        mesh.snapshots[f"task-{attempt + 1}"] = snap(f"task-{attempt + 1}", TaskState.FAILED)
        result = asyncio.run(feed.tick())

    assert result is not None
    assert result.deferred == ["T1"]
    assert board.rows[0]["state"] == "DEFERRED"


def test_a_task_lost_from_the_ledger_is_requeued(tmp_path):
    board = FakeBoard(rows(("T1", "a", "SUBMITTED", "P0")))
    mesh = FakeMesh()
    feed = feeder(tmp_path, board, mesh)
    asyncio.run(feed.tick())

    result = asyncio.run(feed.tick())  # snapshot() -> None

    assert result.requeued == ["T1"]
    assert board.rows[0]["state"] == "SUBMITTED"


def test_a_row_moved_by_a_human_is_not_touched(tmp_path):
    board = FakeBoard(rows(("T1", "a", "SUBMITTED", "P0")))
    mesh = FakeMesh()
    feed = feeder(tmp_path, board, mesh)
    asyncio.run(feed.tick())
    board.rows[0]["state"] = "CANCELED"
    mesh.snapshots["task-1"] = snap("task-1", TaskState.DONE)

    result = asyncio.run(feed.tick())

    assert result.completed == []
    assert board.writes == [("T1", "WORKING")]


def test_submit_failure_keeps_the_row_open_and_adds_no_slot(tmp_path):
    board = FakeBoard(rows(("T1", "a", "SUBMITTED", "P0"), ("T2", "b", "SUBMITTED", "P1")))
    mesh = FakeMesh()
    mesh.fail_submit = True
    feed = feeder(tmp_path, board, mesh, capacity=1)

    result = asyncio.run(feed.tick())

    assert result.started == []
    assert len(result.errors) == 1
    assert board.writes == []
    assert FeedStore(tmp_path / "feed.json").load()["in_flight"] == {}


def test_board_write_refusal_is_reported_but_the_task_stays_tracked(tmp_path):
    board = FakeBoard(rows(("T1", "a", "SUBMITTED", "P0")))
    mesh = FakeMesh()
    board.fail_writes = True
    feed = feeder(tmp_path, board, mesh)

    result = asyncio.run(feed.tick())

    assert result.started == ["T1"]
    assert result.errors
    assert FLIGHT(tmp_path) == {"T1": "task-1"}


def FLIGHT(tmp_path):
    data = FeedStore(tmp_path / "feed.json").load()["in_flight"]
    return {key: value["task_id"] for key, value in data.items()}


@pytest.mark.parametrize("mode", ["pull", "push"])
def test_mode_is_validated_not_silently_ignored(tmp_path, mode):
    feed = feeder(tmp_path, FakeBoard([]), FakeMesh())
    feed.mode = mode
    assert asyncio.run(feed.tick()).started == []
    with pytest.raises(ValueError):
        BoardFeeder(
            board=FakeBoard([]),
            submit=FakeMesh().submit,
            snapshot=FakeMesh().snapshot,
            store=FeedStore(tmp_path / "x.json"),
            mode="teleport",
        )


def test_in_process_board_rewrites_only_the_row(tmp_path):
    roadmap = tmp_path / "roadmap.md"
    roadmap.write_text(FIXTURE, encoding="utf-8")
    board = InProcessBoard(roadmap)

    asyncio.run(board.set_state("T1.2", "WORKING"))

    text = roadmap.read_text(encoding="utf-8")
    assert "| T1.2 | `Beta` | 🟡 | **P1** · second |" in text
    assert "| T1.1 | Alpha | ☐ | **P0** · first |" in text
    assert text.split("## Part II")[1] == FIXTURE.split("## Part II")[1]
    assert "old block" not in text
    listed = asyncio.run(board.list(state="WORKING"))
    assert [row["id"] for row in listed] == ["T1.2"]
    assert asyncio.run(board.get("T1.1"))["priority"] == "P0"


def test_in_process_board_can_be_read_only(tmp_path):
    roadmap = tmp_path / "roadmap.md"
    roadmap.write_text(FIXTURE, encoding="utf-8")
    board = InProcessBoard(roadmap, write=False)

    assert "error" in asyncio.run(board.set_state("T1.1", "WORKING"))
    assert roadmap.read_text(encoding="utf-8") == FIXTURE


def test_in_process_board_carries_evidence_into_the_prompt(tmp_path):
    roadmap = tmp_path / "roadmap.md"
    roadmap.write_text(FIXTURE, encoding="utf-8")
    board = InProcessBoard(roadmap, write=False)

    task = board_tasks(asyncio.run(board.list(state="SUBMITTED")))[0]

    assert task.evidence == "**P0** · first"
    assert "Board evidence: **P0** · first" in task_text(task)


def test_theta_row_carries_its_projects_bucket_labels_and_kind(tmp_path):
    from memnc.projects import Project
    from memnc.schema import NodeInfo, TaskNeeds, satisfies

    registry = {
        "theta": Project(
            name="theta",
            roadmap=tmp_path / "ROADMAP.md",
            kind="research",
            labels=("theta",),
        )
    }
    board = FakeBoard(
        [
            {
                "id": "TH-07",
                "title": "LAPE path",
                "state": "SUBMITTED",
                "priority": "P1",
                "project": "theta",
                "kind": "research",
            }
        ]
    )
    mesh = FakeMesh()
    feed = feeder(tmp_path, board, mesh, projects=registry)

    assert asyncio.run(feed.tick()).started == ["TH-07"]
    item = mesh.submitted[0]
    assert item.project == "theta"
    assert item.kind == "research"
    assert item.bucket == "memnc-backlog-theta"
    assert item.labels == ("theta",)
    assert "project 'theta'" in item.text
    assert "docs/roadmap.md" not in item.text

    # The routing is only real if the claim gate honours it: a code worker
    # must not pick up research work, a theta runner must.
    needs = TaskNeeds(labels=list(item.labels))
    code_node = NodeInfo(node_id="node-a", roles=["coder"], labels=["code", "memnc"])
    theta_node = NodeInfo(node_id="node-a", roles=["coder"], labels=["theta"])
    assert satisfies(needs, code_node, "coder") is False
    assert satisfies(needs, theta_node, "coder") is True


def test_memnc_rows_stay_unconstrained(tmp_path):
    from memnc.projects import Project

    registry = {"memnc": Project(name="memnc", roadmap=tmp_path / "roadmap.md", repo_root=tmp_path)}
    board = FakeBoard(
        [{"id": "T1", "title": "a", "state": "SUBMITTED", "priority": "P0", "project": "memnc"}]
    )
    mesh = FakeMesh()
    feed = feeder(tmp_path, board, mesh, projects=registry)

    asyncio.run(feed.tick())

    from memnc.backlog import BACKLOG_BUCKET

    item = mesh.submitted[0]
    assert item.bucket == BACKLOG_BUCKET  # memnc keeps the shared bucket
    assert item.labels == ()  # every coder may claim it, as before
    assert item.kind == "code"


def test_backlog_store_takes_a_project_bucket():
    from memnc.backlog import BACKLOG_BUCKET, BacklogStore

    assert BacklogStore(None).bucket == BACKLOG_BUCKET
    assert BacklogStore(None, "memnc-backlog-theta").bucket == "memnc-backlog-theta"
    assert BacklogStore(None, "").bucket == BACKLOG_BUCKET


def ATTEMPTS(tmp_path):
    return FeedStore(tmp_path / "feed.json").load()["attempts"]


def _start_one(tmp_path):
    """Run one fill tick: T1 goes SUBMITTED -> WORKING as mesh task-1."""
    board = FakeBoard(rows(("T1", "a", "SUBMITTED", "P0")))
    mesh = FakeMesh()
    feed = feeder(tmp_path, board, mesh)
    result = asyncio.run(feed.tick())
    assert result.started == ["T1"]
    return board, mesh, feed


def test_done_with_acceptance_marks_completed(tmp_path):
    # Case 1: DONE whose acceptance records '[PASS]' -> row becomes COMPLETED.
    board, mesh, feed = _start_one(tmp_path)
    mesh.snapshots["task-1"] = snap("task-1", TaskState.DONE, acceptance="[PASS] pytest -q")

    result = asyncio.run(feed.tick())

    assert result.completed == ["T1"]
    assert result.requeued == []
    assert result.deferred == []
    assert board.rows[0]["state"] == "COMPLETED"
    assert ("T1", "COMPLETED") in board.writes
    assert ATTEMPTS(tmp_path).get("T1") is None


def test_done_without_acceptance_requeues(tmp_path, caplog):
    # Case 2: DONE with empty acceptance -> row back to SUBMITTED, attempt +1,
    # and the requeue reason is recorded as 'no-acceptance'.
    board, mesh, feed = _start_one(tmp_path)
    assert ATTEMPTS(tmp_path).get("T1", 0) == 0
    mesh.snapshots["task-1"] = snap("task-1", TaskState.DONE, acceptance="")

    with caplog.at_level(logging.INFO, logger="memnc.board_feed"):
        result = asyncio.run(feed.tick())

    assert result.requeued == ["T1"]
    assert result.completed == []
    assert board.rows[0]["state"] == "SUBMITTED"
    assert ("T1", "SUBMITTED") in board.writes
    assert ATTEMPTS(tmp_path)["T1"] == 1  # incremented by exactly one
    assert "T1" not in FLIGHT(tmp_path)
    # The feeder logs the reason 'no-acceptance' for this requeue.
    assert any("no-acceptance" in record.getMessage() for record in caplog.records)


def test_done_with_fail_acceptance_requeues(tmp_path, caplog):
    # Case 3: DONE whose acceptance contains '[FAIL]' -> requeued to SUBMITTED
    # with the attempt incremented; reason is 'no-acceptance'.
    board, mesh, feed = _start_one(tmp_path)
    mesh.snapshots["task-1"] = snap(
        "task-1", TaskState.DONE, acceptance="[FAIL] criteria not met"
    )

    with caplog.at_level(logging.INFO, logger="memnc.board_feed"):
        result = asyncio.run(feed.tick())

    assert result.requeued == ["T1"]
    assert result.completed == []
    assert board.rows[0]["state"] == "SUBMITTED"
    assert ("T1", "SUBMITTED") in board.writes
    assert ATTEMPTS(tmp_path)["T1"] == 1
    assert any("no-acceptance" in record.getMessage() for record in caplog.records)


def test_third_failure_defers(tmp_path):
    # Case 4: max_attempts stays at the default 3; after the third failure
    # (attempt reaching max_attempts) the row is DEFERRED, not reopened.
    board = FakeBoard(rows(("T1", "a", "SUBMITTED", "P0")))
    mesh = FakeMesh()
    feed = feeder(tmp_path, board, mesh)  # default max_attempts == 3
    assert feed.max_attempts == 3

    result = None
    for _ in range(1, 4):
        result = asyncio.run(feed.tick())  # starts/restarts T1, filling the lane
        task_id = f"task-{mesh.counter}"
        mesh.snapshots[task_id] = snap(task_id, TaskState.FAILED)
        result = asyncio.run(feed.tick())  # reconcile: the failure counts up

    assert result is not None
    assert result.deferred == ["T1"]
    assert board.rows[0]["state"] == "DEFERRED"
    assert ("T1", "DEFERRED") in board.writes
    assert ATTEMPTS(tmp_path)["T1"] == 3

    # Deferred rows are not open: a later tick starts nothing.
    again = asyncio.run(feed.tick())
    assert again.started == []
    assert len(mesh.submitted) == 3


def gated_rows(evidence, refs):
    """A target row plus the rows its ``after:`` token references."""
    out = [{"id": "T9.9", "title": "gated", "state": "SUBMITTED", "priority": "P0",
            "evidence": evidence}]
    for ref_id, state in refs:
        out.append({"id": ref_id, "title": ref_id, "state": state, "priority": "P0"})
    return out


def test_dependency_gate_blocks_until_every_reference_is_completed(tmp_path):
    # Case 1: evidence `after:T3.12,T6.9`, T3.12 not COMPLETED -> no submit.
    board = FakeBoard(
        gated_rows("**P0** · after:T3.12,T6.9", [("T3.12", "WORKING"), ("T6.9", "WORKING")])
    )
    mesh = FakeMesh()
    feed = feeder(tmp_path, board, mesh)

    result = asyncio.run(feed.tick())

    assert mesh.submitted == []  # no submit call
    assert board.writes == []  # no set_state(WORKING)
    assert result.blocked == ["blocked:T3.12"]  # first open reference in token order
    assert result.started == []

    # Case 2: once both references are COMPLETED the row dispatches.
    board.rows[1]["state"] = "COMPLETED"
    board.rows[2]["state"] = "COMPLETED"
    released = asyncio.run(feeder(tmp_path, board, mesh).tick())

    assert released.blocked == []
    assert released.started == ["T9.9"]
    assert mesh.submitted and "[Board T9.9]" in mesh.submitted[0].text
    assert board.writes == [("T9.9", "WORKING")]


def test_dependency_gate_blocks_the_summary(tmp_path):
    board = FakeBoard(gated_rows("**P0** · after:T3.12,T6.9", [("T3.12", "WORKING")]))
    mesh = FakeMesh()

    result = asyncio.run(feeder(tmp_path, board, mesh).tick())

    summary = result.summary()
    assert summary["blocked"] == ["blocked:T3.12"]
    assert "blocked" in summary


def test_dependency_gate_fails_closed_on_malformed_after_tokens(tmp_path):
    # Case 3: malformed tokens -> blocked:parse, no submit, no state write.
    for evidence in ["**P1** · after:T3.12,", "**P1** · after: T3.12"]:
        board = FakeBoard(gated_rows(evidence, []))
        mesh = FakeMesh()

        result = asyncio.run(feeder(tmp_path, board, mesh).tick())

        assert result.blocked == ["blocked:parse"], evidence
        assert result.started == []
        assert mesh.submitted == []
        assert board.writes == []


def test_dependency_gate_never_submits_a_deferred_row(tmp_path):
    # Case 4: a DEFERRED row stays out of dispatch regardless of evidence.
    board = FakeBoard(
        [
            {"id": "T9.9", "title": "gated", "state": "DEFERRED", "priority": "P0",
             "evidence": "**P0** · after:T3.12,T6.9"},
        ]
    )
    mesh = FakeMesh()

    result = asyncio.run(feeder(tmp_path, board, mesh).tick())

    assert result.started == []
    assert mesh.submitted == []
    assert board.writes == []

"""Fan-out ordering: two steps that write the same file must not share a wave.

Worktree isolation gives each subtask its own branch off the shared checkout,
so a later merge silently overwrites an earlier one: in one run s1's ``bus.py``
compare-and-swap edits vanished under s3's pruning step. The planner already
names the files per step, so the overlap is ordered instead of lost.

Pure function tests: no NATS, no orchestrator process.
"""

from __future__ import annotations

from memnc.orchestrator import order_overlapping_steps
from memnc.schema import PlanStep


def _step(step: int, files: list[str], deps: list[str] | None = None, **kw) -> PlanStep:
    return PlanStep(
        step=step,
        id=f"s{step}",
        description=f"step {step}",
        files=files,
        depends_on=list(deps or []),
        changes=True,
        acceptance=[{"kind": "command", "args": ["true"]}],
        **kw,
    )


def test_overlapping_writer_is_serialised() -> None:
    steps = [
        _step(1, ["src/memnc/bus.py"]),
        _step(2, ["src/memnc/bus.py"]),
    ]
    added = order_overlapping_steps(steps)
    assert added == [("s1", "s2")]
    assert steps[1].depends_on == ["s1"]


def test_disjoint_steps_stay_parallel() -> None:
    steps = [
        _step(1, ["src/memnc/bus.py"]),
        _step(2, ["src/memnc/worker.py"]),
    ]
    assert order_overlapping_steps(steps) == []
    assert steps[0].depends_on == [] and steps[1].depends_on == []


def test_shared_file_in_a_longer_list_still_orders() -> None:
    steps = [
        _step(1, ["src/memnc/bus.py"]),
        _step(2, ["src/memnc/orchestrator.py", "src/memnc/worker.py"]),
        _step(3, ["src/memnc/bus.py", "src/memnc/orchestrator.py"]),
    ]
    added = order_overlapping_steps(steps)
    # s3 writes both files: it has to wait for the first writer of each.
    assert added == [("s1", "s3"), ("s2", "s3")]
    assert steps[2].depends_on == ["s1", "s2"]


def test_existing_dependency_is_not_duplicated() -> None:
    steps = [
        _step(1, ["src/memnc/bus.py", "src/memnc/orchestrator.py"]),
        _step(2, ["src/memnc/bus.py"], deps=["s1"]),
        _step(3, ["src/memnc/orchestrator.py"], deps=["s1"]),
    ]
    assert order_overlapping_steps(steps) == []
    assert steps[1].depends_on == ["s1"]
    assert steps[2].depends_on == ["s1"]


def test_read_only_step_does_not_order() -> None:
    steps = [
        _step(1, ["src/memnc/bus.py"]),
        PlanStep(step=2, id="s2", description="step 2", files=["src/memnc/bus.py"], changes=False),
    ]
    assert order_overlapping_steps(steps) == []
    assert steps[1].depends_on == []


def test_ordering_is_idempotent() -> None:
    steps = [
        _step(1, ["src/memnc/bus.py"]),
        _step(2, ["src/memnc/bus.py"]),
        _step(3, ["src/memnc/bus.py"]),
    ]
    first = order_overlapping_steps(steps)
    second = order_overlapping_steps(steps)
    # a chain is enough: s3 waits for s2, which already waits for s1.
    assert first == [("s1", "s2"), ("s2", "s3")]
    assert second == []
    assert steps[2].depends_on == ["s2"]


def test_normalised_paths_match() -> None:
    steps = [
        _step(1, ["./src/memnc/bus.py"]),
        _step(2, ["src/memnc/bus.py"]),
    ]
    assert order_overlapping_steps(steps) == [("s1", "s2")]

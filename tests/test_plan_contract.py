"""Plan-time change contract: `changes` and `acceptance` must travel.

The planner declares per step whether it writes files at all and which
machine-checkable criteria the deliverable satisfies. Both were prompt-only
before: nothing carried them into the sub-task, so a read-only step still
opened a worktree and a merged tree was never checked against the plan.
"""

from __future__ import annotations

from typing import Any, cast

import pytest

from memnc.roles import build_user_prompt
from memnc.schema import PlannerOutput, PlanStep, Role, TaskSnapshot, TaskSubmission
from memnc.worktree import MergeGateFailed, acceptance_gate

CRIT = [{"kind": "file_exists", "args": ["a.py"]}]


def test_changes_derived_from_files():
    assert PlanStep(description="write it", files=["a.py"], acceptance=CRIT).changes is True
    assert PlanStep(description="look at it").changes is False


def test_explicit_changes_wins_over_files():
    step = PlanStep(description="review", files=["unused.py"], changes=False)
    assert step.changes is False


def test_planner_output_accepts_changes_and_acceptance():
    plan = PlannerOutput.model_validate(
        {
            "plan": [
                {
                    "step": 1,
                    "id": "s1",
                    "changes": False,
                    "description": "run the suite",
                    "acceptance": [
                        {"kind": "command", "args": [".venv/bin/python", "-m", "pytest", "-q"]}
                    ],
                }
            ]
        }
    )
    assert plan.plan[0].changes is False
    assert plan.plan[0].acceptance[0].kind == "command"


def test_submission_and_snapshot_carry_the_contract():
    sub = TaskSubmission(
        task="x", changes=False, acceptance=[{"kind": "file_exists", "args": ["report.md"]}]
    )
    assert sub.changes is False
    snap = TaskSnapshot(
        task_id="t1",
        trace_id="tr1",
        task="x",
        changes=False,
        acceptance_criteria=[{"kind": "file_exists", "args": ["report.md"]}],
    )
    assert snap.changes is False
    assert snap.acceptance_criteria[0].kind == "file_exists"


def test_legacy_submission_keeps_unknown():
    assert TaskSubmission(task="x").changes is None


def test_prompt_states_read_only_contract():
    prompt = build_user_prompt(
        Role.CODER,
        {"task": "inspect", "changes": False, "acceptance": [{"kind": "file_exists", "args": ["out.txt"]}]},
    )
    assert "read-only task" in prompt
    assert "ACCEPTANCE CRITERIA" in prompt
    assert "file_exists out.txt" in prompt


def test_prompt_states_write_contract():
    prompt = build_user_prompt(Role.CODER, {"task": "write", "changes": True})
    assert "must write files" in prompt


@pytest.mark.asyncio
async def test_acceptance_gate_red_when_deliverable_missing(tmp_path):
    gate = acceptance_gate("file_exists report.md")
    assert gate is not None
    with pytest.raises(MergeGateFailed):
        await cast(Any, gate)(tmp_path)


@pytest.mark.asyncio
async def test_acceptance_gate_green_when_deliverable_present(tmp_path):
    (tmp_path / "report.md").write_text("done\n")
    gate = acceptance_gate("file_exists report.md\nfile_contains report.md done")
    assert gate is not None
    assert await cast(Any, gate)(tmp_path) is True


def test_prose_only_acceptance_yields_no_gate():
    assert acceptance_gate("the report should look good") is None
    assert acceptance_gate("") is None

"""Deterministic plan gate: a file-changing step must prove its own delivery.

The planner prompt asks for machine-checkable acceptance criteria, but a prompt
is not enforcement. These tests pin the gate that rejects an unverifiable plan
at intake and hands the planner a message it can act on.
"""

from types import SimpleNamespace

import pytest

from memnc.acceptance import (
    UnverifiablePlan,
    acceptance_gate_message,
    unverifiable_steps,
)
from memnc.orchestrator import Orchestrator
from memnc.roles import Role
from memnc.schema import PlanStep, TaskSnapshot


def _step(**kw) -> PlanStep:
    base = {"step": 1, "description": "write the module", "files": ["src/x.py"]}
    base.update(kw)
    return PlanStep(**base)


def test_prose_only_acceptance_is_no_criterion():
    offenders = unverifiable_steps([_step(acceptance="works correctly, looks good")])
    assert len(offenders) == 1
    step, description, unparsed = offenders[0]
    assert step == 1
    assert description == "write the module"
    assert unparsed == ["works correctly, looks good"]


def test_parseable_criterion_passes():
    assert unverifiable_steps([_step(acceptance="file_exists src/x.py")]) == []


def test_one_parseable_line_is_enough_when_prose_is_also_present():
    step = _step(acceptance="works correctly\nfile_contains src/x.py def main")
    assert unverifiable_steps([step]) == []


def test_read_only_step_needs_no_criterion():
    step = PlanStep(
        step=2,
        description="review the diff",
        files=[],
        changes=False,
        acceptance="",
    )
    assert unverifiable_steps([step]) == []


def test_changing_step_without_files_still_needs_a_criterion():
    # changes=true with an empty files list is a planner mistake, but it still
    # claims to write, so it must prove something.
    step = PlanStep(step=3, description="touch things", files=[], changes=True)
    assert len(unverifiable_steps([step])) == 1


def test_unknown_check_kind_is_reported_as_ignored():
    offenders = unverifiable_steps([_step(acceptance="pytest tests/test_x.py -q")])
    assert offenders[0][2] == ["pytest tests/test_x.py -q"]


def test_message_names_every_offender_and_the_supported_kinds():
    offenders = unverifiable_steps(
        [
            _step(step=1, acceptance="works"),
            _step(step=2, description="second", files=["b.py"], acceptance=""),
        ]
    )
    message = acceptance_gate_message(offenders)
    assert message.startswith("plan rejected:")
    assert "step 1" in message and "step 2" in message
    assert "ignored (not a known check kind): works" in message
    assert "file_exists <path>" in message
    assert "file_contains <path> <regex>" in message


def _stub(require: bool) -> SimpleNamespace:
    return SimpleNamespace(
        settings=SimpleNamespace(
            require_plan_acceptance=require,
            apply_artifacts=False,
            max_artifact_bytes=1024,
            workspace_root=".",
        )
    )


def _output(**step_kw) -> dict:
    return {"plan": [dict(_step(**step_kw).model_dump())]}


def test_store_output_rejects_unverifiable_plan():
    snap = TaskSnapshot(task_id="t-gate-1", trace_id="tr-1", task="task")
    with pytest.raises(UnverifiablePlan) as exc:
        Orchestrator._store_output(
            _stub(True), snap, Role.PLANNER, _output(acceptance="works correctly")
        )
    assert "plan rejected" in str(exc.value)
    # A rejected plan must not linger half-stored: the coder would run on it.
    assert snap.plan is None


def test_store_output_accepts_verifiable_plan():
    snap = TaskSnapshot(task_id="t-gate-2", trace_id="tr-2", task="task")
    Orchestrator._store_output(
        _stub(True), snap, Role.PLANNER, _output(acceptance="file_exists src/x.py")
    )
    assert snap.plan is not None
    assert snap.plan.plan[0].acceptance == "file_exists src/x.py"


def test_gate_can_be_disabled_per_deployment():
    snap = TaskSnapshot(task_id="t-gate-3", trace_id="tr-3", task="task")
    Orchestrator._store_output(
        _stub(False), snap, Role.PLANNER, _output(acceptance="works correctly")
    )
    assert snap.plan is not None


def test_planner_prompt_carries_the_rejection_reason():
    """The gate is only useful if the planner is told what to fix."""
    from memnc.roles import build_user_prompt  # noqa: PLC0415

    message = acceptance_gate_message(unverifiable_steps([_step(acceptance="works correctly")]))
    prompt = build_user_prompt(Role.PLANNER, {"task": "t", "last_error": message})
    assert "YOUR PREVIOUS PLAN WAS REJECTED" in prompt
    assert "file_exists <path>" in prompt
    assert "step 1" in prompt

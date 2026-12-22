"""Schema gate: acceptance criteria are mandatory JSON, validated before any coder.

The planner prompt asks for structured criteria; pydantic makes it a hard
contract at plan-parse time (before work starts) and the intake gate rejects
malformed plans as a second line of defence.
"""

from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from memnc.acceptance import (
    AcceptanceCriterion,
    acceptance_gate_message,
    unverifiable_steps,
)
from memnc.orchestrator import Orchestrator
from memnc.roles import SYSTEM_PROMPTS, build_user_prompt
from memnc.schema import PlanStep, Role, TaskSnapshot

VALID = [{"kind": "file_exists", "args": ["src/x.py"]}]


def _step(**kw) -> PlanStep:
    base = {
        "step": 1,
        "description": "write the module",
        "files": ["src/x.py"],
        "acceptance": VALID,
    }
    base.update(kw)
    return PlanStep(**base)


def test_prose_string_acceptance_is_a_hard_error():
    with pytest.raises(ValidationError, match="valid list"):
        _step(acceptance="works correctly, looks good")


def test_missing_acceptance_on_changing_step_is_a_hard_error():
    with pytest.raises(ValidationError, match="acceptance is required"):
        _step(acceptance=[])
    with pytest.raises(ValidationError, match="acceptance is required"):
        PlanStep(step=3, description="touch things", files=[], changes=True)


def test_unknown_kind_is_a_hard_error():
    with pytest.raises(ValidationError, match="unknown acceptance kind"):
        _step(acceptance=[{"kind": "pytest", "args": ["x"]}])


def test_wrong_arity_and_extra_fields_are_hard_errors():
    with pytest.raises(ValidationError, match="expects 1 argument"):
        _step(acceptance=[{"kind": "file_exists", "args": ["a", "b"]}])
    with pytest.raises(ValidationError):
        AcceptanceCriterion.model_validate({"kind": "file_exists", "args": ["a"], "line": "x"})


def test_kind_is_normalized_and_rendered():
    crit = AcceptanceCriterion.model_validate({"kind": "File-Exists", "args": ["a b.py"]})
    assert crit.kind == "file_exists"
    assert crit.render() == "file_exists 'a b.py'"


def test_read_only_step_needs_no_criterion():
    step = PlanStep(step=2, description="review", files=[], changes=False)
    assert step.acceptance == []
    assert unverifiable_steps([step]) == []


def test_defensive_gate_still_flags_missing_or_legacy_prose():
    legacy_prose = SimpleNamespace(
        step=1, description="x", files=["a.py"], changes=True, acceptance="works"
    )
    missing = SimpleNamespace(step=2, description="y", files=["b.py"], changes=True, acceptance=[])
    offenders = unverifiable_steps([legacy_prose, missing])
    assert [o[0] for o in offenders] == [1, 2]
    message = acceptance_gate_message(offenders)
    assert message.startswith("plan rejected:")
    assert "step 1" in message and "step 2" in message
    assert "ignored (not a known check kind): works" in message
    assert "file_exists <path>" in message


def _stub() -> Orchestrator:
    return Orchestrator()


def test_task_snapshot_migrates_legacy_string_acceptance():
    snap = TaskSnapshot.model_validate(
        {
            "task_id": "t-old-1",
            "trace_id": "tr-old-1",
            "task": "legacy task",
            "state": "DONE",
            "plan": {
                "plan": [
                    {
                        "step": 1,
                        "description": "old step",
                        "files": ["a.py"],
                        "acceptance": "",
                    },
                    {
                        "step": 2,
                        "description": "old step with criteria",
                        "files": ["b.py"],
                        "acceptance": "file_exists b.py",
                    },
                ]
            },
        }
    )
    assert snap.plan is not None
    first, second = snap.plan.plan
    assert first.changes is True
    assert first.acceptance == []
    assert first.acceptance_legacy is True
    assert [c.kind for c in second.acceptance] == ["file_exists"]
    assert second.acceptance_legacy is True

    again = TaskSnapshot.model_validate_json(snap.model_dump_json())
    assert again.plan is not None
    assert again.plan.plan[0].acceptance_legacy is True
    assert again.plan.plan[0].changes is True


def test_task_snapshot_migrates_malformed_legacy_acceptance():
    snap = TaskSnapshot.model_validate(
        {
            "task_id": "t-old-2",
            "trace_id": "tr-old-2",
            "task": "legacy task bad quotes",
            "state": "DONE",
            "plan": {
                "plan": [
                    {
                        "step": 1,
                        "description": "old step",
                        "files": ["a.py"],
                        "acceptance": 'file_contains a.py "unterminated',
                    }
                ]
            },
        }
    )
    assert snap.plan is not None
    step = snap.plan.plan[0]
    assert step.acceptance == []
    assert step.acceptance_legacy is True


def test_store_output_rejects_string_acceptance_before_building():
    snap = TaskSnapshot(task_id="t-gate-1", trace_id="tr-1", task="task")
    output = {
        "plan": [
            {
                "step": 1,
                "description": "write it",
                "files": ["src/x.py"],
                "acceptance": "works correctly",
            }
        ]
    }
    with pytest.raises(ValidationError):
        Orchestrator._store_output(_stub(), snap, Role.PLANNER, output)
    assert snap.plan is None


def test_store_output_accepts_structured_plan():
    snap = TaskSnapshot(task_id="t-gate-2", trace_id="tr-2", task="task")
    Orchestrator._store_output(
        _stub(),
        snap,
        Role.PLANNER,
        {"plan": [{"step": 1, "description": "w", "files": ["src/x.py"], "acceptance": VALID}]},
    )
    assert snap.plan is not None
    assert snap.plan.plan[0].acceptance[0].kind == "file_exists"


def test_planner_prompt_carries_json_contract_and_rejection():
    assert '"kind": "file_exists"' in SYSTEM_PROMPTS[Role.PLANNER]
    assert "schema-validated" in SYSTEM_PROMPTS[Role.PLANNER]
    assert '"acceptance": [{"kind"' in SYSTEM_PROMPTS[Role.PLANNER]

    offenders = unverifiable_steps(
        [SimpleNamespace(step=1, description="x", files=["a"], changes=True, acceptance="works")]
    )
    message = acceptance_gate_message(offenders)
    rejected = build_user_prompt(Role.PLANNER, {"task": "t", "last_error": message})
    assert "YOUR PREVIOUS PLAN WAS REJECTED" in rejected
    assert "step 1" in rejected

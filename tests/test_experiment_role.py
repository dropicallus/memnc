"""Core contract of the experiment role: enum, spec/output, FSM, claim gate, harness.

The experiment role is not a coder with another label: it has its own state,
its own output and a claim gate that requires the role on the node. The
research harness scaffold runs a command without a worktree and stores runs
under ``runs/<run_id>/`` with ``result.json``.
"""

from __future__ import annotations

from pathlib import Path

from memnc.config import Settings
from memnc.fsm import ROLE_STATE, Event, transition
from memnc.harnesses import HarnessResult, get_harness, known_harnesses
from memnc.harnesses.research import ResearchHarness
from memnc.schema import (
    ExperimentOutput,
    ExperimentSpec,
    NodeInfo,
    Role,
    TaskNeeds,
    TaskSnapshot,
    TaskState,
    TaskSubmission,
    satisfies,
)

# -- Enum & Schema ----------------------------------------------------------


def test_role_and_state_exist():
    assert Role.EXPERIMENT == "experiment"
    assert TaskState.EXPERIMENT == "EXPERIMENT"
    assert ROLE_STATE[Role.EXPERIMENT] is TaskState.EXPERIMENT


def test_experiment_spec_and_output_roundtrip():
    spec = ExperimentSpec(
        command="python train.py",
        project="theta",
        seed=7,
        expected_outputs=["out/th02.json"],
    )
    assert spec.seed == 7
    assert spec.timeout_s == 0  # 0 = Harness-Default

    out = ExperimentOutput(
        ok=True,
        exit_code=0,
        command=spec.command,
        project="theta",
        run_id="abc123",
        seed=7,
        duration_s=1.5,
        gpu="amd",
        metrics={"acc": 0.9, "loss": 0.1},
        artifacts=["out/th02.json"],
        result_path="runs/abc123/result.json",
        stdout_path="runs/abc123/stdout.log",
        git_commit="deadbeef",
    )
    roundtrip = ExperimentOutput.model_validate_json(out.model_dump_json())
    assert roundtrip == out


def test_submission_and_snapshot_carry_experiment_spec():
    spec = ExperimentSpec(command="echo hi")
    submission = TaskSubmission(task="TH-02", experiment=spec)
    assert submission.experiment == spec
    assert TaskSubmission(task="plain").experiment is None
    snapshot = TaskSnapshot(task_id="t1", trace_id="tr1", task="TH-02", experiment=spec)
    assert snapshot.experiment == spec
    assert snapshot.experiment_result is None


def test_config_knows_experiment_role_without_model():
    settings = Settings()
    assert settings.model_for(Role.EXPERIMENT) == ""
    assert settings.timeout_for(Role.EXPERIMENT) > 0
    assert Role.EXPERIMENT in settings.models()


def test_role_output_map_covers_experiment():
    from memnc.schema import ROLE_OUTPUT

    assert ROLE_OUTPUT[Role.EXPERIMENT] is ExperimentOutput


# -- FSM --------------------------------------------------------------------


def test_start_with_experiment_flag_dispatches_experiment_role():
    result = transition(TaskState.RECEIVED, Event("start", experiment=True))
    assert result.state is TaskState.EXPERIMENT
    assert result.actions[0].type == "dispatch"
    assert result.actions[0].role is Role.EXPERIMENT


def test_start_without_flag_stays_planner():
    result = transition(TaskState.RECEIVED, Event("start"))
    assert result.state is TaskState.PLANNING
    assert result.actions[0].role is Role.PLANNER


def test_experiment_success_finishes():
    result = transition(TaskState.EXPERIMENT, Event("result", ok=True))
    assert result.state is TaskState.DONE
    assert result.actions[0].type == "finish"
    assert result.attempt_reset is True


def test_experiment_failure_retries_then_fails():
    retry = transition(
        TaskState.EXPERIMENT, Event("result", ok=False), attempt=0, max_attempts=2
    )
    assert retry.state is TaskState.EXPERIMENT
    assert retry.attempt_delta == 1
    assert retry.actions[0].type == "dispatch"
    assert retry.actions[0].role is Role.EXPERIMENT

    final = transition(
        TaskState.EXPERIMENT, Event("timeout", ok=False), attempt=1, max_attempts=2
    )
    assert final.state is TaskState.FAILED
    assert final.actions[0].type == "escalate"


def test_experiment_never_revises():
    # A failed experiment is retried or escalated, never handed back to
    # a coder.
    result = transition(TaskState.EXPERIMENT, Event("result", ok=True, approved=False))
    assert result.state is TaskState.DONE


def test_experiment_gate_always_parks_success():
    parked = transition(
        TaskState.EXPERIMENT, Event("result", ok=True), gate="always"
    )
    assert parked.state is TaskState.EXPERIMENT
    assert parked.actions[0].type == "park"


def test_experiment_gate_fail_parks_failure_and_human_decides():
    parked = transition(
        TaskState.EXPERIMENT, Event("result", ok=False), gate="fail"
    )
    assert parked.state is TaskState.EXPERIMENT
    assert parked.actions[0].type == "park"

    approved = transition(
        TaskState.EXPERIMENT, Event("human_decision", approved=True), gate="fail"
    )
    assert approved.state is TaskState.DONE
    assert approved.actions[0].type == "finish"

    rejected = transition(
        TaskState.EXPERIMENT, Event("human_decision", approved=False), gate="fail"
    )
    assert rejected.state is TaskState.FAILED
    assert rejected.actions[0].type == "escalate"
    assert rejected.revision_delta == 0


def test_experiment_can_ask_and_resume():
    asked = transition(
        TaskState.EXPERIMENT, Event("ask", role=Role.EXPERIMENT, reason="which config?")
    )
    assert asked.state is TaskState.WAIT_INPUT

    resumed = transition(
        TaskState.WAIT_INPUT, Event("answer", role=Role.EXPERIMENT)
    )
    assert resumed.state is TaskState.EXPERIMENT
    assert resumed.actions[0].role is Role.EXPERIMENT


# -- Claim-Gate -------------------------------------------------------------


def _node(**kw) -> NodeInfo:
    base = dict(node_id="n1", roles=["experiment"], labels=["gpu:amd", "theta"])
    base.update(kw)
    return NodeInfo(**base)


def test_experiment_task_claimed_by_experiment_node():
    needs = TaskNeeds(roles=["experiment"], labels=["gpu:amd", "theta"])
    assert satisfies(needs, _node(), "experiment") is True


def test_experiment_task_denied_without_experiment_role_on_node():
    needs = TaskNeeds(roles=["experiment"], labels=["gpu:amd", "theta"])
    assert satisfies(needs, _node(roles=["coder"]), "experiment") is False


def test_experiment_task_denied_for_other_claim_roles():
    needs = TaskNeeds(roles=["experiment"], labels=["gpu:amd"])
    node = _node(roles=["planner", "coder", "critic", "experiment"])
    assert satisfies(needs, node, "coder") is False
    assert satisfies(needs, node, "planner") is False
    assert satisfies(needs, node, "critic") is False


def test_experiment_worker_needs_matching_labels():
    needs = TaskNeeds(roles=["experiment"], labels=["gpu:amd", "theta"])
    assert satisfies(needs, _node(labels=["gpu:amd"]), "experiment") is False


def test_experiment_role_must_be_advertised_even_without_needs():
    # Fail-closed: an experiment worker without a role entry in the roster
    # must not claim, even when the task has no needs.
    assert satisfies(None, _node(roles=["coder"]), "experiment") is False
    assert satisfies(None, _node(), "experiment") is True


# -- Research-Harness-Geruest ----------------------------------------------


def test_research_harness_is_registered():
    assert "research" in known_harnesses()
    harness = get_harness("research")
    assert isinstance(harness, ResearchHarness)
    caps = harness.capabilities()
    assert caps.external_process is True
    assert caps.native_tools is False


async def test_research_harness_runs_command_and_writes_result(tmp_path: Path):
    spec = ExperimentSpec(
        command=(
            "mkdir -p out && echo base > out/artifact.txt && "
            "printf '%s' \"$MEMNC_SEED\" > seed.txt && "
            "printf '{\"loss\": 0.5, \"acc\": 1}' > metrics.json && "
            "echo stdout-line"
        ),
        project="theta",
        seed=7,
        expected_outputs=["out/artifact.txt", "seed.txt"],
    )
    result = await get_harness("research").run(
        spec.model_dump_json(), tmp_path, timeout_s=20
    )
    assert isinstance(result, HarnessResult)
    assert result.ok is True
    assert result.exit_code == 0
    assert "stdout-line" in (result.files or {}) or result.transcript_path

    runs = list((tmp_path / "runs").iterdir())
    assert len(runs) == 1
    run_dir = runs[0]
    assert (run_dir / "stdout.log").read_text().strip() == "stdout-line"
    assert (run_dir / "seed.txt").read_text() == "7"
    assert (run_dir / "metrics.json").exists()

    output = ExperimentOutput.model_validate_json(
        (run_dir / "result.json").read_text()
    )
    assert output.ok is True
    assert output.project == "theta"
    assert output.seed == 7
    assert output.exit_code == 0
    assert output.run_id == run_dir.name
    assert output.metrics == {"loss": 0.5, "acc": 1.0}
    assert sorted(output.artifacts) == ["out/artifact.txt", "seed.txt"]
    assert output.result_path == f"runs/{run_dir.name}/result.json"
    assert output.stdout_path == f"runs/{run_dir.name}/stdout.log"
    assert output.duration_s >= 0


async def test_research_harness_plain_command_prompt(tmp_path: Path):
    result = await get_harness("research").run("echo plain", tmp_path, timeout_s=10)
    assert result.ok is True
    out = ExperimentOutput.model_validate_json(
        (next((tmp_path / "runs").iterdir()) / "result.json").read_text()
    )
    assert out.command == "echo plain"
    assert out.ok is True


async def test_research_harness_failure_records_error(tmp_path: Path):
    spec = ExperimentSpec(command="echo boom; exit 3", expected_outputs=["never.txt"])
    result = await get_harness("research").run(
        spec.model_dump_json(), tmp_path, timeout_s=10
    )
    assert result.ok is False
    assert result.exit_code == 3
    run_dir = next((tmp_path / "runs").iterdir())
    out = ExperimentOutput.model_validate_json((run_dir / "result.json").read_text())
    assert out.ok is False
    assert out.exit_code == 3
    assert out.error and "missing expected outputs" in out.error
    assert "boom" in (run_dir / "stdout.log").read_text()


async def test_research_harness_timeout_kills_and_records_error(tmp_path: Path):
    spec = ExperimentSpec(command="sleep 5", timeout_s=1)
    result = await get_harness("research").run(
        spec.model_dump_json(), tmp_path, timeout_s=10
    )
    assert result.ok is False
    run_dir = next((tmp_path / "runs").iterdir())
    out = ExperimentOutput.model_validate_json((run_dir / "result.json").read_text())
    assert out.ok is False
    assert out.error == "timeout"


async def test_research_harness_rejects_empty_command(tmp_path: Path):
    spec = ExperimentSpec(command="")
    result = await get_harness("research").run(
        spec.model_dump_json(), tmp_path, timeout_s=10
    )
    assert result.ok is False
    assert result.error == "empty command"
    run_dir = next((tmp_path / "runs").iterdir())
    out = ExperimentOutput.model_validate_json((run_dir / "result.json").read_text())
    assert out.ok is False
    assert out.error == "empty command"

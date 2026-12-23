from __future__ import annotations

from pathlib import Path

import pytest

from memnc import workflow

ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = ROOT / "workflows"


def test_coding_workflow_parses_with_a_review_gate():
    flow = workflow.load(WORKFLOWS / "coding.yml")

    assert flow.name == "coding-run"
    assert [job.id for job in flow.order()] == ["lint", "tests", "secrets", "review", "log"]
    assert [job.id for job in flow.gates()] == ["review"]
    assert flow.labels() == {"self-hosted"}


def test_research_workflow_routes_to_the_gpu_label_and_gates_on_review():
    flow = workflow.load(WORKFLOWS / "research.yml")

    assert flow.jobs["experiment"].runs_on == ("gpu:amd",)
    assert flow.jobs["experiment"].timeout_minutes == 30
    assert [job.id for job in flow.gates()] == ["review"]
    assert flow.jobs["record"].needs == ("review",)
    assert flow.jobs["prepare"].steps[1].uses == "./.memnc/actions/fetch-weights"
    assert flow.jobs["prepare"].steps[1].with_["repo"] == "weightspacelabs/theta-200M"


def test_local_actions_resolve_to_parseable_files():
    for name in ("coding.yml", "research.yml"):
        flow = workflow.load(WORKFLOWS / name)
        actions = workflow.load_actions(flow, ROOT)
        assert actions, f"{name} has no local actions to resolve"
        for uses, action in actions.items():
            assert action.jobs, f"{uses} has no jobs"


def test_plan_renders_jobs_in_dependency_order():
    flow = workflow.load(WORKFLOWS / "coding.yml")

    text = flow.render_plan()

    assert text.index("Lint") < text.index("Tests") < text.index("Review the diff")
    assert "[gate: parks for a human]" in text


def test_unknown_needs_job_is_rejected():
    with pytest.raises(workflow.WorkflowError, match="needs unknown job"):
        workflow.parse(
            """
name: w
jobs:
  a:
    runs-on: self-hosted
    steps: [{run: "true"}]
  b:
    needs: [ghost]
    runs-on: self-hosted
    steps: [{run: "true"}]
"""
        )


def test_needs_cycle_is_rejected():
    with pytest.raises(workflow.WorkflowError, match="cycle"):
        workflow.parse(
            """
name: w
jobs:
  a:
    needs: [b]
    runs-on: self-hosted
    steps: [{run: "true"}]
  b:
    needs: [a]
    runs-on: self-hosted
    steps: [{run: "true"}]
"""
        )


def test_step_needs_exactly_one_of_run_or_uses():
    with pytest.raises(workflow.WorkflowError, match="exactly one of"):
        workflow.parse(
            """
name: w
jobs:
  a:
    runs-on: self-hosted
    steps:
      - run: "true"
        uses: ./.memnc/actions/board-check
"""
        )


def test_marketplace_action_is_rejected():
    with pytest.raises(workflow.WorkflowError, match="only local actions"):
        workflow.parse(
            """
name: w
jobs:
  a:
    runs-on: self-hosted
    steps:
      - uses: actions/checkout@v4
"""
        )


def test_missing_runs_on_is_rejected():
    with pytest.raises(workflow.WorkflowError, match="missing 'runs-on'"):
        workflow.parse(
            """
name: w
jobs:
  a:
    steps: [{run: "true"}]
"""
        )


def test_unknown_job_key_is_named_in_the_error():
    with pytest.raises(workflow.WorkflowError, match="unknown keys permissions"):
        workflow.parse(
            """
name: w
jobs:
  a:
    runs-on: self-hosted
    permissions: write-all
    steps: [{run: "true"}]
"""
        )


def test_missing_local_action_is_reported_with_its_path(tmp_path):
    flow = workflow.parse(
        """
name: w
jobs:
  a:
    runs-on: self-hosted
    steps:
      - uses: ./.memnc/actions/nope
"""
    )

    with pytest.raises(workflow.WorkflowError, match="local action .* not found"):
        workflow.load_actions(flow, tmp_path)


def test_bare_on_key_survives_yaml_boolean_coercion():
    flow = workflow.parse(
        """
name: w
on: [board]
jobs:
  a:
    runs-on: self-hosted
    steps: [{run: "true"}]
"""
    )

    assert flow.on == ("board",)

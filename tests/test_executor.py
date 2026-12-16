"""Workflow executor: one job becomes one task, labels travel, needs order holds."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from memnc import executor, workflow
from memnc.schema import TaskSubmission
from memnc.workflow import WorkflowError

SOURCE = """
name: demo
on: [task]
jobs:
  build:
    runs-on: [self-hosted, gpu:amd]
    outputs:
      version: ${{ steps.version.outputs.value }}
    steps:
      - name: build it
        run: make build
  gate:
    needs: [build]
    runs-on: self-hosted
    environment: staging
    steps:
      - run: make deploy
  publish:
    needs: [build, gate]
    runs-on: [self-hosted, gpu:amd]
    steps:
      - name: publish ${{ needs.build.outputs.version }}
        run: scripts/publish.sh ${{ needs.build.outputs.version }}
"""


def _flow() -> workflow.Workflow:
    return workflow.parse(SOURCE, Path("demo.yml"))


def test_labels_travel_into_the_claim_predicate() -> None:
    flow = _flow()
    sub = executor.job_task(flow, flow.jobs["build"], run_id="r1")
    assert sub.needs is not None
    assert sub.needs.labels == ["self-hosted", "gpu:amd"]
    assert sub.claimable is True
    assert "runs-on" in sub.context


def test_environment_job_is_a_gate() -> None:
    flow = _flow()
    sub = executor.job_task(flow, flow.jobs["gate"], run_id="r1")
    assert sub.gate == "always"
    assert "Human gate: environment staging" in sub.context
    assert executor.job_task(flow, flow.jobs["build"]).gate == "never"


def test_needs_outputs_are_resolved() -> None:
    flow = _flow()
    outputs = {"build": {"version": "1.2.3"}}
    sub = executor.job_task(flow, flow.jobs["publish"], outputs, run_id="r1")
    assert "publish 1.2.3" in sub.context
    assert "scripts/publish.sh 1.2.3" in sub.context


def test_missing_output_names_the_job_and_the_known_outputs() -> None:
    flow = _flow()
    with pytest.raises(WorkflowError) as excinfo:
        executor.job_task(flow, flow.jobs["publish"], {"build": {}}, run_id="r1")
    assert "version" in str(excinfo.value)
    assert "known: none" in str(excinfo.value)
    with pytest.raises(WorkflowError) as early:
        executor.job_task(flow, flow.jobs["publish"], {}, run_id="r1")
    assert "has not run yet" in str(early.value)


def test_dispatch_follows_needs_order_and_writes_the_record(tmp_path: Path) -> None:
    flow = _flow()
    seen: list[tuple[str, TaskSubmission]] = []

    async def submit(job: workflow.Job, sub: TaskSubmission) -> executor.JobResult:
        seen.append((job.id, sub))
        if job.id == "build":
            return executor.JobResult(
                task_id="task-build", state="DONE",
                outputs={"version": "1.2.3"}, artifacts=["dist/app.tar.gz"],
            )
        return executor.JobResult(task_id=f"task-{job.id}", state="DONE")

    record = asyncio.run(executor.dispatch(flow, submit, record_dir=tmp_path, run_id="r1"))
    assert [job_id for job_id, _ in seen] == ["build", "gate", "publish"]
    publish_context = dict(seen)["publish"].context
    assert "scripts/publish.sh 1.2.3" in publish_context
    assert [job.task_id for job in record.jobs] == ["task-build", "task-gate", "task-publish"]
    assert [job.state for job in record.jobs] == ["DONE"] * 3
    assert record.jobs[0].artifacts == ["dist/app.tar.gz"]
    saved = json.loads((tmp_path / "r1.json").read_text())
    assert [job["job_id"] for job in saved["jobs"]] == ["build", "gate", "publish"]
    assert saved["jobs"][1]["gate"] is True
    assert saved["jobs"][2]["outputs"] == {}


def test_an_unresolvable_needs_output_fails_that_job_only(tmp_path: Path) -> None:
    flow = _flow()
    calls: list[str] = []

    async def submit(job: workflow.Job, sub: TaskSubmission) -> str:
        calls.append(job.id)
        return f"task-{job.id}"

    # `build` reports no outputs, so `publish` cannot resolve its expression.
    record = asyncio.run(executor.dispatch(flow, submit, record_dir=tmp_path, run_id="r2"))
    assert calls == ["build", "gate"]
    assert [job.state for job in record.jobs] == ["SUBMITTED", "SUBMITTED", "FAILED"]
    assert "has not run yet" in record.jobs[-1].error
    assert json.loads((tmp_path / "r2.json").read_text())["jobs"][2]["state"] == "FAILED"


def test_a_dispatch_error_stops_the_run_but_keeps_the_record(tmp_path: Path) -> None:
    flow = _flow()

    async def boom(job: workflow.Job, sub: TaskSubmission) -> str:
        raise RuntimeError("mesh offline")

    record = asyncio.run(executor.dispatch(flow, boom, record_dir=tmp_path, run_id="r3"))
    assert record.jobs[0].state == "FAILED"
    assert record.jobs[0].error == "mesh offline"
    assert len(record.jobs) == 1
    assert json.loads((tmp_path / "r3.json").read_text())["jobs"][0]["error"] == "mesh offline"

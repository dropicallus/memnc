"""Execute a workflow file: one job becomes one mesh task.

``workflow.py`` validates the shape a planner writes; this module turns the shape
into work. One job is one :class:`~memnc.schema.TaskSubmission`: its ``runs-on``
labels travel in ``needs.labels`` so the claim predicate (``schema.satisfies``)
decides on the node, not in a routing table here. Jobs run in ``needs`` order,
and an ``${{ needs.<job>.outputs.<name> }}`` expression is resolved from what the
earlier job reported before the next submission is built -- an unknown job or
output is an error the planner can repair, never an empty string.

A job with ``environment:`` is a human gate: it is submitted with
``gate="always"`` so the mesh parks it for approval instead of running through.

The run record is the audit trail: one JSON file per run with every job, its
task id, its state and the step results it reported. Written after each job so a
crash leaves the earlier jobs visible.
"""

from __future__ import annotations

import json
import re
import time
from collections.abc import Awaitable, Callable
from dataclasses import asdict, dataclass, field
from pathlib import Path

from memnc.schema import TaskNeeds, TaskSubmission
from memnc.workflow import Job, Workflow, WorkflowError

NEEDS_OUTPUT = re.compile(
    r"\$\{\{\s*needs\.([A-Za-z_][A-Za-z0-9_-]*)\.outputs\.([A-Za-z_][A-Za-z0-9_-]*)\s*\}\}"
)

@dataclass
class JobResult:
    """What the mesh reported for one job: id, state, outputs, artifacts."""

    task_id: str
    state: str = "SUBMITTED"
    outputs: dict[str, str] = field(default_factory=dict)
    artifacts: list[str] = field(default_factory=list)
    error: str = ""


Submit = Callable[[Job, TaskSubmission], Awaitable["str | JobResult"]]


@dataclass
class JobRun:
    """One job inside a run: what was submitted and what came back."""

    job_id: str
    label: str
    runs_on: tuple[str, ...]
    gate: bool
    task_id: str = ""
    state: str = "PENDING"
    steps: list[dict[str, str]] = field(default_factory=list)
    outputs: dict[str, str] = field(default_factory=dict)
    artifacts: list[str] = field(default_factory=list)
    error: str = ""


@dataclass
class RunRecord:
    workflow: str
    run_id: str
    path: str = ""
    started: str = ""
    jobs: list[JobRun] = field(default_factory=list)

    def outputs(self) -> dict[str, dict[str, str]]:
        return {job.job_id: job.outputs for job in self.jobs if job.outputs}

    def write(self, directory: Path) -> Path:
        directory.mkdir(parents=True, exist_ok=True)
        target = directory / f"{self.run_id}.json"
        target.write_text(json.dumps(asdict(self), indent=2, ensure_ascii=False), encoding="utf-8")
        return target


def _stamp() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def render_steps(job: Job) -> str:
    lines = []
    for index, step in enumerate(job.steps, 1):
        head = step.name or step.describe()
        lines.append(f"{index}. {head}")
        if step.name and step.run:
            lines.append(f"   run: {step.run}")
        elif step.name and step.uses:
            lines.append(f"   uses: {step.uses}")
        if step.working_directory:
            lines.append(f"   working-directory: {step.working_directory}")
        if step.condition:
            lines.append(f"   if: {step.condition}")
    return "\n".join(lines)


def resolve(text: str, outputs: dict[str, dict[str, str]], where: str) -> str:
    """Replace ``${{ needs.<job>.outputs.<name> }}``; unknown references raise."""

    def repl(match: re.Match[str]) -> str:
        job_id, name = match.group(1), match.group(2)
        if job_id not in outputs:
            raise WorkflowError(f"{where}: needs job {job_id!r} has not run yet")
        if name not in outputs[job_id]:
            known = ", ".join(sorted(outputs[job_id])) or "none"
            raise WorkflowError(f"{where}: job {job_id!r} has no output {name!r} (known: {known})")
        return outputs[job_id][name]

    return NEEDS_OUTPUT.sub(repl, text)


def job_task(
    workflow: Workflow,
    job: Job,
    outputs: dict[str, dict[str, str]] | None = None,
    run_id: str = "",
) -> TaskSubmission:
    """Build the submission for one job; labels and gate travel with it."""
    outputs = outputs or {}
    where = f"{workflow.name}/{job.id}"
    title = f"{workflow.name}: {job.label}"
    needs = f" (after {', '.join(job.needs)})" if job.needs else ""
    header = [
        f"Workflow job {where}{needs}, runs-on: {', '.join(job.runs_on)}.",
        f"Run id: {run_id or 'n/a'}. Workflow file: {workflow.path or 'n/a'}.",
    ]
    if job.is_gate:
        header.append(f"Human gate: environment {job.environment} -- approval required before it runs.")
    if job.env:
        header.append("Environment: " + ", ".join(f"{k}={v}" for k, v in sorted(job.env.items())))
    body = "\n".join(
        [
            *header,
            "",
            "Steps:",
            resolve(render_steps(job), outputs, where),
        ]
    )
    if job.outputs:
        declared = ", ".join(f"{name}: {value}" for name, value in sorted(job.outputs.items()))
        body += f"\n\nOutputs to report as `NAME=value` lines: {declared}"
    return TaskSubmission(
        task=title,
        context=body,
        claimable=True,
        needs=TaskNeeds(labels=list(job.runs_on)),
        gate="always" if job.is_gate else "never",
        changes=None,
    )


async def dispatch(
    workflow: Workflow,
    submit: Submit,
    record_dir: Path | None = None,
    run_id: str = "",
) -> RunRecord:
    """Submit every job in ``needs`` order; the record grows job by job."""
    run_id = run_id or time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    record = RunRecord(
        workflow=workflow.name,
        run_id=run_id,
        path=str(workflow.path) if workflow.path else "",
        started=_stamp(),
    )
    for job in workflow.order():
        entry = JobRun(
            job_id=job.id,
            label=job.label,
            runs_on=job.runs_on,
            gate=job.is_gate,
            steps=[{"name": step.name or step.describe(), "kind": step.kind} for step in job.steps],
        )
        record.jobs.append(entry)
        try:
            submission = job_task(workflow, job, record.outputs(), run_id)
            result = await submit(job, submission)
            if isinstance(result, str):
                result = JobResult(task_id=result)
            entry.task_id = result.task_id
            entry.state = result.state
            entry.outputs = dict(result.outputs)
            entry.artifacts = list(result.artifacts)
            entry.error = result.error
        except (WorkflowError, RuntimeError) as exc:
            entry.state = "FAILED"
            entry.error = str(exc)
        finally:
            if record_dir is not None:
                record.write(record_dir)
        if entry.state == "FAILED":
            break
    return record

"""Workflow files as code: a GitHub-Actions-shaped subset, validated before it runs.

The shape is deliberately the one everyone already knows: a YAML file with ``on:``,
``jobs:``, ``runs-on:``, ``needs:`` and ``steps:`` (``run:`` or ``uses:``). memnc adds
what a mesh needs and nothing more: ``runs-on`` becomes a claim predicate, not a
routing table -- the job carries its labels, a node advertises its own, and the claim
succeeds only where they match (``schema.satisfies``). ``environment:`` marks a job as
a human gate (the mesh parks it in ``WAIT_INPUT``), and ``uses: ./.memnc/actions/<name>``
reuses a local composite action instead of a marketplace.

A planner writes these files; ``parse``/``validate`` are the contract it has to satisfy.
Every rejection names the job or step, because the author is a model that gets one
repair attempt with the message as feedback.

Deliberately absent: expressions beyond ``${{ needs.<job>.outputs.<name> }}``,
marketplace actions, service containers, matrices. Add them when a workflow needs them,
not before.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path

import yaml

JOB_ID = re.compile(r"^[A-Za-z_][A-Za-z0-9_-]*$")
LABEL = re.compile(r"^[a-z0-9][a-z0-9._:-]*$")
USES_LOCAL = re.compile(r"^\./")
EXPRESSION = re.compile(r"\$\{\{\s*([^}]+?)\s*\}\}")

#: Keys a job may carry. An unknown key is an error, not a silent no-op: a planner
#: that invents ``permissions:`` should hear about it while it can still fix the file.
JOB_KEYS = {
    "name", "needs", "runs-on", "steps", "environment", "if", "env", "timeout-minutes",
    "outputs", "artifacts", "shell",
}
STEP_KEYS = {"id", "name", "run", "uses", "with", "env", "if", "working-directory", "shell"}


class WorkflowError(ValueError):
    """The workflow is malformed or cannot be routed."""


@dataclass(frozen=True)
class Step:
    name: str = ""
    run: str = ""
    uses: str = ""
    with_: dict[str, str] = field(default_factory=dict)
    env: dict[str, str] = field(default_factory=dict)
    condition: str = ""
    working_directory: str = ""
    id: str = ""

    @property
    def kind(self) -> str:
        return "uses" if self.uses else "run"

    def describe(self) -> str:
        return self.run or self.uses


@dataclass(frozen=True)
class Job:
    id: str
    name: str = ""
    needs: tuple[str, ...] = ()
    runs_on: tuple[str, ...] = ()
    steps: tuple[Step, ...] = ()
    environment: str = ""
    condition: str = ""
    timeout_minutes: int = 0
    env: dict[str, str] = field(default_factory=dict)
    outputs: dict[str, str] = field(default_factory=dict)

    @property
    def is_gate(self) -> bool:
        return bool(self.environment)

    @property
    def label(self) -> str:
        return self.name or self.id


@dataclass
class Workflow:
    name: str
    path: Path | None = None
    on: tuple[str, ...] = ()
    env: dict[str, str] = field(default_factory=dict)
    jobs: dict[str, Job] = field(default_factory=dict)

    # -- structure -------------------------------------------------------
    def validate(self) -> None:
        if not self.name.strip():
            raise WorkflowError(f"{self.path or 'workflow'}: missing 'name'")
        if not self.jobs:
            raise WorkflowError(f"{self.name}: no jobs")
        for job in self.jobs.values():
            if job.needs and not job.runs_on:
                raise WorkflowError(f"{self.name}/{job.id}: 'needs' requires 'runs-on'")
            if not job.runs_on:
                raise WorkflowError(f"{self.name}/{job.id}: missing 'runs-on'")
            for label in job.runs_on:
                if not LABEL.match(label):
                    raise WorkflowError(
                        f"{self.name}/{job.id}: bad runner label {label!r} "
                        "(lowercase, dots, dashes, colons)"
                    )
            if not job.steps:
                raise WorkflowError(f"{self.name}/{job.id}: no steps")
            for index, step in enumerate(job.steps, 1):
                where = f"{self.name}/{job.id} step {index}"
                if bool(step.run) == bool(step.uses):
                    raise WorkflowError(f"{where}: needs exactly one of 'run' or 'uses'")
                if step.uses and not USES_LOCAL.match(step.uses):
                    raise WorkflowError(
                        f"{where}: only local actions (./.memnc/actions/<name>) are allowed, "
                        f"got {step.uses!r}"
                    )
        for job in self.jobs.values():
            for need in job.needs:
                if need not in self.jobs:
                    raise WorkflowError(f"{self.name}/{job.id}: needs unknown job {need!r}")
        self.order()  # raises on a cycle

    def order(self) -> list[Job]:
        """Topological order over ``needs``; document order breaks ties."""
        ordered: list[Job] = []
        state: dict[str, str] = {}

        def visit(job_id: str, trail: list[str]) -> None:
            mark = state.get(job_id)
            if mark == "done":
                return
            if mark == "open":
                raise WorkflowError(
                    f"{self.name}: cycle in 'needs': {' -> '.join([*trail, job_id])}"
                )
            state[job_id] = "open"
            for need in self.jobs[job_id].needs:
                visit(need, [*trail, job_id])
            state[job_id] = "done"
            ordered.append(self.jobs[job_id])

        for job_id in self.jobs:
            visit(job_id, [])
        return ordered

    def gates(self) -> list[Job]:
        return [job for job in self.order() if job.is_gate]

    def labels(self) -> set[str]:
        return {label for job in self.jobs.values() for label in job.runs_on}

    # -- rendering -------------------------------------------------------
    def render_plan(self) -> str:
        lines = [f"{self.name}: {len(self.jobs)} jobs on {', '.join(sorted(self.labels()))}"]
        for job in self.order():
            need = f" after {', '.join(job.needs)}" if job.needs else ""
            gate = " [gate: parks for a human]" if job.is_gate else ""
            lines.append(f"- {job.label} (runs-on: {', '.join(job.runs_on)}{need}){gate}")
            for step in job.steps:
                label = step.name or step.describe()
                detail = step.run if step.name and step.run else ""
                lines.append(f"    {label}" + (f": {detail}" if detail else ""))
        return "\n".join(lines)


def _strings(value: object, where: str) -> tuple[str, ...]:
    if value is None or value == () or value == []:
        return ()
    if isinstance(value, str):
        return (value,)
    if isinstance(value, list) and all(isinstance(item, str) for item in value):
        return tuple(value)
    raise WorkflowError(f"{where}: expected a string or a list of strings")


def _mapping(value: object, where: str) -> dict[str, str]:
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise WorkflowError(f"{where}: expected a mapping")
    return {str(key): str(item) for key, item in value.items()}


def _step(index: int, raw: object, where: str) -> Step:
    if not isinstance(raw, dict):
        raise WorkflowError(f"{where} step {index}: expected a mapping")
    unknown = set(raw) - STEP_KEYS
    if unknown:
        raise WorkflowError(f"{where} step {index}: unknown keys {', '.join(sorted(unknown))}")
    return Step(
        name=str(raw.get("name", "")),
        run=str(raw.get("run", "")),
        uses=str(raw.get("uses", "")),
        with_=_mapping(raw.get("with"), f"{where} step {index} with"),
        env=_mapping(raw.get("env"), f"{where} step {index} env"),
        condition=str(raw.get("if", "")),
        working_directory=str(raw.get("working-directory", "")),
        id=str(raw.get("id", "")),
    )


def _job(job_id: str, raw: object, where: str) -> Job:
    if not JOB_ID.match(job_id):
        raise WorkflowError(f"{where}: bad job id {job_id!r}")
    if not isinstance(raw, dict):
        raise WorkflowError(f"{where}/{job_id}: expected a mapping")
    unknown = set(raw) - JOB_KEYS
    if unknown:
        raise WorkflowError(f"{where}/{job_id}: unknown keys {', '.join(sorted(unknown))}")
    steps = raw.get("steps")
    if not isinstance(steps, list) or not steps:
        raise WorkflowError(f"{where}/{job_id}: 'steps' must be a non-empty list")
    timeout = raw.get("timeout-minutes", 0)
    return Job(
        id=job_id,
        name=str(raw.get("name", "")),
        needs=_strings(raw.get("needs", ()), f"{where}/{job_id} needs"),
        runs_on=_strings(raw.get("runs-on", ()), f"{where}/{job_id} runs-on"),
        steps=tuple(_step(i, item, f"{where}/{job_id}") for i, item in enumerate(steps, 1)),
        environment=str(raw.get("environment", "")),
        condition=str(raw.get("if", "")),
        timeout_minutes=int(timeout),
        env=_mapping(raw.get("env"), f"{where}/{job_id} env"),
        outputs=_mapping(raw.get("outputs"), f"{where}/{job_id} outputs"),
    )


def parse(text: str, path: Path | None = None) -> Workflow:
    try:
        raw = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise WorkflowError(f"{path or 'workflow'}: invalid YAML: {exc}") from exc
    if not isinstance(raw, dict):
        raise WorkflowError(f"{path or 'workflow'}: expected a mapping at the top level")
    # YAML 1.1 turns the bare key `on` into True; accept both spellings.
    trigger = raw.get("on", raw.get(True, ()))
    jobs_raw = raw.get("jobs")
    if not isinstance(jobs_raw, dict) or not jobs_raw:
        raise WorkflowError(f"{path or 'workflow'}: 'jobs' must be a non-empty mapping")
    where = path.name if path else "workflow"
    workflow = Workflow(
        name=str(raw.get("name", path.stem if path else "")),
        path=path,
        on=_strings(trigger, "on") if trigger not in (None, ()) else (),
        env=_mapping(raw.get("env"), "env"),
        jobs={job_id: _job(job_id, raw_job, where) for job_id, raw_job in jobs_raw.items()},
    )
    workflow.validate()
    return workflow


def load(path: str | Path) -> Workflow:
    path = Path(path)
    return parse(path.read_text(encoding="utf-8"), path)


def load_actions(workflow: Workflow, root: Path) -> dict[str, Workflow]:
    """Resolve every local ``uses:`` to its composite action, and check it exists."""
    resolved: dict[str, Workflow] = {}
    for job in workflow.jobs.values():
        for step in job.steps:
            if not step.uses:
                continue
            target = (root / step.uses).resolve()
            if target.is_dir():
                target = target / "action.yml"
            if not target.is_file():
                raise WorkflowError(
                    f"{workflow.name}/{job.id}: local action {step.uses!r} not found "
                    f"(looked for {target})"
                )
            action = load(target)
            action.name = f"{step.uses} ({action.name})" if action.name else step.uses
            resolved[step.uses] = action
    return resolved

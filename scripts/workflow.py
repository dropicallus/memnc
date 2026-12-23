#!/usr/bin/env python
"""Inspect, check and dispatch workflow files: ``list``, ``lint``, ``plan``, ``run``."""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path

from memnc import executor, workflow
from memnc.config import Settings
from memnc.schema import SUBJECT_SUBMIT_NODE, TaskSubmission

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_DIR = ROOT / "workflows"


def _files(directory: Path) -> list[Path]:
    return sorted([*directory.glob("*.yml"), *directory.glob("*.yaml")])


def cmd_plan(path: Path) -> int:
    print(workflow.load(path).render_plan())
    return 0


def cmd_lint(paths: list[Path]) -> int:
    failed = 0
    for path in paths:
        try:
            flow = workflow.load(path)
            actions = workflow.load_actions(flow, ROOT)
        except (workflow.WorkflowError, OSError) as exc:
            print(f"FAIL {path.name}: {exc}", file=sys.stderr)
            failed += 1
            continue
        gates = len(flow.gates())
        steps = sum(len(job.steps) for job in flow.jobs.values())
        print(
            f"ok   {path.name}: {len(flow.jobs)} jobs, {steps} steps, "
            f"{gates} gate(s), {len(actions)} local action(s), "
            f"labels {', '.join(sorted(flow.labels()))}"
        )
    return 1 if failed else 0


def cmd_list(directory: Path) -> int:
    for path in _files(directory):
        flow = workflow.load(path)
        print(f"{flow.name}\t{path.name}\t{' '.join(flow.labels())}")
    return 0


def cmd_run(path: Path, record_dir: Path, dry_run: bool) -> int:
    """Dispatch every job as one mesh task, in ``needs`` order."""
    flow = workflow.load(path)
    workflow.load_actions(flow, ROOT)
    if dry_run:
        async def submit(job: workflow.Job, sub: TaskSubmission) -> str:
            print(json.dumps({"job": job.id, "task": sub.task, "labels": list(sub.needs.labels) if sub.needs else [],
                              "gate": sub.gate, "context": sub.context}, ensure_ascii=False))
            return f"dry-{job.id}"

        record = asyncio.run(executor.dispatch(flow, submit, record_dir=record_dir))
    else:
        from memnc.bus import Bus
        from memnc.config import get_settings

        settings: Settings = get_settings()

        async def go() -> executor.RunRecord:
            bus = Bus(settings)
            await bus.connect()

            nc = bus.nc
            assert nc is not None, "bus not connected"

            async def submit(job: workflow.Job, sub: TaskSubmission) -> str:
                response = await nc.request(
                    SUBJECT_SUBMIT_NODE.format(node=settings.node_name),
                    sub.model_dump_json().encode(),
                    timeout=10,
                )
                data = json.loads(response.data)
                if "error" in data:
                    raise RuntimeError(data["error"])
                return str(data["task_id"])

            try:
                return await executor.dispatch(flow, submit, record_dir=record_dir)
            finally:
                await bus.close()

        record = asyncio.run(go())
    print(f"run {record.run_id}: {len(record.jobs)} job(s) -> {record_dir / (record.run_id + '.json')}")
    return 0 if all(job.state != "FAILED" for job in record.jobs) else 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dir", type=Path, default=DEFAULT_DIR, help="workflow directory")
    sub = parser.add_subparsers(dest="command", required=True)

    plan = sub.add_parser("plan", help="print jobs in dependency order")
    plan.add_argument("file", type=Path)

    sub.add_parser("lint", help="validate every workflow and its local actions")
    sub.add_parser("list", help="name, file and runner labels per workflow")

    run = sub.add_parser("run", help="dispatch each job as one mesh task, in needs order")
    run.add_argument("file", type=Path)
    run.add_argument("--dry-run", action="store_true", help="print submissions, submit nothing")
    run.add_argument("--record-dir", type=Path, default=ROOT / ".memnc" / "runs")

    args = parser.parse_args(argv)
    if args.command == "plan":
        return cmd_plan(args.file)
    if args.command == "run":
        return cmd_run(args.file, args.record_dir, args.dry_run)
    if args.command == "lint":
        return cmd_lint(_files(args.dir))
    return cmd_list(args.dir)


if __name__ == "__main__":
    raise SystemExit(main())

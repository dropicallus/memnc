#!/usr/bin/env python
"""Inspect and check workflow files: ``list``, ``lint``, ``plan``."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from memnc import workflow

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


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dir", type=Path, default=DEFAULT_DIR, help="workflow directory")
    sub = parser.add_subparsers(dest="command", required=True)

    plan = sub.add_parser("plan", help="print jobs in dependency order")
    plan.add_argument("file", type=Path)

    sub.add_parser("lint", help="validate every workflow and its local actions")
    sub.add_parser("list", help="name, file and runner labels per workflow")

    args = parser.parse_args(argv)
    if args.command == "plan":
        return cmd_plan(args.file)
    if args.command == "lint":
        return cmd_lint(_files(args.dir))
    return cmd_list(args.dir)


if __name__ == "__main__":
    raise SystemExit(main())

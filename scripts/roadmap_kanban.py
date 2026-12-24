#!/usr/bin/env python
"""Report memnc kanban tasks that are not linked to a roadmap row.

Usage:
    python scripts/roadmap_kanban.py [--check] [--json]
    python scripts/roadmap_kanban.py --tasks-file tasks.json

The default workspace is this checkout.  `--check` is an explicit alias for
the default report; the exit code is 1 whenever there is drift.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from memnc import roadmap_kanban  # noqa: E402


def load_tasks(path: str | None) -> list[dict]:
    if path:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    result = subprocess.run(
        ["hermes", "kanban", "list", "--json"],
        capture_output=True,
        text=True,
        check=True,
    )
    return json.loads(result.stdout)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="report and exit 1 on drift")
    parser.add_argument("--json", action="store_true", help="machine-readable findings")
    parser.add_argument("--task-file", "--tasks-file", dest="task_file")
    parser.add_argument("--workspace", default=str(ROOT))
    parser.add_argument("--roadmap", default=str(ROOT / "docs" / "roadmap.md"))
    args = parser.parse_args(argv)

    tasks = load_tasks(args.task_file)
    roadmap_text = Path(args.roadmap).read_text(encoding="utf-8")
    findings = roadmap_kanban.audit(tasks, roadmap_text, args.workspace)

    if args.json:
        print(json.dumps([f.as_dict() for f in findings], indent=2, ensure_ascii=False))
    else:
        scoped = sum(
            1
            for task in tasks
            if roadmap_kanban._same_path(task.get("workspace_path"), args.workspace)
        )
        print(f"roadmap-kanban: {scoped} tasks in {args.workspace}, {len(findings)} finding(s)")
        for finding in findings:
            print(
                f"  {finding.task_id}  {finding.kind}: {finding.detail}"
                + (f"  — {finding.title}" if finding.title else "")
            )
    return 1 if findings else 0


if __name__ == "__main__":
    raise SystemExit(main())

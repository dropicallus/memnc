"""Consolidation: turn a batch of finished worktree runs into one review artifact.

This module is the single entry point for the consolidation step: a batch of
finished worktree runs (each with a run id, branch, worktree path and status)
becomes one deterministic JSON + markdown summary that a human can review
before squashing the branches into a single PR.

Design rules:
  - stdlib only, pure and deterministic (no clock, no randomness, no network);
  - read-only with respect to git: no commits, merges or branch creation ever;
  - ``dry_run`` writes nothing at all;
  - returns a machine-readable result dict so callers (CLI, orchestrator) can
    act on the verdict without re-reading the artifacts.
"""

from __future__ import annotations

import argparse
import json
import subprocess
from collections.abc import Iterable
from pathlib import Path
from typing import Any

DEFAULT_OUT_DIR = Path("reports/consolidation")
SUMMARY_JSON = "summary.json"
SUMMARY_MD = "summary.md"

OK_STATUSES = {"done", "completed", "merged", "ok", "success"}


def _normalize_run(run: Any, index: int) -> dict[str, Any]:
    """Coerce one batch entry into the canonical run record (deterministic)."""
    if isinstance(run, str):
        run = {"worktree": run}
    if not isinstance(run, dict):
        run = {"raw": str(run)}
    run_id = str(run.get("run_id") or run.get("id") or f"run-{index:03d}")
    status = str(run.get("status") or "unknown")
    worktree = run.get("worktree") or run.get("worktree_path") or run.get("path")
    return {
        "run_id": run_id,
        "branch": str(run.get("branch") or ""),
        "worktree": str(worktree) if worktree else "",
        "status": status,
        "ok": status.strip().lower() in OK_STATUSES,
        "conflicts": bool(run.get("conflicts")),
        "diff_stat": str(run.get("diff_stat") or ""),
    }


def _diff_stat_for(record: dict[str, Any]) -> str:
    """Read-only diff stat from the worktree, best effort, empty on failure."""
    if record["diff_stat"]:
        return record["diff_stat"]
    if not record["worktree"]:
        return ""
    try:
        proc = subprocess.run(
            ["git", "-C", record["worktree"], "diff", "--stat", "HEAD~1", "HEAD"],
            capture_output=True, text=True, timeout=30, check=False,
        )
        return proc.stdout.strip() if proc.returncode == 0 else ""
    except (OSError, subprocess.SubprocessError):
        return ""


def _verdict(records: list[dict[str, Any]]) -> str:
    if not records:
        return "empty"
    if all(r["ok"] and not r["conflicts"] for r in records):
        return "ready_for_review"
    if any(r["ok"] or not r["conflicts"] for r in records):
        return "ready_with_exceptions"
    return "needs_attention"


def _render_markdown(records: list[dict[str, Any]], verdict: str,
                     squashed_branch: str) -> str:
    lines = [
        "# Consolidation summary",
        "",
        f"- runs: {len(records)}",
        f"- verdict: `{verdict}`",
        f"- suggested squashed branch: `{squashed_branch}`",
        "",
        "| run | status | branch | conflicts | diff stat |",
        "|---|---|---|---|---|",
    ]
    for r in records:
        stat = r["diff_stat"].replace("\n", " ").replace("|", "/") or "-"
        lines.append(
            f"| {r['run_id']} | {r['status']} | {r['branch'] or '-'} "
            f"| {'yes' if r['conflicts'] else 'no'} | {stat} |"
        )
    lines.append("")
    return "\n".join(lines)


def consolidate_runs(runs: Iterable[Any], *, dry_run: bool = False,
                     out_dir: str | Path | None = None) -> dict[str, Any]:
    """Consolidate a batch of finished worktree runs into one review artifact.

    Returns a machine-readable dict: ``{ok, dry_run, verdict, run_count,
    runs, squashed_branch, artifacts}``. With ``dry_run=True`` nothing is
    written to disk.
    """
    records = [_normalize_run(r, i) for i, r in enumerate(runs)]
    for r in records:
        r["diff_stat"] = _diff_stat_for(r)
    verdict = _verdict(records)
    names = sorted({(r["branch"] or r["run_id"]).replace("/", "-") for r in records})
    squashed = "consolidate/" + ("-".join(names)[:80] or "batch")

    target = Path(out_dir) if out_dir else DEFAULT_OUT_DIR
    artifacts: dict[str, str] = {}
    summary = {
        "verdict": verdict,
        "run_count": len(records),
        "runs": records,
        "squashed_branch": squashed,
        "dry_run": dry_run,
    }
    if not dry_run:
        target.mkdir(parents=True, exist_ok=True)
        json_path = target / SUMMARY_JSON
        md_path = target / SUMMARY_MD
        json_path.write_text(json.dumps(summary, indent=2, sort_keys=True) + "\n")
        md_path.write_text(_render_markdown(records, verdict, squashed))
        artifacts = {"summary_json": str(json_path), "summary_md": str(md_path)}

    return {
        "ok": verdict != "needs_attention",
        "dry_run": dry_run,
        "verdict": verdict,
        "run_count": len(records),
        "runs": records,
        "squashed_branch": squashed,
        "artifacts": artifacts,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="memnc-consolidate", description=__doc__)
    parser.add_argument("--runs", required=True,
                        help="path to a JSON file with a list of run records")
    parser.add_argument("--out-dir", default=None,
                        help=f"output directory (default {DEFAULT_OUT_DIR})")
    parser.add_argument("--dry-run", action="store_true",
                        help="compute the summary without writing artifacts")
    args = parser.parse_args(argv)
    runs = json.loads(Path(args.runs).read_text())
    result = consolidate_runs(runs, dry_run=args.dry_run, out_dir=args.out_dir)
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())

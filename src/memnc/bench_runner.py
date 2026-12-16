"""Benchmark rerun driver + CLI for T3.11 (single judge, resume, ceiling filter).

``run_benchmark`` ties the primitives in ``bench.py`` together:

* the judge model is pinned once and applied to BOTH arm B and arm C
  (``--judge-model`` override; a per-arm mismatch is rejected by
  ``validate_judge_model``),
* ``--resume`` continues an interrupted rerun under the SAME deterministic
  run id: already-recorded (run_id, arm, task) results are skipped, only the
  missing ones are appended, and the manifest stays stable,
* ``--exclude-ceiling`` filters out tasks where every scored arm already
  scores 1.0 and records the filter in the manifest.

The CLI entry point is ``main()`` (also usable as ``python -m memnc.bench_runner``).
The judge is injected for tests; the default judge is a deterministic stub so
the runner is exercisable without a live model.

Note: ``memnc.bench`` (the package) shadows ``memnc/bench.py`` for normal
imports, so this module loads the T3.11 core by file location.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import sys
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

_BENCH_PATH = Path(__file__).with_name("bench.py")


def load_bench_module():
    """Load src/memnc/bench.py by file location (the bench/ package shadows it)."""
    spec = importlib.util.spec_from_file_location("memnc_bench_t311", _BENCH_PATH)
    if spec is None or spec.loader is None:  # pragma: no cover - defensive
        raise ImportError(f"cannot load { _BENCH_PATH }")
    module = importlib.util.module_from_spec(spec)
    # Register before exec so dataclasses can resolve string annotations.
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


bench = load_bench_module()


def default_judge(task_id: str, arm: str, config: Any) -> float:
    """Deterministic stub judge: stable per (task, arm), no network."""
    import hashlib

    blob = f"{config.judge_model}|{task_id}|{arm}".encode()
    digest = hashlib.sha256(blob).hexdigest()
    return (int(digest[:8], 16) % 1000) / 1000.0


def run_benchmark(
    tasks: list[str],
    out_dir: Path,
    *,
    judge_model: str = "stub-judge",
    judge: Callable[[str, str, Any], float] | None = None,
    seed: int = 0,
    reps: int = 1,
    resume: bool = False,
    exclude_ceiling: bool = False,
    prior_scores: Mapping[str, Mapping[str, float]] | None = None,
    per_arm_judges: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Run (or resume) one benchmark rerun; returns a summary dict.

    ``per_arm_judges`` optionally exposes a mismatched assignment to prove
    the runner rejects it; normally it is None and both arms get
    ``judge_model``.
    """
    if per_arm_judges is None:
        per_arm_judges = {arm: judge_model for arm in bench.SCORED_ARMS}
    pinned = bench.validate_judge_model(per_arm_judges)
    judge = judge or default_judge
    config = bench.BenchConfig(judge_model=pinned, seed=seed, reps=reps)

    ceiling = bench.filter_ceiling_tasks(tasks, prior_scores, enabled=exclude_ceiling)
    task_ids = ceiling.kept_task_ids
    run_id = bench.compute_run_id(config, task_ids)

    out_dir = Path(out_dir)
    results_path = out_dir / f"{run_id}.jsonl"
    manifest_path = out_dir / f"{run_id}.manifest.json"

    # Resume: reuse recorded results keyed on the deterministic run_id.
    existing = [r for r in bench.load_results(results_path) if r.get("run_id") == run_id]
    seen = {bench.result_key(r) for r in existing}
    old_manifest = bench.load_manifest(manifest_path)
    resumed = bool(resume and (existing or old_manifest))

    rows = list(existing)
    for task_id in task_ids:
        for arm in bench.SCORED_ARMS:
            for rep in range(reps):
                key = (run_id, arm, task_id)
                if key in seen:
                    continue  # already recorded; never mint a new id for it
                score = float(judge(task_id, arm, config))
                rows.append(
                    {"run_id": run_id, "arm": arm, "task_id": task_id, "rep": rep, "score": score}
                )
                seen.add(key)

    bench.save_jsonl(results_path, rows)
    manifest = bench.build_manifest(
        run_id, config, task_ids, ceiling=ceiling, resumed=resumed,
        prior_run_id=(old_manifest or {}).get("run_id", ""),
    )
    bench.save_manifest(manifest_path, manifest)
    return {"run_id": run_id, "results_path": results_path, "manifest": manifest, "rows": rows}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="memnc-bench-t311", description=__doc__)
    parser.add_argument("--judge-model", default="stub-judge",
                        help="single judge model pinned for BOTH arm B and arm C")
    parser.add_argument("--resume", action="store_true",
                        help="continue an interrupted rerun with the same run ids")
    parser.add_argument("--exclude-ceiling", action="store_true",
                        help="drop tasks where every scored arm already scores 1.0")
    parser.add_argument("--out-dir", default="bench-runs")
    parser.add_argument("--seed", type=int, default=0)
    parser.add_argument("--tasks", default="", help="comma-separated task ids")
    parser.add_argument("--prior-scores", default="",
                        help="JSON file: task_id -> {arm: score} for ceiling filtering")
    args = parser.parse_args(argv)

    tasks = [t for t in args.tasks.split(",") if t] or [f"task-{i}" for i in range(3)]
    prior = json.loads(Path(args.prior_scores).read_text()) if args.prior_scores else None
    summary = run_benchmark(
        tasks, Path(args.out_dir), judge_model=args.judge_model, seed=args.seed,
        resume=args.resume, exclude_ceiling=args.exclude_ceiling, prior_scores=prior,
    )
    print(json.dumps({"run_id": summary["run_id"],
                      "results": len(summary["rows"]),
                      "judge_model": summary["manifest"]["judge_model"],
                      "excluded": summary["manifest"]["task_filter"]["excluded_task_ids"]},
                     indent=2))
    return 0


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())

"""T3.11 rerun support: single judge for arms B/C, resume, ceiling filter.

All tests use a fake deterministic judge, so no network or model calls are
needed. The runner loads the dependency-free core module (src/memnc/bench.py)
by file location, because the ``memnc.bench`` package shadows that filename
for normal imports.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from memnc.bench_runner import load_bench_module, run_benchmark

bench = load_bench_module()


def fake_judge(task_id: str, arm: str, config) -> float:
    """Deterministic fake judge: arm B scores 1.0 on task-ceiling, else 0.5."""
    if task_id == "t-ceil" and arm in ("B", "C"):
        return 1.0
    return 0.5


def test_single_judge_model_for_arms_b_and_c(tmp_path: Path) -> None:
    """One pinned judge model is applied to BOTH arm B and arm C."""
    summary = run_benchmark(
        ["t1", "t2"], tmp_path, judge_model="judge-x", judge=fake_judge,
    )
    manifest = summary["manifest"]
    # The resolved judge is one single model for both arms...
    assert manifest["judge_model"] == "judge-x"
    assert manifest["arm_judges"] == {"B": "judge-x", "C": "judge-x"}
    # ...and every recorded row was scored under that one judge.
    assert {row["arm"] for row in summary["rows"]} == {"B", "C"}
    assert all(row["run_id"] == summary["run_id"] for row in summary["rows"])

    # A mismatched per-arm judge assignment is rejected outright.
    with pytest.raises(ValueError, match="identical across arms"):
        run_benchmark(
            ["t1"], tmp_path, judge=fake_judge,
            per_arm_judges={"B": "judge-x", "C": "judge-y"},
        )
    with pytest.raises(ValueError):
        bench.validate_judge_model({"B": "j1", "C": "j2"})
    assert bench.validate_judge_model({"B": "j1", "C": "j1"}) == "j1"


def test_resume_reuses_run_ids(tmp_path: Path) -> None:
    """An interrupted rerun continues with the SAME run ids; no new ones."""
    tasks = ["t1", "t2", "t3"]
    first = run_benchmark(tasks, tmp_path, judge_model="j", judge=fake_judge, reps=1)
    run_id = first["run_id"]
    complete = {(r["arm"], r["task_id"]) for r in first["rows"]}

    # Simulate an interruption: keep only half of the recorded results.
    results_path = tmp_path / f"{run_id}.jsonl"
    half = first["rows"][: len(first["rows"]) // 2]
    bench.save_jsonl(results_path, half)

    second = run_benchmark(
        tasks, tmp_path, judge_model="j", judge=fake_judge, resume=True,
    )
    # Same configuration -> same deterministic run id, results appended.
    assert second["run_id"] == run_id
    keys = {(r["run_id"], r["arm"], r["task_id"]) for r in second["rows"]}
    assert len(keys) == len(second["rows"]), "resume must not duplicate results"
    assert {(r["arm"], r["task_id"]) for r in second["rows"]} == complete
    assert all(r["run_id"] == run_id for r in second["rows"]), "no new run ids"
    # The manifest stays stable across the resume.
    assert second["manifest"]["run_id"] == run_id
    assert second["manifest"]["resumed"] is True


def test_ceiling_tasks_excluded(tmp_path: Path) -> None:
    """Tasks where every scored arm already scores 1.0 are filtered out."""
    prior = {
        "t-ceil": {"B": 1.0, "C": 1.0},   # ceiling -> excluded
        "t-half": {"B": 1.0, "C": 0.5},   # not ceiling -> kept
        "t-zero": {"B": 0.0, "C": 0.0},   # not ceiling -> kept
    }
    summary = run_benchmark(
        ["t-ceil", "t-half", "t-zero"], tmp_path, judge_model="j",
        judge=fake_judge, exclude_ceiling=True, prior_scores=prior,
    )
    manifest = summary["manifest"]
    assert manifest["task_filter"]["enabled"] is True
    assert manifest["task_filter"]["excluded_task_ids"] == ["t-ceil"]
    assert manifest["task_filter"]["excluded_count"] == 1
    assert "t-ceil" not in manifest["task_ids"]
    assert set(manifest["task_ids"]) == {"t-half", "t-zero"}
    # No rows were produced for the ceiling task.
    assert all(row["task_id"] != "t-ceil" for row in summary["rows"])

    # Without the flag nothing is filtered.
    off = run_benchmark(
        ["t-ceil", "t-half"], tmp_path / "off", judge_model="j",
        judge=fake_judge, prior_scores=prior,
    )
    assert off["manifest"]["task_filter"]["enabled"] is False
    assert "t-ceil" in off["manifest"]["task_ids"]


def test_manifest_records_judge_model_and_task_filter(tmp_path: Path) -> None:
    """The persisted manifest records the judge model and the task-set filter."""
    prior = {"t-ceil": {"B": 1.0, "C": 1.0}}
    summary = run_benchmark(
        ["t-ceil", "t1"], tmp_path, judge_model="judge-pinned",
        judge=fake_judge, exclude_ceiling=True, prior_scores=prior,
    )
    manifest_path = Path(summary["results_path"]).with_suffix(".manifest.json")
    assert manifest_path.exists()
    persisted = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert persisted == summary["manifest"]
    assert persisted["judge_model"] == "judge-pinned"
    assert persisted["arm_judges"] == {"B": "judge-pinned", "C": "judge-pinned"}
    assert persisted["task_filter"]["enabled"] is True
    assert persisted["task_filter"]["excluded_task_ids"] == ["t-ceil"]
    assert persisted["run_id"] == summary["run_id"]
    # Manifest is deterministic: same inputs -> identical manifest dict.
    again = run_benchmark(
        ["t-ceil", "t1"], tmp_path / "again", judge_model="judge-pinned",
        judge=fake_judge, exclude_ceiling=True, prior_scores=prior,
    )
    assert again["manifest"] == summary["manifest"]

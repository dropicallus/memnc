"""T3.11 benchmark rerun support: pinned judge, deterministic run ids, resume.

This module implements the three T3.11 rerun features on top of the bench
runner (roadmap E3 backlog):

(a) ONE pinned judge model for arms B and C. A rerun must not compare arm B
    against a different judge than arm C; ``validate_judge_model`` refuses a
    per-arm judge assignment that is not identical across the scored arms,
    and the resolved judge model is recorded in the run manifest.
(b) Resume keyed on the deterministic ``run_id``. ``compute_run_id`` hashes
    the normalized configuration (including the pinned judge model and the
    sorted task ids), so re-running the same configuration reproduces the
    SAME run ids; an interrupted rerun skips already-recorded results
    instead of minting new ones and keeps the manifest stable.
(c) Ceiling-task exclusion. ``filter_ceiling_tasks`` drops tasks where every
    arm already scores 1.0 (no headroom left to measure) and returns the
    excluded ids plus a reason string so the filter is recorded in the
    manifest.

Deliberately dependency-free (stdlib only) so it can be exercised without a
live model or network. The judge is injected as a callable; tests pass a
fake. Note: the ``memnc.bench`` package shadows this file for normal
``import memnc.bench`` statements, so importers load it by file location
(see ``bench_runner.load_bench_module``).
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

# Arms that must be scored by the same judge (T3.11(a)).
SCORED_ARMS: tuple[str, ...] = ("B", "C")

# Judge interface: (task_id, arm, config) -> score in [0.0, 1.0].
JudgeFn = Callable[[str, str, "BenchConfig"], float]


@dataclass(frozen=True)
class BenchConfig:
    """Normalized, hashable configuration of one benchmark rerun.

    Every field participates in ``compute_run_id``: a change to any of them
    yields a different run id, an unchanged configuration reproduces the
    same ids on resume/rerun. ``extra="forbid"``-style strictness is not
    needed here because the dataclass rejects unknown kwargs natively.
    """

    judge_model: str = ""
    seed: int = 0
    arms: tuple[str, ...] = SCORED_ARMS
    reps: int = 1
    tier: str = "default"
    tags: tuple[str, ...] = ()

    def normalized(self) -> dict[str, Any]:
        """Stable JSON-ready dict used for run-id hashing and manifests."""
        return {
            "judge_model": self.judge_model,
            "seed": int(self.seed),
            "arms": list(self.arms),
            "reps": int(self.reps),
            "tier": self.tier,
            "tags": sorted(self.tags),
        }


def compute_run_id(config: BenchConfig, task_ids: Iterable[str]) -> str:
    """Deterministic run id over normalized config + sorted task ids.

    The id is a sha256 prefix over the canonical JSON of the config and the
    sorted task list. Same configuration => same id, which is what makes
    resume possible: an interrupted rerun continues with the SAME ids.
    """
    payload = {
        "config": config.normalized(),
        "task_ids": sorted(task_ids),
    }
    blob = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    digest = hashlib.sha256(blob.encode("utf-8")).hexdigest()
    return f"run-{digest[:16]}"


def validate_judge_model(per_arm_judges: Mapping[str, str | None]) -> str:
    """Return the single judge model shared by all scored arms.

    Raises ValueError when the arms would be scored by different judges
    (T3.11(a)) or when no judge is pinned at all. Only the scored arms
    (B and C by default) are considered; arms absent from the mapping are
    ignored.
    """
    relevant = {
        arm: judge
        for arm, judge in per_arm_judges.items()
        if arm in SCORED_ARMS and judge is not None
    }
    if not relevant:
        raise ValueError("no judge model pinned for the scored arms (B/C)")
    judges = {str(judge) for judge in relevant.values()}
    if len(judges) != 1:
        detail = ", ".join(f"{arm}={judge!r}" for arm, judge in sorted(relevant.items()))
        raise ValueError(f"judge model must be identical across arms B and C: {detail}")
    return next(iter(judges))


@dataclass
class CeilingFilterResult:
    """Outcome of the ceiling-task filter, recorded in the manifest."""

    kept_task_ids: list[str] = field(default_factory=list)
    excluded_task_ids: list[str] = field(default_factory=list)
    enabled: bool = False
    reason: str = ""


def filter_ceiling_tasks(
    task_ids: Iterable[str],
    prior_scores: Mapping[str, Mapping[str, float]] | None,
    *,
    enabled: bool = True,
) -> CeilingFilterResult:
    """Drop tasks where every scored arm already scores 1.0 (T3.11(c)).

    ``prior_scores`` maps task_id -> {arm: score}. A task is at ceiling when
    every scored arm present in its record scores exactly 1.0. When
    ``enabled`` is False (or no prior scores exist) nothing is filtered and
    the result records that the filter was off.
    """
    result = CeilingFilterResult(enabled=bool(enabled))
    if not enabled or not prior_scores:
        result.kept_task_ids = list(task_ids)
        result.reason = "disabled" if not enabled else "no prior scores"
        return result
    kept: list[str] = []
    excluded: list[str] = []
    for task_id in task_ids:
        arms = prior_scores.get(task_id) or {}
        at_ceiling = bool(arms) and all(
            float(score) >= 1.0 for arm, score in arms.items() if arm in SCORED_ARMS
        ) and any(arm in SCORED_ARMS for arm in arms)
        (excluded if at_ceiling else kept).append(task_id)
    result.kept_task_ids = kept
    result.excluded_task_ids = excluded
    result.reason = (
        "ceiling: every scored arm already at 1.0" if excluded else "no ceiling tasks"
    )
    return result


def build_manifest(
    run_id: str,
    config: BenchConfig,
    task_ids: Iterable[str],
    *,
    ceiling: CeilingFilterResult | None = None,
    resumed: bool = False,
    prior_run_id: str = "",
) -> dict[str, Any]:
    """Build the run manifest. Stable across resumes: no timestamps, and
    re-running with the same inputs yields the same dict (same run id, same
    judge model, same task-set filter record)."""
    ceiling = ceiling or CeilingFilterResult(
        kept_task_ids=list(task_ids), enabled=False, reason="disabled"
    )
    per_arm = {arm: config.judge_model for arm in SCORED_ARMS}
    return {
        "run_id": run_id,
        "judge_model": config.judge_model,
        "arm_judges": per_arm,
        "task_ids": sorted(task_ids),
        "task_filter": {
            "enabled": ceiling.enabled,
            "excluded_task_ids": sorted(ceiling.excluded_task_ids),
            "excluded_count": len(ceiling.excluded_task_ids),
            "reason": ceiling.reason,
        },
        "resumed": bool(resumed),
        "prior_run_id": prior_run_id,
        "config": config.normalized(),
    }


def load_results(path: Path) -> list[dict[str, Any]]:
    """Load previously recorded results (JSONL); [] when the file is absent."""
    if not path.exists():
        return []
    rows: list[dict[str, Any]] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.strip():
            rows.append(json.loads(line))
    return rows


def result_key(row: Mapping[str, Any]) -> tuple[str, str, str]:
    """Identity of one recorded result: (run_id, arm, task_id)."""
    return (str(row["run_id"]), str(row["arm"]), str(row["task_id"]))


def save_jsonl(path: Path, rows: Iterable[Mapping[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as fh:
        for row in rows:
            fh.write(json.dumps(row, sort_keys=True) + "\n")


def save_manifest(path: Path, manifest: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def load_manifest(path: Path) -> dict[str, Any] | None:
    if not path.exists():
        return None
    return json.loads(path.read_text(encoding="utf-8"))

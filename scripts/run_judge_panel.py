"""Run the score panel over stored artifacts, offline, for zero credits.

The score panel combines independent blind judges via weighted log-odds
pooling. This driver is a deterministic, dependency-free runner: it loads
stored judge artifacts, pools their per-judge scores with the ledger-derived
judge weights, prints the pooled scores and writes a JSON report. It makes no
LLM calls and spends no credits.

Usage:
    python scripts/run_judge_panel.py [--root DIR] [--artifacts-dir DIR ...]

Inputs (first directory that exists and holds ``*.json`` wins):
    1. artifacts/
    2. data/bench/artifacts/
    3. tests/fixtures/judge_panel/   fallback: three small fixture artifacts

All of them are resolved against ``--root`` (default: the current working
directory, so the script never assumes its own location).

Each artifact is a JSON object:
    {"artifact_id": str, "prompt": str, "response": str,
     "judge_scores": {"judge_a": 0.8, "judge_b": 0.6, ...}}

The ``judge.panel`` feature flag is enabled for this run (the environment
variable ``JUDGE_PANEL=1`` is set before the config module is imported).

Ledger weights: judge weights are read from the impact ledger at
``data/ledger/snapshots.jsonl``, the most recent snapshot line carrying a
``judge_weights`` mapping (judge name -> weight). When the ledger is missing
or carries no weights, uniform weights (1.0) are used and the report records
which case applied as a :class:`WeightSource` code.

Outputs:
    * stdout: one line of per-artifact pooled scores
    * reports/judge_panel_run.json: per-artifact pooled scores, the
      ledger-derived weights, the weight source code and
      ``"credits_spent": 0`` confirming no credits were spent.

Failures exit with a stable code prefix (``E_NO_ARTIFACTS``,
``E_NO_JUDGE_SCORES``) instead of a bare sentence.
"""

from __future__ import annotations

import argparse
import json
import os
from enum import StrEnum
from pathlib import Path

# Enable the judge panel feature flag before anything reads the config.
os.environ.setdefault("JUDGE_PANEL", "1")

from memnc.judge_panel import (  # noqa: E402
    ARTIFACT_ID_KEY,
    JUDGE_SCORES_KEY,
    pool_log_odds,
)

UNIFORM_WEIGHT = 1.0
EXIT_NO_ARTIFACTS = "E_NO_ARTIFACTS"
EXIT_NO_JUDGE_SCORES = "E_NO_JUDGE_SCORES"


class WeightSource(StrEnum):
    """Where the judge weights in the report came from."""

    LEDGER = "ledger"
    LEDGER_MISSING = "ledger_missing"
    LEDGER_EMPTY = "ledger_empty"
    LEDGER_NO_WEIGHTS = "ledger_no_weights"


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="pool stored judge artifacts")
    parser.add_argument(
        "--root",
        type=Path,
        default=Path.cwd(),
        help="directory the relative input/output paths are resolved against",
    )
    parser.add_argument(
        "--artifacts-dir",
        type=Path,
        action="append",
        default=None,
        help="artifact directory to scan; repeatable, scan order is kept",
    )
    parser.add_argument("--fixtures", type=Path, default=None)
    parser.add_argument("--ledger", type=Path, default=None)
    parser.add_argument("--report", type=Path, default=None)
    return parser.parse_args(argv)


def paths_from(args: argparse.Namespace) -> tuple[list[Path], Path, Path, Path]:
    """Resolve every input/output path against the caller supplied root."""
    root = args.root
    artifacts_dirs = args.artifacts_dir or [
        root / "artifacts",
        root / "data" / "bench" / "artifacts",
    ]
    fixtures = args.fixtures or root / "tests" / "fixtures" / "judge_panel"
    ledger = args.ledger or root / "data" / "ledger" / "snapshots.jsonl"
    report = args.report or root / "reports" / "judge_panel_run.json"
    return artifacts_dirs, fixtures, ledger, report


def discover_artifacts(artifacts_dirs: list[Path], fixtures: Path) -> tuple[list[Path], str]:
    """Return (artifact files, source label), falling back to fixtures."""
    for directory in artifacts_dirs:
        files = sorted(directory.glob("*.json")) if directory.is_dir() else []
        if files:
            return files, f"{directory.as_posix()}/"
    files = sorted(fixtures.glob("*.json"))
    if not files:
        raise SystemExit(f"{EXIT_NO_ARTIFACTS}: no artifacts under {fixtures.as_posix()}")
    return files, f"{fixtures.as_posix()}/"


def load_artifact(path: Path) -> dict:
    data = json.loads(path.read_text(encoding="utf-8"))
    scores = data.get(JUDGE_SCORES_KEY)
    if not isinstance(scores, dict) or not scores:
        raise SystemExit(f"{EXIT_NO_JUDGE_SCORES}: {path.as_posix()}")
    return data


def ledger_weights(ledger: Path) -> tuple[dict[str, float], WeightSource]:
    """Most recent judge_weights from the ledger, else uniform (1.0)."""
    if not ledger.exists():
        return {}, WeightSource.LEDGER_MISSING
    latest: dict[str, float] | None = None
    for line in ledger.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            row = json.loads(line)
        except json.JSONDecodeError:
            continue
        weights = row.get("judge_weights")
        if isinstance(weights, dict):
            latest = {str(k): float(v) for k, v in weights.items()}
    if latest is None:
        return {}, WeightSource.LEDGER_NO_WEIGHTS
    if not latest:
        return {}, WeightSource.LEDGER_EMPTY
    return latest, WeightSource.LEDGER


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    artifacts_dirs, fixtures, ledger_path, report_path = paths_from(args)
    files, source = discover_artifacts(artifacts_dirs, fixtures)
    weights, weight_source = ledger_weights(ledger_path)
    results = []
    names: list[str] = []
    for path in files:
        artifact = load_artifact(path)
        names = sorted(artifact[JUDGE_SCORES_KEY])
        judge_weights = [weights.get(name, UNIFORM_WEIGHT) for name in names]
        scores = [float(artifact[JUDGE_SCORES_KEY][name]) for name in names]
        panel = pool_log_odds(scores, judge_weights)
        results.append(
            {
                "artifact_id": artifact.get(ARTIFACT_ID_KEY, path.stem),
                "source_file": source + path.name,
                "judges": {n: artifact[JUDGE_SCORES_KEY][n] for n in names},
                "weights": dict(zip(names, judge_weights, strict=False)),
                "pooled_score": panel.score,
                "decision": panel.decision,
                "n_judges": panel.n_judges,
            }
        )
        print(
            f"{results[-1]['artifact_id']}: pooled={panel.score:.4f} "
            f"decision={panel.decision} judges={panel.n_judges}"
        )
    report = {
        "panel": "judge.panel (independent blind judges, log-odds pooling)",
        "judge_panel_enabled": True,
        "artifact_source": source,
        "weights_source": weight_source.value,
        "ledger": ledger_path.as_posix(),
        "weights": weights or {name: UNIFORM_WEIGHT for name in names},
        "artifacts": results,
        "credits_spent": 0,
        "credits_confirmation": "no LLM calls or network requests; zero credits spent",
    }
    report_path.parent.mkdir(parents=True, exist_ok=True)
    report_path.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    print(f"report written to {report_path.as_posix()}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

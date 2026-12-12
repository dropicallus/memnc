"""Run the E6 score panel over stored artifacts — offline, zero credits.

The score panel (roadmap E6) combines independent blind judges via weighted
log-odds pooling. This driver is a deterministic, dependency-free runner:
it loads stored judge artifacts, pools their per-judge scores with the
ledger-derived judge weights, prints the pooled scores, and writes a JSON
report. It makes no LLM calls and spends no credits.

Usage:
    python scripts/run_judge_panel.py

Inputs (first directory that exists and holds ``*.json`` wins):
    1. artifacts/                      stored bench artifacts
    2. data/bench/artifacts/           bench storage directory
    3. tests/fixtures/judge_panel/     fallback: three small fixture artifacts

Each artifact is a JSON object:
    {"artifact_id": str, "prompt": str, "response": str,
     "judge_scores": {"judge_a": 0.8, "judge_b": 0.6, ...}}

The ``judge.panel`` feature flag is enabled for this run (the environment
variable ``JUDGE_PANEL=1`` is set before the config module is imported).

Ledger weights: judge weights are read from the impact ledger at
``data/ledger/snapshots.jsonl`` — the most recent snapshot line carrying a
``judge_weights`` mapping (judge name -> weight). If the ledger is missing
or empty, uniform weights (1.0) are used and the report records that.

Outputs:
    * stdout: one line of per-artifact pooled scores
    * reports/judge_panel_run.json: per-artifact pooled scores, the
      ledger-derived weights (or the uniform fallback), and
      ``"credits_spent": 0`` confirming no credits were spent.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

# Enable the E6 judge panel feature flag before anything reads the config.
os.environ.setdefault("JUDGE_PANEL", "1")

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from memnc.judge_panel import pool_log_odds  # noqa: E402

ARTIFACT_DIRS = [ROOT / "artifacts", ROOT / "data" / "bench" / "artifacts"]
FIXTURE_DIR = ROOT / "tests" / "fixtures" / "judge_panel"
LEDGER_SNAPSHOTS = ROOT / "data" / "ledger" / "snapshots.jsonl"
REPORT_PATH = ROOT / "reports" / "judge_panel_run.json"


def discover_artifacts() -> tuple[list[Path], str]:
    """Return (artifact files, source label), falling back to fixtures."""
    for directory in ARTIFACT_DIRS:
        files = sorted(directory.glob("*.json")) if directory.is_dir() else []
        if files:
            return files, directory.relative_to(ROOT).as_posix() + "/"
    files = sorted(FIXTURE_DIR.glob("*.json"))
    if not files:
        raise SystemExit(f"no artifacts found and fixtures missing in {FIXTURE_DIR}")
    return files, FIXTURE_DIR.relative_to(ROOT).as_posix() + "/"


def load_artifact(path: Path) -> dict:
    data = json.loads(path.read_text(encoding="utf-8"))
    scores = data.get("judge_scores")
    if not isinstance(scores, dict) or not scores:
        raise SystemExit(f"artifact {path.name} has no judge_scores mapping")
    return data


def ledger_weights() -> tuple[dict[str, float], str]:
    """Most recent judge_weights from the ledger, else uniform (1.0)."""
    if not LEDGER_SNAPSHOTS.exists():
        return {}, "ledger empty/missing -> uniform weights 1.0"
    latest: dict[str, float] | None = None
    for line in LEDGER_SNAPSHOTS.read_text(encoding="utf-8").splitlines():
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
        return {}, "ledger has no judge_weights entries -> uniform weights 1.0"
    return latest, f"ledger weights from {LEDGER_SNAPSHOTS.relative_to(ROOT).as_posix()}"


def main() -> int:
    files, source = discover_artifacts()
    weights, weight_note = ledger_weights()
    results = []
    for path in files:
        artifact = load_artifact(path)
        names = sorted(artifact["judge_scores"])
        judge_weights = [weights.get(name, 1.0) for name in names]
        scores = [float(artifact["judge_scores"][name]) for name in names]
        panel = pool_log_odds(scores, judge_weights)
        results.append(
            {
                "artifact_id": artifact.get("artifact_id", path.stem),
                "source_file": source + path.name,
                "judges": {n: artifact["judge_scores"][n] for n in names},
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
        "weights": weights or {name: 1.0 for name in names},
        "weights_note": weight_note,
        "artifacts": results,
        "credits_spent": 0,
        "credits_confirmation": "no LLM calls or network requests; zero credits spent",
    }
    REPORT_PATH.parent.mkdir(parents=True, exist_ok=True)
    REPORT_PATH.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    print(f"report written to {REPORT_PATH.relative_to(ROOT).as_posix()}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

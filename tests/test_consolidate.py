"""Tests for the consolidation step: core function and CLI subcommand."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

from memnc.consolidate import SUMMARY_JSON, SUMMARY_MD, consolidate_runs

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

BATCH = [
    {"run_id": "r1", "branch": "task/r1", "status": "done",
     "diff_stat": " a.py | 2 ++"},
    {"run_id": "r2", "branch": "task/r2", "status": "done",
     "diff_stat": " b.py | 3 +++"},
]


def test_consolidate_runs_writes_artifacts(tmp_path):
    out = tmp_path / "out"
    result = consolidate_runs(BATCH, out_dir=out)
    assert result["run_count"] == 2
    assert result["verdict"] == "ready_for_review"
    assert result["ok"] is True
    assert result["squashed_branch"].startswith("consolidate/")
    assert {r["run_id"] for r in result["runs"]} == {"r1", "r2"}
    summary = json.loads((out / SUMMARY_JSON).read_text())
    assert summary["run_count"] == 2
    assert (out / SUMMARY_MD).read_text().startswith("# Consolidation summary")
    assert result["artifacts"]["summary_json"] == str(out / SUMMARY_JSON)


def test_consolidate_runs_dry_run_writes_nothing(tmp_path):
    out = tmp_path / "out"
    result = consolidate_runs(BATCH, dry_run=True, out_dir=out)
    assert result["dry_run"] is True
    assert result["artifacts"] == {}
    assert not out.exists()


def test_consolidate_runs_flags_conflicts(tmp_path):
    batch = [dict(BATCH[0]), {**BATCH[1], "status": "conflict", "conflicts": True}]
    result = consolidate_runs(batch, out_dir=tmp_path / "o")
    assert result["verdict"] == "ready_with_exceptions"


def test_consolidate_cli_subcommand(tmp_path, capsys):
    import meshctl

    runs_file = tmp_path / "runs.json"
    runs_file.write_text(json.dumps(BATCH))
    out = tmp_path / "out"
    rc = meshctl.main([
        "consolidate", "--runs", str(runs_file), "--out-dir", str(out),
    ])
    assert rc == 0
    printed = json.loads(capsys.readouterr().out)
    assert printed["run_count"] == 2
    assert (out / SUMMARY_JSON).exists()


def test_consolidate_cli_registered():
    import meshctl

    parser = meshctl.build_parser()
    args = parser.parse_args([
        "consolidate", "--runs", "x.json", "--dry-run",
    ])
    assert args.command == "consolidate"
    assert args.dry_run is True


def test_consolidate_cli_dry_run(tmp_path, capsys):
    import meshctl

    runs_file = tmp_path / "runs.json"
    runs_file.write_text(json.dumps(BATCH))
    rc = meshctl.main([
        "consolidate", "--runs", str(runs_file), "--dry-run",
    ])
    assert rc == 0
    printed = json.loads(capsys.readouterr().out)
    assert printed["dry_run"] is True
    assert printed["artifacts"] == {}

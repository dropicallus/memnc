"""Backlog prompts must resolve \u00a7refs across the split roadmap files.

2026-12-11: task 1a26734f1c39 (T3.8) sat in WAIT_INPUT because the prompt
referenced \u00a714.15.9, whose body had moved from docs/roadmap.md into
docs/log/roadmap-log.md during the 2026-11-28 split. The resolver only read
the plan file and produced no context at all.
"""

from pathlib import Path

from memnc import board, cli

PLAN = """# Plan

## E3 Swarm

| T3.8 | Swarm-vs-single benchmark | \u00a714.15.9 |
"""

LOG = """# Log

#### 14.15.9 Slice: swarm-vs-single benchmark

Goal: measure whether the mesh beats a single model.

#### 14.15.10 Slice: pheromone routing

Goal: other slice that must not leak in.
"""


def _write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _tree(tmp_path: Path, *, log: str | None = LOG, archive: str | None = None) -> Path:
    roadmap = _write(tmp_path / "docs" / "roadmap.md", PLAN)
    if log is not None:
        _write(tmp_path / "docs" / "log" / "roadmap-log.md", log)
    if archive is not None:
        _write(
            tmp_path / "docs" / "log" / "_archive" / "roadmap-full-20261128.md",
            archive,
        )
    return roadmap


def test_section_moved_to_log_still_resolves(tmp_path, monkeypatch):
    monkeypatch.setattr(board, "ROADMAP", _tree(tmp_path))

    ctx = cli._roadmap_context("[T3.8] Kontext laut Roadmap: \u00a714.15.9")

    assert "docs/log/roadmap-log.md \u00a714.15.9" in ctx
    assert "Goal: measure whether the mesh beats a single model." in ctx
    # the next heading of the same level ends the section
    assert "other slice" not in ctx


def test_plan_file_wins_when_it_has_the_section(tmp_path, monkeypatch):
    roadmap = _tree(tmp_path, log=None)
    _write(
        roadmap,
        PLAN + "\n### 14.15.9 Plan copy\n\nPlan body wins.\n",
    )
    monkeypatch.setattr(board, "ROADMAP", roadmap)

    ctx = cli._roadmap_context("\u00a714.15.9")

    assert "docs/roadmap.md \u00a714.15.9" in ctx
    assert "Plan body wins." in ctx


def test_archive_is_the_last_fallback(tmp_path, monkeypatch):
    monkeypatch.setattr(
        board,
        "ROADMAP",
        _tree(
            tmp_path,
            log="# Log\n\n## Something else\n\ntext\n",
            archive="# Full\n\n#### 14.15.9 Slice: archived\n\nArchived body.\n",
        ),
    )

    ctx = cli._roadmap_context("\u00a714.15.9")

    assert "_archive/roadmap-full-20261128.md \u00a714.15.9" in ctx
    assert "Archived body." in ctx


def test_unknown_or_missing_files_yield_empty_context(tmp_path, monkeypatch):
    monkeypatch.setattr(board, "ROADMAP", _tree(tmp_path, log=None))

    assert cli._roadmap_context("\u00a714.15.9") == ""
    assert cli._roadmap_context("kein Abschnitt") == ""

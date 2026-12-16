from __future__ import annotations

import pytest

from memnc import projects


def test_missing_registry_is_the_implicit_memnc_project(tmp_path):
    loaded = projects.load(tmp_path / "absent.toml")

    assert list(loaded) == ["memnc"]
    assert loaded["memnc"].roadmap == projects.DEFAULT_ROADMAP
    assert loaded["memnc"].kind == "code"
    assert loaded["memnc"].bucket == "memnc-backlog"
    assert loaded["memnc"].repo_root == projects.ROOT


def test_registry_expands_env_and_resolves_relative_paths(tmp_path, monkeypatch):
    monkeypatch.setenv("THETA_HOME", str(tmp_path / "theta"))
    (tmp_path / "theta").mkdir()
    (tmp_path / "theta" / "ROADMAP.md").write_text("# t\n", encoding="utf-8")
    registry = tmp_path / "projects.toml"
    registry.write_text(
        """
[projects.memnc]
roadmap = "docs/roadmap.md"
repo_root = "."
kind = "code"

[projects.theta]
roadmap = "${THETA_HOME}/ROADMAP.md"
kind = "research"
""",
        encoding="utf-8",
    )

    loaded = projects.load(registry)

    assert loaded["theta"].roadmap == tmp_path / "theta" / "ROADMAP.md"
    assert loaded["theta"].repo_root is None
    assert loaded["theta"].bucket == "memnc-backlog-theta"
    assert loaded["memnc"].repo_root == tmp_path
    assert projects.missing(loaded) == ["memnc"]


def test_code_project_without_repo_is_rejected(tmp_path):
    registry = tmp_path / "projects.toml"
    registry.write_text('[projects.x]\nroadmap = "r.md"\nkind = "code"\n', encoding="utf-8")

    with pytest.raises(ValueError, match="needs a repo_root"):
        projects.load(registry)


def test_unknown_kind_is_rejected(tmp_path):
    registry = tmp_path / "projects.toml"
    registry.write_text('[projects.x]\nroadmap = "r.md"\nkind = "magic"\n', encoding="utf-8")

    with pytest.raises(ValueError, match="kind must be one of"):
        projects.load(registry)


def test_research_rows_take_priority_from_phase_and_state_from_checkbox():
    text = """# Roadmap

### P0 — Setup

- [x] **TH-01 · ROCm environment** (S)
- [ ] **TH-02 · Smoke test** (S)

### P3 — Compression

- [ ] **TH-09 · Delta map** (M)

## Appendix

- [ ] **TH-99 · Not a task, outside a phase**
"""

    rows = projects.research_rows(text)

    assert [(r["id"], r["state"], r["priority"]) for r in rows] == [
        ("TH-01", "COMPLETED", "P0"),
        ("TH-02", "SUBMITTED", "P0"),
        ("TH-09", "SUBMITTED", "P2"),
    ]
    assert rows[2]["title"] == "Delta map"


def test_union_tags_every_row_with_its_project(tmp_path):
    code_roadmap = tmp_path / "code.md"
    code_roadmap.write_text(
        """## E1 — Plan

| ID | Task | State | Evidence |
|---|---|---|---|
| T1.1 | Code row | ☐ | **P1** · test |
""",
        encoding="utf-8",
    )
    research_roadmap = tmp_path / "research.md"
    research_roadmap.write_text("### P1 — Phase\n\n- [ ] **TH-02 · Research row** (S)\n", encoding="utf-8")
    loaded = {
        "memnc": projects.Project("memnc", code_roadmap, repo_root=tmp_path),
        "theta": projects.Project("theta", research_roadmap, kind="research"),
    }

    merged = projects.union(loaded)

    assert [r["project"] for r in merged] == ["memnc", "theta"]
    assert merged[0]["id"] == "T1.1"
    assert merged[1]["id"] == "TH-02"
    assert merged[1]["kind"] == "research"

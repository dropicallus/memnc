"""Project registry: one mesh, several projects, one board view.

A project is a roadmap plus the execution facts the mesh needs to route work:

* ``kind = "code"``      -- a git repository, executed in a worktree by a code harness.
* ``kind = "research"``  -- no repository; executed as runs that leave artifacts.

The registry lives in ``projects.toml`` at the repository root. Each project's own
roadmap keeps its own generated board block; :func:`union` is a read-only merge for
the operator view. Projects are never merged into one backlog bucket: a worker binds
one repository and claims from one bucket, so routing is per project, not per task.
"""

from __future__ import annotations

import os
import re
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
REGISTRY = ROOT / "projects.toml"
DEFAULT_ROADMAP = ROOT / "docs" / "roadmap.md"
KINDS = ("code", "research")
NAME = re.compile(r"^[a-z][a-z0-9_-]*$")

GLYPH_TO_STATE = {"☐": "SUBMITTED", "🟡": "WORKING", "✅": "COMPLETED", "🗑": "CANCELED", "⏸": "DEFERRED"}
RESEARCH_ROW = re.compile(r"^- \[(?P<mark>[ x])\] \*\*(?P<id>[A-Z][A-Z0-9]*-\d+) · (?P<title>.+?)\*\*(?P<rest>.*)$")
RESEARCH_PHASE = re.compile(r"^### P(?P<phase>\d+)\b")


@dataclass(frozen=True)
class Project:
    """A roadmap the mesh can feed, plus how its tasks are executed."""

    name: str
    roadmap: Path
    kind: str = "code"
    repo_root: Path | None = None
    bucket: str = ""
    workflow: tuple[str, ...] = field(default_factory=tuple)
    # Runner labels a claiming node must advertise (TaskNeeds.labels).
    # Empty = unconstrained, so enabling a project never deadlocks the mesh.
    labels: tuple[str, ...] = field(default_factory=tuple)

    def __post_init__(self) -> None:
        if self.kind not in KINDS:
            raise ValueError(f"project {self.name!r}: kind must be one of {', '.join(KINDS)}")
        if not NAME.match(self.name):
            raise ValueError(f"invalid project name {self.name!r}: lower-case, digits, '-' or '_'")
        if self.kind == "code" and self.repo_root is None:
            raise ValueError(f"project {self.name!r}: kind 'code' needs a repo_root")
        if self.bucket == "":
            suffix = "" if self.name == "memnc" else f"-{self.name}"
            object.__setattr__(self, "bucket", f"memnc-backlog{suffix}")


def _resolve(raw: str, base: Path) -> Path:
    """Expand ``$HOME``/``${VAR}`` and resolve relative paths against the repository root."""
    path = Path(os.path.expandvars(raw)).expanduser()
    return path if path.is_absolute() else (base / path).resolve()


def load(path: Path | None = None) -> dict[str, Project]:
    """Read the registry. A missing file yields the single implicit ``memnc`` project."""
    path = Path(path or REGISTRY)
    if not path.exists():
        return {"memnc": Project("memnc", DEFAULT_ROADMAP, repo_root=ROOT)}
    data = tomllib.loads(path.read_text(encoding="utf-8"))
    table = data.get("projects")
    if not isinstance(table, dict) or not table:
        raise ValueError(f"{path}: expected a [projects.<name>] table")
    base = path.parent
    out: dict[str, Project] = {}
    for name, entry in table.items():
        if not isinstance(entry, dict):
            raise ValueError(f"{path}: project {name!r} must be a table")
        roadmap = entry.get("roadmap")
        if not roadmap:
            raise ValueError(f"{path}: project {name!r} needs a roadmap")
        labels = entry.get("labels", [])
        if isinstance(labels, str):
            labels = labels.replace(",", " ").split()
        if not isinstance(labels, list) or not all(isinstance(x, str) for x in labels):
            raise ValueError(f"{path}: project {name!r}: labels must be a list of strings")
        workflow = entry.get("workflow", [])
        if isinstance(workflow, str):
            workflow = [workflow]
        out[name] = Project(
            name=name,
            roadmap=_resolve(str(roadmap), base),
            kind=str(entry.get("kind", "code")),
            repo_root=_resolve(str(entry["repo_root"]), base) if entry.get("repo_root") else None,
            bucket=str(entry.get("bucket", "")),
            workflow=tuple(str(step) for step in workflow),
            labels=tuple(str(x) for x in labels),
        )
    return out


def research_rows(text: str) -> list[dict]:
    """Checkbox rows of a research roadmap: ``- [ ] **TH-01 · Title** (S)``.

    Priority comes from the enclosing ``### P<n>`` phase: P0/P1 stay as they are,
    every later phase is P2. A ticked box is COMPLETED, everything else SUBMITTED.
    """
    rows: list[dict] = []
    phase: int | None = None
    for line in text.splitlines():
        heading = RESEARCH_PHASE.match(line)
        if heading:
            phase = int(heading.group("phase"))
            continue
        if line.startswith("## "):
            phase = None
            continue
        match = RESEARCH_ROW.match(line)
        if not match or phase is None:
            continue
        priority = f"P{min(phase, 2)}"
        rows.append(
            {
                "id": match.group("id"),
                "title": match.group("title").replace("`", "").strip(),
                "state": "COMPLETED" if match.group("mark") == "x" else "SUBMITTED",
                "priority": priority,
                "evidence": match.group("rest").strip(),
            }
        )
    return rows


def rows(project: Project) -> list[dict]:
    """Every task row of one project, in document order."""
    text = project.roadmap.read_text(encoding="utf-8")
    if project.kind == "research":
        return research_rows(text)
    from .board import rows as board_rows  # local import keeps board.py independent

    return board_rows(text)


def union(projects: dict[str, Project] | None = None) -> list[dict]:
    """Read-only merge of every project's rows, each carrying its project name."""
    projects = projects or load()
    merged: list[dict] = []
    for project in projects.values():
        for row in rows(project):
            merged.append({**row, "project": project.name, "kind": project.kind})
    return merged


def missing(projects: dict[str, Project] | None = None) -> list[str]:
    """Projects whose roadmap file does not exist yet (reported, never fatal)."""
    projects = projects or load()
    return [name for name, project in projects.items() if not project.roadmap.exists()]

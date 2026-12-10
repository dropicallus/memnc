"""Workspace-state helpers shared by harnesses and their callers.

The harness contract is workspace state: after ``run`` the git diff of the
workspace IS the change. These helpers turn that state into file artifacts
for the ResultPayload contract.
"""

from __future__ import annotations

import asyncio
import os
from pathlib import Path

_GIT_TIMEOUT_S = 30


def _is_git_repo(workspace: Path) -> bool:
    return (workspace / ".git").exists()


def _git_env() -> dict[str, str]:
    """Environment for git subprocesses: drop the caller's repo context.

    When memnc itself runs from a git hook (``git commit``) the environment
    carries ``GIT_DIR``/``GIT_INDEX_FILE``/``GIT_WORK_TREE`` pointing at the
    *outer* repository. Inheriting those makes every ``git`` call in a task
    workspace inspect the wrong repo and report "nothing changed".
    """
    inherited = {
        "GIT_DIR",
        "GIT_WORK_TREE",
        "GIT_INDEX_FILE",
        "GIT_OBJECT_DIRECTORY",
        "GIT_ALTERNATE_OBJECT_DIRECTORIES",
        "GIT_COMMON_DIR",
        "GIT_PREFIX",
    }
    return {k: v for k, v in os.environ.items() if k not in inherited}


async def _git(*args: str, cwd: Path) -> str:
    proc = await asyncio.create_subprocess_exec(
        "git",
        *args,
        cwd=str(cwd),
        env=_git_env(),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
    )
    stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=_GIT_TIMEOUT_S)
    return stdout.decode(errors="replace")


async def _changed_names(workspace: Path) -> list[str]:
    """Files that differ from HEAD: staged, unstaged and untracked.

    ``git add -N`` makes untracked files visible to ``git diff``. A concurrent
    ``index.lock`` (git hooks, parallel test runs) can make that fail, so an
    empty/failed diff falls back to ``git status --porcelain`` instead of
    reporting "nothing changed" and tripping the artifact gate.
    """
    for _attempt in range(2):
        try:
            await _git("add", "-N", ".", cwd=workspace)
            diff = await _git("diff", "--name-only", cwd=workspace)
        except (TimeoutError, FileNotFoundError, OSError):
            diff = ""
        if diff.strip():
            return [line.strip() for line in diff.splitlines() if line.strip()]
        try:
            status = await _git("status", "--porcelain", "-uall", cwd=workspace)
        except (TimeoutError, FileNotFoundError, OSError):
            return []
        found: list[str] = []
        for line in status.splitlines():
            entry = line[3:].strip()
            if " -> " in entry:
                entry = entry.split(" -> ", 1)[1]
            if entry:
                found.append(entry.strip('"'))
        return found
    return []


async def changed_file_contents(
    workspace: Path, max_bytes: int = 1_000_000
) -> dict[str, str]:
    """Read the current content of every file changed in ``workspace``.

    ``git add -N .`` marks untracked files intent-to-add so ``git diff``
    reports them; it stages nothing. Deleted files are skipped (FileArtifact
    cannot express deletions) and files larger than ``max_bytes`` are
    truncated. Returns {} when the workspace is not a git repo.
    """
    if not _is_git_repo(workspace):
        return {}
    names = await _changed_names(workspace)
    changed: dict[str, str] = {}
    for rel in names:
        if not rel or ".." in rel or rel.startswith("/"):
            continue
        path = workspace / rel
        try:
            if not path.is_file():
                continue
            data = path.read_bytes()[:max_bytes]
        except OSError:
            continue
        changed[rel] = data.decode(errors="replace")
    return changed


def workspace_listing(root: Path, limit: int = 25) -> str | None:
    """15.4.3 workspace continuity: top-level listing for retry dispatch.

    Returns None when the root does not exist or is empty (nothing for a
    retrying planner/coder to know about). Otherwise a short deterministic
    listing: directories suffixed with ``/``, sorted, capped at ``limit``
    entries with a remaining-count note. File names only — no sizes or
    contents, so the note stays small enough for a dispatch payload.
    """
    if not root.exists():
        return None
    try:
        entries = sorted(p.name + ("/" if p.is_dir() else "") for p in root.iterdir())
    except OSError:
        return None
    if not entries:
        return None
    shown = entries[:limit]
    lines = list(shown)
    if len(entries) > limit:
        lines.append(f"... and {len(entries) - limit} more")
    return "\n".join(lines)


async def workspace_diff(workspace: Path) -> str:
    """The git diff of ``workspace`` including untracked files ('' if not a repo)."""
    if not _is_git_repo(workspace):
        return ""
    try:
        await _git("add", "-N", ".", cwd=workspace)
        return await _git("diff", cwd=workspace)
    except (TimeoutError, FileNotFoundError, OSError):
        return ""


async def head_commit(workspace: Path) -> str | None:
    """Current HEAD of ``workspace`` — the base a harness run must diff against."""
    if not _is_git_repo(workspace):
        return None
    try:
        out = await _git("rev-parse", "HEAD", cwd=workspace)
    except (TimeoutError, FileNotFoundError, OSError):
        return None
    return out.strip() or None


# Generated while a harness runs (pytest, coverage, bytecode); never artifacts.
_ARTIFACT_NOISE = {
    ".coverage",
    ".pytest_cache",
    "htmlcov",
    "coverage.xml",
    ".mypy_cache",
    ".ruff_cache",
}


def _is_artifact_path(rel: str) -> bool:
    parts = rel.split("/")
    if any(part in IGNORED_DIRS or part in _ARTIFACT_NOISE for part in parts):
        return False
    return bool(rel.strip()) and ".." not in rel and not rel.startswith("/")


async def workspace_changes(
    workspace: Path, base: str | None, max_bytes: int = 1_000_000
) -> tuple[str, dict[str, str]]:
    """Diff and changed-file contents of ``workspace`` relative to ``base``.

    A harness that commits its work (pi does) leaves a clean working tree, so a
    plain ``git diff`` reports nothing. Diffing against the commit HEAD pointed
    at before the run covers commits AND uncommitted edits AND untracked files.
    """
    if base is None or not _is_git_repo(workspace):
        return "", {}
    try:
        # Stage everything so untracked files show up in the tree diff; the
        # workspace is ephemeral, so staging costs nothing.
        await _git("add", "-A", ".", cwd=workspace)
        diff = await _git("diff", base, cwd=workspace)
        names = await _git("diff", "--name-only", base, cwd=workspace)
    except (TimeoutError, FileNotFoundError, OSError):
        return "", {}
    rows = [line.strip() for line in names.splitlines() if line.strip()]
    if not rows:
        # No commit and no staged edit seen from ``base``: fall back to the
        # working tree so a plain (non-committing) harness still ships files.
        rows = await _changed_names(workspace)
    changed: dict[str, str] = {}
    for rel in rows:
        if not _is_artifact_path(rel):
            continue
        try:
            path = workspace / rel
            if not path.is_file():
                continue
            changed[rel] = path.read_bytes()[:max_bytes].decode(errors="replace")
        except OSError:
            continue
    return diff, changed


# --- filesystem snapshots -------------------------------------------------
# Git is not available (and usually not correct) inside the worker containers:
# the image ships no git, and /workspace often sits INSIDE a larger repo, so a
# git diff there would report the repo's source edits, not the coder's work.
# Harnesses therefore take a plain path -> (size, mtime) snapshot before the
# run and treat any new or touched file as the product of that run.

IGNORED_DIRS = {
    ".git",
    ".hg",
    ".svn",
    ".venv",
    "venv",
    "node_modules",
    "__pycache__",
    "ai_models",
}


def snapshot_tree(root: Path, limit: int = 50_000) -> dict[str, tuple[int, int]]:
    """Map every regular file under ``root`` to (size, mtime_ns).

    Directories in IGNORED_DIRS are pruned (model blobs and VCS internals are
    never coder artifacts and would dominate the walk). Capped at ``limit``
    entries so a pathological workspace cannot stall a run.
    """
    snap: dict[str, tuple[int, int]] = {}
    if not root.is_dir():
        return snap
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in IGNORED_DIRS]
        for name in filenames:
            path = Path(dirpath) / name
            try:
                st = path.stat()
            except OSError:
                continue
            snap[str(path.relative_to(root))] = (st.st_size, st.st_mtime_ns)
            if len(snap) >= limit:
                return snap
    return snap


def compare_trees(
    root: Path, before: dict[str, tuple[int, int]], max_bytes: int = 1_000_000
) -> dict[str, str]:
    """Read every file that is new or changed relative to ``before``.

    Binary files (NUL byte in the first 8 KiB) and files above ``max_bytes``
    are skipped: FileArtifact carries text. Deletions cannot be expressed and
    are ignored.
    """
    after = snapshot_tree(root)
    changed: dict[str, str] = {}
    for rel, (size, mtime) in after.items():
        if before.get(rel) == (size, mtime):
            continue
        path = root / rel
        try:
            data = path.read_bytes()[: max_bytes + 1]
        except OSError:
            continue
        if len(data) > max_bytes or b"\x00" in data[:8192]:
            continue
        changed[rel] = data.decode(errors="replace")
    return changed

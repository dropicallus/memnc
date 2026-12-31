"""Branch-cap gate: limit parallel open ``mem-*`` task branches.

The mesh worker creates one ``mem-<task8>`` branch per task (see
:mod:`memnc.worktree`) and never merges them; ``close()`` keeps the branch.
Without a limit those branches accumulate (106 had accumulated).

This module provides the counting + gate decision + park/unpark primitives the
driver uses to enforce "finish what is open before starting something new".
All git operations are thin async wrappers so the logic stays unit-testable
against a scratch repository.

Deadlock-freedom
----------------
A cap that only *blocks* deadlocks when the drain side (consolidate -> PR ->
human merge) cannot run. Two escape hatches keep it alive:

1. **Escalation** — the gate never fails silently; the caller surfaces the
   blocked state to the operator (log + mesh event / Telegram).
2. **Auto-park** (opt-in, ``branch_auto_park``) — when enabled, the oldest
   open branches are renamed ``mem-X`` -> ``parked/mem-X`` once the cap is
   exceeded, dropping the count so forward motion resumes. Parking is a rename,
   never a delete: the work is recoverable via :func:`unpark_branch`.
"""

from __future__ import annotations

import asyncio
from pathlib import Path

# Branch prefix the worker creates per task. Kept in sync with worktree.py
# (``branch_name = f"mem-{task_id}"``).
MEM_BRANCH_PREFIX = "mem-"
# Prefix used when auto-parking a branch (rename, not delete).
PARK_PREFIX = "parked/"


async def _git(repo: Path, *args: str, check: bool = True) -> tuple[int, str, str]:
    """Run a git command in ``repo``; return ``(returncode, stdout, stderr)``.

    Raises ``RuntimeError`` on non-zero exit when ``check`` is true, so callers
    that expect success stay simple while probes (``merge-base``) can inspect
    the return code themselves.
    """
    proc = await asyncio.create_subprocess_exec(
        "git", "-C", str(repo), *args,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    out, err = await proc.communicate()
    rc = proc.returncode or 0
    so = out.decode(errors="replace")
    se = err.decode(errors="replace")
    if check and rc != 0:
        raise RuntimeError(f"git {' '.join(args)} failed: {se.strip()}")
    return rc, so, se


def resolve_repo(settings) -> Path | None:
    """Best-effort repo path for branch counting.

    Prefers the configured ``worktree_repo_root`` (the checkout the worker
    actually branches in); falls back to the current working directory's git
    top-level (the driver usually runs from the repo). Returns ``None`` when
    neither is a git checkout, so the caller skips the gate rather than
    guessing a path.
    """
    root = getattr(settings, "worktree_repo_root", None)
    candidates: list[Path] = []
    if root:
        candidates.append(Path(root))
    candidates.append(Path.cwd())
    for p in candidates:
        if (p / ".git").exists() or (p / ".git").is_file():
            return p
    # Last resort: ask git where the top level is (covers bare-ish layouts).
    return _sync_toplevel()


def _sync_toplevel() -> Path | None:
    """Synchronous ``git rev-parse --show-toplevel`` probe for the cwd."""
    import subprocess

    try:
        out = subprocess.run(
            ["git", "rev-parse", "--show-toplevel"],
            capture_output=True, text=True, timeout=5, check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if out.returncode != 0:
        return None
    p = Path(out.stdout.strip())
    if p.is_dir() and ((p / ".git").exists() or (p / ".git").is_file()):
        return p
    return None


async def _is_ancestor(repo: Path, branch: str, main_ref: str) -> bool:
    """True when ``branch`` is already merged into ``main_ref``."""
    rc, _, _ = await _git(
        repo, "merge-base", "--is-ancestor", branch, main_ref, check=False,
    )
    return rc == 0


async def list_open_mem_branches(repo: Path, main_ref: str = "main") -> list[str]:
    """Unmerged ``mem-*`` branches, oldest first.

    A branch is "open" when it is not an ancestor of ``main_ref`` (not yet
    merged/landed) and not already parked. Mirrors the candidate selection in
    ``scripts/mesh-consolidate.sh`` so the gate and the drain agree on what
    counts.
    """
    _, listing, _ = await _git(
        repo, "for-each-ref", "--sort=committerdate",
        "--format=%(refname:short)", f"refs/heads/{MEM_BRANCH_PREFIX}*",
    )
    candidates = [b for b in listing.splitlines() if b.strip()]
    open_branches: list[str] = []
    for b in candidates:
        if b.startswith(PARK_PREFIX):
            continue  # already parked -> out of the active set
        if await _is_ancestor(repo, b, main_ref):
            continue  # merged into main -> done
        open_branches.append(b)
    return open_branches


async def count_open_mem_branches(repo: Path, main_ref: str = "main") -> int:
    return len(await list_open_mem_branches(repo, main_ref))


def gate_blocks(count: int, cap: int) -> bool:
    """True when the cap is reached and new claims must stop.

    ``cap <= 0`` disables the gate entirely (no behaviour change).
    """
    if cap <= 0:
        return False
    return count >= cap


async def park_branch(repo: Path, branch: str) -> str:
    """Rename ``mem-X`` -> ``parked/mem-X`` (recoverable, never a delete).

    Returns the new branch name. Raises if the branch is not a task branch or
    is already parked.
    """
    if not branch.startswith(MEM_BRANCH_PREFIX):
        raise ValueError(f"refusing to park non-task branch: {branch}")
    if branch.startswith(PARK_PREFIX):
        return branch
    new = f"{PARK_PREFIX}{branch}"
    await _git(repo, "branch", "-m", branch, new)
    return new


async def unpark_branch(repo: Path, parked: str) -> str:
    """Reverse :func:`park_branch` (``parked/mem-X`` -> ``mem-X``)."""
    if not parked.startswith(PARK_PREFIX):
        raise ValueError(f"not a parked branch: {parked}")
    original = parked[len(PARK_PREFIX):]
    await _git(repo, "branch", "-m", parked, original)
    return original


async def auto_park_oldest(repo: Path, main_ref: str, n: int) -> list[str]:
    """Park the ``n`` oldest open branches (deadlock escape hatch).

    Only meaningful when ``branch_auto_park`` is enabled. Returns the parked
    branch names; the caller is responsible for escalating that this happened.
    """
    if n <= 0:
        return []
    open_branches = await list_open_mem_branches(repo, main_ref)
    parked: list[str] = []
    for branch in open_branches[:n]:  # oldest first
        parked.append(await park_branch(repo, branch))
    return parked
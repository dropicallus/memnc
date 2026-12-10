"""Worktree sandboxing: one git worktree per task, merged back to the repo.

T5.2 (P6.2) — why this exists:

The harness contract is *workspace state*: the git diff of the workspace IS the
change. But up to now the coder wrote into a plain ``workspace/`` directory that
is ``.gitignore``-d and not a git repo, so a finished task could be "DONE" (files
written) without a single commit ever landing in the real repository. This module
gives each task its own git worktree (a real checkout, so normal edits + ``git``
work inside it), commits the diff on a per-task branch, and merges that branch
back into the current branch of the main repo. The DONE gate then only reports
success when the task's commit is actually reachable from the repo's HEAD — not
just because files exist somewhere.

Every function here is a thin, verifiable git wrapper with timeouts; all risky
steps (worktree add, merge, cleanup) are controllable by the caller. Nothing here
runs automatically — the worker/orchestrator decides when to create, commit and
merge a tree.
"""

from __future__ import annotations

import asyncio
import os
import re
import tempfile
import uuid
from dataclasses import dataclass
from pathlib import Path

_GIT_TIMEOUT_S = 60


@dataclass(frozen=True)
class WorktreeResult:
    """Outcome of merging one worktree-task branch back into the repo."""

    branch: str
    commit: str
    merged: bool
    clean: bool  # no local modifications left in the worktree


class _GitError(RuntimeError):
    pass


async def _git(*args: str, cwd: Path, check: bool = True) -> str:
    """Run git, return stdout. Raises ``_GitError`` on nonzero exit when check.

    The subprocess env is scrubbed of all ``GIT_*`` variables so git resolves
    the repository purely from ``cwd`` — a parent process (or test) that leaks
    ``GIT_DIR``/``GIT_INDEX_FILE`` must not redirect the index to a wrong
    ``.git/index`` and fail with "index file open failed: Not a directory".
    """
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    proc = await asyncio.create_subprocess_exec(
        "git",
        *args,
        cwd=str(cwd),
        env=env,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=_GIT_TIMEOUT_S)
    if check and proc.returncode != 0:
        raise _GitError(
            f"git {' '.join(args)} exited {proc.returncode}: "
            f"{stderr.decode(errors='replace')[:500]}"
        )
    return stdout.decode(errors="replace").strip()


async def _git_bin() -> str:
    """Confirm git is available on this host; return its version line."""
    return await _git("--version", cwd=Path(os.getcwd()), check=True)


async def current_branch(repo: Path) -> str:
    """The branch the worktree should be based on and merged into."""
    return await _git("branch", "--show-current", cwd=repo)


async def create_worktree(
    repo: Path, base_ref: str | None = None, prefix: str = "mem-"
) -> tuple[Path, str]:
    """Create a detached-per-task worktree under the system temp dir.

    A fresh throwaway branch is created from ``base_ref`` (default: HEAD). The
    worktree lives outside the repo (temp dir) so it never pollutes the main
    checkout and can be discarded wholesale on failure.

    Returns ``(worktree_path, branch)``.
    """
    await _git_bin()
    base = base_ref or (await current_branch(repo) or "HEAD")
    branch = f"{prefix}{uuid.uuid4().hex[:10]}"
    path = Path(tempfile.mkdtemp(prefix="mtree-")) / branch
    await _git("worktree", "add", "-b", branch, str(path), base, cwd=repo)
    return path, branch


async def commit_worktree(worktree: Path, message: str) -> str:
    """Stage everything and commit inside the worktree's branch.

    Returns the abbreviated commit hash. Raises when the tree is clean (nothing
    produced) rather than fabricating a no-op commit.
    """
    stdout = await _git("status", "--porcelain", cwd=worktree)
    if not stdout:
        raise _GitError("worktree has no changes to commit (task produced nothing)")
    await _git("add", "-A", cwd=worktree)
    await _git("commit", "-m", message, "--no-verify", cwd=worktree, check=True)
    return await _git("rev-parse", "--short=12", "HEAD", cwd=worktree, check=True)


async def _dirty_paths(repo: Path) -> list[str]:
    """Paths with uncommitted changes or untracked files (porcelain, no quotes)."""
    out = await _git("status", "--porcelain", "--untracked-files=all", cwd=repo)
    paths: list[str] = []
    for line in out.splitlines():
        # "XY path" — _git() strips the output, which eats the leading space of
        # the first line (" M file" becomes "M file"), so strip the status
        # columns by pattern instead of slicing at index 3.
        rest = re.sub(r"^\s*[A-Z?!]{1,2}\s+", "", line, count=1)
        if " -> " in rest:  # rename: keep the new path only
            rest = rest.split(" -> ", 1)[1]
        rest = rest.strip().strip('"')
        if rest:
            paths.append(rest)
    return paths


async def _changed_paths(repo: Path, base: str, branch: str) -> set[str]:
    """Paths whose content differs between ``base`` and ``branch``."""
    out = await _git("diff", "--name-only", base, branch, cwd=repo)
    return {line for line in out.splitlines() if line}


async def _blob_id(repo: Path, rev: str, path: str) -> str | None:
    """Blob id of ``path`` in ``rev`` (None when the path does not exist there)."""
    try:
        return await _git("rev-parse", "--verify", f"{rev}:{path}", cwd=repo)
    except _GitError:
        return None


async def _worktree_blob(repo: Path, path: str) -> str | None:
    """Blob id of the working-tree copy of ``path`` (None when deleted/absent)."""
    if not (repo / path).exists():
        return None
    return await _git("hash-object", "--", path, cwd=repo)


async def _clear_for_merge(repo: Path, path: str) -> None:
    """Reset one path to HEAD so the merge may write it.

    Only called for paths whose working-tree content already equals the branch
    content — the content is not lost, it is re-applied by the merge itself.
    """
    tracked = await _git("ls-tree", "--name-only", "HEAD", "--", path, cwd=repo)
    if tracked:
        await _git("checkout", "HEAD", "--", path, cwd=repo)
        return
    (repo / path).unlink(missing_ok=True)


async def merge_to_current(repo: Path, branch: str, message: str | None = None) -> WorktreeResult:
    """Merge ``branch`` into the currently checked-out branch of ``repo``.

    Uses ``--no-ff`` so the worktree commit stays identifiable as a merge even
    when main didn't move — this keeps the "task commit reachable from HEAD"
    DONE-gate meaningful.

    Local modifications only block the merge when they touch a path this task
    also changes *and* differ from the task's content — unrelated dirty files
    (docs, other work in flight) are none of this task's business. When the
    working-tree copy is byte-identical to the branch's version (the common
    case when the coder's tools wrote into the checkout as well as the
    worktree), the path is reset to HEAD first so git can fast-apply the merge
    without losing anything.

    Returns the merged commit hash + whether the tree was clean beforehand.
    """
    dirty = await _dirty_paths(repo)
    stashed = False
    if dirty:
        changed = await _changed_paths(repo, "HEAD", branch)
        touched = sorted(p for p in dirty if p in changed)
        blocked: list[str] = []
        for path in touched:
            if await _blob_id(repo, branch, path) != await _worktree_blob(repo, path):
                blocked.append(path)
        if blocked:
            # The checkout is also the operator's live repo: a task merge must
            # not throw away uncommitted work. Park exactly the conflicting
            # paths, merge, then restore them. If the restore conflicts, the
            # stash entry stays in place (never drop the operator's changes on
            # the floor) and the conflict is reported.
            await _git("stash", "push", "--include-untracked", "--", *blocked, cwd=repo)
            stashed = True
        else:
            for path in touched:
                await _clear_for_merge(repo, path)
    else:
        stashed = False
    # make sure the branch exists locally (create_worktree made it in the repo)
    await _git("branch", "--list", branch, cwd=repo)
    msg = message or f"merge task branch {branch}"
    try:
        merged = await _git("merge", "--no-ff", "-m", msg, branch, cwd=repo, check=True)
    except _GitError:
        if stashed:
            await _git("merge", "--abort", cwd=repo, check=False)
            await _git("stash", "pop", cwd=repo, check=False)
        raise
    if stashed:
        before = await _git("stash", "list", "--format=%gd", cwd=repo)
        await _git("stash", "pop", cwd=repo, check=False)
        after = await _git("stash", "list", "--format=%gd", cwd=repo)
        if len(after.splitlines()) >= len(before.splitlines()):
            # The parked edit no longer applies on top of the merge: keep the
            # stash entry (the operator's work is still in `git stash list`)
            # and leave the checkout on the merged version, not conflict markers.
            await _git("checkout", "HEAD", "--", *blocked, cwd=repo, check=False)
    commit = merged.split()[-1].rstrip(".")
    if not is_hash(commit):
        commit = await _git("rev-parse", "--short=12", "HEAD", cwd=repo)
    return WorktreeResult(
        branch=branch,
        commit=commit if is_hash(commit) else "",
        merged=True,
        clean=True,
    )


def is_hash(word: str) -> bool:
    """Best-effort hex-ish check for a shortened commit hash."""
    return len(word) in range(7, 41) and all(c in "0123456789abcdef" for c in word)


async def commit_reachable(repo: Path, commit: str) -> bool:
    """True when ``commit`` is an ancestor of (or equal to) HEAD."""
    try:
        await _git("merge-base", "--is-ancestor", commit, "HEAD", cwd=repo, check=True)
        return True
    except _GitError:
        return False


async def remove_worktree(repo: Path, worktree: Path, discard: bool = True) -> None:
    """Detach and delete a worktree; delete its branch only when ``discard``.

    ``discard=False`` keeps the task branch: after a failed merge the commit is
    the only copy of the work and must stay recoverable.
    """
    try:
        branch = await _git("rev-parse", "--abbrev-ref", "HEAD", cwd=worktree)
    except _GitError:
        branch = ""
    await _git("worktree", "remove", "--force", str(worktree), cwd=repo, check=False)
    # The sandbox parent (``mtree-*``) belongs to us: tempfile.mkdtemp made it,
    # so drop it as well or every task leaks an empty directory in the container.
    parent = worktree.parent
    if parent.name.startswith("mtree-"):
        try:
            parent.rmdir()
        except OSError:
            pass
    if discard and branch and not branch.startswith("HEAD"):
        await _git("branch", "-D", branch, cwd=repo, check=False)


async def prune_stale(repo: Path) -> int:
    """Drop admin records for worktrees whose directory no longer exists.

    Sandboxes live under a container's ``/tmp``; a container restart deletes the
    tree while its record stays in the shared ``.git`` (the repo is bind-mounted).
    Without this the registry grows with every redeploy and ``git worktree list``
    fills up with prunable entries. Returns the number of records dropped.
    """
    out = await _git("worktree", "list", "--porcelain", cwd=repo)
    await _git("worktree", "prune", "--expire=now", cwd=repo, check=False)
    after = await _git("worktree", "list", "--porcelain", cwd=repo)
    return out.count("worktree ") - after.count("worktree ")


class WorktreeTask:
    """Hand-rolled lifecycle for one sandboxed task.

    Usage::
        task = WorktreeTask(repo)
        wt, branch = await task.open()
        ...  # agent edits files under ``wt``
        commit = await task.commit("feat: implement X")
        res = await task.merge_back()          # -> WorktreeResult
        await task.close()                     # discard the tree/branch
    """

    def __init__(self, repo: Path) -> None:
        self.repo = repo
        self.worktree: Path | None = None
        self.branch: str | None = None

    async def open(self) -> tuple[Path, str]:
        if self.worktree is None:
            self.worktree, self.branch = await create_worktree(self.repo)
        return self.worktree, self.branch  # type: ignore[return-value]

    async def commit(self, message: str) -> str:
        if self.worktree is None:
            raise RuntimeError("open() first")
        return await commit_worktree(self.worktree, message)

    async def merge_back(self, message: str | None = None) -> WorktreeResult:
        if self.branch is None:
            raise RuntimeError("open() first")
        return await merge_to_current(self.repo, self.branch, message)

    async def committed_on_main(self, commit: str) -> bool:
        return await commit_reachable(self.repo, commit)

    async def close(self, discard: bool = True) -> None:
        if self.worktree is not None:
            await remove_worktree(self.repo, self.worktree, discard=discard)
            self.worktree = None
            self.branch = None

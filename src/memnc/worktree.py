"""Worktree sandboxing: one git worktree per task, merged back to the repo.

Why this exists:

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

Deliberately no worktree/pygit library: GitPython and pygit2 wrap the same git
binary (or need a native libgit2 build) while adding a dependency and an extra
async bridge for calls that already have to be subprocesses with timeouts.
"""

from __future__ import annotations

import asyncio
import fcntl
import inspect
import logging
import os
import re
import shutil
import tempfile
import time
import uuid
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path

# Guard against a wedged git process, not a tuning knob: every call is a
# local plumbing command on a small tree, so hitting this means something is
# stuck and the step should fail visibly instead of parking the worker.
_GIT_TIMEOUT_S = 60
log = logging.getLogger(__name__)

# How long a merge waits for the single merge slot before giving up. A
# blocking flock would park every worker forever behind a hung process; a
# try-lock with backoff turns that into one visible, retryable failure.
DEFAULT_MERGE_LOCK_TIMEOUT_S = float(os.environ.get("MEMNC_MERGE_LOCK_TIMEOUT", "45"))

# Runs on the repository *after* the test merge is staged (index + worktree
# hold the would-be result) and *before* the merge commit is created. Returning
# False, or raising, aborts the merge and leaves main untouched.
MergeGate = Callable[[Path], Awaitable[bool] | bool]


@dataclass(frozen=True)
class WorktreeResult:
    """Outcome of merging one worktree-task branch back into the repo."""

    branch: str
    commit: str
    merged: bool
    clean: bool  # no local modifications left in the worktree


class WorktreeErrorCode(StrEnum):
    """Stable codes for the failures callers branch on."""

    NOTHING_COMMITTED = "WORKTREE_NOTHING_COMMITTED"
    NO_REPORTED_PATHS = "WORKTREE_NO_REPORTED_PATHS"
    NO_CHANGES_IN_REPORTED_PATHS = "WORKTREE_NO_CHANGES_IN_REPORTED_PATHS"


class _GitError(RuntimeError):
    pass


class NothingToCommit(_GitError):
    """The worktree is clean: the step produced no diff.

    Not automatically a failure: the work may already be on HEAD (a
    retried step whose earlier attempt merged) or the plan's acceptance
    criteria may already hold. The worker decides with evidence instead of
    turning every clean tree into a dead task.

    Carries a :class:`WorktreeErrorCode` so callers branch on the code and
    never on the wording of a message.
    """

    def __init__(self, code: WorktreeErrorCode, detail: str = "") -> None:
        self.code = code
        self.detail = detail
        super().__init__(f"{code}: {detail}" if detail else str(code))


class MergeLockTimeout(RuntimeError):
    """Another merge held the repository's merge slot for too long.

    Retryable: the work is intact, the task branch still holds the commit.
    """


class MergeGateFailed(RuntimeError):
    """The test merge produced a tree the gate rejected; main was left untouched."""

    def __init__(self, detail: str) -> None:
        super().__init__(f"merge gate rejected the merged tree: {detail}")
        self.detail = detail


async def git_common_dir(repo: Path) -> Path:
    """The repository's common git dir — the same path from every worktree.

    Inside a linked worktree ``.git`` is a *file* pointing at the main
    checkout's git dir, so a hand-built ``repo / ".git" / "x.lock"`` resolves
    to different files per worktree and excludes nothing. ``--git-common-dir``
    is the one path all worktrees of a repository share.
    """
    out = await _git("rev-parse", "--path-format=absolute", "--git-common-dir", cwd=repo)
    path = Path(out)
    if not path.is_absolute():
        path = (repo / path).resolve()
    return path


@asynccontextmanager
async def merge_lock(repo: Path, timeout: float | None = None):
    """Serialize merges into one repository, try-lock with backoff.

    Yields the lock file path. Raises ``MergeLockTimeout`` when the slot stays
    taken past ``timeout`` — never waits forever, so a dead holder costs one
    failed task instead of stalling the whole mesh.
    """
    limit = DEFAULT_MERGE_LOCK_TIMEOUT_S if timeout is None else timeout
    lock_path = await git_common_dir(repo) / "memnc-merge.lock"
    fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o644)
    acquired = False
    try:
        deadline = time.monotonic() + limit
        delay = 0.05
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                acquired = True
                break
            except BlockingIOError:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise MergeLockTimeout(
                        f"merge slot held for more than {limit:.0f}s ({lock_path})"
                    ) from None
                await asyncio.sleep(min(delay, remaining))
                delay = min(delay * 2, 1.0)
        # Holder pid for diagnostics only; the flock itself is the truth.
        os.ftruncate(fd, 0)
        os.lseek(fd, 0, os.SEEK_SET)
        os.write(fd, f"{os.getpid()}\n".encode())
        yield lock_path
    finally:
        if acquired:
            fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def shell_gate(command: str, timeout: float = 900.0) -> MergeGate:
    """Build a merge gate from a shell command run inside the merged checkout.

    Exit 0 = green. Anything else, or a timeout, aborts the merge. The command
    sees the staged merge in the working tree, so ``python -m pytest`` here
    tests the tree that would land, not the worker's older base.
    """

    async def gate(repo: Path) -> bool:
        env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        proc = await asyncio.create_subprocess_shell(
            command,
            cwd=str(repo),
            env=env,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
        )
        try:
            out, _ = await asyncio.wait_for(proc.communicate(), timeout=timeout)
        except TimeoutError:
            proc.kill()
            await proc.wait()
            raise MergeGateFailed(f"gate timed out after {timeout:.0f}s: {command}") from None
        if proc.returncode != 0:
            tail = out.decode(errors="replace").strip().splitlines()[-40:]
            raise MergeGateFailed(f"`{command}` exited {proc.returncode}:\n" + "\n".join(tail))
        return True

    return gate


def acceptance_gate(text: str) -> MergeGate | None:
    """Merge gate built from the planner's machine-checkable criteria.

    The planner sets ``acceptance`` per step before the work starts. Running
    exactly those checks on the merged tree (instead of hoping the coder read
    them) turns the plan into a contract: a step whose deliverable does not
    exist/satisfy its criteria never reaches the branch. Unparsable lines are
    ignored by the parser, so prose-only acceptance yields no gate.
    """
    from .acceptance import parse_criteria, run_acceptance

    criteria, _unparsed = parse_criteria(text or "")
    if not criteria:
        return None

    async def gate(repo: Path) -> bool:
        report = await run_acceptance(criteria, repo)
        if not report.all_passed:
            log = report.evidence
            raise MergeGateFailed(f"acceptance criteria failed:\n{log}")
        return True

    return gate


def merge_gate_from_env() -> MergeGate | None:
    """Merge gate configured for this deployment, or None.

    ``MEMNC_MERGE_GATE`` holds the shell command (e.g.
    ``.venv/bin/python -m pytest tests -q``); unset/``off`` disables gating.
    """
    raw = os.environ.get("MEMNC_MERGE_GATE", "").strip()
    if not raw or raw.lower() in {"0", "no", "false", "off"}:
        return None
    return shell_gate(raw)


_IDENTITY_ENV = (
    "GIT_AUTHOR_NAME",
    "GIT_AUTHOR_EMAIL",
    "GIT_COMMITTER_NAME",
    "GIT_COMMITTER_EMAIL",
)


def _git_env() -> dict[str, str]:
    """Env for a git subprocess: no repo redirection, but keep the identity.

    All ``GIT_*`` variables are dropped so git resolves the repository purely
    from ``cwd`` — a parent process leaking ``GIT_DIR``/``GIT_INDEX_FILE`` must
    not redirect the index to a wrong ``.git/index``. The four identity
    variables are the exception: the worker image sets them
    (``GIT_AUTHOR_NAME=memnc-bot``), and dropping them silently attributed every
    task commit to whatever ``user.name`` the checkout happened to carry.
    Committer identity is derived from the author one when only that is set,
    because git names the committer — and therefore the default author — from
    the process env.
    """
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_") or k in _IDENTITY_ENV}
    if "GIT_COMMITTER_NAME" not in env and "GIT_AUTHOR_NAME" in env:
        env["GIT_COMMITTER_NAME"] = env["GIT_AUTHOR_NAME"]
    if "GIT_COMMITTER_EMAIL" not in env and "GIT_AUTHOR_EMAIL" in env:
        env["GIT_COMMITTER_EMAIL"] = env["GIT_AUTHOR_EMAIL"]
    return env


async def _git(*args: str, cwd: Path, check: bool = True) -> str:
    """Run git, return stdout. Raises ``_GitError`` on nonzero exit when check.

    See ``_git_env`` for what survives the env scrub.
    """
    env = _git_env()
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


def _temp_parent(root: Path | None) -> Path:
    """Parent directory for a new worktree, honouring the configured root."""
    if root is None:
        return Path(tempfile.mkdtemp(prefix="mtree-"))
    root.mkdir(parents=True, exist_ok=True)
    return Path(tempfile.mkdtemp(prefix="mtree-", dir=root))


async def create_worktree(
    repo: Path,
    base_ref: str | None = None,
    prefix: str = "mem-",
    branch: str | None = None,
    root: Path | None = None,
) -> tuple[Path, str]:
    """Create a worktree on a per-task branch outside the repository.

    ``root`` (``settings.worktree_root`` in the worker) decides where the tree
    lives; without it the system temp dir is used. Either way the tree sits
    outside the checkout, so it never pollutes it and can be discarded
    wholesale. ``branch`` names the branch
    explicitly, which is how one task keeps a single branch across its steps;
    without it a throwaway name is generated.

    ``root`` is the parent directory for the checkout (``settings.worktree_root``);
    without it the tree lands in the system temp dir.

    Returns ``(worktree_path, branch)``.
    """
    await _git_bin()
    base = base_ref or (await current_branch(repo) or "HEAD")
    branch = branch or f"{prefix}{uuid.uuid4().hex[:10]}"
    path = _temp_parent(root) / branch
    # A sibling container that died mid-task leaves an admin record for a
    # directory only it could see; ``worktree add`` then refuses the branch as
    # "already used by worktree". Records are shared through the bind-mounted
    # .git, so prune at every add instead of only at worker start.
    await _git("worktree", "prune", "--expire=now", cwd=repo, check=False)
    await _git("worktree", "add", "-b", branch, str(path), base, cwd=repo)
    return path, branch


async def attach_worktree(repo: Path, branch: str) -> Path | None:
    """The worktree already checked out on ``branch``, or None."""
    out = await _git("worktree", "list", "--porcelain", cwd=repo, check=False)
    path: str | None = None
    for line in out.splitlines():
        if line.startswith("worktree "):
            path = line[len("worktree ") :]
        elif line.startswith("branch ") and path:
            if line[len("branch ") :] == f"refs/heads/{branch}" and Path(path).is_dir():
                return Path(path)
            path = None
    return None


async def branch_exists(repo: Path, branch: str) -> bool:
    out = await _git("rev-parse", "--verify", "--quiet", f"refs/heads/{branch}", cwd=repo, check=False)
    return bool(out.strip())


async def commit_on_branch(repo: Path, branch: str, commit: str) -> bool:
    """True when ``commit`` is an ancestor of ``branch``."""
    out = await _git("branch", "--contains", commit, "--format=%(refname:short)", cwd=repo, check=False)
    return branch in out.split()



async def commit_worktree(
    worktree: Path, message: str, paths: list[str] | None = None
) -> str:
    """Stage the task's own files and commit inside the worktree's branch.

    ``paths`` restricts the commit to what the harness reported as its work.
    Without that restriction ``git add -A`` sweeps every dirty or untracked
    file in the tree into the task commit, so foreign or stale content rides
    along into ``main`` under the harness' message.

    Returns the abbreviated commit hash. Raises ``NothingToCommit`` when the
    tree is clean (nothing produced) rather than fabricating a no-op commit;
    the caller decides whether the clean tree is a satisfied step or a failure.
    """
    stdout = await _git("status", "--porcelain", cwd=worktree)
    if not stdout:
        raise NothingToCommit(
            WorktreeErrorCode.NOTHING_COMMITTED, "no changes in the worktree"
        )
    if paths is None:
        await _git("add", "-A", cwd=worktree)
        await _git("commit", "-m", message, "--no-verify", cwd=worktree, check=True)
    else:
        root = Path(worktree).resolve()
        allowed: list[str] = []
        for raw in paths:
            p = Path(raw)
            if p.is_absolute():
                try:
                    p = p.resolve().relative_to(root)
                except ValueError:
                    continue
            rel = str(p)
            if rel and rel not in allowed:
                allowed.append(rel)
        if not allowed:
            # Every path the harness named lies outside this worktree, so there is
            # nothing this task may commit: fail instead of committing the tree.
            raise NothingToCommit(
                WorktreeErrorCode.NO_REPORTED_PATHS, "all reported paths outside the worktree"
            )
        await _git("add", "-A", "--", *allowed, cwd=worktree)
        staged = await _git("diff", "--cached", "--name-only", "--", *allowed, cwd=worktree)
        if not staged:
            raise NothingToCommit(
                WorktreeErrorCode.NO_CHANGES_IN_REPORTED_PATHS, "no diff in the reported files"
            )
        # Everything else stays uncommitted: it is not this task's work and
        # must not reach main under the harness' commit message.
        extra = await _git("status", "--porcelain", cwd=worktree)
        if extra:
            log.warning(
                "worktree has changes outside the reported files",
                extra={"worktree": str(worktree), "uncommitted": extra[:1500]},
            )
        await _git(
            "commit", "-m", message, "--no-verify", "--", *allowed,
            cwd=worktree, check=True,
        )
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


async def _has_merge_head(repo: Path) -> bool:
    """True when a merge is staged and still needs its merge commit."""
    try:
        await _git("rev-parse", "--verify", "--quiet", "MERGE_HEAD", cwd=repo)
        return True
    except _GitError:
        return False


async def _restore_stash(repo: Path, stashed: bool, blocked: list[str]) -> None:
    if not stashed:
        return
    before = await _git("stash", "list", "--format=%gd", cwd=repo)
    await _git("stash", "pop", cwd=repo, check=False)
    after = await _git("stash", "list", "--format=%gd", cwd=repo)
    if len(after.splitlines()) >= len(before.splitlines()):
        # The parked edit no longer applies on top of the merge: keep the
        # stash entry (the operator's work is still in `git stash list`)
        # and leave the checkout on the merged version, not conflict markers.
        await _git("checkout", "HEAD", "--", *blocked, cwd=repo, check=False)


async def merge_to_current(
    repo: Path,
    branch: str,
    message: str | None = None,
    gate: MergeGate | None = None,
    lock_timeout: float | None = None,
) -> WorktreeResult:
    """Merge ``branch`` into the currently checked-out branch of ``repo``.

    Serialized by ``merge_lock``: two workers finishing at the same time take
    turns instead of colliding in git's index.

    The merge is *staged* first (``--no-commit --no-ff``), so a ``gate`` can run
    against exactly the tree that would land — not the worker's stale checkout.
    A red gate runs ``merge --abort`` and raises ``MergeGateFailed``; ``main``
    never sees the commit. With no gate the staged merge is committed at once,
    which is behaviourally identical to the previous single ``git merge``.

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
    async with merge_lock(repo, lock_timeout):
        return await _merge_locked(repo, branch, message, gate)


async def _merge_locked(
    repo: Path, branch: str, message: str | None, gate: MergeGate | None
) -> WorktreeResult:
    dirty = await _dirty_paths(repo)
    stashed = False
    blocked: list[str] = []
    if dirty:
        changed = await _changed_paths(repo, "HEAD", branch)
        touched = sorted(p for p in dirty if p in changed)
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
    # make sure the branch exists locally (create_worktree made it in the repo)
    await _git("branch", "--list", branch, cwd=repo)
    msg = message or f"merge task branch {branch}"
    try:
        await _git("merge", "--no-commit", "--no-ff", "-m", msg, branch, cwd=repo, check=True)
    except _GitError:
        # A conflict leaves the index half-merged; never leave that behind.
        await _git("merge", "--abort", cwd=repo, check=False)
        await _restore_stash(repo, stashed, blocked)
        raise

    if not await _has_merge_head(repo):
        # Already contained: nothing was staged, so there is nothing to gate
        # and no commit to create.
        await _restore_stash(repo, stashed, blocked)
        head = await _git("rev-parse", "--short=12", "HEAD", cwd=repo)
        return WorktreeResult(branch=branch, commit=head, merged=True, clean=True)

    if gate is not None:
        detail = "gate returned false"
        try:
            result = gate(repo)
            if inspect.isawaitable(result):
                ok = bool(await result)
            else:
                ok = bool(result)
        except Exception as exc:  # a broken gate must not merge anything
            ok = False
            detail = f"{type(exc).__name__}: {exc}"
        if not ok:
            await _git("merge", "--abort", cwd=repo, check=False)
            await _restore_stash(repo, stashed, blocked)
            raise MergeGateFailed(detail)

    # --no-verify: the gate above *is* the check for this synthetic merge
    # commit; running the host's pre-commit hook here would re-run the full
    # suite inside the worker and fail on tooling it does not ship.
    try:
        await _git("commit", "--no-verify", "-m", msg, cwd=repo, check=True)
    except _GitError:
        await _git("merge", "--abort", cwd=repo, check=False)
        await _restore_stash(repo, stashed, blocked)
        raise
    commit = await _git("rev-parse", "--short=12", "HEAD", cwd=repo)
    await _restore_stash(repo, stashed, blocked)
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

    One task owns exactly one branch (``mem-<full task id>``) and one worktree
    at a time. Later steps of the same task reuse the branch, so step 2 sees what
    step 1 committed without anything landing on the shared checkout.

    Usage::

        task = WorktreeTask(repo, task_id=task_id)
        wt, branch = await task.open()
        ...  # agent edits files under ``wt``
        commit = await task.commit("feat: implement X")
        url = await task.publish()            # push branch, open PR
        await task.close()                    # drop the tree, keep the branch
    """

    def __init__(
        self, repo: Path, task_id: str | None = None, root: Path | None = None
    ) -> None:
        self.repo = repo
        self.root = root
        self.task_id = task_id
        self.worktree: Path | None = None
        self.branch: str | None = None
        self.base: str | None = None
        # Deterministic per task: every step of a task writes to this branch.
        # The full id, not a prefix: task ids start with a millisecond
        # timestamp, so the first 8 chars collide for tasks spawned in the
        # same few seconds (fanout subtasks do) and made them share a branch
        # and therefore one worktree.
        self.branch_name = f"mem-{task_id}" if task_id else None

    async def open(self) -> tuple[Path, str]:
        if self.worktree is not None:
            return self.worktree, self.branch  # type: ignore[return-value]
        branch = self.branch_name
        if branch is None:
            self.worktree, self.branch = await create_worktree(self.repo, root=self.root)
        else:
            existing = await attach_worktree(self.repo, branch)
            if existing is not None:
                self.worktree = existing
            elif await branch_exists(self.repo, branch):
                path = _temp_parent(self.root) / branch
                await _git("worktree", "add", str(path), branch, cwd=self.repo)
                self.worktree = path
            else:
                # A previous step may have run on another node and pushed.
                await _git("fetch", "--quiet", "origin", branch, cwd=self.repo, check=False)
                base = f"origin/{branch}"
                if not await _git("rev-parse", "--verify", "--quiet", base, cwd=self.repo, check=False):
                    base = ""
                self.worktree, _ = await create_worktree(
                    self.repo, base_ref=base or None, branch=branch, root=self.root
                )
            self.branch = branch
        # The commit this branch was cut from. Artifact consumers compare
        # against it to tell "file untouched since the task started" from
        # "file moved on, do not overwrite it with this revision".
        self.base = await _git(
            "merge-base", self.branch or "HEAD", "HEAD", cwd=self.repo, check=False
        ) or await _git("rev-parse", "HEAD", cwd=self.worktree, check=True)
        return self.worktree, self.branch or ""  # type: ignore[return-value]

    async def commit(self, message: str, paths: list[str] | None = None) -> str:
        if self.worktree is None:
            raise RuntimeError("open() first")
        return await commit_worktree(self.worktree, message, paths)

    async def publish(self, base_branch: str = "main") -> str:
        """Push the task branch and make sure an open PR exists.

        Returns the PR URL, or "" when the branch could not be pushed (no
        remote, no credentials) or the PR could not be created. A failure here
        never discards the branch: the commits stay recoverable locally.
        """
        if self.branch is None:
            raise RuntimeError("open() first")
        try:
            await _git("push", "-u", "origin", self.branch, cwd=self.repo, check=True)
        except _GitError as exc:
            log.warning("task branch push failed", extra={"branch": self.branch, "error": str(exc)})
            return ""
        gh = shutil.which("gh")
        if gh is None:
            log.info("gh not installed, branch pushed without a PR", extra={"branch": self.branch})
            return ""
        try:
            proc = await asyncio.create_subprocess_exec(
                gh,
                "pr",
                "create",
                "--base",
                base_branch,
                "--head",
                self.branch,
                "--title",
                f"memnc {self.task_id or self.branch}",
                "--body",
                f"Task branch for `{self.task_id or self.branch}`.\n\n"
                "Opened by the memnc worker. Review and merge when the task is green.",
                cwd=str(self.repo),
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            out, err = await asyncio.wait_for(proc.communicate(), timeout=60)
        except Exception as exc:  # noqa: BLE001 - publishing must not fail the task
            log.warning("gh pr create failed", extra={"branch": self.branch, "error": str(exc)})
            return ""
        text = out.decode(errors="replace").strip()
        if proc.returncode != 0:
            # An open PR for the head already is the normal case from step 2 on.
            detail = err.decode(errors="replace").strip()
            if "already exists" in detail:
                listed = await asyncio.create_subprocess_exec(
                    gh, "pr", "view", self.branch, "--json", "url", "--jq", ".url",
                    cwd=str(self.repo),
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                )
                out2, _ = await asyncio.wait_for(listed.communicate(), timeout=60)
                return out2.decode(errors="replace").strip()
            log.warning("gh pr create failed", extra={"branch": self.branch, "error": detail[:300]})
            return ""
        return text

    async def merge_back(
        self,
        message: str | None = None,
        gate: MergeGate | None = None,
        lock_timeout: float | None = None,
    ) -> WorktreeResult:
        if self.branch is None:
            raise RuntimeError("open() first")
        return await merge_to_current(self.repo, self.branch, message, gate, lock_timeout)

    async def committed_on_main(self, commit: str) -> bool:
        return await commit_reachable(self.repo, commit)

    async def committed_on_task(self, commit: str) -> bool:
        if self.branch is None:
            return False
        return await commit_on_branch(self.repo, self.branch, commit)

    async def close(self, discard: bool = True) -> None:
        """Drop the sandbox directory; the task branch itself always survives."""
        if self.worktree is None:
            return
        # A task branch is shared by every step of the task, so deleting it on
        # a failed step would throw away earlier steps' commits. Only the
        # throwaway branches (no task id) may be deleted here.
        await remove_worktree(
            self.repo, self.worktree, discard=discard and self.task_id is None
        )
        self.worktree = None
        # self.branch is kept: it is the task's identity and the DONE gate
        # verifies the commit against it after the sandbox is gone.

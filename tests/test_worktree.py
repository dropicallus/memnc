"""End-to-end proof of the worktree sandbox + DONE-gate contract.

A task produces a real commit on a per-task branch, that branch is merged (--no-ff)
back into the repo's current branch, and the commit must be reachable from HEAD —
reproducing exactly what the worker's DONE gate will assert.
"""

from __future__ import annotations

import os
import subprocess

import pytest

from memnc.worktree import WorktreeTask


def git(repo, *args):
    # Drop inherited GIT_* so these temp repos resolve purely from cwd (a parent
    # git commit process leaks GIT_DIR/GIT_INDEX_FILE into hook-subprocess env).
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    return subprocess.run(
        ["git", *args],
        cwd=repo,
        env=env,
        capture_output=True,
        text=True,
    )


@pytest.fixture
def repo(tmp_path):
    git(tmp_path, "init", "-b", "main", "-q")
    git(tmp_path, "config", "user.email", "t@t")
    git(tmp_path, "config", "user.name", "t")
    (tmp_path / "base.txt").write_text("base")
    git(tmp_path, "add", ".")
    git(tmp_path, "commit", "-qm", "base")
    return tmp_path


@pytest.mark.asyncio
async def test_task_commit_lands_reachable_on_main(repo):
    task = WorktreeTask(repo)
    wt, branch = await task.open()

    # agent edits inside the worktree (a real checkout)
    (wt / "src").mkdir()
    (wt / "src" / "feature.py").write_text("def x():\n    return 1\n")

    commit = await task.commit("feat: implement x")
    assert commit, "commit produced a hash"

    res = await task.merge_back("merge task branch")
    assert res.merged

    # DONE gate: commit must actually be in main's history
    assert await task.committed_on_main(commit) is True

    # and the file is really present in the main worktree now
    assert (repo / "src" / "feature.py").read_text().startswith("def x()")

    await task.close()
    # no leftover worktree/branch
    assert not git(repo, "worktree", "list").stdout.count(branch)


@pytest.mark.asyncio
async def test_empty_task_is_rejected(repo):
    task = WorktreeTask(repo)
    await task.open()
    with pytest.raises(RuntimeError):
        await task.commit("no-op")
    await task.close()


@pytest.mark.asyncio
async def test_dirty_main_refuses_merge(repo):
    (repo / "dirty.txt").write_text("untracked")
    task = WorktreeTask(repo)
    await task.open()
    assert task.worktree is not None
    (task.worktree / "new.txt").write_text("hi")
    await task.commit("feat")
    with pytest.raises(RuntimeError):
        await task.merge_back()
    await task.close()
    (repo / "dirty.txt").unlink()
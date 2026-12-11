"""Merge slot + test-merge gate: the two fixes for the collided-merge damage.

The old code ran ``git merge --no-ff`` straight into main with no exclusion, so
two workers finishing together fought over ``.git/index`` and killed each
other's tasks (``mem-db14e3f8e9`` took five tasks down). These tests pin:

* the lock file lives in the *common* git dir, so it also excludes merges that
  originate from linked worktrees (where ``.git`` is a file);
* waiting is bounded: a held slot fails the task instead of parking the mesh;
* a red gate leaves main byte-identical to what it was, with no merge state.
"""

from __future__ import annotations

import asyncio
import os
import subprocess

import pytest

from memnc.worktree import (
    MergeGateFailed,
    MergeLockTimeout,
    WorktreeTask,
    git_common_dir,
    merge_lock,
    merge_to_current,
)


def git(repo, *args):
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    return subprocess.run(
        ["git", *args], cwd=repo, env=env, capture_output=True, text=True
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


async def _task_with(repo, name: str, content: str):
    task = WorktreeTask(repo)
    wt, _branch = await task.open()
    (wt / name).write_text(content)
    await task.commit(f"add {name}")
    return task


@pytest.mark.asyncio
async def test_lock_path_is_the_common_dir_even_from_a_worktree(repo):
    """From a linked worktree ``.git`` is a file; the lock must not follow it."""
    from_main = await git_common_dir(repo)
    task = WorktreeTask(repo)
    wt, _branch = await task.open()

    from_worktree = await git_common_dir(wt)

    assert from_main == from_worktree
    assert (repo / ".git").is_dir()
    assert (wt / ".git").is_file(), "precondition: .git is a file in a linked worktree"

    async with merge_lock(wt) as lock_path:
        assert lock_path.parent == from_main
        assert lock_path.name == "memnc-merge.lock"
    await task.close()


@pytest.mark.asyncio
async def test_merge_slot_excludes_concurrent_merges(repo):
    """Two tasks merging at once must run their gates one after the other."""
    a = await _task_with(repo, "a.txt", "a")
    b = await _task_with(repo, "b.txt", "b")
    active = 0
    peak = 0

    async def gate(_repo):
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        await asyncio.sleep(0.2)
        active -= 1
        return True

    results = await asyncio.gather(a.merge_back(gate=gate), b.merge_back(gate=gate))

    assert [r.merged for r in results] == [True, True]
    assert peak == 1, "merges interleaved: the slot did not exclude"
    assert (repo / "a.txt").exists() and (repo / "b.txt").exists()
    await a.close()
    await b.close()


@pytest.mark.asyncio
async def test_held_slot_times_out_instead_of_waiting_forever(repo):
    task = await _task_with(repo, "slow.txt", "slow")
    head_before = git(repo, "rev-parse", "HEAD").stdout.strip()

    async with merge_lock(repo):
        with pytest.raises(MergeLockTimeout):
            await task.merge_back(lock_timeout=0.1)

    assert git(repo, "rev-parse", "HEAD").stdout.strip() == head_before
    assert not (repo / "slow.txt").exists()
    # the task's commit is intact and can be retried once the slot is free
    res = await task.merge_back()
    assert res.merged and (repo / "slow.txt").exists()
    await task.close()


@pytest.mark.asyncio
async def test_gate_runs_on_the_staged_merge_tree(repo):
    """The gate must see the would-be result, not the worker's stale base."""
    task = await _task_with(repo, "new.txt", "from task")
    seen = {}

    async def gate(root):
        seen["file"] = (root / "new.txt").read_text()
        seen["status"] = git(root, "status", "--porcelain").stdout
        return True

    res = await task.merge_back(gate=gate)

    assert seen["file"] == "from task"
    assert "new.txt" in seen["status"], "merge must be staged while the gate runs"
    assert res.merged
    assert (repo / "new.txt").read_text() == "from task"
    await task.close()


@pytest.mark.asyncio
async def test_red_gate_aborts_and_leaves_main_untouched(repo):
    task = await _task_with(repo, "rejected.txt", "nope")
    head_before = git(repo, "rev-parse", "HEAD").stdout.strip()

    with pytest.raises(MergeGateFailed):
        await task.merge_back(gate=lambda _repo: False)

    assert git(repo, "rev-parse", "HEAD").stdout.strip() == head_before
    assert not (repo / "rejected.txt").exists()
    assert not (repo / ".git" / "MERGE_HEAD").exists()
    assert git(repo, "status", "--porcelain").stdout.strip() == "", "abort left dirt"
    # retry with a green gate still works
    res = await task.merge_back(gate=lambda _repo: True)
    assert res.merged and (repo / "rejected.txt").exists()
    await task.close()


@pytest.mark.asyncio
async def test_broken_gate_never_merges(repo):
    task = await _task_with(repo, "boom.txt", "x")
    head_before = git(repo, "rev-parse", "HEAD").stdout.strip()

    def gate(_repo):
        raise RuntimeError("gate tooling missing")

    with pytest.raises(MergeGateFailed, match="gate tooling missing"):
        await task.merge_back(gate=gate)

    assert git(repo, "rev-parse", "HEAD").stdout.strip() == head_before
    assert not (repo / "boom.txt").exists()
    await task.close()


@pytest.mark.asyncio
async def test_merge_conflict_leaves_no_half_merged_index(repo):
    """A conflict used to leave the checkout in 'merging' state for the next task."""
    task = WorktreeTask(repo)
    wt, _branch = await task.open()
    (wt / "base.txt").write_text("task side")
    await task.commit("task side")
    (repo / "base.txt").write_text("main side")
    git(repo, "commit", "-qam", "main side")

    with pytest.raises(RuntimeError):
        await task.merge_back()

    assert not (repo / ".git" / "MERGE_HEAD").exists()
    assert git(repo, "status", "--porcelain").stdout.strip() == ""
    assert (repo / "base.txt").read_text() == "main side"
    await task.close()


@pytest.mark.asyncio
async def test_merge_without_gate_still_lands(repo):
    task = await _task_with(repo, "plain.txt", "plain")
    res = await merge_to_current(repo, task.branch)
    assert res.merged
    assert (repo / "plain.txt").read_text() == "plain"
    await task.close()

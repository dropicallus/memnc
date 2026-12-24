"""End-to-end proof of the worktree sandbox + DONE-gate contract.

A task produces a real commit on a per-task branch, that branch is merged (--no-ff)
back into the repo's current branch, and the commit must be reachable from HEAD —
reproducing exactly what the worker's DONE gate will assert.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
from pathlib import Path

import pytest

from memnc.worktree import WorktreeTask, prune_stale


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
async def test_unrelated_dirty_file_does_not_block_merge(repo):
    """Local work in flight that the task does not touch is none of its business."""
    (repo / "dirty.txt").write_text("untracked")
    task = WorktreeTask(repo)
    wt, _branch = await task.open()
    (wt / "new.txt").write_text("hi")
    await task.commit("feat")
    res = await task.merge_back()
    assert res.merged
    assert (repo / "new.txt").read_text() == "hi"
    assert (repo / "dirty.txt").read_text() == "untracked", "foreign dirt is preserved"
    await task.close()
    (repo / "dirty.txt").unlink()


@pytest.mark.asyncio
async def test_identical_dirty_copy_is_absorbed(repo):
    """Coder tools also wrote the same bytes into the checkout: not a conflict.

    The in-proc coder's file tools write into the workspace checkout while the
    merge source is the worktree, so the same content can exist in both. A
    byte-identical working copy must be reset and merged, not refused.
    """
    task = WorktreeTask(repo)
    wt, _branch = await task.open()
    (wt / "base.txt").write_text("task version")
    (wt / "added.txt").write_text("added")
    await task.commit("feat")
    # the leak: same content landed in the main checkout (tracked + untracked)
    (repo / "base.txt").write_text("task version")
    (repo / "added.txt").write_text("added")

    res = await task.merge_back()
    assert res.merged
    assert (repo / "base.txt").read_text() == "task version"
    assert (repo / "added.txt").read_text() == "added"
    assert git(repo, "status", "--porcelain").stdout.strip() == ""
    await task.close()


@pytest.mark.asyncio
async def test_conflicting_local_edit_is_merged_and_parked(repo):
    """A real difference on a task file must not abort the task's merge.

    The checkout is the operator's live repo, so the edit is parked in the
    stash first and the merged version wins; nothing is silently dropped.
    """
    task = WorktreeTask(repo)
    wt, branch = await task.open()
    (wt / "base.txt").write_text("task version")
    await task.commit("feat")
    (repo / "base.txt").write_text("my own edit")

    res = await task.merge_back()
    assert res.merged
    assert (repo / "base.txt").read_text() == "task version"
    # the operator's edit survives in the stash for a manual re-apply
    stashes = git(repo, "stash", "list").stdout
    assert stashes.strip() != ""
    git(repo, "stash", "drop")
    await task.close()
    assert git(repo, "branch", "--list", branch).stdout.count(branch) == 0


@pytest.mark.asyncio
async def test_close_removes_sandbox_wrapper_dir(repo):
    """The mtree-* wrapper must go too: one empty dir leaked per task before."""
    task = WorktreeTask(repo)
    wt, _branch = await task.open()
    wrapper = wt.parent
    assert wrapper.name.startswith("mtree-")

    await task.close()

    assert not wt.exists()
    assert not wrapper.exists(), "the mtree-* wrapper directory leaked"
    assert git(repo, "worktree", "list", "--porcelain").stdout.count("worktree ") == 1


@pytest.mark.asyncio
async def test_open_honours_shared_worktree_root(repo, tmp_path):
    """WORKTREE_ROOT must keep task checkouts in the shared mount, not /tmp."""
    root = tmp_path / "shared-worktrees"
    root.mkdir()
    task = WorktreeTask(repo, task_id="1a26b07b77c9aa8c2bb", root=root)
    wt, _branch = await task.open()
    try:
        assert root in wt.parents
        assert wt.name == "mem-1a26b07b77c9aa8c2bb"
    finally:
        await task.close()
    assert not wt.exists()


@pytest.mark.asyncio
async def test_prune_stale_drops_records_of_vanished_worktrees(repo):
    """A container restart deletes /tmp/mtree-* but the .git record survives."""
    path = Path(tempfile.mkdtemp(prefix="mtree-")) / "mem-ghost"
    git(repo, "worktree", "add", "-b", "mem-ghost", str(path), "HEAD")
    shutil.rmtree(path)

    assert "mem-ghost" in git(repo, "worktree", "list").stdout

    dropped = await prune_stale(repo)

    assert dropped >= 1
    assert "mem-ghost" not in git(repo, "worktree", "list").stdout


@pytest.mark.asyncio
async def test_task_reuses_one_branch_across_steps(repo):
    """Step 2 must see step 1's commit: one task, one branch."""
    task_id = "1a26b07b77c9aa8c2bb"
    first = WorktreeTask(repo, task_id=task_id)
    wt1, branch1 = await first.open()
    assert branch1 == f"mem-{task_id}"
    (wt1 / "one.txt").write_text("step one\n")
    commit1 = await first.commit("step one")
    await first.close()

    second = WorktreeTask(repo, task_id=task_id)
    wt2, branch2 = await second.open()
    try:
        assert branch2 == branch1
        assert (wt2 / "one.txt").read_text() == "step one\n"
        (wt2 / "two.txt").write_text("step two\n")
        commit2 = await second.commit("step two")
        assert await second.committed_on_task(commit1)
        assert await second.committed_on_task(commit2)
    finally:
        await second.close(discard=False)
    # The branch outlives the sandbox; the shared checkout never moved.
    assert git(repo, "branch", "--list", branch1).stdout.strip()
    assert git(repo, "log", "-1", "--format=%s", "main").stdout.strip() == "base"


@pytest.mark.asyncio
async def test_tasks_with_same_id_prefix_get_separate_worktrees(repo):
    """Fanout tasks share the timestamp prefix; they must not share a tree."""
    a = WorktreeTask(repo, task_id="1a29a60c111111111111")
    b = WorktreeTask(repo, task_id="1a29a60c222222222222")
    wt_a, branch_a = await a.open()
    wt_b, branch_b = await b.open()
    try:
        assert branch_a != branch_b
        assert wt_a != wt_b
        (wt_a / "a.py").write_text("a = 1\n")
        (wt_b / "b.py").write_text("b = 1\n")
        assert not (wt_a / "b.py").exists()
        assert not (wt_b / "a.py").exists()
    finally:
        await a.close(discard=True)
        await b.close(discard=True)


@pytest.mark.asyncio
async def test_task_branch_does_not_touch_the_shared_checkout(repo):
    """A harness run must not merge into the operator's checkout any more."""
    task = WorktreeTask(repo, task_id="deadbeef12")
    wt, branch = await task.open()
    (wt / "feature.py").write_text("x = 1\n")
    commit = await task.commit("feat")
    await task.close(discard=False)

    assert git(repo, "rev-parse", "HEAD").stdout.strip() == git(
        repo, "rev-parse", "main"
    ).stdout.strip()
    assert not (repo / "feature.py").exists()
    assert git(repo, "log", "-1", "--format=%s", branch).stdout.strip() == "feat"
    assert git(repo, "branch", "--contains", commit).stdout.count(branch) == 1
    git(repo, "branch", "-D", branch)


@pytest.mark.asyncio
async def test_commit_only_includes_the_reported_files(repo):
    """`git add -A` must not sweep foreign content into a task commit."""
    task = WorktreeTask(repo)
    wt, _branch = await task.open()
    (wt / "mine.py").write_text("x = 1\n")
    (wt / "foreign.py").write_text("not this task's work\n")

    await task.commit("task work", paths=["mine.py"])

    committed = git(wt, "show", "--name-only", "--format=", "HEAD").stdout.split()
    assert committed == ["mine.py"]

    await task.merge_back("merge task work")
    assert (repo / "mine.py").exists()
    assert not (repo / "foreign.py").exists()
    await task.close()

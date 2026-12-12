"""T5.2 wiring: worker._run_in_worktree writes artifacts into a git worktree
and only reports DONE once the task commit is reachable from repo HEAD."""

from __future__ import annotations

import asyncio
import os
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from memnc.results import ResultPayload
from memnc.worker import Worker


def _sh(*args: str, cwd: Path) -> str:
    # Drop inherited GIT_DIR/GIT_* so these temp repos resolve purely from cwd
    # (a parent git commit process leaks GIT_* into the hook-subprocess env and
    # would otherwise redirect the index to a wrong .git/index).
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    return subprocess.run(
        list(args), cwd=str(cwd), check=True, capture_output=True, text=True, env=env
    ).stdout.strip()


@pytest.fixture()
def repo(tmp_path: Path) -> Path:
    r = tmp_path / "repo"
    r.mkdir()
    _sh("git", "init", "-b", "main", cwd=r)
    _sh("git", "config", "user.email", "t@t", cwd=r)
    _sh("git", "config", "user.name", "t", cwd=r)
    (r / "base.txt").write_text("base\n")
    _sh("git", "add", "-A", cwd=r)
    _sh("git", "commit", "-m", "base", cwd=r)
    return r


class _Out:
    """Fake CoderOutput: only the fields _run_in_worktree reads."""

    def __init__(self, files: list[dict]):
        self.files = files

    def model_dump(self) -> dict:
        return {"files": self.files}


def _run_in_worktree(
    repo: Path, files: list[dict], task_id: str | None = None
) -> ResultPayload:
    """Call the worker's sandbox path without a live backend."""
    fake = SimpleNamespace(
        settings=SimpleNamespace(
            worktree_repo_root=repo, max_artifact_bytes=200_000
        )
    )
    async def _go() -> ResultPayload:
        return await Worker._run_in_worktree(  # type: ignore[arg-type]
            fake, _Out(files), tool_steps=3, task_id=task_id
        )

    return asyncio.run(_go())


def test_commit_lands_on_the_task_branch(repo: Path) -> None:
    res = _run_in_worktree(
        repo, [{"path": "src/new.py", "content": "x = 1\n"}], task_id="wiring01"
    )
    assert res.ok, res.error
    # The work is a commit on the task branch, not on the shared checkout.
    assert _sh("git", "show", "mem-wiring01:src/new.py", cwd=repo) == "x = 1"
    assert not (repo / "src" / "new.py").exists()
    assert _sh("git", "log", "-1", "--format=%s", "main", cwd=repo) == "base"
    # No sandbox directory is left behind.
    assert "mtree-" not in _sh("git", "worktree", "list", cwd=repo)


def test_done_gate_fails_when_no_repo(repo: Path, tmp_path: Path) -> None:
    # Missing repo root -> artifact applied but DONE refused.
    res = _run_in_worktree(tmp_path / "nope", [{"path": "a.py", "content": "1\n"}])
    assert not res.ok
    assert "worktree" in (res.error or "").lower()


def test_empty_artifacts_not_done(repo: Path) -> None:
    # Nothing produced -> no commit -> no DONE.
    res = _run_in_worktree(repo, [])
    assert not res.ok
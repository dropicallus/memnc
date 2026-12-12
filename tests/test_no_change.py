"""a clean worktree is only a failure when nothing can prove the step.

37 runs died as "worktree has no changes to commit (task produced nothing)"
even when the earlier attempt had already merged the work. The rule now: a
clean tree is a satisfied step when the plan's acceptance criteria hold on HEAD
(or the returned bytes are byte-identical to HEAD), otherwise it fails with the
detail that says why - never with a bare "sandbox failed".
"""

from __future__ import annotations

import asyncio
import os
import subprocess
from pathlib import Path
from types import MethodType, SimpleNamespace

import pytest

from memnc import worker as worker_mod
from memnc.schema import CoderOutput, Envelope, FileArtifact, Kind, Role
from memnc.worker import Worker
from memnc.worktree import NothingToCommit, commit_worktree


def _sh(*args: str, cwd: Path) -> str:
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


def _worker(repo: Path, tmp_path: Path) -> SimpleNamespace:
    fake = SimpleNamespace(
        settings=SimpleNamespace(
            worktree_sandbox=True,
            worktree_repo_root=repo,
            workspace_root=tmp_path / "flat",
            coder_timeout_s=5,
            max_artifact_bytes=200_000,
            harness_coder="pi",
            discuss_models=[],
            judge_model="",
        ),
        backend=None,
        tools=None,
        _role_tools=lambda role: [],
    )
    fake._no_change_verdict = MethodType(Worker._no_change_verdict, fake)
    fake._message_tuple = Worker._message_tuple
    return fake


def _output(*files: tuple[str, str]) -> CoderOutput:
    return CoderOutput(summary="edited", files=[FileArtifact(path=p, content=c) for p, c in files])


def _git_clean(repo: Path) -> bool:
    return _sh("git", "status", "--porcelain", cwd=repo) == ""


def test_commit_worktree_says_nothing_to_commit(repo: Path) -> None:
    with pytest.raises(NothingToCommit):
        asyncio.run(commit_worktree(repo, "empty"))


def test_identical_bytes_with_passing_acceptance_is_a_done(repo: Path) -> None:
    """Retried step: the artifact is already on HEAD, criteria hold -> DONE."""
    fake = _worker(repo, repo.parent)
    res = asyncio.run(
        Worker._run_in_worktree(
            fake, _output(("base.txt", "base\n")), 3, acceptance="file_exists base.txt"
        )
    )

    assert res.ok, res.error
    assert res.no_change == "already-present"
    assert res.artifact_sizes == {"base.txt": len("base\n")}
    assert _git_clean(repo), "an empty worktree must leave the repo untouched"
    assert "mtree-" not in _sh("git", "worktree", "list", cwd=repo)


def test_echo_without_acceptance_is_not_a_done(repo: Path) -> None:
    """A coder echoing an existing file proves nothing without a contract."""
    fake = _worker(repo, repo.parent)
    res = asyncio.run(Worker._run_in_worktree(fake, _output(("base.txt", "base\n")), 3))

    assert not res.ok
    assert "WORKTREE_NOTHING_COMMITTED" in res.error
    assert "no machine-checkable acceptance criteria" in res.error


def test_failing_acceptance_on_head_names_the_criteria(repo: Path) -> None:
    fake = _worker(repo, repo.parent)
    res = asyncio.run(
        Worker._run_in_worktree(
            fake, _output(("base.txt", "base\n")), 3, acceptance="file_exists ghost.txt"
        )
    )

    assert not res.ok
    assert "acceptance criteria fail on HEAD" in res.error
    assert "ghost.txt missing" in res.error


def test_real_diff_is_committed_on_the_task_branch(repo: Path) -> None:
    fake = _worker(repo, repo.parent)
    res = asyncio.run(
        Worker._run_in_worktree(
            fake,
            _output(("new.py", "x = 1\n")),
            2,
            acceptance="file_exists new.py",
            task_id="noc0de01",
        )
    )

    assert res.ok, res.error
    assert res.no_change == ""
    assert _sh("git", "show", "mem-noc0de01:new.py", cwd=repo) == "x = 1"
    assert not (repo / "new.py").exists()


class _SilentHarness:
    """Harness that explores and exits 0 without writing anything."""

    def __init__(self, seen: list[Path]) -> None:
        self.seen = seen

    async def run(self, prompt: str, workspace: Path, timeout_s: int = 0):
        self.seen.append(workspace)
        return SimpleNamespace(
            ok=True, error="", summary="I will now write the module.", files=None, tool_events=6
        )


def _harness_run(repo: Path, tmp_path: Path, monkeypatch, *, acceptance: str = ""):
    seen: list[Path] = []
    monkeypatch.setattr(worker_mod, "get_harness", lambda name, model: _SilentHarness(seen))
    flat = tmp_path / "flat"
    flat.mkdir(exist_ok=True)
    fake = _worker(repo, tmp_path)
    env = Envelope(task_id="t-nc", trace_id="tr-nc", kind=Kind.COMMAND, role=Role.CODER, payload={})
    res = asyncio.run(Worker._run_harness(fake, env, Role.CODER, "m", "pi", acceptance=acceptance))
    return res, seen


def test_harness_silence_with_passing_acceptance_is_a_done(
    repo: Path, tmp_path: Path, monkeypatch
) -> None:
    res, _seen = _harness_run(repo, tmp_path, monkeypatch, acceptance="file_exists base.txt")

    assert res.ok, res.error
    assert res.no_change == "acceptance-satisfied"
    assert _git_clean(repo)


def test_harness_silence_without_acceptance_blames_the_harness(
    repo: Path, tmp_path: Path, monkeypatch
) -> None:
    res, _seen = _harness_run(repo, tmp_path, monkeypatch)

    assert not res.ok
    assert "harness produced no file changes" in res.error
    assert "no machine-checkable acceptance criteria" in res.error
    assert _git_clean(repo)

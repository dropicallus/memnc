"""harness runs (opencode/claude-code/...) get a worktree too.

The in-proc coder loop writes artifacts through ``_run_in_worktree``; harness
runs edit files directly, so without this they would touch the shared repo
checkout and bypass the DONE gate.
"""

from __future__ import annotations

import asyncio
import os
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from memnc import worker as worker_mod
from memnc.roles import CODER_DOCS_ACCEPTANCE
from memnc.schema import Envelope, Kind, Role
from memnc.worker import Worker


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


class _Harness:
    """Fake harness: edits the workspace it is handed, like a real CLI agent."""

    def __init__(self, seen: list[Path], prompts: list[str] | None = None) -> None:
        self.seen = seen
        self.prompts = prompts if prompts is not None else []

    async def run(self, prompt: str, workspace: Path, timeout_s: int = 0):
        self.seen.append(workspace)
        self.prompts.append(prompt)
        (workspace / "harness_out.py").write_text("y = 2\n")
        return SimpleNamespace(ok=True, error="", summary="wrote file", files=None, tool_events=4)


def test_plan_absolute_paths_are_rebound_to_worktree(
    repo: Path, tmp_path: Path, monkeypatch
) -> None:
    """Planner steps name "<workspace_root>/x.py"; the harness must be sent the checkout."""
    seen: list[Path] = []
    prompts: list[str] = []
    monkeypatch.setattr(worker_mod, "get_harness", lambda name, model: _Harness(seen, prompts))
    flat = tmp_path / "flat"
    flat.mkdir()
    fake = SimpleNamespace(
        settings=SimpleNamespace(
            worktree_sandbox=True,
            worktree_repo_root=repo,
            workspace_root=flat,
            coder_timeout_s=5,
            max_artifact_bytes=200_000,
            harness_coder="pi",
            discuss_models=[],
            judge_model="",
        ),
        backend=None,
        tools=None,
        _message_tuple=staticmethod(lambda envelope: None),
        _role_tools=lambda role: [],
    )
    payload = {
        "task": "Create hello_pi.py",
        "plan": {"plan": [{"step": 1, "description": f"Create {flat}/hello_pi.py"}]},
    }
    env = Envelope(
        task_id="t2", trace_id="tr2", kind=Kind.COMMAND, role=Role.CODER, payload=payload
    )
    res = asyncio.run(Worker._run_harness(fake, env, Role.CODER, "m", "pi"))

    assert res.ok, res.error
    assert str(flat) not in prompts[0], "plan paths must not point at the shared checkout"
    assert f"{seen[0]}/hello_pi.py" in prompts[0]
    assert res.artifact_sizes, "harness artifacts must be stamped like the tool loop"


def test_harness_runs_in_worktree(repo: Path, tmp_path: Path, monkeypatch) -> None:
    seen: list[Path] = []
    prompts: list[str] = []
    monkeypatch.setattr(worker_mod, "get_harness", lambda name, model: _Harness(seen, prompts))
    flat = tmp_path / "flat"
    flat.mkdir()
    shared = tmp_path / "shared-worktrees"
    fake = SimpleNamespace(
        settings=SimpleNamespace(
            worktree_sandbox=True,
            worktree_repo_root=repo,
            worktree_root=shared,
            workspace_root=flat,
            coder_timeout_s=5,
            max_artifact_bytes=200_000,
            harness_coder="opencode",
            discuss_models=[],
            judge_model="",
        ),
        backend=None,
        tools=None,
        _message_tuple=staticmethod(lambda envelope: None),
        _role_tools=lambda role: [],
    )
    env = Envelope(task_id="t1", trace_id="tr1", kind=Kind.COMMAND, role=Role.CODER, payload={})
    res = asyncio.run(Worker._run_harness(fake, env, Role.CODER, "m", "opencode"))

    assert res.ok, res.error
    assert seen and seen[0] != flat, "harness must not run in the shared workspace root"
    assert shared in seen[0].parents, "harness worktree must honour the shared WORKTREE_ROOT"
    assert str(seen[0]) in prompts[0], "layout note must name the worktree the harness runs in"
    assert str(flat) not in prompts[0], "layout note must not point at the shared workspace root"
    assert CODER_DOCS_ACCEPTANCE in prompts[0], (
        "external harnesses do not load SYSTEM_PROMPTS, so the coder's "
        "documentation/roadmap acceptance must be appended to the prompt"
    )
    assert _sh("git", "show", "mem-t1:harness_out.py", cwd=repo) == "y = 2"
    assert (flat / "harness_out.py").exists() is False
    assert "mtree-" not in _sh("git", "worktree", "list", cwd=repo)


def test_workspace_changes_sees_committed_work(repo: Path) -> None:
    """A harness that commits (pi does) must still yield its files.

    Regression: the harvest diffed the working tree only, so a clean tree after
    a commit looked like "no artifacts" and the ship gate rejected real work.
    """
    from memnc.harnesses.workspace import head_commit, workspace_changes

    base = asyncio.run(head_commit(repo))
    assert base
    (repo / "hello.py").write_text("def add(a, b):\n    return a + b\n")
    (repo / ".coverage").write_text("noise")
    _sh("git", "add", "-A", cwd=repo)
    _sh("git", "commit", "-m", "harness work", cwd=repo)

    diff, files = asyncio.run(workspace_changes(repo, base))

    assert "hello.py" in files
    assert files["hello.py"].startswith("def add")
    assert "hello.py" in diff
    assert ".coverage" not in files, "test/coverage noise is not an artifact"

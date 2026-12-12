"""Task commits must carry the worker image's git identity.

The worker image ships ``GIT_AUTHOR_NAME=memnc-bot``/``..._EMAIL``, but
``_git`` scrubbed every ``GIT_*`` variable to stop a leaked ``GIT_DIR`` from
redirecting the index. That also threw the identity away, so every task commit
landed as whatever ``user.name`` the checkout carried - in practice the
throwaway ``t <t@t>`` from the harness image, which made the runner's commits
indistinguishable from hand-written ones in the log.
"""

import asyncio
import subprocess

from memnc.worktree import _git_env, commit_worktree


def _git(repo, *args) -> str:
    return subprocess.run(
        ["git", *args], cwd=repo, check=True, capture_output=True, text=True
    ).stdout.strip()


def test_env_keeps_identity_but_drops_redirection(monkeypatch) -> None:
    monkeypatch.setenv("GIT_AUTHOR_NAME", "memnc-bot")
    monkeypatch.setenv("GIT_AUTHOR_EMAIL", "memnc-bot@localhost")
    monkeypatch.delenv("GIT_COMMITTER_NAME", raising=False)
    monkeypatch.delenv("GIT_COMMITTER_EMAIL", raising=False)
    monkeypatch.setenv("GIT_DIR", "/somewhere/else/.git")
    monkeypatch.setenv("GIT_INDEX_FILE", "/somewhere/else/index")

    env = _git_env()

    assert env["GIT_AUTHOR_NAME"] == "memnc-bot"
    assert env["GIT_AUTHOR_EMAIL"] == "memnc-bot@localhost"
    # git names the committer from the env, and the author defaults to it.
    assert env["GIT_COMMITTER_NAME"] == "memnc-bot"
    assert env["GIT_COMMITTER_EMAIL"] == "memnc-bot@localhost"
    # Repo redirection stays impossible.
    assert "GIT_DIR" not in env
    assert "GIT_INDEX_FILE" not in env


def test_commit_is_authored_by_the_image_identity(tmp_path, monkeypatch) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.name", "t")
    _git(repo, "config", "user.email", "t@t")

    monkeypatch.setenv("GIT_AUTHOR_NAME", "memnc-bot")
    monkeypatch.setenv("GIT_AUTHOR_EMAIL", "memnc-bot@localhost")
    monkeypatch.delenv("GIT_COMMITTER_NAME", raising=False)
    monkeypatch.delenv("GIT_COMMITTER_EMAIL", raising=False)

    (repo / "note.txt").write_text("work\n")
    asyncio.run(commit_worktree(repo, "memnc harness artifacts"))

    assert _git(repo, "log", "-1", "--format=%an <%ae>") == "memnc-bot <memnc-bot@localhost>"
    assert _git(repo, "log", "-1", "--format=%cn <%ce>") == "memnc-bot <memnc-bot@localhost>"


def test_without_identity_env_the_checkout_wins(tmp_path, monkeypatch) -> None:
    """No image identity configured: git's own resolution must be untouched."""
    for var in (
        "GIT_AUTHOR_NAME",
        "GIT_AUTHOR_EMAIL",
        "GIT_COMMITTER_NAME",
        "GIT_COMMITTER_EMAIL",
    ):
        monkeypatch.delenv(var, raising=False)

    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.name", "t")
    _git(repo, "config", "user.email", "t@t")
    (repo / "note.txt").write_text("work\n")

    asyncio.run(commit_worktree(repo, "memnc harness artifacts"))

    assert _git(repo, "log", "-1", "--format=%an <%ae>") == "t <t@t>"

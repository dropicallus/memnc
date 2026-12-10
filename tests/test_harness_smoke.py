"""cmd_harness_smoke / meshctl harness-smoke: JSON smoke report, fakes only.

Mirrors the fake-harness registration style from tests/test_harnesses.py:
register throwaway harness classes in ``memnc.harnesses._REGISTRY`` and pop
them in a ``finally`` block. No network, no model calls, no real harness
execution -- the fakes record the prompt they receive and return canned
``HarnessResult``s or fail fast.

Covers both command paths:
  * ``memnc.cli.cmd_harness_smoke`` (async, in-process, capsys)
  * the ``meshctl.py harness-smoke`` CLI (subprocess for the unknown-harness
    error path; ``meshctl.main(argv)`` in-process for the success path with
    a registered fake, asserting the temp workspace is cleaned up)

Async tests drive the coroutine with ``asyncio.run`` directly instead of
relying on pytest-asyncio, so the suite stays green even when the plugin is
not installed in the environment.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import subprocess
import sys
import tempfile
from pathlib import Path

from memnc import cli
from memnc.harnesses import _REGISTRY, HarnessResult, register

REPO_ROOT = Path(__file__).resolve().parent.parent
MESHCTL = REPO_ROOT / "meshctl.py"


class FakeHarness:
    """Canned success: records the prompt and workspace, returns ok/hello.

    The smoke report's ``tool_steps`` is sourced from ``HarnessResult.tool_events``
    (the repo's field name for the same counter) and ``output`` from ``summary``;
    both land in the JSON as ``tool_steps == 2`` and the ``hello`` output text.
    """

    name = "fake-smoke-ok"

    def __init__(self, model: str = "") -> None:
        self.model = model
        self.prompts: list[str] = []
        self.workspaces: list[Path] = []

    async def run(self, prompt: str, workspace, *, timeout_s: int = 600) -> HarnessResult:
        self.prompts.append(prompt)
        self.workspaces.append(Path(str(workspace)))
        # Prove the command hands the harness a real, writable workspace.
        (workspace / "hello.py").write_text("print('hello')\n")
        return HarnessResult(
            ok=True,
            summary="hello",
            diff="",
            tool_events=2,
            exit_code=0,
            files={"hello.py": "print('hello')\n"},
        )


class FakeSmokeBoomHarness:
    """Failure by exception: run raises, the command must report it."""

    name = "fake-smoke-boom"

    def __init__(self, model: str = "") -> None:
        self.model = model

    async def run(self, prompt: str, workspace, *, timeout_s: int = 600) -> HarnessResult:
        raise RuntimeError("boom")


class FakeSmokeSlowHarness:
    """Failure by timeout: outlives the command's --timeout budget."""

    name = "fake-smoke-slow"

    def __init__(self, model: str = "") -> None:
        self.model = model

    async def run(self, prompt: str, workspace, *, timeout_s: int = 600) -> HarnessResult:
        # Sleep far beyond the 1s budget used in the test so the timeout fires
        # deterministically even on a heavily loaded runner.
        await asyncio.sleep(60)
        return HarnessResult(ok=True, summary="too late")


class _FakeSettings:
    """cmd_harness_smoke only touches settings for inproc/discuss resolution."""


def _ns(harness: str, *, model: str = "m1", timeout: int = 5) -> argparse.Namespace:
    return argparse.Namespace(harness=harness, model=model, timeout=timeout)


def _report(capsys) -> dict:
    out = capsys.readouterr().out.strip()
    # Exactly one JSON object on stdout, nothing else.
    lines = [ln for ln in out.splitlines() if ln.strip()]
    assert len(lines) == 1, f"expected one JSON line, got: {out!r}"
    return json.loads(lines[0])


# ---------------------------------------------------------------------------
# In-process path: memnc.cli.cmd_harness_smoke
# ---------------------------------------------------------------------------


def test_harness_smoke_success(capsys):
    register(FakeHarness)
    try:
        rc = asyncio.run(cli.cmd_harness_smoke(_ns("fake-smoke-ok"), _FakeSettings()))
    finally:
        _REGISTRY.pop("fake-smoke-ok", None)

    assert rc == 0
    data = _report(capsys)
    assert set(data) == {"harness", "model", "ok", "tool_steps", "duration_s", "error"}
    assert data["harness"] == "fake-smoke-ok"
    assert data["model"] == "m1"
    assert data["ok"] is True
    assert data["tool_steps"] == 2
    assert data["error"] is None
    assert isinstance(data["duration_s"], (int, float)) and data["duration_s"] >= 0


def test_harness_smoke_success_workspace_is_temp_and_cleaned(capsys):
    """The workspace handed to the harness is a throwaway temp dir, cleaned up.

    A single capture harness records the workspace path it sees; after the
    command returns the directory must be gone (cmd_harness_smoke wraps the
    run in tempfile.TemporaryDirectory).
    """
    seen: list[Path] = []

    class CapturingHarness(FakeHarness):
        name = "fake-smoke-capture"

        async def run(self, prompt, workspace, *, timeout_s=600):
            seen.append(Path(str(workspace)))
            return await super().run(prompt, workspace, timeout_s=timeout_s)

    register(CapturingHarness)
    try:
        rc = asyncio.run(cli.cmd_harness_smoke(_ns("fake-smoke-capture"), _FakeSettings()))
    finally:
        _REGISTRY.pop("fake-smoke-capture", None)

    assert rc == 0
    _report(capsys)
    assert len(seen) == 1
    workspace = seen[0]
    assert workspace.is_relative_to(Path(tempfile.gettempdir()))
    assert not workspace.exists(), f"temp workspace not cleaned up: {workspace}"


def test_harness_smoke_failure_exception(capsys):
    register(FakeSmokeBoomHarness)
    try:
        rc = asyncio.run(cli.cmd_harness_smoke(_ns("fake-smoke-boom"), _FakeSettings()))
    finally:
        _REGISTRY.pop("fake-smoke-boom", None)

    assert rc == 1
    data = _report(capsys)
    assert data["harness"] == "fake-smoke-boom"
    assert data["ok"] is False
    assert data["error"] is not None
    assert "RuntimeError" in data["error"]
    assert "boom" in data["error"]
    assert data["tool_steps"] == 0


def test_harness_smoke_failure_timeout(capsys):
    register(FakeSmokeSlowHarness)
    try:
        rc = asyncio.run(
            cli.cmd_harness_smoke(_ns("fake-smoke-slow", timeout=1), _FakeSettings())
        )
    finally:
        _REGISTRY.pop("fake-smoke-slow", None)

    assert rc == 1
    data = _report(capsys)
    assert data["harness"] == "fake-smoke-slow"
    assert data["ok"] is False
    assert data["error"] is not None
    assert "timeout" in data["error"]


# ---------------------------------------------------------------------------
# Subprocess path: meshctl.py harness-smoke
# ---------------------------------------------------------------------------


def _run_meshctl(*argv: str) -> subprocess.CompletedProcess:
    """Run meshctl.py in a subprocess; no network, no model calls."""
    return subprocess.run(
        [sys.executable, str(MESHCTL), *argv],
        capture_output=True,
        text=True,
        timeout=60,
        cwd=str(REPO_ROOT),
    )


_DRIVER = """
import sys
from pathlib import Path

from memnc.harnesses import HarnessResult, register


class SubprocessFakeHarness:
    name = "fake-smoke-ok"

    def __init__(self, model=""):
        self.model = model

    async def run(self, prompt, workspace, *, timeout_s=600):
        Path(str(workspace), "hello.py").write_text("print('hello')\\n")
        return HarnessResult(ok=True, summary="hello", tool_events=2)


register(SubprocessFakeHarness)

sys.path.insert(0, {repo_root!r})
import meshctl

sys.exit(meshctl.main(["harness-smoke", "--harness", "fake-smoke-ok", "--model", "m-sp", "--timeout", "30"]))
"""


def test_meshctl_subprocess_harness_smoke_success():
    """Subprocess on meshctl.py: registers a fake, checks the printed JSON.

    The driver registers a fake harness in a fresh interpreter, then calls
    ``meshctl.main(argv)`` so the whole command path (parser, temp workspace,
    report) runs for real; no network, no model calls.
    """
    proc = subprocess.run(
        [sys.executable, "-c", _DRIVER.format(repo_root=str(REPO_ROOT))],
        capture_output=True,
        text=True,
        timeout=60,
        cwd=str(REPO_ROOT),
    )
    assert proc.returncode == 0, proc.stderr
    out = proc.stdout.strip()
    lines = [ln for ln in out.splitlines() if ln.strip()]
    assert len(lines) == 1, f"expected one JSON line, got: {out!r}"
    report = json.loads(lines[0])
    assert set(report) == {"harness", "model", "ok", "tool_steps", "duration_s", "error"}
    assert report["harness"] == "fake-smoke-ok"
    assert report["model"] == "m-sp"
    assert report["ok"] is True
    assert report["tool_steps"] == 2
    assert report["duration_s"] >= 0
    assert report["error"] is None


def test_meshctl_harness_smoke_unknown_harness():
    proc = _run_meshctl("harness-smoke", "--harness", "definitely-not-a-harness")
    assert proc.returncode == 1
    report = json.loads(proc.stdout.strip())
    assert set(report) == {"harness", "model", "ok", "tool_steps", "duration_s", "error"}
    assert report["harness"] == "definitely-not-a-harness"
    assert report["ok"] is False
    assert report["tool_steps"] == 0
    assert report["error"] is not None
    assert "definitely-not-a-harness" in report["error"]


def test_meshctl_harness_smoke_cleans_temp_workspace(tmp_path, monkeypatch):
    """Success path through meshctl.main with a registered fake.

    Asserts the throwaway workspace the harness receives is gone afterwards
    (meshctl uses tempfile.TemporaryDirectory, so nothing is left behind).
    """
    if str(REPO_ROOT) not in sys.path:
        sys.path.insert(0, str(REPO_ROOT))
    import meshctl  # noqa: E402

    seen_workspaces: list[Path] = []

    class FakeCliHarness:
        name = "fake-cli-cleanup"

        def __init__(self, model: str = "") -> None:
            self.model = model

        def execute(self, prompt, workspace, *, timeout_s=120):
            seen_workspaces.append(Path(str(workspace)))
            assert Path(str(workspace)).is_dir()
            return HarnessResult(ok=True, summary="ok", tool_events=2)

    import memnc.harnesses  # noqa: E402

    monkeypatch.setattr(
        memnc.harnesses, "get_harness", lambda name, **kw: FakeCliHarness(**kw)
    )

    rc = meshctl.main(["harness-smoke", "--harness", "fake-cli-cleanup", "--timeout", "30"])
    assert rc == 0
    assert len(seen_workspaces) == 1
    workspace = seen_workspaces[0]
    # The harness saw a real directory; after the run it must be cleaned up.
    assert not workspace.exists(), f"temp workspace not cleaned up: {workspace}"
    # No leftover smoke workspaces under the system temp root either.
    leftovers = [p for p in workspace.parent.glob("meshctl-smoke-*")]
    assert not leftovers, f"leftover smoke workspaces: {leftovers}"

"""cmd_harness_smoke: JSON smoke report, fakes only.

Mirrors the fake-harness registration style from tests/test_harnesses.py:
register throwaway harness classes in ``memnc.harnesses._REGISTRY`` via the
``register`` decorator and pop them in a ``finally`` block. No network, no
model calls, no real harness execution -- the fakes record the prompt they
receive and return canned ``HarnessResult``s or fail fast.

The command under test (``memnc.cli.cmd_harness_smoke``) creates its own
throwaway workspace via ``tempfile.TemporaryDirectory``; the fakes here prove
that workspace is real and writable and that it is cleaned up afterwards.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import tempfile
from pathlib import Path

from memnc import cli
from memnc.harnesses import _REGISTRY, HarnessResult, register

REQUIRED_KEYS = {"harness", "model", "ok", "tool_steps", "duration_s", "error"}


class _FakeSettings:
    """Minimal stand-in for Settings; the smoke command only reads model tags."""

    model_coder = "m1"
    discuss_models: list[str] = []
    judge_model = ""


def _ns(harness: str, *, timeout: int = 5, model: str = "m1") -> argparse.Namespace:
    return argparse.Namespace(
        harness=harness,
        model=model,
        timeout=timeout,
        task="smoke",
        workspace="",
    )


def _report(capsys) -> dict:
    out = capsys.readouterr().out.strip()
    assert out, "cmd_harness_smoke printed nothing"
    data = json.loads(out)
    assert set(data) == REQUIRED_KEYS
    return data


class FakeSmokeOkHarness:
    """Canned success: records the prompt, writes a file into the workspace."""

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
            summary="wrote hello.py",
            tool_events=2,
            exit_code=0,
        )


class FakeSmokeBoomHarness:
    """Failure path: execute raises."""

    name = "fake-smoke-boom"

    def __init__(self, model: str = "") -> None:
        self.model = model

    async def run(self, prompt: str, workspace, *, timeout_s: int = 600) -> HarnessResult:
        raise RuntimeError("boom")


class FakeSmokeSlowHarness:
    """Failure path: run exceeds the --timeout budget."""

    name = "fake-smoke-slow"

    def __init__(self, model: str = "") -> None:
        self.model = model

    async def run(self, prompt: str, workspace, *, timeout_s: int = 600) -> HarnessResult:
        await asyncio.sleep(30)
        return HarnessResult(ok=True, summary="too late", tool_events=0)


def test_harness_smoke_success(capsys):
    register(FakeSmokeOkHarness)
    try:
        rc = asyncio.run(cli.cmd_harness_smoke(_ns("fake-smoke-ok"), _FakeSettings()))
    finally:
        _REGISTRY.pop("fake-smoke-ok", None)

    assert rc == 0
    data = _report(capsys)
    assert data["harness"] == "fake-smoke-ok"
    assert data["model"] == "m1"
    assert data["ok"] is True
    assert data["tool_steps"] == 2
    assert data["error"] is None
    assert isinstance(data["duration_s"], (int, float)) and data["duration_s"] >= 0


def test_harness_smoke_success_workspace_is_temp_and_cleaned(capsys):
    register(FakeSmokeOkHarness)
    try:
        rc = asyncio.run(cli.cmd_harness_smoke(_ns("fake-smoke-ok"), _FakeSettings()))
    finally:
        _REGISTRY.pop("fake-smoke-ok", None)

    assert rc == 0
    _report(capsys)
    harness = _REGISTRY.get("fake-smoke-ok")  # popped; use the instance we saw
    assert harness is None
    # The workspace the fake saw must be gone after the command returned.
    # (Re-run capturing the instance via a closure instead.)
    seen: list[Path] = []

    class CapturingHarness(FakeSmokeOkHarness):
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
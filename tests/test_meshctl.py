"""Tests for the meshctl CLI (version + harness-smoke)."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import meshctl  # noqa: E402


class FakeResult:
    def __init__(self, ok=True, tool_steps=3, error=None):
        self.ok = ok
        self.tool_steps = tool_steps
        self.error = error


class FakeHarness:
    """Records calls; execute is the single execution path."""

    def __init__(self, result=None, exc=None):
        self._result = result
        self._exc = exc
        self.calls = []

    def execute(self, prompt, workspace, *, timeout_s=120):
        self.calls.append((prompt, str(workspace), timeout_s))
        if self._exc is not None:
            raise self._exc
        return self._result


@pytest.fixture
def fake_get_harness(monkeypatch):
    """Patch memnc.harnesses.get_harness with a recorder."""
    import memnc.harnesses

    holder = {}

    def factory(name, **kwargs):
        harness = holder["harness"]
        harness.name = name
        harness.kwargs = kwargs
        return harness

    monkeypatch.setattr(memnc.harnesses, "get_harness", factory)
    return holder


def test_version_exits_zero_and_prints(capsys):
    rc = meshctl.main(["version"])
    out = capsys.readouterr().out
    assert rc == 0
    assert meshctl.MESHCTL_VERSION in out


def test_harness_smoke_success_single_json(capsys, fake_get_harness):
    fake = FakeHarness(result=FakeResult(ok=True, tool_steps=3))
    fake_get_harness["harness"] = fake

    rc = meshctl.main(["harness-smoke", "--harness", "fake", "--model", "m1", "--timeout", "5"])
    out = capsys.readouterr().out

    assert rc == 0
    report = json.loads(out)  # exactly one parseable JSON object
    assert set(report) == {"harness", "model", "ok", "tool_steps", "duration_s", "error"}
    assert report["harness"] == "fake"
    assert report["model"] == "m1"
    assert report["ok"] is True
    assert report["tool_steps"] == 3
    assert report["error"] is None
    assert report["duration_s"] >= 0.0
    # execute called exactly once, with the fixed prompt and the timeout
    assert len(fake.calls) == 1
    prompt, workspace, timeout_s = fake.calls[0]
    assert prompt == meshctl.SMOKE_PROMPT
    assert timeout_s == 5
    assert Path(workspace).exists() is False  # throwaway workspace cleaned up


def test_harness_smoke_default_model_and_timeout(capsys, fake_get_harness):
    fake = FakeHarness(result=FakeResult(ok=True, tool_steps=1))
    fake_get_harness["harness"] = fake

    rc = meshctl.main(["harness-smoke", "--harness", "fake"])
    report = json.loads(capsys.readouterr().out)
    assert rc == 0
    assert report["model"] == "default"
    assert fake.calls[0][2] == 120


def test_harness_smoke_exception_reports_failure(capsys, fake_get_harness):
    fake = FakeHarness(exc=RuntimeError("boom"))
    fake_get_harness["harness"] = fake

    rc = meshctl.main(["harness-smoke", "--harness", "fake"])
    out = capsys.readouterr().out
    report = json.loads(out)

    assert rc == 1
    assert report["ok"] is False
    assert report["tool_steps"] == 0
    assert "boom" in report["error"]
    assert len(fake.calls) == 1


def test_harness_smoke_unknown_harness_reports_failure(capsys, monkeypatch):
    import memnc.harnesses

    def factory(name, **kwargs):
        raise KeyError(f"unknown harness {name!r}")

    monkeypatch.setattr(memnc.harnesses, "get_harness", factory)
    rc = meshctl.main(["harness-smoke", "--harness", "nope"])
    report = json.loads(capsys.readouterr().out)
    assert rc == 1
    assert report["ok"] is False
    assert report["tool_steps"] == 0
    assert report["error"]

class AsyncRunHarness:
    """Mirrors the real Harness protocol: a single async ``run`` method."""

    def __init__(self, result=None):
        self._result = result
        self.calls = []

    async def run(self, prompt, workspace, *, timeout_s=600):
        self.calls.append((prompt, str(workspace), timeout_s))
        return self._result


def test_harness_smoke_async_run_protocol_method(capsys, fake_get_harness):
    """The protocol method is async run(); it is still called exactly once."""
    fake = AsyncRunHarness(result=FakeResult(ok=True, tool_steps=2))
    fake_get_harness["harness"] = fake

    rc = meshctl.main(["harness-smoke", "--harness", "fake", "--timeout", "7"])
    report = json.loads(capsys.readouterr().out)

    assert rc == 0
    assert report["ok"] is True
    assert report["tool_steps"] == 2
    assert len(fake.calls) == 1
    assert fake.calls[0][0] == meshctl.SMOKE_PROMPT
    assert fake.calls[0][2] == 7


def test_harness_smoke_inproc_gets_backend(monkeypatch):
    """inproc needs a backend (ToolLoopHarness requires it), like memnc.cli."""
    import memnc.harnesses

    seen = {}

    def factory(name, **kwargs):
        seen["name"] = name
        seen["kwargs"] = kwargs
        return FakeHarness(result=FakeResult(ok=True, tool_steps=0))

    monkeypatch.setattr(memnc.harnesses, "get_harness", factory)
    rc = meshctl.main(["harness-smoke", "--harness", "inproc", "--model", "m9"])
    assert rc == 0
    assert seen["name"] == "inproc"
    assert seen["kwargs"]["model"] == "m9"
    assert seen["kwargs"].get("backend") is not None

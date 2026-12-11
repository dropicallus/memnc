"""The hermes-mesh plugin exposes mesh steering and approval tools.

Roadmap E8 / T8.8: the plugin is the second approval surface next to the
Telegram one. These tests only check the registration contract - no meshctl
call is made, so they stay host-independent.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

PLUGIN_DIR = Path(__file__).resolve().parents[1] / "plugins" / "hermes-mesh"


def _load_plugin():
    spec = importlib.util.spec_from_file_location("hermes_mesh_under_test", PLUGIN_DIR / "__init__.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def plugin():
    return _load_plugin()


class _RecordingContext:
    """Captures register_tool calls instead of dispatching them."""

    def __init__(self) -> None:
        self.tools: dict[str, dict] = {}

    def register_tool(self, *, name, toolset, schema, handler, description) -> None:
        self.tools[name] = {
            "toolset": toolset,
            "schema": schema,
            "handler": handler,
            "description": description,
        }


def test_register_exposes_the_approval_tools(plugin):
    ctx = _RecordingContext()
    plugin.register(ctx)
    for name in ("mesh_approvals", "mesh_decide"):
        assert name in ctx.tools
        entry = ctx.tools[name]
        assert entry["toolset"] == "mesh"
        assert callable(entry["handler"])
        assert entry["schema"]["name"] == name
        assert entry["description"]


def test_register_covers_every_declared_tool(plugin):
    ctx = _RecordingContext()
    plugin.register(ctx)
    # Every schema must have a matching handler and every handler a schema.
    assert set(ctx.tools) == set(plugin.SCHEMAS)
    for name, entry in ctx.tools.items():
        assert entry["schema"] is plugin.SCHEMAS[name]


def test_mesh_decide_rejects_invalid_actions(plugin):
    # Input validation happens before any meshctl call, so this is safe to run.
    out = plugin.mesh_decide({"action": "maybe", "request_id": ""})
    assert '"ok": false' in out
    out = plugin.mesh_decide({"action": "approve"})
    assert '"ok": false' in out
    assert "request_id" in out
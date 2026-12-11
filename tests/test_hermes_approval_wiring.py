"""HERMES_APPROVAL_ENABLED gates the Hermes plugin as a second approval surface.

Roadmap E8: the Telegram approval surface stays primary; the hermes-mesh
plugin is only registered when the operator opts in via the environment.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from memnc import telegram

ROOT = Path(__file__).resolve().parents[1]
PLUGIN_TOOLS = {"mesh_approvals", "mesh_decide"}


@pytest.fixture(autouse=True)
def _clean_registry(monkeypatch):
    """Every test starts from the flag-off state and restores it afterwards."""
    monkeypatch.delenv("HERMES_APPROVAL_ENABLED", raising=False)
    monkeypatch.setenv("MEMNC_HOME", str(ROOT))
    saved = dict(telegram.HERMES_APPROVAL_TOOLS)
    telegram.HERMES_APPROVAL_TOOLS.clear()
    yield
    telegram.HERMES_APPROVAL_TOOLS.clear()
    telegram.HERMES_APPROVAL_TOOLS.update(saved)


def test_flag_default_off_does_not_register(monkeypatch):
    monkeypatch.delenv("HERMES_APPROVAL_ENABLED", raising=False)
    assert telegram._hermes_approval_enabled() is False
    telegram._maybe_register_hermes_approval()
    # Nothing registered: the primary Telegram surface path is untouched.
    assert telegram.HERMES_APPROVAL_TOOLS == {}


@pytest.mark.parametrize("value", ["0", "false", "no", "off", ""])
def test_flag_falsy_values_keep_surface_unchanged(monkeypatch, value):
    monkeypatch.setenv("HERMES_APPROVAL_ENABLED", value)
    assert telegram._hermes_approval_enabled() is False
    telegram._maybe_register_hermes_approval()
    assert telegram.HERMES_APPROVAL_TOOLS == {}


@pytest.mark.parametrize("value", ["1", "true", "yes", "on"])
def test_flag_on_registers_plugin_tools(monkeypatch, value):
    monkeypatch.setenv("HERMES_APPROVAL_ENABLED", value)
    assert telegram._hermes_approval_enabled() is True
    telegram._maybe_register_hermes_approval()
    registered = set(telegram.HERMES_APPROVAL_TOOLS)
    assert PLUGIN_TOOLS <= registered
    entry = telegram.HERMES_APPROVAL_TOOLS["mesh_approvals"]
    assert entry["toolset"] == "mesh"
    assert callable(entry["handler"])


def test_missing_plugin_dir_is_a_noop(monkeypatch, tmp_path):
    monkeypatch.setenv("HERMES_APPROVAL_ENABLED", "1")
    monkeypatch.setenv("MEMNC_HOME", str(tmp_path))
    # The repo-checkout fallback would still find the plugin; make the
    # resolution deterministic by pointing the module at a bogus location.
    bogus = tmp_path / "src" / "memnc" / "telegram.py"
    bogus.parent.mkdir(parents=True)
    monkeypatch.setattr(telegram, "__file__", str(bogus))
    telegram._maybe_register_hermes_approval()  # must not raise
    assert telegram.HERMES_APPROVAL_TOOLS == {}

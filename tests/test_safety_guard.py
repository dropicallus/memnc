"""T4.3 pre-act guard: per-role allowlists, destructive classifier, cards."""

import json

from memnc.roles import Role
from memnc.safety_guard import (
    ALLOW,
    DENY,
    REQUIRE_APPROVAL,
    SafetyGuard,
    classify_destructive,
    default_allowlists,
    is_destructive,
    load_allowlists,
    shell_command,
)


def test_defaults_are_read_only_for_planner_write_for_coder():
    guard = SafetyGuard()
    assert guard.check(Role.PLANNER, "read_file").action == ALLOW
    assert guard.check(Role.PLANNER, "run_shell", {"cmd": "ls"}).action == DENY
    assert guard.check(Role.CODER, "write_file", {"path": "x.py"}).action == ALLOW
    assert default_allowlists()["planner"] == default_allowlists()["critic"]


def test_unknown_role_fails_closed():
    guard = SafetyGuard()
    decision = guard.check("intern", "read_file")
    assert decision.action == DENY
    assert "not allowed" in decision.error


def test_config_allowlists_override_defaults():
    guard = SafetyGuard({"allowlists": {"coder": ["read_file"]}})
    assert guard.check(Role.CODER, "read_file").action == ALLOW
    assert guard.check(Role.CODER, "run_shell", {"cmd": "ls"}).action == DENY


def test_config_under_settings_object():
    class Settings:
        safety_guard = {"allowlists": {"critic": ["read_file", "search_text"]}}

    allowlists = load_allowlists(Settings())
    assert allowlists["critic"] == frozenset({"read_file", "search_text"})
    assert "run_shell" in allowlists["coder"]


def test_destructive_classifier_catches_obvious_commands():
    for command in (
        "rm -rf /tmp/x",
        "mkfs.ext4 /dev/sdb1",
        "dd if=/dev/zero of=/dev/sda",
        "git push --force origin main",
        "DROP TABLE users",
        "reboot",
        "echo hi > ~/.ssh/secrets/key",
    ):
        assert is_destructive(command), command
    assert not is_destructive("ls -la src")
    assert not is_destructive("pytest tests/test_safety_guard.py")
    assert classify_destructive("rm -rf /tmp/x")


def test_shell_command_reads_cmd_and_command():
    assert shell_command({"cmd": "rm -rf /tmp/x"}) == "rm -rf /tmp/x"
    assert shell_command({"command": "ls"}) == "ls"
    assert shell_command({}) == ""


def test_destructive_cmd_is_carded_then_allowed_after_approve():
    ledger = []
    guard = SafetyGuard(ledger=ledger)
    decision = guard.check(Role.CODER, "run_shell", {"cmd": "rm -rf /tmp/x"})
    assert decision.action == REQUIRE_APPROVAL
    assert decision.card.state == "PENDING"
    assert ledger[-1]["event"] == "approval_requested"
    # Still blocked while pending.
    assert guard.check(Role.CODER, "run_shell", {"cmd": "rm -rf /tmp/x"}).action == REQUIRE_APPROVAL
    assert guard.approve(decision.card.card_id).action == ALLOW
    assert guard.check(Role.CODER, "run_shell", {"cmd": "rm -rf /tmp/x"}).action == ALLOW


def test_deny_keeps_command_blocked():
    guard = SafetyGuard()
    decision = guard.check(Role.CODER, "run_shell", {"cmd": "rm -rf /tmp/y"})
    assert guard.deny(decision.card.card_id).action == DENY
    again = guard.check(Role.CODER, "run_shell", {"cmd": "rm -rf /tmp/y"})
    assert again.action == REQUIRE_APPROVAL


def test_write_into_secrets_is_denied():
    guard = SafetyGuard()
    decision = guard.check(Role.CODER, "write_file", {"path": "config/secrets/node.nk"})
    assert decision.action == DENY
    assert "secrets" in decision.error


def test_ledger_can_be_a_jsonl_file(tmp_path):
    path = tmp_path / "safety.jsonl"
    guard = SafetyGuard(ledger=path)
    guard.check(Role.PLANNER, "read_file")
    entry = json.loads(path.read_text().strip())
    assert entry["event"] == "allow"
    assert entry["role"] == "planner"

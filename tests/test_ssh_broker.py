"""Tests for the SSH broker: pending store, single-use approvals, TTL
expiry, audit log and the Telegram callback path. All offline: a fake
runner replaces ssh, state lives in tmp_path."""

from __future__ import annotations

import asyncio
import json
from argparse import Namespace

import pytest

from memnc.ssh_broker import (
    STATUS_APPROVED,
    STATUS_DENIED,
    STATUS_EXECUTED,
    STATUS_EXPIRED,
    STATUS_PENDING,
    BrokerError,
    RequestNotExecutable,
    RequestNotFound,
    SSHBroker,
    handle_telegram_callback,
    parse_callback,
)


class FakeRunner:
    def __init__(self, exit_code: int = 0, output: str = "ok") -> None:
        self.exit_code = exit_code
        self.output = output
        self.calls: list[tuple[str, str]] = []

    def __call__(self, target_host: str, command: str) -> tuple[int, str]:
        self.calls.append((target_host, command))
        return self.exit_code, self.output


@pytest.fixture()
def broker(tmp_path):
    return SSHBroker(state_dir=tmp_path, runner=FakeRunner())


def _audit_events(broker: SSHBroker) -> list[dict]:
    lines = broker._audit_path.read_text(encoding="utf-8").splitlines()
    return [json.loads(line) for line in lines if line.strip()]


def test_submit_parks_pending_with_ttl(broker):
    req = broker.submit("worker@host", "uptime", requester="node-a", ttl_seconds=60)
    assert req.status == STATUS_PENDING
    assert req.ttl_seconds == 60
    assert req.expires_at() == pytest.approx(req.created_at + 60)
    assert broker.pending()[0].request_id == req.request_id
    assert broker.get(req.request_id).status == STATUS_PENDING
    # pending means not executable: nothing runs before a human decision
    with pytest.raises(RequestNotExecutable):
        broker.execute(req.request_id)
    assert broker._runner.calls == []


def test_second_approval_of_same_request_is_rejected(broker):
    req = broker.submit("host", "uptime", requester="node-a")
    broker.approve_request(req.request_id, approver="alice")
    broker.execute(req.request_id)
    assert len(broker._runner.calls) == 1
    # approvals are single-use: the request is consumed, a second approval fails
    with pytest.raises(RequestNotExecutable):
        broker.approve_request(req.request_id, approver="bob")
    # and re-approval after denial is equally impossible
    req2 = broker.submit("host", "uptime", requester="node-a")
    broker.deny_request(req2.request_id, approver="bob")
    with pytest.raises(RequestNotExecutable):
        broker.approve_request(req2.request_id, approver="alice")
    assert len(broker._runner.calls) == 1


def test_cli_approve_deny_unknown_ids_exit_nonzero(tmp_path):
    from memnc.cli import cmd_ssh_approve, cmd_ssh_deny
    from memnc.config import Settings

    state_dir = str(tmp_path / "cli-state")
    settings = Settings(node_name="test-node")

    async def _run(func, args):
        return await func(args, settings)

    approve_ns = Namespace(request_id="nope123", approver="alice", state_dir=state_dir)
    deny_ns = Namespace(
        request_id="nope123", approver="alice", reason="unknown", state_dir=state_dir
    )
    assert asyncio.run(_run(cmd_ssh_approve, approve_ns)) != 0
    assert asyncio.run(_run(cmd_ssh_deny, deny_ns)) != 0


def test_approve_executes_once_then_rejected(broker):
    req = broker.submit("host", "df -h", requester="node-a")
    broker.approve_request(req.request_id, approver="alice")
    assert broker.get(req.request_id).status == STATUS_APPROVED

    code, out = broker.execute(req.request_id)
    assert (code, out) == (0, "ok")
    assert broker._runner.calls == [("host", "df -h")]
    assert broker.get(req.request_id).status == STATUS_EXECUTED

    # one-approval-per-use: a second execution is rejected
    with pytest.raises(RequestNotExecutable):
        broker.execute(req.request_id)
    assert len(broker._runner.calls) == 1


def test_deny_records_denied_and_blocks_execution(broker):
    req = broker.submit("host", "reboot", requester="node-a")
    broker.deny_request(req.request_id, approver="bob", note="too risky")
    denied = broker.get(req.request_id)
    assert denied.status == STATUS_DENIED
    assert denied.decided_by == "bob"
    with pytest.raises(RequestNotExecutable):
        broker.execute(req.request_id)
    assert broker._runner.calls == []
    assert broker.pending() == []


def test_expired_request_cannot_be_approved(broker):
    req = broker.submit("host", "ls", requester="node-a", ttl_seconds=-1)
    assert broker.get(req.request_id).status == STATUS_EXPIRED
    with pytest.raises(RequestNotExecutable):
        broker.approve_request(req.request_id, approver="alice")
    with pytest.raises(RequestNotExecutable):
        broker.execute(req.request_id)
    assert broker.pending() == []


def test_sweep_expired(broker):
    req = broker.submit("host", "ls", requester="node-a", ttl_seconds=-1)
    expired = broker.sweep_expired()
    assert [r.request_id for r in expired] == [req.request_id]
    assert broker.get(req.request_id).status == STATUS_EXPIRED


def test_audit_log_contains_request_decision_and_execution(broker):
    req = broker.submit("host", "uptime", requester="node-a")
    broker.approve_request(req.request_id, approver="alice")
    broker.execute(req.request_id)
    events = {e["event"] for e in _audit_events(broker)}
    assert {"request", "approve", "execute_begin", "execute_end"} <= events
    for e in _audit_events(broker):
        assert e["request_id"] == req.request_id

    req2 = broker.submit("host", "rm", requester="node-b")
    broker.deny_request(req2.request_id, approver="bob")
    events = {e["event"] for e in _audit_events(broker)}
    assert "deny" in events


def test_state_survives_reload(tmp_path):
    runner = FakeRunner()
    b1 = SSHBroker(state_dir=tmp_path, runner=runner)
    req = b1.submit("host", "uptime", requester="node-a")
    b1.approve_request(req.request_id, approver="alice")

    b2 = SSHBroker(state_dir=tmp_path, runner=runner)
    assert b2.get(req.request_id).status == STATUS_APPROVED
    b2.execute(req.request_id)
    assert runner.calls == [("host", "uptime")]
    with pytest.raises(RequestNotExecutable):
        b2.execute(req.request_id)


def test_telegram_callback_approve_path(broker):
    req = broker.submit("host", "uptime", requester="node-a")
    reply = handle_telegram_callback(
        broker, f"ssh:{req.request_id}:approve", approver="12345"
    )
    assert "Approved" in reply
    assert broker.get(req.request_id).status == STATUS_APPROVED
    assert broker.get(req.request_id).decided_by == "12345"


def test_telegram_callback_deny_path(broker):
    req = broker.submit("host", "uptime", requester="node-a")
    reply = handle_telegram_callback(
        broker, f"ssh:{req.request_id}:deny", approver="12345"
    )
    assert "Denied" in reply
    assert broker.get(req.request_id).status == STATUS_DENIED
    audit = [e["event"] for e in _audit_events(broker)]
    assert "deny" in audit


def test_telegram_callback_ignores_untrusted_input(broker):
    req = broker.submit("host", "uptime", requester="node-a")
    for bad in ("", "ssh:", "ssh:x", "rm -rf /", f"ssh:{req.request_id}:exec",
                f"ssh:{req.request_id}:approve:extra", "other:1:approve"):
        reply = handle_telegram_callback(broker, bad, approver="12345")
        assert "Unrecognized" in reply
    assert broker.get(req.request_id).status == STATUS_PENDING


def test_parse_callback_shapes():
    assert parse_callback("ssh:abc123:approve") == ("abc123", "approve")
    assert parse_callback("ssh:abc123:deny") == ("abc123", "deny")
    assert parse_callback("ssh::approve") is None
    assert parse_callback("ssh:abc123:maybe") is None
    assert parse_callback(None) is None  # type: ignore[arg-type]


def test_unknown_request_and_missing_approver(broker):
    with pytest.raises(RequestNotFound):
        broker.approve_request("nope", approver="alice")
    req = broker.submit("host", "uptime", requester="node-a")
    with pytest.raises(BrokerError):
        broker.approve_request(req.request_id, approver="")
    with pytest.raises(BrokerError):
        broker.deny_request(req.request_id, approver="")


def test_public_view_has_no_secret_fields(broker):
    req = broker.submit("host", "uptime", requester="node-a")
    view = req.public_view()
    assert "key" not in json.dumps(view).lower()
    assert view["request_id"] == req.request_id


def test_import_is_offline():
    # importing the module must not require any network access
    import memnc.ssh_broker as mod

    assert callable(mod.handle_telegram_callback)
    assert callable(mod.SSHBroker.submit)

"""CLI entry points for the SSH approval flow (ssh-request/approve/deny/pending).

All tests run against a temporary state dir passed via --state-dir, so
~/.memnc is never touched.
"""

from __future__ import annotations

import pytest

from memnc.cli import main
from memnc.ssh_broker import (
    STATUS_APPROVED,
    STATUS_DENIED,
    STATUS_PENDING,
    SSHBroker,
)


@pytest.fixture()
def state_dir(tmp_path):
    return str(tmp_path / "ssh-state")


def _new_request(state_dir: str, host: str = "example.invalid") -> str:
    rc = main(
        [
            "ssh-request",
            "--host",
            host,
            "--command",
            "uptime",
            "--requester",
            "tester",
            "--task-id",
            "task-42",
            "--state-dir",
            state_dir,
        ]
    )
    assert rc == 0
    broker = SSHBroker(state_dir=state_dir)
    return next(r.request_id for r in broker.pending() if r.target_host == host)


def test_ssh_request_creates_pending(state_dir):
    rc = main(
        [
            "ssh-request",
            "--host",
            "example.invalid",
            "--command",
            "uptime",
            "--requester",
            "tester",
            "--state-dir",
            state_dir,
        ]
    )
    assert rc == 0
    broker = SSHBroker(state_dir=state_dir)
    pending = broker.pending()
    assert len(pending) == 1
    assert pending[0].status == STATUS_PENDING
    assert pending[0].requester == "tester"


def test_ssh_request_prints_request_id(state_dir, capsys):
    main(
        [
            "ssh-request",
            "--host",
            "h1",
            "--command",
            "ls",
            "--state-dir",
            state_dir,
        ]
    )
    printed = capsys.readouterr().out.strip()
    broker = SSHBroker(state_dir=state_dir)
    assert broker.get(printed).request_id == printed
    assert broker.get(printed).status == STATUS_PENDING


def test_ssh_approve_valid(state_dir, capsys):
    request_id = _new_request(state_dir)
    rc = main(["ssh-approve", request_id, "--approver", "alice", "--state-dir", state_dir])
    assert rc == 0
    broker = SSHBroker(state_dir=state_dir)
    assert broker.get(request_id).status == STATUS_APPROVED
    assert broker.get(request_id).decided_by == "alice"


def test_ssh_deny_valid(state_dir):
    request_id = _new_request(state_dir)
    rc = main(
        [
            "ssh-deny",
            request_id,
            "--reason",
            "not now",
            "--approver",
            "alice",
            "--state-dir",
            state_dir,
        ]
    )
    assert rc == 0
    broker = SSHBroker(state_dir=state_dir)
    req = broker.get(request_id)
    assert req.status == STATUS_DENIED
    assert req.decision_note == "not now"


def test_unknown_request_id_fails(state_dir):
    assert main(["ssh-approve", "nope123", "--state-dir", state_dir]) != 0
    assert main(["ssh-deny", "nope123", "--state-dir", state_dir]) != 0


def test_already_decided_fails(state_dir):
    request_id = _new_request(state_dir)
    assert main(["ssh-approve", request_id, "--state-dir", state_dir]) == 0
    assert main(["ssh-approve", request_id, "--state-dir", state_dir]) != 0
    assert main(["ssh-deny", request_id, "--state-dir", state_dir]) != 0


def test_ssh_pending_lists_only_pending(state_dir, capsys):
    kept = _new_request(state_dir)
    dropped = _new_request(state_dir, host="other.invalid")
    main(["ssh-deny", dropped, "--approver", "alice", "--state-dir", state_dir])

    capsys.readouterr()
    rc = main(["ssh-pending", "--state-dir", state_dir])
    assert rc == 0
    out = capsys.readouterr().out
    assert kept in out
    assert dropped not in out
    assert "example.invalid" in out
    assert "uptime" in out
    assert "tester" in out
    assert "task-42" in out


def test_ssh_pending_empty(state_dir, capsys):
    rc = main(["ssh-pending", "--state-dir", state_dir])
    assert rc == 0
    assert "no pending" in capsys.readouterr().out

"""Unit tests for the helpers extracted from Orchestrator._on_control."""

from __future__ import annotations

import asyncio
import json

from memnc.config import Settings
from memnc.orchestrator import Orchestrator
from memnc.schema import (
    Capability,
    ControlCommand,
    GrantLevel,
    GrantRecord,
    NodeInfo,
    TaskSnapshot,
    TaskState,
)

AGENT = "telegram-123"
_GRANTED = GrantRecord(agent_id=AGENT, level=GrantLevel.CHAIN, granted_by="root")


class _FakeMsg:
    def __init__(self, data: bytes):
        self.data = data
        self.replied: bytes | None = None

    async def respond(self, data: bytes) -> None:
        self.replied = data


class FakeBus:
    def __init__(self, grants: dict[str, GrantRecord] | None = None):
        self.snapshots: dict[str, TaskSnapshot] = {}
        self.events: list[tuple[str, str]] = []
        self.grants = grants or {}
        self.capabilities: list[Capability] = []
        self.withdrawn: list[str] = []
        self.nodes: dict[str, NodeInfo] = {}
        self.shutdowns: list[dict] = []
        self.envelopes: list[tuple[str, object]] = []
        self.nc = None  # not used in unit tests

    async def grant_read(self, agent_id):
        return self.grants.get(agent_id)

    async def get_snapshot(self, task_id):
        return self.snapshots.get(task_id)

    async def put_snapshot(self, snapshot):
        self.snapshots[snapshot.task_id] = snapshot

    async def emit_event(self, snapshot, event, detail=""):
        self.events.append((event, detail))

    async def list_capabilities(self):
        return list(self.capabilities)

    async def withdraw_capability(self, agent_id, skill=None):
        self.withdrawn.append(agent_id)

    async def set_node_paused(self, node_id, paused):
        node = self.nodes.get(node_id)
        if node is None:
            return None
        node.paused = paused
        return node

    async def publish_shutdown(self, *, node=None, reason="control"):
        self.shutdowns.append({"node": node, "reason": reason})

    async def publish_envelope(self, subject, cmd):
        self.envelopes.append((subject, cmd))


def _orch(grants=None) -> Orchestrator:
    orch = Orchestrator(Settings())
    orch.bus = FakeBus({AGENT: _GRANTED} if grants is None else grants)  # type: ignore[assignment]
    return orch


def _snapshot(state=TaskState.RECEIVED, **kw) -> TaskSnapshot:
    return TaskSnapshot(
        task_id="t-1", trace_id="tr-1", task="do the thing", state=state, **kw
    )


def _cmd(**kw) -> ControlCommand:
    base = dict(action="submit", agent_id=AGENT, task="write hello")
    base.update(kw)
    return ControlCommand(**base)


def _payload(msg: _FakeMsg) -> dict:
    assert msg.replied is not None
    return json.loads(msg.replied)


def _make_handler(name: str, calls: list):
    async def handler(cmd, message):
        calls.append(name)

    return handler


def test_dispatch_routes_every_action():
    orch = _orch()
    calls: list[str] = []
    names = [
        "submit",
        "cancel",
        "retry",
        "decide",
        "answer",
        "pause_node",
        "resume_node",
        "stop_worker",
        "shutdown",
    ]
    for name in names:
        setattr(orch, f"_control_{name}", _make_handler(name, calls))
    for action in names:
        calls.clear()
        asyncio.run(orch._dispatch_control(_cmd(action=action), _FakeMsg(b"")))
        assert calls == [action]


def test_submit_helper_records_event_and_replies():
    orch = _orch()
    snapshot = _snapshot()

    async def fake_accept(submission, source=""):
        assert submission.task == "write hello"
        assert source == f"human:{AGENT}"
        return snapshot

    orch._accept_submission = fake_accept  # type: ignore[method-assign]
    msg = _FakeMsg(b"")
    asyncio.run(orch._control_submit(_cmd(), msg))
    assert _payload(msg) == {"ok": True, "task_id": "t-1"}
    assert any(h.event == "human.submit" for h in snapshot.history)


def test_submit_helper_rejects_blank_task():
    orch = _orch()
    try:
        asyncio.run(orch._control_submit(_cmd(task="  "), _FakeMsg(b"")))
        raise AssertionError("expected ValueError")
    except ValueError as exc:
        assert "submit needs a task" in str(exc)


def test_cancel_helper_applies_cancel_event():
    orch = _orch()
    orch.bus.snapshots["t-1"] = _snapshot()
    applied: list = []

    async def fake_apply(snapshot, event):
        applied.append(event)

    orch._apply = fake_apply  # type: ignore[method-assign]
    msg = _FakeMsg(b"")
    asyncio.run(orch._control_cancel(_cmd(action="cancel", task_id="t-1", task=""), msg))
    assert _payload(msg) == {"ok": True}
    assert len(applied) == 1 and applied[0].type == "cancel"
    assert f"by {AGENT}" in applied[0].reason


def test_cancel_helper_rejects_unknown_task():
    orch = _orch()
    try:
        asyncio.run(orch._control_cancel(_cmd(action="cancel", task_id="nope", task=""), _FakeMsg(b"")))
        raise AssertionError("expected ValueError")
    except ValueError as exc:
        assert "unknown task" in str(exc)


def test_retry_helper_rejects_running_task():
    orch = _orch()
    orch.bus.snapshots["t-1"] = _snapshot(state=TaskState.CODING)
    try:
        asyncio.run(orch._control_retry(_cmd(action="retry", task_id="t-1", task=""), _FakeMsg(b"")))
        raise AssertionError("expected ValueError")
    except ValueError as exc:
        assert "FAILED/CANCELLED" in str(exc)


def test_retry_helper_requeues_with_model_override():
    orch = _orch()
    orch.bus.snapshots["t-1"] = _snapshot(state=TaskState.FAILED)
    applied: list = []
    requested: list = []

    async def fake_apply(snapshot, event):
        applied.append(event)

    async def fake_request(snapshot):
        requested.append(snapshot.task_id)

    orch._apply = fake_apply  # type: ignore[method-assign]
    orch._maybe_request_model = fake_request  # type: ignore[method-assign]
    cmd = _cmd(action="retry", task_id="t-1", task="", model_override="  qwen9  ")
    msg = _FakeMsg(b"")
    asyncio.run(orch._control_retry(cmd, msg))
    assert _payload(msg) == {"ok": True}
    snapshot = orch.bus.snapshots["t-1"]
    assert snapshot.state is TaskState.RECEIVED
    assert snapshot.model_override == "qwen9"
    assert any(h.event == "human.retry" for h in snapshot.history)
    assert ("human.retry", f"re-dispatched by {AGENT}") in orch.bus.events
    assert len(applied) == 1 and applied[0].type == "start"
    assert requested == ["t-1"]


def test_decide_helper_approves_parked_task():
    orch = _orch()
    orch.bus.snapshots["t-1"] = _snapshot(state=TaskState.WAIT_INPUT, needs_human=True)
    applied: list = []

    async def fake_apply(snapshot, event):
        applied.append(event)

    orch._apply = fake_apply  # type: ignore[method-assign]
    msg = _FakeMsg(b"")
    cmd = _cmd(action="decide", task_id="t-1", task="", approved=True)
    asyncio.run(orch._control_decide(cmd, msg))
    payload = _payload(msg)
    assert payload["ok"] is True and payload["verdict"] == "approved"
    assert orch.bus.snapshots["t-1"].needs_human is False
    assert len(applied) == 1 and applied[0].type == "human_decision"
    assert applied[0].approved is True


def test_decide_helper_rejects_unparked_and_missing_verdict():
    orch = _orch()
    orch.bus.snapshots["t-1"] = _snapshot(state=TaskState.CODING)
    try:
        asyncio.run(
            orch._control_decide(
                _cmd(action="decide", task_id="t-1", task="", approved=True), _FakeMsg(b"")
            )
        )
        raise AssertionError("expected ValueError")
    except ValueError as exc:
        assert "not parked" in str(exc)

    orch.bus.snapshots["t-1"] = _snapshot(state=TaskState.WAIT_INPUT, needs_human=True)
    try:
        asyncio.run(
            orch._control_decide(
                _cmd(action="decide", task_id="t-1", task="", approved=None), _FakeMsg(b"")
            )
        )
        raise AssertionError("expected ValueError")
    except ValueError as exc:
        assert "approved true/false" in str(exc)


def test_answer_helper_folds_text_into_task():
    orch = _orch()
    orch.bus.snapshots["t-1"] = _snapshot(
        state=TaskState.WAIT_INPUT, question="which target?"
    )
    applied: list = []

    async def fake_apply(snapshot, event):
        applied.append(event)

    orch._apply = fake_apply  # type: ignore[method-assign]
    cmd = _cmd(action="answer", task_id="t-1", task="", text="node-b")
    msg = _FakeMsg(b"")
    asyncio.run(orch._control_answer(cmd, msg))
    assert _payload(msg)["ok"] is True
    snapshot = orch.bus.snapshots["t-1"]
    assert "node-b" in snapshot.task and snapshot.question == ""
    assert len(applied) == 1 and applied[0].type == "answer"
    assert applied[0].reason == "node-b"


def test_answer_helper_requires_text_and_wait_input():
    orch = _orch()
    orch.bus.snapshots["t-1"] = _snapshot(state=TaskState.WAIT_INPUT)
    try:
        asyncio.run(
            orch._control_answer(_cmd(action="answer", task_id="t-1", task=""), _FakeMsg(b""))
        )
        raise AssertionError("expected ValueError")
    except ValueError as exc:
        assert "requires text" in str(exc)

    orch.bus.snapshots["t-1"] = _snapshot(state=TaskState.CODING)
    try:
        asyncio.run(
            orch._control_answer(
                _cmd(action="answer", task_id="t-1", task="", text="x"), _FakeMsg(b"")
            )
        )
        raise AssertionError("expected ValueError")
    except ValueError as exc:
        assert "not waiting for input" in str(exc)


def test_toggle_node_helper_pauses_and_resumes():
    orch = _orch()
    orch.bus.nodes["node-a"] = NodeInfo(node_id="node-a")
    msg = _FakeMsg(b"")
    asyncio.run(
        orch._control_toggle_node(
            _cmd(action="pause_node", agent_id=AGENT, task="", node="node-a"), msg
        )
    )
    assert _payload(msg) == {"ok": True, "node": "node-a", "paused": True}
    asyncio.run(
        orch._control_toggle_node(
            _cmd(action="resume_node", agent_id=AGENT, task="", node="node-a"), _FakeMsg(b"")
        )
    )
    assert orch.bus.nodes["node-a"].paused is False


def test_toggle_node_helper_rejects_missing_and_unknown():
    orch = _orch()
    try:
        asyncio.run(
            orch._control_toggle_node(
                _cmd(action="pause_node", agent_id=AGENT, task="", node=" "), _FakeMsg(b"")
            )
        )
        raise AssertionError("expected ValueError")
    except ValueError as exc:
        assert "needs a node name" in str(exc)

    try:
        asyncio.run(
            orch._control_toggle_node(
                _cmd(action="pause_node", agent_id=AGENT, task="", node="ghost"),
                _FakeMsg(b""),
            )
        )
        raise AssertionError("expected ValueError")
    except ValueError as exc:
        assert "unknown node ghost" in str(exc)


def test_stop_worker_helper_withdraws_only_that_node():
    orch = _orch()
    orch.bus.capabilities = [
        Capability(agent_id="a1", skill="s", node="node-a", contact="mcp://a"),
        Capability(agent_id="a2", skill="s", node="node-b", contact="mcp://b"),
        Capability(agent_id="a1", skill="t", node="node-a", contact="mcp://a"),
    ]
    msg = _FakeMsg(b"")
    asyncio.run(
        orch._control_stop_worker(
            _cmd(action="stop_worker", agent_id=AGENT, task="", node="node-a"), msg
        )
    )
    assert _payload(msg) == {"ok": True}
    assert orch.bus.withdrawn == ["a1"]  # deduplicated, node-b untouched


def test_shutdown_helper_broadcasts_with_reason():
    orch = _orch()
    asyncio.run(
        orch._control_shutdown(
            _cmd(action="shutdown", agent_id=AGENT, task="", node="node-a"), _FakeMsg(b"")
        )
    )
    asyncio.run(
        orch._control_shutdown(
            _cmd(action="shutdown", agent_id=AGENT, task="", node=""), _FakeMsg(b"")
        )
    )
    assert orch.bus.shutdowns == [
        {"node": "node-a", "reason": f"by {AGENT}"},
        {"node": None, "reason": f"by {AGENT}"},
    ]


def test_on_control_end_to_end_submit_then_cancel():
    """Regression: _on_control still parses, grant-checks and dispatches."""
    orch = _orch()
    msg = _FakeMsg(_cmd().model_dump_json().encode())
    asyncio.run(orch._on_control(msg))
    resp = _payload(msg)
    assert resp["ok"] is True and resp["task_id"] in orch.bus.snapshots
    task_id = resp["task_id"]

    msg2 = _FakeMsg(
        _cmd(action="cancel", task_id=task_id, task="").model_dump_json().encode()
    )
    asyncio.run(orch._on_control(msg2))
    assert _payload(msg2) == {"ok": True}
    assert orch.bus.snapshots[task_id].state is TaskState.CANCELLED


def test_on_control_denies_without_grant():
    orch = _orch(grants={})
    msg = _FakeMsg(_cmd().model_dump_json().encode())
    asyncio.run(orch._on_control(msg))
    assert "error" in _payload(msg)
    assert not orch.bus.snapshots

"""mesh.resources.view — MM2 'view' gate over the MODEL_MATRIX twin snapshot."""

from __future__ import annotations

import json

from memnc.config import Settings
from memnc.orchestrator import Allocator, Orchestrator
from memnc.schema import GpuHealth, NodeHealth, Role


class _FakeMsg:
    def __init__(self, data: bytes):
        self.data = data
        self.replied: bytes | None = None

    async def respond(self, data: bytes) -> None:
        self.replied = data


def _orch() -> Orchestrator:
    class _FakeBus:
        nc = None

    orch = Orchestrator(settings=Settings(), bus=_FakeBus())  # type: ignore[arg-type]
    # the twin is wired in start(); instantiate it directly for the unit test
    orch._allocator = Allocator(twin_stale_s=30)
    return orch


def _feed_twin(orch: Orchestrator) -> None:
    orch._allocator.update_health(
        NodeHealth(node="node-a", gpu=GpuHealth(vram_free_mb=8000.0, vram_total_mb=16384.0)),
        NodeHealth(node="node-b", gpu=GpuHealth(vram_free_mb=2000.0, vram_total_mb=16384.0)),
    )


def test_authorized_requester_gets_twin_snapshot():
    orch = _orch()
    _feed_twin(orch)
    msg = _FakeMsg(json.dumps({"role": Role.PLANNER.value}).encode())

    import asyncio

    asyncio.run(orch._on_resources_view(msg))

    assert msg.replied is not None
    reply = json.loads(msg.replied)
    assert reply["ok"] is True
    assert reply["error"] == ""
    nodes = {n["node"]: n for n in reply["nodes"]}
    assert set(nodes) == {"node-a", "node-b"}
    for snap in nodes.values():
        assert snap["gpu"]["vram_total_mb"] == 16384.0
        assert snap["stale"] is False
        assert snap["age_s"] is not None and snap["age_s"] >= 0.0


def test_stale_node_is_flagged():
    orch = _orch()
    orch._allocator.twin_stale_s = 0  # everything is stale immediately
    _feed_twin(orch)
    msg = _FakeMsg(json.dumps({"role": Role.PLANNER.value}).encode())

    import asyncio

    asyncio.run(orch._on_resources_view(msg))

    reply = json.loads(msg.replied)
    assert reply["ok"] is True
    assert all(n["stale"] is True for n in reply["nodes"])


def test_unauthorized_role_gets_error_reply():
    orch = _orch()
    _feed_twin(orch)
    msg = _FakeMsg(json.dumps({"role": Role.CODER.value}).encode())

    import asyncio

    asyncio.run(orch._on_resources_view(msg))

    assert msg.replied is not None
    reply = json.loads(msg.replied)
    assert "error" in reply
    assert "nodes" not in reply


def test_unknown_role_gets_error_reply():
    orch = _orch()
    msg = _FakeMsg(json.dumps({"role": "not-a-role"}).encode())

    import asyncio

    asyncio.run(orch._on_resources_view(msg))

    reply = json.loads(msg.replied)
    assert "error" in reply


def test_malformed_request_gets_error_reply():
    orch = _orch()
    msg = _FakeMsg(b"not json at all")

    import asyncio

    asyncio.run(orch._on_resources_view(msg))

    assert msg.replied is not None
    reply = json.loads(msg.replied)
    assert reply.get("error")


def test_missing_role_is_rejected():
    orch = _orch()
    msg = _FakeMsg(json.dumps({}).encode())

    import asyncio

    asyncio.run(orch._on_resources_view(msg))

    reply = json.loads(msg.replied)
    assert "error" in reply

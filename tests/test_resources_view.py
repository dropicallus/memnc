"""MM2 mesh.resources.view: request/reply resource view over the health twin."""

from __future__ import annotations

import asyncio
import json

from memnc.config import Settings
from memnc.orchestrator import Orchestrator
from memnc.schema import GpuHealth, ModelEntry, NodeHealth


class FakeMessage:
    """Captures the reply payload the handler sends via message.respond()."""

    def __init__(self):
        self.replies: list[dict] = []

    async def respond(self, data: bytes) -> None:
        self.replies.append(json.loads(data.decode()))


class FakeBus:
    """Minimal bus stand-in; the handler never touches it."""


def _orchestrator() -> Orchestrator:
    return Orchestrator(  # type: ignore[arg-type]
        settings=Settings(node_name="orchestrator"), bus=FakeBus()  # type: ignore[arg-type]
    )


def test_resources_view_reports_twin_nodes():
    orch = _orchestrator()
    orch._allocator.update_health(
        NodeHealth(
            node="node-a",
            gpu=GpuHealth(vram_total_mb=24576.0, vram_free_mb=8192.0),
            models={
                "llama3": ModelEntry(loaded=True, vram_mb=6144.0),
                "mistral": ModelEntry(loaded=False, vram_mb=0.0),
            },
        )
    )

    msg = FakeMessage()
    asyncio.run(orch._on_resources_view(msg))

    assert len(msg.replies) == 1
    payload = msg.replies[0]
    assert "collected_at" in payload
    nodes = payload["nodes"]
    assert "node-a" in nodes
    assert nodes["node-a"]["gpu"] == {
        "vram_total_mb": 24576.0,
        "vram_free_mb": 8192.0,
    }
    models = {m["name"]: m for m in nodes["node-a"]["models"]}
    assert models["llama3"]["loaded"] is True
    assert models["llama3"]["size"] == 6144.0
    assert models["mistral"]["loaded"] is False


def test_resources_view_empty_twin_replies_error():
    orch = _orchestrator()

    msg = FakeMessage()
    asyncio.run(orch._on_resources_view(msg))

    assert len(msg.replies) == 1
    payload = msg.replies[0]
    assert payload["nodes"] == {}
    assert "error" in payload

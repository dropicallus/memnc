"""MM1: the health-announce publisher populates capability-matrix fields.

Hermetic: the bus is a recording stub; the VRAM probe and the backend
/api/ps helper are monkeypatched. No live NATS or backend required.
"""

from __future__ import annotations

import asyncio
import json

import pytest

from memnc.model_manager import HealthPublisher, ModelManager

SUBJECT = "mesh.node.health.node-a"


class _RecordingBus:
    def __init__(self):
        self.published: list[tuple[str, bytes]] = []

    async def publish_envelope(self, subject: str, envelope) -> None:
        self.published.append((subject, envelope.model_dump_json().encode()))


def _manager() -> ModelManager:
    return ModelManager(node="node-a", base_url="http://x")


async def _run_one_announce(monkeypatch, bus) -> dict:
    """Drive one publish cycle and return the decoded announce payload."""
    pub = HealthPublisher(manager=_manager(), bus=bus, interval_s=0)
    stop = asyncio.Event()
    task = asyncio.create_task(pub.run(stop))
    for _ in range(50):
        if bus.published:
            break
        await asyncio.sleep(0.01)
    stop.set()
    await asyncio.wait_for(task, timeout=2)
    assert bus.published, "no health message published"
    subject, payload = bus.published[0]
    assert subject == SUBJECT
    return json.loads(payload)["payload"]


async def test_announce_carries_loaded_models_and_vram(monkeypatch):
    monkeypatch.setattr("memnc.model_manager.probe_gpus", lambda: [])
    monkeypatch.setattr(
        "memnc.model_manager.probe_vram",
        lambda: (2 * 2**30, 16 * 2**30),  # (used, total) bytes
    )
    monkeypatch.setattr(
        "memnc.model_manager.fetch_loaded_models",
        lambda base_url: [
            {
                "model": "llama3:8b",
                "vram_mb": 5120.0,
                "quantization": "Q4_K_M",
                "context_length": 8192,
            },
            {"model": "qwen2:7b", "vram_mb": 4096.0},
        ],
    )
    bus = _RecordingBus()
    payload = await _run_one_announce(monkeypatch, bus)

    # /api/ps truth merged into the models map.
    models = payload["models"]
    assert set(models) == {"llama3:8b", "qwen2:7b"}
    assert models["llama3:8b"]["loaded"] is True
    assert models["llama3:8b"]["vram_mb"] == pytest.approx(5120.0)
    assert models["llama3:8b"]["quantization"] == "Q4_K_M"
    assert models["llama3:8b"]["context_length"] == 8192
    # VRAM totals/free from the probe (MB, worst-card fallback path).
    gpu = payload["gpu"]
    assert gpu["vram_total_mb"] == pytest.approx(16 * 2**30 / 2**20)
    assert gpu["vram_free_mb"] == pytest.approx(14 * 2**30 / 2**20)
    assert payload["healthy"] is True
    assert payload["health_error"] is None


async def test_announce_degrades_when_probes_fail(monkeypatch):
    def boom(*args, **kwargs):
        raise RuntimeError("probe down")

    monkeypatch.setattr("memnc.model_manager.probe_gpus", boom)
    monkeypatch.setattr("memnc.model_manager.probe_vram", boom)
    monkeypatch.setattr("memnc.model_manager.fetch_loaded_models", boom)
    bus = _RecordingBus()
    # No exception may propagate out of the publisher loop.
    payload = await _run_one_announce(monkeypatch, bus)

    # Same subject, still published — capability fields defaulted/omitted.
    gpu = payload["gpu"]
    assert gpu["vram_total_mb"] == 0.0
    assert gpu["vram_free_mb"] == 0.0
    assert payload["models"] == {}
    assert payload["healthy"] is False
    assert "/api/ps probe failed" in (payload["health_error"] or "")
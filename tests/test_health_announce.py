"""E9/MM1: health announce carries the full capability-matrix fields.

Covers tests/test_health_announce.py scope: a NodeHealth built with every
required capability field (loaded models, vram_total, vram_used, vram_free,
roles, healthy, timestamp) serializes round-trip, the publisher emits every
required field on mesh.node.health.<node>, and the degraded case (the
/api/ps probe fails) still publishes with healthy=False instead of crashing.

Hermetic: the bus is a stub that records publishes; the interval loop runs on
a real asyncio loop with a stop event; probes are monkeypatched.
"""

from __future__ import annotations

import asyncio
import json

import pytest

from memnc.config import Settings
from memnc.model_manager import HealthPublisher, ModelManager
from memnc.schema import ModelEntry, NodeHealth


class _RecordingBus:
    def __init__(self):
        self.published: list[tuple[str, bytes]] = []

    async def publish_envelope(self, subject: str, envelope) -> None:
        self.published.append((subject, envelope.model_dump_json().encode()))


@pytest.fixture
def settings():
    return Settings(node_name="node-a", health_interval_s=0)


def _full_nodehealth() -> NodeHealth:
    """A NodeHealth populated with the complete capability-matrix fields."""
    return NodeHealth(
        node="node-a",
        ts="2026-01-01T00:00:00+00:00",
        gpu={
            "vram_total_mb": 16384.0,
            "vram_used_mb": 6144.0,
            "vram_free_mb": 10240.0,
        },
        models={
            "qwen3:8b": ModelEntry(
                loaded=True, vram_mb=5120.0, roles=["chat", "tools"]
            ),
            "nomic-embed-text": ModelEntry(
                loaded=True, vram_mb=384.0, roles=["embed"]
            ),
        },
        queue_depth=2,
        healthy=True,
    )


def test_nodehealth_capability_matrix_roundtrip():
    """Serialize -> deserialize keeps every required capability field."""
    original = _full_nodehealth()
    restored = NodeHealth.model_validate_json(original.model_dump_json())
    assert restored.node == "node-a"
    assert restored.ts == original.ts
    assert restored.gpu.vram_total_mb == pytest.approx(16384.0)
    assert restored.gpu.vram_used_mb == pytest.approx(6144.0)
    assert restored.gpu.vram_free_mb == pytest.approx(10240.0)
    assert set(restored.models) == {"qwen3:8b", "nomic-embed-text"}
    assert all(entry.loaded for entry in restored.models.values())
    assert restored.models["qwen3:8b"].roles == ["chat", "tools"]
    assert restored.healthy is True


async def _run_publisher(monkeypatch, bus, loaded_models) -> dict:
    """Drive HealthPublisher.run once with patched probes; return the envelope."""
    monkeypatch.setattr("memnc.model_manager.probe_gpus", lambda: [])
    monkeypatch.setattr(
        "memnc.model_manager.probe_vram",
        lambda: (6_000_000_000, 16_000_000_000),
    )
    def _fake_fetch(base_url):
        if isinstance(loaded_models, Exception):
            raise loaded_models
        return loaded_models

    monkeypatch.setattr(
        "memnc.model_manager.fetch_loaded_models", _fake_fetch
    )
    pub = HealthPublisher(
        manager=ModelManager(node="node-a", base_url="http://x"),
        bus=bus,
        interval_s=0,
    )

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
    assert subject == "mesh.node.health.node-a"
    return json.loads(payload)


async def test_publisher_emits_full_capability_matrix(monkeypatch, settings):
    loaded = [
        {"model": "qwen3:8b", "vram_mb": 5120.0, "roles": ["chat"]},
        {"model": "nomic-embed-text", "vram_mb": 384.0, "roles": ["embed"]},
    ]
    bus = _RecordingBus()
    doc = await _run_publisher(monkeypatch, bus, loaded)

    payload = doc["payload"]
    assert doc["kind"] == "health"
    assert payload["node"] == "node-a"
    # loaded models with roles
    assert payload["models"]["qwen3:8b"]["loaded"] is True
    assert payload["models"]["qwen3:8b"]["roles"] == ["chat"]
    assert payload["models"]["nomic-embed-text"]["loaded"] is True
    assert payload["models"]["nomic-embed-text"]["roles"] == ["embed"]
    # vram numbers
    assert payload["gpu"]["vram_total_mb"] == pytest.approx(
        16_000_000_000 / 2**20, rel=1e-3
    )
    assert payload["gpu"]["vram_used_mb"] == pytest.approx(
        6_000_000_000 / 2**20, rel=1e-3
    )
    assert payload["gpu"]["vram_free_mb"] == pytest.approx(
        (16_000_000_000 - 6_000_000_000) / 2**20, rel=1e-3
    )
    # health flag and timestamp
    assert payload["healthy"] is True
    assert payload["ts"]


async def test_publisher_degraded_when_api_ps_probe_fails(monkeypatch, settings):
    """A raising /api/ps probe still publishes: healthy=False, never crashes."""
    bus = _RecordingBus()
    doc = await _run_publisher(monkeypatch, bus, RuntimeError("/api/ps down"))

    payload = doc["payload"]
    assert doc["kind"] == "health"
    assert payload["node"] == "node-a"
    assert payload["healthy"] is False
    assert payload["models"] == {}
    assert payload["gpu"]["vram_total_mb"] == pytest.approx(
        16_000_000_000 / 2**20, rel=1e-3
    )
    assert payload["ts"]


def test_model_entry_capability_fields_roundtrip():
    """MM1 additions (context_length, quantization) serialize optionally."""
    entry = ModelEntry(
        loaded=True,
        vram_mb=5120.0,
        roles=["chat"],
        context_length=32768,
        quantization="Q4_K_M",
    )
    restored = ModelEntry.model_validate_json(entry.model_dump_json())
    assert restored.context_length == 32768
    assert restored.quantization == "Q4_K_M"
    # Older announces without the new fields stay valid (backward compatible).
    legacy = ModelEntry.model_validate_json('{"loaded": true, "vram_mb": 1.0}')
    assert legacy.context_length is None
    assert legacy.quantization is None


def test_nodehealth_capability_additions_are_optional():
    """roles/health_error default so existing subscribers keep working."""
    h = NodeHealth(node="node-a")
    assert h.roles == []
    assert h.health_error is None
    restored = NodeHealth.model_validate_json(h.model_dump_json())
    assert restored.health_error is None


def test_collect_health_sets_health_error_when_ps_probe_fails(monkeypatch):
    """Degraded announce: healthy=False and health_error explains why."""
    monkeypatch.setattr("memnc.model_manager.probe_gpus", lambda: [])
    monkeypatch.setattr("memnc.model_manager.probe_vram", lambda: (0, 16 << 30))

    def boom(base_url):
        raise RuntimeError("/api/ps down")

    monkeypatch.setattr("memnc.model_manager.fetch_loaded_models", boom)
    from memnc.model_manager import ModelManager

    h = ModelManager(node="node-a", base_url="http://x").collect_health()
    assert h.healthy is False
    assert h.health_error is not None
    assert "/api/ps" in h.health_error
    assert h.models == {}


def test_collect_health_carries_ps_capability_fields(monkeypatch):
    """Loaded models report context_length/quantization from /api/ps."""
    monkeypatch.setattr("memnc.model_manager.probe_gpus", lambda: [])
    monkeypatch.setattr("memnc.model_manager.probe_vram", lambda: (0, 16 << 30))
    loaded = [
        {
            "model": "qwen3:8b",
            "vram_mb": 5120.0,
            "roles": ["chat"],
            "context_length": 32768,
            "quantization": "Q4_K_M",
        }
    ]
    monkeypatch.setattr(
        "memnc.model_manager.fetch_loaded_models", lambda base_url: loaded
    )
    from memnc.model_manager import ModelManager

    h = ModelManager(node="node-a", base_url="http://x").collect_health()
    entry = h.models["qwen3:8b"]
    assert entry.context_length == 32768
    assert entry.quantization == "Q4_K_M"
    assert h.health_error is None
    assert h.healthy is True

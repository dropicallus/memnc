"""Capability-matrix tests for the mesh.node.health payload.

Covers: backward compatibility of NodeHealth, the full capability field set
(node id, roles, loaded models from /api/ps, VRAM, health, timestamp) and
JSON round-trips for both new and old-style announces.
"""

from __future__ import annotations

from memnc.schema import LoadedModel, NodeHealth


def test_node_health_defaults_backward_compatible():
    """A bare NodeHealth keeps all pre-existing defaults and exposes the
    new capability fields with their optional defaults."""
    n = NodeHealth(node="node-a")
    assert n.node == "node-a"
    assert n.ts  # default factory fills the timestamp
    assert n.queue_depth == 0
    assert n.serving == "llauncher"
    assert n.healthy is True
    # Capability additions default to empty/None.
    assert n.node_id is None
    assert n.roles == []
    assert n.loaded_models == []
    assert n.vram_total is None
    assert n.vram_used is None
    assert n.vram_free is None
    assert n.health_error is None
    assert n.timestamp is None
    dumped = n.model_dump()
    for key in (
        "node",
        "ts",
        "gpu",
        "models",
        "queue_depth",
        "serving",
        "healthy",
        "node_id",
        "roles",
        "loaded_models",
        "vram_total",
        "vram_used",
        "vram_free",
        "health_error",
        "timestamp",
    ):
        assert key in dumped, key


def test_node_health_full_mm1_payload_round_trip():
    """Full capability-matrix announce survives a JSON round-trip."""
    n = NodeHealth(
        node="node-a",
        node_id="node-a",
        roles=["planner", "coder"],
        loaded_models=[
            LoadedModel(
                name="qwen2.5:7b",
                context_length=32768,
                quantization="q4_k_m",
            ),
            LoadedModel(name="gemma-31b", roles=["critic"]),
        ],
        vram_total=16384,
        vram_used=4384,
        vram_free=12000,
        healthy=False,
        health_error="probe degraded",
        timestamp="2026-01-01T00:00:00+00:00",
    )
    payload = n.model_dump_json()
    back = NodeHealth.model_validate_json(payload)
    assert back == n
    assert back.node_id == "node-a"
    assert back.roles == ["planner", "coder"]
    assert [m.name for m in back.loaded_models] == ["qwen2.5:7b", "gemma-31b"]
    assert back.loaded_models[0].context_length == 32768
    assert back.loaded_models[0].quantization == "q4_k_m"
    assert back.vram_total == 16384
    assert back.vram_used == 4384
    assert back.vram_free == 12000
    assert back.healthy is False
    assert back.health_error == "probe degraded"
    assert back.timestamp == "2026-01-01T00:00:00+00:00"


def test_legacy_announce_json_still_validates():
    """An announce without any capability fields (old publisher) still validates."""
    legacy = '{"node": "node-b", "queue_depth": 2}'
    n = NodeHealth.model_validate_json(legacy)
    assert n.node == "node-b"
    assert n.queue_depth == 2
    assert n.healthy is True
    assert n.loaded_models == []
    assert n.vram_free is None
    assert n.health_error is None


def test_loaded_model_minimal():
    m = LoadedModel(name="x")
    assert m.name == "x"
    assert m.context_length is None
    assert m.quantization is None
    assert m.roles == []

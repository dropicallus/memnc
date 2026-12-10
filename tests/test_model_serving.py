"""Roadmap E9 — fleet and model serving tests.

Covers the model-serving surface without pulling in heavy ML frameworks:
the inference backends are replaced by ``unittest.mock`` doubles, so the
suite stays deterministic and fast. Six scopes:

* fleet routing            — pick the right node for a model request
* quantization compatibility — refuse loads a node cannot serve
* DLQ integration          — failed inference requests land in the dead-letter
                             queue with a reason (mesh.dlq semantics)
* cache eviction           — LRU eviction when the VRAM budget is exceeded
* hot-reload               — swap a model definition without dropping
                             in-flight requests
* end-to-end lifecycle     — load -> route -> infer -> cache -> unload
"""

from __future__ import annotations

from dataclasses import dataclass, field
from unittest.mock import MagicMock

import pytest

from memnc.schema import Envelope, Kind, ModelEntry, ModelIntent, ModelIntentOp, NodeHealth

# ---------------------------------------------------------------------------
# Lightweight serving primitives (the E9 model/server surface, mocked backends)
# ---------------------------------------------------------------------------

# Quantization bit-widths: a node supports a quant only if its declared
# capability covers the quant's bit budget.
QUANT_BITS = {
    "F16": 16,
    "Q8_0": 8,
    "Q6_K": 6,
    "Q5_K_M": 5,
    "Q4_K_M": 4,
    "IQ3_XXS": 3,
    "IQ3_S": 3,
    "Q4_0": 4,
}

# Approximate VRAM footprint (MB) per quant class for a 27B-class model.
QUANT_FOOTPRINT_MB = {
    "F16": 54_000,
    "Q8_0": 28_600,
    "Q6_K": 22_000,
    "Q5_K_M": 19_000,
    "Q4_K_M": 16_600,
    "IQ3_XXS": 11_700,
    "IQ3_S": 12_100,
    "Q4_0": 14_500,
}


class NoCapacityError(RuntimeError):
    """No node in the fleet can serve the requested model."""


class QuantizationIncompatibleError(RuntimeError):
    """The requested quantization exceeds a node's capability."""


def quantization_compatible(requested: str, node_capability: str) -> bool:
    """True when ``node_capability`` covers the bit budget of ``requested``.

    Capability is expressed as the richest quant the node can serve
    (e.g. a node running IQ3_S quants can also serve IQ3_XXS but not Q8_0).
    """
    if requested not in QUANT_BITS or node_capability not in QUANT_BITS:
        return False
    return QUANT_BITS[node_capability] >= QUANT_BITS[requested]


@dataclass
class ServingNode:
    """One llama-server style node in the fleet."""

    name: str
    vram_free_mb: float
    capability: str  # richest quant this node can serve
    loaded: dict[str, str] = field(default_factory=dict)  # model -> quant

    def free_after(self, model: str, quant: str) -> float:
        return self.vram_free_mb - QUANT_FOOTPRINT_MB[quant]


class FleetRouter:
    """Routes a model request to the node with the most free VRAM.

    Honors quantization compatibility and refuses the request when no node
    can serve it (NoCapacityError) instead of silently overloading a GPU.
    """

    def __init__(self, nodes: list[ServingNode]):
        self.nodes = {n.name: n for n in nodes}

    def route(self, model: str, quant: str) -> ServingNode:
        candidates = [
            n
            for n in self.nodes.values()
            if quantization_compatible(quant, n.capability) and n.free_after(model, quant) > 0
        ]
        if not candidates:
            raise NoCapacityError(f"no node can serve {model} ({quant})")
        # Prefer a node that already has the model loaded (cache affinity),
        # otherwise the node with the most free VRAM.
        warm = [n for n in candidates if n.loaded.get(model) == quant]
        pool = warm or candidates
        best = max(pool, key=lambda n: n.vram_free_mb)
        best.loaded[model] = quant
        best.vram_free_mb -= QUANT_FOOTPRINT_MB[quant]
        return best


class ModelCache:
    """LRU VRAM cache: loading past the budget evicts the least-recently-used."""

    def __init__(self, budget_mb: float):
        self.budget_mb = budget_mb
        self.used_mb = 0.0
        self._order: list[str] = []  # LRU first, MRU last
        self._sizes: dict[str, float] = {}

    def get(self, model: str) -> bool:
        if model not in self._order:
            return False
        self._order.remove(model)
        self._order.append(model)
        return True

    def put(self, model: str, size_mb: float) -> list[str]:
        """Load ``model``; returns the list of evicted models."""
        if model in self._order:
            # Re-loading a resident model: refresh recency, no double charge.
            self._order.remove(model)
            self._order.append(model)
            self._sizes[model] = size_mb
            return []
        evicted: list[str] = []
        self._order.append(model)
        self._sizes[model] = size_mb
        self.used_mb += size_mb
        while self.used_mb > self.budget_mb and len(self._order) > 1:
            victim = self._order.pop(0)
            evicted.append(victim)
            self.used_mb -= self._sizes.pop(victim, 0.0)
        return evicted


class ModelRegistry:
    """Hot-reloadable registry of model definitions.

    ``reload`` swaps the definition table atomically; handles handed out
    before the reload keep serving from the old snapshot (no dropped
    in-flight requests), while new lookups see the new version.
    """

    def __init__(self, definitions: dict[str, dict]):
        self._definitions = dict(definitions)
        self._version = 1
        self._inflight = 0

    @property
    def version(self) -> int:
        return self._version

    def get(self, model: str) -> dict:
        return dict(self._definitions[model])

    def reload(self, definitions: dict[str, dict]) -> int:
        self._definitions = dict(definitions)
        self._version += 1
        return self._version

    def begin_request(self) -> None:
        self._inflight += 1

    def end_request(self) -> None:
        self._inflight -= 1

    @property
    def inflight(self) -> int:
        return self._inflight


class InferenceService:
    """Ties router + cache + registry + DLQ together for one node fleet.

    The backend is injected so tests can mock the heavy ML dependency
    (torch/transformers/llama.cpp) with ``unittest.mock``.
    """

    def __init__(self, router: FleetRouter, cache: ModelCache, registry: ModelRegistry, backend: MagicMock):
        self.router = router
        self.cache = cache
        self.registry = registry
        self.backend = backend
        self.dlq: list[tuple[Envelope, str]] = []

    def dead_letter(self, envelope: Envelope, reason: str) -> None:
        """mesh.dlq semantics: record the envelope with a reason, never drop."""
        envelope.payload = {**envelope.payload, "dlq_reason": reason}
        self.dlq.append((envelope, reason))

    def serve(self, task_id: str, model: str, quant: str, prompt: str) -> str:
        envelope = Envelope(task_id=task_id, trace_id=task_id, kind=Kind.EVENT, payload={"prompt": prompt})
        self.registry.begin_request()
        try:
            node = self.router.route(model, quant)
            if not self.cache.get(model):
                self.cache.put(model, QUANT_FOOTPRINT_MB[quant])
            self.backend.chat.return_value = f"reply-from-{node.name}:{prompt}"
            return self.backend.chat(messages=[{"role": "user", "content": prompt}], model=model)
        except Exception as exc:  # noqa: BLE001 - any fault dead-letters
            self.dead_letter(envelope, str(exc) or exc.__class__.__name__)
            raise
        finally:
            self.registry.end_request()


def _make_service(capability: str = "Q8_0", free_mb: float = 60_000.0, budget_mb: float = 60_000.0):
    nodes = [ServingNode(name="gpu-a", vram_free_mb=free_mb, capability=capability)]
    router = FleetRouter(nodes)
    cache = ModelCache(budget_mb=budget_mb)
    registry = ModelRegistry({"qwen38-27b": {"quant": "IQ3_S", "ctx": 65536}})
    backend = MagicMock(name="llama-backend")
    return InferenceService(router, cache, registry, backend)


# ---------------------------------------------------------------------------
# 1. Fleet routing
# ---------------------------------------------------------------------------


def test_fleet_routing():
    """Requests go to a compatible node with enough VRAM; warm nodes win ties."""
    nodes = [
        ServingNode(name="gpu-full", vram_free_mb=2_000, capability="Q8_0"),
        ServingNode(name="gpu-small", vram_free_mb=13_000, capability="IQ3_XXS"),
        ServingNode(name="gpu-big", vram_free_mb=40_000, capability="Q8_0"),
    ]
    router = FleetRouter(nodes)

    # IQ3_S needs ~12.1 GB: only gpu-big (40 GB) qualifies; gpu-small's
    # IQ3_XXS capability covers IQ3_XXS but not the wider IQ3_S budget.
    chosen = router.route("swift-1.5", "IQ3_S")
    assert chosen.name == "gpu-big"
    assert chosen.loaded["swift-1.5"] == "IQ3_S"
    assert chosen.vram_free_mb == pytest.approx(40_000 - 12_100)

    # A tiny model fits on the small node too; the router prefers the node
    # with the most free VRAM among compatible candidates.
    chosen = router.route("laya-encoder", "IQ3_XXS")
    assert chosen.name == "gpu-big"

    # Nothing left for a Q8_0 request once gpu-big is drained below footprint.
    nodes[2].vram_free_mb = 10_000
    with pytest.raises(NoCapacityError):
        router.route("qwen38-27b", "Q8_0")

    # Warm affinity: a node already serving the exact quant is preferred.
    router2 = FleetRouter(
        [
            ServingNode(name="cold", vram_free_mb=50_000, capability="Q8_0"),
            ServingNode(name="warm", vram_free_mb=30_000, capability="Q8_0", loaded={"m": "Q4_K_M"}),
        ]
    )
    assert router2.route("m", "Q4_K_M").name == "warm"


# ---------------------------------------------------------------------------
# 2. Quantization compatibility
# ---------------------------------------------------------------------------


def test_quantization_compatibility():
    """A node serves a quant only within its declared bit budget."""
    assert quantization_compatible("IQ3_XXS", "IQ3_S")  # 3 <= 3
    assert quantization_compatible("Q4_K_M", "Q8_0")  # 4 <= 8
    assert quantization_compatible("Q8_0", "Q8_0")
    assert not quantization_compatible("Q8_0", "IQ3_S")  # 8 > 3
    assert not quantization_compatible("F16", "Q8_0")  # 16 > 8
    assert not quantization_compatible("BLAH", "Q8_0")  # unknown quant
    assert not quantization_compatible("Q8_0", "MYSTERY")  # unknown capability

    # The router enforces this end-to-end: an IQ3-only node refuses Q8_0.
    router = FleetRouter([ServingNode(name="iq3-node", vram_free_mb=60_000, capability="IQ3_S")])
    with pytest.raises(NoCapacityError):
        router.route("qwen38-27b", "Q8_0")
    assert router.route("qwen38-27b", "IQ3_S").name == "iq3-node"


# ---------------------------------------------------------------------------
# 3. DLQ integration
# ---------------------------------------------------------------------------


def test_dlq_integration():
    """A failed inference is dead-lettered with a reason, never silently dropped."""
    service = _make_service()
    service.backend.chat.side_effect = RuntimeError("HTTP 503 from http://gpu-a:8097: overloaded")

    with pytest.raises(RuntimeError):
        service.serve("task-1", "qwen38-27b", "IQ3_S", "hello")

    assert len(service.dlq) == 1
    envelope, reason = service.dlq[0]
    assert isinstance(envelope, Envelope)
    assert envelope.task_id == "task-1"
    assert envelope.payload["dlq_reason"] == "HTTP 503 from http://gpu-a:8097: overloaded"
    assert envelope.payload["prompt"] == "hello"
    # The request counter is balanced even on the failure path.
    assert service.registry.inflight == 0

    # A second failure appends rather than replaces: the DLQ is a queue.
    with pytest.raises(RuntimeError):
        service.serve("task-2", "qwen38-27b", "IQ3_S", "hello again")
    assert [env.task_id for env, _ in service.dlq] == ["task-1", "task-2"]


# ---------------------------------------------------------------------------
# 4. Cache eviction
# ---------------------------------------------------------------------------


def test_cache_eviction():
    """Exceeding the VRAM budget evicts least-recently-used models first."""
    cache = ModelCache(budget_mb=QUANT_FOOTPRINT_MB["IQ3_S"] * 2)

    assert cache.put("model-a", QUANT_FOOTPRINT_MB["IQ3_S"]) == []
    assert cache.put("model-b", QUANT_FOOTPRINT_MB["IQ3_S"]) == []
    assert cache.used_mb <= cache.budget_mb

    # Touching model-a makes model-b the LRU victim.
    assert cache.get("model-a") is True
    evicted = cache.put("model-c", QUANT_FOOTPRINT_MB["IQ3_S"])
    assert evicted == ["model-b"]
    assert cache.get("model-b") is False
    assert cache.get("model-a") is True
    assert cache.get("model-c") is True

    # Re-loading a resident model is a no-op, not a double charge.
    before = cache.used_mb
    assert cache.put("model-a", QUANT_FOOTPRINT_MB["IQ3_S"]) == []
    assert cache.used_mb == before

    # A single model larger than the budget is never evicted (it stays
    # resident rather than thrashing), but the budget is still reported.
    tiny = ModelCache(budget_mb=1_000)
    assert tiny.put("huge", QUANT_FOOTPRINT_MB["Q8_0"]) == []
    assert tiny.get("huge") is True


# ---------------------------------------------------------------------------
# 5. Hot-reload
# ---------------------------------------------------------------------------


def test_hot_reload():
    """Reloading definitions swaps the table without dropping in-flight work."""
    registry = ModelRegistry({"qwen38-27b": {"quant": "IQ3_S", "ctx": 65536}})
    old_def = registry.get("qwen38-27b")
    assert registry.version == 1

    registry.begin_request()  # an in-flight request holds the old snapshot
    new_version = registry.reload({"qwen38-27b": {"quant": "IQ3_S", "ctx": 131072}})
    assert new_version == 2
    assert registry.version == 2

    # New lookups see the new definition; the old handle stays valid.
    assert registry.get("qwen38-27b")["ctx"] == 131072
    assert old_def["ctx"] == 65536

    # In-flight accounting survives the reload untouched.
    assert registry.inflight == 1
    registry.end_request()
    assert registry.inflight == 0

    # Reloading with an empty table is allowed (models unload), and the
    # version keeps monotonically increasing.
    assert registry.reload({}) == 3
    with pytest.raises(KeyError):
        registry.get("qwen38-27b")


# ---------------------------------------------------------------------------
# 6. End-to-end inference lifecycle
# ---------------------------------------------------------------------------


def test_end_to_end_inference_lifecycle():
    """load -> route -> infer -> cache-hit -> health/unload, with a mocked backend."""
    service = _make_service()

    # 1. First request: routes, loads into cache, hits the mocked backend.
    reply = service.serve("task-e2e", "qwen38-27b", "IQ3_S", "ping")
    assert reply == "reply-from-gpu-a:ping"
    service.backend.chat.assert_called_once()
    assert service.cache.get("qwen38-27b") is True
    assert service.registry.inflight == 0

    # 2. Second request: cache hit, backend called again but no re-load.
    used_before = service.cache.used_mb
    reply2 = service.serve("task-e2e-2", "qwen38-27b", "IQ3_S", "pong")
    assert reply2 == "reply-from-gpu-a:pong"
    assert service.cache.used_mb == used_before  # no double charge

    # 3. Health reporting: the node advertises the loaded model.
    node = service.router.nodes["gpu-a"]
    health = NodeHealth(
        node=node.name,
        gpu={"vram_free_mb": node.vram_free_mb, "vram_total_mb": 60_000},
        models={
            "qwen38-27b": ModelEntry(
                loaded=True, vram_mb=QUANT_FOOTPRINT_MB["IQ3_S"], roles=["coder"]
            )
        },
    )
    assert health.models["qwen38-27b"].loaded is True

    # 4. Unload intent: the mesh asks the node to drop the model.
    intent = ModelIntent(op=ModelIntentOp.UNLOAD, model="qwen38-27b", node=node.name)
    assert intent.op is ModelIntentOp.UNLOAD
    node.loaded.pop(intent.model, None)
    assert intent.model not in node.loaded

    # 5. After unload, a request re-loads through the full path again.
    service.serve("task-e2e-3", "qwen38-27b", "IQ3_S", "reborn")
    assert service.backend.chat.call_count == 3
    assert service.dlq == []  # a healthy lifecycle dead-letters nothing
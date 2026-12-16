"""model intents (load/unload/drain/ensure) map onto llauncher MCP tools.

Fake-MCP records every tool call; drain must stop every running model.
"""

from __future__ import annotations

import threading
import time

import pytest

from memnc.model_manager import ModelManager
from memnc.schema import ModelIntentOp


class _FakeMCP:
    def __init__(self, models):
        self.calls: list[tuple[str, dict]] = []
        self._models = models

    def call(self, name, arguments=None):
        self.calls.append((name, arguments or {}))
        if name == "list_models":
            return self._models
        if name == "validate_models":
            return {"ok": True}
        return {"ok": True}

    def close(self):
        pass


def _registry():
    """llauncher list_models shape: one running, one stopped."""
    return {
        "models": [
            {
                "identification": {"name": "coder-7b"},
                "status": {"state": "running", "port": 8097},
            },
            {
                "identification": {"name": "critic-3b"},
                "status": {"state": "stopped"},
            },
        ]
    }


@pytest.fixture
def manager():
    return ModelManager(node="node-a", base_url="http://x")


async def test_load_calls_start_server(manager):
    mcp = _FakeMCP(_registry())
    result = manager.handle_intent(
        ModelIntentOp.LOAD, model="critic-3b", mcp=mcp, port=8098
    )
    assert result["ok"] is True
    assert ("start_server", {"model_name": "critic-3b", "port": 8098}) in mcp.calls


async def test_load_unknown_model_is_rejected(manager):
    mcp = _FakeMCP(_registry())
    result = manager.handle_intent(ModelIntentOp.LOAD, model="nope", mcp=mcp)
    assert result["ok"] is False
    assert result["reason"] == "unknown_model"
    assert not any(name == "start_server" for name, _ in mcp.calls)


async def test_unload_stops_running_port(manager):
    mcp = _FakeMCP(_registry())
    result = manager.handle_intent(ModelIntentOp.UNLOAD, model="coder-7b", mcp=mcp)
    assert result["ok"] is True
    assert ("stop_server", {"port": 8097}) in mcp.calls


async def test_unload_not_running_is_idempotent(manager):
    mcp = _FakeMCP(_registry())
    result = manager.handle_intent(ModelIntentOp.UNLOAD, model="critic-3b", mcp=mcp)
    assert result["ok"] is True
    assert result["reason"] == "not_running"


async def test_drain_stops_every_running_model(manager):
    mcp = _FakeMCP(_registry())
    result = manager.handle_intent(ModelIntentOp.DRAIN, mcp=mcp)
    assert result["ok"] is True
    stopped = [a.get("port") for n, a in mcp.calls if n == "stop_server"]
    assert stopped == [8097]


async def test_ensure_validates_then_starts(manager):
    mcp = _FakeMCP(_registry())
    result = manager.handle_intent(
        ModelIntentOp.ENSURE, model="critic-3b", mcp=mcp, port=8098
    )
    assert result["ok"] is True
    names = [n for n, _ in mcp.calls]
    assert names.index("validate_models") < names.index("start_server")


async def test_missing_model_for_load_is_rejected(manager):
    mcp = _FakeMCP(_registry())
    result = manager.handle_intent(ModelIntentOp.LOAD, mcp=mcp)
    assert result["ok"] is False
    assert result["reason"] == "bad_request"


# --- Baustein 3: mesh.model.intent channel (IntentListener) ----------


class _FakeNats:
    """Mirrors the exact surface IntentListener uses: nc.subscribe(cb=...)."""

    def __init__(self):
        self.handlers = {}

    async def subscribe(self, subject, cb=None, **k):
        self.handlers[subject] = cb
        return _Sub()

    async def dispatch(self, subject, data):
        if subject in self.handlers:
            await self.handlers[subject](type("M", (), {"data": data, "subject": subject})())


class _FakeBus:
    def __init__(self):
        self.nc = _FakeNats()


class _Sub:
    async def unsubscribe(self):
        pass


from memnc.schema import Envelope, Kind, ModelIntent  # noqa: E402


def _intent_bytes(**fields):
    intent = ModelIntent(op=ModelIntentOp.ENSURE, model="critic-3b", **fields)
    return Envelope(
        task_id="model", trace_id="tr", kind=Kind.COMMAND, node=intent.node,
        payload={"intent": intent.model_dump()},
    ).model_dump_json().encode()


async def test_listener_dispatches_ensure_to_manager(manager):
    mcp = _FakeMCP(_registry())
    from memnc.model_manager import IntentListener

    bus = _FakeBus()
    listener = IntentListener(manager=manager, mcp=mcp, bus=bus, node="node-a")
    await listener.subscribe()
    assert listener.subscribed is True
    await bus.nc.dispatch("mesh.model.intent", _intent_bytes())
    names = [n for n, _ in mcp.calls]
    assert "start_server" in names
    assert "validate_models" in names


async def test_listener_ignores_intent_for_other_node(manager):
    mcp = _FakeMCP(_registry())
    from memnc.model_manager import IntentListener

    bus = _FakeBus()
    listener = IntentListener(manager=manager, mcp=mcp, bus=bus, node="node-a")
    await listener.subscribe()
    # Intent explicitly targeting node-b must not run on node-a.
    await bus.nc.dispatch("mesh.model.intent", _intent_bytes(node="node-b"))
    assert mcp.calls == []


async def test_listener_tolerates_unparseable_message(manager):
    mcp = _FakeMCP(_registry())
    from memnc.model_manager import IntentListener

    bus = _FakeBus()
    listener = IntentListener(manager=manager, mcp=mcp, bus=bus, node="node-a")
    await listener.subscribe()
    await bus.nc.dispatch("mesh.model.intent", b"not json")
    assert mcp.calls == []  # must not crash, just ignored


async def test_listener_subscribe_failure_is_failsoft(manager):
    mcp = _FakeMCP(_registry())
    from memnc.model_manager import IntentListener

    class _NoSubscribeBus:
        class nc:
            async def subscribe(self, subject, cb=None, **k):
                raise OSError("no nats")

    listener = IntentListener(manager=manager, mcp=mcp, bus=_NoSubscribeBus(), node="node-a")
    await listener.subscribe()  # must not raise
    assert listener.subscribed is False


# -- P0.2: one load slot, llauncher's VRAM verdict decides ------------------


def _report(name, *, vram_reason=None, weights_ok=True):
    verdicts = [{"check": "weights", "ok": weights_ok, "reason": "" if weights_ok else "bad", "advisory": False}]
    if vram_reason is not None:
        verdicts.append(
            {"check": "vram", "ok": False, "reason": vram_reason, "advisory": True}
        )
    return {
        "ok": weights_ok,
        "models": [
            {
                "name": name,
                "ok": weights_ok,
                "size_bytes": 13_300_000_000,
                "verdicts": verdicts,
            }
        ],
    }


class _ValidatingMCP(_FakeMCP):
    def __init__(self, models, report, *, start_delay: float = 0.0):
        super().__init__(models)
        self._report = report
        self._start_delay = start_delay
        self.in_flight = 0
        self.max_in_flight = 0
        self._guard = threading.Lock()

    def call(self, name, arguments=None):
        if name == "validate_models":
            self.calls.append((name, arguments or {}))
            return self._report
        if name == "start_server":
            with self._guard:
                self.in_flight += 1
                self.max_in_flight = max(self.max_in_flight, self.in_flight)
            try:
                time.sleep(self._start_delay)
                return super().call(name, arguments)
            finally:
                with self._guard:
                    self.in_flight -= 1
        return super().call(name, arguments)


def test_validation_is_scoped_to_the_requested_model(manager):
    """validate_models takes `names`; `model_name` made it validate everything."""
    mcp = _ValidatingMCP(_registry(), _report("critic-3b"))
    manager.handle_intent(ModelIntentOp.ENSURE, model="critic-3b", mcp=mcp, port=8098)
    args = next(a for n, a in mcp.calls if n == "validate_models")
    assert args["names"] == ["critic-3b"]
    assert args["vram"] is True


def test_measured_vram_shortfall_blocks_the_start(manager):
    """13.3 GB into a card with 15.3 GB already taken: don't spawn."""
    mcp = _ValidatingMCP(
        _registry(),
        _report("critic-3b", vram_reason="insufficient VRAM: need ~15000 MiB, best free device has 900 MiB"),
    )
    result = manager.handle_intent(ModelIntentOp.LOAD, model="critic-3b", mcp=mcp, port=8098)
    assert result["ok"] is False
    assert result["reason"] == "insufficient-vram"
    assert not any(n == "start_server" for n, _ in mcp.calls)


def test_unverifiable_vram_does_not_freeze_the_lane(manager):
    """A missing GPU tool is a telemetry gap, not a shortfall."""
    mcp = _ValidatingMCP(
        _registry(),
        _report("critic-3b", vram_reason="cannot verify VRAM headroom: no device data"),
    )
    result = manager.handle_intent(ModelIntentOp.LOAD, model="critic-3b", mcp=mcp, port=8098)
    assert result["ok"] is True
    assert any(n == "start_server" for n, _ in mcp.calls)


def test_broken_weights_block_the_start(manager):
    mcp = _ValidatingMCP(_registry(), _report("critic-3b", weights_ok=False))
    result = manager.handle_intent(ModelIntentOp.LOAD, model="critic-3b", mcp=mcp, port=8098)
    assert result["ok"] is False
    assert result["reason"] == "precondition-failed"
    assert not any(n == "start_server" for n, _ in mcp.calls)


def test_second_start_while_one_is_in_flight_is_refused(manager):
    mcp = _ValidatingMCP(_registry(), _report("critic-3b"), start_delay=0.3)
    results: list[dict] = []

    def first():
        results.append(
            manager.handle_intent(ModelIntentOp.LOAD, model="critic-3b", mcp=mcp, port=8098)
        )

    t = threading.Thread(target=first)
    t.start()
    time.sleep(0.05)
    second = manager.handle_intent(ModelIntentOp.LOAD, model="coder-7b", mcp=mcp, port=8099)
    t.join()

    assert second["ok"] is False
    assert second["reason"] == "vram-slot-busy"
    assert [n for n, _ in mcp.calls].count("start_server") == 1
    assert mcp.max_in_flight == 1


def test_unload_is_not_blocked_by_a_held_load_slot(manager):
    """Stopping must stay possible while a load runs — that is the escape."""
    mcp = _FakeMCP(_registry())
    assert manager._load_slot.acquire(blocking=False)
    try:
        result = manager.handle_intent(ModelIntentOp.UNLOAD, model="coder-7b", mcp=mcp)
        assert result["ok"] is True
    finally:
        manager._load_slot.release()

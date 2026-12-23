"""Unit tests for $SRV service discovery (no live NATS server required)."""

from __future__ import annotations

import asyncio

from memnc.discovery import CACHE_KEY_PREFIX, ServiceDiscovery, ServiceEndpoint
from memnc.schema import ROSTER_BUCKET


class FakeMsg:
    def __init__(self, data: bytes):
        self.data = data


class FakeNATS:
    """Minimal nats-aio stand-in: routes requests by subject."""

    def __init__(
        self, responders: dict[str, bytes] | None = None, timeout_subjects: set[str] | None = None
    ):
        self.responders = responders or {}
        self.timeout_subjects = timeout_subjects or set()
        self.calls: list[tuple[str, bytes]] = []

    async def request(self, subject: str, payload: bytes, timeout: float | None = None) -> FakeMsg:
        self.calls.append((subject, payload))
        if subject in self.timeout_subjects:
            raise TimeoutError()
        if subject in self.responders:
            return FakeMsg(self.responders[subject])
        raise TimeoutError()


class FakeKV:
    """Minimal JetStream KV bucket stand-in keyed by roster cache keys."""

    def __init__(self):
        self.store: dict[str, bytes] = {}

    async def put(self, key: str, value: bytes) -> str:
        self.store[key] = value
        return "ok"

    async def get(self, key: str):
        if key not in self.store:
            return None
        return type("Entry", (), {"value": self.store[key]})()

    async def keys(self, prefix: str | None = None):
        return [k for k in self.store if prefix is None or k.startswith(prefix)]


def run(coro):
    return asyncio.run(coro)


def test_discover_services_returns_endpoints():
    subject = "$SRV.chat.discover"
    nc = FakeNATS(responders={subject: b"{}"})
    d = ServiceDiscovery(nc=nc, kv=FakeKV())
    d.register_service("chat")
    endpoints = run(d.discover_services())
    assert len(endpoints) == 1
    assert endpoints[0].name == "chat"
    assert endpoints[0].subject == subject
    assert endpoints[0].reachable is True


def test_discover_falls_back_to_roster_cache_when_unreachable():
    kv = FakeKV()
    kv.store[f"{CACHE_KEY_PREFIX}chat"] = (
        ServiceEndpoint(name="chat", subject="$SRV.chat.fallback", resolved_at=1.0)
        .to_json()
        .encode()
    )
    nc = FakeNATS(timeout_subjects={"$SRV.chat.discover"})
    d = ServiceDiscovery(nc=nc, kv=kv)
    d.register_service("chat")
    endpoints = run(d.discover_services())
    assert endpoints[0].reachable is False
    assert endpoints[0].cached is True
    assert endpoints[0].subject == "$SRV.chat.fallback"


def test_discover_unknown_service_yields_unreachable_placeholder():
    d = ServiceDiscovery(nc=FakeNATS(), kv=FakeKV())
    endpoints = run(d.discover_services(["ghost"]))
    assert endpoints[0].name == "ghost"
    assert endpoints[0].reachable is False
    assert endpoints[0].cached is False


def test_call_service_routes_to_discovered_subject():
    subject = "$SRV.chat.discover"
    nc = FakeNATS(responders={subject: b'{"ok": true}'})
    d = ServiceDiscovery(nc=nc, kv=FakeKV())
    d.register_service("chat")
    run(d.discover_services())
    result = run(d.call_service("chat", {"msg": "hi"}))
    assert result == {"ok": True}
    assert (subject, b'{"msg": "hi"}') in nc.calls


def test_call_service_returns_none_for_timeout():
    nc = FakeNATS(timeout_subjects={"$SRV.chat.discover"})
    d = ServiceDiscovery(nc=nc, kv=FakeKV())
    d.register_service("chat")
    run(d.discover_services())
    assert run(d.call_service("chat", {})) is None


def test_call_service_unknown_service_is_none():
    d = ServiceDiscovery(nc=FakeNATS(), kv=FakeKV())
    assert run(d.call_service("nope", {})) is None


def test_refresh_cache_and_cached_endpoints_roundtrip():
    kv = FakeKV()
    nc = FakeNATS(responders={"$SRV.chat.discover": b"{}"})
    d = ServiceDiscovery(nc=nc, kv=kv)
    d.register_service("chat")
    run(d.discover_services())
    stored = run(d.refresh_cache())
    assert stored == 1
    assert f"{CACHE_KEY_PREFIX}chat" in kv.store
    assert kv.store[f"{CACHE_KEY_PREFIX}chat"].startswith(b"{")
    cached = run(d.cached_endpoints())
    assert "chat" in cached
    assert cached["chat"].subject == "$SRV.chat.discover"
    assert cached["chat"].cached is True


def test_cached_endpoints_ignores_malformed_entries():
    kv = FakeKV()
    kv.store[f"{CACHE_KEY_PREFIX}broken"] = b"not json"
    d = ServiceDiscovery(kv=kv)
    assert run(d.cached_endpoints()) == {}


def test_discovery_without_bus_or_kv_degrades_gracefully():
    d = ServiceDiscovery()
    d.register_service("chat")
    endpoints = run(d.discover_services())
    assert endpoints[0].reachable is False
    assert run(d.refresh_cache()) == 0
    assert run(d.cached_endpoints()) == {}


def test_roster_bucket_constant_is_reused():
    # The cache layer is the roster bucket; discovery must not invent a new one.
    from memnc import discovery as mod

    assert mod.ROSTER_BUCKET == ROSTER_BUCKET == "roster"

"""Presence and discovery over NATS $SRV service endpoints, roster KV as cache.

Fake/stub NATS connections follow the ``tests/test_discovery.py``
convention; no live NATS server is required. The roster KV bucket is the
cache layer: presence registrations are mirrored into it and discovery
falls back to cached endpoints when a $SRV probe times out.
"""

from __future__ import annotations

import json

from memnc.discovery import CACHE_KEY_PREFIX, ServiceDiscovery, ServiceEndpoint
from memnc.presence import CACHE_KEY_PREFIX as PRESENCE_CACHE_PREFIX
from memnc.presence import PresenceService
from memnc.schema import ROSTER_BUCKET


class FakeMsg:
    def __init__(self, data: bytes):
        self.data = data


class FakeNATS:
    """Minimal nats-aio stand-in: records requests, routes by subject."""

    def __init__(
        self, responders: dict[str, bytes] | None = None, timeout_subjects: set[str] | None = None
    ):
        self.responders = responders or {}
        self.timeout_subjects = timeout_subjects or set()
        self.published: list[tuple[str, bytes]] = []
        self.calls: list[tuple[str, bytes]] = []

    async def publish(self, subject: str, payload: bytes) -> None:
        self.published.append((subject, payload))

    async def request(self, subject: str, payload: bytes, timeout: float | None = None) -> FakeMsg:
        self.calls.append((subject, payload))
        if subject in self.timeout_subjects:
            raise TimeoutError()
        if subject in self.responders:
            return FakeMsg(self.responders[subject])
        raise TimeoutError()


class CacheValue(bytes):
    """Raw bytes that also expose ``.value`` (discovery reads it off entries)."""

    @property
    def value(self) -> bytes:
        return bytes(self)


class FakeRosterKV:
    """In-memory roster KV bucket supporting both cache interfaces.

    Presence uses ``store``/``get`` with raw values; discovery uses
    ``put``/``get``/``keys`` with entry-style values.
    """

    def __init__(self):
        self.store: dict[str, bytes] = {}

    async def store(self, key: str, value: bytes) -> None:
        self.store[key] = bytes(value)

    async def put(self, key: str, value: bytes) -> str:
        self.store[key] = bytes(value)
        return "ok"

    async def get(self, key: str):
        if key not in self.store:
            return None
        return CacheValue(self.store[key])

    async def keys(self, prefix: str | None = None):
        return [k for k in self.store if prefix is None or k.startswith(prefix)]


# -- presence over $SRV endpoints -------------------------------------------


async def test_presence_registration_uses_srv_subject_and_mirrors_to_roster_cache():
    nc = FakeNATS()
    kv = FakeRosterKV()
    svc = PresenceService(nc, "mesh", ttl_s=120.0, kv=kv)
    await svc.register_presence("node-a", ["chat", "vision"])
    assert nc.published and nc.published[0][0] == "$SRV.mesh.node-a.presence"
    payload = json.loads(nc.published[0][1])
    assert payload["node_id"] == "node-a"
    cache_key = f"{PRESENCE_CACHE_PREFIX}node-a"
    assert cache_key in kv.store  # roster KV acts as the cache layer
    assert json.loads(kv.store[cache_key])["service"] == "mesh"
    assert ROSTER_BUCKET == "roster"  # the cache is the roster bucket


async def test_presence_query_falls_back_to_cached_records_after_restart():
    kv = FakeRosterKV()
    nc1 = FakeNATS()
    await PresenceService(nc1, "mesh", ttl_s=120.0, kv=kv).register_presence("node-a", ["chat"])
    # Simulated restart: fresh in-memory state, same roster KV cache.
    svc = PresenceService(FakeNATS(), "mesh", ttl_s=120.0, kv=kv)
    entries = await svc.query_presence()
    assert [e.node_id for e in entries] == ["node-a"]
    assert entries[0].capabilities == ["chat"]


async def test_presence_cache_failure_never_blocks_registration():
    class BrokenKV:
        async def store(self, key: str, value: bytes) -> None:
            raise RuntimeError("kv down")

    nc = FakeNATS()
    svc = PresenceService(nc, "mesh", ttl_s=120.0, kv=BrokenKV())
    entry = await svc.register_presence("node-a", ["chat"])
    assert entry.node_id == "node-a"
    assert len(nc.published) == 1


# -- discovery over $SRV endpoints with roster KV cache ----------------------


async def test_discovery_probe_targets_srv_discover_subject():
    nc = FakeNATS(responders={"$SRV.chat.discover": b"{}"})
    d = ServiceDiscovery(nc=nc, kv=FakeRosterKV())
    d.register_service("chat")
    await d.discover_services()
    assert any(subject == "$SRV.chat.discover" for subject, _ in nc.calls)


async def test_successful_probe_refreshes_cached_endpoint():
    kv = FakeRosterKV()
    kv.store[f"{CACHE_KEY_PREFIX}chat"] = (
        ServiceEndpoint(name="chat", subject="$SRV.chat.old", resolved_at=1.0)
        .to_json()
        .encode()
    )
    nc = FakeNATS(timeout_subjects={"$SRV.chat.discover"})
    d = ServiceDiscovery(nc=nc, kv=kv)
    d.register_service("chat")
    fallback = await d.discover_services()
    assert fallback[0].reachable is False and fallback[0].cached is True
    assert fallback[0].subject == "$SRV.chat.old"
    # Service comes back: the next probe succeeds and refreshes the cache.
    nc.responders["$SRV.chat.discover"] = b"{}"
    nc.timeout_subjects.clear()
    live = await d.discover_services()
    assert live[0].reachable is True and live[0].cached is False
    assert await d.refresh_cache() == 1
    cached = await d.cached_endpoints()
    assert cached["chat"].subject == "$SRV.chat.discover"


async def test_probe_timeout_falls_back_to_last_cached_endpoint():
    kv = FakeRosterKV()
    kv.store[f"{CACHE_KEY_PREFIX}chat"] = (
        ServiceEndpoint(name="chat", subject="$SRV.chat.fallback", resolved_at=1.0)
        .to_json()
        .encode()
    )
    nc = FakeNATS(timeout_subjects={"$SRV.chat.discover"})
    d = ServiceDiscovery(nc=nc, kv=kv)
    d.register_service("chat")
    endpoints = await d.discover_services()
    assert endpoints[0].reachable is False
    assert endpoints[0].cached is True
    assert endpoints[0].subject == "$SRV.chat.fallback"

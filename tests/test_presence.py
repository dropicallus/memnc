"""Unit tests for presence/discovery over NATS $SRV service endpoints.

The NATS connection is faked in memory: no live server is required.
"""

from __future__ import annotations

import json

from memnc.presence import SRV_PREFIX, PresenceEntry, PresenceService


class FakeNATS:
    """Minimal in-memory stand-in for a nats-py connection."""

    def __init__(self) -> None:
        self.published: list[tuple[str, bytes]] = []

    async def publish(self, subject: str, payload: bytes) -> None:
        self.published.append((subject, payload))

    @property
    def subjects(self) -> list[str]:
        return [subject for subject, _ in self.published]

    @property
    def payloads(self) -> list[dict]:
        return [json.loads(payload) for _, payload in self.published]


class FakeClock:
    """Manually advanced clock so TTL tests never sleep."""

    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def make_service(ttl_s: float = 120.0) -> tuple[FakeNATS, FakeClock, PresenceService]:
    nc, clock = FakeNATS(), FakeClock()
    return nc, clock, PresenceService(nc, "mesh", ttl_s, clock=clock)


async def test_register_publishes_under_srv_subject():
    nc, _clock, svc = make_service()
    await svc.register("node-a", ["chat", "vision"])
    assert len(nc.published) == 1
    subject = nc.subjects[0]
    assert subject == "$SRV.mesh.node-a.presence"
    assert SRV_PREFIX in subject
    payload = nc.payloads[0]
    assert payload["node_id"] == "node-a"
    assert payload["capabilities"] == ["chat", "vision"]


async def test_endpoint_subject_naming_contains_srv():
    _nc, _clock, svc = make_service()
    assert svc.subject("node-b").startswith("$SRV.")
    assert ".node-b." in svc.subject("node-b")
    assert svc.subject("node-b", endpoint="health") == "$SRV.mesh.node-b.health"


async def test_query_returns_registered_node_with_capabilities():
    _nc, _clock, svc = make_service()
    await svc.register("node-a", ["chat"])
    entries = await svc.query()
    assert len(entries) == 1
    entry = entries[0]
    assert isinstance(entry, PresenceEntry)
    assert entry.node_id == "node-a"
    assert entry.capabilities == ["chat"]
    assert entry.service == "mesh"


async def test_query_omits_expired_entries():
    _nc, clock, svc = make_service(ttl_s=10.0)
    await svc.register("node-a", ["chat"])
    await svc.register("node-b", ["vision"])
    clock.advance(5.0)
    assert len(await svc.query()) == 2
    clock.advance(6.0)  # both records are now stale
    assert await svc.query() == []


async def test_refresh_keeps_record_alive():
    _nc, clock, svc = make_service(ttl_s=10.0)
    await svc.register("node-a", ["chat"])
    clock.advance(8.0)
    await svc.refresh("node-a")
    clock.advance(8.0)  # would have expired without the refresh
    entries = await svc.query()
    assert [e.node_id for e in entries] == ["node-a"]


async def test_refresh_unknown_node_returns_none():
    _nc, _clock, svc = make_service()
    assert await svc.refresh("ghost") is None


async def test_query_filters_by_service():
    _nc, _clock, svc = make_service()
    await svc.register("node-a", ["chat"])
    assert [e.node_id for e in await svc.query(service="mesh")] == ["node-a"]
    assert await svc.query(service="other-service") == []

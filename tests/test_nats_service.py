"""Unit tests for the NATS micro-service helper ($SRV endpoints).

The helper lives in :mod:`memnc.discovery` (``ServiceDiscovery``); these
tests exercise registration under the ``$SRV`` prefix, the request/response
round-trip over a ``$SRV`` subject, and the ping/health probe semantics
(reachable on answer, unreachable on timeout). The NATS connection is a
fake following the ``tests/test_discovery.py`` convention: no live server.
"""

from __future__ import annotations

import json

from memnc.discovery import DISCOVERY_ENDPOINT, SRV_PREFIX, ServiceDiscovery

SRV = "$SRV"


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
    """Minimal roster KV bucket stand-in (discovery cache side)."""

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


# -- registration ---------------------------------------------------------


def test_register_declares_endpoint_under_srv_prefix():
    d = ServiceDiscovery(nc=FakeNATS(), kv=FakeKV())
    d.register_service("chat")
    assert d.services == ["chat"]
    endpoints = {e.name: e for e in d._endpoints.values()}
    assert endpoints["chat"].subject == f"{SRV}.chat.{DISCOVERY_ENDPOINT}"
    assert endpoints["chat"].subject.startswith(SRV_PREFIX + ".")


def test_register_is_idempotent_and_accepts_custom_subject():
    d = ServiceDiscovery(nc=FakeNATS(), kv=FakeKV())
    d.register_service("chat")
    d.register_service("chat")
    assert d.services == ["chat"]
    d.register_service("chat", subject="$SRV.chat.v2")
    assert d._endpoints["chat"].subject == "$SRV.chat.v2"


# -- request/response over a $SRV subject -----------------------------------


async def test_request_response_roundtrip_returns_responder_payload():
    subject = f"{SRV}.chat.{DISCOVERY_ENDPOINT}"
    nc = FakeNATS(responders={subject: json.dumps({"ok": True, "n": 1}).encode()})
    d = ServiceDiscovery(nc=nc, kv=FakeKV())
    d.register_service("chat")
    result = await d.call_service("chat", {"msg": "hi"})
    assert result == {"ok": True, "n": 1}
    assert (subject, json.dumps({"msg": "hi"}).encode()) in nc.calls


async def test_request_times_out_cleanly_with_none():
    nc = FakeNATS(timeout_subjects={f"{SRV}.chat.{DISCOVERY_ENDPOINT}"})
    d = ServiceDiscovery(nc=nc, kv=FakeKV())
    d.register_service("chat")
    assert await d.call_service("chat", {}) is None


async def test_request_unknown_service_returns_none_without_touching_nats():
    nc = FakeNATS()
    d = ServiceDiscovery(nc=nc, kv=FakeKV())
    assert await d.call_service("ghost", {}) is None
    assert nc.calls == []


# -- ping / health probe ----------------------------------------------------


async def test_ping_true_when_service_answers():
    subject = f"{SRV}.mesh.{DISCOVERY_ENDPOINT}"
    nc = FakeNATS(responders={subject: b"{}"})
    d = ServiceDiscovery(nc=nc, kv=FakeKV(), request_timeout=0.5)
    d.register_service("mesh")
    endpoints = await d.discover_services()
    assert endpoints[0].reachable is True  # ping/health probe: service answered


async def test_ping_false_on_probe_timeout():
    nc = FakeNATS(timeout_subjects={f"{SRV}.mesh.{DISCOVERY_ENDPOINT}"})
    d = ServiceDiscovery(nc=nc, kv=FakeKV(), request_timeout=0.5)
    d.register_service("mesh")
    endpoints = await d.discover_services()
    assert endpoints[0].reachable is False  # ping/health probe: no answer


async def test_probe_subject_is_the_declared_srv_endpoint():
    subject = f"{SRV}.mesh.{DISCOVERY_ENDPOINT}"
    nc = FakeNATS(responders={subject: b"{}"})
    d = ServiceDiscovery(nc=nc, kv=FakeKV(), request_timeout=0.5)
    d.register_service("mesh")
    await d.discover_services()
    assert any(call_subject == subject for call_subject, _ in nc.calls)

"""Tests for ``memnc.nats_services`` — the single $SRV entry point.

Covers (Roadmap E11): service-endpoint registration, request/response
discovery round-trip, roster-KV cache fallback when a ``$SRV`` probe fails,
and an import guard ensuring no Synadia Agent Protocol package is pulled in
(``nats`` stays an optional dependency of these modules).

Uses the same fake-connection style as ``tests/test_discovery.py``: a
``FakeNATS`` that dispatches requests to subscribed handlers and a
``FakeKV`` standing in for the roster bucket. No live NATS server needed.
"""

from __future__ import annotations

import asyncio
import os
import subprocess
import sys
from pathlib import Path

# Exercise the working tree, not a build-time installed copy of the package
# (mirrors tests/conftest.py; keeps the file runnable under bare python too).
_SRC = str(Path(__file__).resolve().parent.parent / "src")
if _SRC not in sys.path:
    sys.path.insert(0, _SRC)

from memnc import nats_services  # noqa: E402
from memnc.nats_services import (  # noqa: E402
    CACHE_KEY_PREFIX,
    INFO_ENDPOINT,
    LIVENESS_ENDPOINT,
    SRV_PREFIX,
    MeshService,
    ServiceInfo,
    discover,
    probe_subject,
    register_node,
)

# -- fakes ------------------------------------------------------------------


class FakeMsg:
    """Stand-in for ``nats.aio.msg.Msg`` with an async ``respond``."""

    def __init__(self) -> None:
        self.data: bytes = b""
        self.responded: bytes | None = None

    async def respond(self, payload: bytes) -> None:
        self.responded = payload


class FakeNATS:
    """Minimal nats-aio stand-in: dispatches requests to subscribed handlers."""

    def __init__(self, timeout_subjects: set[str] | None = None) -> None:
        self.subscriptions: dict[str, object] = {}
        self.requests: list[tuple[str, bytes]] = []
        self.timeout_subjects = timeout_subjects or set()

    def subscribe(self, subject: str, cb=None) -> object:
        self.subscriptions[subject] = cb
        return object()

    async def request(
        self, subject: str, payload: bytes, timeout: float | None = None
    ) -> FakeMsg:
        self.requests.append((subject, payload))
        if subject in self.timeout_subjects:
            raise TimeoutError()
        cb = self.subscriptions.get(subject)
        msg = FakeMsg()
        if cb is None:
            raise TimeoutError()
        await cb(msg)
        msg.data = msg.responded or b""
        return msg


class FakeKV:
    """Minimal KV bucket stand-in for the roster cache layer."""

    def __init__(self) -> None:
        self.store: dict[str, bytes] = {}

    async def put(self, key: str, value: bytes) -> str:
        self.store[key] = value
        return "ok"

    async def get(self, key: str):
        if key not in self.store:
            return None
        return type("Entry", (), {"value": self.store[key]})()


def run(coro):
    return asyncio.run(coro)


# -- registration + request/response round-trip ----------------------------


def test_register_node_subscribes_liveness_and_info():
    nc = FakeNATS()
    svc = run(register_node(nc, "mesh", "1.0.0", "node-a", capabilities=["x"]))
    info = svc.info
    assert info.service == "mesh"
    assert info.version == "1.0.0"
    assert info.node_id == "node-a"
    assert info.capabilities == ["x"]
    liveness = f"{SRV_PREFIX}.mesh.1.0.0.node-a.{LIVENESS_ENDPOINT}"
    info_subj = f"{SRV_PREFIX}.mesh.1.0.0.node-a.{INFO_ENDPOINT}"
    assert liveness in nc.subscriptions
    assert info_subj in nc.subscriptions


def test_liveness_roundtrip_answers_ok():
    nc = FakeNATS()
    run(register_node(nc, "mesh", "1.0.0", "node-a"))
    subject = f"{SRV_PREFIX}.mesh.1.0.0.node-a.{LIVENESS_ENDPOINT}"
    reply = run(probe_subject(nc, subject))
    assert reply == b"ok"


def test_info_roundtrip_returns_service_info_json():
    nc = FakeNATS()
    run(register_node(nc, "mesh", "1.0.0", "node-a", capabilities=["x"]))
    subject = f"{SRV_PREFIX}.mesh.1.0.0.node-a.{INFO_ENDPOINT}"
    raw = run(probe_subject(nc, subject))
    assert raw is not None
    parsed = ServiceInfo.from_json(raw)
    assert parsed.service == "mesh"
    assert parsed.node_id == "node-a"
    assert parsed.capabilities == ["x"]


def test_discover_roundtrip_finds_live_peers():
    nc = FakeNATS()
    run(register_node(nc, "mesh", "1.0.0", "node-a"))
    run(register_node(nc, "mesh", "1.0.0", "node-b"))
    found = run(discover(nc, "mesh", "1.0.0", ["node-a", "node-b"]))
    assert {f.node_id for f in found} == {"node-a", "node-b"}


# -- roster-KV fallback when the $SRV probe fails ---------------------------


def test_probe_subject_returns_none_on_timeout():
    nc = FakeNATS(timeout_subjects={"$SRV.mesh.1.0.0.node-a.liveness"})
    assert run(probe_subject(nc, "$SRV.mesh.1.0.0.node-a.liveness")) is None


def test_probe_subject_swallows_generic_errors():
    class BoomNATS:
        async def request(self, subject, payload, timeout=None):
            raise RuntimeError("connection reset")

    assert run(probe_subject(BoomNATS(), "$SRV.anything")) is None


def test_discover_falls_back_to_roster_cache_when_probe_fails():
    kv = FakeKV()
    subject = f"{SRV_PREFIX}.mesh.1.0.0.node-a.{LIVENESS_ENDPOINT}"
    nc = FakeNATS(timeout_subjects={subject})
    run(register_node(nc, "mesh", "1.0.0", "node-a", kv=kv))
    # The $SRV probe now times out, but the roster KV still holds the last
    # known registration from register_node.
    found = run(discover(nc, "mesh", "1.0.0", ["node-a"], kv=kv))
    assert len(found) == 1
    assert found[0].node_id == "node-a"
    assert found[0].service == "mesh"
    assert f"{CACHE_KEY_PREFIX}node-a" in kv.store


def test_discover_prefers_live_over_cached():
    kv = FakeKV()
    nc = FakeNATS()
    run(register_node(nc, "mesh", "1.0.0", "node-a", kv=kv))
    # node-a is reachable, so discovery uses the live probe result.
    found = run(discover(nc, "mesh", "1.0.0", ["node-a"], kv=kv))
    assert len(found) == 1
    assert found[0].node_id == "node-a"


def test_cached_info_returns_none_when_nothing_stored():
    nc = FakeNATS()
    svc = MeshService(nc, "mesh", "1.0.0", "node-a", kv=FakeKV())
    assert run(svc.cached_info("node-a")) is None


def test_cached_info_drops_malformed_entry():
    kv = FakeKV()
    kv.store[f"{CACHE_KEY_PREFIX}node-a"] = b"not json"
    nc = FakeNATS()
    svc = MeshService(nc, "mesh", "1.0.0", "node-a", kv=kv)
    assert run(svc.cached_info("node-a")) is None


# -- Synadia Agent Protocol import guard ------------------------------------
#
# The Synadia "Agent Protocol" is a draft spec: the module may inform subject
# naming from it, but must never import any Synadia Agent Protocol package,
# and ``nats`` itself stays an optional dependency of these modules.

_GUARD_SCRIPT = """
import sys

# Simulate nats being absent: it must stay optional for this module.
sys.modules["nats"] = None

import memnc.nats_services as ns

assert callable(ns.register_node)
assert callable(ns.discover)
assert callable(ns.probe_subject)

offenders = [
    name
    for name in sys.modules
    if "synadia" in name.lower()
    or "agent_protocol" in name.lower()
    or "agentprotocol" in name.lower()
]
assert not offenders, f"forbidden imports: {offenders}"
print("guard-ok")
"""


def test_no_synadia_agent_protocol_imported_without_nats():
    """Fresh interpreter: module imports with nats blocked and pulls in no
    Synadia Agent Protocol package."""
    src_dir = str(Path(nats_services.__file__).resolve().parent.parent)
    env = {**os.environ, "PYTHONPATH": src_dir}
    proc = subprocess.run(
        [sys.executable, "-c", _GUARD_SCRIPT],
        capture_output=True,
        text=True,
        env=env,
        timeout=120,
    )
    assert proc.returncode == 0, proc.stderr
    assert "guard-ok" in proc.stdout


def test_no_synadia_agent_protocol_imports_in_source():
    """Static guard: no import statement in the module references a Synadia
    Agent Protocol package (the only mention is prose in the docstring)."""
    import ast

    tree = ast.parse(Path(nats_services.__file__).read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names = [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom):
            names = [node.module or ""]
        else:
            continue
        for name in names:
            low = name.lower()
            assert "synadia" not in low, name
            assert "agent_protocol" not in low, name
            assert "agentprotocol" not in low, name
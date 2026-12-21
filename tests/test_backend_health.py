"""14.14: a node may only claim work its own backend can actually serve.

Liveness is not readiness: a worker process keeps heartbeating while its
inference endpoint (:8095) is down, so before this gate a dead node could win
a planner/coder command and fail it with "All connection attempts failed".
"""

from __future__ import annotations

import asyncio
import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from types import SimpleNamespace

from memnc.config import Settings
from memnc.schema import NodeInfo
from memnc.worker import Worker, probe_backend

# -- probe -----------------------------------------------------------------


class _Handler(BaseHTTPRequestHandler):
    routes: dict[str, tuple[int, dict]] = {}

    def do_GET(self):  # noqa: N802 - http.server API
        status, body = self.routes.get(self.path, (404, {"error": "not found"}))
        payload = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, format, *args):  # silence test output
        return


def _serve(routes: dict[str, tuple[int, dict]]) -> tuple[str, HTTPServer]:
    _Handler.routes = routes
    server = HTTPServer(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return f"http://127.0.0.1:{server.server_port}", server


def test_probe_reports_ready_on_openai_models():
    base, server = _serve({"/v1/models": (200, {"data": [{"id": "m"}]})})
    try:
        assert asyncio.run(probe_backend(base, timeout=2)) == (True, "")
    finally:
        server.shutdown()


def test_probe_falls_back_to_ollama_when_openai_path_is_missing():
    base, server = _serve({"/api/tags": (200, {"models": [{"name": "qwen"}]})})
    try:
        ok, error = asyncio.run(probe_backend(base, timeout=2))
        assert ok is True, error
    finally:
        server.shutdown()


def test_probe_tolerates_a_base_url_that_already_has_v1() -> None:
    # node-a is configured as http://host:8084/v1; probing "/v1/v1/models"
    # answered 404 and a healthy node was flagged dead after the upgrade.
    base, server = _serve({"/v1/models": (200, {"data": [{"id": "m"}]})})
    try:
        assert asyncio.run(probe_backend(base + "/v1", timeout=2)) == (True, "")
    finally:
        server.shutdown()


def test_probe_reports_unready_when_the_route_answers_but_serves_nothing():
    """P0.1: an empty 200 is a loading server, not a lane worth claiming."""
    base, server = _serve({"/v1/models": (200, {"object": "list", "data": []})})
    try:
        ok, error = asyncio.run(probe_backend(base, timeout=2))
        assert ok is False
        assert "no model served" in error
    finally:
        server.shutdown()


def test_probe_reports_unready_when_the_ollama_list_is_empty():
    base, server = _serve({"/api/tags": (200, {"models": []})})
    try:
        ok, error = asyncio.run(probe_backend(base, timeout=2))
        assert ok is False
        assert "no model served" in error
    finally:
        server.shutdown()


def test_probe_accepts_health_only_as_a_last_resort():
    base, server = _serve({"/health": (200, {"status": "ok"})})
    try:
        assert asyncio.run(probe_backend(base, timeout=2)) == (True, "")
    finally:
        server.shutdown()


def test_probe_reports_unready_on_server_error():
    base, server = _serve({"/v1/models": (503, {"error": "loading"})})
    try:
        ok, error = asyncio.run(probe_backend(base, timeout=2))
        assert ok is False
        assert "503" in error
    finally:
        server.shutdown()


def test_probe_reports_unready_when_nothing_is_listening():
    ok, error = asyncio.run(probe_backend("http://127.0.0.1:9", timeout=0.5))
    assert ok is False
    assert error


# -- worker gate -----------------------------------------------------------


class _ClaimBus:
    """Minimal bus: nothing claimable is needed, we only count claim attempts."""

    def __init__(self) -> None:
        self.claimed: list[str] = []
        self.nodes: dict[str, NodeInfo] = {}

    async def get_node(self, node_id):
        return self.nodes.get(node_id)

    async def list_tasks(self):
        return []

    async def try_claim(self, task_id, worker_id, **kw):  # pragma: no cover
        self.claimed.append(task_id)
        return None

    async def list_observations(self):
        return []


def _worker(tmp_path: Path, bus, **settings) -> Worker:
    base = dict(role="coder", workspace_root=tmp_path, node_name="n1", mcp_enabled=False)
    base.update(settings)
    return Worker(
        Settings(**base),
        backend=None,
        tools=type("T", (), {"available": True, "schemas": [], "call": None})(),
        bus=bus,
    )


def test_backend_ready_caches_the_probe(tmp_path: Path, monkeypatch):
    calls: list[str] = []

    async def fake_probe(base_url, *, api_key=None, timeout=4.0):
        calls.append(base_url)
        return False, "connection refused"

    monkeypatch.setattr("memnc.worker.probe_backend", fake_probe)
    worker = _worker(tmp_path, _ClaimBus(), backend_probe_ttl_s=60.0)

    assert asyncio.run(worker._backend_ready()) is False
    assert asyncio.run(worker._backend_ready()) is False
    assert len(calls) == 1  # second poll served from cache

    assert asyncio.run(worker._backend_ready(force=True)) is False
    assert len(calls) == 2


def test_claim_loop_does_not_claim_while_the_backend_is_down(tmp_path: Path, monkeypatch):
    async def fake_probe(base_url, *, api_key=None, timeout=4.0):
        return False, "connection refused"

    monkeypatch.setattr("memnc.worker.probe_backend", fake_probe)
    bus = _ClaimBus()
    worker = _worker(tmp_path, bus, claim_poll_s=0.01, backend_probe_ttl_s=0.0)

    async def run_once() -> None:
        task = asyncio.create_task(worker._claim_loop())
        await asyncio.sleep(0.05)
        worker._stop.set()
        await asyncio.wait_for(task, timeout=2)

    asyncio.run(run_once())
    assert bus.claimed == []
    assert worker._backend_ok is False


def test_claim_loop_claims_again_once_the_backend_recovers(tmp_path: Path, monkeypatch):
    state = {"ok": False}

    async def fake_probe(base_url, *, api_key=None, timeout=4.0):
        return (True, "") if state["ok"] else (False, "connection refused")

    monkeypatch.setattr("memnc.worker.probe_backend", fake_probe)
    bus = _ClaimBus()
    worker = _worker(tmp_path, bus, claim_poll_s=0.01, backend_probe_ttl_s=0.0)

    async def run_once() -> None:
        task = asyncio.create_task(worker._claim_loop())
        await asyncio.sleep(0.05)
        assert worker._backend_ok is False
        state["ok"] = True
        await asyncio.sleep(0.05)
        assert worker._backend_ok is True
        worker._stop.set()
        await asyncio.wait_for(task, timeout=2)

    asyncio.run(run_once())


class _OneTaskBus(_ClaimBus):
    """One claimable task, so the loop actually reaches the claim point."""

    def __init__(self) -> None:
        super().__init__()
        self.tasks = [
            SimpleNamespace(
                task_id="t1",
                state="SUBMITTED",
                claimable=True,
                claimed_by=None,
                next_role=None,
                prefer_node=None,
                needs=None,
            )
        ]

    async def list_tasks(self):
        return self.tasks

    async def try_claim(self, task_id, worker_id, **kw):
        self.claimed.append(task_id)
        self.tasks[0].claimed_by = worker_id
        return None


def _run_loop_briefly(worker: Worker) -> None:
    async def run_once() -> None:
        task = asyncio.create_task(worker._claim_loop())
        await asyncio.sleep(0.05)
        worker._stop.set()
        await asyncio.wait_for(task, timeout=2)

    asyncio.run(run_once())


def test_claim_rechecks_the_backend_right_before_taking_the_task(tmp_path: Path, monkeypatch):
    """The cached probe is a TTL old; the claim asks again, uncached."""
    calls: list[int] = []

    async def fake_probe(base_url, *, api_key=None, timeout=4.0):
        calls.append(1)
        return True, ""

    monkeypatch.setattr("memnc.worker.probe_backend", fake_probe)
    bus = _OneTaskBus()
    worker = _worker(tmp_path, bus, claim_poll_s=0.01, backend_probe_ttl_s=600.0)

    _run_loop_briefly(worker)
    assert bus.claimed == ["t1"]
    assert len(calls) >= 2  # cached top-of-poll probe + forced probe before claim


def test_backend_that_dies_between_poll_and_claim_loses_the_task(
    tmp_path: Path, monkeypatch
):
    """P0.1 acceptance: 0 claims while the lane serves no model."""
    calls: list[int] = []

    async def fake_probe(base_url, *, api_key=None, timeout=4.0):
        calls.append(1)
        if len(calls) == 1:
            return True, ""
        return False, "no model served on /v1/models"

    monkeypatch.setattr("memnc.worker.probe_backend", fake_probe)
    bus = _OneTaskBus()
    worker = _worker(tmp_path, bus, claim_poll_s=0.01, backend_probe_ttl_s=600.0)

    _run_loop_briefly(worker)
    assert bus.claimed == []
    assert worker._backend_ok is False
    assert "no model served" in worker._backend_error


# -- roster / dispatch -----------------------------------------------------


def test_roster_merge_lets_a_fresh_healthy_heartbeat_clear_unready():
    dead = NodeInfo(node_id="n1", roles=["planner"], healthy=False, health_error="refused")
    alive = NodeInfo(node_id="n1", roles=["planner"], healthy=True)
    merged = alive.merge(dead)
    assert merged.healthy is True
    assert merged.health_error == ""


def test_roster_merge_does_not_latch_unready_from_an_old_entry():
    for _ in range(3):
        fresh = NodeInfo(node_id="n1", roles=["coder"], healthy=True)
        old = NodeInfo(
            node_id="n1", roles=["coder"], healthy=False, health_error="connection refused"
        )
        merged = fresh.merge(old)
        assert merged.healthy is True
        assert merged.health_error == ""


def test_healthy_default_keeps_old_nodes_dispatchable():
    assert NodeInfo(node_id="n1", roles=["coder"]).healthy is True

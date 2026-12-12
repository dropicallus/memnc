"""Unit tests for memnc.control — the backend lifecycle abstraction.

No live backend and no subprocess: adapters are exercised through their pure
mapping logic plus a fake adapter for registry behaviour. Live end-to-end
checks are the manual smoke test (`meshctl backend list`).
"""

import subprocess

from memnc.control import collect, find_control
from memnc.control.base import (
    CLOUD,
    HEALTH_OK,
    RUNNING,
    ActionResult,
    Service,
)
from memnc.control.docker import DockerControl, _endpoint, _parse_labels
from memnc.control.llamacpp import parse_cmdline, unit_from_cgroup
from memnc.control.llauncher import LlauncherControl
from memnc.control.ollama import OllamaControl


class FakeAdapter:
    name = "fake"

    def __init__(self, services):
        self._services = services
        self.started: list[str] = []

    def services(self):
        return list(self._services)

    def start(self, name):
        self.started.append(name)
        return None

    def stop(self, name):
        return None

    def restart(self, name):
        return None

    def logs(self, name, lines=100):
        return ""


# -- llauncher snapshot mapping ---------------------------------------------
def test_llauncher_maps_active_unit_and_health():
    svc = LlauncherControl._to_service(
        {
            "name": "swift",
            "service": "swift",
            "manages_service": True,
            "endpoint": "127.0.0.1:8097",
            "port_open": True,
            "health": {"ok": True},
            "model": "/models/Swift-1.5-Qwen.gguf",
            "unit": {"active_state": "active"},
        }
    )
    assert (svc.state, svc.health) == (RUNNING, HEALTH_OK)
    assert svc.models == ["Swift-1.5-Qwen.gguf"]
    assert svc.service == "swift"


def test_llauncher_cloud_backend_is_unmanaged():
    svc = LlauncherControl._to_service(
        {"name": "hf", "manages_service": False, "endpoint": "router.huggingface.co:443"}
    )
    assert svc.state == CLOUD
    assert svc.managed is False


def test_llauncher_dead_port_is_down_not_healthy():
    svc = LlauncherControl._to_service(
        {
            "name": "x",
            "manages_service": True,
            "port_open": False,
            "unit": {"active_state": "failed"},
        }
    )
    assert svc.state == "failed"
    assert svc.health == "down"


# -- registry aggregation ----------------------------------------------------
def test_collect_dedupes_endpoint_and_merges_models():
    owner = FakeAdapter(
        [Service(backend="llauncher", name="ollama", endpoint="127.0.0.1:11434", state=RUNNING)]
    )
    enrich = FakeAdapter(
        [
            Service(
                backend="ollama",
                name="ollama",
                endpoint="http://127.0.0.1:11434",
                models=["a:1b"],
            )
        ]
    )
    rows = collect([owner, enrich])
    assert len(rows) == 1
    assert rows[0].backend == "llauncher"  # process owner keeps the row
    assert rows[0].models == ["a:1b"]


def test_find_control_returns_owning_adapter():
    owner = FakeAdapter([Service(backend="llauncher", name="swift", endpoint=":8097")])
    found = find_control("swift", [owner])
    assert found is not None
    assert found[0] is owner


def test_find_control_unknown_is_none():
    assert find_control("nope", [FakeAdapter([])]) is None


# -- ollama adapter without a daemon -----------------------------------------
def test_ollama_down_is_reported_as_state_not_exception(monkeypatch):
    adapter = OllamaControl()
    monkeypatch.setattr(adapter, "_get", lambda *a, **k: None)
    rows = adapter.services()
    assert len(rows) == 1
    assert rows[0].health == "down"
    assert rows[0].endpoint.endswith(":11434")


# -- docker adapter ----------------------------------------------------------
def test_docker_accepts_labelled_container():
    assert DockerControl().accepts({"Names": "x", "Image": "busybox", "Labels": "memnc.backend=1"})


def test_docker_accepts_configured_name_even_without_label():
    assert DockerControl(containers="ollama_power").accepts(
        {"Names": "ollama_power", "Image": "custom:latest"}
    )


def test_docker_accepts_known_inference_image():
    assert DockerControl().accepts({"Names": "v", "Image": "vllm/vllm-openai:latest"})


def test_docker_rejects_mesh_infra():
    """nats/workers are mesh plumbing, not backends — no label, no image match."""
    assert not DockerControl().accepts({"Names": "memnc-nats-1", "Image": "nats:2.10-alpine"})
    assert not DockerControl().accepts({"Names": "searxng", "Image": "searxng/searxng"})


def test_docker_endpoint_prefers_published_host_port():
    assert _endpoint("0.0.0.0:11434->11434/tcp, :::11434->11434/tcp") == "127.0.0.1:11434"
    assert _endpoint("") == ""


def test_docker_labels_parse_comma_string():
    labels = _parse_labels("com.docker.compose.project=ki-station,memnc.model=a:1b")
    assert labels["com.docker.compose.project"] == "ki-station"
    assert labels["memnc.model"] == "a:1b"


def test_docker_state_map_and_health(monkeypatch):
    adapter = DockerControl()
    rows = adapter._to_service(
        {
            "Names": "ollama_power",
            "Image": "ollama/ollama:latest",
            "State": "running",
            "Status": "Up 4 hours (healthy)",
            "Ports": "0.0.0.0:11434->11434/tcp",
        }
    )
    assert (rows.state, rows.health) == (RUNNING, HEALTH_OK)
    assert rows.endpoint == "127.0.0.1:11434"


# -- native llama.cpp adapter ------------------------------------------------
def test_cmdline_parses_model_port_ctx_and_draft():
    spec = parse_cmdline(
        [
            "/opt/llama.cpp/build-hip/bin/llama-server",
            "-m",
            "/models/Swift-1.5.gguf",
            "--port=8097",
            "--host",
            "0.0.0.0",
            "-c",
            "32768",
            "-md",
            "/models/dspark-Q8_0.gguf",
        ]
    )
    assert spec["model"] == "Swift-1.5.gguf"
    assert spec["endpoint"] == "127.0.0.1:8097"
    assert spec["ctx"] == "32768"
    assert spec["draft"] == "dspark-Q8_0.gguf"
    assert spec["name"] == "Swift-1.5"


def test_cmdline_defaults_without_flags():
    spec = parse_cmdline(["/bin/llama-server"])
    assert spec["endpoint"] == "127.0.0.1:8080"
    assert spec["model"] == ""


def test_unit_from_cgroup_picks_user_unit():
    assert unit_from_cgroup(
        "0::/user.slice/user-1000.slice/user@1000.service/app.slice/swift.service\n"
    ) == ("swift.service")
    assert unit_from_cgroup("0::/user.slice/session-3.scope\n") == ""


def test_discovery_matches_only_processes_whose_argv0_is_the_server(tmp_path):
    from memnc.control.llamacpp import LlamaCppControl

    def add_proc(pid: int, argv: list[str]) -> None:
        d = tmp_path / str(pid)
        d.mkdir()
        (d / "cmdline").write_bytes(b"\0".join(a.encode() for a in argv) + b"\0")

    add_proc(100, ["/usr/bin/llama-server", "-m", "m.gguf", "--port", "8098"])
    add_proc(200, ["vim", "llama-server"])
    add_proc(300, ["grep", "-r", "llama-server", "."])
    ctl = LlamaCppControl(proc_root=str(tmp_path))
    matched = [pid for pid in sorted(ctl._pids()) if ctl._matches(ctl._cmdline(pid))]
    assert matched == [100]


# -- drain intents (T9.10) --------------------------------------------------
#
# Drain must reach the backend as a *stop*: no launch, no restart, no
# recreation. Every adapter routes drain through its stop/drain surface; the
# subprocess and kill boundaries are faked here so nothing real is started.


def _fake_proc(args, returncode=0, stdout="", stderr=""):
    return subprocess.CompletedProcess(list(args), returncode, stdout, stderr)


def test_drain_llauncher_routes_to_stop_not_start_or_restart(monkeypatch):
    calls: list[tuple] = []

    def fake_run(self, *args, timeout=None):
        calls.append(args)
        return _fake_proc(args, stdout="stopped swift")

    monkeypatch.setattr(LlauncherControl, "_run", fake_run)
    result = LlauncherControl().stop("swift")
    assert result.ok is True
    assert result.action == "stop"
    assert calls == [("backend", "stop", "swift")]


def test_drain_docker_routes_to_stop_not_start_or_restart(monkeypatch):
    calls: list[tuple] = []

    def fake_run(self, *args, timeout=None):
        calls.append(args)
        return _fake_proc(args)

    monkeypatch.setattr(DockerControl, "_run", fake_run)
    result = DockerControl().stop("ollama_power")
    assert result.ok is True
    assert result.action == "stop"
    assert calls == [("stop", "ollama_power")]


class _RecordingDelegate:
    """Records every lifecycle verb so a drain test can prove what was *not* called."""

    name = "recorder"

    def __init__(self, endpoint: str = "127.0.0.1:11434"):
        self.calls: list[tuple] = []
        self._endpoint = endpoint

    def services(self):
        return [
            Service(
                backend="llauncher", name="ollama", endpoint=self._endpoint, state=RUNNING
            )
        ]

    def start(self, name):
        self.calls.append(("start", name))
        return ActionResult(True, "start", self.name, name)

    def stop(self, name):
        self.calls.append(("stop", name))
        return ActionResult(True, "stop", self.name, name)

    def restart(self, name):
        self.calls.append(("restart", name))
        return ActionResult(True, "restart", self.name, name)

    def logs(self, name, lines=100):
        return ""


def test_drain_ollama_delegates_stop_and_never_starts_or_restarts():
    delegate = _RecordingDelegate()
    adapter = OllamaControl(delegate=delegate)
    result = adapter.stop("ollama")  # the drain surface: stop, nothing else
    assert result.ok is True
    assert result.action == "stop"
    assert delegate.calls == [("stop", "ollama")]


def test_drain_ollama_without_delegate_falls_back_to_systemctl(monkeypatch):
    calls: list[tuple] = []

    def fake_run(cmd, **kwargs):
        calls.append(tuple(cmd))
        return _fake_proc(cmd)

    monkeypatch.setattr(subprocess, "run", fake_run)
    result = OllamaControl().stop("ollama")
    assert result.ok is True
    assert result.action == "stop"
    assert calls == [("systemctl", "--user", "stop", "ollama.service")]


def test_drain_llamacpp_stops_unit_without_start_or_restart(monkeypatch):
    from memnc.control.llamacpp import LlamaCppControl

    calls: list[tuple] = []
    svc = Service(
        backend="llamacpp", name="swift", state=RUNNING, service="swift.service"
    )
    monkeypatch.setattr(LlamaCppControl, "services", lambda self: [svc])

    def fake_systemctl(self, *args: str):
        calls.append(args)
        return _fake_proc(["systemctl", "--user", *args])

    monkeypatch.setattr(LlamaCppControl, "_systemctl", fake_systemctl)
    result = LlamaCppControl().stop("swift")  # the drain surface: stop, nothing else
    assert result.ok is True
    assert result.action == "stop"
    assert calls == [("stop", "swift.service")]


# -- drain intent via the model manager (T9.10) ------------------------------
#
# ModelIntentOp.DRAIN (schema) reaches ModelManager.handle_intent, which must
# drain by stopping every running server — never by launching, restarting or
# recreating a backend. Every backend here is a fake; nothing real runs.


def _drain_registry():
    """llauncher list_models shape: two running, one stopped."""
    return {
        "models": [
            {
                "identification": {"name": "coder-7b"},
                "status": {"state": "running", "port": 8097},
            },
            {
                "identification": {"name": "critic-3b"},
                "status": {"state": "running", "port": 8098},
            },
            {
                "identification": {"name": "idle-1b"},
                "status": {"state": "stopped"},
            },
        ]
    }


class _RecordingMCP:
    """Records every llauncher tool call so a drain test can prove which
    verbs were *not* issued (start_server / restart_server)."""

    def __init__(self, models):
        self.calls: list[tuple[str, dict]] = []
        self._models = models

    def call(self, name, arguments=None):
        self.calls.append((name, arguments or {}))
        if name == "list_models":
            return self._models
        return {"ok": True}

    def close(self):
        pass


def test_drain_intent_stops_every_running_model_without_launch():
    from memnc.model_manager import ModelManager
    from memnc.schema import ModelIntentOp

    manager = ModelManager(node="node-a", base_url="http://x")
    mcp = _RecordingMCP(_drain_registry())
    result = manager.handle_intent(ModelIntentOp.DRAIN, mcp=mcp)

    assert result["ok"] is True
    assert sorted(result["stopped_ports"]) == [8097, 8098]
    stopped = [a["port"] for n, a in mcp.calls if n == "stop_server"]
    assert sorted(stopped) == [8097, 8098]
    # a drain must never launch, restart or recreate anything
    assert not any(
        n in ("start_server", "restart_server", "validate_models")
        for n, _ in mcp.calls
    )


def test_drain_intent_with_nothing_running_is_a_noop():
    from memnc.model_manager import ModelManager
    from memnc.schema import ModelIntentOp

    manager = ModelManager(node="node-a", base_url="http://x")
    mcp = _RecordingMCP({"models": []})
    result = manager.handle_intent(ModelIntentOp.DRAIN, mcp=mcp)

    assert result["ok"] is True
    assert result["stopped_ports"] == []
    assert not any(n == "stop_server" for n, _ in mcp.calls)
    assert not any(n == "start_server" for n, _ in mcp.calls)


async def test_drain_intent_via_listener_stops_without_recreating():
    """A mesh.model.intent carrying DRAIN drains through the listener and
    the manager: backends are stopped, never recreated (fake bus + fake MCP)."""
    from memnc.model_manager import IntentListener, ModelManager
    from memnc.schema import Envelope, Kind, ModelIntent, ModelIntentOp

    manager = ModelManager(node="node-a", base_url="http://x")
    mcp = _RecordingMCP(_drain_registry())
    handlers: dict[str, object] = {}

    class _FakeSub:
        async def unsubscribe(self):
            pass

    class _FakeNats:
        async def subscribe(self, subject, cb=None, **k):
            handlers[subject] = cb
            return _FakeSub()

    class _FakeBus:
        nc = _FakeNats()

    listener = IntentListener(manager=manager, mcp=mcp, bus=_FakeBus(), node="node-a")
    await listener.subscribe()
    assert listener.subscribed is True

    intent = ModelIntent(op=ModelIntentOp.DRAIN, node="node-a")
    envelope = Envelope(
        task_id="model", trace_id="tr", kind=Kind.COMMAND, node=intent.node,
        payload={"intent": intent.model_dump()},
    )
    msg = type("_M", (), {"data": envelope.model_dump_json().encode(),
                          "subject": "mesh.model.intent"})()
    await handlers["mesh.model.intent"](msg)

    stopped = sorted(a["port"] for n, a in mcp.calls if n == "stop_server")
    assert stopped == [8097, 8098]
    assert not any(
        n in ("start_server", "restart_server") for n, _ in mcp.calls
    )


class _VerbatimAdapter:
    """Minimal adapter that records every lifecycle verb verbatim."""

    name = "verbatim"

    def __init__(self, services):
        self._services = services
        self.calls: list[tuple] = []

    def services(self):
        return list(self._services)

    def start(self, name):
        self.calls.append(("start", name))
        return ActionResult(True, "start", self.name, name)

    def stop(self, name):
        self.calls.append(("stop", name))
        return ActionResult(True, "stop", self.name, name)

    def restart(self, name):
        self.calls.append(("restart", name))
        return ActionResult(True, "restart", self.name, name)

    def logs(self, name, lines=100):
        return ""


def test_drain_routes_through_owning_adapter_stop_surface():
    """find_control locates the owning adapter; a drain of that backend goes
    through its stop() surface only — no start/restart while draining."""
    svc = Service(
        backend="llauncher", name="swift", endpoint="127.0.0.1:8097", state=RUNNING
    )
    adapter = _VerbatimAdapter([svc])
    found = find_control("swift", [adapter])
    assert found is not None
    owner, service = found
    assert owner is adapter
    result = owner.stop(service.name)
    assert result.ok is True
    assert adapter.calls == [("stop", "swift")]
    assert not any(verb in ("start", "restart") for verb, _ in adapter.calls)

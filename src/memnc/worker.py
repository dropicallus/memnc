"""Worker runtime: pull a command, run the agent loop, publish a result."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
import os
import sys
import time
from collections.abc import Coroutine
from pathlib import Path

from pydantic import ValidationError

from . import adaptive, clarify, debate, escalation, journal
from .acceptance import acceptance_from_steps
from .agent import extract_json, parse_role_output, run_agent
from .artifacts import ArtifactError, ArtifactStore, base_manifest, deleted_since
from .backends import make_backend
from .bus import Bus, emit_debate
from .config import Settings, get_settings, secret_text
from .fsm import STATE_ROLE, Event, done_block_reason, transition
from .fsutil import (
    PathEscapeError,
    apply_artifacts,
    artifact_line_counts,
    safe_path,
    verify_artifacts,
)
from .harnesses import get_harness
from .harnesses.workspace import changed_file_contents
from .mcp.client import MCPClient
from .mcp.tools_shell import minimal_env
from .observations import TaskObservation
from .pheromone import SELF_REFLECT_EDGE
from .roles import (
    CODER_DOCS_ACCEPTANCE,
    CONSULT_SYSTEM_PROMPT,
    PROMPT_VERSION,
    SYSTEM_PROMPTS,
    build_consult_user_prompt,
    build_user_prompt,
    repo_layout_note,
    tool_allowed,
)
from .safety_guard import REQUIRE_APPROVAL, SafetyGuard
from .scheduling import fit, placement_for, rest_split
from .schema import ROLE_OUTPUT as _OUTPUT_SCHEMA
from .schema import (
    STEP_HEARTBEAT_S,
    SUBJECT_HEARTBEAT,
    SUBJECT_RESULT,
    SUBJECT_SHUTDOWN,
    SUBJECT_STEP,
    SUBJECT_SUBMIT_NODE,
    TERMINAL_STATES,
    Background,
    CoderOutput,
    ConsultAnswer,
    ConsultRequest,
    CriticIssue,
    CriticOutput,
    Envelope,
    FileArtifact,
    InstanceInfo,
    Kind,
    MessageTuple,
    ModelRequest,
    NodeInfo,
    ResultPayload,
    Role,
    TaskSnapshot,
    TaskState,
    TaskSubmission,
    model_pull_allowed,
    new_id,
    reputation_key,
    should_propose_retirement,
)
from .sim import SimStore, default_path
from .synergy import (
    compute_server_success,
    last_server_seen_at,
    should_withdraw,
)
from .units import MIB
from .version import code_version, is_stale
from .vram_probe import fetch_loaded_models
from .worktree import (
    MergeGateFailed,
    NothingToCommit,
    WorktreeTask,
    acceptance_gate,
    merge_gate_from_env,
    prune_stale,
)

log = logging.getLogger(__name__)


# A dead backend announces itself in three shapes: as an httpx exception, as
# an HTTP status line, and — most often on this mesh — as plain text from a
# coder harness or a subprocess ("ECONNREFUSED 172.17.0.1:8084"). The last
# shape used to take the normal FSM path and burn an attempt, so nine of 48
# tasks on 16.12. died on an environment fault that had nothing to do with
# their content.
_TRANSPORT_MARKERS = (
    "econnrefused",
    "connection refused",
    "connect call failed",
    "all connection attempts failed",
    "connection error",
    "connecterror",
    "connect timeout",
    "read timeout",
    "connection reset by peer",
    "server disconnected",
    "no route to host",
    "temporary failure in name resolution",
    "502 bad gateway",
    "503 service unavailable",
    "504 gateway timeout",
    "http 502",
    "http 503",
    "http 504",
    "no model served",
    "model not found",
)


def is_transport_error(text: str) -> bool:
    """True when an error *string* names a dead/absent inference backend."""
    low = (text or "").lower()
    if not low:
        return False
    if "context" in low or "exceed" in low:
        return False
    return any(marker in low for marker in _TRANSPORT_MARKERS)


def is_model_fault(exc: BaseException) -> bool:
    """True when a step died on a HARD model/backend fault.

    The backend is unreachable, the model is gone (HTTP 404), the server is
    broken (5xx, after retries) or the transport timed out. These are rotatable — the task must be re-claimed by
    the remaining instances instead of failing terminal. Content failures
    (invalid output, syntax, tool errors) and budget failures are NOT model
    faults; context-overflow 5xx is a config problem ``run_agent`` already
    handles by refitting, so it stays out of the recycle path.
    """
    import httpx

    if isinstance(exc, (httpx.TransportError, httpx.TimeoutException, httpx.HTTPStatusError)):
        return True
    text = str(exc)
    if text.startswith("HTTP ") and " from " in text:
        low = text.lower()
        if "context" in low or "exceed" in low:
            return False
        return True
    return is_transport_error(text)


async def _no_tool(name: str, arguments: dict) -> str:  # pragma: no cover
    """Consults run without tools; never called."""
    raise RuntimeError("consult runs have no tools")


MAX_TOOL_RESULT_CHARS = 8_000
MAX_CHECKPOINTS = 32
DISK_MODELS_REFRESH_LOOPS = 12  # refresh disk-model list every ~60s of heartbeats


async def fetch_disk_models(base_url: str) -> list[str]:
    """list models present in the local Ollama store (loadable, not loaded).

    Best effort: any failure returns [] and the roster simply shows fewer
    disk models. Runs the blocking HTTP call in a thread.
    """
    import json as _json
    import urllib.request

    def _fetch() -> list[str]:
        with urllib.request.urlopen(  # noqa: S310 - configured internal URL
            f"{base_url.rstrip('/')}/api/tags", timeout=5
        ) as resp:
            data = _json.loads(resp.read())
        return sorted(m["name"] for m in data.get("models", []))

    try:
        return await asyncio.to_thread(_fetch)
    except Exception:  # noqa: BLE001 - roster advertisement is best effort
        log.debug("disk model fetch failed", exc_info=True)
        return []


async def probe_backend(
    base_url: str,
    *,
    api_key: str | None = None,
    timeout: float = 4.0,
) -> tuple[bool, str]:
    """14.14: readiness probe — can this node actually serve its model?

    A worker process can heartbeat for hours while its inference endpoint is
    down (the backend lives outside the container). Liveness is not
    readiness: before claiming or advertising ready, a node asks its own
    endpoint for a model list. Any 2xx answer counts; a 404 means the wrong
    API flavour (OpenAI vs Ollama), so the next path is tried. Transport
    errors return immediately — a dead host has no other paths either.

    Returns ``(ok, error)``; the error string never contains the api key.
    """
    import json
    import urllib.error
    import urllib.request

    def _model_ids(body: bytes) -> list[str]:
        """Model ids in an OpenAI ``/v1/models`` or Ollama ``/api/tags`` body.

        An empty answer with status 200 is the interesting case: a server that
        is still loading its weights (or a proxy in front of nothing) answers
        the route but serves no model, and a claim there is a guaranteed
        transport death halfway through the task.
        """
        try:
            data = json.loads(body or b"{}")
        except (ValueError, TypeError):
            return []
        if isinstance(data, dict):
            items = data.get("data", data.get("models"))
        else:
            items = data
        if not isinstance(items, list):
            return []
        ids = []
        for item in items:
            if isinstance(item, dict):
                name = item.get("id") or item.get("name") or item.get("model")
                if name:
                    ids.append(str(name))
            elif isinstance(item, str):
                ids.append(item)
        return ids

    def _probe() -> tuple[bool, str]:
        last = "unreachable"
        # Base URLs are configured either as a root (http://host:8095) or with
        # the OpenAI suffix already attached (http://host:8084/v1, node-a).
        # Probing "…/v1/v1/models" answers 404 and a healthy node would look
        # dead, so the suffix is stripped once.
        root = base_url.rstrip("/")
        if root.endswith("/v1"):
            root = root[: -len("/v1")]
        for path in ("/v1/models", "/api/tags", "/health"):
            request = urllib.request.Request(f"{root}{path}")
            if api_key:
                request.add_header("Authorization", f"Bearer {api_key}")
            try:
                with urllib.request.urlopen(  # noqa: S310 - configured internal URL
                    request, timeout=timeout
                ) as resp:
                    body = resp.read()
                if path == "/health":
                    # last resort only: the route exists, say nothing about it
                    return True, ""
                if _model_ids(body):
                    return True, ""
                return False, f"no model served on {path}"
            except urllib.error.HTTPError as exc:
                last = f"HTTP {exc.code} on {path}"
                if exc.code == 404:
                    continue  # try the other API flavour
                return False, last
            except Exception as exc:  # noqa: BLE001 - any failure means unready
                return False, f"{type(exc).__name__}: {exc}"[:200]
        return False, last

    try:
        return await asyncio.to_thread(_probe)
    except Exception as exc:  # noqa: BLE001 - probe must never kill the loop
        return False, f"{type(exc).__name__}: {exc}"[:200]


async def fetch_model_sizes(base_url: str) -> dict[str, int]:
    """15.4.6 fit gate: model disk bytes from the Ollama store listing.

    Returns name -> size in bytes; missing entries mean the size source has
    no data for that model. Best effort: failures return {} and the fit gate
    runs in lenient mode.
    """
    import json as _json
    import urllib.request

    def _fetch() -> dict[str, int]:
        with urllib.request.urlopen(  # noqa: S310 - configured internal URL
            f"{base_url.rstrip('/')}/api/tags", timeout=5
        ) as resp:
            data = _json.loads(resp.read())
        return {m["name"]: int(m.get("size", 0)) for m in data.get("models", []) if m.get("size")}

    try:
        return await asyncio.to_thread(_fetch)
    except Exception:  # noqa: BLE001 - size source is best effort
        log.debug("model size fetch failed", exc_info=True)
        return {}


async def load_model(base_url: str, model: str, keep_alive: str = "30m") -> bool:
    """load a model from the local Ollama store into VRAM (approved request).

    An empty prompt on /api/generate makes Ollama load the model and keep it
    resident for `keep_alive` without generating anything. Best effort: the
    result is reported through a task event, not raised.
    """
    import json as _json
    import urllib.request

    def _load() -> bool:
        body = _json.dumps({"model": model, "keep_alive": keep_alive}).encode()
        req = urllib.request.Request(  # noqa: S310 - configured internal URL
            f"{base_url.rstrip('/')}/api/generate",
            data=body,
            headers={"Content-Type": "application/json"},
        )
        with urllib.request.urlopen(req, timeout=300) as resp:
            return resp.status == 200

    try:
        ok = await asyncio.to_thread(_load)
        log.info("model load %s -> %s", model, "ok" if ok else "failed")
        return ok
    except Exception:  # noqa: BLE001 - load is best effort, reported via event
        log.exception("model load %s failed", model)
        return False


async def pull_model(base_url: str, model: str) -> bool:
    """pull a model from the Ollama registry onto local disk (approved).

    Uses stream=false so the call returns one JSON status object instead of an
    ndjson progress stream. Potentially long (multi-GB) — generous timeout.
    """
    import json as _json
    import urllib.request

    def _pull() -> bool:
        body = _json.dumps({"name": model, "stream": False}).encode()
        req = urllib.request.Request(  # noqa: S310 - configured internal URL
            f"{base_url.rstrip('/')}/api/pull",
            data=body,
            headers={"Content-Type": "application/json"},
        )
        with urllib.request.urlopen(req, timeout=3600) as resp:
            data = _json.loads(resp.read())
        return data.get("status") == "success"

    try:
        ok = await asyncio.to_thread(_pull)
        log.info("model pull %s -> %s", model, "ok" if ok else "failed")
        return ok
    except Exception:  # noqa: BLE001 - pull is best effort, reported via event
        log.exception("model pull %s failed", model)
        return False


async def unload_model(base_url: str, model: str) -> bool:
    """unload a model from VRAM (retirement approved, keep_alive=0).

    The model stays on disk — retirement only frees VRAM and stops the mesh
    from planning around it.
    """
    import json as _json
    import urllib.request

    def _unload() -> bool:
        body = _json.dumps({"model": model, "keep_alive": 0}).encode()
        req = urllib.request.Request(  # noqa: S310 - configured internal URL
            f"{base_url.rstrip('/')}/api/generate",
            data=body,
            headers={"Content-Type": "application/json"},
        )
        with urllib.request.urlopen(req, timeout=30) as resp:
            return resp.status == 200

    try:
        ok = await asyncio.to_thread(_unload)
        log.info("model unload %s -> %s", model, "ok" if ok else "failed")
        return ok
    except Exception:  # noqa: BLE001 - unload is best effort
        log.exception("model unload %s failed", model)
        return False


HEARTBEAT_INTERVAL_S = 5
# must match pull_commands(max_deliver=...) — the last delivery is the
# one that dead-letters instead of nak'ing into a silent drop.
MAX_DELIVER = 3


# mesh_submit — the agent-facing tool that throws a task back into the
# mesh. This is the core of self-orchestration: a coder inside task X can
# submit an independent sub-task itself instead of the orchestrator doing it.
MESH_SUBMIT_TOOL = {
    "type": "function",
    "function": {
        "name": "mesh_submit",
        "description": (
            "Submit an independent task into the mesh. The mesh runs it on its "
            "own pipeline (planner->coder->critic) and returns the new task_id. "
            "Use for sub-goals that are independent of your current deliverable. "
            "Only one level of re-submission is allowed."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "task": {
                    "type": "string",
                    "description": "Full task description for the mesh.",
                },
                "context": {
                    "type": "string",
                    "description": "Optional context for the submitted task.",
                },
                "fanout": {
                    "type": "boolean",
                    "description": "Let the orchestrator split the plan into independent subtasks.",
                },
            },
            "required": ["task"],
        },
    },
}


def tool_key(command_id: str, name: str, arguments: dict) -> str:
    blob = json.dumps(arguments, sort_keys=True, default=str)
    digest = hashlib.sha256(f"{command_id}|{name}|{blob}".encode()).hexdigest()
    return digest[:32]


def python_syntax_errors(files: dict[str, str]) -> list[str]:
    """Compile Python sources and return human-readable syntax errors."""

    errors: list[str] = []
    for path, content in files.items():
        if not path.endswith(".py"):
            continue
        try:
            compile(content, path, "exec")
        except SyntaxError as exc:
            errors.append(f"{path}:{exc.lineno}: {exc.msg}")
    return errors


def merge_written_files(output: CoderOutput, written: dict[str, str]) -> dict[str, str]:
    """Combine artifacts returned as JSON with files written through tools.

    Small models often use ``write_file`` and then return an empty ``files``
    list. Adopt those writes so the orchestrator and critic see the artifact.
    """

    merged = dict(written)
    merged.update({item.path: item.content for item in output.files})
    return merged


def max_tool_steps_for(
    role: Role | str, settings: Settings, budgets: adaptive.BudgetStore | None = None
) -> int:
    """Per-role tool budget, learned (adaptive) when enabled.

    The adaptive store refines the step ceiling from observed completions;
    the config's value (planner_max_tool_steps / max_tool_steps) is the
    *initial* seed so operator-tuned budgets are not clobbered on first use.
    When adaptive budgets are disabled, the static config value is returned.
    """
    name = role.value if isinstance(role, Role) else str(role)
    seed = (
        settings.planner_max_tool_steps if name == Role.PLANNER.value else settings.max_tool_steps
    )
    if not settings.adaptive_budgets:
        return seed
    store = budgets or adaptive.BudgetStore()
    return store.get(name, seed=adaptive.StepBudget(steps=seed, timeout_s=0)).steps


def with_layout_note(prompt: str, workspace_root: str) -> str:
    """Append the repo-layout note that keeps models out of the stale /app copy."""
    return f"{prompt}\n\n{repo_layout_note(workspace_root)}"


def checked_files(output: object) -> list[FileArtifact]:
    """Files the ship gate must check: artifacts plus noop evidence paths."""
    files = list(getattr(output, "files", []) or [])
    if getattr(output, "noop", False):
        files += [FileArtifact(path=p, content="") for p in getattr(output, "evidence", []) or []]
    return files


def claimed_contents(output: object) -> dict[str, str]:
    """Path -> content for every claimed artifact (models or plain dicts)."""
    claimed: dict[str, str] = {}
    for f in getattr(output, "files", None) or []:
        if isinstance(f, dict):
            path, content = f.get("path"), f.get("content", "")
        else:
            path, content = getattr(f, "path", None), getattr(f, "content", "")
        if isinstance(path, str) and path:
            claimed[path] = content if isinstance(content, str) else ""
    return claimed


class Worker:
    def __init__(
        self,
        settings: Settings | None = None,
        *,
        backend=None,
        tools=None,
        bus: Bus | None = None,
    ):
        self.settings = settings or get_settings()
        self.bus = bus or Bus(self.settings)
        self.backend = backend
        self.tools = tools
        self._stop = asyncio.Event()
        self._budgets = adaptive.BudgetStore()
        # Concurrency: one worker process may run up to max_concurrency tasks
        # at once (the backend serves N parallel slots). The set holds live
        # asyncio tasks, the dict maps them to their ledger task id so status
        # and heartbeat can report what is running.
        self._active: set[asyncio.Task] = set()
        self._active_ids: dict[asyncio.Task, str] = {}
        # Anything claimed before this instant belongs to a previous process:
        # a restart reuses the instance id, so the ledger cannot tell the dead
        # process from this one by claimed_by alone.
        self._boot_epoch = time.time()
        self._slots = asyncio.Semaphore(self.settings.max_concurrency)
        self._subscription = None
        self._written_files: dict[str, str] = {}
        self._heartbeat_loops = 0
        self._disk_models: list[str] = []
        # models currently loaded in the local inference backend
        # (refreshed in the heartbeat loop; used by the alloc gate).
        self._loaded_models: set[str] = set()
        # Epoch until which this worker stands down from claiming after a
        # hard model fault (avoids immediately re-winning the very
        # task that just died on this instance).
        self._model_fault_until: float = 0.0
        # Consecutive lane faults without a successful step in between. A
        # dead backend stays dead: the stand-down doubles per repeat (capped)
        # instead of retrying the same corpse every two minutes.
        self._fault_streak: int = 0
        # Cached readiness of this node's inference backend. Starts
        # optimistic; the first heartbeat/claim poll replaces it with a real
        # probe so a dead :8095 keeps the node out of the pool.
        self._backend_ok: bool = True
        self._backend_error: str = ""
        self._backend_probe_at: float = 0.0

    @property
    def role(self) -> Role:
        return self.settings.role

    # -- concurrency -------------------------------------------------------
    @property
    def _busy(self) -> bool:
        """True while at least one task runs here (roster/status field)."""
        return bool(self._active)

    @property
    def _current_task(self) -> str | None:
        """Newest task id; the roster keeps the single-task field it always had."""
        ids = list(self._active_ids.values())
        return ids[-1] if ids else None

    def _start(self, task_id: str, coro: Coroutine[object, object, object]) -> None:
        """Run a claimed/commanded task in the background, bounded by slots.

        One process serves several tasks at once when max_concurrency > 1 (a
        4-slot backend wants 4 in flight); the semaphore keeps at most that
        many running so each gets a full slot instead of queueing on the
        server. Never raises into the caller: the loop that spawned must keep
        polling.
        """
        task = asyncio.create_task(self._bounded(coro))
        self._active.add(task)
        self._active_ids[task] = task_id

        def _done(finished: asyncio.Task) -> None:
            self._active.discard(finished)
            self._active_ids.pop(finished, None)
            if finished.cancelled():
                return
            exc = finished.exception()
            if exc is not None:
                log.error("worker task crashed", exc_info=exc, extra={"task_id": task_id})

        task.add_done_callback(_done)

    async def _bounded(self, coro: Coroutine[object, object, object]) -> object:
        async with self._slots:
            return await coro

    def _at_capacity(self) -> bool:
        return len(self._active) >= self.settings.max_concurrency

    # -- lifecycle ---------------------------------------------------------
    async def start(self) -> None:
        await self.bus.connect()
        # A restart inherits its own claims from the dead process. Releasing
        # them here is the only thing that keeps the task out of an ~80 min
        # wait for claim_ttl (critic timeout doubled).
        await self._release_dead_claims()
        Path(self.settings.workspace_root).mkdir(parents=True, exist_ok=True)
        if self.backend is None:
            self.backend = make_backend(self.settings)
        if self.tools is None and self.settings.mcp_enabled:
            client = MCPClient(self.settings)
            await client.start()
            self.tools = client
        self._subscription = await self.bus.pull_commands(self.role)
        # Q6: graceful stop broadcast on mesh.shutdown (workers never publish).
        # An envelope node targets one worker; None stops every worker.
        assert self.bus.nc is not None
        await self.bus.nc.subscribe(SUBJECT_SHUTDOWN, cb=self._on_shutdown)
        if self.settings.worktree_sandbox and self.settings.worktree_repo_root:
            # A previous container may have died between "worktree add" and
            # "worktree remove", leaving records for directories that are gone.
            try:
                dropped = await prune_stale(Path(self.settings.worktree_repo_root))
                if dropped:
                    log.info("pruned stale worktrees", extra={"dropped": dropped})
            except Exception:  # noqa: BLE001 - hygiene must never block startup
                log.warning("worktree prune failed", exc_info=True)
        log.info(
            "worker ready",
            extra={
                "role": self.role.value,
                "node": self.settings.node_name,
                "model": self.settings.model_for(self.role),
                "mcp": bool(self.tools and getattr(self.tools, "available", False)),
            },
        )
        await asyncio.gather(
            self._command_loop(),
            self._heartbeat_loop(),
            self._model_decision_loop(),
            *((self._claim_loop(),) if self.settings.mesh_claim else ()),
        )

    async def stop(self) -> None:
        self._stop.set()
        # In-flight tasks would outlive the process; cancel them so a
        # redeploy does not leave half-finished worktrees behind.
        pending = [task for task in self._active if not task.done()]
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)

    async def _paused(self) -> bool:
        """True while this node is human-paused (no claims)."""
        node = await self.bus.get_node(self.settings.node_name)
        return node is not None and node.paused

    async def _backend_ready(self, *, force: bool = False) -> bool:
        """14.14: cached readiness probe of this node's inference backend.

        Cached for ``backend_probe_ttl_s`` so the claim loop (one poll per
        second) does not hammer the endpoint. A dead backend flips the node to
        unready: it stops claiming and advertises ``healthy=False``, so the
        orchestrator skips it as well. Set ``BACKEND_PROBE_ENABLED=false`` for
        workers that legitimately have no local backend.
        """
        if not self.settings.backend_probe_enabled:
            return True
        now = time.time()
        if not force and now - self._backend_probe_at < self.settings.backend_probe_ttl_s:
            return self._backend_ok
        ok, error = await probe_backend(
            self.settings.inference_base_url,
            api_key=secret_text(self.settings.inference_api_key),
            timeout=self.settings.backend_probe_timeout_s,
        )
        self._backend_probe_at = now
        if ok != self._backend_ok:
            if ok:
                log.info("backend ready again — claims resumed")
            else:
                log.warning(
                    "backend unready — node stops claiming and is skipped for dispatch",
                    extra={
                        "node": self.settings.node_name,
                        "base_url": self.settings.inference_base_url,
                        "error": error,
                    },
                )
        self._backend_ok = ok
        self._backend_error = error
        return ok

    async def _on_shutdown(self, msg) -> None:
        """Q6: respond to a graceful-stop broadcast on mesh.shutdown.

        Workers only ever subscribe here, never publish. An envelope ``node``
        targets one worker; None means stop every worker. Best effort.
        """
        try:
            envelope = Envelope.model_validate_json(msg.data)
        except Exception:  # noqa: BLE001 - never let a bad broadcast kill us
            log.warning("ignoring unparseable shutdown broadcast")
            return
        if envelope.node is not None and envelope.node != self.settings.node_name:
            return  # targeted at another worker
        log.info(
            "shutdown broadcast received",
            extra={"node": self.settings.node_name, "target": envelope.node or "*"},
        )
        await self.stop()

    async def aclose(self) -> None:
        self._stop.set()
        if self.tools is not None:
            try:
                await self.tools.close()
            except Exception:  # noqa: BLE001
                log.debug("tool shutdown failed", exc_info=True)
        if self.backend is not None:
            try:
                await self.backend.close()
            except Exception:  # noqa: BLE001
                log.debug("backend shutdown failed", exc_info=True)
        await self.bus.close()

    # -- loops -------------------------------------------------------------
    async def _command_loop(self) -> None:
        while not self._stop.is_set():
            messages = await self.bus.fetch(self._subscription, batch=1, timeout_s=5)
            for message in messages:
                try:
                    await self._handle(message)
                except Exception:  # noqa: BLE001 - never kill the loop
                    log.exception("command handling failed")
                    try:
                        await message.nak()
                    except Exception:  # noqa: BLE001
                        pass

    async def _fit_check(self, base_url: str, model: str) -> tuple[bool, str]:
        """15.4.6 admission gate: reject a load that fits no card.

        Best effort end to end: a failed VRAM probe or size source runs the
        gate lenient (a measurement outage must not brick every load).
        """
        if not self.settings.vram_fit_gate:
            return True, "gate-off"
        size = (await fetch_model_sizes(base_url)).get(model)
        min_free = 0
        try:
            from memnc.vram_probe import probe_gpus

            cards = probe_gpus()
            if cards:
                min_free = min(total - used for used, total in cards)
            else:
                from memnc.vram_probe import probe_vram

                used, total = probe_vram()
                min_free = total - used
        except Exception:  # noqa: BLE001 - probe failure degrades to lenient
            log.debug("fit gate vram probe failed", exc_info=True)
        res = fit(
            min_free_bytes=min_free,
            model_bytes=size,
            placement=placement_for(model, self.settings.moe_hot_cache_models),
            hot_cache_capable=self.settings.moe_hot_cache_capable,
            strict=False,
        )
        if not res.fits:
            log.warning(
                "model load rejected by fit gate: %s (%s)",
                model,
                res.reason,
                extra={"node": self.settings.node_name, "model": model},
            )
        return res.fits, res.reason

    async def _post_load_check(self, base_url: str, model: str) -> None:
        """15.4.6: detect a rest-split load and discard it.

        If the resident footprint is far below the weight bytes, the loader
        spilled to system RAM; unload and log the degraded marker. Best
        effort, never raises.
        """
        if not self.settings.vram_fit_gate:
            return
        try:
            size = (await fetch_model_sizes(base_url)).get(model)
            if not size:
                return
            from memnc.vram_probe import fetch_loaded_models

            loaded = {e["model"]: e.get("vram_mb", 0.0) for e in fetch_loaded_models(base_url)}
            vram_bytes = loaded.get(model, 0.0) * MIB
            if rest_split(vram_bytes, size):
                log.warning(
                    "degraded:rest-split detected, unloading %s "
                    "(resident %.1f MB vs %.1f MB weights)",
                    model,
                    vram_bytes / MIB,
                    size / MIB,
                )
                await unload_model(base_url, model)
        except Exception:  # noqa: BLE001 - post-load check is best effort
            log.debug("post-load rest-split check failed", exc_info=True)

    # -- model decisions ----------------------------------
    async def _model_decision_loop(self) -> None:
        """Watch approve/reject decisions; on approve, load the model from disk.

        Every node sees the decision (broadcast), but only nodes that actually
        hold the model on disk act — the others ack and ignore.
        """
        try:
            subscription = await self.bus.pull_model_decisions(
                durable=f"worker-{self.settings.node_name}-model-decisions"
            )
        except Exception:  # noqa: BLE001 - never kill startup over this
            log.exception("model decision subscription failed")
            return
        while not self._stop.is_set():
            messages = await self.bus.fetch(subscription, batch=1, timeout_s=5)
            for message in messages:
                try:
                    await self._handle_model_decision(message)
                except Exception:  # noqa: BLE001 - never kill the loop
                    log.exception("model decision handling failed")
                    try:
                        await message.nak()
                    except Exception:  # noqa: BLE001
                        pass

    async def _handle_model_decision(self, message) -> None:
        envelope = Envelope.model_validate_json(message.data)
        request = ModelRequest.model_validate(envelope.payload.get("request", {}))
        if request.status != "approved":
            await message.ack()
            return
        base_url = self.settings.inference_base_url
        if request.action == "pull":
            # approved pull — whitelist was checked by the approver's side
            # as a guard, but re-check locally; never pull unlisted models.
            if not model_pull_allowed(request.model, self.settings.model_pull_whitelist):
                log.warning("approved pull %s refused: not whitelisted", request.model)
                await message.ack()
                return
            ok = await pull_model(base_url, request.model)
            if ok:
                self._disk_models = await fetch_disk_models(base_url)
                fits, _reason = await self._fit_check(base_url, request.model)
                if fits:
                    await load_model(base_url, request.model)
                    await self._post_load_check(base_url, request.model)
            log.info(
                "model pull executed",
                extra={
                    "node": self.settings.node_name,
                    "model": request.model,
                    "request": request.request_id,
                    "ok": ok,
                },
            )
            await message.ack()
            return
        if request.action == "retire":
            # approved retirement — unload from VRAM; the model stays on
            # disk. Mark the reputation entry so the claim gate skips it.
            ok = await unload_model(base_url, request.model)
            try:
                rep = await self.bus.get_reputation(request.model)
                rep.retired = True
                assert self.bus.kv is not None
                await self.bus.kv.put(
                    reputation_key(request.model),
                    rep.model_dump_json().encode(),
                )
            except Exception:  # noqa: BLE001 - reputation is best effort
                log.debug("retire reputation update failed", exc_info=True)
            log.info(
                "model retirement executed",
                extra={
                    "node": self.settings.node_name,
                    "model": request.model,
                    "request": request.request_id,
                    "ok": ok,
                },
            )
            await message.ack()
            return
        if request.model not in self._disk_models:
            # Not on this node's disk — another node owns the load.
            await message.ack()
            return
        fits, _reason = await self._fit_check(base_url, request.model)
        ok = await load_model(base_url, request.model) if fits else False
        if ok:
            await self._post_load_check(base_url, request.model)
        log.info(
            "model decision executed",
            extra={
                "node": self.settings.node_name,
                "model": request.model,
                "request": request.request_id,
                "ok": ok,
            },
        )
        await message.ack()

    async def _heartbeat_loop(self) -> None:
        model = self.settings.model_for(self.role)
        while not self._stop.is_set():
            self._heartbeat_loops += 1
            # 14.14: the heartbeat carries readiness, not just liveness. A
            # node whose backend is down still beats (the process is up) but
            # advertises healthy=False so it is never routed work.
            await self._backend_ready()
            envelope = Envelope(
                task_id="heartbeat",
                trace_id="heartbeat",
                kind="heartbeat",
                role=self.role,
                node=self.settings.node_name,
                payload={
                    "role": self.role.value,
                    "node": self.settings.node_name,
                    "model": model,
                    # The harness this instance runs (registry info).
                    "harness": self.settings.harness_coder,
                    "busy": self._busy,
                    "task_id": self._current_task,
                    "healthy": self._backend_ok,
                },
            )
            try:
                assert self.bus.nc is not None
                await self.bus.nc.publish(
                    SUBJECT_HEARTBEAT.format(node=self.settings.node_name),
                    envelope.model_dump_json().encode(),
                )
            except Exception:  # noqa: BLE001 - heartbeat is best effort
                log.debug("heartbeat failed", exc_info=True)
            # refresh this node's roster entry (models/VRAM/GPU merged in).
            # also advertise models present on local disk (loadable but
            # not loaded), refreshed every DISK_MODELS_REFRESH_LOOPS beats.
            try:
                if self._heartbeat_loops % DISK_MODELS_REFRESH_LOOPS == 0:
                    self._disk_models = await fetch_disk_models(self.settings.inference_base_url)
                    # also refresh locally loaded models (alloc gate).
                    self._loaded_models = {
                        entry["model"]
                        for entry in await asyncio.to_thread(
                            fetch_loaded_models,
                            self.settings.inference_base_url,
                        )
                    }
                await self.bus.advertise_node(
                    NodeInfo(
                        node_id=self.settings.node_name,
                        version=code_version(),
                        roles=[self.role.value],
                        models=[model],
                        disk_models=list(self._disk_models),
                        vram_gb=self.settings.node_vram_gb,
                        gpu=self.settings.node_gpu,
                        labels=self.settings.label_list,
                        # The harness this node's instances run by default;
                        # a task may override it via TaskSubmission.
                        harness=self.settings.harness_coder,
                        healthy=self._backend_ok,
                        health_error=self._backend_error,
                    )
                )
                # One roster entry per instance, so the pool selects among
                # (host, role, model, harness) combinations instead of only
                # among nodes.
                await self.bus.advertise_instance(
                    InstanceInfo(
                        instance_id=self._instance_id(),
                        node_id=self.settings.node_name,
                        role=self.role.value,
                        model=model,
                        harness=self.settings.harness_coder,
                        busy=self._busy,
                        task_id=self._current_task,
                        version=code_version(),
                    )
                )
            except Exception:  # noqa: BLE001 - roster refresh is best effort
                log.debug("roster advertise failed", exc_info=True)
            await asyncio.sleep(HEARTBEAT_INTERVAL_S)

    # -- command handling --------------------------------------------------
    async def _retry_or_dead_letter(
        self, message, envelope: Envelope, reason: str, delay: float = 2.0
    ) -> None:
        """Explicit DLQ instead of silent redelivery exhaustion.

        A command we refuse to run (wrong node, stale code, alloc elsewhere)
        is naked back onto the stream so a matching worker can take it. After
        ``MAX_DELIVER`` attempts JetStream stops redelivering anyway — so the
        last attempt dead-letters the envelope (mesh.dlq) and acks it, making
        the drop visible instead of silent.
        """
        delivered = 0
        metadata = getattr(message, "metadata", None)
        if metadata is not None:
            delivered = getattr(metadata, "num_delivered", 0) or 0
        if delivered >= MAX_DELIVER:
            await self.bus.dead_letter(envelope, f"{reason} (max_deliver {MAX_DELIVER} exhausted)")
            await message.ack()
            return
        try:
            await message.nak(delay=delay)
        except Exception:  # noqa: BLE001
            await message.nak()

    async def _handle(self, message) -> None:
        envelope = Envelope.model_validate_json(message.data)
        # Weak->strong routing: a command with prefer_node set is for that
        # node only — everyone else naks so a matching worker claims it.
        # Prefix match: worker node_names are role-suffixed (node-a-planner,
        # node-a-coder, ...) while prefer_node names the host (node-a).
        prefer = envelope.payload.get("prefer_node", "")
        if prefer and not self.settings.node_name.startswith(prefer):
            await self._retry_or_dead_letter(
                message, envelope, f"prefer_node {prefer} is another host"
            )
            return
        # Revocation is not a scheduler hint: commands are broadcast, so a
        # worker whose node was revoked would still execute them even though
        # the roster no longer lists it. Refuse before any side effect and
        # nak, so a live node takes the command instead (roster cut).
        revocation_of = getattr(self.bus, "revocation_of", None)
        if revocation_of is not None:
            try:
                record = await revocation_of(self.settings.node_name)
            except Exception as exc:  # noqa: BLE001 - fail open, log loudly
                record = None
                log.warning(
                    "revocation check failed",
                    extra={"node": self.settings.node_name, "error": str(exc)},
                )
            if record is not None:
                log.warning(
                    "node is revoked, refusing command",
                    extra={
                        "node": self.settings.node_name,
                        "task_id": envelope.task_id,
                        "reason": getattr(record, "reason", ""),
                    },
                )
                await self._retry_or_dead_letter(
                    message, envelope, f"node {self.settings.node_name} is revoked"
                )
                return
        # P4 slice 2: refuse commands from a mesh running different code.
        # The orchestrator stamps mesh_version into every dispatch; a stale
        # worker naks (like prefer_node) so the command stays available for
        # a compliant node; if none exists it eventually dead-letters —
        # the visible "upgrade this node" signal.
        expected = (envelope.payload or {}).get("mesh_version", "")
        if expected and self.settings.enforce_node_version and is_stale(expected, code_version()):
            log.warning(
                "version mismatch, refusing command",
                extra={
                    "task_id": envelope.task_id,
                    "expected": expected,
                    "running": code_version(),
                },
            )
            await self._retry_or_dead_letter(
                message, envelope, f"code version {code_version()} != mesh {expected}"
            )
            return
        snapshot = await self.bus.get_snapshot(envelope.task_id)
        if snapshot is None:
            await self.bus.dead_letter(envelope, "unknown task")
            await message.ack()
            return
        if snapshot.state in TERMINAL_STATES:
            # A command that outlived its task (redelivery after a finish or
            # cancel) must not run again: its side effects are already decided.
            # Acknowledge it with a terminal/not-run reason instead of a silent
            # ack, so the sender sees the refusal; execution is skipped.
            log.info(
                "skipping command for a finished task",
                extra={"task_id": envelope.task_id, "command_id": envelope.id},
            )
            try:
                await self.bus.publish_command_ack(envelope, "terminal-not-run")
            except Exception:  # noqa: BLE001 - the ack is best effort
                log.debug("command ack publish failed", exc_info=True)
            await message.ack()
            return
        # planner allocation gate — a command with an alloc claim is for
        # the claimed node only, unless the claimed model is loaded here.
        alloc = envelope.payload.get("alloc") or None
        if alloc and alloc.get("node") and not self.settings.node_name.startswith(alloc["node"]):
            model = envelope.payload.get("model_override") or snapshot.needs.model
            if not (model and model in self._loaded_models):
                await self._retry_or_dead_letter(
                    message, envelope, f"alloc belongs to node {alloc['node']}"
                )
                return

        # Cross-node artifact transfer: commands may land on a host that never
        # saw the coder's checkout. Import the newest published revision only
        # *after* the alloc gate — a command this node must not run also must
        # not write files here — and only into a private target, never the
        # shared checkout a human reviews.
        await self._import_artifacts(envelope.task_id)

        # Concurrency: hand the run to a free slot and return to the pull
        # loop. The task acks the message itself when done, so a full
        # worker leaves backpressure on the NATS side instead of blocking
        # the consumer (and the other in-flight tasks).
        self._start(envelope.task_id, self._execute_command(message, envelope, snapshot))

    # -- cross-node artifacts ------------------------------------------
    def _artifacts(self) -> ArtifactStore:
        store = getattr(self, "_artifact_store", None)
        if store is None:
            store = ArtifactStore(self.bus.js, self.settings)
            self._artifact_store = store
        return store

    def _artifact_import_root(self, task_id: str) -> Path | None:
        """Private import target for ``task_id``, or None when unpublished.

        Never the shared checkout: importing there rewrote the very tree a
        human reviews. A deployment that wants the handoff sets
        ``artifact_import_root`` to a writable private directory.
        """
        base = getattr(self.settings, "artifact_import_root", None)
        return None if base is None else Path(base) / task_id

    async def _import_artifacts(self, task_id: str, target: Path | None = None) -> None:
        """Materialise another node's latest revision.

        ``target`` is the checkout the next step reads (a fresh worktree);
        without it the configured ``artifact_import_root`` is used, which is
        only useful for inspection. The shared checkout is never written to.
        """
        if not getattr(self.settings, "artifact_transfer", False):
            return
        destination = target if target is not None else self._artifact_import_root(task_id)
        if destination is None:
            return
        store = self._artifacts()
        try:
            latest = await store.latest(task_id)
            if latest is None:
                return
            if latest.get("node") == self.settings.node_name:
                # Our own publish: the branch already carries these bytes.
                return
            report = await store.import_latest(
                task_id, destination, shared_root=Path(self.settings.workspace_root)
            )
        except Exception as exc:  # noqa: BLE001 - never block a step on transfer
            log.warning(
                "artifact import failed",
                extra={"task_id": task_id, "target": str(destination), "error": str(exc)},
            )
            return
        if report.rejected:
            log.warning(
                "artifact import left files untouched",
                extra={
                    "task_id": task_id,
                    "rejected": {p: str(c) for p, c in report.rejected.items()},
                },
            )

    async def _publish_artifacts(
        self,
        task_id: str,
        *,
        attempt: int,
        files: dict[str, bytes],
        deletions: list[str],
        base: str,
        repo: Path,
        manifest: dict[str, str] | None = None,
    ) -> None:
        """Publish this step's bytes and deletions for the other nodes.

        ``manifest`` is the git blob index of ``base``; the caller passes it
        when the checkout is about to be torn down.
        """
        if not getattr(self.settings, "artifact_transfer", False):
            return
        if not files and not deletions:
            return
        try:
            if manifest is None:
                manifest = await base_manifest(repo, base)
            await self._artifacts().publish(
                task_id,
                files=files,
                deletions=deletions,
                node=self.settings.node_name,
                attempt=attempt,
                base=base,
                base_files=manifest,
            )
        except ArtifactError as exc:
            log.warning(
                "artifact publish refused",
                extra={"task_id": task_id, "code": str(exc.code), "detail": exc.detail},
            )
        except Exception as exc:  # noqa: BLE001 - transfer must not fail the task
            log.warning(
                "artifact publish failed",
                extra={"task_id": task_id, "error": str(exc)},
            )

    async def _execute_command(self, message, envelope: Envelope, snapshot: TaskSnapshot) -> None:
        """Run one command and publish its result (formerly inline in _handle)."""
        timeout_s = (
            envelope.timeout_ms / 1000
            if envelope.timeout_ms
            else self._timeout_for_role(envelope.role or self.role)
        )
        log.info(
            "command received",
            extra={
                "task_id": envelope.task_id,
                "role": self.role.value,
                "command_id": envelope.id,
                "timeout_s": timeout_s,
            },
        )
        try:
            result = await asyncio.wait_for(self._run_with_beats(envelope, snapshot), timeout=timeout_s + 5)
        except TimeoutError:
            result = ResultPayload(ok=False, error="worker timed out", fault="model")
        except Exception as exc:  # noqa: BLE001
            log.exception("agent run failed", extra={"task_id": envelope.task_id})
            result = ResultPayload(
                ok=False,
                error=f"{type(exc).__name__}: {exc}",
                fault="model" if is_model_fault(exc) else "",
            )

        self._record_budget_outcome(envelope, result)
        if result.ok:
            self._fault_streak = 0

        # P1.1/T3.19: a lane fault is not a content failure. In the command
        # path the orchestrator would only see ok=False and burn an attempt,
        # so the worker releases the claim itself — same contract as the
        # self-pipeline recycle.
        if (
            not result.ok
            and result.fault == "model"
            and self.settings.model_fault_recycle
        ):
            fresh = await self.bus.get_snapshot(snapshot.task_id) or snapshot
            await self._model_fault_recycle(
                fresh, envelope.role or self.role, result
            )
            await message.ack()
            return

        result_envelope = Envelope(
            task_id=envelope.task_id,
            trace_id=envelope.trace_id,
            correlation_id=envelope.id,
            kind="result",
            role=self.role,
            node=self.settings.node_name,
            state=snapshot.state,
            attempt=snapshot.attempt,
            payload=result.model_dump(),
        )
        await self.bus.publish_envelope(
            SUBJECT_RESULT.format(role=self.role.value), result_envelope
        )
        await message.ack()
        log.info(
            "result published",
            extra={
                "task_id": envelope.task_id,
                "role": self.role.value,
                "ok": result.ok,
                "tool_steps": result.tool_steps,
            },
        )

    async def _run(self, envelope: Envelope, snapshot: TaskSnapshot) -> ResultPayload:
        """Run one role step; stamp the executed model onto the result."""
        result = await self._run_impl(envelope, snapshot)
        result.model = self._command_model(envelope, envelope.role or self.role)
        return result

    def _command_model(self, envelope: Envelope, role: Role) -> str:
        """The model a command runs on: its dispatch override, else the role default."""
        return (envelope.payload or {}).get("model_override") or self.settings.model_for(role)

    async def _run_consult(
        self, envelope: Envelope, role: Role, model: str, consult: dict
    ) -> ResultPayload:
        """mesh-clarify: answer a peer's question as a consult."""
        try:
            request = ConsultRequest.model_validate(consult)
        except ValidationError as exc:
            return ResultPayload(ok=False, error=f"invalid consult request: {exc}")
        messages = [
            {"role": "system", "content": CONSULT_SYSTEM_PROMPT},
            {
                "role": "user",
                "content": build_consult_user_prompt(role, envelope.payload or {}),
            },
        ]
        try:
            run = await run_agent(
                backend=self.backend,
                model=model,
                messages=messages,
                tools=[],
                max_steps=0,
                execute_tool=_no_tool,
                temperature=0.2,
                num_ctx=self.settings.num_ctx,
                num_predict=self.settings.num_predict,
            )
        except Exception as exc:  # noqa: BLE001
            return ResultPayload(
                ok=False,
                error=f"agent error: {exc}",
                fault="model" if is_model_fault(exc) else "",
            )
        try:
            answer = ConsultAnswer.model_validate(extract_json(run.content))
        except (ValueError, ValidationError) as exc:
            return ResultPayload(ok=False, error=f"invalid consult answer: {exc}")
        log.info(
            "consult %s -> %s: %s",
            request.question[:60],
            role.value,
            answer.answer[:80] if answer.answer else answer.cannot_answer[:80],
        )
        return ResultPayload(
            ok=True,
            output={"consult": answer.model_dump()},
            prompt_version=PROMPT_VERSION,
        )

    # --- adaptive budget wiring ------------------------------------------
    def _budget_for(self, role: Role | str) -> adaptive.StepBudget:
        """Per-role budget: config value seeds the store, learned store wins."""
        name = role.value if isinstance(role, Role) else str(role)
        if name == Role.PLANNER.value:
            seed = adaptive.StepBudget(
                steps=self.settings.planner_max_tool_steps,
                timeout_s=self.settings.planner_timeout_s,
            )
        else:
            seed = adaptive.StepBudget(
                steps=self.settings.max_tool_steps,
                timeout_s=self.settings.timeout_for(role),
            )
        if not self.settings.adaptive_budgets:
            return seed
        return self._budgets.get(name, seed=seed)

    def _timeout_for_role(self, role: Role) -> float:
        """Learned (or config) timeout for one role, in seconds."""
        return float(self._budget_for(role).timeout_s)

    def _record_budget_outcome(self, envelope: Envelope, result: ResultPayload) -> None:
        """Feed one observed run outcome back into the learned budget.

        Only enables when adaptive budgets are on; consult runs are skipped
        (they are not the role's own tool budget). A worker timeout raises the
        budget; a clean success lowers it; a step-ceiling hit keeps the
        timeout but widens the step budget.
        """
        if not self.settings.adaptive_budgets:
            return
        role = envelope.role or self.role
        if (envelope.payload or {}).get("consult"):
            return
        if result.ok:
            outcome = adaptive.Outcome.SUCCESS
        elif result.error and "worker timed out" in result.error:
            outcome = adaptive.Outcome.TIMEOUT
        else:
            outcome = adaptive.Outcome.STEP_LIMIT
        try:
            learned = self._budgets.record(role.value, outcome, seed=self._budget_for(role))
            log.info(
                "budget learned",
                extra={
                    "role": role.value,
                    "outcome": outcome.value,
                    "steps": learned.steps,
                    "timeout_s": learned.timeout_s,
                },
            )
        except Exception:  # noqa: BLE001 - learning must never break a run
            log.exception("budget record failed", extra={"role": role.value})

    def _workspace_fault(self) -> str:
        """Refuse to run when the repo checkout is not actually mounted.

        An empty workspace makes a model ask content-free questions ("the
        roadmap does not exist, should I create it?") that burn a human round
        trip and can never be answered from the task text. When the worktree
        sandbox is on, the repo checkout is required for every role, so a
        missing one is a wiring fault: fail the task loudly instead of asking.
        """
        if not self.settings.worktree_sandbox:
            return ""
        root = Path(self.settings.workspace_root)
        repo = Path(self.settings.worktree_repo_root or root)
        if not (repo / ".git").exists():
            return (
                f"workspace not mounted: {repo} is not a git checkout "
                "(WORKTREE_REPO_ROOT); refusing to ask questions about a "
                "repository the worker cannot see"
            )
        return ""

    async def _run_impl(self, envelope: Envelope, snapshot: TaskSnapshot) -> ResultPayload:
        role = envelope.role or self.role
        fault = self._workspace_fault()
        if fault:
            log.error(fault, extra={"role": role.value, "task_id": snapshot.task_id})
            return ResultPayload(ok=False, error=fault)

        # Retry-with-intent: an explicit model override on the snapshot wins
        # over the worker's role default.
        model = self._command_model(envelope, role)
        # mesh-clarify: this command is a peer consult, not a role run.
        consult = (envelope.payload or {}).get("consult")
        if consult:
            return await self._run_consult(envelope, role, model, consult)
        # Harness layer (14.14): external harnesses take the coder role via
        # the generic Harness contract; "inproc" keeps the built-in loop.
        harness_name = (envelope.payload or {}).get("harness") or self.settings.harness_coder
        if role is Role.CODER and harness_name != "inproc":
            return await self._run_harness(
                envelope,
                role,
                model,
                harness_name,
                acceptance=str((envelope.payload or {}).get("acceptance") or ""),
                declared_changes=(envelope.payload or {}).get("changes"),
            )
        self._written_files = {}
        tools = self._role_tools(role)
        # agents as submitters — every role may throw sub-tasks back
        # into the mesh (bounded by max_submit_depth in the orchestrator).
        tools.append(MESH_SUBMIT_TOOL)
        user_prompt = build_user_prompt(role, envelope.payload or {}, self._message_tuple(envelope))
        user_prompt = with_layout_note(user_prompt, str(self.settings.workspace_root))
        # SIM self-improvement loop (arXiv 2611.18856): feed the measured
        # outcome of past edit-groups so failures are not repeated. The planner
        # plans change and must avoid repeating failures; the critic judges
        # correctness/completeness against the plan and must be aware of the
        # same empirically-recorded failure patterns (Q4: critic was a pure
        # language verdict with no failure context). Executors (coder) stay
        # unscoped. Digest is filtered to the active model.
        sim_digest = self._sim_digest_for(model)
        if sim_digest and role in (Role.PLANNER, Role.CRITIC):
            user_prompt = f"{user_prompt}\n\n{sim_digest}"
        messages = [
            {"role": "system", "content": SYSTEM_PROMPTS[role]},
            {"role": "user", "content": user_prompt},
        ]

        async def execute(name: str, arguments: dict) -> str:
            return await self._execute_tool(envelope, name, arguments)

        try:
            run = await run_agent(
                backend=self.backend,
                model=model,
                messages=messages,
                tools=tools,
                max_steps=max_tool_steps_for(role, self.settings),
                execute_tool=execute,
                temperature=0.2,
                num_ctx=self.settings.num_ctx,
                num_predict=self.settings.num_predict,
            )
        except Exception as exc:  # noqa: BLE001
            return ResultPayload(
                ok=False,
                error=f"agent error: {exc}",
                fault="model" if is_model_fault(exc) else "",
            )

        log.info(
            "raw role output",
            extra={
                "role": role.value,
                "tool_steps": run.tool_steps,
                "content": (run.content or "")[:400],
            },
        )
        try:
            output = parse_role_output(role, run.content)
        except (ValueError, ValidationError) as exc:
            output = await self._repair(role, model, run, str(exc))
            if output is None:
                return ResultPayload(ok=False, error=f"invalid {role.value} output: {exc}")

        if role is Role.CODER and self.settings.apply_artifacts:
            merged = merge_written_files(output, self._written_files)
            if not output.files and merged:
                output.files = [
                    FileArtifact(path=path, content=content) for path, content in merged.items()
                ]
            errors = python_syntax_errors(merged)
            if errors:
                return ResultPayload(
                    ok=False,
                    error="python syntax error: " + "; ".join(errors),
                    tool_steps=run.tool_steps,
                )
            if getattr(output, "noop", False) and not getattr(output, "files", None):
                # Nothing to write: skip the worktree round-trip (an empty commit
                # would fail); the ship gate checks the evidence paths instead.
                root = Path(self.settings.workspace_root)
                return ResultPayload(
                    ok=True,
                    output=output.model_dump(),
                    prompt_version=PROMPT_VERSION,
                    tool_steps=run.tool_steps,
                    artifact_sizes=verify_artifacts(root, checked_files(output)),
                    artifact_lines=artifact_line_counts(root, checked_files(output)),
                )
            # The planner declared the shape of this task before the work
            # started. A read-only step (changes=False) must not open and merge
            # a worktree: an empty commit is rejected and the merge would only
            # add noise. If the coder contradicts the plan and returns files,
            # that is a planning error worth surfacing, not silently merged.
            declared_changes = (envelope.payload or {}).get("changes")
            if declared_changes is False:
                if not getattr(output, "files", None):
                    root = Path(self.settings.workspace_root)
                    return ResultPayload(
                        ok=True,
                        output=output.model_dump(),
                        prompt_version=PROMPT_VERSION,
                        tool_steps=run.tool_steps,
                        artifact_sizes=verify_artifacts(root, checked_files(output)),
                        artifact_lines=artifact_line_counts(root, checked_files(output)),
                        # Same marker as the harness path: a declared read-only
                        # step has no artifact by design, so the ship gate must
                        # not read the empty delivery as a failed one.
                        no_change="read-only-step",
                    )
                files_ = getattr(output, "files", None) or []
                return ResultPayload(
                    ok=False,
                    error=(
                        "plan declared changes=false (read-only step) but the coder "
                        f"returned {len(files_)} file(s); refusing to merge a "
                        "change the plan did not announce"
                    ),
                    tool_steps=run.tool_steps,
                )
            if self.settings.worktree_sandbox:
                return await self._run_in_worktree(
                    output,
                    run.tool_steps,
                    acceptance=str((envelope.payload or {}).get("acceptance") or ""),
                    task_id=envelope.task_id,
                )
            try:
                apply_artifacts(
                    Path(self.settings.workspace_root),
                    output.files,
                    self.settings.max_artifact_bytes,
                )
            except Exception as exc:  # noqa: BLE001
                return ResultPayload(ok=False, error=f"artifact apply failed: {exc}")

        return ResultPayload(
            ok=True,
            output=output.model_dump(),
            prompt_version=PROMPT_VERSION,
            tool_steps=run.tool_steps,
            artifact_sizes=verify_artifacts(
                Path(self.settings.workspace_root), checked_files(output)
            ),
            artifact_lines=artifact_line_counts(
                Path(self.settings.workspace_root), checked_files(output)
            ),
        )

    def _with_layout_note(self, prompt: str) -> str:
        """tell the model that workspace_root *is* the repo checkout."""
        return with_layout_note(prompt, str(self.settings.workspace_root))

    async def _no_change_verdict(
        self, repo: Path, files: dict[str, str], acceptance: str
    ) -> tuple[str, str]:
        """Decide whether a clean worktree is a satisfied step.

        Returns ``(reason, "")`` when the state on ``repo``'s HEAD already
        satisfies the step, else ``("", detail)`` naming what is missing. Only
        evidence counts: the plan's acceptance criteria, or returned bytes that
        are byte-identical to HEAD. A coder that merely echoes an existing file
        without criteria passing is a failure, not a DONE.
        """
        oversized = [
            rel
            for rel, content in files.items()
            if len(content.encode()) > self.settings.max_artifact_bytes
        ]
        if oversized:
            return (
                "",
                "artifact(s) exceed max_artifact_bytes="
                f"{self.settings.max_artifact_bytes}: {', '.join(sorted(oversized)[:5])}",
            )
        gate = acceptance_gate(acceptance)
        if gate is None:
            return (
                "",
                "the plan declared no machine-checkable acceptance criteria, so a "
                "step without a diff cannot be proven complete",
            )
        try:
            outcome = gate(repo)
            if asyncio.iscoroutine(outcome):
                await outcome
        except MergeGateFailed as exc:
            return "", f"acceptance criteria fail on HEAD: {exc.detail}"
        except Exception as exc:  # noqa: BLE001 - a broken gate is not a pass
            return "", f"acceptance gate could not run on HEAD: {exc}"
        identical = files and all(
            (repo / rel).is_file() and (repo / rel).read_bytes() == content.encode()
            for rel, content in files.items()
        )
        return ("already-present" if identical else "acceptance-satisfied"), ""

    async def _run_in_worktree(
        self, output, tool_steps: int, acceptance: str = "", task_id: str | None = None
    ) -> ResultPayload:
        """Write coder artifacts into a git worktree, commit and publish.

        The interface is unchanged (a CoderOutput comes back), but the files
        land in a real git checkout created from ``settings.worktree_repo_root``
        instead of the (possibly gitignored, non-repo) ``workspace_root``.
        Every step commits onto the task branch and the shared checkout is
        never touched. DONE is only reported once the commit is reachable
        from that branch.
        """
        repo = self.settings.worktree_repo_root
        if repo is None:
            return ResultPayload(
                ok=False,
                error="worktree_sandbox requires worktree_repo_root",
                tool_steps=tool_steps,
            )
        task = WorktreeTask(
            Path(repo), task_id=task_id, root=getattr(self.settings, "worktree_root", None)
        )
        sizes: dict[str, int] = {}
        lines: dict[str, int] = {}
        claimed = claimed_contents(output)
        try:
            wt, _branch = await task.open()
            apply_artifacts(wt, getattr(output, "files", []), self.settings.max_artifact_bytes)
            try:
                commit = await task.commit("memnc task artifacts")
            except NothingToCommit as exc:
                # A clean tree is not automatically a failure. One
                # plausible cause is a retried step whose earlier attempt
                # already committed the same bytes - but "plausible" is not a
                # verdict, so _no_change_verdict demands evidence: acceptance
                # criteria on the task branch, or bytes identical to it.
                reason, detail = await self._no_change_verdict(wt, claimed, acceptance)
                if not reason:
                    return ResultPayload(
                        ok=False,
                        error=f"{exc.code}: {detail}",
                        tool_steps=tool_steps,
                    )
                return ResultPayload(
                    ok=True,
                    output=output.model_dump(),
                    prompt_version=PROMPT_VERSION,
                    tool_steps=tool_steps,
                    no_change=reason,
                    artifact_sizes=verify_artifacts(wt, checked_files(output)),
                    artifact_lines=artifact_line_counts(wt, checked_files(output)),
                )
            sizes = verify_artifacts(wt, checked_files(output))
            lines = artifact_line_counts(wt, checked_files(output))
            # The plan's acceptance criteria are the first, cheapest gate; the
            # deployment-wide test gate (MEMNC_MERGE_GATE) still runs after.
            gate = acceptance_gate(acceptance) or merge_gate_from_env()
            if gate is not None:
                outcome = gate(wt)
                if asyncio.iscoroutine(outcome):
                    await outcome
            await task.publish()
        except Exception as exc:  # noqa: BLE001 - surface any git/worktree failure
            return ResultPayload(
                ok=False,
                error=f"worktree sandbox failed ({task.branch or 'no branch'}): {exc}",
                tool_steps=tool_steps,
            )
        finally:
            # The branch carries the work and is what the PR is opened from;
            # only the (regenerable) worktree directory is dropped.
            await task.close(discard=False)
        # DONE gate: the task commit must actually be on the task branch.
        if not await task.committed_on_task(commit):
            return ResultPayload(
                ok=False,
                error=f"task commit {commit} not reachable from {task.branch}",
                tool_steps=tool_steps,
            )
        return ResultPayload(
            ok=True,
            output=output.model_dump(),
            prompt_version=PROMPT_VERSION,
            tool_steps=tool_steps,
            artifact_sizes=sizes,
            artifact_lines=lines,
        )

    async def _run_harness(
        self,
        envelope: Envelope,
        role: Role,
        model: str,
        harness_name: str = "",
        acceptance: str = "",
        declared_changes: bool | None = None,
    ) -> ResultPayload:
        """Run the coder role through an external harness (workspace state).

        The harness edits the workspace directly; we harvest the changed
        files back into CoderOutput so the orchestrator/critic contract is
        unchanged (14.14).
        """
        harness_name = harness_name or self.settings.harness_coder
        if role is not Role.CODER:
            return ResultPayload(
                ok=False,
                error=f"harness {harness_name!r} runs the coder role only",
            )
        prompt = build_user_prompt(role, envelope.payload or {}, self._message_tuple(envelope))
        if harness_name != "discuss":
            # External harnesses (pi, opencode) do not load SYSTEM_PROMPTS;
            # append the coder's docs/roadmap acceptance explicitly.
            prompt = f"{prompt.rstrip()}\n\n{CODER_DOCS_ACCEPTANCE}"
        if harness_name == "discuss":
            # DiscussHarness (14.14 item 4): debate the plan among models,
            # then execute the winner through the same in-proc tool loop.
            tools = self._role_tools(role)
            tools.append(MESH_SUBMIT_TOOL)

            async def _execute(name: str, arguments: dict) -> str:
                return await self._execute_tool(envelope, name, arguments)

            harness = get_harness(
                harness_name,
                model=model,
                backend=self.backend,
                discuss_models=self.settings.discuss_models,
                judge_model=self.settings.judge_model,
                tools=tools,
                execute_tool=_execute,
            )
        else:
            harness = get_harness(harness_name, model=model)
        workspace = Path(self.settings.workspace_root)
        # harness runs edit files directly, so give them a real checkout
        # too — same rule as the in-proc tool loop, one worktree per run.
        task: WorktreeTask | None = None
        if self.settings.worktree_sandbox and self.settings.worktree_repo_root:
            task = WorktreeTask(
                Path(self.settings.worktree_repo_root),
                task_id=envelope.task_id,
                root=getattr(self.settings, "worktree_root", None),
            )
            try:
                workspace, _branch = await task.open()
            except Exception as exc:  # noqa: BLE001
                return ResultPayload(ok=False, error=f"worktree sandbox failed: {exc}")
            # A predecessor step may have run on another node; its branch is
            # not always fetchable here, so bring the bytes over before the
            # harness reads the tree.
            if getattr(self.settings, "artifact_transfer", False):
                await self._import_artifacts(envelope.task_id, Path(workspace))
        # The layout note must name the directory the harness actually runs in.
        # With a worktree sandbox that is the checkout, not workspace_root;
        # pointing the model at workspace_root made it write outside the diff.
        # The planner also writes absolute paths ("<workspace_root>/x.py") into
        # steps, and the model follows them; rebind those to the checkout or the
        # worktree diff stays empty and the ship gate fails every harness run.
        root = str(self.settings.workspace_root)
        if str(workspace) != root:
            prompt = prompt.replace(root, str(workspace))
        prompt = with_layout_note(prompt, str(workspace))
        # Diagnosis of the "harness ran, wrote nothing" class of failures: the
        # prompt and the harness verdict are otherwise invisible in the worker
        # log, so a green harness plus an empty diff cannot be told apart from a
        # model that never called a tool.
        log.info(
            "harness prompt",
            extra={
                "harness": harness_name,
                "workspace": str(workspace),
                "prompt_chars": len(prompt),
                "prompt_sha": hashlib.sha256(prompt.encode()).hexdigest()[:12],
                "prompt_head": prompt[:400],
            },
        )
        try:
            result = await harness.run(prompt, workspace, timeout_s=self.settings.coder_timeout_s)
        except Exception as exc:  # noqa: BLE001
            if task is not None:
                await task.close(discard=True)
            return ResultPayload(
                ok=False,
                error=f"harness error: {exc}",
                fault="model" if is_model_fault(exc) else "",
            )
        log.info(
            "harness result",
            extra={
                "harness": harness_name,
                "ok": result.ok,
                "exit_code": getattr(result, "exit_code", None),
                "tool_steps": result.tool_events,
                "error": (result.error or "")[:300],
                "summary": (result.summary or "")[:300],
                "files": sorted(getattr(result, "files", None) or {})[:20] or None,
            },
        )

        if not result.ok:
            if task is not None:
                await task.close(discard=True)
            error_text = result.error or f"harness {harness_name} failed"
            return ResultPayload(
                ok=False,
                error=error_text,
                # A harness that cannot reach its backend reports the
                # transport error as text, not as an exception.
                fault="model" if is_transport_error(error_text) else "",
                tool_steps=result.tool_events,
            )
        changed = (
            result.files
            if result.files is not None
            else await changed_file_contents(workspace, max_bytes=self.settings.max_artifact_bytes)
        )
        try:
            _status = ", ".join(sorted(p.name for p in Path(workspace).iterdir())[:25])
        except OSError as exc:
            _status = f"listdir error: {exc}"
        log.info(
            "harness harvest",
            extra={
                "workspace": str(workspace),
                "repo": str(getattr(task, "repo", None)),
                "diff_chars": len(getattr(result, "diff", "") or ""),
                "changed": sorted(changed)[:20],
                "workspace_entries": _status[:600],
            },
        )
        errors = python_syntax_errors(changed)
        if errors:
            if task is not None:
                await task.close(discard=True)
            return ResultPayload(
                ok=False,
                error="python syntax error: " + "; ".join(errors),
                tool_steps=result.tool_events,
            )
        if declared_changes is False:
            # The planner declared this step read-only ("changes": false =
            # analysis, review, running a check; roles.py). There is no
            # artifact to commit by design, so an empty diff is the expected
            # outcome and the summary *is* the deliverable. Before this branch
            # every orientation step run through a harness died with "harness
            # produced no file changes" and took its parent fanout with it.
            if changed:
                if task is not None:
                    await task.close(discard=True)
                return ResultPayload(
                    ok=False,
                    error=(
                        "plan declared changes=false (read-only step) but the "
                        f"harness edited {len(changed)} file(s): "
                        + ", ".join(sorted(changed)[:5])
                    ),
                    tool_steps=result.tool_events,
                )
            if task is not None:
                await task.close(discard=True)
            return ResultPayload(
                ok=True,
                output={"summary": result.summary or "", "files": [], "read_only": True},
                prompt_version=PROMPT_VERSION,
                tool_steps=result.tool_events,
                no_change="read-only-step",
            )
        if not changed:
            # A harness can exit 0 having only *announced* the edit ("Now I'll
            # write the module."). Without this check the empty diff surfaces
            # later as "worktree sandbox failed: worktree has no changes to
            # commit", which names the sandbox instead of the model.
            # An empty diff is also what a retried step produces when its work
            # is already on HEAD, so ask the acceptance criteria before
            # blaming the harness.
            reason, detail = await self._no_change_verdict(workspace, {}, acceptance)
            if task is not None:
                await task.close(discard=True)
            if reason:
                return ResultPayload(
                    ok=True,
                    tool_steps=result.tool_events,
                    no_change=reason,
                )
            return ResultPayload(
                ok=False,
                error=(
                    "harness produced no file changes"
                    f" (harness={harness_name}, tool_steps={result.tool_events},"
                    f" summary={(result.summary or '')[:200]!r}"
                    # A stopReason=length run is the common shape of this
                    # failure: the model spends the output budget on reading
                    # and thinking, the stream ends, and nothing was written.
                    # Naming it separates "budget too small" from "model
                    # refused to write", which need opposite fixes.
                    + (", stopReason=length" if getattr(result, "truncated", False) else "")
                    + ")"
                    + (f"; {detail}" if detail else "")
                ),
                tool_steps=result.tool_events,
            )
        root = Path(self.settings.workspace_root)
        base = ""
        payload: dict[str, bytes] = {}
        deletions: list[str] = []
        manifest: dict[str, str] | None = None
        if task is not None:
            root = task.repo
            base = str(getattr(task, "base", "") or "")
            try:
                try:
                    # Only the files the harness reported: `git add -A` would
                    # also commit foreign or stale content sitting in the tree.
                    commit = await task.commit(
                        "memnc harness artifacts", paths=sorted(changed)
                    )
                except NothingToCommit as exc:
                    # Same rule as the in-proc path: identical bytes in
                    # the worktree mean the harness re-derived work that is
                    # already on HEAD, which is a satisfied step, not a fault.
                    files = {
                        rel: (Path(workspace) / rel).read_text(errors="replace")
                        for rel in changed
                        if (Path(workspace) / rel).is_file()
                    }
                    reason, detail = await self._no_change_verdict(root, files, acceptance)
                    if not reason:
                        return ResultPayload(
                            ok=False,
                            error=f"worktree sandbox failed: {exc}: {detail}",
                            tool_steps=result.tool_events,
                        )
                    return ResultPayload(
                        ok=True,
                        tool_steps=result.tool_events,
                        no_change=reason,
                    )
                # No merge: the task branch is pushed and a PR is opened. The
                # shared checkout stays untouched (it used to be the merge
                # target, so any harness run landed on main untested).
                gate = acceptance_gate(acceptance) or merge_gate_from_env()
                if gate is not None:
                    outcome = gate(Path(workspace))
                    if asyncio.iscoroutine(outcome):
                        await outcome
                await task.publish()
                # Read the bytes while the worktree still exists; the branch
                # carries the commit, not the directory.
                payload = {
                    rel: (Path(workspace) / rel).read_bytes()
                    for rel in changed
                    if (Path(workspace) / rel).is_file()
                }
                deletions = await deleted_since(root, base, str(commit or ""))
                # The manifest is read from the worktree, so it has to happen
                # before close(): the directory is gone afterwards.
                manifest = await base_manifest(root, base)
            except Exception as exc:  # noqa: BLE001
                return ResultPayload(
                    ok=False,
                    error=f"worktree sandbox failed: {exc}",
                    tool_steps=result.tool_events,
                )
            finally:
                await task.close(discard=False)
            if not await task.committed_on_task(commit):
                return ResultPayload(
                    ok=False,
                    error=f"task commit {commit} not reachable from {task.branch}",
                    tool_steps=result.tool_events,
                )
            # Cross-node handoff: the merged files exist only in this node's
            # checkout. Publish them through the mesh object store so a critic
            # or repair step on another host inspects the same bytes.
            if getattr(self.settings, "artifact_transfer", False):
                await self._publish_artifacts(
                    envelope.task_id,
                    attempt=int(getattr(envelope, "attempt", 0) or 0),
                    files=payload,
                    deletions=deletions,
                    base=base,
                    repo=root,
                    manifest=manifest,
                )
        output = CoderOutput(
            summary=result.summary,
            files=[FileArtifact(path=path, content=content) for path, content in changed.items()],
        )
        return ResultPayload(
            ok=True,
            output=output.model_dump(),
            prompt_version=PROMPT_VERSION,
            tool_steps=result.tool_events,
            artifact_sizes=verify_artifacts(root, output.files),
            artifact_lines=artifact_line_counts(root, output.files),
        )

    async def _repair(self, role: Role, model: str, run, error: str):
        correction = (
            "Your previous response was not valid JSON for the required schema "
            f"({error}). Return ONLY the JSON object, with no prose or fences."
        )
        messages = list(run.messages) + [
            {"role": "assistant", "content": run.content},
            {"role": "user", "content": correction},
        ]
        try:
            repaired = await self.backend.chat(messages, tools=None, model=model)
            return parse_role_output(role, repaired.content)
        except Exception:  # noqa: BLE001
            log.warning("output repair failed", exc_info=True)
            return None

    def _note_written(self, name: str, arguments: dict, output: str) -> None:
        if name != "write_file":
            return
        try:
            result = json.loads(output)
        except ValueError:
            return
        if result.get("ok") and "path" in arguments and "content" in arguments:
            self._written_files[str(arguments["path"])] = str(arguments["content"])

    def _sim_digest_for(self, model: str) -> str:
        """SIM digest block for the planner prompt, filtered to ``model``.

        Fails open: any load/parse problem returns "" so the planner prompt is
        never broken. The simulator store is read-only here; it is written by
        the memnc-sim-sync timer, so the loop is closed without worker writes.
        """
        try:
            path = default_path(self.settings.experience_store_path)
            store = SimStore.load(path)
            return store.digest(limit=12, model=model)
        except Exception as exc:  # noqa: BLE001
            log.warning("SIM digest unavailable: %s", exc, exc_info=True)
            return ""

    def _safety_guard(self) -> SafetyGuard:
        """Pre-act guard (pre-act guard), created lazily so partial workers work."""
        guard = getattr(self, "_safety", None)
        if guard is None:
            guard = SafetyGuard(getattr(self.settings, "safety_guard", None))
            self._safety = guard
        return guard

    def _role_tools(self, role: Role) -> list[dict]:
        """MCP tool schemas this role may see (per-role scope, roles.ROLE_TOOLS)."""
        if self.tools is None or not getattr(self.tools, "available", False):
            return []
        return [s for s in self.tools.schemas if tool_allowed(role, s["function"]["name"])]

    async def _execute_tool(self, envelope: Envelope, name: str, arguments: dict) -> str:
        if not tool_allowed(envelope.role, name):
            log.warning(
                "tool refused for role",
                extra={"task_id": envelope.task_id, "tool": name, "role": str(envelope.role)},
            )
            return json.dumps(
                {
                    "ok": False,
                    "error": f"tool {name!r} is not allowed for role {envelope.role or 'unknown'}",
                }
            )
        # pre-act guard: pre-act guard (config allowlists + destructive cards) runs
        # before every tool call, not only shell ones.
        decision = self._safety_guard().check(envelope.role, name, arguments or {})
        if decision.action == REQUIRE_APPROVAL:
            card = decision.card
            log.info(
                "destructive command blocked pending approval",
                extra={"task_id": envelope.task_id, "card_id": card.card_id},
            )
            return json.dumps(
                {
                    "ok": False,
                    "error": "destructive command requires human approval",
                    "card_id": card.card_id,
                }
            )
        if decision.action == "deny":
            return json.dumps({"ok": False, "error": decision.error})
        # mesh_submit is a built-in (no MCP needed) — intercept first.
        if name == "mesh_submit":
            return await self._mesh_submit(envelope, arguments)

        if self.tools is None or not getattr(self.tools, "available", False):
            raise RuntimeError("no MCP tools available")

        key = tool_key(envelope.id, name, arguments)
        snapshot = await self.bus.get_snapshot(envelope.task_id)
        if snapshot is not None and key in snapshot.tool_results:
            log.info(
                "tool replay skipped",
                extra={"task_id": envelope.task_id, "tool": name},
            )
            replayed = snapshot.tool_results[key]
            self._note_written(name, arguments, replayed)
            return replayed

        output = await self.tools.call(name, arguments)
        output = output[:MAX_TOOL_RESULT_CHARS]
        self._note_written(name, arguments, output)

        snapshot = await self.bus.get_snapshot(envelope.task_id) or snapshot
        if snapshot is not None:
            snapshot.completed_tool_calls.append(key)
            snapshot.tool_results[key] = output
            while len(snapshot.completed_tool_calls) > MAX_CHECKPOINTS:
                snapshot.completed_tool_calls.pop(0)
            while len(snapshot.tool_results) > MAX_CHECKPOINTS:
                snapshot.tool_results.pop(next(iter(snapshot.tool_results)))
            await self.bus.put_snapshot(snapshot)
        return output

    # -- agents as submitters ------------------------------------------
    async def _mesh_submit(self, envelope: Envelope, arguments: dict) -> str:
        """Throw an independent task back into the mesh (one nesting level)."""
        assert self.bus.nc is not None
        snapshot = await self.bus.get_snapshot(envelope.task_id)
        depth = (snapshot.depth + 1) if snapshot is not None else 1
        if depth >= self.settings.max_submit_depth:
            return json.dumps(
                {
                    "ok": False,
                    "error": f"max_submit_depth ({self.settings.max_submit_depth}) "
                    "reached: no further re-submission from inside this task",
                }
            )
        submission = TaskSubmission(
            task=str(arguments.get("task") or "").strip(),
            context=str(arguments.get("context") or "")[:2_000],
            fanout=bool(arguments.get("fanout")),
            depth=depth,
            claimable=self.settings.mesh_claim,
        )
        if not submission.task:
            return json.dumps({"ok": False, "error": "task is required"})
        response = await self.bus.nc.request(
            # submit to the owning orchestrator (this worker's node).
            SUBJECT_SUBMIT_NODE.format(node=self.settings.node_name),
            submission.model_dump_json().encode(),
            timeout=10,
        )
        data = json.loads(response.data) or {}
        if data.get("error") or not data.get("task_id"):
            return json.dumps({"ok": False, "error": data.get("error") or "no task_id in reply"})
        return json.dumps({"ok": True, "task_id": data["task_id"], "depth": depth})

    # -- ledger-based self-claiming -------------------------------------
    async def _propose_retirement(self, model: str, rep) -> None:
        """raise a human-gated retirement proposal for a rejected model."""
        # One open proposal is a question for the human, not a queue entry:
        # re-proposing the same model on every further rejection produced
        # duplicate requests that could never be decided individually.
        try:
            existing = await self.bus.list_model_requests()
        except Exception:  # noqa: BLE001 - dedupe is best effort
            existing = []
        if any(
            r.model == model and r.action == "retire" and r.status == "pending"
            for r in existing
        ):
            log.info("retirement proposal already pending", extra={"model": model})
            return
        request = ModelRequest(
            request_id=new_id(),
            model=model,
            reason=(
                f"retirement proposal: {rep.consecutive_rejections} consecutive "
                f"critic rejections ({rep.rejections} total, {rep.approvals} "
                "approvals)"
            ),
            action="retire",
            decided_by=self.settings.node_name,
        )
        await self.bus.put_model_request(request)
        log.info(
            "retirement proposed",
            extra={"model": model, "request": request.request_id},
        )

    @staticmethod
    def _claim_permitted(snapshot: TaskSnapshot, node_name: str, withdrawn: bool) -> bool:
        """Weak->strong routing on the claim path.

        A snapshot with prefer_node set may only be claimed by the preferred
        host (prefix match: worker node_names are role-suffixed while
        prefer_node names the host). An explicit preference overrides the
        synergy-gate withdraw — the driver deliberately picked that node.
        """
        prefer = snapshot.prefer_node
        matches = bool(prefer) and node_name.startswith(prefer)
        if prefer and not matches:
            return False
        return matches or not withdrawn

    def _instance_id(self) -> str:
        """D1: instance identity (host, role, model, harness).

        One host runs several instances in parallel, each with its own
        (role, model, harness); the instance is the unit that claims tasks.

        Joined with ``~`` because model names contain ``:`` (e.g.
        ``hf.co/...:latest``, ``qwen36-a3b-32k:latest``) while the legacy
        ``node:role`` claim id also uses ``:`` — a ``:``-join would not
        round-trip as one field. ``~`` never appears in node/role/model/
        harness names.
        """
        return (
            f"{self.settings.node_name}~{self.role.value}~"
            f"{self.settings.model_for(self.role)}~{self.settings.harness_coder}"
        )

    async def _release_dead_claims(self) -> None:
        """Hand back claims this instance held in a previous process.

        ``claimed_by`` names the instance, not the process, so after a crash
        the ledger still shows the dead process as owner. The stale reaper only
        fires after ``claim_ttl`` (critic timeout + grace, doubled — ~80 min
        with the current .env), and until then nobody else may take the task.
        A claim older than this process therefore cannot be in flight here and
        is released (compare-and-set, counted as a reap by the ledger).

        Best effort: a broken sweep must never keep a worker from starting.
        """
        try:
            me = self._instance_id()
        except Exception:  # noqa: BLE001 - settings may be partial in tests
            return
        try:
            snapshots = await self.bus.list_tasks()
        except Exception:  # noqa: BLE001 - startup probe, not a gate
            log.warning("dead-claim sweep skipped: ledger unreadable", exc_info=True)
            return
        released = 0
        for snapshot in snapshots:
            if snapshot.claimed_by != me:
                continue
            if snapshot.state in TERMINAL_STATES or snapshot.needs_human:
                continue
            if snapshot.claimed_at_epoch >= self._boot_epoch:
                continue  # claimed by this process, i.e. genuinely in flight
            role = STATE_ROLE.get(snapshot.state)
            try:
                reaped = await self.bus.release_claim(
                    snapshot.task_id,
                    "worker restarted: claim left by a previous process",
                    role=role,
                )
            except Exception:  # noqa: BLE001 - one bad task must not stop the rest
                log.warning(
                    "dead-claim release failed",
                    extra={"task_id": snapshot.task_id},
                    exc_info=True,
                )
                continue
            if reaped is None:
                continue  # ownership moved in the meantime
            released += 1
            try:
                await self.bus.emit_event(
                    reaped, "claim.reaped", "worker restarted: dead claim"
                )
            except Exception:  # noqa: BLE001 - notification only
                log.debug("claim.released emit failed", exc_info=True)
        if released:
            log.warning(
                "released claims of the previous process",
                extra={"count": released, "instance": me},
            )

    async def _claim_loop(self) -> None:
        """Poll the ledger and CAS-claim tasks matching our next role.

        Claim = CAS update of task snapshot (bus.try_claim); on conflict
        (someone was faster) we simply move on.
        A busy worker must not swallow its own sub-tasks — leaving them
        to the other node is the point of the mesh.
        When the task carries a next_role, only that role may claim it
        and the claiming worker runs the whole pipeline itself (self_pipeline).
        Claims carry the instance id (host~role~model~harness), not the plain
        node:role, so two instances of the same role on one host stay
        distinguishable in ``claimed_by`` and in the trust ledger.
        """
        worker_id = self._instance_id()
        while not self._stop.is_set():
            await asyncio.sleep(self.settings.claim_poll_s)
            try:
                # a paused node pulls no work (flag survives heartbeat
                # refreshes; cleared by resume_node or a process restart).
                if await self._paused():
                    continue
                # 14.14: liveness is not readiness. No claims while this
                # node's own backend cannot serve the model — otherwise a
                # dead :8095 wins work it can only fail.
                if not await self._backend_ready():
                    continue
                # Slice A: after a hard model fault this worker stands down
                # for model_fault_cooldown_s so it does not immediately
                # re-claim the very task that just died on it (the remaining
                # instances win the re-claim instead).
                if time.time() < self._model_fault_until:
                    continue
                # 14.13 step 5: experience-driven claim gate. One shot per
                # poll: aggregate the deposited observations and withdraw
                # from claiming when OUR track record on this role is below
                # threshold (min-samples guard; CLAIM_SYNERGY_GATE switch).
                # No central scheduler — the node reads its own history and
                # politely steps back, leaving work to peers with better
                # track records on this role.
                withdrawn = False
                if self.settings.claim_synergy_gate:
                    _observations = await self.bus.list_observations()
                    _stats = compute_server_success(
                        _observations,
                        window=self.settings.claim_synergy_window,
                    )
                    _server = f"{self.settings.node_name}:{self.settings.model_for(self.role)}"
                    withdrawn = should_withdraw(
                        _stats,
                        _server,
                        min_samples=self.settings.claim_synergy_min_samples,
                        min_ratio=self.settings.claim_synergy_min_ratio,
                        last_seen_at=last_server_seen_at(_observations, _server),
                        cooldown_s=self.settings.claim_synergy_cooldown_s,
                    )
                    if withdrawn:
                        log.info(
                            "synergy gate: withdrawing from claims (track record below threshold)",
                            extra={"server": _server},
                        )
                for snapshot in await self.bus.list_tasks():
                    if snapshot.state in TERMINAL_STATES:
                        continue
                    if not snapshot.claimable or snapshot.claimed_by:
                        continue
                    if self._at_capacity():
                        continue
                    # role gate — only the scheduled next role claims.
                    if snapshot.next_role and snapshot.next_role != self.role.value:
                        continue
                    # Weak->strong routing on the claim path: prefer_node
                    # binds a snapshot to its preferred host, and an explicit
                    # preference overrides the synergy-gate withdraw (the
                    # driver deliberately picked that node).
                    if not self._claim_permitted(snapshot, self.settings.node_name, withdrawn):
                        continue
                    # a retired model is not claimable through — the node
                    # that retired it unloads it, so planning around it would
                    # hand the task to a node that cannot run it.
                    needs = snapshot.needs
                    if needs and needs.model:
                        rep = await self.bus.get_reputation(needs.model)
                        if rep.retired:
                            continue
                    # P0.1: the probe at the top of the poll can be a TTL old,
                    # and the claim is the only place where a dead lane costs
                    # real work (post-claim dispatch dies against 8084). Ask
                    # once more, uncached, right before taking the task.
                    if not await self._backend_ready(force=True):
                        break
                    claimed = await self.bus.try_claim(
                        snapshot.task_id,
                        worker_id,
                        role=self.role.value,
                        node=self.settings.node_name,
                    )
                    if claimed is None:
                        continue
                    log.info(
                        "task claimed",
                        extra={
                            "task_id": claimed.task_id,
                            "worker": worker_id,
                        },
                    )
                    if (
                        self.settings.self_pipeline
                        and self.settings.mesh_claim
                        and claimed.next_role
                    ):
                        # One task per slot: claim again while capacity is left.
                        self._start(claimed.task_id, self._self_pipeline(claimed))
            except Exception:  # noqa: BLE001
                log.exception("claim loop failed")

    # -- worker-driven pipeline ---------------------------------------
    async def _self_pipeline(self, snapshot: TaskSnapshot) -> None:
        """Run our own role on a claimed task, then advance the pipeline.

        Reuses the pure FSM (fsm.transition) for state changes, but replaces
        the orchestrator's command dispatch with a ledger handoff: the next
        role is made claimable and any matching worker may claim it.
        """
        try:
            # RECEIVED -> PLANNING without a dispatch action: we ARE the
            # dispatcher now (worker-driven pipeline).
            if snapshot.state is TaskState.RECEIVED:
                start = transition(snapshot.state, Event("start"))
                snapshot.state = start.state
                snapshot.record("start")
                await self.bus.put_snapshot(snapshot)
                await self.bus.emit_event(snapshot, "state.planning", "claimed")
            # 14.15.10 worker-side strategy honor (arm-B edge): the raw task
            # prompt IS the plan — the planner step is skipped and the
            # pipeline runs coder + in-process self-critique instead of a
            # separate critic claim.
            if (
                snapshot.state is TaskState.PLANNING
                and snapshot.routing_edge == SELF_REFLECT_EDGE
                and snapshot.plan is None
            ):
                snapshot.record("route.self_reflect", "planner skipped")
                await self._apply_local(snapshot, Event("result", ok=True))
            role = Role(snapshot.next_role or self.role.value)
            envelope = Envelope(
                task_id=snapshot.task_id,
                trace_id=snapshot.trace_id,
                kind="command",
                role=role,
                node=self.settings.node_name,
                state=snapshot.state,
                attempt=snapshot.attempt,
                payload={
                    "task": snapshot.task,
                    "context": snapshot.context,
                    "plan": snapshot.plan.model_dump() if snapshot.plan else None,
                    "code": snapshot.code.model_dump() if snapshot.code else None,
                    "critique": snapshot.critique.model_dump() if snapshot.critique else None,
                    "revisions": snapshot.revisions,
                    "workspace_root": str(self.settings.workspace_root),
                    # 15.4.3: compact per-attempt checkpoint notes.
                    "attempt_journal": snapshot.attempt_journal,
                    "role": role.value,
                    "harness": snapshot.harness,
                    "model_override": snapshot.model_override,
                },
            )
            try:
                timeout_s = float(self.settings.timeout_for(role))
                result = await asyncio.wait_for(
                    self._run_with_beats(envelope, snapshot), timeout=timeout_s + 5
                )
            except TimeoutError:
                result = ResultPayload(ok=False, error="worker timed out", fault="model")
            except Exception as exc:  # noqa: BLE001
                log.exception("self pipeline run failed")
                result = ResultPayload(
                    ok=False,
                    error=f"{type(exc).__name__}: {exc}",
                    fault="model" if is_model_fault(exc) else "",
                )

            # A step that completed proves the lane works again: a later fault
            # is a new event, not a continuation, and starts at the base
            # cooldown again.
            if result.ok:
                self._fault_streak = 0

            # Slice A (fallback-by-rotation): a HARD model fault (backend
            # unreachable, HTTP 404/5xx, timeout) must not fail the task
            # terminal. Release the claim — the task goes back into the pool
            # and the remaining instances re-claim it; this worker stands
            # down for the cooldown so it cannot immediately re-win the very
            # task that just died on it. Content/budget failures keep the
            # normal FSM path (fault == "").
            if self.settings.model_fault_recycle and result.fault == "model":
                await self._model_fault_recycle(snapshot, role, result)
                return

            result_envelope = Envelope(
                task_id=envelope.task_id,
                trace_id=envelope.trace_id,
                correlation_id=envelope.id,
                kind="result",
                role=role,
                node=self.settings.node_name,
                state=snapshot.state,
                attempt=snapshot.attempt,
                payload=result.model_dump(),
            )
            # publish for meshctl tail / a running orchestrator (which will
            # skip it: we already recorded the id in seen_result_ids)
            await self.bus.publish_envelope(SUBJECT_RESULT.format(role=role.value), result_envelope)
            snapshot = await self.bus.get_snapshot(snapshot.task_id) or snapshot
            await self._advance(snapshot, result_envelope, result)
        finally:
            # Busy bookkeeping lives in _start()/_active now; nothing to reset.
            pass

    async def _run_with_beats(
        self, envelope: Envelope, snapshot: TaskSnapshot
    ) -> ResultPayload:
        """Run one step while telling the orchestrator it is still alive.

        The node heartbeat only proves the *process* lives; a step that hangs
        on a dead backend looks identical to one that is thinking. The beat
        carries the task id and role so the orchestrator can mark exactly this
        claim as stalled instead of guessing from claim age.
        """
        beat = asyncio.create_task(self._beat_while_running(envelope, snapshot))
        try:
            return await self._run(envelope, snapshot)
        finally:
            beat.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await beat

    async def _beat_while_running(
        self, envelope: Envelope, snapshot: TaskSnapshot
    ) -> None:
        started = time.time()
        while True:
            await asyncio.sleep(STEP_HEARTBEAT_S)
            try:
                await self.bus.publish_envelope(
                    SUBJECT_STEP.format(task_id=snapshot.task_id),
                    Envelope(
                        task_id=snapshot.task_id,
                        trace_id=snapshot.trace_id,
                        kind=Kind.EVENT,
                        role=envelope.role,
                        node=self.settings.node_name,
                        state=snapshot.state,
                        attempt=snapshot.attempt,
                        payload={
                            # the orchestrator keys beats by the claim identity
                            # (host~role~model~harness), not by node:role.
                            "claimed_by": self._instance_id(),
                            "role": (envelope.role.value if envelope.role else ""),
                            "elapsed_s": int(time.time() - started),
                        },
                    ),
                )
            except Exception:  # noqa: BLE001 - a beat is never worth a crash
                log.debug("step beat failed", exc_info=True)

    def _fault_cooldown_s(self) -> float:
        """Stand-down for the next claim: base, doubling per repeat, capped.

        ``model_fault_cooldown_s`` (120 s) is the right pause for a hiccup
        that a rotation can paper over. It is too short for a backend that is
        gone: the node would keep re-winning and re-losing tasks. Cap at 15 min
        so a recovered backend is picked up again within one task cycle.
        """
        base = float(self.settings.model_fault_cooldown_s)
        if base <= 0:
            return 0.0
        return min(base * (2 ** min(self._fault_streak, 4)), 900.0)

    async def _model_fault_recycle(
        self, snapshot: TaskSnapshot, role: Role, result: ResultPayload
    ) -> None:
        """Recycle the claim after a hard model fault.

        The task goes back into the pool (same role, claimable) and this
        worker stands down for ``model_fault_cooldown_s`` so the remaining
        instances get the re-claim first. ``reaps`` counts the recycle;
        ``attempt`` is untouched (an infra death is not a model failure and
        must not consume the weak->strong budget, see bus.release_claim).
        """
        self._model_fault_until = time.time() + self._fault_cooldown_s()
        self._fault_streak += 1
        reason = f"model fault: {result.error or 'unknown'}"
        released = await self.bus.release_claim(snapshot.task_id, reason, role=role)
        log.warning(
            "model fault recycles claim",
            extra={
                "task_id": snapshot.task_id,
                "role": role.value,
                "error": reason[:300],
                "reaps": released.reaps if released else None,
            },
        )
        await self.bus.emit_event(
            snapshot, "claim.recycled", f"model fault: task back in the pool ({reason[:200]})"
        )

    async def _advance(
        self, snapshot: TaskSnapshot, envelope: Envelope, result: ResultPayload
    ) -> None:
        """Worker-side mirror of the orchestrator result handling ."""
        if snapshot.state in {TaskState.DONE, TaskState.FAILED, TaskState.CANCELLED}:
            return
        if envelope.id not in snapshot.seen_result_ids:
            snapshot.seen_result_ids.append(envelope.id)
            snapshot.seen_result_ids = snapshot.seen_result_ids[-50:]
        # (model-routing-visible): record which node:model ran this step.
        if envelope.role is not None and result.model:
            node = envelope.node or self.settings.node_name
            snapshot.route[envelope.role.value] = f"{node}:{result.model}"

        event = Event("result", ok=result.ok, reason=result.error or "")
        if result.ok and envelope.role is not None:
            try:
                output_model = _OUTPUT_SCHEMA[envelope.role]
                output = output_model.model_validate(result.output)
                self._store_output(snapshot, envelope.role, output)
                if envelope.role is Role.PLANNER:
                    # tuple schema: persist the shared Background
                    save = getattr(self.bus, "save_background", None)
                    if save is not None:
                        try:
                            await save(snapshot.task_id, self._background(snapshot))
                        except Exception as exc:  # noqa: BLE001 - best effort
                            log.warning("background persist failed: %s", exc)
                question = snapshot.question_output(envelope.role)
                if question:
                    event = Event("ask", reason=question, role=envelope.role)
                elif (
                    envelope.role is Role.PLANNER
                    and snapshot.plan is not None
                    and snapshot.plan.noop
                ):
                    event = Event(
                        "noop",
                        ok=True,
                        reason=snapshot.plan.notes or "planner reported nothing to do",
                    )
                # Stream the coder/critic debate as events + history.
                await emit_debate(self.bus, snapshot, envelope.role)
            except Exception as exc:  # noqa: BLE001
                log.warning("bad output in self pipeline: %s", exc)
                event = Event("result", ok=False, reason=f"invalid output: {exc}")
            if (
                envelope.role is Role.CRITIC
                and snapshot.critique is not None
                and not snapshot.critique.question
            ):
                # Record the verdict against the coder model AND the critic
                # model. When the critic rejects k times in a row
                # (k = retire_threshold), both take a reputation hit; a
                # consistently wrong critic is separated out of the role.
                coder_model = self.settings.model_coder
                critic_model = self.settings.model_critic
                # None means "no question was raised on this critic turn";
                # a string here decides that the task parks asking it.
                parked_reason: str | None = None
                try:
                    rejected = not snapshot.critique.approved
                    coder_rep, _critic_rep = await self.bus.record_critic_feedback(
                        coder_model,
                        critic_model,
                        approved=snapshot.critique.approved,
                    )
                    # Coder: propose retirement once its rejection streak
                    # reaches the threshold.
                    if rejected and should_propose_retirement(
                        coder_rep, self.settings.retire_threshold
                    ):
                        await self._propose_retirement(coder_model, coder_rep)
                    # Critic blame only comes from an actually overturned
                    # verdict (critic_overturned=True on the call above), not
                    # from the ordinary reject this branch just recorded.
                    # Critic separation is therefore not raised here: an
                    # ordinary criticism says the coder failed, not that the
                    # critic is unreliable.
                    # A critic-coder deadlock streak
                    # (consecutive rejections up to deadlock_streak_threshold)
                    # escalates through the review ladder instead of a silent
                    # retry. Additive: the retirement semantics above are
                    # unchanged, and cloud is only the last ladder rung.
                    if (
                        rejected
                        and self.settings.deadlock_streak_threshold > 0
                        and coder_rep.consecutive_rejections
                        >= self.settings.deadlock_streak_threshold
                    ):
                        stepped = await escalation.escalate_stuck(
                            self.bus,
                            snapshot,
                            f"critic-coder deadlock: "
                            f"{coder_rep.consecutive_rejections} consecutive rejections",
                            settings=self.settings,
                            kind=escalation.DEADLOCK_ESCALATION,
                        )
                        # Parked means the ladder already put an ask on the
                        # bus. Record a reason so the step ends in WAIT_INPUT
                        # instead of starting another revision underneath it.
                        if stepped.parked:
                            parked_reason = (
                                f"stuck escalation rung {stepped.rung}: "
                                f"critic-coder deadlock "
                                f"({coder_rep.consecutive_rejections} consecutive rejections)"
                            )
                except Exception:  # noqa: BLE001 - reputation is best effort
                    log.warning("reputation recording failed", exc_info=True)
                if parked_reason:
                    event = Event("ask", reason=parked_reason, role=envelope.role)
                else:
                    await self._acceptance_gate(snapshot)
                    await self._test_gate(snapshot)
                    await self._verify_gate(snapshot)
                    await self._debate_round(snapshot)
                    event = Event("result", ok=True, approved=snapshot.critique.approved)
        if (
            envelope.role is Role.CODER
            and result.ok
            and event.type == "result"
            and self._self_reflect_active(snapshot)
        ):
            # 14.15.10 worker-side strategy honor: arm-B runs its critique
            # rounds in-process instead of claiming a critic. Move
            # CODING -> CRITIQUE, keep the step unclaimable for the local
            # round, then apply the verdict through the normal gates.
            await self._apply_local(snapshot, Event("result", ok=True))
            snapshot.claimable = False
            snapshot.next_role = ""
            event = await self._self_critique(snapshot)
        if envelope.node:
            await self.bus.emit_event(snapshot, "result.executed_on", envelope.node)
        await self._apply_local(snapshot, event, role=envelope.role)

    def _self_reflect_active(self, snapshot: TaskSnapshot) -> bool:
        """True when the orchestrator selected the self-reflect edge (arm B)."""
        return getattr(snapshot, "routing_edge", "") == SELF_REFLECT_EDGE

    async def _self_critique(self, snapshot: TaskSnapshot) -> Event:
        """Arm-B mode: the coder model critiques its own output in-process.

        Replaces the CRITIC claim with a local critique round (14.15.10
        worker-side strategy honor). The verdict flows through the same
        gates (acceptance, verify, reputation) as a claimed critic result;
        the revision budget stays with the FSM (snapshot.max_revisions).
        """
        envelope = Envelope(
            task_id=snapshot.task_id,
            trace_id=snapshot.trace_id,
            kind="command",
            role=Role.CRITIC,
            node=self.settings.node_name,
            state=snapshot.state,
            attempt=snapshot.attempt,
            payload={
                "task": snapshot.task,
                "context": snapshot.context,
                "plan": snapshot.plan.model_dump() if snapshot.plan else None,
                "code": snapshot.code.model_dump() if snapshot.code else None,
                "critique": snapshot.critique.model_dump() if snapshot.critique else None,
                "revisions": snapshot.revisions,
                "workspace_root": str(self.settings.workspace_root),
                "role": Role.CRITIC.value,
                "harness": snapshot.harness,
                # arm-B semantics: the SAME model critiques its own output.
                "model_override": self.settings.model_coder,
            },
        )
        try:
            timeout_s = float(self.settings.timeout_for(Role.CRITIC))
            result = await asyncio.wait_for(self._run_with_beats(envelope, snapshot), timeout=timeout_s + 5)
        except TimeoutError:
            return Event("result", ok=False, reason="self-critique timed out")
        except Exception as exc:  # noqa: BLE001 - behave like a failed claim step
            return Event("result", ok=False, reason=f"self-critique error: {exc}")
        try:
            output = CriticOutput.model_validate(result.output)
            self._store_output(snapshot, Role.CRITIC, output)
        except Exception as exc:  # noqa: BLE001
            log.warning("bad self-critique output: %s", exc)
            return Event("result", ok=False, reason=f"invalid self-critique: {exc}")
        critique = snapshot.critique
        if critique is None:  # defensive: _store_output just stored it
            return Event("result", ok=False, reason="self-critique stored no verdict")
        # same reputation path as a claimed critic verdict.
        try:
            rep = await self.bus.record_reputation(self.settings.model_coder, critique.approved)
            if should_propose_retirement(rep, self.settings.retire_threshold):
                await self._propose_retirement(self.settings.model_coder, rep)
        except Exception:  # noqa: BLE001 - reputation is best effort
            log.warning("reputation recording failed", exc_info=True)
        await self._acceptance_gate(snapshot)
        await self._test_gate(snapshot)
        await self._verify_gate(snapshot)
        await self._debate_round(snapshot)
        snapshot.record("route.self_reflect", f"critique round {snapshot.revisions}")
        await emit_debate(self.bus, snapshot, Role.CRITIC)
        if critique.question:
            return Event("ask", reason=critique.question, role=Role.CRITIC)
        return Event("result", ok=True, approved=critique.approved)

    async def _deposit_pheromone(self, snapshot: TaskSnapshot) -> None:
        """15.3: worker-side pheromone deposit on the edge routing chose.

        The worker-driven pipeline owns the terminal transition when the
        orchestrator is not in the loop, so the deposit happens here. The arm
        comes from ``snapshot.routing_edge`` - the same field the observation
        carries - and only falls back to SELF_REFLECT_EDGE when routing never
        stamped one. Depositing a hardcoded arm while the ledger records
        another would split one episode into two different cells.
        Duck-typed + best effort.
        """
        from .pheromone import SELF_REFLECT_EDGE, task_class, unsure_signal

        try:
            outcome = "success" if snapshot.state.value.lower() == "done" else "failure"
            critique = getattr(snapshot, "critique", None)
            critique_summary = critique.summary if critique else ""
            if unsure_signal(getattr(snapshot, "error", None), critique_summary):
                outcome = "unsure"
            edge = getattr(snapshot, "routing_edge", "") or SELF_REFLECT_EDGE
            await self.bus.deposit_pheromone(task_class(snapshot.task), edge, outcome)
        except Exception:  # noqa: BLE001 - side channel, never fail the task
            log.debug("pheromone deposit failed for %s", snapshot.task_id)

    async def _deposit_observation(self, snapshot: TaskSnapshot) -> None:
        """Deposit a terminal observation into the experience graph.

        Worker-side mirror of the orchestrator's hook (15.3 item 5): in the
        self_pipeline the worker owns terminal transitions, so deposits and
        the experience fold live here. Both are best effort — a broken side
        channel never fails the task lifecycle itself.
        """
        from memnc.observations import observation_from_snapshot

        if not hasattr(self.bus, "deposit_observation"):
            return
        try:
            observation = observation_from_snapshot(snapshot)
            if observation is None:
                return
            await self.bus.deposit_observation(observation)
        except Exception as exc:  # noqa: BLE001 - side channel only
            log.warning(
                "observation deposit failed",
                extra={"task_id": snapshot.task_id, "error": str(exc)},
            )
            return
        if self.settings.experience_from_observations:
            try:
                self._record_experience(observation)
            except Exception as exc:  # noqa: BLE001 - side channel only
                log.warning(
                    "experience record failed",
                    extra={"task_id": snapshot.task_id, "error": str(exc)},
                )

    def _record_experience(self, observation: TaskObservation) -> None:
        from .experience_store import record_observation_locked

        record_observation_locked(self.settings.experience_store_path, observation)

    async def _debate_round(self, snapshot: TaskSnapshot) -> None:
        """fold this critic round into evidence facts, and stop on zero.

        ``stop_trigger`` is the rule; this is its only caller on the worker
        side. The inputs come from what the round *did* — failing checks, the
        defect ids the critic named, and the digest of the written files — so a
        debate can only continue while it produces observable progress.
        Approval and agreement are never consulted.

        The trigger is stamped on the snapshot (the FSM refuses to revise once
        it is set) and recorded exactly once as a ``debate.stop`` event, so the
        ledger says why a debate ended instead of implying it converged.
        """
        previous = debate.DebateRound(
            issue_ids=tuple(snapshot.debate_issue_ids),
            code_fingerprint=snapshot.debate_code_fingerprint,
            check_ids=tuple(snapshot.debate_checks),
            fruitless_rounds=snapshot.fruitless_rounds,
        )
        remaining = max(0, snapshot.max_revisions - snapshot.revisions)
        current, delta, trigger = debate.round_and_trigger(
            previous,
            snapshot.critique,
            snapshot.code,
            tuple(snapshot.failed_checks),
            budget=remaining,
        )
        snapshot.debate_issue_ids = list(current.issue_ids)
        snapshot.debate_code_fingerprint = current.code_fingerprint
        snapshot.debate_checks = list(current.check_ids)
        snapshot.fruitless_rounds = current.fruitless_rounds
        snapshot.failed_checks = []
        log.info(
            "debate round for %s: fruitless=%d delta=(%s,%s,%s)",
            snapshot.task_id,
            current.fruitless_rounds,
            int(delta.new_failing_check),
            int(delta.new_defect_id),
            int(delta.changed_diff_hunk),
        )
        if trigger and not snapshot.debate_stop:
            snapshot.debate_stop = trigger
            snapshot.record("debate.stop", trigger)
            try:
                await self.bus.emit_event(snapshot, "debate.stop", trigger)
            except Exception:  # noqa: BLE001 - ledger is a side channel
                log.warning("debate.stop event failed", exc_info=True)

    async def _acceptance_gate(self, snapshot: TaskSnapshot) -> None:
        """15.4.5 gap 2: deterministic acceptance checks from plan criteria.

        Runs every machine-checkable criterion parsed from the plan steps'
        ``acceptance`` fields against the real workspace. A failing check
        blocks the critic verdict from standing (even an approval) and drives
        the normal revision loop with the check output as the issue text.
        Prose-only or absent acceptance fields make this a no-op gate.
        """
        plan = snapshot.plan
        if plan is None or not plan.plan:
            return
        if not self.settings.acceptance_gate:
            return
        critique = snapshot.critique
        if critique is None:
            return
        root = Path(self.settings.workspace_root)
        report, total = await acceptance_from_steps(plan.plan, root)
        snapshot.acceptance = report.evidence
        if total == 0:
            return
        if report.all_passed:
            log.info("acceptance gate passed for %s (%d checks)", snapshot.task_id, total)
            return
        fails = "\n".join(f"[FAIL] {r.line}: {r.evidence}" for r in report.results if not r.ok)
        critique.approved = False
        critique.issues = [
            CriticIssue(
                issue=f"acceptance check failed:\n{fails[:800]}",
                severity="blocker",
            )
        ] + list(critique.issues or [])
        snapshot.record("acceptance.failed", fails[:500])
        snapshot.failed_checks.append(
            "acceptance:" + ",".join(r.line for r in report.results if not r.ok)
        )

    async def _test_gate(self, snapshot: TaskSnapshot) -> None:
        """Q4 positive gate: run pytest over the tests covering changed modules.

        Unlike ``_verify_gate`` this does **not** bail on approval. It turns an
        *approved* verdict into a *rejected* one when the real test suite for a
        changed module fails, and it records a gap when no covering test exists
        — the case (topic-bug, fabricated sync-``nc``, 0 tests) that sailed
        through because approval skipped every deterministic check.
        """
        if not self.settings.positive_test_gate:
            return
        critique = snapshot.critique
        if critique is None:
            return
        files = snapshot.code.files if snapshot.code else []
        py_files = [f for f in files if f.path.endswith(".py")]
        if not py_files:
            return
        root = Path(self.settings.workspace_root)
        # Candidate test files: test_<module>.py next to the module, or under
        # tests/. Collect both module name and basename variants.
        candidates: set[Path] = set()
        for f in py_files:
            stem = Path(f.path).stem  # module basename without .py
            for cand in (f"test_{stem}.py", f"{stem}_test.py"):
                for base in (root, root / "tests"):
                    p = base / cand
                    if p.is_file():
                        candidates.add(p)
        # No direct test file matches: record the missing-coverage gap instead
        # of inventing a run — the exact hole that let the untested module in.
        targets = sorted(str(p) for p in candidates)
        if not targets:
            mods = {Path(f.path).stem for f in py_files}
            critique.issues = critique.issues or []
            critique.issues.append(
                CriticIssue(
                    severity="minor",
                    issue=(
                        "[test-gate] no pytest file found covering changed "
                        f"modules ({', '.join(sorted(mods))})"
                    ),
                    fix="add a test_*.py covering the changed module(s)",
                )
            )
            log.info(
                "pos test gate: no covering test for %s; approval stands w/ gap",
                sorted(mods),
            )
            return
        env = minimal_env(("PYTHONPATH",))
        env["PYTHONPATH"] = str(root) + os.pathsep + env.get("PYTHONPATH", "")
        proc = await asyncio.create_subprocess_exec(
            sys.executable,
            "-m",
            "pytest",
            "-q",
            *targets,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            cwd=str(root),
            env=env,
        )
        try:
            out, _ = await asyncio.wait_for(proc.communicate(), timeout=180)
        except TimeoutError:
            proc.kill()
            await proc.wait()
            joined = "[test-gate] pytest TIMEOUT (>180s)"
        else:
            joined = out.decode(errors="replace").strip()
        tail = (joined or "")[-1500:]
        log.info("positive test gate exit=%s for %s", proc.returncode, targets)
        if proc.returncode == 0:
            critique.summary = "[test-gate] pytest passed for changed modules.\n" + tail
            return
        # Real failure overrides the approval, mirroring the verify-gate.
        critique.approved = False
        critique.summary = "[test-gate] covering pytest FAILED; approval overridden.\n" + tail
        critique.issues = [
            CriticIssue(
                severity="blocker",
                issue=f"[test-gate] pytest failed for changed modules:\n{tail}",
                fix="make the covering tests pass; run the reported test file(s)",
            )
        ]
        log.warning("positive test gate REJECTED approval on %s", targets)
        snapshot.failed_checks.append("test:" + ",".join(targets))

    async def _verify_gate(self, snapshot: TaskSnapshot) -> None:
        """Deterministic verification gate.

        Small-model critics hallucinate blockers on correct code. This gate
        runs mechanical checks on the written artifacts: py_compile every
        Python file and, if there is exactly one, execute it. Evidence beats
        the LLM verdict in both directions:
        - checks pass and the critic rejected -> override to approved
        - checks fail -> replace the critic's issues with the real errors
        """
        critique = snapshot.critique
        if critique is None:
            return
        if critique.approved:
            return
        files = snapshot.code.files if snapshot.code else []
        py_files = [f for f in files if f.path.endswith(".py")]
        if not py_files:
            return
        root = Path(self.settings.workspace_root)
        evidence: list[str] = []
        passed = True
        for f in py_files:
            try:
                path = safe_path(root, f.path)
            except PathEscapeError:
                evidence.append(f"py_compile {f.path}: REJECTED (outside workspace)")
                passed = False
                continue
            if not path.is_file():
                evidence.append(f"py_compile {f.path}: MISSING FILE")
                passed = False
                continue
            proc = await asyncio.create_subprocess_exec(
                sys.executable,
                "-m",
                "py_compile",
                str(path),
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
                env=minimal_env(),
            )
            try:
                out, _ = await asyncio.wait_for(proc.communicate(), timeout=30)
            except TimeoutError:
                proc.kill()
                await proc.wait()
                evidence.append(f"py_compile {f.path}: TIMEOUT")
                passed = False
                continue
            text = out.decode(errors="replace").strip()
            evidence.append(
                f"py_compile {f.path}: exit={proc.returncode}" + (f" {text[:200]}" if text else "")
            )
            if proc.returncode != 0:
                passed = False
        if passed and len(py_files) == 1:
            path = safe_path(root, py_files[0].path)
            # A module inside a package cannot be executed as a file
            # ("python pkg/mod.py" fails on relative imports). Running it
            # would blame the code for a tooling artefact.
            if any((parent / "__init__.py").is_file() for parent in path.parents if parent == root or root in parent.parents):
                evidence.append(f"run {py_files[0].path}: SKIPPED (package module)")
            else:
                proc = await asyncio.create_subprocess_exec(
                    sys.executable,
                    str(path),
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.STDOUT,
                    env=minimal_env(),
                )
                try:
                    out, _ = await asyncio.wait_for(proc.communicate(), timeout=30)
                except TimeoutError:
                    proc.kill()
                    await proc.wait()
                    evidence.append(f"run {py_files[0].path}: TIMEOUT")
                    passed = False
                else:
                    text = out.decode(errors="replace").strip()
                    evidence.append(
                        f"run {py_files[0].path}: exit={proc.returncode}"
                        + (f" output: {text[:300]}" if text else "")
                    )
                    if proc.returncode != 0:
                        passed = False
        joined = "\n".join(evidence)
        log.info("verify gate: passed=%s evidence=%s", passed, joined)
        if passed:
            critique.approved = True
            critique.summary = (
                "[verify-gate] deterministic checks passed; LLM critique overridden.\n" + joined
            )
            critique.issues = []
        else:
            critique.issues = [
                CriticIssue(
                    severity="blocker",
                    issue=f"[verify-gate] deterministic verification failed:\n{joined}",
                    fix="fix the reported runtime/compile errors",
                )
            ]
            snapshot.failed_checks.append("verify:" + ",".join(f.path for f in py_files))

    def _background(self, snapshot: TaskSnapshot) -> Background:
        return Background(task=snapshot.task, context=snapshot.context, plan=snapshot.plan)

    @staticmethod
    def _message_tuple(envelope: Envelope) -> MessageTuple | None:
        """Message tuple attached by the orchestrator (tuple_prompts on)."""
        raw = (envelope.payload or {}).get("message_tuple")
        if raw is None:
            return None
        try:
            return MessageTuple.model_validate(raw)
        except ValidationError:
            log.warning("invalid message_tuple in payload; falling back to prose")
            return None

    def _store_output(self, snapshot: TaskSnapshot, role: Role, output) -> None:
        if role is Role.PLANNER:
            snapshot.plan = output
        elif role is Role.CODER:
            snapshot.code = output
            if self.settings.apply_artifacts:
                apply_artifacts(
                    self.settings.workspace_root,
                    snapshot.code.files,
                    self.settings.max_artifact_bytes,
                )
        elif role is Role.CRITIC:
            snapshot.critique = output

    async def _fanout_local(self, snapshot: TaskSnapshot) -> None:
        """split a multi-step plan into claimable subtasks (worker-side).

        Mirrors the orchestrator's ``_fanout`` but runs inside the claiming
        planner worker. Subtasks go to the parent's origin node; the owner
        orchestrator aggregates via its fanout check.
        """
        assert self.bus.nc is not None
        assert snapshot.plan is not None  # caller guarantees this
        for step in snapshot.plan.plan:
            submission = TaskSubmission(
                task=step.description or f"step {step.id}",
                context=f"fanout parent={snapshot.task_id} step={step.id}: {snapshot.task[:120]}",
                depth=snapshot.depth + 1,
                claimable=True,
            )
            try:
                response = await self.bus.nc.request(
                    SUBJECT_SUBMIT_NODE.format(
                        node=snapshot.origin_node or self.settings.node_name
                    ),
                    submission.model_dump_json().encode(),
                    timeout=10,
                )
                sub_id = (json.loads(response.data) or {}).get("task_id")
            except Exception:  # noqa: BLE001 - skip this step, keep fanning out
                log.exception("fanout submit failed for step %s", step.id)
                continue
            if not sub_id:
                continue
            snapshot.subtasks[sub_id] = step.id
            sub = await self.bus.get_snapshot(sub_id)
            if sub is not None:
                sub.parent_task_id = snapshot.task_id
                await self.bus.put_snapshot(sub)
        if not snapshot.subtasks:
            # nothing was fanned out — continue the normal single pipeline
            snapshot.next_role = "coder"
            snapshot.claimable = True
            snapshot.record("task.fanout.empty", "no subtasks; single pipeline")
            await self.bus.put_snapshot(snapshot)
            return
        snapshot.self_assign = True  # parent parks in CODING, waits for subtasks
        snapshot.claimable = False
        snapshot.next_role = ""
        # Parked with a deadline: the timeout reaper fails the parent if a
        # subtask never goes terminal (aggregation runs in the owner
        # orchestrator's fanout check).
        snapshot.last_action = {
            "role": "fanout-wait",
            "at_epoch": time.time(),
            "timeout_s": float(self.settings.fanout_wait_s),
        }
        snapshot.record("task.fanout", f"{len(snapshot.subtasks)} subtasks")
        await self.bus.put_snapshot(snapshot)
        await self.bus.emit_event(
            snapshot, "state.coding", f"fanout: {len(snapshot.subtasks)} subtasks"
        )

    async def _apply_local(
        self, snapshot: TaskSnapshot, event: Event, role: Role | None = None
    ) -> None:
        result = transition(
            snapshot.state,
            event,
            attempt=snapshot.attempt,
            revisions=snapshot.revisions,
            max_attempts=self.settings.max_attempts,
            max_revisions=snapshot.max_revisions,
            gate=snapshot.gate,
            debate_stop=snapshot.debate_stop,
        )
        # 15.4.3 attempt journal: record what this attempt completed before
        # the attempt counter is reset/advanced by the retry below.
        journal.note_failure(snapshot, event, result, role)
        snapshot.state = result.state
        snapshot.attempt = 0 if result.attempt_reset else snapshot.attempt + result.attempt_delta
        snapshot.revisions += result.revision_delta
        snapshot.record(event.type, event.reason)
        if event.reason and result.state is TaskState.FAILED:
            snapshot.error = event.reason

        for action in result.actions:
            if action.type == "dispatch" and action.role is not None:
                # Handoff: instead of a command, the next role becomes
                # claimable — any matching worker on any node can pick it up.
                snapshot.next_role = action.role.value
                snapshot.claimed_by = ""
                snapshot.claimable = True
            elif action.type == "finish":
                # 15.4.5: opt-in structural gate - refuse DONE without any
                # executed command or tool call on the snapshot.
                block = done_block_reason(snapshot)
                if self.settings.done_requires_activity and block:
                    snapshot.next_role = ""
                    snapshot.claimable = False
                    snapshot.state = TaskState.FAILED
                    snapshot.record("task.failed", block)
                    snapshot.error = block
                    continue
                snapshot.next_role = ""
                snapshot.claimable = False
                snapshot.record("task.done")
            elif action.type == "escalate":
                snapshot.next_role = ""
                snapshot.claimable = False
                snapshot.record("task.failed", action.reason)
                snapshot.error = action.reason
            elif action.type == "cancel":
                snapshot.next_role = ""
                snapshot.claimable = False
                snapshot.record("task.cancelled", action.reason)
            elif action.type == "ask":
                # Handoff: park until a human answers via meshctl answer.
                snapshot.next_role = ""
                snapshot.claimable = False
                snapshot.question = action.reason
                snapshot.question_role = action.role
                snapshot.record("task.question", action.reason)
                await self.bus.emit_event(
                    snapshot,
                    "task.question",
                    f"question: {action.reason} — /answer {snapshot.task_id} <text>",
                )
                # mesh-clarify: consult the peers before the human.
                await clarify.start(self.bus, self.settings, snapshot)
            elif action.type == "park":
                # approval gate: park at CRITIQUE for a human decision.
                snapshot.needs_human = True
                snapshot.next_role = ""
                snapshot.claimable = False
                snapshot.record("task.parked", action.reason)

        # Worker-driven fan-out: the planning worker splits the plan into
        # claimable subtasks itself instead of handing the parent back to an
        # orchestrator. Aggregation stays with the owner orchestrator.
        if (
            result.state is TaskState.CODING
            and snapshot.fanout
            and snapshot.plan is not None
            and len(snapshot.plan.plan) > 1
        ):
            await self._fanout_local(snapshot)
            return

        await self.bus.put_snapshot(snapshot)
        await self.bus.emit_event(snapshot, f"state.{result.state.value.lower()}", event.reason)
        if result.state in TERMINAL_STATES:
            # 14.13 step 1 / 15.3 item 5: worker-driven pipeline owns the
            # terminal transition, so the observation deposit (and the
            # experience fold) happen here — mirrors the orchestrator's
            # result path. Duck-typed + best effort, never fails the task.
            await self._deposit_observation(snapshot)
            await self._deposit_pheromone(snapshot)
        log.info(
            "self pipeline transition",
            extra={
                "task_id": snapshot.task_id,
                "state": result.state.value,
                "next_role": snapshot.next_role,
                "revisions": snapshot.revisions,
            },
        )
        if result.state is TaskState.REVISE:
            await self._apply_local(snapshot, Event("start"))


async def _main() -> None:
    from .log import setup_logging

    settings = get_settings()
    setup_logging(settings.log_level)
    worker = Worker(settings)
    loop = asyncio.get_running_loop()
    for sig in ("SIGINT", "SIGTERM"):
        try:
            loop.add_signal_handler(
                getattr(__import__("signal"), sig),
                lambda: asyncio.create_task(worker.stop()),
            )
        except NotImplementedError:  # pragma: no cover - non-unix
            pass
    try:
        await worker.start()
    finally:
        await worker.aclose()


def main() -> None:
    asyncio.run(_main())


if __name__ == "__main__":
    main()

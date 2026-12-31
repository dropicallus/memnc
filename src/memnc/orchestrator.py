"""Orchestrator: durable state machine over NATS JetStream."""

from __future__ import annotations

import asyncio
import json
import logging
import random
import re
import time
from dataclasses import asdict
from datetime import datetime
from pathlib import Path

from . import acl, capacity, clarify, escalation, journal, routing
from . import consolidate as _consolidate
from .acceptance import UnverifiablePlan, acceptance_gate_message, unverifiable_steps
from .acl import check_control
from .api import ApiServer
from .bus import Bus
from .config import Settings, get_settings
from .failclass import MODEL_LEVEL_KINDS, classify_failure
from .fsm import Action, Event, done_block_reason, role_for_state, transition
from .fsutil import apply_artifacts
from .harnesses.workspace import workspace_listing
from .observations import TaskObservation, observation_from_snapshot
from .pheromone import route_strategy
from .results import STALE_ROLE, SUPERSEDED, artifact_gate, stale_result
from .schema import (
    STEP_STALL_S,
    SUBJECT_ALLOC,
    SUBJECT_CMD,
    SUBJECT_CONTROL,
    SUBJECT_HEALTH_ALL,
    SUBJECT_HEARTBEAT,
    SUBJECT_LEDGER,
    SUBJECT_REQUEUE,
    SUBJECT_RESOURCES_VIEW,
    SUBJECT_STEP,
    SUBJECT_SUBMIT_NODE,
    TERMINAL_STATES,
    AllocResult,
    Background,
    CoderOutput,
    ControlCommand,
    CriticIssue,
    CriticOutput,
    Envelope,
    GrantLevel,
    IntermediateOutput,
    Kind,
    MessageTuple,
    ModelEntry,
    ModelIntent,
    ModelIntentOp,
    NodeHealth,
    PlannerOutput,
    PlanStep,
    ResourceViewReply,
    ResourceViewRequest,
    ResultPayload,
    Role,
    TaskSnapshot,
    TaskState,
    TaskSubmission,
    new_id,
    now_iso,
    plan_model_request,
)
from .scoring import router_candidates, score_candidates
from .version import code_version

log = logging.getLogger(__name__)

# mesh.node.<node>.heartbeat, anchored: the node id is exactly one segment.
_HEARTBEAT_SUBJECT = re.compile(r"^mesh\.node\.([^.]+)\.heartbeat$")


def _diagnosis_as_issues(raw: list[dict]) -> list[CriticIssue]:
    """Turn the coder-run tool-cause record into blocker issues the critic
    sees. Keeps the "no hammer" origin explicit instead of a bare absent-file
    narrative."""
    out: list[CriticIssue] = []
    for f in raw:
        tool = f.get("tool", "?")
        kind = f.get("kind", "tool_error")
        detail = f.get("detail", "")
        repeats = f.get("repeats", 1)
        out.append(
            CriticIssue(
                file=None,
                line=None,
                severity="blocker",
                issue=f"tool '{tool}' failed ({kind}) x{repeats}"
                + (f": {detail[:200]}" if detail else ""),
                fix="",
            )
        )
    return out


def now_iso_age_s(ts: str, now: float) -> float:
    """Age in seconds of an ISO-8601 timestamp (``Z`` allowed).

    Unparseable/empty timestamps return 0.0 so a malformed value is never
    mistaken for a stale claim (the reaper must be conservative).
    """
    try:
        return now - datetime.fromisoformat(ts.replace("Z", "+00:00")).timestamp()
    except (AttributeError, ValueError):
        return 0.0


def _step_writes(step: PlanStep) -> set[str]:
    """Files a plan step declares it writes (normalised, read-only steps skip)."""
    if step.changes is False:
        return set()
    out: set[str] = set()
    for raw in step.files or []:
        name = str(raw).strip().replace("\\", "/")
        while name.startswith("./"):
            name = name[2:]
        if name:
            out.add(name)
    return out


def steps_ordered(ids: set[str], steps: list[PlanStep]) -> list[str]:
    """Deterministic order: plan position first, unknown ids last."""
    pos = {s.id: i for i, s in enumerate(steps)}
    return sorted(ids, key=lambda sid: (pos.get(sid, len(steps)), sid))


def order_overlapping_steps(steps: list[PlanStep]) -> list[tuple[str, str]]:
    """Serialise plan steps that write the same file (returns the new edges).

    Worktree isolation gives every subtask its own branch off the shared
    checkout, so two subtasks that touch the same file merge over each other:
    the later merge wins and the earlier change silently disappears. The
    planner's ``files`` field already names what a step writes, which makes the
    overlap machine-checkable, so two steps that write the same file without an
    ordering between them get an edge from the earlier plan position to the
    later one. Only ordering is ever added, never removed; a step that already
    precedes the other indirectly keeps its plan as is.
    """
    steps_by_id = {s.id: s for s in steps}
    deps = {s.id: set(s.depends_on) for s in steps}
    writer: dict[str, str] = {}
    added: list[tuple[str, str]] = []

    def reachable(start: str) -> set[str]:
        seen: set[str] = set()
        stack = [start]
        while stack:
            cur = stack.pop()
            for dep in deps.get(cur, ()):  # upstream (earlier) steps
                if dep not in seen and dep in steps_by_id:
                    seen.add(dep)
                    stack.append(dep)
        return seen

    for step in steps:
        writes = _step_writes(step)
        upstream = reachable(step.id)
        for name in sorted(writes):
            prev = writer.get(name)
            if prev is None or prev == step.id:
                continue
            if prev in upstream:  # already ordered, nothing to add
                continue
            deps[step.id].add(prev)
            upstream.add(prev)
            added.append((prev, step.id))
        for name in writes:
            writer[name] = step.id
    for step in steps:
        ordered = [d for d in steps_ordered(deps[step.id], steps)]
        if ordered != list(step.depends_on):
            step.depends_on = ordered
    return added


# live router cadence + subject for published rankings.
ROUTER_INTERVAL = 10.0
ROUTER_SUBJECT = "mesh.router.scores"


def _route_rng() -> random.Random:
    """a fresh rng per routing decision; tests replace it to pin the draw."""
    return random.Random()


def _role_budget(settings: Settings, role: str) -> tuple[int, int]:
    """Cold-start (steps, timeout_s) budget for one role.

    These fixed per-role budgets are the prior for the Thompson sampler and
    the fallback budget for routes without evidence yet.
    """
    try:
        r = Role(role)
    except ValueError:
        r = Role.CODER
    steps = settings.planner_max_tool_steps if r is Role.PLANNER else settings.max_tool_steps
    return steps, settings.timeout_for(r)


# --- planner allocation over the health twin -----------------------------

# view permission on the model-management twin. The twin is
# read-only serving knowledge for the plan path: only the planner role holds
# 'view' permission, so only the planner may read the twin and claim a node
# for a model. Every other role is denied (deny-by-default).
TWIN_VIEW_ROLES = frozenset({Role.PLANNER})


def twin_view_allowed(role: Role) -> bool:
    """May ``role`` read the model-management twin ('view' permission)?"""
    return role in TWIN_VIEW_ROLES


def parse_planner_alloc(output: dict) -> dict | None:
    """Parse the planner's *structured* allocation output into an alloc claim.

    The planner emits its allocation as a structured JSON object under the
    ``alloc`` key of its structured output — {"model": ..., "node": ...}
    (or absent/null = no claim). This validates it into the claim format the
    worker alloc gate consumes: {"model", "node"} | None. Malformed or
    absent structured output degrades to None (best effort) and is logged.
    """
    raw = output.get("alloc") if isinstance(output, dict) else None
    if raw is None:
        return None
    if isinstance(raw, str):  # some harnesses deliver structured output as a JSON string
        try:
            raw = json.loads(raw)
        except json.JSONDecodeError:
            raw = None
    if not isinstance(raw, dict):
        log.warning("planner structured alloc ignored", extra={"reason": "not_a_json_object"})
        return None
    model = raw.get("model")
    node = raw.get("node")
    if not isinstance(model, str) or not isinstance(node, str) or not model or not node:
        log.warning("planner structured alloc ignored", extra={"reason": "missing_model_or_node"})
        return None
    return {"model": model, "node": node}


class Allocator:
    """Selects a node for a model from the live health twin.

    Selection order: (1) model already loaded → load time 0 wins,
    (2) most free VRAM that fits the (estimated) size. Claims are
    reservations per task: a second alloc for the same task is
    idempotent; capacity consumed by one claim is excluded for others.
    """

    def __init__(self, twin_stale_s: int = 30):
        self.twin_stale_s = twin_stale_s
        self._health: dict[str, NodeHealth] = {}
        self._seen_at: dict[str, float] = {}
        self._claims: dict[str, str] = {}  # task_id → node
        self._reserved_mb: dict[str, float] = {}  # node → reserved VRAM
        self._claim_size: dict[str, float] = {}  # task_id → reserved MB

    def update_health(self, *healths: NodeHealth) -> None:
        for health in healths:
            self._health[health.node] = health
            self._seen_at[health.node] = time.time()

    def _fresh(self) -> dict[str, NodeHealth]:
        now = time.time()
        fresh: dict[str, NodeHealth] = {}
        for node, h in self._health.items():
            if now - self._seen_at.get(node, 0.0) > self.twin_stale_s:
                continue
            try:  # announced ts must also be recent (staleness kills a node)
                age = now - datetime.fromisoformat(h.ts.replace("Z", "+00:00")).timestamp()
                if age > self.twin_stale_s:
                    continue
            except ValueError:
                pass
            fresh[node] = h
        return fresh

    def select(self, model: str, task_id: str, size_mb: float = 0.0) -> AllocResult:
        if task_id and task_id in self._claims:
            node = self._claims[task_id]
            return AllocResult(ok=True, model=model, node=node)

        fresh = self._fresh()
        if not fresh:
            return AllocResult(ok=False, model=model, reason="no_node")

        # (1) already loaded somewhere → zero load time wins.
        for node, health in sorted(
            fresh.items(), key=lambda kv: -kv[1].models.get(model, ModelEntry()).vram_mb
        ):
            entry = health.models.get(model)
            if entry is not None and entry.loaded:
                return self._claim(AllocResult(ok=True, model=model, node=node), task_id, 0.0)

        # (2) most free VRAM (minus reservations) that fits the size.
        candidates = []
        for node, health in fresh.items():
            free = health.gpu.vram_free_mb - self._reserved_mb.get(node, 0.0)
            if free >= max(size_mb, 0.0):
                candidates.append((free, node))
        if not candidates:
            return AllocResult(ok=False, model=model, reason="no_node")
        candidates.sort(reverse=True)
        free, node = candidates[0]
        return self._claim(AllocResult(ok=True, model=model, node=node), task_id, size_mb)

    def serving_ok(self, model: str) -> bool:
        """Serving-twin gate for model choice.

        A candidate model is acceptable to the rotation/advisory only if a
        fresh node has it loaded, or (when we know its size) it fits into the
        free VRAM of some fresh node.  Strictly backward-compatible: without
        any fresh health we cannot judge, so nothing is blocked (pure roster
        behaviour).  This closes the error loop where the rotation picks a
        roster-advertised model that no node actually serves.
        """
        fresh = self._fresh()
        if not fresh:
            return True  # no serving knowledge -> don't block
        for health in fresh.values():
            entry = health.models.get(model)
            if entry is not None and entry.loaded:
                return True
        # Not loaded anywhere fresh: permit only if our known size fits VRAM.
        size = 0.0
        for health in fresh.values():
            entry = health.models.get(model)
            if entry is not None:
                size = max(size, entry.vram_mb)
        if size <= 0:
            return True  # size unknown -> can't prove it won't fit, don't block
        return any(h.gpu.vram_free_mb >= size for h in fresh.values())

    def release(self, task_id: str) -> None:
        """Free a task's claim and VRAM reservation once the task is terminal.

        Without this, reservations only grew and each node eventually looked
        full to the planner.
        """
        node = self._claims.pop(task_id, "")
        size = self._claim_size.pop(task_id, 0.0)
        if node and size:
            left = self._reserved_mb.get(node, 0.0) - size
            if left > 0:
                self._reserved_mb[node] = left
            else:
                self._reserved_mb.pop(node, None)

    def _claim(self, result: AllocResult, task_id: str, size_mb: float) -> AllocResult:
        if task_id:
            self._claims[task_id] = result.node or ""
        node = result.node or ""
        if node and size_mb:
            self._reserved_mb[node] = self._reserved_mb.get(node, 0.0) + size_mb
            if task_id:
                self._claim_size[task_id] = size_mb
        logging.getLogger(__name__).info(
            "alloc claim: task=%s model=%s node=%s size_mb=%.0f reserved=%.0f",
            task_id or "-",
            result.model,
            node,
            size_mb,
            self._reserved_mb.get(node, 0.0),
        )
        return result


    def view(self) -> list[dict]:
        """Per-node MODEL_MATRIX snapshot for mesh.resources.view.

        Each entry is the NodeHealth fields plus staleness: a ``stale`` flag
        and ``age_s`` (seconds since the last health announce), measured
        against ``twin_stale_s``.
        """
        now = time.time()
        out: list[dict] = []
        for node, health in self._health.items():
            seen_at = self._seen_at.get(node, 0.0)
            age_s = now - seen_at if seen_at else None
            snap = health.model_dump()
            snap["stale"] = age_s is None or age_s > self.twin_stale_s
            snap["age_s"] = round(age_s, 3) if age_s is not None else None
            out.append(snap)
        return out

class Orchestrator:
    def __init__(self, settings: Settings | None = None, bus: Bus | None = None):
        self.settings = settings or get_settings()
        self.bus = bus or Bus(self.settings)
        self._stop = asyncio.Event()
        self._results = None
        self._submit_sub = None
        self._heartbeat_sub = None
        # A timeout event that does not change the state (e.g. a task parked in
        # WAIT_INPUT) used to re-warn every 5 s forever: the reaper only clears
        # last_action on a real transition. Remember the at_epoch we already
        # escalated per task so each stalled step warns exactly once.
        self._timeout_notified: dict[str, float] = {}
        # structured-output allocation claims from the planner, per task.
        self._planner_claims: dict[str, dict] = {}
        # Lease by liveness: heartbeat time per worker identity
        # (node_name, e.g. "node-a-coder"), which is exactly the part of
        # `claimed_by` before the colon.
        self._last_seen: dict[str, float] = {}
        # Per-step liveness: a live node can hold a claim without progress.
        # Key is (task, claim identity) so a beat from the same worker on a
        # previous task can never mark a fresh claim as stalled.
        self._step_beats: dict[tuple[str, str], tuple[float, int]] = {}
        # A stall is announced once per claim, not every reaper pass.
        self._stall_announced: dict[tuple[str, str], float] = {}

    async def start(self) -> None:
        await self.bus.connect()
        self._router_task = asyncio.create_task(self._router_loop())
        Path(self.settings.workspace_root).mkdir(parents=True, exist_ok=True)
        assert self.bus.nc is not None
        self._submit_sub = await self.bus.nc.subscribe(
            # wildcard — every orchestrator sees all submissions but only
            # handles those addressed to its own node (target = last token).
            SUBJECT_SUBMIT_NODE.format(node="*"),
            cb=self._on_submit,
        )
        # queryable ledger — any granted agent can read the mesh state.
        self._ledger_sub = await self.bus.nc.subscribe(SUBJECT_LEDGER, cb=self._on_ledger)
        self._heartbeat_sub = await self.bus.nc.subscribe(
            SUBJECT_HEARTBEAT.format(node="*"), cb=self._on_heartbeat
        )
        # human intervention commands (submit/cancel/retry/stop_worker)
        # from approved channels — grant-checked, then ledger-recorded.
        self._control_sub = await self.bus.nc.subscribe(SUBJECT_CONTROL, cb=self._on_control)
        # model-management twin + planner allocation server.
        self._allocator = Allocator(twin_stale_s=self.settings.twin_stale_s)
        self._health_sub = await self.bus.nc.subscribe(SUBJECT_HEALTH_ALL, cb=self._on_health)
        # step-level liveness: tells a stuck claim from a thinking one.
        self._step_sub = await self.bus.nc.subscribe(
            SUBJECT_STEP.format(task_id="*"), cb=self._on_step_beat
        )
        # MM2 resource view: request/reply snapshot of the MODEL_MATRIX twin.
        self._resources_view_sub = await self.bus.nc.subscribe(
            SUBJECT_RESOURCES_VIEW, cb=self._on_resources_view
        )
        self._alloc_sub = await self.bus.nc.subscribe(SUBJECT_ALLOC, cb=self._on_alloc)
        self._results = await self.bus.pull_results(
            durable=f"orchestrator-results-{self.settings.node_name}"
        )
        # M11a: anycast read API on mesh.api.request.* (queue-group mesh-api).
        self._api = ApiServer(self.settings, self.bus)
        await self._api.start()
        await self._recover()
        log.info("orchestrator ready", extra={"node": self.settings.node_name})
        await asyncio.gather(self._result_loop(), self._timeout_loop(), self._pheromone_loop())

    async def _pheromone_loop(self) -> None:
        """14.15.10: periodic pheromone evaporation (no-op when disabled)."""
        interval = self.settings.pheromone_decay_interval_s
        if interval <= 0:
            return
        while not self._stop.is_set():
            await asyncio.sleep(interval)
            try:
                updated = await self.bus.decay_pheromones(self.settings.pheromone_rho)
                if updated:
                    log.info("pheromone decay applied", extra={"cells": updated})
            except Exception:  # noqa: BLE001 - decay must not kill the loop
                log.exception("pheromone decay failed")

    async def stop(self) -> None:
        self._stop.set()

    async def aclose(self) -> None:
        if hasattr(self, "_router_task"):
            self._router_task.cancel()
        if getattr(self, "_api", None) is not None:
            await self._api.stop()
        self._stop.set()
        await self.bus.close()

    # -- submission --------------------------------------------------------
    def _owns(self, snapshot: TaskSnapshot) -> bool:
        """only the origin node's orchestrator acts on a task.

        Snapshots created before origin_node existed have an empty value; those legacy
        tasks are handled only by the default orchestrator node.
        """
        # Snapshots created before origin_node existed have an empty value; those
        # legacy tasks stay visible to every orchestrator (claim-guard in
        # bus.try_claim already prevents double-claiming).
        return snapshot.origin_node in ("", self.settings.node_name)

    async def _on_submit(self, message) -> None:
        try:
            # only the addressed node's orchestrator handles a
            # submission; the others stay silent (no double task creation).
            # Legacy: the default orchestrator (node_name "orchestrator")
            # also accepts "node-a" (the default NODE_NAME in .env).
            target_node = message.subject.split(".")[-1]
            accepted = {self.settings.node_name}
            if self.settings.node_name == "orchestrator":
                accepted.add("node-a")
            if target_node not in accepted:
                return
            submission = TaskSubmission.model_validate_json(message.data)
            snapshot = await self._accept_submission(submission)
            await message.respond(json.dumps({"task_id": snapshot.task_id}).encode())
        except Exception as exc:  # noqa: BLE001
            log.exception("submission failed")
            try:
                await message.respond(json.dumps({"error": str(exc)}).encode())
            except Exception:  # noqa: BLE001
                pass

    @staticmethod
    def _norm_task(text: str) -> str:
        """Normalise a task text for duplicate detection."""
        return " ".join(text.lower().split())[:400]

    async def _active_duplicate(self, task: str) -> TaskSnapshot | None:
        """Return an already active snapshot with the same normalised task text."""
        needle = self._norm_task(task)
        if not needle:
            return None
        try:
            snapshots = await self.bus.list_tasks()
        except Exception:  # noqa: BLE001
            return None
        for snap in snapshots:
            if snap.state in TERMINAL_STATES or not snap.task:
                continue
            if self._norm_task(snap.task) == needle:
                return snap
        return None

    async def _accept_submission(
        self, submission: TaskSubmission, source: str = "meshctl"
    ) -> TaskSnapshot:
        """Create the snapshot and start the pipeline (shared by submit paths)."""
        # recursion limit for agents-as-submitters.
        if submission.depth >= self.settings.max_submit_depth:
            raise ValueError(
                f"submission depth {submission.depth} >= "
                f"max_submit_depth {self.settings.max_submit_depth}"
            )
        # Fanout-storm guard: a planner that re-emits the same step N times
        # (or several duplicate planner runs) must not multiply the tree.
        # Identical active work at depth > 0 is adopted instead of duplicated.
        if submission.depth > 0:
            duplicate = await self._active_duplicate(submission.task)
            if duplicate is not None:
                log.info(
                    "duplicate submission adopted",
                    extra={
                        "task_id": duplicate.task_id,
                        "state": duplicate.state.value,
                        "task": submission.task[:160],
                    },
                )
                return duplicate
        deps = list(dict.fromkeys(d for d in submission.depends_on if d))
        waiting: list[str] = []
        for dep_id in deps:
            dep = await self.bus.get_snapshot(dep_id)
            if dep is None:
                raise ValueError(f"unknown dependency {dep_id!r}")
            if dep.state is not TaskState.DONE:
                waiting.append(dep_id)
        snapshot = TaskSnapshot(
            task_id=new_id(),
            trace_id=new_id(),
            task=submission.task,
            context=submission.context,
            max_revisions=submission.max_revisions
            if submission.max_revisions is not None
            else self.settings.max_revisions,
            fanout=submission.fanout,
            depth=submission.depth,
            claimable=submission.claimable and not waiting,
            needs=submission.needs,
            prefer_node=submission.prefer_node,
            harness=submission.harness,
            gate=submission.gate,
            changes=submission.changes,
            acceptance_criteria=list(submission.acceptance),
            # Cross-task ordering: a dependent stays parked (not claimable,
            # no pipeline role) until its prerequisites are DONE.
            waiting_on=waiting,
            release_claimable=submission.claimable,
            # worker-driven pipeline for claimable tasks
            next_role=(
                "planner"
                if submission.claimable and not waiting and self.settings.self_pipeline
                else ""
            ),
            # the orchestrator that accepted the submission owns it.
            origin_node=self.settings.node_name,
            state=TaskState.RECEIVED,
        )
        await self.bus.put_snapshot(snapshot)
        await self._save_background(snapshot)
        await self.bus.emit_event(snapshot, "task.received", f"[{source}] {submission.task[:180]}")
        log.info(
            "task submitted",
            extra={"task_id": snapshot.task_id, "task": submission.task[:200]},
        )
        if waiting:
            await self.bus.emit_event(
                snapshot, "task.blocked", "waiting for " + ", ".join(waiting)
            )
            return snapshot
        if submission.claimable:
            # referee mode — the orchestrator does NOT dispatch.
            # The task waits in RECEIVED until an agent CAS-claims it
            # (bus.try_claim); _timeout_loop then dispatches claimed ones.
            await self.bus.emit_event(snapshot, "task.claimable", "waiting for claim")
        else:
            await self._select_strategy(snapshot)
            await self._apply(snapshot, Event("start"))
        await self._maybe_request_model(snapshot)
        return snapshot

    # -- health twin + planner allocation ---------------------------------

    async def _on_step_beat(self, message) -> None:
        """Record a worker's *step* heartbeat (``mesh.step.<task_id>``)."""
        try:
            envelope = Envelope.model_validate_json(message.data)
        except Exception:  # noqa: BLE001 - malformed beat must not crash
            log.debug("discarding malformed step beat")
            return
        who = str(envelope.payload.get("claimed_by") or "")
        if not who:
            role = envelope.payload.get("role") or ""
            who = f"{envelope.node or ''}:{role}"
        if not who.strip(":"):
            log.debug("discarding step beat without a claim identity")
            return
        key = (envelope.task_id, who)
        self._step_beats[key] = (time.time(), int(envelope.payload.get("elapsed_s") or 0))
        self._stall_announced.pop(key, None)

    async def _on_health(self, message) -> None:
        """Consume NodeHealth announces into the MODEL_MATRIX twin."""
        try:
            envelope = Envelope.model_validate_json(message.data)
            health = NodeHealth.model_validate(envelope.payload)
        except Exception:  # noqa: BLE001 - malformed health must not crash
            log.warning("discarding malformed health announce")
            return
        self._allocator.update_health(health)

    async def _on_alloc(self, message) -> None:
        """mesh.alloc.request: planner asks for a node for one model."""
        from .schema import AllocRequest

        try:
            request = AllocRequest.model_validate_json(message.data)
        except Exception:  # noqa: BLE001
            await message.respond(
                json.dumps({"ok": False, "model": "", "reason": "bad_request"}).encode()
            )
            return
        result = self._allocator.select(request.model, request.task_id)
        await message.respond(result.model_dump_json().encode())

    # -- human intervention over approved channels -----------------------

    async def _on_resources_view(self, message) -> None:
        """mesh.resources.view: reply with the MODEL_MATRIX twin snapshot.

        MM2 'view' permission via ``twin_view_allowed``: only granted roles
        (planner) get the snapshot; everyone else gets an error reply.
        """
        try:
            raw = json.loads(message.data)
            if not isinstance(raw, dict):
                raise ValueError("request must be a JSON object")
            request = ResourceViewRequest(
                role=str(raw.get("role", "")),
                task_id=str(raw.get("task_id", "")),
            )
        except Exception:  # noqa: BLE001 - malformed request must not crash
            await message.respond(json.dumps({"error": "malformed request"}).encode())
            return
        try:
            role = Role(request.role)
        except ValueError:
            await message.respond(json.dumps({"error": "unknown role"}).encode())
            return
        if not twin_view_allowed(role):
            await message.respond(json.dumps({"error": "permission denied"}).encode())
            return
        try:
            reply = ResourceViewReply(ok=True, nodes=self._allocator.view())
        except Exception as exc:  # noqa: BLE001 - never crash the subscriber
            log.warning("resource view failed", exc_info=True)
            reply = ResourceViewReply(ok=False, error=str(exc))
        await message.respond(reply.to_json().encode())

    async def _on_control(self, message) -> None:
        """Grant-checked human commands: submit / cancel / retry / stop_worker /
        decide / pause_node / resume_node.

        Deny-by-default: the command's agent_id must hold a valid grant that
        carries the capability for the action (see acl.check_control); the
        Telegram observer gets one via ``meshctl grant`` once. Every accepted
        action is recorded on the task snapshot as a human.* event.
        """
        try:
            cmd = ControlCommand.model_validate_json(message.data)
            grant = await self.bus.grant_read(cmd.agent_id)
            decision = check_control(grant, cmd.agent_id, cmd.action)
            if not decision:
                await message.respond(json.dumps({"error": decision.reason}).encode())
                return
            await self._dispatch_control(cmd, message)
        except Exception as exc:  # noqa: BLE001
            log.exception("control command failed")
            try:
                await message.respond(json.dumps({"error": str(exc)}).encode())
            except Exception:  # noqa: BLE001
                pass

    async def _dispatch_control(self, cmd: ControlCommand, message) -> None:
        """Route a grant-checked control command to its action handler."""
        handlers = {
            "submit": self._control_submit,
            "cancel": self._control_cancel,
            "retry": self._control_retry,
            "decide": self._control_decide,
            "answer": self._control_answer,
            "pause_node": self._control_pause_node,
            "resume_node": self._control_resume_node,
            "stop_worker": self._control_stop_worker,
            "shutdown": self._control_shutdown,
        }
        handler = handlers.get(cmd.action)
        if handler is not None:
            await handler(cmd, message)

    async def _control_pause_node(self, cmd: ControlCommand, message) -> None:
        await self._control_toggle_node(cmd, message)

    async def _control_resume_node(self, cmd: ControlCommand, message) -> None:
        await self._control_toggle_node(cmd, message)

    async def _control_submit(self, cmd: ControlCommand, message) -> None:
        if not cmd.task.strip():
            raise ValueError("submit needs a task")
        snapshot = await self._accept_submission(
            TaskSubmission(
                task=cmd.task.strip(),
                gate=cmd.gate_value() if cmd.gate else "never",
            ),
            source=f"human:{cmd.agent_id}",
        )
        snapshot.record("human.submit", f"by={cmd.agent_id} via control")
        await self.bus.put_snapshot(snapshot)
        await message.respond(
            json.dumps({"ok": True, "task_id": snapshot.task_id}).encode()
        )

    async def _control_cancel(self, cmd: ControlCommand, message) -> None:
        snapshot = await self._human_task_op(cmd)
        await self._apply(snapshot, Event("cancel", reason=f"by {cmd.agent_id}"))
        await message.respond(json.dumps({"ok": True}).encode())

    async def _control_retry(self, cmd: ControlCommand, message) -> None:
        snapshot = await self._human_task_op(cmd)
        if snapshot.state not in (TaskState.FAILED, TaskState.CANCELLED):
            raise ValueError(
                f"retry needs a FAILED/CANCELLED task, {snapshot.task_id} is {snapshot.state.value}"
            )
        # Retry-with-intent: a non-empty --model override reroutes every
        # re-dispatch of this snapshot; a plain retry keeps the old value.
        if cmd.model_override.strip():
            snapshot.model_override = cmd.model_override.strip()
        snapshot.state = TaskState.RECEIVED
        snapshot.record("human.retry", f"by={cmd.agent_id}")
        await self.bus.put_snapshot(snapshot)
        await self.bus.emit_event(
            snapshot, "human.retry", f"re-dispatched by {cmd.agent_id}"
        )
        await self._apply(snapshot, Event("start"))
        await self._maybe_request_model(snapshot)
        await message.respond(json.dumps({"ok": True}).encode())

    async def _control_decide(self, cmd: ControlCommand, message) -> None:
        # approval gate: approve/reject a parked task.
        snapshot = await self._human_task_op(cmd)
        if not snapshot.needs_human:
            raise ValueError(
                f"task {snapshot.task_id} is not parked ({snapshot.state.value})"
            )
        if cmd.approved is None:
            raise ValueError("decide needs approved true/false")
        snapshot.needs_human = False
        await self.bus.put_snapshot(snapshot)
        verdict = "approved" if cmd.approved else "rejected"
        await self.bus.emit_event(
            snapshot, "human.decision", f"{verdict} by {cmd.agent_id}"
        )
        await self._apply(snapshot, Event("human_decision", approved=cmd.approved))
        await message.respond(
            json.dumps(
                {
                    "ok": True,
                    "task_id": snapshot.task_id,
                    "verdict": verdict,
                    "state": snapshot.state.value,
                }
            ).encode()
        )

    async def _control_answer(self, cmd: ControlCommand, message) -> None:
        snapshot = await self._human_task_op(cmd)
        if not cmd.text:
            raise ValueError("answer requires text")
        if snapshot.state is not TaskState.WAIT_INPUT:
            raise ValueError(
                f"task {snapshot.task_id} is not waiting for input ({snapshot.state.value})"
            )
        # Feed the answer back into the prompt the agent will see on
        # re-dispatch — otherwise it would just ask again.
        snapshot.task = (
            f"{snapshot.task}\n\nHuman answered the question "
            f'"{snapshot.question}" with: {cmd.text}'
        )
        snapshot.question = ""
        snapshot.record("human.answered", f"by={cmd.agent_id}: {cmd.text}")
        await self.bus.put_snapshot(snapshot)
        await self.bus.emit_event(snapshot, "human.answered", f"answered by {cmd.agent_id}")
        await self._apply(
            snapshot,
            Event("answer", reason=cmd.text, role=snapshot.question_role),
        )
        await message.respond(
            json.dumps(
                {
                    "ok": True,
                    "task_id": snapshot.task_id,
                    "state": snapshot.state.value,
                }
            ).encode()
        )

    async def _control_toggle_node(self, cmd: ControlCommand, message) -> None:
        # human pause — the node's claim loop stops pulling work
        # until resume (heartbeat refreshes keep the flag).
        if not cmd.node.strip():
            raise ValueError(f"{cmd.action} needs a node name")
        node = await self.bus.set_node_paused(cmd.node.strip(), cmd.action == "pause_node")
        if node is None:
            raise ValueError(f"unknown node {cmd.node.strip()}")
        log.info(
            "node %s by human",
            "paused" if cmd.action == "pause_node" else "resumed",
            extra={"node": cmd.node, "by": cmd.agent_id},
        )
        await message.respond(
            json.dumps({"ok": True, "node": node.node_id, "paused": node.paused}).encode()
        )

    async def _control_stop_worker(self, cmd: ControlCommand, message) -> None:
        if not cmd.node.strip():
            raise ValueError("stop_worker needs a node name")
        # Withdraw every capability record on that node so it receives
        # no further work; the process itself keeps running until the
        # operator stops it on the host.
        caps = await self.bus.list_capabilities()
        withdrawn = [cap.agent_id for cap in caps if cap.node == cmd.node.strip()]
        for agent_id in sorted(set(withdrawn)):
            await self.bus.withdraw_capability(agent_id)
        log.info(
            "worker stopped by human",
            extra={"node": cmd.node, "by": cmd.agent_id, "agents": withdrawn},
        )
        await message.respond(json.dumps({"ok": True}).encode())

    async def _control_shutdown(self, cmd: ControlCommand, message) -> None:
        # Q6: graceful broadcast stop on mesh.shutdown. When a node is
        # named only that worker responds; otherwise all workers stop
        # their local loops (workers never publish on this subject).
        node = cmd.node.strip() or None
        await self.bus.publish_shutdown(node=node, reason=f"by {cmd.agent_id}")
        log.info(
            "shutdown broadcast by human",
            extra={"node": node or "*", "by": cmd.agent_id},
        )
        await message.respond(json.dumps({"ok": True}).encode())

    async def _human_task_op(self, cmd: ControlCommand) -> TaskSnapshot:
        """Fetch the target task and record the human action on it."""
        if not cmd.task_id.strip():
            raise ValueError(f"{cmd.action} needs a task_id")
        snapshot = await self.bus.get_snapshot(cmd.task_id.strip())
        if snapshot is None:
            raise ValueError(f"unknown task {cmd.task_id.strip()}")
        snapshot.record(f"human.{cmd.action}", f"by={cmd.agent_id}")
        await self.bus.put_snapshot(snapshot)
        return snapshot

    # -- model demand planning ----------------------------
    async def _maybe_request_model(self, snapshot: TaskSnapshot) -> None:
        """Raise a human-gated ModelRequest when needs.model is unmet everywhere.

        Loaded nowhere → "load" if some node has it on disk, else "pull".
        One pending request per model, ever — no request spam on resubmits.
        Best effort: a failure here must never break submission.
        """
        try:
            request = plan_model_request(
                snapshot.needs, await self.bus.list_nodes(), snapshot.task_id
            )
            if request is None:
                return
            existing = await self.bus.list_model_requests()
            if any(r.model == request.model and r.status == "pending" for r in existing):
                log.info("model request for %s already pending", request.model)
                return
            await self.bus.put_model_request(request)
            detail = (
                f"model {request.model} not loaded anywhere; "
                f"on disk at {', '.join(request.nodes_disk)}"
                if request.action == "load"
                else f"model {request.model} nowhere loaded or on disk; needs pull"
            )
            await self.bus.emit_event(snapshot, "model.request", detail)
            log.info(
                "model request %s raised (%s)",
                request.request_id,
                detail,
                extra={"task_id": snapshot.task_id},
            )
        except Exception:  # noqa: BLE001 - model planning is best effort
            log.debug("model request planning failed", exc_info=True)

    # -- queryable ledger ----------------------------------------------
    async def _on_ledger(self, message) -> None:
        """Answer mesh.ledger requests with the consolidated mesh state."""
        try:
            await message.respond(json.dumps(await self.bus.read_ledger()).encode())
        except Exception:  # noqa: BLE001 - ledger read is best effort
            log.exception("ledger read failed")
            try:
                await message.respond(json.dumps({"error": "ledger read failed"}).encode())
            except Exception:  # noqa: BLE001
                pass

    # -- grant bootstrap --------------------------------------------------
    def _agent_silence(self, claimed_by: str, now: float) -> float | None:
        """Seconds since the claiming worker's last heartbeat (None = unseen).

        ``claimed_by`` is ``<node_name>:<role>`` and workers beat under
        ``node_name``, so the part before the colon is the liveness key. A
        worker we have never seen beat returns None: the caller falls back to
        the conservative claim TTL rather than declaring a live worker dead.
        """
        node = claimed_by.partition(":")[0]
        last = self._last_seen.get(node)
        if last is None:
            return None
        return max(0.0, now - last)

    async def _on_heartbeat(self, message) -> None:
        """Issue CHAIN grants for agents of allowed joining nodes.

        Bootstrap for multi-machine meshes: a node listed in
        ``MESH_GRANT_NODES`` gets its agents granted on first heartbeat, so a
        new machine can join without a manual ``meshctl grant``. Revoked
        agents stay revoked — an existing grant record is never overwritten.
        """
        try:
            payload = Envelope.model_validate_json(message.data).payload or {}
            # The node id comes exclusively from the reply subject
            # (mesh.node.<node>.heartbeat), never from the payload body, so a
            # forged ``node`` field grants nothing. The pattern is anchored: an
            # extra segment (a node id containing a dot) does not match instead
            # of being silently truncated to its first part.
            subject = str(message.subject or "")
            match = _HEARTBEAT_SUBJECT.match(subject)
            node = match.group(1) if match else ""
            if not node:
                return
            # A node carrying a revocation tombstone skips grant bootstrapping
            # entirely (same check as the bus roster gate).
            if await self.bus.revocation_of(node) is not None:
                log.warning("skipping heartbeat grant bootstrap for revoked node %s", node)
                return
            # liveness bookkeeping happens before the grant bootstrap so
            # a heartbeat counts even when no grant pattern matches.
            self._last_seen[node] = time.time()
            patterns = [p for p in self.settings.grant_nodes.split(",") if p.strip()]
            for agent_id in acl.auto_grant_agents(node, payload, patterns):
                if await self.bus.grant_read(agent_id) is not None:
                    continue
                await self.bus.issue_grant(
                    agent_id,
                    level=GrantLevel.CHAIN,
                    granted_by=f"bootstrap:{self.settings.node_name}",
                )
                log.info("auto-granted %s (heartbeat bootstrap)", agent_id)
        except Exception:  # noqa: BLE001 - bootstrap is best effort
            log.debug("heartbeat bootstrap failed", exc_info=True)

    # -- results -----------------------------------------------------------
    async def _result_loop(self) -> None:
        while not self._stop.is_set():
            messages = await self.bus.fetch(self._results, batch=1, timeout_s=5)
            for message in messages:
                try:
                    await self._handle_result(message)
                except Exception:  # noqa: BLE001 - keep the loop alive
                    log.exception("result handling failed")
                    try:
                        await self.bus.dead_letter(
                            Envelope.model_validate_json(message.data),
                            "orchestrator error",
                        )
                    except Exception:  # noqa: BLE001
                        pass
                finally:
                    try:
                        await message.ack()
                    except Exception:  # noqa: BLE001
                        pass

    async def _handle_result(self, message) -> None:
        envelope = Envelope.model_validate_json(message.data)
        snapshot = await self.bus.get_snapshot(envelope.task_id)
        if snapshot is None:
            await self.bus.dead_letter(envelope, "unknown task")
            return
        if snapshot.state in TERMINAL_STATES:
            log.info("ignoring result for terminal task", extra={"task_id": snapshot.task_id})
            return
        if not self._owns(snapshot):  # another node's orchestrator owns it
            return
        if snapshot.needs_human:  # parked at the approval gate
            log.info("ignoring result for parked task", extra={"task_id": snapshot.task_id})
            return
        # mesh-clarify: consult results from peers feed the clarify round
        # and must not pass through the normal result handling.
        if envelope.payload and (envelope.payload.get("output") or {}).get("consult"):
            consult = envelope.payload["output"]["consult"]
            await clarify.handle_consult(self.bus, snapshot, envelope, consult)
            return
        if envelope.id in snapshot.seen_result_ids:
            return
        # worker-driven pipeline — the claiming worker advances the
        # snapshot itself; do not double-handle its results.
        if snapshot.next_role:
            return

        stale = stale_result(snapshot, envelope)
        if stale == STALE_ROLE:
            last_action = snapshot.last_action or {}
            log.warning(
                "ignoring stale result",
                extra={
                    "task_id": snapshot.task_id,
                    "expected": last_action.get("role"),
                    "got": envelope.role.value,
                },
            )
            return
        if stale == SUPERSEDED:
            log.info(
                "ignoring result for superseded command",
                extra={"task_id": snapshot.task_id},
            )
            return

        try:
            payload = ResultPayload.model_validate(envelope.payload)
        except Exception as exc:  # noqa: BLE001
            log.warning("bad result payload: %s", exc)
            return
        # 15.4.5 gap 3 + ship-gate V2: missing artifacts, thin stub files and
        # empty deliveries fail the step mechanically (results.artifact_gate).
        # a verified no-change result carries no new artifacts by design
        # (HEAD already satisfies the step), so the ship gate must not read it
        # as an empty delivery.
        if envelope.role is Role.CODER and not payload.no_change:
            payload = artifact_gate(
                payload,
                self.settings.verify_min_lines,
                self.settings.verify_min_files,
            )

        snapshot.seen_result_ids.append(envelope.id)
        snapshot.seen_result_ids = snapshot.seen_result_ids[-50:]
        # (model-routing-visible): record which node:model ran this step.
        if envelope.role is not None and payload.model:
            snapshot.route[envelope.role.value] = f"{envelope.node or '?'}:{payload.model}"

        # a DONE without a diff says why in the journal, so a silent
        # "nothing changed" pass stays distinguishable from a lost result.
        event = Event(
            "result",
            ok=payload.ok,
            reason=payload.error or (f"no diff: {payload.no_change}" if payload.no_change else ""),
        )
        if payload.ok and envelope.role is not None:
            try:
                self._store_output(
                    snapshot,
                    envelope.role,
                    payload.output,
                    tool_failures=payload.tool_failures,
                )
            except UnverifiablePlan as exc:
                # Deterministic plan gate: a file-changing step without a
                # parseable criterion would pass on opinion alone. Send the
                # plan back with the exact fix instead of executing it.
                snapshot.error = str(exc)
                log.warning(
                    "plan rejected at intake",
                    extra={"task_id": snapshot.task_id, "reason": str(exc)},
                )
                event = Event("result", ok=False, reason=str(exc))
            except Exception as exc:  # noqa: BLE001
                event = Event("result", ok=False, reason=f"invalid output: {exc}")
            # An agent can ask a clarifying question instead of producing
            # output: park the task until a human answers it.
            if event.ok and snapshot.question_output(envelope.role):
                question = snapshot.question_output(envelope.role)
                event = Event("ask", reason=question, role=envelope.role)
            elif (
                event.ok
                and envelope.role is Role.PLANNER
                and snapshot.plan is not None
                and snapshot.plan.noop
            ):
                # Explicit no-op plan: the work is already done / out of scope.
                # Close the task instead of running an invented coder step.
                event = Event(
                    "noop",
                    ok=True,
                    reason=snapshot.plan.notes or "planner reported nothing to do",
                )
            if (
                envelope.role is Role.CRITIC
                and snapshot.critique is not None
                and not snapshot.critique.question
            ):
                event = Event(
                    "result",
                    ok=True,
                    approved=snapshot.critique.approved,
                )
            # Fan-out: a multi-step plan on a fanout task is split
            # into independent subtasks; the parent waits and aggregates.
            # Guard: once a parent has emitted subtasks (last_action=fanout-wait)
            # it must NOT re-fanout on later replans/critiques — that would
            # duplicate every subtask. One task fans out once.
            already_fanned_out = bool(snapshot.subtasks) or (
                isinstance(snapshot.last_action, dict)
                and snapshot.last_action.get("role") == "fanout-wait"
            )
            if (
                event.ok
                and envelope.role is Role.PLANNER
                and snapshot.fanout
                and snapshot.plan is not None
                and len(snapshot.plan.plan) >= 2
                and not already_fanned_out
            ):
                await self._record_capacity(envelope, payload, event)
                await self._fanout(snapshot)
                return
            if already_fanned_out:
                log.info(
                    "replan on already-fanned-out task; skip re-fanout",
                    extra={"task_id": snapshot.task_id},
                )
            if event.ok and event.type == "result":
                # stream the coder/critic debate as events + history so
                # the negotiation is readable live (Telegram observer) and
                # replayable via /trace or `meshctl trace`.
                await self._emit_debate(snapshot, envelope.role)

        await self._record_capacity(envelope, payload, event)
        log.info(
            "result received",
            extra={
                "task_id": snapshot.task_id,
                "role": envelope.role.value if envelope.role else None,
                "ok": event.ok,
                "approved": event.approved,
                "executed_on": envelope.node,
                # Without this the payload's failure text never reaches the
                # logs and a role error looks like a silent empty result.
                "reason": (event.reason or "")[:400],
                "worker_error": (payload.error or "")[:400],
            },
        )
        if not event.ok and envelope.role is not None:
            # 15.4.3 error-aware retry: rotate the failed role to another
            # advertised model on a model-level failure, BEFORE _apply
            # re-dispatches the retry.
            await self._maybe_rotate_model(snapshot, envelope.role, payload, event.reason)
        await self._apply(snapshot, event)
        if event.type == "ask":  # mesh-clarify: consult peers first
            await clarify.start(self.bus, self.settings, snapshot)
        if envelope.node:
            # visibility for meshctl tail: which node executed this stage
            await self.bus.emit_event(snapshot, "result.executed_on", envelope.node)

    async def _record_capacity(
        self, envelope: Envelope, payload: ResultPayload, event: Event
    ) -> None:
        """One capacity outcome for the node:model route that ran this step.

        A step is a success when the worker returned ok and the critic did not
        reject it. A clarifying question (ask) is neither, so it records nothing.
        Off unless Settings.capacity_routing is set; best effort.
        """
        if not self.settings.capacity_routing or not payload.model or event.type != "result":
            return
        route = f"{envelope.node or '?'}:{payload.model}"
        ok = event.ok and event.approved is not False
        now = time.time()
        try:
            existing = await self.bus.get_capacity(route)
            profile = existing if existing is not None else capacity.new_profile(route, now)
            await self.bus.record_capacity(
                route, capacity.record(profile, ok, now, self._capacity_policy())
            )
        except Exception:  # noqa: BLE001 - capacity bookkeeping is best effort
            log.warning("capacity record failed", extra={"route": route}, exc_info=True)

    async def _emit_debate(self, snapshot: TaskSnapshot, role: Role) -> None:
        """delegate the debate stream to the shared bus helper."""
        from .bus import emit_debate

        await emit_debate(self.bus, snapshot, role)

    def _store_output(
        self,
        snapshot: TaskSnapshot,
        role: Role,
        output: dict,
        tool_failures: list[dict] | None = None,
    ) -> None:
        if role is Role.PLANNER:
            snapshot.plan = PlannerOutput.model_validate(output)
            # the planner's allocation is structured output — parse the
            # {"model", "node"} object into the alloc claim format. Only the
            # planner holds twin 'view' permission, so only its claim counts;
            # malformed output degrades to no claim (best effort).
            claim = parse_planner_alloc(output)
            if claim is not None and twin_view_allowed(role):
                self._planner_claims[snapshot.task_id] = claim
            if getattr(self.settings, "require_plan_acceptance", True):
                offenders = unverifiable_steps(snapshot.plan.plan)
                if offenders:
                    snapshot.plan = None
                    raise UnverifiablePlan(acceptance_gate_message(offenders))
        elif role is Role.CODER:
            snapshot.code = CoderOutput.model_validate(output)
            if tool_failures:
                snapshot.code_failures = tool_failures
            if self.settings.apply_artifacts:
                written = apply_artifacts(
                    Path(self.settings.workspace_root),
                    snapshot.code.files,
                    self.settings.max_artifact_bytes,
                )
                log.info(
                    "artifacts applied",
                    extra={"task_id": snapshot.task_id, "files": written},
                )
        elif role is Role.CRITIC:
            snapshot.critique = CriticOutput.model_validate(output)

    # -- structured message tuples (docs/roadmap.md) ----------
    def _background(self, snapshot: TaskSnapshot) -> Background:
        return Background(
            task=snapshot.task,
            context=snapshot.context,
            plan=snapshot.plan,
        )

    async def _save_background(self, snapshot: TaskSnapshot) -> None:
        """Persist the shared Background next to the snapshot. Best-effort and
        duck-typed like the observation hook: a KV hiccup or a fake bus without
        the method must never break the pipeline (tuples are an add-on)."""
        save = getattr(self.bus, "save_background", None)
        if save is None:
            return
        try:
            await save(snapshot.task_id, self._background(snapshot))
        except Exception as exc:  # observers keep broad excepts
            log.warning(
                "background persist failed",
                extra={"task_id": snapshot.task_id, "error": str(exc)},
            )

    def _message_tuple(self, snapshot: TaskSnapshot, role: Role) -> MessageTuple:
        """Assemble the dispatch tuple: short imperative message, shared
        background, and the previous hop's intermediate output.

        Team handshake (agent-to-agent, not a narrow handover): on the CRITIC
        hop the *cause* of the coder run (snapshot.code_failures) rides along
        as blocker issues, so a hammer-level failure surfaces as a diagnosable
        problem instead of a bare "claimed and absent". On the CODER hop the
        critic's root-cause diagnosis is carried back as IntermediateOutput.
        diagnosis so the coder answers the real problem instead of re-running
        into the same failure.
        """
        io: IntermediateOutput | None = None
        if role is Role.CRITIC and snapshot.code is not None:
            issues = list(snapshot.code_failures or [])
            io = IntermediateOutput(
                role=Role.CODER,
                summary=snapshot.code.summary,
                files=list(snapshot.code.files),
                issues=_diagnosis_as_issues(issues),
                note=snapshot.code.note,
            )
        elif role is Role.CODER and snapshot.critique is not None:
            io = IntermediateOutput(
                role=Role.CRITIC,
                summary=snapshot.critique.summary,
                issues=list(snapshot.critique.issues),
                diagnosis=snapshot.critique.diagnosis,
            )
        messages = {
            Role.PLANNER: "Produce a plan for the task.",
            Role.CODER: "Implement the task.",
            Role.CRITIC: "Review the implementation.",
        }
        return MessageTuple(
            message=messages[role],
            background=self._background(snapshot),
            intermediate_output=io,
        )

    async def _suggest_model(self, snapshot: TaskSnapshot, role: str, error_text: str) -> None:
        """P2 item 9: suggest a known-good alternative on the failure card.

        When a task fails terminally on a model-level failure, look up the
        live roster for other models advertised for the failing role, skip
        retired ones, rank candidates by reputation approvals, and record the
        best pick as a ``model.suggest`` history entry (the Telegram failure
        card surfaces it). Advisory only: routing is never touched here."""
        kind = classify_failure(error_text)
        if kind not in MODEL_LEVEL_KINDS or not role:
            return
        route = snapshot.route or {}
        failed = str(route.get(role, "")).split(":")[-1]
        try:
            nodes = await self.bus.list_nodes()
            reps = await self.bus.list_reputation()
        except Exception:  # noqa: BLE001 - suggestion is best effort
            return
        rep = {r.model: r for r in reps}
        candidates: list[str] = []
        for node in nodes:
            if node.paused or not node.healthy or role not in node.roles:
                continue
            for model in node.models:
                info = rep.get(model)
                if model == failed or model in candidates or (info is not None and info.retired):
                    continue
                candidates.append(model)
        if not candidates:
            snapshot.record("model.suggest", f"{role}: none (was {failed or 'unknown'}, {kind})")
            return
        candidates.sort(key=lambda m: rep[m].approvals if m in rep else 0, reverse=True)
        pick = candidates[0]
        if self.settings.capacity_routing:
            try:
                pick = await self._capacity_model(role, exclude=failed) or pick
            except Exception:  # noqa: BLE001 - the suggestion stays advisory
                log.debug("capacity suggestion failed", exc_info=True)
        snapshot.record("model.suggest", f"{role}: {pick} ({kind})")
        log.info(
            "model suggestion recorded",
            extra={"task_id": snapshot.task_id, "role": role, "failed": failed, "suggest": pick},
        )

    # -- transitions -------------------------------------------------------
    async def _maybe_rotate_model(
        self,
        snapshot: TaskSnapshot,
        role: Role,
        payload: ResultPayload,
        error_reason: str,
    ) -> None:
        """15.4.3 error-aware retry: rotate a failed role's model.

        A model-level failure (timeout / 5xx / invalid output) must not
        re-pick the same broken model. Picks the first other advertised
        model for the role from the live roster and stamps it into
        ``snapshot.model_overrides[role]``; the dispatch payload prefers it
        over the task-wide override. Best-effort: roster unavailability or
        no alternative simply keeps the normal retry path.
        """
        if not self.settings.model_rotate_on_fail:
            return
        if snapshot.attempt >= self.settings.max_attempts:
            return  # no retry will happen
        kind = classify_failure(error_reason or payload.error)
        if kind not in MODEL_LEVEL_KINDS:
            return
        existing = snapshot.model_overrides.get(role.value) or snapshot.model_override
        selected = (
            self.settings.capacity_routing
            and role.value in snapshot.selected_roles
            and not snapshot.model_override
        )
        if existing and not selected:
            return  # a human/intent override wins; never second-guess it
        failed = payload.model or (snapshot.route.get(role.value, "").split(":")[-1] or "")
        try:
            nodes = await self.bus.list_nodes()
            reps = await self.bus.list_reputation()
        except Exception:  # noqa: BLE001 - rotation is best effort
            return
        rep = {r.model: r for r in reps}
        candidates: list[str] = []
        for node in nodes:
            if node.paused or not node.healthy or role.value not in node.roles:
                continue
            for model in node.models:
                info = rep.get(model)
                if model == failed or model in candidates:
                    continue
                if info is not None and info.retired:
                    continue
                candidates.append(model)
        # Baustein 2: resource-aware gate. When enabled and a serving twin is
        # live, drop models no fresh node loads (or that can't fit in free
        # VRAM). Backward-compatible: no allocator yet / no fresh health ->
        # nothing blocked, pure roster behaviour.
        # Baustein 3: snapshot the roster candidates *before* the gate. If the
        # gate later empties the list, we ENSURE the best of these so a live
        # node twin gets booted for the next rotation to pick up.
        pre_gate = candidates[:]
        if self.settings.model_rotate_serve_aware:
            alloc = getattr(self, "_allocator", None)
            if alloc is not None:
                candidates = [m for m in candidates if alloc.serving_ok(m)]
        if not candidates:
            snapshot.record(
                "model.rotate",
                f"no alternative for {role.value} (was {failed or 'unknown'}, {kind})",
            )
            # Baustein 3: the gate left nothing servable here, but
            # roster alternatives exist. Ask a ModelManager (via its llauncher
            # MCP) to boot the best-ranked of them on some node, so the next
            # rotation finds a serving twin. Failsoft: missing intent channel
            # or any publish error only drops the demand — never the retry.
            if self.settings.model_rotate_ensure_on_stall and pre_gate:
                ensure = max(
                    pre_gate,
                    key=lambda m: rep[m].approvals if m in rep else 0,
                )
                intent = ModelIntent(op=ModelIntentOp.ENSURE, model=ensure)
                publish = getattr(self.bus, "publish_model_intent", None)
                if publish is not None:
                    try:
                        await publish(intent)
                        snapshot.record(
                            "model.ensure",
                            f"ENSURE {ensure} for {role.value} (gate stalled)",
                        )
                    except Exception:  # noqa: BLE001 - intents must never crash
                        log.warning("model.rotate ENSURE %s failed (non-fatal)", ensure)
            return
        # Evidence-aware pick: rank by reputation approvals, not first-in-roster.
        # Mirrors _suggest_model so the rotation applies the same reputation/SIM
        # signal the advisory card suggests, instead of blindly taking the first
        # other advertised model.
        candidates.sort(key=lambda m: rep[m].approvals if m in rep else 0, reverse=True)
        pick = candidates[0]
        if self.settings.capacity_routing:
            try:
                pick = await self._capacity_model(role.value, exclude=failed)
            except Exception:  # noqa: BLE001 - rotation is best effort
                log.debug("capacity rotation failed", exc_info=True)
                pick = None
        if pick is None:
            snapshot.record(
                "model.rotate",
                f"no alternative for {role.value} (was {failed or 'unknown'}, {kind})",
            )
            return
        snapshot.model_overrides[role.value] = pick
        if role.value in snapshot.selected_roles:
            snapshot.selected_roles.remove(role.value)
        snapshot.record(
            "model.rotate",
            f"{role.value}: {failed or 'unknown'} -> {pick} ({kind})",
        )
        log.info(
            "model rotated after %s failure",
            kind,
            extra={"task_id": snapshot.task_id, "role": role.value, "from": failed, "to": pick},
        )

    # -- capacity-driven model choice ---------------------------------------
    def _capacity_policy(self) -> capacity.Policy:
        """Lifecycle thresholds for this process.

        ``capacity.Policy.from_settings`` reads the ``capacity_*`` settings;
        with capacity routing off the module defaults apply unchanged, so a
        deploy that never opts in sees identical numbers.
        """
        if not self.settings.capacity_routing:
            return capacity.DEFAULT_POLICY
        return capacity.Policy.from_settings(self.settings)

    async def _capacity_model(
        self, role: str, *, exclude: str = "", proven_only: bool = False
    ) -> str | None:
        """Model name picked by capacity.choose_route over the role's routes.

        Routes are the models a healthy (not paused) node advertises for the
        role, minus the excluded model and retired models. With proven_only,
        a pick is made only when some route is already proven or degraded.
        Raises on bus errors; callers keep their default then.
        """
        nodes = await self.bus.list_nodes()
        retired = {rep.model for rep in await self.bus.list_reputation() if rep.retired}
        routes: list[str] = []
        for node in nodes:
            if node.paused or not node.healthy or role not in node.roles:
                continue
            for model in node.models:
                route = f"{node.node_id}:{model}"
                if model != exclude and model not in retired and route not in routes:
                    routes.append(route)
        if not routes:
            return None
        profiles = {p.route: p for p in await self.bus.list_capacity()}
        now = time.time()
        policy = self._capacity_policy()
        if proven_only:
            weighted = [
                r
                for r in routes
                if r in profiles
                and capacity.in_roster(capacity.current(profiles[r], now, policy))
            ]
            if not weighted:
                return None
        steps, timeout_s = _role_budget(self.settings, role)
        prior = routing.role_prior(
            steps,
            timeout_s,
            steps_per_unit=self.settings.routing_prior_steps_per_unit,
            timeout_unit_s=self.settings.routing_prior_timeout_unit_s,
        )
        route, _kind = routing.select_route(
            profiles, routes, now, _route_rng(), prior=prior, policy=policy
        )
        return route.partition(":")[2] if route else None

    async def _select_model(self, snapshot: TaskSnapshot, role: Role) -> None:
        """stamp a capacity-chosen model for the role before dispatch.

        Skipped when something already pins the role (a human override, a
        rotation or an earlier selection) or the task requires a model. Only a
        proven or degraded route leads: until one exists the role keeps its
        default model, and candidates still reach traffic through the probation
        share of choose_route.
        """
        if snapshot.model_override or snapshot.model_overrides.get(role.value):
            return
        if snapshot.needs is not None and snapshot.needs.model:
            return
        try:
            model = await self._capacity_model(role.value, proven_only=True)
        except Exception:  # noqa: BLE001 - selection is best effort
            log.debug("capacity selection failed for %s", role.value, exc_info=True)
            return
        if model is None:
            return
        snapshot.model_overrides[role.value] = model
        snapshot.selected_roles.append(role.value)
        snapshot.record("model.select", f"{role.value}: {model} (capacity)")

    async def _route_budget_for_role(self, role: Role, model: str) -> routing.RouteBudget | None:
        """Per-route step/timeout budget for the stamped model.

        The route's own successful runs set the budget (high end); without a
        profile the per-role cold-start budget is returned. Best effort: any
        bus hiccup leaves the caller on the role default.
        """
        try:
            profiles = {p.route: p for p in await self.bus.list_capacity()}
        except Exception:  # noqa: BLE001 - budget is best effort
            return None
        now = time.time()
        matches = [p for route, p in profiles.items() if route.partition(":")[2] == model]
        if not matches:
            return None
        # A model may run on several nodes; use the richest evidence.
        best = max(matches, key=lambda p: p.trials)
        steps, timeout_s = _role_budget(self.settings, role.value)
        return routing.route_budget(
            best,
            now,
            role_steps=steps,
            role_timeout_s=timeout_s,
            policy=self._capacity_policy(),
        )

    async def _apply(self, snapshot: TaskSnapshot, event: Event) -> None:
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
        # the attempt counter advances below.
        journal.note_failure(snapshot, event, result, event.role)

        changed = (
            result.state is not snapshot.state
            or bool(result.actions)
            or result.attempt_delta
            or result.attempt_reset
            or result.revision_delta
        )
        if not changed:
            return

        snapshot.state = result.state
        snapshot.attempt = 0 if result.attempt_reset else snapshot.attempt + result.attempt_delta
        snapshot.revisions += result.revision_delta
        snapshot.record(event.type, event.reason)
        if event.type in ("result", "failure", "timeout") and not event.ok:
            snapshot.error = event.reason or snapshot.error
        elif event.type == "result" and event.ok:
            snapshot.error = None
        if event.reason and result.state is TaskState.FAILED:
            snapshot.error = event.reason

        if result.state is TaskState.FAILED and event.reason:
            # P2 item 9: attach the alternative-model suggestion to the
            # snapshot BEFORE it is stored, so the failure card carries it.
            await self._suggest_model(
                snapshot,
                event.role.value
                if event.role
                else (list(snapshot.route or {})[-1] if snapshot.route else ""),
                event.reason,
            )

        await self.bus.put_snapshot(snapshot)
        await self.bus.emit_event(
            snapshot,
            f"state.{result.state.value.lower()}",
            event.reason,
        )
        log.info(
            "transition",
            extra={
                "task_id": snapshot.task_id,
                "state": result.state.value,
                "event": event.type,
                "revisions": snapshot.revisions,
                "attempt": snapshot.attempt,
            },
        )

        # 15.4.5: the activity gate decides the outcome before anything is
        # deposited, so a DONE it refuses is recorded as FAILED everywhere.
        gate_block = ""
        if self.settings.done_requires_activity and any(a.type == "finish" for a in result.actions):
            gate_block = done_block_reason(snapshot) or ""
        if gate_block:
            snapshot.state = TaskState.FAILED
            snapshot.record("task.failed", gate_block)
            snapshot.error = gate_block

        # 14.13 step 1: deposit an observation for every terminal transition
        # into the experience graph. Duck-typed + best effort: a broken
        # observation store must never fail the task lifecycle itself.
        if result.state in TERMINAL_STATES and getattr(self, "_allocator", None) is not None:
            self._allocator.release(snapshot.task_id)
            self._planner_claims.pop(snapshot.task_id, None)

        if result.state in TERMINAL_STATES and hasattr(self.bus, "deposit_observation"):
            await self._deposit_observation(snapshot)

        if result.state in TERMINAL_STATES and hasattr(self.bus, "deposit_pheromone"):
            await self._deposit_pheromone(snapshot)

        for action in result.actions:
            await self._run_action(snapshot, action, event, gate_block)

        if result.state is TaskState.REVISE:
            # 14.15.10: a failed verify is a failed edge - re-select so
            # pheromone never re-picks the strategy that just failed.
            await self._select_strategy(snapshot, failed_edge=snapshot.routing_edge)
            await self._apply(snapshot, Event("start"))

    async def _run_action(
        self, snapshot: TaskSnapshot, action: Action, event: Event, gate_block: str
    ) -> None:
        if action.type == "dispatch" and action.role is not None:
            await self._dispatch(snapshot, action.role)
        elif action.type == "finish":
            await self._finish_task(snapshot, gate_block)
        elif action.type == "escalate":
            await self._escalate_task(snapshot, action.reason)
        elif action.type == "cancel":
            snapshot.record("task.cancelled", action.reason)
            await self.bus.put_snapshot(snapshot)
            await self.bus.emit_event(snapshot, "task.cancelled", action.reason)
        elif action.type == "park":
            await self._park_task(snapshot, action.reason, event)
        elif action.type == "ask":
            await self._ask_task(snapshot, action)

    async def _finish_task(self, snapshot: TaskSnapshot, gate_block: str) -> None:
        if gate_block:
            await self.bus.put_snapshot(snapshot)
            await self.bus.emit_event(snapshot, "task.failed", gate_block)
            return
        snapshot.record("task.done")
        await self.bus.put_snapshot(snapshot)
        await self.bus.emit_event(snapshot, "task.done", "workflow complete")

    async def _escalate_task(self, snapshot: TaskSnapshot, reason: str) -> None:
        snapshot.record("task.failed", reason)
        await self.bus.put_snapshot(snapshot)
        await self.bus.emit_event(snapshot, "task.failed", reason)
        await self.bus.dead_letter(
            Envelope(
                task_id=snapshot.task_id,
                trace_id=snapshot.trace_id,
                kind="event",
                node=self.settings.node_name,
                payload={"reason": reason, "task": snapshot.task},
            ),
            reason,
        )

    async def _park_task(self, snapshot: TaskSnapshot, reason: str, event: Event) -> None:
        # approval gate: park at CRITIQUE for a human decision.
        snapshot.needs_human = True
        snapshot.record("task.parked", reason)
        await self.bus.put_snapshot(snapshot)
        verdict = "approved" if event.approved else "rejected"
        summary = snapshot.critique.summary if snapshot.critique else ""
        await self.bus.emit_event(
            snapshot,
            "task.parked",
            f"critic {verdict}; {reason} — /approve or /reject {snapshot.task_id} | {summary}",
        )

    async def _ask_task(self, snapshot: TaskSnapshot, action: Action) -> None:
        # Agent asked a clarifying question: surface it to the human.
        snapshot.question = action.reason
        snapshot.question_role = action.role
        # Numbered options (if the agent gave any) ride along so the
        # Telegram card renders buttons 1..N plus a free-text escape.
        snapshot.options = list(action.options)
        snapshot.record("task.question", action.reason)
        await self.bus.put_snapshot(snapshot)
        options_txt = ""
        if action.options:
            options_txt = " | options: " + "; ".join(
                f"{i + 1}) {opt}" for i, opt in enumerate(action.options)
            )
        await self.bus.emit_event(
            snapshot,
            "task.question",
            f"question: {action.reason}{options_txt} — /answer {snapshot.task_id} <text>",
        )

    async def _select_strategy(self, snapshot: TaskSnapshot, failed_edge: str = "") -> None:
        """14.15.10 selection consumption: pick the strategy edge.

        Reads the live pheromone field and runs route_strategy under the
        escalation floor: pheromone may only raise the choice above the
        floor, never re-pick the edge that just failed. Best effort — an
        unavailable bucket leaves the default chain head in place.

        The key must be the same task class the deposit writes, otherwise
        reading and writing never meet and every cell stays at n=1.
        """
        if not self.settings.pheromone_select:
            return
        from .taskclass import task_class
        try:
            entries = await self.bus.pheromone_entries()
        except Exception:  # noqa: BLE001 - selection is best effort
            return
        edge = route_strategy(
            entries,
            task_class(snapshot.task),
            failed_edge=failed_edge or None,
            weak_planner=self.settings.pheromone_weak_planner,
        )
        if edge == snapshot.routing_edge:
            return
        snapshot.routing_edge = edge
        snapshot.record("route.strategy", edge)

    async def _deposit_pheromone(self, snapshot: TaskSnapshot) -> None:
        """14.15.10: fold the terminal outcome into the pheromone field.

        Live tasks run the fixed pipeline, so they deposit on the single
        LIVE_EDGE; the accumulated tau per task type is what later strategy
        selection reads. An unsure marker in the error or critique summary
        is folded as a weak "unsure" deposit on the edge that actually ran —
        never re-labelled onto another edge. Best effort, never raising,
        like observations.
        """
        from .pheromone import LIVE_EDGE, unsure_signal
        from .taskclass import task_class

        try:
            outcome = "success" if snapshot.state.value.lower() == "done" else "failure"
            # Selection consumption (14.15.10): deposit on the edge the task
            # actually ran; LIVE_EDGE only when selection never picked one.
            edge = getattr(snapshot, "routing_edge", "") or LIVE_EDGE
            critique = getattr(snapshot, "critique", None)
            critique_summary = critique.summary if critique else ""
            if unsure_signal(getattr(snapshot, "error", None), critique_summary):
                outcome = "unsure"
                # Keep the edge the task really ran on. Relabelling an unsure
                # outcome onto SELF_REFLECT_EDGE credited edge B for transient
                # failures that happened on A/C/mesh.
            await self.bus.deposit_pheromone(task_class(snapshot.task), edge, outcome)
        except Exception:  # noqa: BLE001 - side channel, never fail the task
            log.debug("pheromone deposit failed for %s", snapshot.task_id)

    async def _deposit_observation(self, snapshot: TaskSnapshot) -> None:
        """14.13 step 1: write the terminal snapshot into mesh.observations.

        Never raises: observation is a side channel; a KV failure here must
        not corrupt the already-applied task transition.
        """
        observation = observation_from_snapshot(snapshot)
        if observation is None:
            return
        try:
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
        """15.3 item 5: fold a terminal observation into the experience store.

        File-backed, never raises into the pipeline (caller catches). The
        store is a side channel: a write failure costs one bullet, nothing
        else.
        """
        from .experience_store import record_observation_locked

        record_observation_locked(self.settings.experience_store_path, observation)

    def _coder_acceptance(self, snapshot: TaskSnapshot) -> str:
        """Return the plan's acceptance criteria, never gate evidence.

        ``snapshot.acceptance`` is overwritten by ``_acceptance_gate`` with
        the ``[PASS]/[FAIL]`` evidence report. Sending that back to the coder
        as criteria makes ``acceptance_gate`` return None, so a retry on a
        clean tree can never be proven complete. The plan steps hold the
        contract the planner promised.
        """
        criteria: list[str] = []
        if snapshot.plan is not None:
            for step in snapshot.plan.plan or []:
                for criterion in step.acceptance or []:
                    text = criterion.render()
                    if text not in criteria:
                        criteria.append(text)
        if not criteria:
            for criterion in snapshot.acceptance_criteria or []:
                text = criterion.render()
                if text not in criteria:
                    criteria.append(text)
        return "\n".join(criteria)

    async def _dispatch(self, snapshot: TaskSnapshot, role: Role) -> None:
        timeout_s = self.settings.timeout_for(role)
        route_budget = None
        if self.settings.capacity_routing:
            await self._select_model(snapshot, role)
            # Per-route step/timeout budget from the capacity profile.
            stamped = snapshot.model_overrides.get(role.value) or snapshot.model_override
            if stamped:
                route_budget = await self._route_budget_for_role(role, stamped)
            if route_budget is not None:
                timeout_s = route_budget.timeout_s
        # best-effort planner allocation — the planner's structured
        # output claim (parsed at intake) wins when present; otherwise fall
        # back to mesh.alloc.request. The claim keeps the {"model", "node"}
        # | None format the worker alloc gate consumes.
        alloc: dict | None = self._planner_claims.get(snapshot.task_id)
        if alloc is None:
            try:
                model = (
                    snapshot.model_overrides.get(role.value)
                    or snapshot.model_override
                    or snapshot.needs.model
                )
                if model and snapshot.needs is not None and snapshot.needs.model:
                    alloc = await self._alloc_for(model, snapshot.task_id)
            except Exception:  # noqa: BLE001 - allocation is best effort
                log.debug("alloc for %s failed", role.value, exc_info=True)
        command = Envelope(
            task_id=snapshot.task_id,
            trace_id=snapshot.trace_id,
            kind="command",
            role=role,
            node=self.settings.node_name,
            state=snapshot.state,
            attempt=snapshot.attempt,
            timeout_ms=timeout_s * 1000,
            payload={
                "task": snapshot.task,
                "context": snapshot.context,
                "plan": snapshot.plan.model_dump() if snapshot.plan else None,
                "code": snapshot.code.model_dump() if snapshot.code else None,
                "critique": snapshot.critique.model_dump() if snapshot.critique else None,
                "revisions": snapshot.revisions,
                "last_error": snapshot.error,
                "workspace_root": str(self.settings.workspace_root),
                # 15.4.3 workspace continuity: on retries, tell the role what
                # the shared workspace already contains (prior attempts may
                # have left usable state — a venv, binaries, artifacts).
                "workspace_state": (
                    workspace_listing(Path(self.settings.workspace_root))
                    if snapshot.attempt > 1
                    else None
                ),
                "role": role.value,
                "prefer_node": snapshot.prefer_node,
                "harness": snapshot.harness,
                "changes": snapshot.changes,
                "acceptance": (
                    self._coder_acceptance(snapshot)
                    if role is Role.CODER
                    else snapshot.acceptance
                ),
                # 15.4.3: a rotated role model (error-aware retry) wins over
                # the task-wide override for THIS role only.
                "model_override": (
                    snapshot.model_overrides.get(role.value) or snapshot.model_override
                ),
                # P4 slice 2: mesh code fingerprint — stale workers refuse.
                "mesh_version": code_version(),
                # 14.15.10: strategy edge chosen from the pheromone field
                # ("") = orchestrator never selected / selection disabled).
                "strategy": snapshot.routing_edge,
                # 15.4.3: compact per-attempt checkpoint notes.
                "attempt_journal": snapshot.attempt_journal,
                # planner allocation claim ({"model", "node"} | None).
                "alloc": alloc,
                # per-route step/timeout budget (None = role default).
                "route_budget": asdict(route_budget) if route_budget else None,
            },
        )
        if self.settings.tuple_prompts:
            command.payload["message_tuple"] = self._message_tuple(snapshot, role).model_dump()
        snapshot.last_action = {
            "command_id": command.id,
            "role": role.value,
            "at": now_iso(),
            "at_epoch": time.time(),
            "timeout_s": timeout_s,
        }
        await self.bus.put_snapshot(snapshot)
        await self.bus.publish_envelope(SUBJECT_CMD.format(role=role.value), command)
        await self.bus.emit_event(snapshot, "dispatch", f"{role.value} command {command.id}")

    # -- planner allocation client ---------------------------------------

    async def _alloc_for(self, model: str, task_id: str) -> dict | None:
        """Ask the allocator for a node for `model`; returns {model, node}."""
        assert self.bus.nc is not None
        response = await self.bus.nc.request(
            SUBJECT_ALLOC,
            json.dumps({"model": model, "task_id": task_id}).encode(),
            timeout=5,
        )
        result = json.loads(response.data) or {}
        if result.get("ok") and result.get("node"):
            return {"model": model, "node": result["node"]}
        return None

    # -- fan-out (hive run_worker shape) -------------------------------
    async def _fanout(self, snapshot: TaskSnapshot) -> None:
        """Emit plan steps as independent subtasks on mesh.task.submit.

        Where a step declares ``depends_on`` (step ids that must finish
        first), only the steps whose dependencies are already satisfied are
        emitted here; the rest are emitted by ``_check_one_fanout`` as their
        dependencies reach DONE. This dependency gate fixes the
        fanout-before-code race: a test/gate step no longer starts before the
        coder step that produces its artefact, so it cannot ask for paths the
        producing step has not created yet.
        """
        assert self.bus.nc is not None
        assert snapshot.plan is not None  # caller guarantees this
        # Two steps that write the same file must not run in the same wave:
        # each subtask merges its own worktree branch, so the later merge
        # would silently drop the earlier change. The planner already names
        # the files per step, so the overlap is ordered here instead of lost.
        added = order_overlapping_steps(snapshot.plan.plan)
        if added:
            ordered = ", ".join(f"{a}->{b}" for a, b in added)
            snapshot.record("task.fanout_order", f"serialised overlapping writes: {ordered}")
            log.info(
                "fanout ordered overlapping steps",
                extra={"task_id": snapshot.task_id, "edges": ordered},
            )
        if not await self._plan_is_valid_dag(snapshot, snapshot.plan.plan):
            return  # parent already failed by _plan_is_valid_dag
        await self._fanout_emit_ready(snapshot)
        if not snapshot.plan.plan:
            # empty plan defensive fallback (validator normally rejects this)
            await self._apply(snapshot, Event("result", ok=True))
            return
        await self._park_fanout(snapshot)

    async def _park_fanout(self, snapshot: TaskSnapshot) -> None:
        """Park a fanout parent; later waves are emitted by _check_one_fanout.

        The park carries ``at_epoch`` + ``fanout_wait_s``: aggregation normally
        concludes it, but a subtask that never finishes must not pin the parent
        forever, so the timeout reaper fails it with a reason instead.
        """
        snapshot.self_assign = True  # parent parks in CODING, waits for subtasks
        snapshot.last_action = {
            "role": "fanout-wait",
            "at_epoch": time.time(),
            "timeout_s": float(self.settings.fanout_wait_s),
        }
        snapshot.record("task.fanout", f"{len(snapshot.subtasks)} subtasks")
        await self.bus.put_snapshot(snapshot)
        await self.bus.emit_event(
            snapshot, "task.fanout", f"{len(snapshot.subtasks)} subtasks emitted"
        )
        log.info(
            "fanout",
            extra={"task_id": snapshot.task_id, "subtasks": len(snapshot.subtasks)},
        )

    async def _fanout_emit_ready(self, snapshot: TaskSnapshot) -> list[str]:
        """Emit every plan step whose depends_on are all satisfied (idempotent).

        A step is ready only when every id in its ``depends_on`` has already
        been emitted AND reached DONE. Steps that wait on in-flight/prerequisite
        steps are skipped; a prerequisite that terminal'd as FAILED/CANCELLED
        fails the whole parent instead of letting it hang forever. Returns the
        newly emitted subtask ids.
        """
        assert self.bus.nc is not None
        plan = snapshot.plan
        if plan is None:
            return []
        emitted: list[str] = []
        emitted_step_ids = {sid for sid in snapshot.subtasks.values()}
        for step in plan.plan:
            if step.id in emitted_step_ids:
                continue  # already emitted (previous wave)
            verdict = await self._dep_verdict(snapshot, step)
            if verdict == "failed":
                await self._fail_depend(snapshot, f"step {step.id}: an earlier prerequisite failed")
                return []
            if verdict != "ready":
                continue  # wait for prerequisites
            sub_id = await self._emit_step(snapshot, step)
            if sub_id:
                emitted.append(sub_id)
                emitted_step_ids.add(step.id)
        return emitted

    async def _dep_verdict(self, snapshot: TaskSnapshot, step: PlanStep) -> str:
        """ready | wait | failed — whether step's depends_on are all met."""
        for dep in step.depends_on:
            dep_subs = [sid for sid, sid_step in snapshot.subtasks.items() if sid_step == dep]
            if not dep_subs:
                return "wait"  # dependency not emitted yet
            dep_states: list[TaskState] = []
            for sid in dep_subs:
                sub = await self.bus.get_snapshot(sid)
                dep_states.append(sub.state if sub is not None else TaskState.FAILED)
            if any(s not in TERMINAL_STATES for s in dep_states):
                return "wait"  # dependency still running
            if any(s is not TaskState.DONE for s in dep_states):
                return "failed"  # prerequisite terminal as FAILED/CANCELLED
        return "ready"

    async def _emit_step(self, snapshot: TaskSnapshot, step: PlanStep) -> str | None:
        """Submit one plan step and link its subtask back to the parent."""
        assert self.bus.nc is not None
        submission = TaskSubmission(
            task=step.description or f"step {step.id}",
            context=f"fanout parent={snapshot.task_id} step={step.id}: {snapshot.task[:120]}",
            depth=snapshot.depth + 1,
            claimable=snapshot.claimable,
            # Declared by the planner: a step that names no writable file is
            # read-only and must not open/merge a worktree. Its acceptance
            # criteria travel with it so the coder and the ship gate see the
            # same contract the plan promised.
            changes=step.changes,
            acceptance=step.acceptance,
        )
        try:
            response = await self.bus.nc.request(
                SUBJECT_SUBMIT_NODE.format(node=snapshot.origin_node or self.settings.node_name),
                submission.model_dump_json().encode(),
                timeout=10,
            )
            sub_id = (json.loads(response.data) or {}).get("task_id")
        except Exception:  # noqa: BLE001 - skip this step, keep fanning out
            log.exception("fanout submit failed for step %s", step.id)
            return None
        if not sub_id:
            return None
        snapshot.subtasks[sub_id] = step.id
        sub = await self.bus.get_snapshot(sub_id)
        if sub is not None:
            sub.parent_task_id = snapshot.task_id
            await self.bus.put_snapshot(sub)
        return sub_id

    async def _plan_is_valid_dag(self, snapshot: TaskSnapshot, steps: list[PlanStep]) -> bool:
        """Validate fanout plan DAG: depends_on refs exist and no cycles."""
        ids = {s.id for s in steps}
        for s in steps:
            for d in s.depends_on:
                if d not in ids:
                    await self._fail_depend(snapshot, f"step {s.id} depends_on unknown step {d!r}")
                    return False
        indeg = {s.id: 0 for s in steps}
        adj: dict[str, list[str]] = {s.id: [] for s in steps}
        for s in steps:
            for d in s.depends_on:
                adj[d].append(s.id)
                indeg[s.id] += 1
        queue = [sid for sid, deg in indeg.items() if deg == 0]
        seen = 0
        while queue:
            sid = queue.pop()
            seen += 1
            for nxt in adj[sid]:
                indeg[nxt] -= 1
                if indeg[nxt] == 0:
                    queue.append(nxt)
        if seen != len(ids):
            await self._fail_depend(snapshot, "plan dependency cycle detected in fanout steps")
            return False
        return True

    async def _fail_depend(self, snapshot: TaskSnapshot, reason: str) -> None:
        """Fail a fanout parent whose plan/gate cannot proceed (no subtasks yet)."""
        snapshot.state = TaskState.FAILED
        snapshot.error = reason
        snapshot.record("task.failed", reason)
        await self.bus.put_snapshot(snapshot)
        await self.bus.emit_event(snapshot, "task.failed", reason)
        await self.bus.dead_letter(
            Envelope(
                task_id=snapshot.task_id,
                trace_id=snapshot.trace_id,
                kind=Kind.EVENT,
                node=self.settings.node_name,
                payload={"reason": reason, "task": snapshot.task},
            ),
            reason,
        )
        log.warning("fanout dependency gate failed", extra={"task_id": snapshot.task_id})

    async def _check_fanouts(self) -> None:
        """Aggregate fan-out parents whose subtasks have all gone terminal."""
        for snapshot in await self.bus.list_tasks():
            try:
                await self._check_one_fanout(snapshot)
            except Exception:  # noqa: BLE001 - one parent must not stop the others
                log.exception("fanout aggregation failed", extra={"task_id": snapshot.task_id})

    async def _check_one_fanout(self, snapshot: TaskSnapshot) -> None:
        if not self._owns(snapshot):
            return
        if snapshot.state in TERMINAL_STATES or not snapshot.subtasks:
            return
        action = snapshot.last_action or {}
        if (
            action.get("role") == "fanout-wait"
            and "at_epoch" not in action
            and not snapshot.claimable
        ):
            # Legacy park from before fanout_wait_s: stamp a deadline now so the
            # timeout reaper can fail it instead of waiting forever.
            snapshot.last_action = {
                **action,
                "at_epoch": time.time(),
                "timeout_s": float(self.settings.fanout_wait_s),
            }
            await self.bus.put_snapshot(snapshot)
        # Emit any plan steps whose depends_on became satisfied since the last
        # sweep (fanout-before-code gate): a gated step starts only once its
        # prerequisite coder step reached DONE.
        await self._fanout_emit_ready(snapshot)
        # Only conclude when every plan step has been emitted.
        if snapshot.plan is not None:
            emitted = {step_id for step_id in snapshot.subtasks.values()}
            planned = {step.id for step in snapshot.plan.plan}
            if emitted != planned:
                return
        states: list[TaskState] = []
        for sub_id in snapshot.subtasks:
            sub = await self.bus.get_snapshot(sub_id)
            states.append(sub.state if sub is not None else TaskState.FAILED)
        if not all(s in TERMINAL_STATES for s in states):
            return
        if any(s in (TaskState.FAILED, TaskState.CANCELLED) for s in states):
            reason = "fanout: a subtask failed or was cancelled"
            snapshot.state = TaskState.FAILED
            snapshot.error = reason
            snapshot.record("task.failed", reason)
            await self.bus.put_snapshot(snapshot)
            await self.bus.emit_event(snapshot, "task.failed", reason)
            await self.bus.dead_letter(
                Envelope(
                    task_id=snapshot.task_id,
                    trace_id=snapshot.trace_id,
                    kind=Kind.EVENT,
                    node=self.settings.node_name,
                    payload={"reason": reason, "task": snapshot.task},
                ),
                reason,
            )
            log.warning("fanout failed", extra={"task_id": snapshot.task_id})
        else:
            snapshot.state = TaskState.DONE
            snapshot.record("task.done", "fanout complete")
            await self.bus.put_snapshot(snapshot)
            await self.bus.emit_event(snapshot, "task.done", "fanout complete")
            log.info("fanout done", extra={"task_id": snapshot.task_id})

    # -- timers / recovery -------------------------------------------------
    async def _release_dependents(self) -> None:
        """Cross-task ordering: release parked dependents, fail blocked ones.

        A submission with ``depends_on`` is stored in RECEIVED with
        ``waiting_on`` set and is neither claimable nor dispatched. This sweep
        (every 5 s) releases it as soon as every prerequisite is DONE, and
        fails it as soon as one prerequisite failed or was cancelled — so a
        dependent never runs against a tree that lacks its prerequisite's
        output, and never silently burns attempts waiting.
        """
        for snapshot in await self.bus.list_tasks():
            if not snapshot.waiting_on or snapshot.state is not TaskState.RECEIVED:
                continue
            if not self._owns(snapshot):
                continue
            states: list[TaskState | None] = []
            for dep_id in snapshot.waiting_on:
                dep = await self.bus.get_snapshot(dep_id)
                states.append(None if dep is None else dep.state)
            if any(state is None for state in states):
                continue  # replica lag: keep waiting rather than guess
            dead = [
                dep_id
                for dep_id, state in zip(snapshot.waiting_on, states, strict=True)
                if state in (TaskState.FAILED, TaskState.CANCELLED)
            ]
            if dead:
                await self._fail_depend(
                    snapshot, "blocked by dependency " + ", ".join(dead)
                )
                continue
            if not all(state is TaskState.DONE for state in states):
                continue
            snapshot.waiting_on = []
            snapshot.claimable = snapshot.release_claimable
            snapshot.next_role = (
                "planner" if snapshot.claimable and self.settings.self_pipeline else ""
            )
            snapshot.record("task.released", "prerequisites done")
            await self.bus.put_snapshot(snapshot)
            await self.bus.emit_event(snapshot, "task.released", "prerequisites done")
            if snapshot.claimable:
                await self.bus.emit_event(snapshot, "task.claimable", "waiting for claim")
            else:
                await self._select_strategy(snapshot)
                await self._apply(snapshot, Event("start"))

    async def _timeout_loop(self) -> None:
        while not self._stop.is_set():
            await asyncio.sleep(5)
            # Each pass is isolated: a failure in one must not skip the others.
            for name, reaper in (
                ("timeout reaper", self._reap_timeouts),
                ("stale claim reaper", self._reap_stale_claims),
                ("orphan reaper", self._reap_orphans),
                ("fanout aggregation", self._check_fanouts),
                ("claim dispatch", self._dispatch_claimed),
                ("clarify sweep", self._sweep_clarify),
                ("workflow_state prune", self._sweep_workflow_state),
                ("dependency release", self._release_dependents),
            ):
                try:
                    await reaper()
                except Exception:  # noqa: BLE001
                    log.exception("%s failed", name)

    async def _reap_timeouts(self) -> None:
        snapshots = await self.bus.list_tasks()
        now = time.time()
        for snapshot in snapshots:
            try:
                if not self._owns(snapshot):
                    continue
                if snapshot.state in TERMINAL_STATES:
                    continue
                last = snapshot.last_action
                if last and "at_epoch" in last:
                    limit = float(last.get("timeout_s", 60)) + self.settings.orchestrator_grace_s
                    at_epoch = float(last["at_epoch"])
                    role_name = last.get("role")
                else:
                    # A claim without a dispatch record never reaches the check
                    # below: the task sits in CODING/CRITIQUE until the much
                    # longer claim TTL expires (hours when timeouts are large).
                    # The worker's own timeout, measured from the claim, is the
                    # only deadline we can still bound — use it.
                    if not snapshot.claimed_by:
                        continue
                    role = role_for_state(snapshot.state)
                    if role is None or not snapshot.claimed_at_epoch:
                        continue
                    limit = self.settings.timeout_for(role) + self.settings.orchestrator_grace_s
                    at_epoch = float(snapshot.claimed_at_epoch)
                    role_name = role.value
                # A task parked for a human answer is not late: no worker owes a
                # result, so escalating it would only spam the log and burn CAS.
                if snapshot.state is TaskState.WAIT_INPUT:
                    continue
                if now - at_epoch <= limit:
                    continue
                if self._timeout_notified.get(snapshot.task_id) == at_epoch:
                    continue
                self._timeout_notified[snapshot.task_id] = at_epoch
                # The list was read at the start of the pass. Re-read before
                # writing back, so a step that a worker finished meanwhile is
                # not overwritten with a timeout.
                current = await self.bus.get_snapshot(snapshot.task_id)
                if current is None or (
                    current.state,
                    current.attempt,
                    current.last_action,
                ) != (snapshot.state, snapshot.attempt, snapshot.last_action):
                    continue
                log.warning(
                    "step timed out",
                    extra={
                        "task_id": snapshot.task_id,
                        "role": role_name,
                        "state": current.state.value,
                    },
                )
                await self._apply(
                    current,
                    Event(
                        "timeout",
                        ok=False,
                        reason=f"{role_name} timed out after {int(limit)}s",
                    ),
                )
            except Exception:  # noqa: BLE001 - one bad snapshot must not stop the pass
                log.exception("timeout reap failed", extra={"task_id": snapshot.task_id})

    async def _reap_stale_claims(self) -> None:
        """Lease by liveness: free CAS claims whose worker is gone.

        Two triggers:
        * liveness — the claiming node has been silent for
          ``heartbeat_stale_s`` (three missed beats): released at once, so a
          ``kill -9`` recovers in ~90 s instead of 15 min;
        * conservative fallback — the claim is older than ``claim_ttl_s``
          (a live but stuck worker).

        A node we have never seen beating falls back to the TTL path: no
        evidence of death, only of an old claim.
        """
        now = time.time()
        for snapshot in await self.bus.list_tasks():
            try:
                await self._reap_one_claim(snapshot, now)
            except Exception:  # noqa: BLE001 - one bad claim must not stop the pass
                log.exception("stale claim reap failed", extra={"task_id": snapshot.task_id})

    async def _announce_stall(self, snapshot: TaskSnapshot, step_age: float) -> None:
        """Mark a claim as stalled once — no reap, no attempt change.

        Reaping a live step destroys work that may still finish (a long
        coder run looks exactly like a hang until it returns). The claim
        stays with the worker; the board finally shows *why* it looks stuck.
        """
        key = (snapshot.task_id, snapshot.claimed_by)
        announced = self._stall_announced.get(key)
        if announced is not None and time.time() - announced < STEP_STALL_S:
            return
        self._stall_announced[key] = time.time()
        log.warning(
            "claim stalled",
            extra={
                "task_id": snapshot.task_id,
                "claimed_by": snapshot.claimed_by,
                "step_silence_s": int(step_age),
            },
        )
        try:
            await self.bus.emit_event(
                snapshot, "claim.stalled", f"no step progress for {int(step_age)}s"
            )
        except Exception:  # noqa: BLE001 - a signal must not break the reap pass
            log.debug("stall announce failed", exc_info=True)

    async def _reap_one_claim(self, snapshot: TaskSnapshot, now: float) -> None:
        if not self._owns(snapshot):
            return
        if snapshot.state in TERMINAL_STATES or not snapshot.claimed_by:
            return
        if snapshot.claimed_at_epoch > 0:
            age = now - snapshot.claimed_at_epoch
        else:
            age = now_iso_age_s(snapshot.updated_at, now)
        silence = self._agent_silence(snapshot.claimed_by, now)
        dead = silence is not None and silence > self.settings.heartbeat_stale_s
        key = (snapshot.task_id, snapshot.claimed_by)
        beat = self._step_beats.get(key)
        step_age = None if beat is None else max(0.0, now - beat[0])
        if not dead and age <= self.settings.claim_ttl_s:
            # The worker's node beats and the claim is still inside its TTL,
            # but the *step* has produced nothing for STEP_STALL_S: report it
            # as stalled instead of letting it sit until the TTL expires.
            if step_age is not None and step_age > STEP_STALL_S:
                await self._announce_stall(snapshot, step_age)
            return
        reason = (
            f"{snapshot.claimed_by} silent for {int(silence or 0)}s"
            if dead
            else f"claim from {snapshot.claimed_by} older than {int(age)}s"
        )
        reaped = await self.bus.release_claim(snapshot.task_id, reason)
        if reaped is None:
            return
        # the claim is gone: its step beat and stall marker are meaningless.
        self._step_beats.pop(key, None)
        self._stall_announced.pop(key, None)
        if reaped.reaps >= self.settings.max_reaps:
            # Cycling the same role forever is not recovery: fail with a
            # reason the board can show instead of requeueing a 7th time.
            await self._apply(
                reaped,
                Event(
                    "timeout",
                    ok=False,
                    reason=f"requeued {reaped.reaps} times without progress",
                ),
            )
            log.warning(
                "stale claim given up",
                extra={"task_id": reaped.task_id, "reaps": reaped.reaps},
            )
            return
        # A task reaped for requeue more than ``reap_escalation_after`` times
        # is stuck work, not a transient failure. With stuck escalation
        # enabled, route it through the review ladder (ledger event +
        # ask/consult parking) instead of requeueing it silently. Off by
        # default: the requeue stays exactly as before.
        reap_threshold = self.settings.reap_escalation_after
        if self.settings.stuck_escalation and reaped.reaps >= reap_threshold:
            await escalation.escalate_stuck(
                self.bus,
                reaped,
                f"requeued {reaped.reaps} times without progress",
                settings=self.settings,
                kind=escalation.STUCK_ESCALATION,
            )
        log.warning(
            "stale claim reaped",
            extra={
                "task_id": reaped.task_id,
                "claimed_by": snapshot.claimed_by,
                "age_s": int(age),
                "silence_s": int(
                    silence if silence is not None else (step_age if step_age is not None else 0)
                ),
                "reaps": reaped.reaps,
                "reason": reason,
            },
        )
        # One requeue announcement for anyone tailing the ledger, plus the
        # event stream entry the FSM-side consumers already read. Both are
        # notifications: if the stream does not cover the subject (older
        # deployment, stream not migrated yet) the release must still
        # stand and the other tasks in this pass must still be reaped.
        try:
            await self.bus.publish_envelope(
                SUBJECT_REQUEUE.format(task_id=reaped.task_id),
                Envelope(
                    task_id=reaped.task_id,
                    trace_id=reaped.trace_id,
                    kind=Kind.EVENT,
                    node=self.settings.node_name,
                    state=reaped.state,
                    attempt=reaped.attempt,
                    payload={
                        "reason": reason,
                        "role": reaped.next_role,
                        "reaps": reaped.reaps,
                        "reaped_from": snapshot.claimed_by,
                    },
                ),
            )
            await self.bus.emit_event(reaped, "claim.reaped", reason)
        except Exception as exc:  # noqa: BLE001 - notification only
            log.warning(
                "requeue announcement failed",
                extra={"task_id": reaped.task_id, "error": str(exc)[:200]},
            )

    async def _reap_orphans(self) -> None:
        """Requeue tasks no worker can claim: unowned, non-terminal, non-claimable.

        Neither the stale-claim reaper (no ``claimed_by``) nor the timeout
        reaper (no ``at_epoch``) matches this shape, so a claim that was reaped
        under a still-running in-proc worker leaves the task stuck for good —
        and any fan-out parent waiting on it too.
        """
        now = time.time()
        ttl = float(self.settings.claim_ttl_s or 900.0)
        for listed in await self.bus.list_tasks():
            try:
                if not self._owns(listed) or listed.state in TERMINAL_STATES:
                    continue
                if listed.claimable or listed.claimed_by or listed.needs_human:
                    continue
                # Parked for a human or waiting on subtasks: not orphaned.
                if listed.state is TaskState.WAIT_INPUT:
                    continue
                if (listed.last_action or {}).get("role") == "fanout-wait":
                    continue
                if now_iso_age_s(listed.updated_at, now) <= ttl:
                    continue
                current = await self.bus.get_snapshot(listed.task_id)
                if current is None or current.claimable or current.claimed_by:
                    continue
                if current.state in TERMINAL_STATES or current.needs_human:
                    continue
                if current.reaps >= self.settings.max_reaps:
                    reason = (
                        f"requeued {current.reaps} times without progress "
                        f"(state {current.state.value})"
                    )
                    await self._apply(current, Event("timeout", ok=False, reason=reason))
                    log.warning(
                        "orphan given up",
                        extra={"task_id": current.task_id, "reaps": current.reaps},
                    )
                    continue
                reason = "orphan: no owner and not claimable"
                reaped = await self.bus.requeue_orphan(current.task_id, reason)
                if reaped is None:
                    continue
                log.warning(
                    "orphan requeued",
                    extra={"task_id": reaped.task_id, "reaps": reaped.reaps},
                )
                try:
                    await self.bus.publish_envelope(
                        SUBJECT_REQUEUE.format(task_id=reaped.task_id),
                        Envelope(
                            task_id=reaped.task_id,
                            trace_id=reaped.trace_id,
                            kind=Kind.EVENT,
                            node=self.settings.node_name,
                            state=reaped.state,
                            attempt=reaped.attempt,
                            payload={
                                "reason": reason,
                                "role": reaped.next_role,
                                "reaps": reaped.reaps,
                            },
                        ),
                    )
                    await self.bus.emit_event(reaped, "claim.reaped", reason)
                except Exception as exc:  # noqa: BLE001 - notification only
                    log.warning(
                        "orphan requeue announcement failed",
                        extra={"task_id": reaped.task_id, "error": str(exc)[:200]},
                    )
            except Exception:  # noqa: BLE001 - one bad snapshot must not stop the pass
                log.exception("orphan reap failed", extra={"task_id": listed.task_id})

    async def _dispatch_claimed(self) -> None:
        """Referee: dispatch claimable tasks that have been CAS-claimed.

        Agents claim via bus.try_claim (CAS on the KV entry). The orchestrator
        does not assign — it only validates a claim and starts the pipeline.
        """
        for snapshot in await self.bus.list_tasks():
            try:
                if not self._owns(snapshot):
                    continue
                if (
                    snapshot.state is TaskState.RECEIVED
                    and snapshot.claimable
                    and snapshot.claimed_by
                    and not snapshot.last_action
                    and not snapshot.next_role  # worker-driven, not ours
                ):
                    log.info(
                        "claim accepted",
                        extra={
                            "task_id": snapshot.task_id,
                            "claimed_by": snapshot.claimed_by,
                        },
                    )
                    # attribution is written by bus.try_claim at CAS win.
                    snapshot.record("task.claimed", snapshot.claimed_by)
                    await self.bus.put_snapshot(snapshot)
                    await self._apply(snapshot, Event("start"))
            except Exception:  # noqa: BLE001 - one bad claim must not stop the pass
                log.exception("claim dispatch failed", extra={"task_id": snapshot.task_id})

    async def _sweep_clarify(self) -> None:
        """Finish clarify rounds whose in-process deadline was lost.

        The deadline is a task in memory. A restart while a round is open
        drops it, and the round would stay open for good. Rounds older than
        the deadline window are finished here, as the deadline would finish them.
        """
        now = time.time()
        limit = self.settings.clarify_timeout_s + clarify.DEADLINE_GRACE_S
        for listed in await self.bus.list_tasks():
            try:
                if not self._owns(listed) or not listed.clarify_started:
                    continue
                # Re-read: the deadline may have finished the round since the list.
                snapshot = await self.bus.get_snapshot(listed.task_id)
                if (
                    snapshot is None
                    or not snapshot.clarify_started
                    or snapshot.state is not TaskState.WAIT_INPUT
                ):
                    continue
                if snapshot.clarify_started_at > 0:
                    age = now - snapshot.clarify_started_at
                else:
                    age = now_iso_age_s(snapshot.updated_at, now)
                if age <= limit:
                    continue
                log.warning(
                    "clarify round expired",
                    extra={"task_id": snapshot.task_id, "age_s": int(age)},
                )
                await clarify.finish(self.bus, snapshot, apply=None)
            except Exception:  # noqa: BLE001 - one round must not stop the sweep
                log.exception("clarify sweep failed", extra={"task_id": listed.task_id})

    async def _sweep_workflow_state(self) -> None:
        """Prune workflow_state (background) keys of terminal-state tasks.

        Retention bound: the orchestrator's
        maintenance sweep calls Bus.prune_workflow_state so the KV bucket
        cannot grow unbounded. A failure here must not stop the other sweeps.
        """
        await self.bus.prune_workflow_state()

    async def _recover(self) -> None:
        for snapshot in await self.bus.list_tasks():
            if not self._owns(snapshot):
                continue
            if snapshot.state in TERMINAL_STATES:
                continue
            if snapshot.state is TaskState.REVISE:
                await self._apply(snapshot, Event("start"))
            elif (
                snapshot.state is TaskState.RECEIVED
                and not snapshot.last_action
                and not (snapshot.claimable and not snapshot.claimed_by)
            ):
                await self._apply(snapshot, Event("start"))
            else:
                log.info(
                    "recovered in-flight task",
                    extra={"task_id": snapshot.task_id, "state": snapshot.state.value},
                )

    async def _router_loop(self) -> None:
        """live utility router over NATS.

        Every ROUTER_INTERVAL: build the Candidate list from the roster
        (presence) + trust ledger, score it with the SwarmHarness scorer
        and publish the ranking on ROUTER_SUBJECT. LLM-free (DEALS-style):
        routing evidence comes from presence + trust metadata only.
        """

        while not self._stop.is_set():
            try:
                nodes = await self.bus.list_nodes()
                trust = {t.subject: t.credit for t in await self.bus.list_trust()}
                candidates = router_candidates(nodes, trust)
                ranking = score_candidates(candidates)
                if ranking:
                    await self.bus.nc.publish(
                        ROUTER_SUBJECT,
                        json.dumps(
                            {
                                "ts": now_iso(),
                                "scores": [{"agent": a, "score": round(s, 4)} for a, s in ranking],
                            }
                        ).encode(),
                    )
                    log.info(
                        "router ranking published",
                        extra={"top": ranking[0][0]},
                    )
            except Exception:  # noqa: BLE001 - the router must never die
                log.exception("router loop error")
            await asyncio.sleep(ROUTER_INTERVAL)


def consolidate_batch(
    runs,
    *,
    out_dir: str | Path | None = None,
    dry_run: bool = False,
) -> dict:
    """Consolidate a batch of finished worktree runs into one review artifact.

    Thin delegation to :func:`memnc.consolidate.consolidate_runs` so the
    orchestrator/CLI surface has a single entry point for the consolidation
    step. ``runs`` is a list of run records (dicts or worktree paths); see
    :mod:`memnc.consolidate` for the schema. Pure and read-only: no network,
    no git writes.
    """
    return _consolidate.consolidate_runs(runs, dry_run=dry_run, out_dir=out_dir)


async def _main() -> None:
    import signal

    from .log import setup_logging

    settings = get_settings()
    setup_logging(settings.log_level)
    orchestrator = Orchestrator(settings)
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, lambda: asyncio.create_task(orchestrator.stop()))
        except NotImplementedError:  # pragma: no cover
            pass
    try:
        await orchestrator.start()
    finally:
        await orchestrator.aclose()


def main() -> None:
    asyncio.run(_main())


if __name__ == "__main__":
    main()

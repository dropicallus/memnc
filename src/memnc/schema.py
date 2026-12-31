"""Wire protocol models shared by every mesh component."""

from __future__ import annotations

import fnmatch
import json
import re
import time
import uuid
from dataclasses import asdict, dataclass, field
from enum import StrEnum
from typing import Any, Literal

from pydantic import BaseModel, Field, field_validator, model_validator

from .acceptance import AcceptanceCriterion, parse_criteria


def new_id() -> str:
    """Sortable-enough unique id (time prefix + random suffix)."""
    return f"{int(time.time() * 1000):x}{uuid.uuid4().hex[:12]}"


def now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


class Role(StrEnum):
    PLANNER = "planner"
    CODER = "coder"
    CRITIC = "critic"


class Kind(StrEnum):
    COMMAND = "command"
    RESULT = "result"
    EVENT = "event"
    HEARTBEAT = "heartbeat"
    HEALTH = "health"


class TaskState(StrEnum):
    RECEIVED = "RECEIVED"
    PLANNING = "PLANNING"
    CODING = "CODING"
    CRITIQUE = "CRITIQUE"
    REVISE = "REVISE"
    # An agent asked a clarifying question back (the mesh "asks" instead of
    # guessing). Parked until a human answers via meshctl answer / Telegram.
    WAIT_INPUT = "WAIT_INPUT"
    # No healthy lane answered (server/rate-limit outage) or the lane was
    # rotated away: a non-terminal park with exponential backoff. The task's
    # attempt budget is untouched; a healthy candidate resumes it.
    BLOCKED_LANE = "BLOCKED_LANE"
    DONE = "DONE"
    FAILED = "FAILED"
    CANCELLED = "CANCELLED"


TERMINAL_STATES = {TaskState.DONE, TaskState.FAILED, TaskState.CANCELLED}

SUBJECT_SUBMIT = "mesh.task.submit"
# owner-routed submissions — each orchestrator only handles submissions
# addressed to its own node, so two symmetric orchestrators never double-handle.
SUBJECT_SUBMIT_NODE = "mesh.task.submit.{node}"
SUBJECT_EVENTS = "mesh.task.{task_id}.events"
# a reaped claim announces itself on its own subject so any worker (and
# the ledger tail) sees the requeue without replaying the event stream.
SUBJECT_REQUEUE = "mesh.task.{task_id}.requeue"
SUBJECT_CMD = "mesh.agent.{role}.cmd"
SUBJECT_RESULT = "mesh.agent.{role}.result"
SUBJECT_ASSIGN = "mesh.agent.{worker}.cmd"
SUBJECT_AUCTION = "mesh.auction.{task_id}.{step_id}"
SUBJECT_BID = "mesh.bid.{task_id}.{step_id}"
SUBJECT_HEARTBEAT = "mesh.node.{node}.heartbeat"
# per-step heartbeat: a live node can still hold a claim without making
# progress. The worker beats while ``_run`` is in flight so the orchestrator
# can tell "alive and working" from "alive and stuck".
SUBJECT_STEP = "mesh.step.{task_id}"
STEP_HEARTBEAT_S = 60.0  # worker beat interval while a step runs
STEP_STALL_S = 300.0  # five missed beats: the step is stalled, not the node
SUBJECT_DLQ = "mesh.dlq"
# per-node health announce; twin aggregates these into MODEL_MATRIX.
SUBJECT_HEALTH = "mesh.node.health.{node}"
SUBJECT_HEALTH_ALL = "mesh.node.health.*"
# planner asks for a node for one model (core request/reply).
SUBJECT_ALLOC = "mesh.alloc.request"
# --- queryable mesh ledger (hive tracker) ---
# Core-NATS request/reply, intentionally NOT covered by the JetStream stream
# (same reason as mesh.task.submit: a stream-covered request would be answered
# with the JS PubAck instead of the handler's reply). Any granted agent can
# request the consolidated ledger here; meshctl falls back to direct KV reads
# when no orchestrator is answering.
SUBJECT_LEDGER = "mesh.ledger"

# --- heterogeneous capability registry ---
# External agents (Hermes/pi/Claude Code) advertise what they can do into a
# TTL KV bucket so the mesh can route by capability instead of fixed role.
SUBJECT_CAP_REGISTER = "mesh.registry.register"
SUBJECT_CAP_WITHDRAW = "mesh.registry.withdraw"
SUBJECT_AGENT_WORK = "mesh.agent.work"
# Registry KV bucket lives next to the workflow_state bucket (see bus.py).
REGISTRY_BUCKET = "registry"

# node roster — one live NodeInfo per node in a TTL KV bucket. TTL gives
# presence: a node that stops heartbeating falls out of the roster on its own.
ROSTER_BUCKET = "roster"
ROSTER_KEY = "roster.{node_id}"
ROSTER_TTL = 60  # seconds; worker heartbeats refresh every ~20s
# Per-instance roster entries: one host runs several instances, and the
# pool selects among instances, not nodes. Same bucket, so the same TTL
# lifecycle applies.
INSTANCE_KEY = "instance.{instance_id}"

# --- control plane: branch-cap escalation contract (Bot <-> Driver) --------
# Single source of truth for the branch-cap escalation chain: cli.py (driver)
# publishes on SUBJECT_BRANCH_CAP, telegram.py (observer) queues answers under
# BC_ANSWER_PREFIX, the driver consumes and applies them. NEVER re-inline
# these literals: divergent copies once caused queued answers to be silently
# dropped ("answer." vs "answers.") and a redaction placeholder ("***") to
# reach the source. Contract tests live in tests/test_branch_cap.py.
SUBJECT_BRANCH_CAP = "mesh.control.branch_cap"

BC_ANSWER_PREFIX = "ctrl.branch_cap.answer."  # + "<unix-ms>": one KV key per queued answer
BC_CAP_OVERRIDE_KEY = "ctrl.branch_cap.cap_override"  # int, max(n, 0); absent = settings.branch_cap
BC_AUTO_PARK_KEY = "ctrl.branch_cap.auto_park"  # b"1"/b"0"; absent = settings.branch_auto_park


class BranchCapAction(StrEnum):
    """Numbered branch-cap options.

    Definition order IS the wire contract: the driver's escalation payload
    renders ``options`` in this order and the Telegram card numbers them 1:1,
    so a tap's index maps back onto the enum position. Reorder only together
    with the card text mapping in cli.py (_BRANCH_CAP_CARD_TEXT).
    """

    WAIT = "wait"                  # 0: do nothing, re-check next cycle
    PARK_OLDEST = "park_oldest"    # 1: park the oldest mem-* branch now
    AUTO_PARK_ON = "auto_park_on"  # 2: park the oldest on every future cap hit


BRANCH_CAP_ACTIONS = tuple(a.value for a in BranchCapAction)

# --- model demand planning -------------------------------------
# When a task's needs.model is loaded nowhere but present on a node's local
# disk (Ollama blob store), the orchestrator raises a ModelRequest. A human
# approves it (meshctl approve, later the Telegram gate) and the owning node
# loads the model from disk — no network download. If no node has it on disk
# either, the request falls back to a "pull" proposal.
SUBJECT_MODEL_DECISION = "mesh.model.decision"
SUBJECT_MODEL_INTENT = "mesh.model.intent"  # plain NATS core: mesh states demand, node executes
# twin collected by the orchestrator; request/reply resource view.
SUBJECT_RESOURCES_VIEW = "mesh.resources.view"
MODEL_REQUESTS_BUCKET = "model_requests"
MODEL_REQUEST_KEY = "mreq.{request_id}"

# per-model reputation from critic verdicts (hard numbers only).
REPUTATION_KEY = "model_rep.{model}"
# capacity profile per node:model route.
CAPACITY_PREFIX = "capacity."

# Learned per-model+role execution budget. The key is partitioned by model so
# a model switch starts a fresh budget automatically (rejection/learning
# happens again from initial_budget_for) instead of inheriting the old model's
# learned values.
BUDGET_KEY = "budget.{model}.{role}"


def budget_key(model: str, role: str) -> str:
    """KV-safe budget key (KV charset forbids ':' — ollama tags use it)."""
    return BUDGET_KEY.format(model=model.replace(":", "_"), role=role.replace(":", "_"))


def background_key(task_id: str) -> str:
    """workflow_state companion key for a task's persistent Background
    (docs/roadmap.md)."""
    return f"background.{task_id}"


def reputation_key(model: str) -> str:
    """KV-safe reputation key (KV charset forbids ':' — ollama tags use it)."""
    return REPUTATION_KEY.format(model=model.replace(":", "_"))


def capacity_key(route: str) -> str:
    """KV-safe capacity key for a ``node:model`` route.

    NATS KV keys allow only letters, digits and ``_-=.``; every other
    character (the ``:`` of a route, ollama ``/`` paths) becomes ``_``. Two
    routes that differ only in those characters share a key.
    """
    return CAPACITY_PREFIX + re.sub(r"[^A-Za-z0-9_=.-]", "_", route)


# human intervention over an approved channel (Telegram observer). The
# orchestrator is the only subscriber; every command carries the acting
# agent_id and is granted-checked (deny-by-default, acl.check_registry_write)
# before it touches the mesh. Response is request-reply JSON.
SUBJECT_CONTROL = "mesh.control"

# Q6: graceful worker shutdown. Published only by the orchestrator after a
# grant-checked control command; workers subscribe (never publish) and stop
# their local loops on a matching broadcast.
SUBJECT_SHUTDOWN = "mesh.shutdown"


class ControlCommand(BaseModel):
    """one human intervention command, issued via an approved channel."""

    action: Literal[
        "submit",
        "cancel",
        "retry",
        "stop_worker",
        "decide",
        "answer",
        "pause_node",
        "resume_node",
        "shutdown",
    ]
    agent_id: str  # who acts — grant-checked against the grant registry
    task: str = ""  # submit only
    task_id: str = ""  # cancel / retry / decide / answer only
    node: str = ""  # stop_worker / pause_node / resume_node only
    approved: bool | None = None  # decide only
    text: str = ""  # answer only: the human's reply to the agent's question
    gate: str = ""  # submit only: "always" | "fail" | "never"
    model_override: str = ""  # retry only: rerun with this model instead of the role default
    reason: str = ""

    def gate_value(self) -> Literal["always", "fail", "never"]:
        """Validated gate for submits; unknown values fall back to never."""
        return self.gate if self.gate in ("always", "fail", "never") else "never"


class TaskNeeds(BaseModel):
    """capability constraints a node must satisfy to claim a task."""

    vram_gb: float = 0.0  # 0 = no VRAM requirement
    model: str = ""  # exact model name ("" = any)
    roles: list[str] = Field(default_factory=list)  # empty = any role
    # Runner labels the task requires (`runs-on:` in a workflow file). Claimed
    # only by a node that advertises every one of them; empty = no requirement.
    labels: list[str] = Field(default_factory=list)


class NodeInfo(BaseModel):
    """a node's advertised capabilities (refreshed by its workers)."""

    node_id: str
    version: str = "dev"
    roles: list[str] = Field(default_factory=list)
    models: list[str] = Field(default_factory=list)
    disk_models: list[str] = Field(default_factory=list)  # loadable, not loaded
    vram_gb: float = 0.0
    # live numbers (vram_probe): measured, not configured. vram_free_mb is
    # the conservative value the twin allocates against; loaded_models is the
    # /api/ps truth of what is really resident in VRAM.
    vram_free_mb: float = 0.0
    vram_total_mb: float = 0.0
    loaded_models: list[str] = Field(default_factory=list)
    gpu: str = ""
    # Labels this node advertises for claim-time matching (`runs-on:`). The
    # node decides; nothing routes to it.
    labels: list[str] = Field(default_factory=list)
    # Default harness this node's instances run; a task may override it via
    # TaskSubmission.harness.
    harness: str = ""
    load: float = 0.0
    paused: bool = False  # human pause — claim loop skips this node
    # 14.14: liveness is not readiness. A worker process can heartbeat while
    # its inference backend is down; such a node must neither claim nor be
    # routed to. healthy is the worker's own probe of its model endpoint.
    healthy: bool = True
    health_error: str = ""
    updated_at: str = Field(default_factory=now_iso)

    def key(self) -> str:
        return ROSTER_KEY.format(node_id=self.node_id)

    def merge(self, other: NodeInfo) -> NodeInfo:
        """Union of two heartbeat entries for the same node (multi-process)."""
        return NodeInfo(
            node_id=self.node_id,
            # P4: carry the code fingerprint; the freshest non-default wins
            # (a "dev" entry must not mask a real fingerprint in the merge).
            version=self.version if self.version and self.version != "dev" else other.version,
            roles=sorted(set(self.roles) | set(other.roles)),
            models=sorted(set(self.models) | set(other.models)),
            disk_models=sorted(set(self.disk_models) | set(other.disk_models)),
            vram_gb=self.vram_gb or other.vram_gb,
            # Live VRAM state must not be lost or inflated by the merge:
            # free = min of the two probes, total = max, models = union.
            vram_free_mb=min(v for v in (self.vram_free_mb, other.vram_free_mb) if v > 0)
            if (self.vram_free_mb > 0 and other.vram_free_mb > 0)
            else max(self.vram_free_mb, other.vram_free_mb),
            vram_total_mb=max(self.vram_total_mb, other.vram_total_mb),
            loaded_models=sorted(set(self.loaded_models) | set(other.loaded_models)),
            gpu=self.gpu or other.gpu,
            labels=sorted(set(self.labels) | set(other.labels)),
            load=max(self.load, other.load),
            # a pause must survive heartbeat refreshes; only resume_node
            # (or the node's own restart) clears it again.
            paused=self.paused or other.paused,
            # 14.14: readiness comes from the freshest probe (self is the
            # incoming heartbeat). Never latch an old healthy=False: a backend
            # that came back would stay "unready" forever after one blip.
            # A dead process stops beating, so liveness is the entry's age,
            # not a stale health flag carried forward by the merge.
            healthy=self.healthy,
            health_error=self.health_error,
            updated_at=now_iso(),
        )


class InstanceInfo(BaseModel):
    """One worker instance's live registry entry.

    An instance is the (host, role, model, harness) combination that claims
    tasks; one host runs several. The roster keeps one entry per instance so
    the pool can select among instances, not just nodes.
    """

    instance_id: str  # host~role~model~harness (see Worker._instance_id)
    node_id: str
    role: str
    model: str
    harness: str = ""
    busy: bool = False
    task_id: str | None = None
    version: str = "dev"
    updated_at: str = Field(default_factory=now_iso)

    def key(self) -> str:
        return INSTANCE_KEY.format(instance_id=self.instance_id)


def satisfies(needs: TaskNeeds | None, node: NodeInfo | None, role: str) -> bool:
    """Pure claim-gate predicate for the roster.

    A task without needs is unconstrained. A task WITH needs is fail-closed:
    no live roster entry for the claiming node means the claim is denied.
    """
    if needs is None:
        return True
    if node is None:
        return False
    # Runner labels describe the host, not the acting role: a GPU-only job must
    # not be claimed for planning on a node that has no GPU either.
    if needs.labels and not set(needs.labels) <= set(node.labels):
        return False
    if role != "coder":
        # VRAM/model/role constraints target the executing claim;
        # infrastructure roles (planner/critic) run fixed per-node models and
        # must still be able to claim a coder-constrained task for PLANNING.
        return True
    if needs.roles and role not in needs.roles:
        return False
    if needs.model and needs.model not in node.models:
        return False
    if needs.vram_gb and node.vram_gb < needs.vram_gb:
        return False
    return True


class ModelRequest(BaseModel):
    """a human-gated proposal to make a model available for a task."""

    request_id: str
    model: str
    task_id: str = ""
    action: Literal["load", "pull", "retire"] = "load"
    status: Literal["pending", "approved", "rejected"] = "pending"
    nodes_disk: list[str] = Field(default_factory=list)  # nodes holding it on disk
    reason: str = ""  # human-readable why (pull request / retirement proposal)
    created_at: str = Field(default_factory=now_iso)
    decided_by: str = ""
    decided_at: str = ""

    def key(self) -> str:
        return MODEL_REQUEST_KEY.format(request_id=self.request_id)


class ModelReputation(BaseModel):
    """per-model reputation, written from critic verdicts only.

    Hard numbers, no narratives: consecutive_rejections >= threshold makes a
    model eligible for a retirement proposal (human-gated).
    """

    model: str
    approvals: int = 0
    rejections: int = 0
    consecutive_rejections: int = 0
    retired: bool = False
    updated_at: str = Field(default_factory=now_iso)
    # Feedback loop: when a verdict is rejected, both the coder
    # model and *this* model (the critic that produced the verdict) get a
    # penalty. ``unreliable`` counts how often a critic's verdicts were
    # themselves judged wrong (e.g. rejected by a stronger judge / discuss
    # disagree), and ``critic_streak`` is its current consecutive-fail run.
    unreliable: int = 0
    critic_streak: int = 0
    # evidence-delta bookkeeping: only observable evidence (a new
    # failing check, a new defect id, a changed diff hunk) moves these.
    # Agreement, approval and critic scores never count as evidence.
    fruitless_rounds: int = 0
    last_evidence_round: int = 0
    # Last outcome applied for the adaptive budget: the raw
    # outcome name (success | timeout | step_limit) this model last observed.
    critic_rejects: int = 0


def should_propose_retirement(rep: ModelReputation, threshold: int) -> bool:
    """is this model due for a retirement proposal?"""
    return threshold > 0 and rep.consecutive_rejections >= threshold and not rep.retired


def should_separate_critic(rep: ModelReputation, threshold: int) -> bool:
    """Roadmap #3: is a critic model due to be separated (replaced)?

    A critic whose verdicts keep getting rejected (its own outputs are
    judged wrong by an independent judge or the discuss panel) is not
    helping; after ``threshold`` consecutive failed verdicts it should be
    separated out of the critic role.
    """
    return threshold > 0 and rep.critic_streak >= threshold and not rep.retired


# debates stop on evidence delta, never on agreement. A round that
# produced no new verifiable evidence is fruitless; after
# DEBATE_FRUITLESS_LIMIT consecutive fruitless rounds the debate stops.
# Agreement is anti-correlated with correctness (Cost of Consensus), so it
# is deliberately *not* an input here.
DEBATE_FRUITLESS_LIMIT = 2


@dataclass(frozen=True)
class EvidenceDelta:
    """observable signals from one debate round.

    Booleans only, no text and no scores — these are facts about checks,
    defect ids and diffs, never about what a model *said*. Approval,
    agreement and critic scores must never be derived from here.
    """

    new_failing_check: bool = False
    new_defect_id: bool = False
    changed_diff_hunk: bool = False

    @property
    def has_evidence(self) -> bool:
        """True only when the round surfaced new verifiable evidence."""
        return self.new_failing_check or self.new_defect_id or self.changed_diff_hunk


def should_stop(rounds: int, delta: EvidenceDelta, cap: int, budget: int) -> bool:
    """should a debate stop?

    ``rounds`` counts the rounds since the last new verifiable evidence
    (the fruitless counter). Stop when:

    * ``budget`` is exhausted (``budget <= 0``);
    * the fruitless counter reaches the hard ``cap`` (``cap > 0``);
    * or ``rounds >= DEBATE_FRUITLESS_LIMIT`` and the round brought no new
      evidence at all.

    Approval, agreement and critic scores are never consulted — they are
    not parameters and must not be computed from the inputs.
    """
    if budget <= 0:
        return True
    if cap > 0 and rounds >= cap:
        return True
    return not delta.has_evidence and rounds >= DEBATE_FRUITLESS_LIMIT


# ledger trigger names: the single ``debate.stop`` event names exactly
# one cause. Budget and cap win over the evidence rule when both apply.
STOP_TRIGGER_EVIDENCE = "evidence_delta_zero"
STOP_TRIGGER_BUDGET = "budget"
STOP_TRIGGER_CAP = "cap"


def stop_trigger(
    rounds: int, delta: EvidenceDelta, cap: int, budget: int
) -> str | None:
    """the ``debate.stop`` trigger for a stopping decision, else None.

    Mirrors :func:`should_stop`: returns ``STOP_TRIGGER_BUDGET`` when the
    budget is exhausted, ``STOP_TRIGGER_CAP`` when the fruitless counter
    reached the hard cap, otherwise ``STOP_TRIGGER_EVIDENCE``
    (``evidence_delta_zero``). Returns None when the loop keeps running.
    Approval, agreement and critic scores are never inputs.
    """
    if not should_stop(rounds, delta, cap, budget):
        return None
    if budget <= 0:
        return STOP_TRIGGER_BUDGET
    if cap > 0 and rounds >= cap:
        return STOP_TRIGGER_CAP
    return STOP_TRIGGER_EVIDENCE


def plan_model_request(
    needs: TaskNeeds | None, nodes: list[NodeInfo], task_id: str = ""
) -> ModelRequest | None:
    """Pure planner: decide whether a model request must be raised.

    Returns None when nothing is needed: no model constraint, or the model is
    already loaded on some live node (the claim market serves the task).
    Otherwise the request proposes "load" (model on some node's disk) or
    "pull" (nowhere on disk).
    """
    if needs is None or not needs.model:
        return None
    if any(needs.model in node.models for node in nodes):
        return None
    disk_nodes = sorted({node.node_id for node in nodes if needs.model in node.disk_models})
    return ModelRequest(
        request_id=new_id(),
        model=needs.model,
        task_id=task_id,
        action="load" if disk_nodes else "pull",
        nodes_disk=disk_nodes,
    )


def model_pull_allowed(model: str, patterns: list[str]) -> bool:
    """is `model` covered by the pull whitelist?

    fnmatch patterns ("qwen*", "gemma-4-31b"); an empty whitelist closes the
    pull path entirely (approved pull decisions are then refused).
    """
    return any(fnmatch.fnmatch(model, p) for p in patterns)


# Capability key layout inside the registry KV:
# registry.<agent_id>.<skill>  ->  Capability JSON, expires by bucket TTL.
CAPABILITY_KEY = "registry.{agent_id}.{skill}"

# Which role prompt a worker uses when it wins a step for a given skill.
SKILL_ROLES: dict[str, Role] = {
    "plan": Role.PLANNER,
    "code": Role.CODER,
    "test": Role.CODER,
    "review": Role.CRITIC,
}


def role_for_skill(skill: str) -> Role:
    return SKILL_ROLES.get(skill, Role.CODER)


# --- trust ledger ---
TRUST_BUCKET = "mesh_trust"
TRUST_DEFAULT = 1.0
TRUST_MIN = 0.0
TRUST_MAX = 10.0
TRUST_ACCRUE = 0.5
TRUST_DECAY = 0.95


class TrustEntry(BaseModel):
    """A record in the trust ledger for an agent."""

    subject: str
    rating: str
    credit: float = TRUST_DEFAULT
    ts: float = Field(default_factory=time.time)
    attribution: list[str] = Field(default_factory=list)


# --- identity, ACLs, capability gate ---
# Grants live in their own KV bucket (no TTL entry per record: expiry is a
# field on the record, checked by acl.check_registry_write, so revocation is
# a write, not a TTL race).
GRANT_BUCKET = "mesh_grants"
GRANT_KEY = "grant.{agent_id}"

# Per-agent pinned durable inbox: the only work subject bound to one agent
# (the adapter already subscribes to this shape).
SUBJECT_AGENT_INBOX = "mem.agent.{agent_id}.work"  # mem.*: outside MESH-stream coverage — core request/reply on stream-covered subjects is answered by the JetStream PubAck, never by the adapter


class GrantLevel(StrEnum):
    """ormica permission chain: ROOT issues, CHAIN writes own records, AUTO = self-declared (never sufficient)."""

    ROOT = "root"
    CHAIN = "chain"
    AUTO = "auto"


# Short control-action names mapped to the capability they authorize.
# Fixed vocabulary (matches ControlCommand actions and the API write verbs);
# not a deployment knob, so a module constant is correct here.
CONTROL_CAPS: dict[str, str] = {
    "submit": "task.submit",
    "cancel": "task.cancel",
    "retry": "task.retry",
    "decide": "task.decide",
    "answer": "task.answer",
    "stop_worker": "node.stop_worker",
    "pause_node": "node.pause_node",
    "resume_node": "node.resume_node",
    "shutdown": "mesh.shutdown",
}


class GrantRecord(BaseModel):
    """an orchestrator-issued capability grant for one agent."""

    agent_id: str
    level: GrantLevel = GrantLevel.CHAIN
    granted_by: str = "orchestrator"
    # Capability values this grant authorizes (CONTROL_CAPS values); empty
    # means the level alone decides. Optional so existing grants stay valid.
    caps: list[str] = Field(default_factory=list)
    issued_at: float = Field(default_factory=time.time)
    # Epoch seconds at which the grant stops being valid; 0 = no expiry.
    expires_at: float = 0

    def key(self) -> str:
        # KV keys only allow [-_./a-zA-Z0-9]; transliterate everything else
        # (e.g. ':' or '[]' in agent ids) so put/get use the same valid key.
        safe = "".join(c if c.isalnum() or c in "-_./" else "-" for c in self.agent_id)
        return GRANT_KEY.format(agent_id=safe)


def grant_has_cap(grant: GrantRecord | None, capability: str) -> bool:
    """Does ``grant`` authorize ``capability`` (a CONTROL_CAPS value)?

    CHAIN is the full-authority service grant and implies every capability.
    ROOT with an empty ``caps`` list means "the level alone decides", so it
    implies every capability too; ROOT with an explicit subset authorizes
    only those values. AUTO is self-declared and holds nothing, and no grant
    at all authorizes nothing.
    """
    if grant is None or grant.level == GrantLevel.AUTO:
        return False
    if grant.level == GrantLevel.CHAIN or not grant.caps:
        return True
    return capability in grant.caps


class Envelope(BaseModel):
    """Every message on the mesh."""

    v: int = 1
    id: str = Field(default_factory=new_id)
    task_id: str
    # Opaque runtime id, not an enum: minted per task by ``new_id()`` and carried
    # through every message. Only emptiness is rejected.
    trace_id: str
    correlation_id: str | None = None
    kind: Kind
    role: Role | None = None
    node: str | None = None
    state: TaskState | None = None
    attempt: int = 0
    timeout_ms: int | None = None
    payload: dict[str, Any] = Field(default_factory=dict)
    ts: str = Field(default_factory=now_iso)

    @field_validator("task_id", "trace_id")
    @classmethod
    def _non_empty(cls, value: str) -> str:
        if not value:
            raise ValueError("must be non-empty")
        return value


class StepStatus(StrEnum):
    PENDING = "pending"
    READY = "ready"
    AUCTIONING = "auctioning"
    RUNNING = "running"
    DONE = "done"
    FAILED = "failed"
    SKIPPED = "skipped"


class PlanStep(BaseModel):
    """One node in the planner's task DAG.

    Old planners emitted only ``step``/``description``/``files``; the extra
    fields have defaults so those plans still validate and are promoted to a
    sequential DAG by the orchestrator.
    """

    step: int = 1
    description: str
    files: list[str] = Field(default_factory=list)
    id: str = ""
    skills: list[str] = Field(default_factory=list)
    depends_on: list[str] = Field(default_factory=list)
    acceptance: list[AcceptanceCriterion] = Field(default_factory=list)
    # Declared at plan time: does this step write files at all? A read-only
    # step (analysis, verification, a gate run) must not go through the
    # worktree round-trip, because an empty commit is rejected and a merge
    # would only add noise. ``None`` means the planner left it out; it is then
    # derived from ``files`` so old plans keep working unchanged.
    changes: bool | None = None
    status: StepStatus = StepStatus.PENDING
    worker: str | None = None
    attempts: int = 0
    result: str = ""

    @model_validator(mode="after")
    def _defaults(self) -> PlanStep:
        if not self.id:
            self.id = f"s{self.step}"
        if not self.skills:
            self.skills = ["code"]
        if self.changes is None:
            self.changes = bool(self.files)
        if self.changes and not self.acceptance:
            raise ValueError(
                "acceptance is required when changes=true: give a JSON list of "
                '{"kind": "...", "args": [...]} criteria (never prose)'
            )
        return self


class PlannerOutput(BaseModel):
    question: str = ""  # non-empty: the planner asks back instead of planning
    noop: bool = False  # explicit "already done / nothing to change" — closes as DONE
    plan: list[PlanStep] = Field(default_factory=list)
    notes: str = ""

    @field_validator("plan")
    @classmethod
    def _non_empty(cls, value: list[PlanStep], info) -> list[PlanStep]:
        if not value and not (info.data.get("question") or info.data.get("noop")):
            raise ValueError("plan must contain at least one step")
        return value


class WorkerProfile(BaseModel):
    """A live worker and the skills it is willing to bid with."""

    worker_id: str
    node: str
    skills: list[str] = Field(default_factory=list)
    model: str = ""
    busy: bool = False
    capacity: int = 1
    load: float = 0.0
    last_seen: float = 0.0
    at: str = Field(default_factory=now_iso)


class Capability(BaseModel):
    """a skill an external agent advertises into the capability registry.

    Unlike ``WorkerProfile`` (native mesh worker bidding in the auction), a
    ``Capability`` is a static, TTL-expiring declaration of what a
    heterogeneous agent (Hermes, pi, Claude Code, ...) can do and how to reach
    it.  The registry routes work to the agent by this record; ``contact`` is
    whatever the outer harness needs to deliver the task (an MCP endpoint, a
    subject, a CLI shim, ...).
    """

    agent_id: str
    skill: str
    node: str = ""
    model: str = ""
    # How the mesh should hand a task to this agent. Free-form contract the
    # adapter understands (e.g. "mcp://...", "subject:<s>", "cli:<cmd>").
    contact: str = ""
    load: float = 0.0
    capacity: int = 1
    ts: float = Field(default_factory=time.time)

    def key(self) -> str:
        return CAPABILITY_KEY.format(agent_id=self.agent_id, skill=self.skill)

    @classmethod
    def from_key(cls, key: str) -> tuple[str, str] | None:
        """Split a registry KV key back into (agent_id, skill)."""
        parts = key.split(".")
        if len(parts) != 3 or parts[0] != "registry":
            return None
        return parts[1], parts[2]


class AuctionRequest(BaseModel):
    """Published by the orchestrator when a DAG step becomes ready."""

    auction_id: str = Field(default_factory=new_id)
    task_id: str
    step_id: str
    skill: str = "code"
    description: str = ""
    acceptance: list[AcceptanceCriterion] = Field(default_factory=list)
    attempt: int = 1
    preferences: dict[str, float] = Field(default_factory=dict)
    window_ms: int = 1200


class Bid(BaseModel):
    """A worker's offer for one auction."""

    auction_id: str
    task_id: str
    step_id: str
    worker_id: str
    node: str = ""
    skills: list[str] = Field(default_factory=list)
    model: str = ""
    load: float = 0.0
    capacity: int = 1
    at: str = Field(default_factory=now_iso)


class FileArtifact(BaseModel):
    path: str
    content: str


class CoderOutput(BaseModel):
    question: str = ""  # non-empty: the coder asks back instead of coding
    # Explicit "the requested change is already in the tree, nothing to edit".
    # Only honoured together with `evidence` paths that must exist on disk, so
    # a lazily declared noop fails the ship gate instead of closing vacuously.
    noop: bool = False
    evidence: list[str] = Field(default_factory=list)
    summary: str = ""
    files: list[FileArtifact] = Field(default_factory=list)
    commands: list[str] = Field(default_factory=list)
    # Team channel: the coder's written message back to the critic on a REVISE
    # hop (rebuttal, diagnosis of a tool/infra failure, what it will fix and
    # how). Empirically-parsed by the agent loop; free-form text otherwise.
    # Without a note the critic only ever sees a re-summary, never an answer.
    note: str = ""


class CriticIssue(BaseModel):
    file: str | None = None
    line: int | None = None
    severity: Literal["minor", "major", "blocker"] = "major"
    issue: str
    fix: str | None = None


class CriticOutput(BaseModel):
    approved: bool = False
    question: str = ""  # non-empty: the critic asks back instead of verdicting
    summary: str = ""
    issues: list[CriticIssue] = Field(default_factory=list)
    # Root-cause hypothesis the critic formed while reviewing, handed back to
    # the coder on a REVISE hop. Free text (e.g. "submit tool keeps arriving
    # with truncated JSON — you are out of output budget, not out of code").
    # Without it the coder re-runs against the same failure and re-stumbles.
    diagnosis: str = ""

    @model_validator(mode="after")
    def _needs_verdict_or_question(self) -> CriticOutput:
        if not self.summary and not self.question:
            raise ValueError("critic output needs a summary or a question")
        return self


ROLE_OUTPUT: dict[Role, type[BaseModel]] = {
    Role.PLANNER: PlannerOutput,
    Role.CODER: CoderOutput,
    Role.CRITIC: CriticOutput,
}


# Structured communication tuple (TalkHier-derived, docs/roadmap.md):
# every debate hop carries (message, background, intermediate_output) instead of
# re-derived prose. The background is persistent per task; the intermediate
# output lives only inside the current hop's envelope payload.
class Background(BaseModel):
    """Persistent, shared context for one task. Written once per hop, read by
    every subsequent hop; never re-summarized per hop."""

    task: str
    context: str = ""
    plan: PlannerOutput | None = None
    assumptions: list[str] = Field(default_factory=list)


class IntermediateOutput(BaseModel):
    """The producing role's working result, superseded by the next hop."""

    role: Role
    summary: str = ""
    files: list[FileArtifact] = Field(default_factory=list)
    issues: list[CriticIssue] = Field(default_factory=list)
    # The producer's written message back to the peer on this hop. Carries the
    # coder's rebuttal/diagnosis (CoderOutput.note) when reviewing, so the
    # critic sees the producer explain the failure instead of a bare summary.
    note: str = ""
    # The critic's diagnosis of *why* production failed, carried back to the
    # coder on a REVISE hop. Combined with the issues list this is the
    # "debate" record: coder explains (note), critic responds (issues +
    # diagnosis), coder answers again on the next loop.
    diagnosis: str = ""


class MessageTuple(BaseModel):
    """One hop in the debate pipeline."""

    message: str
    background: Background
    intermediate_output: IntermediateOutput | None = None


class ResultPayload(BaseModel):
    ok: bool
    output: dict[str, Any] = Field(default_factory=dict)
    error: str | None = None
    prompt_version: str | None = None
    tool_steps: int = 0
    # 15.4.5 gap 3: claimed-vs-existing artifact cross-check. The worker
    # stamps path -> size in bytes (-1 = claimed but absent in the workspace).
    artifact_sizes: dict[str, int] = Field(default_factory=dict)
    # Tool-cause record: [{tool, kind, detail, repeats}] from the agent loop.
    # Lets the orchestrator see a hammer-level failure (empty/truncated arg
    # rejections, tool errors, backend 404s) and hand it to the critic as a
    # diagnosis instead of a bare "no files" narrative.
    tool_failures: list[dict[str, Any]] = Field(default_factory=list)
    # Ship-gate V2: path -> non-blank line count (-1 = claimed but absent).
    # Lets the orchestrator refuse thin stub files mechanically, without
    # trusting the coder narrative.
    artifact_lines: dict[str, int] = Field(default_factory=dict)
    # (model-routing-visible): the model the worker actually ran, so the
    # orchestrator can record node:model per role on the task snapshot.
    model: str | None = None
    # Hard model fault marker: "model" means the backend is unreachable,
    # answers 404/5xx or times out, as opposed to a content or budget failure.
    # The self-pipeline recycles the claim instead of failing the task
    # terminal. "" = no model fault.
    fault: str = ""
    # a step can finish DONE without a diff when the state on HEAD
    # already satisfies it (retried step, or acceptance criteria already hold).
    # Non-empty = why: "already-present" (returned bytes are identical to HEAD)
    # or "acceptance-satisfied" (the plan's criteria pass on HEAD). Empty = the
    # result carries a real diff, or failed.
    no_change: str = ""


class ConsultRequest(BaseModel):
    """mesh-clarify: a parked agent's question, sent to its peers."""

    question: str
    from_role: str


class ConsultAnswer(BaseModel):
    """mesh-clarify: one peer's reply — an answer or a decline."""

    answer: str = ""
    cannot_answer: str = ""

    @model_validator(mode="after")
    def _one_of(self) -> ConsultAnswer:
        if not self.answer and not self.cannot_answer:
            raise ValueError("consult answer needs 'answer' or 'cannot_answer'")
        return self


# Bounds on submitted input. Submissions arrive from any publisher on the bus,
# so size and range are enforced by the model, not by the caller.
MAX_TASK_CHARS = 20_000
MAX_CONTEXT_CHARS = 50_000
MAX_REVISIONS_CEILING = 10
MAX_SUBMIT_DEPTH_CEILING = 16


class TaskSubmission(BaseModel):
    task: str = Field(max_length=MAX_TASK_CHARS)
    context: str = Field(default="", max_length=MAX_CONTEXT_CHARS)
    max_revisions: int | None = Field(default=None, ge=0, le=MAX_REVISIONS_CEILING)
    # fan-out: the orchestrator decomposes the planner's multi-step plan
    # into independent subtasks on mesh.task.submit and returns immediately.
    fanout: bool = False
    # agents-as-submitters recursion depth. depth 0 = human/meshctl top
    # task; an agent re-submitting from inside a task passes depth+1, and the
    # orchestrator rejects anything at or above Settings.max_submit_depth.
    depth: int = Field(default=0, ge=0, le=MAX_SUBMIT_DEPTH_CEILING)
    # Ledger-based self-claiming: claimable tasks are NOT dispatched by
    # the orchestrator. They sit in RECEIVED until an agent CAS-claims them
    # (bus.try_claim); the orchestrator only referees the claim.
    claimable: bool = False
    # resource-aware claim: capability constraints a claiming node must
    # satisfy (see satisfies() below). None = unconstrained (legacy tasks).
    needs: TaskNeeds | None = None
    # human approval gate carried over from the submission.
    gate: Literal["always", "fail", "never"] = "never"
    # Weak->strong routing: when set, workers on other nodes nak the command
    # (skip it) so only this node's worker picks it up. "" = any node.
    prefer_node: str = ""
    # 14.14 per-task harness selection: overrides Settings.harness_coder for
    # this task's coder role ("" = fall back to the node default).
    harness: str = ""
    # Declared by the planner before the work starts (fan-out: per step):
    # changes — the task must write files (False = read-only, no worktree
    # round-trip, no merge); None = unknown, behave like today.
    # acceptance — machine-checkable criteria the merged tree must satisfy.
    changes: bool | None = None
    acceptance: list[AcceptanceCriterion] = Field(default_factory=list)
    # Cross-task ordering: task ids that must reach DONE before this task may
    # be claimed. The task is created immediately but stays parked in
    # RECEIVED with ``waiting_on`` set, so a sibling can never start against a
    # base commit that lacks its prerequisite's output.
    depends_on: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def _acceptance(self) -> TaskSubmission:
        if self.changes and not self.acceptance:
            raise ValueError(
                "acceptance is required when changes=true: give a JSON list of "
                '{"kind": "...", "args": [...]} criteria (never prose)'
            )
        return self

    @field_validator("task")
    @classmethod
    def _non_empty(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("task must be non-empty")
        return value


class HistoryEntry(BaseModel):
    at: str = Field(default_factory=now_iso)
    state: TaskState
    event: str
    detail: str = ""


class TaskSnapshot(BaseModel):
    """Durable workflow state, stored in the NATS KV bucket."""

    @model_validator(mode="before")
    @classmethod
    def _upgrade_legacy_plan_acceptance(cls, data: Any) -> Any:
        """Read pre-structured plans whose steps carry a string acceptance.

        New plans must still pass the strict JSON contract in ``PlanStep``;
        this only adapts snapshots written before that schema existed so a
        legacy plan cannot make the whole board unreadable.
        """
        if not isinstance(data, dict):
            return data
        plan = data.get("plan")
        if not isinstance(plan, dict):
            return data
        steps = plan.get("plan")
        if not isinstance(steps, list):
            return data
        upgraded: list[Any] = []
        changed = False
        for step in steps:
            if not isinstance(step, dict) or not isinstance(step.get("acceptance"), str):
                upgraded.append(step)
                continue
            copy = dict(step)
            criteria, _ = parse_criteria(copy["acceptance"])
            copy["acceptance"] = [criterion.model_dump() for criterion in criteria]
            if not criteria:
                # A legacy prose-only step has no machine-checkable gate.
                copy["changes"] = False
            upgraded.append(copy)
            changed = True
        if not changed:
            return data
        return {**data, "plan": {**plan, "plan": upgraded}}

    task_id: str
    trace_id: str
    task: str
    context: str = ""
    state: TaskState = TaskState.RECEIVED
    attempt: int = 0
    revisions: int = 0
    max_revisions: int = 3
    # Monotonic CAS revision for snapshot compare-and-swap (bus.put_snapshot).
    # Distinct from the task-level `revisions` counter above; bumped on every
    # write. Defaults to 0 so stored snapshots without the field stay valid.
    revision: int = 0
    self_assign: bool = False
    # fan-out: parent task that spawned subtasks and aggregates them.
    fanout: bool = False
    subtasks: dict[str, str] = Field(default_factory=dict)  # subtask_id -> step id
    parent_task_id: str = ""
    # recursion depth (mirrors TaskSubmission.depth) + self-claiming.
    depth: int = 0
    claimable: bool = False
    claimed_by: str = ""  # agent that CAS-claimed this task ("" = unclaimed)
    # Epoch timestamp of the winning CAS claim (0 = pre-TTL legacy claim).
    # Drives the orchestrator's stale-claim reaper: a claim whose worker died
    # (restart, crash) must not orphan the task forever.
    claimed_at_epoch: float = 0.0
    # number of times a dead claim was released and the task requeued.
    # Separate from `attempt` on purpose: an infra death must not burn the
    # model's attempt budget (weak->strong routing keys off attempt).
    reaps: int = 0
    # when set, the task pipeline is worker-driven — only this role may
    # claim it and the finishing worker advances the snapshot itself.
    next_role: str = ""
    # node whose orchestrator owns this task (submit routing + reaping).
    origin_node: str = ""
    # carried over from TaskSubmission so the claim gate sees the needs.
    needs: TaskNeeds | None = None
    # Weak->strong routing: carried over from TaskSubmission.prefer_node.
    prefer_node: str = ""
    # 14.14 per-task harness: carried over from TaskSubmission.harness; the
    # dispatch/claim payload carries it to the coder worker ("" = node default).
    harness: str = ""
    # Planner-declared shape of this task: does it write files at all, and
    # which acceptance criteria must the merged tree satisfy? ``changes=None``
    # keeps the legacy behaviour (worktree round-trip whenever the coder
    # returned files).
    changes: bool | None = None
    # Carried plan/submission contract (structured JSON criteria); the coder
    # dispatch derives its prompt lines from this list, never from evidence.
    acceptance_criteria: list[AcceptanceCriterion] = Field(default_factory=list)
    # Retry-with-intent: model set by a human retry command; workers use it
    # instead of their role default for every re-dispatch of this snapshot.
    model_override: str = ""
    # 15.4.3 error-aware retry: per-role model rotation after a model-level
    # failure ("coder" -> model). Dispatch prefers this over the task-wide
    # model_override so a rotated coder does not leak into the next planner
    # hop; a human retry intent keeps winning (rotation never overwrites it).
    model_overrides: dict[str, str] = Field(default_factory=dict)
    # roles whose model_overrides entry was chosen by capacity routing
    # (not by a human or a rotation). A failure on such an entry may rotate it.
    selected_roles: list[str] = Field(default_factory=list)
    # 14.15.10 selection consumption: strategy edge the orchestrator picked
    # for this task from the pheromone field ("" = default chain head).
    routing_edge: str = ""
    # step, recorded from the worker's result payloads. Shows which model
    # actually handled each pipeline stage.
    route: dict[str, str] = Field(default_factory=dict)
    # human approval gate: when the critic's verdict should park the task
    # for a human decision instead of auto-advancing.
    # always — every critique verdict parks the task
    # fail   — only a rejection parks it (instead of auto-revise)
    # never  — fully automatic (legacy behavior, default)
    gate: Literal["always", "fail", "never"] = "never"
    # set while the task sits parked at the CRITIQUE gate awaiting a
    # human approve/reject (meshctl gate or Telegram /approve /reject).
    needs_human: bool = False
    # WAIT_INPUT: the agent's clarifying question and the role that asked it.
    question: str = ""
    question_role: Role | None = None
    # WAIT_INPUT: optional answer options the asker offers (rendered as
    # numbered buttons; empty falls back to the Telegram default Yes/No).
    options: list[str] = Field(default_factory=list)
    # Cross-task ordering: ids this task waits for. While non-empty the task
    # stays in RECEIVED and is neither claimable nor dispatched; the
    # dependency sweep releases it once every id reached DONE and fails it
    # when one of them failed or was cancelled.
    waiting_on: list[str] = Field(default_factory=list)
    # claimable flag the submission asked for, restored on release (the task
    # is created non-claimable while it waits).
    release_claimable: bool = False
    # mesh-clarify: peer consult bookkeeping for the parked question.
    clarify_started: bool = False
    # Epoch seconds when the open round started (0 = not recorded).
    clarify_started_at: float = 0.0
    clarify_round: int = 0
    pending_consults: list[str] = Field(default_factory=list)
    peer_answers: dict[str, str] = Field(default_factory=dict)
    plan: PlannerOutput | None = None
    code: CoderOutput | None = None
    # Hammer-level cause of the latest coder run: [{tool, kind, detail,
    # repeats}]. Persisted with the output so the critic hop can SEE why the
    # coder produced no usable files instead of "claimed and absent". This is
    # the record that turns a blame-narrative into a diagnosable problem.
    code_failures: list[dict] = Field(default_factory=list)
    critique: CriticOutput | None = None
    acceptance: str = ""  # 15.4.5 gap 2: deterministic acceptance-check evidence
    # debate wiring: what the last critic rounds actually produced.
    # ``fruitless_rounds`` counts consecutive rounds without new verifiable
    # evidence; ``debate_stop`` is the trigger once the rule fired (empty while
    # the debate may continue). Written by the worker, read by the FSM.
    debate_issue_ids: list[str] = Field(default_factory=list)
    debate_code_fingerprint: str = ""
    debate_checks: list[str] = Field(default_factory=list)
    fruitless_rounds: int = 0
    debate_stop: str = ""
    # Checks that failed in the current round, cleared before the gates run.
    # Ids are ``<gate>:<target>`` so a repeat failure is recognisable as the
    # same check and a brand-new failure as evidence.
    failed_checks: list[str] = Field(default_factory=list)
    final_review: PlanStep | None = None
    step_results: dict[str, str] = Field(default_factory=dict)
    inflight: dict[str, dict[str, Any]] = Field(default_factory=dict)
    history: list[HistoryEntry] = Field(default_factory=list)
    seen_result_ids: list[str] = Field(default_factory=list)
    completed_commands: list[str] = Field(default_factory=list)
    completed_tool_calls: list[str] = Field(default_factory=list)
    tool_results: dict[str, str] = Field(default_factory=dict)
    last_action: dict[str, Any] | None = None
    # 15.4.3 attempt journal: one bounded note per failed attempt that
    # scheduled a retry (see memnc.journal); empty until a first retry.
    attempt_journal: list[dict[str, Any]] = Field(default_factory=list)
    created_at: str = Field(default_factory=now_iso)
    updated_at: str = Field(default_factory=now_iso)
    error: str | None = None

    def question_output(self, role: Role) -> str:
        """The clarifying question the role's latest output asks, if any."""
        output = {
            Role.PLANNER: self.plan,
            Role.CODER: self.code,
            Role.CRITIC: self.critique,
        }.get(role)
        if output is None:
            return ""
        return getattr(output, "question", "") or ""

    def record(self, event: str, detail: str = "") -> None:
        self.history.append(HistoryEntry(state=self.state, event=event, detail=detail))
        if len(self.history) > 100:
            self.history = self.history[-100:]
        self.updated_at = now_iso()


# --- digital twin + model management ------------------------------------


class GpuCardHealth(BaseModel):
    """One physical GPU card as probed (per-card, not summed)."""

    card: str = ""
    vram_free_mb: float = 0.0
    vram_total_mb: float = 0.0


class GpuHealth(BaseModel):
    """Live GPU numbers as measured (never from a registry JSON).

    Headline vram_free_mb/vram_total_mb is the WORST card on the node, not a
    sum — summing across cards masks a full GPU. The
    per-card truth is in `cards`.
    """

    vram_free_mb: float = 0.0
    vram_total_mb: float = 0.0
    vram_used_mb: float = 0.0
    temp_c: float | None = None
    cards: list[GpuCardHealth] = Field(default_factory=list)


class ModelEntry(BaseModel):
    """One model as observed on a node (loaded state, not registry state)."""

    loaded: bool = False
    vram_mb: float = 0.0
    load_s: float = 0.0
    tok_s: float = 0.0
    roles: list[str] = Field(default_factory=list)
    # capability matrix: served-model facts as reported by the backend
    # (/api/ps). Optional so older announces stay valid.
    context_length: int | None = None
    quantization: str | None = None


class LoadedModel(BaseModel):
    """One model as served on a node, as reported by the backend (/api/ps).

    capability matrix field set: the served name plus the facts the
    routing cost model needs (context length, quantization). The remaining
    fields mirror ModelEntry so a LoadedModel can be merged into the twin
    without loss.
    """

    name: str
    context_length: int | None = None
    quantization: str | None = None
    loaded: bool = True
    vram_mb: float = 0.0
    roles: list[str] = Field(default_factory=list)


class NodeHealth(BaseModel):
    """mesh.node.health payload: one node's live serving state.

    Carries the full capability matrix (docs/model-management.md):
    node id, roles, loaded models (name/context-length/quantization from
    /api/ps), VRAM totals, health flag/error and a timestamp. All
    additions are optional with defaults, so announces stay backward-
    compatible for subscribers that only read the original fields.
    """

    node: str = ""
    ts: str = Field(default_factory=now_iso)
    gpu: GpuHealth = Field(default_factory=GpuHealth)
    models: dict[str, ModelEntry] = Field(default_factory=dict)
    queue_depth: int = 0
    serving: str = "llauncher"
    healthy: bool = True
    # capability matrix additions (optional; announce stays backward-
    # compatible for subscribers that only read the fields above).
    node_id: str | None = None
    roles: list[str] = Field(default_factory=list)
    loaded_models: list[LoadedModel] = Field(default_factory=list)
    vram_total: int | None = None
    vram_used: int | None = None
    vram_free: int | None = None
    health_error: str | None = None
    timestamp: str | None = None


class AllocRequest(BaseModel):
    """mesh.alloc.request: planner asks for a node for one model."""

    model: str
    task_id: str = ""


class AllocResult(BaseModel):
    """mesh.alloc.request reply: the claim (first requester wins)."""

    ok: bool
    model: str
    node: str | None = None
    reason: str = ""
    fallback: str | None = None


class ModelIntentOp(StrEnum):
    LOAD = "load"
    UNLOAD = "unload"
    DRAIN = "drain"
    ENSURE = "ensure"


class ModelIntent(BaseModel):
    """mesh.model.intent request: mesh states demand, node executes."""

    op: ModelIntentOp
    model: str = ""
    node: str = ""


@dataclass(frozen=True)
class ResourceViewRequest:
    """mesh.resources.view request: asks the orchestrator for the twin.

    Carries the requester's role — the MM2 'view' gate is applied by the
    orchestrator — and an optional task_id for correlation.
    """

    role: str = ""
    task_id: str = ""


@dataclass(frozen=True)
class ResourceViewReply:
    """mesh.resources.view reply: the MODEL_MATRIX twin snapshot.

    ``nodes`` holds one dict per node: the NodeHealth fields plus a
    ``stale`` flag and ``age_s`` (seconds since the orchestrator last saw
    the node's health announce). On failure ``ok`` is False and ``error``
    carries the reason.
    """

    ok: bool = True
    nodes: list[dict] = field(default_factory=list)
    error: str = ""

    def to_json(self) -> str:
        return json.dumps(asdict(self))


MIN_REQUEST_PREFIX = 6


def resolve_request_id(prefix: str, request_ids: list[str]) -> tuple[str, list[str]]:
    """Resolve a model-request id or unique prefix; ("", candidates) when refused.

    An exact id wins. Otherwise the prefix must be at least MIN_REQUEST_PREFIX
    characters and match exactly one id, so an empty or one-character prefix
    can never approve the first request in the list.
    """
    prefix = prefix.lstrip("#").strip()
    if prefix in request_ids:
        return prefix, []
    if len(prefix) < MIN_REQUEST_PREFIX:
        return "", []
    matches = sorted({i for i in request_ids if i.startswith(prefix)})
    if len(matches) == 1:
        return matches[0], []
    return "", matches

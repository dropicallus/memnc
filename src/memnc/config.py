"""Environment-driven configuration shared by orchestrator, workers and MCP."""

from __future__ import annotations

import os
import shlex
import socket
from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from .schema import Role


def host_reachable_url(url: str, *, in_container: bool) -> str:
    """Map the compose-only hostname onto loopback for host-side tools.

    ``.env`` says ``http://host.docker.internal:8095`` (llauncher llama-server)
    because the workers run in containers. The same file is read by
    ``meshctl doctor`` on the host, where that name does not resolve: the
    inference probe fails with ``Name or service not known`` even when the
    backend is up.
    """
    if in_container:
        return url
    return url.replace("host.docker.internal", "127.0.0.1")


_UNSET = object()


def require_nkeys_seed(settings: Settings) -> str:
    """Return the configured NKey seed path or fail closed with a fixable error.

    The shared NATS token was removed; there is no unauthenticated or
    token fallback. Every transport client goes through this check so a
    missing seed is a clear configuration error, not an AttributeError or a
    retry storm.
    """
    seed_path = settings.nats_nkeys_seed
    if not seed_path:
        raise RuntimeError(
            "NATS_NKEYS_SEED is not set — the shared NATS token was removed. "
            "Set NATS_NKEYS_SEED to this node's NKey seed file "
            "(e.g. secrets/operator.nk for meshctl) (fail closed)."
        )
    if not os.path.isfile(seed_path):
        raise RuntimeError(
            f"NATS_NKEYS_SEED set to {seed_path!r} but the file does not "
            "exist — refusing to fall back to the shared token (fail closed)."
        )
    return seed_path


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        # A misspelled keyword in Settings(...) is a rollout bug, not a
        # harmless line: refuse to start instead of running on defaults that
        # nobody chose. `.env` is shared with docker-compose, which reads keys
        # this model does not own (NATS_BIND, PLANNER_INFERENCE_*), so only
        # variables that match a field are handed to validation.
        extra="forbid",
        dotenv_filtering="only_existing",
        case_sensitive=False,
    )

    def __init__(self, **values: object) -> None:
        """Build the settings, letting callers retarget the env file.

        ``_env_file`` is a pydantic-settings keyword rather than a field; under
        ``extra="forbid"`` it has to be routed away from the field validation
        so a test can point at a scratch file (``Settings(_env_file=None)``).
        """
        env_file = values.pop("_env_file", _UNSET)
        if env_file is _UNSET:
            super().__init__(**values)
        else:
            super().__init__(_env_file=env_file, **values)

    def model_post_init(self, __context: object) -> None:
        self.inference_base_url = host_reachable_url(
            self.inference_base_url, in_container=Path("/.dockerenv").exists()
        )

    # identity / transport
    role: Role = Role.CODER
    node_name: str = Field(default_factory=socket.gethostname)
    # Weak->strong routing: node that receives strong-retry tasks after a
    # weak node exhausts its attempt budget ("" = disabled).
    strong_node: str = ""
    # P4 slice 3: wake-on-backlog. When the backlog driver finds planned
    # work and wol_mac is set, it sends a WOL magic packet (throttled by
    # wol_min_interval_s) to wake the cold-reserve host ("" = disabled).
    wol_mac: str = ""
    wol_min_interval_s: float = 300.0

    # node capabilities advertised into the roster KV (roster.<node>).
    # node_vram_gb = VRAM the mesh may plan around (0 = unknown/none);
    # node_gpu = free-form label (e.g. "test-gpu-a").
    node_vram_gb: float = 0.0
    node_gpu: str = ""
    # Runner labels this host advertises, comma-separated
    # (``MEMNC_NODE_LABELS=gpu:amd,self-hosted``). A workflow job's ``runs-on``
    # is compared against them at claim time; nothing routes to this node.
    node_labels: str = ""
    nats_url: str = "nats://127.0.0.1:4222"
    # The shared NATS_TOKEN is gone. Transport identity is the
    # per-node NKey seed (nats_nkeys_seed); a legacy NATS_TOKEN env var is
    # rejected loudly by _reject_legacy_shared_token below, never ignored.
    # Topology (framework, not any specific host setup): nats_url accepts a
    # comma-separated seed list ("nats://a:4222,nats://b:4222") — the
    # client round-robins/reconnects across it. kv_replicas follows the
    # deployment topology: 1 = solo/duo (single JetStream), 3 = mesh
    # (Raft-replicated, needs a >=3-voter NATS cluster).
    nats_kv_replicas: int = 1
    # Connect retries: how often the first connect (and a reconnect after
    # a lost server) is tried before the process gives up, and the ceiling
    # of the linear backoff between attempts.
    nats_connect_attempts: int = 20
    nats_connect_backoff_max_s: float = 5.0
    # M11d: model-mediated API agent. Backend is pluggable — any
    # OpenAI-compatible /v1 endpoint works (local llauncher, trace-proxy,
    # LM Studio, cloud). agent_allowed_verbs is the fail-closed allowlist.
    agent_llm_base_url: str = "http://127.0.0.1:4000/v1"
    agent_llm_model: str = "local"

    # Backend lifecycle (memnc.control): adapters own the process side, memnc
    # owns the contract. llauncher_bin is looked up on PATH; ollama_url is the
    # daemon's native API (not the /v1 shim).
    llauncher_bin: str = "llauncher"
    ollama_url: str = "http://127.0.0.1:11434"
    ollama_unit: str = "ollama.service"

    # Compose/containers: a container counts as a backend only if it carries
    # docker_label, is named in docker_backends (comma list), or runs a known
    # inference-server image. That keeps mesh infra (nats, workers) out of the
    # backend list without hardcoding names.
    docker_bin: str = "docker"
    docker_label: str = "memnc.backend"
    docker_backends: str = ""

    # Native llama-server processes. llamacpp_units lists systemd user units
    # that should appear even while stopped (start/restart need a unit; a
    # hand-started process can only be stopped).
    llamacpp_bin: str = "llama-server"
    llamacpp_units: str = ""

    @property
    def nats_servers(self) -> list[str]:
        """Split NATS_URL into a server pool (comma-separated seed list)."""
        return [u.strip() for u in self.nats_url.split(",") if u.strip()]

    @property
    def label_list(self) -> list[str]:
        """Runner labels this host offers, in claim order (no duplicates)."""
        seen: list[str] = []
        for part in self.node_labels.replace(",", " ").split():
            if part not in seen:
                seen.append(part)
        return seen

    # 14.13 step 5: experience-driven claim gate. A server whose own track
    # record (from deposited observations) is below claim_synergy_min_ratio
    # with at least claim_synergy_min_samples stops claiming that role —
    # the mesh routes by its own history, no central scheduler.
    claim_synergy_gate: bool = True
    claim_synergy_min_samples: int = 3
    claim_synergy_min_ratio: float = Field(default=0.3, ge=0.0, le=1.0)
    # Only the most recent N observations per server feed the gate, so a
    # benched server can earn its way back instead of staying dead forever.
    claim_synergy_window: int = 20
    # After this long without a new observation a benched server may try one
    # probe claim; otherwise the gate deadlocks (no claim -> no evidence).
    claim_synergy_cooldown_s: int = 1800
    # 14.14: readiness probe. Liveness (a running worker process) says nothing
    # about the inference backend: a node whose :8095 is down still heartbeats
    # and would claim work it cannot run. Each worker therefore probes its own
    # model endpoint before advertising/claiming; an unready node is skipped by
    # both the claim loop and the orchestrator's route selection.
    backend_probe_ttl_s: float = Field(default=15.0, ge=0.0)
    backend_probe_timeout_s: float = Field(default=4.0, gt=0.0)
    # A node with no backend at all (pure orchestrator, CI) can opt out.
    backend_probe_enabled: bool = True
    # When a worker-driven self-pipeline step dies on a hard model fault
    # (unreachable backend, HTTP 404/5xx, timeout), the worker releases the
    # claim and the task goes back into the pool instead of failing terminal.
    # See docs/instance-pool-fallback.md.
    model_fault_recycle: bool = True
    # While a worker waits out a model fault, it stops claiming this role (any
    # task) so the remaining instances get the re-claimed task first.
    model_fault_cooldown_s: float = Field(default=120.0, ge=0)
    # P4 slice 2 (node update logic): when enabled, a worker refuses any
    # dispatch command whose mesh_version differs from its own code
    # fingerprint — stale nodes stop claiming until they upgrade.
    enforce_node_version: bool = False
    agent_allowed_verbs: str = (
        "task.list,task.detail,node.list,node.detail,"
        "cap.list,grant.list,trust.list,ledger.read,task.submit"
    )
    # H4: per-node NKey identity. When set, this seed file replaces the
    # shared token entirely (transport-level identity binding); the token
    # is then ignored. Fail closed: a configured seed path must exist.
    nats_nkeys_seed: str | None = None
    stream_name: str = "MESH"
    kv_bucket: str = "workflow_state"
    nats_name: str | None = None

    # capability gate. When enabled, registry writes require an
    # orchestrator-issued grant (deny-by-default, see memnc/acl.py).
    # Default off so local dev/test meshes stay friction-free; compose
    # and any multi-node deployment set MESH_GATE=1.
    mesh_gate: bool = False
    # Grant bootstrap: comma-separated glob patterns of node names whose
    # heartbeat automatically earns their agents a CHAIN grant (e.g.
    # "node-b-*"). Empty = no auto-grant; manual `meshctl grant` only.
    grant_nodes: str = ""

    @model_validator(mode="before")
    @classmethod
    def _reject_legacy_shared_token(cls, data):
        """Fail loudly on the removed shared NATS_TOKEN.

        An existing deployment that still exports NATS_TOKEN (or leaves it in
        .env) must not silently start without transport auth: raise with
        migration instructions instead of falling back to anything.
        """
        if os.environ.get("NATS_TOKEN"):
            raise RuntimeError(
                "NATS_TOKEN is set but the shared NATS token was removed. "
                "Migrate to NKey mode: set NATS_CONF "
                "(server config, e.g. secrets/nats.conf from "
                "scripts/gen_nkeys.py) and per-node NATS_NKEYS_SEED, then "
                "unset NATS_TOKEN."
            )
        if isinstance(data, dict):
            for key in data:
                if str(key).lower() == "nats_token":
                    raise RuntimeError(
                        "Settings(nats_token=...) was removed with the shared "
                        "NATS token; use NATS_CONF + "
                        "NATS_NKEYS_SEED (NKey mode) instead."
                    )
        return data

    @field_validator(
        "inference_fallback_provider",
        "inference_fallback_api_key",
        "inference_api_key",
        "nats_name",
        mode="before",
    )
    @classmethod
    def _empty_str_to_none(cls, v):
        """Compose interpolates unset vars as '' — treat that as unset."""
        if v == "":
            return None
        return v

    @field_validator("log_level", mode="before")
    @classmethod
    def _upper_log_level(cls, v):
        """setup_logging has always upper-cased the level; keep "info" valid."""
        return v.upper() if isinstance(v, str) else v

    @field_validator("nats_kv_replicas")
    @classmethod
    def _kv_replicas_topology(cls, v: int) -> int:
        if v not in (1, 3):
            raise ValueError("must be 1 (solo/duo) or 3 (Raft-replicated mesh)")
        return v

    @model_validator(mode="after")
    def _claim_outlives_a_legitimate_step(self) -> Settings:
        floor = self.critic_timeout_s + self.orchestrator_grace_s
        if self.claim_ttl_s is None:
            # Self-adapting default instead of a fixed constant: a deployment
            # that raises CRITIC_TIMEOUT_S but leaves CLAIM_TTL_S unset must
            # not trip its own validation (a pure-default config can never
            # crash). Keep 900 as the floor so standard configs behave as
            # before; large critic timeouts push the TTL to 2x the step
            # ceiling so the reaper cannot free a live claim.
            self.claim_ttl_s = max(900.0, float(floor) * 2.0)
            return self
        if self.claim_ttl_s <= floor:
            raise ValueError(
                f"claim_ttl_s ({self.claim_ttl_s:g}) must exceed critic_timeout_s + "
                f"orchestrator_grace_s ({floor:g})"
            )
        return self

    # workspace / tools
    workspace_root: Path = Path("/workspace")
    # Worktree sandbox: when on, the in-proc coder writes its artifacts
    # into a fresh git worktree (a real checkout from WORKTREE_REPO_ROOT),
    # commits them on a per-task branch and merges --no-ff back into the
    # repo's current branch. DONE is only reported once the task commit is
    # actually reachable from HEAD. Requires WORKTREE_REPO_ROOT to point at a
    # valid git repository. Off by default so an unready deploy keeps the
    # legacy direct-write behaviour.
    worktree_sandbox: bool = False
    worktree_repo_root: Path | None = None
    # Parent directory for task worktrees. None keeps the historical default
    # (``/tmp``) so an existing deploy is unchanged.
    worktree_root: Path | None = None
    mcp_enabled: bool = True
    allow_shell: bool = True
    shell_timeout_s: int = 120
    max_output_bytes: int = 65_536
    max_tool_steps: int = 12
    # The planner is a decomposition step, not an investigation: every extra tool
    # loop costs a 30 s model turn. The prompt asked for "at most 3 tool calls"
    # and models still ran to the 24-step ceiling, so the budget is enforced here.
    planner_max_tool_steps: int = 3

    # workflow
    max_concurrency: int = 1
    max_revisions: int = 3
    max_attempts: int = 3
    # mesh-clarify: consult the peer roles once before a question goes
    # to the human; peers that do not answer within the timeout are declined.
    max_clarify_rounds: int = 1
    clarify_timeout_s: int = 120
    planner_timeout_s: int = 180
    coder_timeout_s: int = 600
    # Harness for the coder role: "inproc" (default, the worker's own tool
    # loop), "opencode" or "pi" (external CLIs against the workspace). All
    # harnesses share one contract (memnc.harnesses.Harness), so weak->strong
    # handoff stays routing policy. A single task may override it via its
    # "harness" field — the choice belongs to the caller, not the image.
    harness_coder: Literal["discuss", "inproc", "opencode", "pi"] = "inproc"
    # Claim/command concurrency per worker process. The serving layer exposes
    # N parallel slots (strata: parallel 4); one task per process cannot fill
    # them, so a node bundle may run N tasks at once — each in its own git
    # worktree, one pi/opencode process per slot.
    max_concurrency: int = Field(default=1, ge=1, le=16)
    # Branch-cap drain gate: maximum number of simultaneously OPEN (unmerged)
    # ``mem-*`` task branches before the driver stops claiming new work. The
    # worker creates one branch per task and never merges them, so without this
    # cap they accumulate (106 had accumulated). At the cap the
    # driver blocks new claims and instead ensures a cleanup task
    # (BacklogTask.cleanup=True) is queued; that task is exempt from the gate
    # (drain priority) so the cap can never deadlock against its own trigger.
    # ``0`` disables the gate entirely (no behaviour change). See memnc.branch_cap.
    branch_cap: int = 3
    # Ref the "landed" comparison uses to decide which mem-* branches are still
    # open (not yet merged into the integration branch).
    branch_main_ref: str = "main"
    # Opt-in deadlock escape hatch: when the cap is exceeded and no cleanup can
    # make progress, park (rename to ``parked/mem-*``, recoverable) the oldest
    # open branches to drop the count. Default OFF — parking unmerged work is
    # semi-destructive, so the operator decides. See memnc.branch_cap.
    branch_auto_park: bool = False
    # DiscussHarness (14.14 item 4): models that debate the coder prompt as
    # text before one winner is executed by the in-proc tool loop. JSON env
    # list; empty falls back to [model_coder] (single-proposal degenerate case).
    discuss_models: list[str] = []
    # Judge for the debate; empty uses the first discuss model.
    judge_model: str = ""
    # Score panel: independent blind judges with log-odds pooling and
    # ledger weights. Off by default; opt-in per node.
    judge_panel: bool = False
    critic_timeout_s: int = 180
    orchestrator_grace_s: int = 30
    # 15.4.5 gap: a CAS claim whose worker died (restart/crash) must not
    # orphan the task. The reaper frees claims older than this many seconds;
    # must comfortably exceed the longest legitimate step
    # (critic_timeout_s + orchestrator_grace_s).
    claim_ttl_s: float | None = None
    # Lease by liveness: a claim whose node has been silent this long is
    # released immediately instead of waiting for claim_ttl_s. Workers beat
    # every 20 s, so 90 s = three missed beats.
    heartbeat_stale_s: float = 90.0
    # A fan-out parent parks in CODING until every subtask is terminal. Without
    # its own deadline one subtask that never finishes pins the parent forever
    # (and every parent above it). The park carries at_epoch + this timeout so
    # the timeout reaper can fail it with a reason.
    fanout_wait_s: float = 3600.0
    # A dead claim is requeued at most this often. Past the cap the task fails
    # instead of cycling planner->coder->reap forever.
    max_reaps: int = 6
    apply_artifacts: bool = True
    max_artifact_bytes: int = 200_000
    # Cross-node artifact transfer: the node that harvested a task publishes
    # the changed files and their deletions into a NATS object store; another
    # node imports the newest revision into its own worktree, so a critic never
    # inspects an untouched tree while the coder's work sits on a different
    # host. Files travel as bytes, so binary output survives the trip.
    artifact_transfer: bool = True
    artifact_bucket: str = "memnc-artifacts"
    artifact_max_file_bytes: int = 2 * 1024 * 1024
    artifact_max_bytes: int = 8 * 1024 * 1024
    # Writable private directory for importing another node's revision. None
    # disables import: the shared checkout is never a target, because writing
    # there rewrites the tree a human reviews.
    artifact_import_root: Path | None = None
    # Revisions kept per task. Enough to debug the last steps of a stuck task,
    # few enough that a loop cannot fill the bucket.
    artifact_keep: int = 20

    # agents as submitters + ledger-based self-claiming
    # max_submit_depth = how deep agent-initiated resubmissions may nest
    # (depth 0 = top task; a submission is rejected when depth >= limit).
    max_submit_depth: int = 2
    # When set, workers poll the ledger and CAS-claim claimable RECEIVED
    # tasks themselves instead of waiting for orchestrator dispatch.
    mesh_claim: bool = False
    claim_poll_s: float = Field(default=5.0, gt=0)
    # claimed tasks run their pipeline worker-driven — the finishing
    # worker advances the snapshot itself; the orchestrator is a spectator.
    self_pipeline: bool = True
    # Structured message tuples (docs/roadmap.md): when on, the
    # orchestrator attaches a MessageTuple to every dispatch payload and the
    # worker renders the prompt as MESSAGE/BACKGROUND/INTERMEDIATE OUTPUT
    # sections instead of re-derived prose. Off = byte-identical arm C.
    tuple_prompts: bool = False
    # 15.3 item 5: experience store producers. Path of the file-backed
    # ExperienceStore; observation deposits append success/failure bullets
    # only when the flag is on (opt-in, like tuple_prompts).
    # 15.4.5 DONE-gate hardening: when on, a DONE transition requires at
    # least one executed command or tool call on the snapshot. Opt-in per
    # deployment (DONE_REQUIRES_ACTIVITY=1): pure writing tasks legitimately
    # finish with zero tools.
    done_requires_activity: bool = False

    # 15.4.5 gap 2: after the critic verdict, run deterministic acceptance
    # checks parsed from the plan's per-step ``acceptance`` fields. A failing
    # check blocks the verdict from standing and drives the revision loop
    # with the check output as the issue text. No-op when no plan step
    # carries parseable criteria.
    acceptance_gate: bool = True

    # Deterministic plan gate: a plan whose file-changing steps carry no
    # parseable acceptance criterion is rejected at intake and sent back to
    # the planner with the offending steps instead of being executed on the
    # critic's opinion alone. This is what makes "no machine-checkable
    # criterion" a hard mistake rather than a prompt suggestion.
    require_plan_acceptance: bool = True

    # 15.4.3 error-aware retry: on a model-level failure (timeout / 5xx /
    # invalid output) the orchestrator rotates the failed role to another
    # advertised model from the roster instead of re-picking the broken one.
    # Human retry intent (model_override) always wins.
    model_rotate_on_fail: bool = True
    # Rotation gate: filters rotation picks against the serving twin
    # (ModelManager -> NodeHealth). A model is selectable only if a fresh node
    # has already loaded it OR its (known) size fits the free VRAM of a fresh
    # node. Without a fresh twin (no health reports) nothing is blocked, which
    # is the same behaviour as with the flag off, so a deploy without serving
    # infrastructure keeps working.
    model_rotate_serve_aware: bool = True
    # Rotation escalation: after this many ensure attempts the rotation
    # publishes an ENSURE intent (mesh.model.intent) when the serve-aware gate
    # leaves no candidate, so a ModelManager can start a matching model at
    # runtime. Fail-soft: without the intent channel (no publish_model_intent)
    # nothing is sent and the rotation behaves as with the flag off.
    model_rotate_ensure_on_stall: bool = True
    # Ship-gate V2 (docs/roadmap.md): mechanical deliverable
    # checks, opt-in like done_requires_activity. 0 = check off.
    verify_min_lines: int = 1
    verify_min_files: int = 1
    # Model management twin: staleness kills a node in the
    # allocation matrix; the model_manager announces health on this interval.
    twin_stale_s: int = 30
    # Q4 positive test gate: even when the critic approves, run the pytest
    # tests that cover the changed python modules and let real failures
    # override the approval. Fills the asymmetry where a wrong approval
    # (topic-bug / fabricated sync-nc module) sailed through because the old
    # verify-gate bailed at `if critique.approved: return`.
    positive_test_gate: bool = True
    health_interval_s: int = 5
    # llauncher MCP server command line (stdio), run by the model_manager.
    # Real default per Hermes config: <venv python> -m llauncher.mcp_server.
    llauncher_mcp_cmd: str = (
        "~/.hermes/tools/llauncher/venv/bin/python -m llauncher.mcp_server"
    )

    def mcp_argv(self) -> list[str]:
        """Split llauncher_mcp_cmd into argv, expanding ~ in argv[0]."""
        argv = shlex.split(self.llauncher_mcp_cmd)
        if not argv:
            raise ValueError("llauncher_mcp_cmd is empty")
        argv[0] = str(Path(argv[0]).expanduser())
        return argv
    experience_store_path: str = "data/experience-store.json"
    # 14.13 Step 6: the dreaming job is dormant until the operator flips
    # this flag (the human sign-off the roadmap design asks for).
    dreaming_enabled: bool = False
    experience_from_observations: bool = False
    # 14.15.10: pheromone evaporation. The orchestrator applies decay every
    # pheromone_decay_interval_s seconds (0 disables the job); rho is the
    # fraction of accumulated pheromone that evaporates per interval.
    pheromone_decay_interval_s: int = 3600
    pheromone_rho: float = 0.1
    # 14.15.10 selection consumption: consult the pheromone field when a task
    # starts (and re-select after a failed verify) so measured success/cost
    # data, not config, picks the strategy edge. weak_planner discounts
    # planner-heavy edges while no planner-grade model is registered.
    pheromone_select: bool = True
    pheromone_weak_planner: bool = True

    # inference (external runtime) — served by per-node llauncher/llama-server.
    # Ollama was removed as serving layer (issue #112); default is the OpenAI-
    # compatible lane on :8095 (qwen36-a3b-coderx). Provider stays a literal of
    # both values to keep the client support for forward use on other hosts.
    inference_provider: Literal["ollama", "openai"] = "openai"
    inference_base_url: str = "http://localhost:8095"
    inference_api_key: SecretStr | None = None
    inference_timeout_s: float = 180.0
    inference_max_retries: int = 3
    # Fallback inference (e.g. a peer node's local runtime) used when the
    # primary is unreachable. Empty provider disables the fallback.
    inference_fallback_provider: Literal["ollama", "openai"] | None = None
    inference_fallback_base_url: str = ""
    inference_fallback_api_key: SecretStr | None = None
    # "primary=fallback,primary2=fallback2" model name remapping.
    inference_fallback_model_map: str = ""
    model_planner: str = "qwen36-a3b-32k"
    model_coder: str = "qwen36-a3b-32k"
    model_critic: str = "llama3.1:8b"
    num_ctx: int = 8192
    num_predict: int = 4096
    # model pull whitelist. fnmatch patterns ("qwen*", "gemma-4-31b").
    # Empty list = the pull path is closed (pull decisions are acknowledged
    # but refused); loaded/disk models keep working without any entry.
    model_pull_whitelist: list[str] = Field(default_factory=list)
    # 15.4.6 VRAM fit gate: reject loads that fit no card; MoE models that
    # need a hot expert cache only schedule on nodes declaring capability.
    vram_fit_gate: bool = True
    moe_hot_cache_capable: bool = False
    moe_hot_cache_models: list[str] = Field(default_factory=list)
    # consecutive critic rejections before a retirement proposal is raised.
    retire_threshold: int = 3
    # critic-coder deadlock streak. When the streak of
    # consecutive rejections reaches this many, the task escalates through the
    # review ladder (ask/consult) instead of a silent retry. 0 keeps the
    # current behavior: retirement proposals only, no escalation.
    deadlock_streak_threshold: int = 0
    # stuck-work escalation on no-progress requeue. Off by default;
    # when on, a task reaped for requeue more than once records a
    # stuck_escalation ledger event and parks on the ask path instead of
    # being requeued silently.
    stuck_escalation: bool = False
    # review-ladder knobs. Cloud is opt-in and only ever
    # the last rung; an empty model name keeps the default delegate target.
    escalation_max_revisions: int = 2
    escalation_cloud_model: str = ""
    # roadmap #2: larger model to escalate the planner to once the primary
    # planner is unhealthy/retired. Bolt-74B-A9B (9B active params) -- the
    # verified-in-VRAM escalation choice.
    planner_escalation_model: str = "hf.co/nvidia/NVIDIA-Nemotron-3.5-Bolt-74B-A9B-24GB-GGUF:latest"
    # roadmap #1: adaptive budgets. When enabled, planner_timeout_s and
    # planner_max_tool_steps are the *initial* values only; the mesh learns
    # the actual budget from outcome feedback and persists it.
    adaptive_budgets: bool = True
    # When on, every step records one outcome against its node:model route;
    # model rotation, failure card suggestion and dispatch-time model choice
    # read the profiles (Thompson over proven routes, a 5 % candidate share).
    # Off by default: routing is unchanged until a node opts in.
    capacity_routing: bool = False
    # Capacity tuning knobs: candidate probation length, Wilson-bound
    # confidence and evidence half-life. Probation (20) and z (1.96) match
    # capacity.py's module constants; the half-life default is 30 days here,
    # longer than the seven-day module default. These values reach the
    # lifecycle through ``capacity.Policy.from_settings``; unset env vars keep
    # the module constants.
    capacity_probation_tasks: int = Field(default=20, ge=1, le=10000)
    capacity_wilson_z: float = Field(default=1.96, gt=0.0, le=10.0)
    capacity_half_life_days: float = Field(default=30.0, gt=0.0, le=3650.0)
    # Thompson prior units: one pseudo-count unit per this many role steps
    # and per this many seconds of role timeout.
    routing_prior_steps_per_unit: float = Field(default=4.0, gt=0.0)
    routing_prior_timeout_unit_s: float = Field(default=600.0, gt=0.0)
    # Reaper escalation: a task whose worker died this many times is parked
    # for a human instead of being retried again.
    reap_escalation_after: int = Field(default=2, ge=1, le=100)

    log_level: Literal[
        "CRITICAL", "FATAL", "ERROR", "WARN", "WARNING", "INFO", "DEBUG", "NOTSET"
    ] = "INFO"
    # Bench checkers import model-written code. Off by default; a node that
    # runs bench with untrusted output turns this on to run each checker in a
    # child process with a minimal environment and a wall-clock limit.
    bench_isolate: bool = False

    # read-only Telegram observer. Empty TELEGRAM_ALLOW = mirror to nobody
    # (the observer refuses to start, so a leaked token alone does nothing).
    telegram_bot_token: SecretStr | None = None
    telegram_allow: str = ""
    telegram_allow_users: str = ""
    telegram_poll_s: int = 25
    telegram_verbose: bool = False
    # Quieter digest: suppress routine progress-state transitions (RECEIVED/
    # PLANNING/CODING/CRITIQUE/REVISE); only terminal + WAIT_INPUT + failure
    # details still broadcast. Set TELEGRAM_QUIET_PROGRESS=0 for the full stream.
    telegram_quiet_progress: bool = True
    telegram_roster_updates: bool = False
    telegram_pending_requests: bool = False
    # Escalate parked work as a DM once it has waited longer than
    # console_view.PARK_ALERT_AFTER_S (10 min). On by default -- this is the
    # one push the operator cannot afford to miss; deduped per task.
    telegram_park_alerts: bool = True
    # Agent-first questions: the steering agent answers a parked clarifying
    # question; the operator only sees the escalation when it stays parked
    # longer than park_alert_after_s. Default True: push
    # the question card to the operator immediately — cards now carry
    # numbered options + a free-text button, so they are actionable as-is.
    # Set TELEGRAM_QUESTION_CARDS=0 to go back to agent-first handling.
    telegram_question_cards: bool = True
    telegram_park_alert_after_s: int = 600

    def model_for(self, role: Role) -> str:
        return {
            Role.PLANNER: self.model_planner,
            Role.CODER: self.model_coder,
            Role.CRITIC: self.model_critic,
        }[role]

    def timeout_for(self, role: Role) -> int:
        return {
            Role.PLANNER: self.planner_timeout_s,
            Role.CODER: self.coder_timeout_s,
            Role.CRITIC: self.critic_timeout_s,
        }[role]

    def models(self) -> dict[Role, str]:
        return {role: self.model_for(role) for role in Role}


def secret_text(value: SecretStr | None) -> str | None:
    """Plain value of a secret field; unset and empty both mean \"not set\".

    Secrets stay wrapped so ``repr(Settings())`` and any log line that prints
    the whole model cannot leak them. Call sites go through this function so
    \"not configured\" keeps a single definition.
    """
    if value is None:
        return None
    return value.get_secret_value() or None


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()

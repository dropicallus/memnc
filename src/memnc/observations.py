"""Observation deposit: the write unit of the mesh's experiential graph.

Design origin: eclipse-score/mcp-servers `libs/score-context`
(ContextDelta + Provenance) and `packages/context-discipline`
(OutcomeRecord). Plan reference: docs/plan.md section 14.12.

This slice defines the *schema* only — what a worker/orchestrator can
deposit about a finished task. Persisting observations into a graph
store and the trace-following attention are later slices (steps
2+). Schema versioning is mandatory: old payloads must never silently
distort ranking (open point (c)).
"""

from __future__ import annotations

from itertools import combinations

from pydantic import BaseModel, Field

from memnc.schema import TERMINAL_STATES, TaskSnapshot, now_iso
from memnc.taskclass import task_class

OBSERVATION_SCHEMA_VERSION = 2

# Dedicated KV bucket for the experience graph.
# NOTE: KV *bucket* names must not contain dots (keys may); "mesh.observations"
# from the plan sketch would raise InvalidBucketNameError on connect.
OBSERVATIONS_BUCKET = "mesh_observations"

# KV charset is [-_./a-zA-Z0-9]; cooperation edge ids use "|" and "+" which
# are both safe, and models are joined with a fixed separator.
_PAIR_SEP = "|+|"


class TaskObservation(BaseModel):
    """One finished task as experienced by the mesh.

    Everything here is already recorded on the TaskSnapshot;
    this model is the normalized, versioned projection of it.
    """

    schema_version: int = OBSERVATION_SCHEMA_VERSION
    task_id: str
    trace_id: str
    task: str
    # outcome: task terminal state (done / failed / cancelled)
    outcome: str
    # route: role -> "node:model", exactly as recorded on the snapshot
    route: dict[str, str] = Field(default_factory=dict)
    # Strategy edge the orchestrator selected for this task (14.15.10). This is
    # the learning label: pheromone cells are folded from observations, so the
    # edge must live in the event log itself. Empty = not recorded (old rows).
    edge: str = ""
    # Aggregation key of the learning field (memnc.taskclass). Stored, not
    # re-derived, so a future classifier change never rewrites history.
    task_class: str = ""
    # Per-task token spend when known; 0 means "not measured" and eta falls
    # back to the static cost prior.
    tokens: int = 0
    harness: str = ""
    revisions: int = 0
    critic_verdict: str | None = None
    critique_summary: str = ""
    error: str | None = None
    origin_node: str = ""
    observed_at: str = Field(default_factory=now_iso)

    def model_names(self) -> list[str]:
        """Distinct models that served on this task, sorted for stability."""
        models = {r.split(":", 1)[-1] for r in self.route.values() if ":" in r}
        return sorted(models)

    def synergy_pairs(self) -> list[str]:
        """Unordered cooperation pairs ("a|+|b") of distinct models.

        Same model on two roles produces no self-edge.
        """
        return [_PAIR_SEP.join(pair) for pair in combinations(self.model_names(), 2)]

    def kv_id(self) -> str:
        """KV-safe observation id (charset [-_./a-zA-Z0-9])."""
        return f"obs.{self.task_id}.{self.schema_version}"


def format_observations(
    observations: list[TaskObservation],
    model_filter: str | None = None,
    limit: int = 10,
) -> str:
    """Human trace view (14.13 step 2): latest observations, newest first.

    model_filter keeps only observations where the model served in any role.
    """
    if model_filter:
        needle = model_filter.lower()
        observations = [o for o in observations if needle in [m.lower() for m in o.model_names()]]
    if not observations:
        return "no observations"
    out = ["task | outcome | route | rev | at"]
    for o in sorted(observations, key=lambda o: o.observed_at, reverse=True)[:limit]:
        route = ",".join(f"{role}:{o.route[role]}" for role in sorted(o.route)) or "-"
        out.append(f"{o.task_id} | {o.outcome} | {route} | {o.revisions} | {o.observed_at}")
    return "\n".join(out)


def _snapshot_token_total(snapshot: TaskSnapshot) -> int:
    """Task token spend from the snapshot, defensive across snapshot shapes.

    Prefers the split prompt/completion counters (OpenTelemetry GenAI names);
    falls back to a single total token field; snapshots carrying neither
    (older rows) yield 0, which TaskObservation documents as "not measured".
    """
    prompt = int(getattr(snapshot, "prompt_tokens", 0) or 0)
    completion = int(getattr(snapshot, "completion_tokens", 0) or 0)
    if prompt or completion:
        return prompt + completion
    total = getattr(snapshot, "tokens", None)
    return int(total) if total is not None else 0


def observation_from_snapshot(snapshot: TaskSnapshot) -> TaskObservation | None:
    """Build an observation from a terminal task snapshot.

    Returns None when there is nothing to learn from: the task never
    executed a step (no route recorded) or has not reached a terminal
    state yet. Non-terminal snapshots are not observed — the outcome is
    not final.
    """
    if snapshot.state not in TERMINAL_STATES:
        return None
    if not snapshot.route:
        return None
    critique = snapshot.critique
    return TaskObservation(
        task_id=snapshot.task_id,
        trace_id=snapshot.trace_id,
        task=snapshot.task,
        outcome=snapshot.state.value.lower(),
        route=dict(snapshot.route),
        edge=snapshot.routing_edge,
        task_class=task_class(snapshot.task),
        harness=snapshot.harness,
        revisions=snapshot.revisions,
        tokens=_snapshot_token_total(snapshot),
        critic_verdict=(("approved" if critique.approved else "rejected") if critique else None),
        critique_summary=(critique.summary if critique else ""),
        error=snapshot.error,
        origin_node=snapshot.origin_node,
    )

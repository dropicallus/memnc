"""Worker coupling of the learned per-model+role budget (roadmap #1).

The pure apply_outcome() logic is covered in test_adaptive.py. Here we verify
the *wiring*: a run's result is classified, the budget is shifted, and it is
written back under the actually-used model (override wins) + role, partitioned
via budget_key so a model switch starts fresh.
"""
from __future__ import annotations

from memnc.adaptive import Outcome, StepBudget, initial_budget_for
from memnc.config import Settings
from memnc.roles import Role
from memnc.schema import Envelope, Kind, ResultPayload
from memnc.worker import Worker, _outcome_of


class FakeBus:
    """Config-free bus double: just records budget writes, never touches KV."""

    def __init__(self):
        self.written = {}

    async def get_budget(self, model, role):
        return initial_budget_for(role)

    async def put_budget(self, model, role, budget):
        self.written[(model, role)] = budget

    async def connect(self):
        return None

    async def close(self):
        return None


def _envelope(role: Role, model_override: str | None = None) -> Envelope:
    payload = {}
    if model_override:
        payload["model_override"] = model_override
    return Envelope(
        task_id="t",
        trace_id="tr",
        kind=Kind.COMMAND,
        role=role,
        payload=payload,
    )


def _result(ok: bool, error: str | None = None) -> ResultPayload:
    return ResultPayload(ok=ok, error=error)


def test_outcome_classifies_success_timeout_and_step_limit():
    assert _outcome_of(_result(ok=True)) == Outcome.SUCCESS
    assert _outcome_of(_result(ok=False, error="worker timed out")) == Outcome.TIMEOUT
    assert _outcome_of(_result(ok=False, error="timeout after 20s")) == Outcome.TIMEOUT
    # Any other failure is taken as a step-limit miss (budget ramp-up).
    assert _outcome_of(_result(ok=False, error="model hallucinated")) == Outcome.STEP_LIMIT


async def test_feedback_writes_shifted_budget_under_active_model_and_role():
    bus = FakeBus()
    worker = Worker(settings=Settings(), bus=bus)
    # Override wins: budget must be keyed by the override, not the role default.
    envelope = _envelope(Role.PLANNER, model_override="llama3.2:3b")
    budget = StepBudget(steps=5, timeout_s=300)
    await worker._feedback_budget(envelope, budget, _result(ok=True))

    # SUCCESS ramps down (5->4 steps, 300->270s) under override model + role.
    assert bus.written == {
        ("llama3.2:3b", Role.PLANNER.value): StepBudget(steps=4, timeout_s=270)
    }


async def test_feedback_uses_role_default_when_no_override():
    bus = FakeBus()
    worker = Worker(settings=Settings(), bus=bus)
    envelope = _envelope(Role.CRITIC)
    budget = StepBudget(steps=5, timeout_s=300)
    await worker._feedback_budget(envelope, budget, _result(ok=False, error="timed out"))

    # TIMEOUT ramps up (5->6 steps); timeout unchanged for step_limit? no: TIMEOUT.
    model, role = next(iter(bus.written))
    assert model == worker.settings.model_for(Role.CRITIC)
    assert role == Role.CRITIC.value
    assert bus.written[(model, role)].steps == budget.steps + 1


async def test_feedback_skips_write_when_budget_stable():
    bus = FakeBus()
    worker = Worker(settings=Settings(), bus=bus)
    envelope = _envelope(Role.CODER)
    # Already at the floor: another SUCCESS must not change anything.
    budget = StepBudget(steps=1, timeout_s=60)
    await worker._feedback_budget(envelope, budget, _result(ok=True))

    assert bus.written == {}
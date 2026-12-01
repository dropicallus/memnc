"""Learning timeouts and tool-step budgets (roadmap #1).

Instead of the fixed ``planner_timeout_s=180`` / ``planner_max_tool_steps=3``
config constants, the mesh *learns* a per-role budget from observed outcome
feedback: a task that succeeds within its budget gets a *shorter* next
budget (ramp down), a task that fails on timeout or hits the step ceiling
gets a *longer* next budget (ramp up). Budgets are clamped between a floor
and a ceiling so the system can't spin to absurd values.

Pure, stateless, and fully testable: callers persist the returned budget
through the existing reputation/history path and feed the observed outcome
back here on completion.
"""

from __future__ import annotations

import json
import logging
import os
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path

log = logging.getLogger(__name__)


class Outcome(StrEnum):
    SUCCESS = "success"          # finished within budget
    TIMEOUT = "timeout"          # ran past budget / model turn timed out
    STEP_LIMIT = "step_limit"    # hit the tool-step ceiling


@dataclass(frozen=True)
class StepBudget:
    """A learned budget for one role."""

    steps: int
    timeout_s: int


# Learned-budget bounds (matches the roadmap's stated ranges).
MIN_STEPS = 1
MAX_STEPS = 10
MIN_TIMEOUT_S = 60
# Must exceed the wall-clock cost of a full completion: 26B reasoning models on
# 2x RX 6800 XT at ~20-40 tok/s decode a full num_predict=32768 turn in 15-27
# minutes, so a single worker step can legitimately take >600s. A 600s cap
# makes every long inference look like a timeout and collapses the learned
# budget; the ceiling must let a real inference finish.
MAX_TIMEOUT_S = 3600

# How strongly one observation moves the budget.
STEPS_DELTA = 1
TIMEOUT_DELTA_S = 30

# Where the learned budgets persist (host state, like ~/.memnc/models).
DEFAULT_STATE_DIR = Path.home() / ".memnc"
BUDGET_FILE = "learned-budgets.json"


def apply_outcome(
    current: StepBudget,
    outcome: Outcome,
    *,
    min_steps: int = MIN_STEPS,
    max_steps: int = MAX_STEPS,
    min_timeout_s: int = MIN_TIMEOUT_S,
    max_timeout_s: int = MAX_TIMEOUT_S,
) -> StepBudget:
    """Return the next budget given the last observed outcome.

    - success        -> step budget down one, timeout down one tick
    - timeout        -> step budget up one, timeout up one tick
    - step_limit     -> step budget up one (timeout unchanged; the work fit,
                        it just needed more room to call tools)
    Values are clamped; when both bounds clamp in the same direction against
    a bound already there, the budget is stable (no oscillation).
    """
    steps = current.steps
    timeout = current.timeout_s

    if outcome == Outcome.SUCCESS:
        steps = max(min_steps, steps - STEPS_DELTA)
        timeout = max(min_timeout_s, timeout - TIMEOUT_DELTA_S)
    elif outcome == Outcome.TIMEOUT:
        steps = min(max_steps, steps + STEPS_DELTA)
        timeout = min(max_timeout_s, timeout + TIMEOUT_DELTA_S)
    elif outcome == Outcome.STEP_LIMIT:
        steps = min(max_steps, steps + STEPS_DELTA)
        # timeout unchanged
    return StepBudget(steps=steps, timeout_s=timeout)


def initial_budget_for(role: str) -> StepBudget:
    """A sane starting point inherited from the old fixed constants."""
    # The planner is a tight decomposition step and historically had a small
    # budget; coder/critic get more room and fewer tool steps matter.
    if role == "planner":
        return StepBudget(steps=3, timeout_s=180)
    return StepBudget(steps=12, timeout_s=600)


class BudgetStore:
    """Small JSON-persisted map of per-role learned budgets.

    Written atomically via a temp file + rename so concurrent workers never
    read a half-written file. Missing entries fall back to
    ``initial_budget_for``. A corrupt file is ignored (the store restarts
    from the initial budget) rather than crashing the worker.

    State lives under the host state dir (``~/.memnc``) so every node with a
    writable home shares one learning curve; pass ``state_dir`` to override
    (used by tests).
    """

    def __init__(self, state_dir: Path | str | None = None) -> None:
        root = Path(state_dir) if state_dir else DEFAULT_STATE_DIR
        self.path = root / BUDGET_FILE

    def load(self) -> dict[str, StepBudget]:
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}
        except Exception as exc:  # noqa: BLE001 - corrupt state must not kill a worker
            log.warning("ignoring corrupt budget file %s: %s", self.path, exc)
            return {}
        out: dict[str, StepBudget] = {}
        for role, item in raw.items():
            if isinstance(item, dict) and "steps" in item and "timeout_s" in item:
                out[role] = StepBudget(
                    steps=int(item["steps"]), timeout_s=int(item["timeout_s"])
                )
        return out

    @staticmethod
    def _serialize(budgets: dict[str, StepBudget]) -> dict[str, dict[str, int]]:
        return {
            role: {"steps": b.steps, "timeout_s": b.timeout_s}
            for role, b in budgets.items()
        }

    def get(self, role: str, seed: StepBudget | None = None) -> StepBudget:
        """Stored budget for ``role``; the running config's ``seed`` wins
        before the built-in defaults so operator-tuned budgets are not
        clobbered on first use."""
        known = self.load().get(role)
        if known is not None:
            return known
        return seed if seed is not None else initial_budget_for(role)

    def save(self, role: str, budget: StepBudget) -> None:
        budgets = self.load()
        budgets[role] = budget
        self._write(self._serialize(budgets))

    def _write(self, payload: dict) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        # atomic write path shared with the repo helpers
        import tempfile

        fd, tmp = tempfile.mkstemp(dir=str(self.path.parent), prefix=".memnc-")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(payload, handle, sort_keys=True, indent=2)
            os.replace(tmp, self.path)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise

    def record(
        self, role: str, outcome: Outcome, seed: StepBudget | None = None
    ) -> StepBudget:
        """Apply one observed outcome to the stored budget and persist it.

        Clamp limits stay consistent with the operator's configured ``seed``:
        a repeated-timeout signal must never drag the *ceiling* below the
        configured start value (which would collapse a role's budget even
        though timeouts mean "needs more room"). When ``seed`` is given the
        effective step ceiling is ``max(MAX_STEPS, seed.steps)``.
        """
        current = self.get(role, seed=seed)
        max_steps = MAX_STEPS
        max_timeout_s = MAX_TIMEOUT_S
        if seed:
            max_steps = max(MAX_STEPS, seed.steps)
            max_timeout_s = max(MAX_TIMEOUT_S, seed.timeout_s)
        next_budget = apply_outcome(
            current,
            outcome,
            max_steps=max_steps,
            max_timeout_s=max_timeout_s,
        )
        self.save(role, next_budget)
        return next_budget
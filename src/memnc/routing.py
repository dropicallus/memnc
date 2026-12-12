"""T6.8 routing layer: Thompson selection over the capacity profile.

This is the wiring between the T6.7 capacity profiles (``capacity.py``) and
the roster/budgets (plan §6.5, §6.4):

- **Selection** is Thompson sampling: one draw from a Beta posterior over
  each proven (or degraded) route's decayed success evidence, highest draw
  wins. A fixed 5 % share (``EXPLORE_SHARE``) of selections goes to
  candidate-phase routes instead, so probation keeps receiving traffic and a
  model that returns after a rotation is found again. Wilson-bound promotion
  itself lives in ``capacity.py`` (T6.7), not here.
- **Prior.** The fixed per-role budgets (§7) are the cold-start prior: they
  seed the Beta pseudo-counts until a route has enough of its own samples.
- **Budgets.** Per-route step and timeout budgets are emitted per selected
  route, derived from the route's own successful runs (high end); until a
  route has evidence the per-role budget is the fallback.

Pure logic: the clock and the rng are passed in, so a seeded rng is fully
deterministic. This replaces the unwired ``adaptive.py`` learner.
"""

from __future__ import annotations

import math
import random
from dataclasses import dataclass

from .capacity import EXPLORE_SHARE, Phase, Profile, current

# Fraction of a route's evidence below which its budget stays at the
# per-role cold-start value (a route must earn a wider budget).
BUDGET_EVIDENCE_FLOOR = 0.5


@dataclass(frozen=True)
class RouteBudget:
    """Per-route step and timeout budget (plan §6.5 'Budgets')."""

    steps: int
    timeout_s: int


def role_prior(role_steps: int, role_timeout_s: int) -> tuple[float, float]:
    """Beta prior pseudo-counts (alpha, beta) from the per-role budget.

    The fixed per-role budget is the cold-start prior for the Thompson
    sampler: a role configured with more room seeds a wider symmetric
    prior, so an unproven route's draws shrink toward the prior mean (0.5)
    instead of exploding on one lucky trial. The timeout keeps the prior
    honest about scale: roles with long timeouts also get a wider prior.
    """
    strength = max(1.0, role_steps / 4.0) * max(1.0, role_timeout_s / 600.0)
    return 1.0 + strength, 1.0 + strength


def select_route(
    profiles: dict[str, Profile],
    candidates: list[str],
    now: float,
    rng: random.Random,
    *,
    prior: tuple[float, float] = (1.0, 1.0),
    explore_share: float = EXPLORE_SHARE,
) -> tuple[str | None, str]:
    """Thompson-pick one route; returns ``(route, kind)``.

    ``kind`` is ``"thompson"`` for a proven/degraded route picked by the
    Beta posterior, ``"candidate"`` for a probation-phase route picked from
    the explore share (or as fallback when nothing is proven), and the pair
    is ``(None, "empty")`` only for an empty candidate list. Routes without
    a profile count as candidates. Retired routes are filtered by the caller.
    """
    if not candidates:
        return None, "empty"
    weighted: list[tuple[str, Profile]] = []
    probation: list[str] = []
    for route in candidates:
        profile = profiles.get(route)
        if profile is None:
            probation.append(route)
            continue
        scored = current(profile, now)
        if scored.phase is Phase.CANDIDATE:
            probation.append(route)
        else:
            weighted.append((route, scored))
    if probation and (not weighted or rng.random() < explore_share):
        return rng.choice(probation), "candidate"
    if not weighted:
        return None, "empty"
    alpha_prior, beta_prior = prior
    best: str | None = None
    best_draw = -1.0
    for route, scored in weighted:
        failures = max(0.0, scored.trials - scored.successes)
        draw = rng.betavariate(scored.successes + alpha_prior, failures + beta_prior)
        if draw > best_draw:
            best, best_draw = route, draw
    return best, "thompson"


def route_budget(
    profile: Profile | None,
    now: float,
    *,
    role_steps: int,
    role_timeout_s: int,
) -> RouteBudget:
    """Per-route step and timeout budget from the route's own runs.

    High end: the more of the route's (decayed) evidence is successful, the
    closer the budget is to the per-role ceiling. With no profile or no
    trials yet, the per-role budget is returned unchanged (cold-start
    prior). Steps never drop below 1 and timeouts below 60 s.
    """
    if profile is None:
        return RouteBudget(steps=role_steps, timeout_s=role_timeout_s)
    scored = current(profile, now)
    if scored.trials <= 0:
        return RouteBudget(steps=role_steps, timeout_s=role_timeout_s)
    rate = min(1.0, max(0.0, scored.successes / scored.trials))
    scale = BUDGET_EVIDENCE_FLOOR + (1.0 - BUDGET_EVIDENCE_FLOOR) * rate
    steps = max(1, math.ceil(role_steps * scale))
    timeout = max(60, int(round(role_timeout_s * scale)))
    return RouteBudget(steps=steps, timeout_s=timeout)

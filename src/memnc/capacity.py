"""Capacity profile per node:model route: probation, promotion and decay (plan §6.5).

Pure logic. No bus, no clock: callers pass ``now`` in epoch seconds and
persist the returned profile. Retirement is not decided here; it stays
human-gated (``ModelReputation.retired``).
"""

from __future__ import annotations

import math
import random
from dataclasses import dataclass, replace
from enum import StrEnum


class Phase(StrEnum):
    CANDIDATE = "candidate"
    PROVEN = "proven"
    DEMOTED = "demoted"
    # Backwards-compatible alias: the old spelling "degraded" names the same state.
    DEGRADED = "demoted"


HALF_LIFE_DAYS = 7
PROBATION_TRIALS = 20
MIN_TRIALS = 20
PROMOTE_LB = 0.5
DEGRADE_LB = 0.3
DEFAULT_HALF_LIFE_S = HALF_LIFE_DAYS * 24 * 3600
Z_95 = 1.96
EXPLORE_SHARE = 0.05


@dataclass(frozen=True)
class Profile:
    route: str
    phase: Phase = Phase.CANDIDATE
    seen: int = 0
    trials: float = 0.0
    successes: float = 0.0
    updated_at: float = 0.0

    @property
    def failures(self) -> float:
        """Recorded failures: everything tried that did not succeed."""
        return max(0.0, self.trials - self.successes)


def resolve_thresholds(settings=None) -> tuple[int, float, float]:
    """(probation_tasks, z, half_life_s) from Settings, else module defaults.

    Reads ``capacity_probation_tasks`` / ``capacity_wilson_z`` /
    ``capacity_half_life_days`` (plan §6.5, E6) and converts the half-life
    from days to seconds. When ``settings`` is None the module constants
    (PROBATION_TRIALS, Z_95, DEFAULT_HALF_LIFE_S) are returned unchanged,
    so behaviour is identical when the settings are unset.
    """
    if settings is None:
        return PROBATION_TRIALS, Z_95, float(DEFAULT_HALF_LIFE_S)
    return (
        int(settings.capacity_probation_tasks),
        float(settings.capacity_wilson_z),
        float(settings.capacity_half_life_days) * 86400.0,
    )


def wilson_lower(successes: float, trials: float, z: float = Z_95) -> float:
    """Lower bound of the Wilson score interval for a success rate."""
    if trials <= 0:
        return 0.0
    p = successes / trials
    z2 = z * z
    denom = 1 + z2 / trials
    centre = p + z2 / (2 * trials)
    margin = z * math.sqrt(p * (1 - p) / trials + z2 / (4 * trials * trials))
    return max(0.0, (centre - margin) / denom)


def _decayed(p: Profile, now: float, half_life_s: float) -> Profile:
    elapsed = max(0.0, now - p.updated_at)
    # Decay is measured against a half-life in days. Applying it for a few
    # hundred microseconds of clock jitter still shaves a sliver off the
    # counters, so `trials` climbs as 19.999999987 and never reaches the
    # integer threshold used for promotion. Below a second the elapsed time
    # carries no signal: leave the profile untouched.
    if elapsed < 1.0 or half_life_s <= 0:
        return p
    factor = 0.5 ** (elapsed / half_life_s)
    return replace(p, trials=p.trials * factor, successes=p.successes * factor, updated_at=now)


def _advanced(
    p: Profile,
    probation_trials: int = PROBATION_TRIALS,
    z: float = Z_95,
    min_trials: int = MIN_TRIALS,
) -> Profile:
    lb = wilson_lower(p.successes, p.trials, z)
    if (
        p.phase is Phase.CANDIDATE
        and p.seen >= probation_trials
        and p.trials >= min_trials
        and lb >= PROMOTE_LB
    ):
        return replace(p, phase=Phase.PROVEN)
    if p.phase is Phase.PROVEN and lb < DEGRADE_LB:
        return replace(p, phase=Phase.DEGRADED)
    if p.phase is Phase.DEGRADED and lb >= PROMOTE_LB:
        return replace(p, phase=Phase.PROVEN)
    return p


def new_profile(route: str, now: float) -> Profile:
    return Profile(route=route, updated_at=now)


def recompute_score(
    p: Profile,
    now: float,
    half_life_s: float = DEFAULT_HALF_LIFE_S,
    z: float = Z_95,
    min_trials: int = MIN_TRIALS,
) -> tuple[float, Phase]:
    """Pure: (Wilson lower bound, lifecycle state) for ``p`` as of ``now``.

    Applies the half-life decay weight ``0.5 ** (age_days / HALF_LIFE_DAYS)``
    to the raw counters before the Wilson computation, so stale evidence
    fades. The input profile is never mutated.
    """
    decayed = _decayed(p, now, half_life_s)
    score = wilson_lower(decayed.successes, decayed.trials, z)
    phase = _advanced(decayed, min_trials=min_trials, z=z).phase
    return score, phase


def current(
    p: Profile,
    now: float,
    half_life_s: float = DEFAULT_HALF_LIFE_S,
    probation_trials: int = PROBATION_TRIALS,
    z: float = Z_95,
    min_trials: int = MIN_TRIALS,
) -> Profile:
    """The profile as of ``now``: decayed, with its phase re-checked."""
    return _advanced(_decayed(p, now, half_life_s), probation_trials, z, min_trials)


def record(
    p: Profile,
    ok: bool,
    now: float,
    half_life_s: float = DEFAULT_HALF_LIFE_S,
    probation_trials: int = PROBATION_TRIALS,
    z: float = Z_95,
    min_trials: int = MIN_TRIALS,
) -> Profile:
    """Add one attempt outcome (success or failure) and re-check the phase."""
    decayed = _decayed(p, now, half_life_s)
    updated = replace(
        decayed,
        seen=decayed.seen + 1,
        trials=decayed.trials + 1,
        successes=decayed.successes + (1 if ok else 0),
        updated_at=now,
    )
    return _advanced(updated, probation_trials, z, min_trials)


def to_dict(p: Profile) -> dict:
    """Serialise a profile for persistence. Pure; no clock is read."""
    return {
        "route": p.route,
        "phase": str(p.phase),
        "seen": p.seen,
        "trials": p.trials,
        "successes": p.successes,
        "updated_at": p.updated_at,
    }


_LEGACY_PHASES = {"degraded": Phase.DEMOTED}


def _phase_from(data: object) -> Phase:
    """Lifecycle state from a persisted value, tolerating legacy spellings."""
    if isinstance(data, Phase):
        return data
    text = str(data).strip().lower()
    if text in _LEGACY_PHASES:
        return _LEGACY_PHASES[text]
    try:
        return Phase(text)
    except ValueError:
        return Phase.CANDIDATE  # unknown/missing state: back on probation


def profile_from_dict(data: dict) -> Profile:
    """Rebuild a Profile from a persisted dict.

    Backward compatible: missing or unknown fields take the documented
    defaults (phase -> candidate, counters -> 0, updated_at -> 0.0), so
    existing profile files load without migration.
    """
    def _num(key: str) -> float:
        value = data.get(key, 0.0)
        try:
            return float(value)
        except (TypeError, ValueError):
            return 0.0

    seen = _num("seen")
    return Profile(
        route=str(data.get("route", "")),
        phase=_phase_from(data.get("phase", Phase.CANDIDATE)),
        seen=int(seen),
        trials=_num("trials"),
        successes=_num("successes"),
        updated_at=_num("updated_at"),
    )


def in_roster(p: Profile) -> bool:
    """Proven and degraded routes take default traffic; candidates do not."""
    return p.phase is not Phase.CANDIDATE


def choose_route(
    profiles: dict[str, Profile],
    candidates: list[str],
    now: float,
    rng: random.Random,
    explore_share: float = EXPLORE_SHARE,
) -> str | None:
    """Pick one ``node:model`` route from ``candidates`` (preference order).

    Proven and degraded routes are scored by one Thompson draw from
    ``Beta(successes + 1, failures + 1)`` over their decayed evidence, and the
    highest draw wins. With probability ``explore_share`` a candidate-phase
    route is picked uniformly instead, so probation keeps receiving work. A
    route with no profile counts as a candidate. If nothing is proven, a
    candidate is picked uniformly. Returns None only for an empty list.

    Retired routes are not known here; the caller filters them out first.
    Pure: the clock and the rng are passed in, so a seeded rng is deterministic.
    """
    probation: list[str] = []
    weighted: list[tuple[str, Profile]] = []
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
        return rng.choice(probation)
    if not weighted:
        return None
    best: str | None = None
    best_draw = -1.0
    for route, scored in weighted:
        failures = max(0.0, scored.trials - scored.successes)
        draw = rng.betavariate(scored.successes + 1, failures + 1)
        if draw > best_draw:
            best, best_draw = route, draw
    return best

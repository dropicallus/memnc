"""Capacity profile per node:model: probation, Wilson promotion, demotion and decay."""

import random

import pytest

from memnc.capacity import (
    DEFAULT_HALF_LIFE_S,
    HALF_LIFE_DAYS,
    MIN_TRIALS,
    PROBATION_TRIALS,
    PROMOTE_LB,
    Phase,
    Policy,
    Profile,
    choose_route,
    current,
    in_roster,
    new_profile,
    profile_from_dict,
    recompute_score,
    record,
    to_dict,
    wilson_lower,
)


def _run(profile, outcomes, now=0.0, half_life_s=DEFAULT_HALF_LIFE_S):
    for ok in outcomes:
        profile = record(profile, ok, now, Policy(half_life_s=half_life_s))
    return profile


def test_wilson_lower_bound_known_values():
    # Hand-computed for z = 1.96: lb = (p + z^2/2n - z*sqrt(p(1-p)/n + z^2/4n^2)) / (1 + z^2/n).
    assert wilson_lower(0, 0) == 0.0  # degenerate: no evidence, no bound
    assert wilson_lower(1, 1) == pytest.approx(0.20654, abs=1e-4)
    assert wilson_lower(19, 20) == pytest.approx(0.76386, abs=1e-4)
    assert wilson_lower(20, 20) == pytest.approx(0.839, abs=0.001)
    assert wilson_lower(100, 100) == pytest.approx(0.96301, abs=1e-4)
    assert wilson_lower(15, 20) >= 0.5
    assert wilson_lower(14, 20) < 0.5


def test_candidate_is_not_in_the_roster_until_it_is_proven():
    p = new_profile("node-a:qwen", now=0.0)
    assert p.phase is Phase.CANDIDATE
    assert not in_roster(p)


def test_probation_needs_twenty_real_tasks_even_with_perfect_results():
    p = _run(new_profile("node-a:qwen", 0.0), [True] * (PROBATION_TRIALS - 1))
    assert p.phase is Phase.CANDIDATE
    p = record(p, True, 0.0)
    assert p.phase is Phase.PROVEN
    assert in_roster(p)


def test_fifteen_of_twenty_passes_promotes_and_fourteen_does_not():
    promoted = _run(new_profile("r", 0.0), [True] * 15 + [False] * 5)
    not_promoted = _run(new_profile("r", 0.0), [True] * 14 + [False] * 6)
    assert promoted.phase is Phase.PROVEN
    assert not_promoted.phase is Phase.CANDIDATE


def test_proven_route_degrades_below_the_lower_bound_and_recovers():
    p = _run(new_profile("r", 0.0), [True] * PROBATION_TRIALS)
    assert p.phase is Phase.PROVEN
    p = _run(p, [False] * 40, half_life_s=0)
    assert p.phase is Phase.DEGRADED
    assert in_roster(p)
    p = _run(p, [True] * 40, half_life_s=0)
    assert p.phase is Phase.PROVEN


def test_decay_halves_the_weight_after_one_half_life_and_keeps_the_raw_count():
    p = _run(new_profile("r", 0.0), [True] * 10)
    later = current(p, DEFAULT_HALF_LIFE_S)
    assert later.trials == pytest.approx(p.trials / 2)
    assert later.successes == pytest.approx(p.successes / 2)
    assert later.seen == p.seen


def test_decayed_profile_at_the_promotion_bound_no_longer_promotes():
    # 15/20 clears the bound now; one half-life later the decayed evidence (7.5/10)
    # falls below it, so the route stays a candidate even though seen >= 20.
    p = Profile(route="r", seen=20, trials=20.0, successes=15.0, updated_at=0.0)
    assert current(p, 0.0).phase is Phase.PROVEN
    decayed = current(p, DEFAULT_HALF_LIFE_S)
    assert decayed.trials == pytest.approx(10.0)
    assert decayed.successes == pytest.approx(7.5)
    assert decayed.phase is Phase.CANDIDATE
    assert not in_roster(decayed)


def test_probation_blocks_routing_before_twenty_tasks_and_allows_it_after():
    # Before the 20th recorded task the route is a candidate: with the explore
    # share off it never receives routed traffic while a proven route exists.
    proven = _run(new_profile("node-a:qwen", 0.0), [True] * PROBATION_TRIALS)
    on_probation = _run(new_profile("node-b:llama", 0.0), [True] * (PROBATION_TRIALS - 1))
    profiles = {proven.route: proven, on_probation.route: on_probation}
    routes = [proven.route, on_probation.route]
    rng = random.Random(0)
    picks = {
        choose_route(profiles, routes, now=0.0, rng=rng, explore_share=0.0)
        for _ in range(50)
    }
    assert picks == {proven.route}
    # The 20th recorded task promotes it; now it competes for routed traffic.
    promoted = record(on_probation, True, 0.0)
    assert promoted.phase is Phase.PROVEN
    profiles[promoted.route] = promoted
    picks = {
        choose_route(profiles, routes, now=0.0, rng=rng, explore_share=0.0)
        for _ in range(50)
    }
    assert picks == set(routes)


def test_idle_proven_route_loses_its_evidence_and_is_demoted_by_current():
    p = _run(new_profile("r", 0.0), [True] * PROBATION_TRIALS)
    assert p.phase is Phase.PROVEN
    much_later = current(p, 40 * DEFAULT_HALF_LIFE_S)
    assert much_later.phase is Phase.DEGRADED


def test_demoted_is_the_canonical_spelling_and_degraded_is_an_alias():
    assert Phase.DEMOTED == "demoted"
    assert Phase.DEGRADED is Phase.DEMOTED
    assert Phase.DEMOTED is Phase("demoted")
    assert DEFAULT_HALF_LIFE_S == HALF_LIFE_DAYS * 24 * 3600
    assert HALF_LIFE_DAYS == 7


def test_failures_is_derived_from_trials_minus_successes():
    p = _run(new_profile("r", 0.0), [True] * 15 + [False] * 5)
    assert p.failures == pytest.approx(5.0)
    assert new_profile("r", 0.0).failures == 0.0


def test_half_life_decay_halves_counters_after_one_half_life_and_not_at_age_zero():
    p = Profile(route="r", seen=10, trials=10.0, successes=8.0, updated_at=0.0)
    fresh = current(p, 0.0)  # age 0: untouched
    assert fresh.trials == pytest.approx(10.0)
    assert fresh.successes == pytest.approx(8.0)
    after = current(p, HALF_LIFE_DAYS * 24 * 3600)  # exactly one half-life
    assert after.trials == pytest.approx(5.0)
    assert after.successes == pytest.approx(4.0)
    assert after.seen == 10  # seen is a task count, not decayed evidence


def test_promotion_requires_the_configurable_minimum_trial_count():
    # 15/20 clears the Wilson bound, but with min_trials above 20 the route
    # stays a candidate until enough (decayed) trials accumulated.
    p = Profile(route="r", seen=20, trials=20.0, successes=15.0, updated_at=0.0)
    assert current(p, 0.0, Policy(min_trials=MIN_TRIALS)).phase is Phase.PROVEN
    assert current(p, 0.0, Policy(min_trials=30)).phase is Phase.CANDIDATE
    assert not in_roster(current(p, 0.0, Policy(min_trials=30)))
    # record() honours the same knob.
    blocked = record(p, True, 0.0, Policy(min_trials=30))
    assert blocked.phase is Phase.CANDIDATE


def test_recompute_score_is_pure_and_returns_score_and_state():
    p = Profile(route="r", seen=20, trials=20.0, successes=15.0, updated_at=0.0)
    before = to_dict(p)
    score, phase = recompute_score(p, 0.0)
    assert to_dict(p) == before  # input untouched
    assert phase is Phase.PROVEN
    assert score == pytest.approx(wilson_lower(15.0, 20.0))
    assert score >= PROMOTE_LB
    # After one half-life the decayed evidence (7.5/10) no longer clears it.
    score_later, phase_later = recompute_score(p, HALF_LIFE_DAYS * 24 * 3600)
    assert phase_later is Phase.CANDIDATE
    assert score_later == pytest.approx(wilson_lower(7.5, 10.0))
    assert score_later < score


def test_to_dict_profile_from_dict_round_trip():
    p = _run(new_profile("node-a:qwen", 0.0), [True] * 15 + [False] * 5, now=123.0)
    data = to_dict(p)
    assert data["phase"] == "proven"
    restored = profile_from_dict(data)
    assert restored == p
    assert restored.route == p.route
    assert restored.phase is Phase.PROVEN
    assert restored.seen == p.seen
    assert restored.trials == pytest.approx(p.trials)
    assert restored.successes == pytest.approx(p.successes)
    assert restored.updated_at == pytest.approx(p.updated_at)


def test_profile_from_dict_legacy_file_loads_with_defaults():
    # An older file: only route/phase/seen present. Missing fields default.
    legacy = {"route": "node-b:llama", "phase": "proven", "seen": 42}
    p = profile_from_dict(legacy)
    assert p.route == "node-b:llama"
    assert p.phase is Phase.PROVEN
    assert p.seen == 42
    assert p.trials == 0.0
    assert p.successes == 0.0
    assert p.updated_at == 0.0
    # An empty dict still yields a usable candidate profile.
    empty = profile_from_dict({})
    assert empty.phase is Phase.CANDIDATE
    assert empty.route == ""
    assert empty.seen == 0
    # The old "degraded" spelling maps onto the canonical demoted state.
    old = profile_from_dict({"route": "r", "phase": "degraded"})
    assert old.phase is Phase.DEMOTED
    # Garbage phase falls back to probation instead of raising.
    assert profile_from_dict({"route": "r", "phase": "banana"}).phase is Phase.CANDIDATE

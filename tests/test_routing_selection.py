"""T6.8 new selection path: routing.select_route, role_prior and route_budget.

The older choose_route tests live in test_capacity_selection.py. This file
covers the layer that actually reads the profile: Thompson selection with the
5 % candidate share, the per-role budget as the Beta prior, and the per-route
step/timeout budgets that ship with every dispatch.
"""

import math
import random

from memnc.capacity import EXPLORE_SHARE, Phase, Profile
from memnc.routing import (
    BUDGET_EVIDENCE_FLOOR,
    RouteBudget,
    role_prior,
    route_budget,
    select_route,
)


def _profile(route: str, phase: Phase, successes: float, trials: float) -> Profile:
    return Profile(
        route=route,
        phase=phase,
        seen=int(trials),
        trials=trials,
        successes=successes,
        updated_at=0.0,
    )


def _proven_strong() -> Profile:
    return _profile("node-a:strong", Phase.PROVEN, 20.0, 20.0)


def _proven_weak() -> Profile:
    return _profile("node-b:weak", Phase.PROVEN, 14.0, 20.0)


def _candidate() -> Profile:
    return _profile("node-c:new", Phase.CANDIDATE, 3.0, 5.0)


def _draws(profiles: dict[str, Profile], routes: list[str], n: int, seed: int, **kw):
    rng = random.Random(seed)
    return [select_route(profiles, routes, 0.0, rng, **kw) for _ in range(n)]


def test_candidate_share_stays_near_five_percent_over_many_seeded_draws():
    profiles = {p.route: p for p in (_proven_strong(), _proven_weak(), _candidate())}
    routes = list(profiles)
    assert EXPLORE_SHARE == 0.05
    for seed in (1, 2, 3, 4, 5):
        picks = _draws(profiles, routes, 2000, seed)
        share = sum(1 for _route, kind in picks if kind == "candidate") / len(picks)
        # Binomial bound: 2000 seeded draws at p=0.05 stay inside 3..7 %.
        assert 0.03 < share < 0.07, (seed, share)


def test_thompson_picks_are_proven_routes_and_candidate_picks_are_probation():
    profiled = {p.route: p for p in (_proven_strong(), _proven_weak(), _candidate())}
    provable = {_proven_strong().route, _proven_weak().route}
    probation = {_candidate().route, "node-z:fresh"}
    routes = list(profiled) + ["node-z:fresh"]  # the last one has no profile at all
    for route, kind in _draws(profiled, routes, 2000, 11):
        assert route is not None
        if kind == "thompson":
            assert route in provable
        elif kind == "candidate":
            assert route in probation
        else:  # pragma: no cover - any other kind is a bug
            raise AssertionError(kind)


def test_zero_explore_share_keeps_probation_out_of_the_traffic():
    profiles = {p.route: p for p in (_proven_strong(), _candidate())}
    picks = _draws(profiles, list(profiles), 500, 5, explore_share=0.0)
    assert {route for route, _kind in picks} == {_proven_strong().route}
    assert all(kind == "thompson" for _route, kind in picks)


def test_without_a_proven_route_the_candidate_serves_the_traffic():
    profiles = {_candidate().route: _candidate()}
    picks = _draws(profiles, list(profiles), 50, 9)
    assert {route for route, _kind in picks} == {_candidate().route}
    assert all(kind == "candidate" for _route, kind in picks)


def test_unseen_route_counts_as_a_candidate():
    assert _draws({}, ["node-z:fresh"], 1, 11) == [("node-z:fresh", "candidate")]


def test_empty_candidate_list_is_empty_not_a_route():
    assert _draws({}, [], 1, 0) == [(None, "empty")]


def test_degraded_route_still_draws_against_proven_routes():
    degraded = _profile("node-d:slipping", Phase.DEGRADED, 2.0, 20.0)
    profiles = {p.route: p for p in (_proven_strong(), degraded)}
    picks = _draws(profiles, list(profiles), 2000, 13)
    assert all(kind == "thompson" for _route, kind in picks)
    assert picks.count((degraded.route, "thompson")) < 2000  # never a sure pick


def test_role_prior_is_symmetric_and_grows_with_the_role_budget():
    for steps, timeout_s in ((1, 60), (12, 600), (40, 1200), (120, 3600)):
        alpha, beta = role_prior(steps, timeout_s)
        assert alpha == beta > 1.0, (steps, timeout_s, alpha, beta)
    assert role_prior(40, 1200)[0] > role_prior(12, 600)[0]
    # a tight role budget never collapses below the flat Beta(1, 1)
    assert role_prior(1, 1)[0] >= 2.0
    assert role_prior(0, 0)[0] >= 2.0


def test_a_wider_role_prior_moves_traffic_toward_the_weaker_route():
    """The per-role budget is the prior: more room means more shrinkage to 0.5."""
    profiles = {p.route: p for p in (_proven_strong(), _proven_weak())}
    routes = list(profiles)
    shares = []
    for prior in ((1.0, 1.0), (40.0, 40.0), (10_000.0, 10_000.0)):
        picks = _draws(profiles, routes, 2000, 5, prior=prior)
        shares.append(sum(1 for route, _kind in picks if route == _proven_weak().route) / 2000)
    assert shares[0] < shares[1] < shares[2], shares
    assert shares[2] > 0.25  # a wide prior really is close to a coin flip


def test_route_budget_without_evidence_is_the_per_role_budget():
    assert route_budget(None, 0.0, role_steps=40, role_timeout_s=1200) == RouteBudget(40, 1200)
    fresh = _profile("node-a:strong", Phase.CANDIDATE, 0.0, 0.0)
    assert route_budget(fresh, 0.0, role_steps=40, role_timeout_s=1200) == RouteBudget(40, 1200)


def test_route_budget_scales_with_the_routes_own_success_rate():
    role_steps, role_timeout_s = 40, 1200
    perfect = route_budget(
        _proven_strong(), 0.0, role_steps=role_steps, role_timeout_s=role_timeout_s
    )
    assert perfect == RouteBudget(role_steps, role_timeout_s)  # full evidence = the ceiling

    half = route_budget(
        _profile("node-a:half", Phase.PROVEN, 10.0, 20.0),
        0.0,
        role_steps=role_steps,
        role_timeout_s=role_timeout_s,
    )
    floor_steps = math.ceil(role_steps * BUDGET_EVIDENCE_FLOOR)
    assert floor_steps < half.steps < role_steps
    assert 60 <= half.timeout_s < role_timeout_s

    bottom = route_budget(
        _profile("node-e:broken", Phase.DEGRADED, 0.0, 20.0),
        0.0,
        role_steps=role_steps,
        role_timeout_s=role_timeout_s,
    )
    assert bottom.steps == floor_steps
    assert bottom.timeout_s == int(round(role_timeout_s * BUDGET_EVIDENCE_FLOOR))


def test_route_budget_is_per_route_not_per_role():
    role = {"role_steps": 40, "role_timeout_s": 1200}
    strong = route_budget(_proven_strong(), 0.0, **role)
    weak = route_budget(_proven_weak(), 0.0, **role)
    assert (strong.steps, strong.timeout_s) != (weak.steps, weak.timeout_s)
    assert strong.steps >= weak.steps and strong.timeout_s >= weak.timeout_s


def test_route_budget_floors_hold_for_a_starved_route():
    tight = route_budget(
        _profile("node-f:tight", Phase.PROVEN, 0.0, 20.0),
        0.0,
        role_steps=1,
        role_timeout_s=30,
    )
    assert tight.steps >= 1
    assert tight.timeout_s >= 60

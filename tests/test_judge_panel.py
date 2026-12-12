"""Unit tests for the E6 score panel: log-odds pooling, ledger half-life
decay, one-judge fallback, strict-JSON verdict parsing and the off-by-default
judge.panel setting."""

import math

import pytest

from memnc.config import Settings
from memnc.judge_panel import (
    JudgeVerdict,
    decayed_weight,
    parse_verdict,
    pool_log_odds,
    pool_verdicts,
    to_log_odds,
    to_probability,
)


# --- log-odds pooling -------------------------------------------------------


def test_two_judge_pool_matches_weighted_log_odds():
    scores = [0.9, 0.6]
    weights = [2.0, 1.0]
    expected_pooled = (2.0 * to_log_odds(0.9) + 1.0 * to_log_odds(0.6)) / 3.0
    result = pool_log_odds(scores, weights)
    assert result.n_judges == 2
    assert result.score == pytest.approx(to_probability(expected_pooled))
    assert result.decision is True


def test_three_judge_pool_matches_weighted_log_odds():
    scores = [0.6, 0.55, 0.3]
    weights = [1.0, 0.5, 2.0]
    total = sum(weights)
    expected_pooled = sum(w * to_log_odds(s) for s, w in zip(scores, weights)) / total
    result = pool_log_odds(scores, weights)
    assert result.n_judges == 3
    assert result.score == pytest.approx(to_probability(expected_pooled))
    assert result.decision is False


def test_pool_is_symmetric_under_mirrored_scores():
    # Mirrored scores (p and 1-p) with mirrored weights must give mirrored
    # pooled probabilities: mirror of p under the sigmoid is 1 - p.
    fwd = pool_log_odds([0.9, 0.7, 0.6], [1.0, 1.0, 1.0])
    bwd = pool_log_odds([0.1, 0.3, 0.4], [1.0, 1.0, 1.0])
    assert fwd.score == pytest.approx(1.0 - bwd.score, rel=1e-9)
    assert fwd.decision is True
    assert bwd.decision is False


def test_equal_scores_pool_to_same_score():
    result = pool_log_odds([0.75, 0.75, 0.75], [1.0, 2.0, 0.5])
    assert result.score == pytest.approx(0.75)
    assert result.decision is True


def test_extreme_scores_are_clipped_and_stay_finite():
    extreme = [0.0, 1.0, 1e-9, 1.0 - 1e-9]
    result = pool_log_odds(extreme)
    assert result.score is not None
    assert math.isfinite(result.score)
    assert 0.0 < result.score < 1.0
    # The pooled result must not equal the degenerate 0.0/1.0 bounds.
    assert result.score != 0.0 and result.score != 1.0


def test_extreme_clipping_is_monotone():
    low = pool_log_odds([0.0, 0.5])
    high = pool_log_odds([1.0, 0.5])
    assert low.score < high.score


# --- half-life decay of ledger weights --------------------------------------


def test_weight_halves_after_one_half_life():
    assert decayed_weight(1.0, age=30.0, half_life=30.0) == pytest.approx(0.5)
    assert decayed_weight(4.0, age=7.0, half_life=7.0) == pytest.approx(2.0)
    assert decayed_weight(0.8, age=100.0, half_life=100.0) == pytest.approx(0.4)


def test_zero_age_weight_unchanged():
    assert decayed_weight(0.75, age=0.0, half_life=60.0) == pytest.approx(0.75)
    assert decayed_weight(1.0, age=0.0, half_life=1.0) == pytest.approx(1.0)


def test_decay_is_monotone_and_two_half_lives_quarter():
    w = decayed_weight(1.0, age=60.0, half_life=30.0)
    assert w == pytest.approx(0.25)
    assert decayed_weight(1.0, age=90.0, half_life=30.0) < w


# --- one-judge fallback ------------------------------------------------------


def test_single_verdict_passes_through_with_its_weight():
    verdict = JudgeVerdict(score=0.8, note="looks fine")
    result = pool_verdicts([(verdict, 3.0)])
    assert result.n_judges == 1
    assert result.decision is True
    assert result.score == pytest.approx(to_probability(3.0 * to_log_odds(0.8)))
    # Weight does not flip the decision for a score on one side of 0.5.
    low = pool_verdicts([(JudgeVerdict(score=0.2), 10.0)])
    assert low.decision is False


def test_zero_valid_verdicts_abstain():
    result = pool_verdicts([])
    assert result.decision is None
    assert result.score is None
    assert result.n_judges == 0
    assert pool_log_odds([]).decision is None


# --- strict-JSON verdict parsing ---------------------------------------------


def test_strict_json_verdict_parses():
    verdict = parse_verdict('{"score": 0.7, "note": "solid"}')
    assert verdict.score == pytest.approx(0.7)
    assert verdict.note == "solid"
    minimal = parse_verdict('{"score": 0}')
    assert minimal.score == 0.0


def test_prose_wrapped_verdict_is_rejected():
    with pytest.raises(ValueError):
        parse_verdict('Sure! Here is the verdict: {"score": 0.9}')
    with pytest.raises(ValueError):
        parse_verdict('I think this is good.\n{"score": 0.5}')
    with pytest.raises(ValueError):
        parse_verdict('```json\n{"score": 0.5}\n```')


def test_malformed_or_missing_fields_rejected():
    with pytest.raises(ValueError):
        parse_verdict('{"score": ')
    with pytest.raises(ValueError):
        parse_verdict('{"note": "no score here"}')
    with pytest.raises(ValueError):
        parse_verdict('{"score": "high"}')
    with pytest.raises(ValueError):
        parse_verdict('{"score": NaN}')
    with pytest.raises(ValueError):
        parse_verdict("[0.5]")


# --- configuration default ---------------------------------------------------


def test_judge_panel_defaults_to_off():
    assert Settings().judge_panel is False

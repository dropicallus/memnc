"""Unit tests for the E6 score panel: log-odds pooling, ledger half-life
decay, one-judge fallback, strict-JSON verdict parsing and the off-by-default
judge.panel setting."""

import math

import pytest

from memnc.capacity import wilson_lower
from memnc.config import Settings
from memnc.judge_panel import (
    JudgeVerdict,
    decayed_weight,
    ledger_weight,
    parse_verdict,
    pool_log_odds,
    pool_panel,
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
    expected_pooled = sum(w * to_log_odds(s) for s, w in zip(scores, weights, strict=True)) / total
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


# --- per-criterion verdicts (T6.9 schema) ------------------------------------


def test_criteria_verdict_parses_and_defects_are_kept():
    verdict = parse_verdict(
        '{"criteria": {"correctness": 0.9, "style": 0.6}, '
        '"defects": ["missing-test-001", "missing-test-001", "log-error"], '
        '"note": ""}'
    )
    assert verdict.criteria == {"correctness": 0.9, "style": 0.6}
    assert verdict.defects == ("missing-test-001", "log-error")
    assert verdict.score is None
    assert verdict.overall() == pytest.approx(0.75)


def test_criteria_and_flat_score_both_allowed_flat_wins_overall():
    verdict = parse_verdict('{"score": 0.4, "criteria": {"correctness": 0.9}}')
    assert verdict.score == pytest.approx(0.4)
    assert verdict.overall() == pytest.approx(0.4)


def test_verdict_schema_rejects_prose_keys_and_bad_values():
    cases = [
        '{"criteria": {"correctness": 0.9}, "reasoning": "because"}',
        '{"criteria": {}, "score": 0.5}',
        '{"criteria": {"correctness": 1.4}}',
        '{"criteria": {"correctness": -0.1}}',
        '{"criteria": {"": 0.5}}',
        '{"criteria": {"correctness": "high"}}',
        '{"score": 1.2}',
        '{"score": -0.2}',
        '{"score": 0.5, "defects": "one defect"}',
        '{"score": 0.5, "defects": [1, 2]}',
        '{"score": 0.5, "defects": ["  "]}',
        'Here you go: {"criteria": {"correctness": 0.8}}',
    ]
    for text in cases:
        with pytest.raises(ValueError):
            parse_verdict(text)


# --- panel pooling over criteria --------------------------------------------


def test_pool_panel_pools_each_criterion_and_unions_defects():
    panel = [
        (parse_verdict('{"criteria": {"correctness": 0.9, "style": 0.5}}'), 1.0),
        (parse_verdict('{"criteria": {"correctness": 0.7}, '
                       '"defects": ["defect-a"]}'), 1.0),
    ]
    result = pool_panel(panel)
    expected_correctness = to_probability(
        (to_log_odds(0.9) + to_log_odds(0.7)) / 2.0
    )
    assert result.n_judges == 2
    assert result.criteria["correctness"] == pytest.approx(expected_correctness)
    # `style` was scored by one judge only and pools at its own value.
    assert result.criteria["style"] == pytest.approx(0.5)
    assert result.defects == ("defect-a",)
    assert result.verdict == "revise"
    assert result.decision is True


def test_pool_panel_approves_clean_verdicts_and_rejects_low_scores():
    clean = pool_panel(
        [
            (parse_verdict('{"criteria": {"correctness": 0.9}}'), 1.0),
            (parse_verdict('{"criteria": {"correctness": 0.8}}'), 1.0),
        ]
    )
    assert clean.verdict == "approve"
    assert clean.defects == ()
    low = pool_panel(
        [
            (parse_verdict('{"criteria": {"correctness": 0.2}}'), 1.0),
            (parse_verdict('{"criteria": {"correctness": 0.3}}'), 1.0),
        ]
    )
    assert low.decision is False
    assert low.verdict == "reject"


def test_pool_panel_ignores_zero_weight_judges_and_abstains_when_empty():
    result = pool_panel(
        [
            (parse_verdict('{"criteria": {"correctness": 0.9}}'), 0.0),
            (parse_verdict('{"criteria": {"correctness": 0.2}}'), 1.0),
        ]
    )
    assert result.n_judges == 1
    assert result.score == pytest.approx(0.2)
    assert pool_panel([]).decision is None


def test_single_criteria_verdict_falls_back_and_reports_defects():
    verdict = parse_verdict('{"criteria": {"correctness": 0.7}, "defects": ["d1"]}')
    result = pool_verdicts([(verdict, 1.0)])
    assert result.n_judges == 1
    assert result.decision is True
    assert result.score == pytest.approx(0.7)
    assert result.defects == ("d1",)
    assert result.verdict == "revise"


# --- ledger weights from the T6.7 math --------------------------------------


def test_ledger_weight_is_wilson_lower_bound_of_decayed_hit_rate():
    fresh = ledger_weight(18, 2, age=0.0, half_life=7.0)
    assert fresh == pytest.approx(wilson_lower(18, 20))
    assert fresh < 0.9  # lower bound, never the raw 0.9 hit rate
    assert fresh > 0.65
    # Half-life decay moves the counters halfway back to the prior, so the
    # bound on far older evidence is strictly lower.
    stale = ledger_weight(18, 2, age=14.0, half_life=7.0)
    assert stale < fresh


def test_ledger_weight_neutral_without_evidence():
    assert ledger_weight(0, 0, age=30.0, half_life=7.0) == 1.0


def test_ledger_weight_is_monotone_in_hits_and_misses():
    good = ledger_weight(30, 2, age=1.0, half_life=7.0)
    bad = ledger_weight(2, 30, age=1.0, half_life=7.0)
    assert good > bad
    assert ledger_weight(24, 6, age=1.0, half_life=7.0) > ledger_weight(6, 24, age=1.0, half_life=7.0)

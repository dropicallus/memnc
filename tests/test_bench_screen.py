"""Tests for the staged evaluation (roadmap E3, task T3.15).

Covers ``memnc.bench_screen``:

* (a) the deterministic tier-stratified subset draw (same seed -> same 6
  ids, different seeds may differ, exactly 2 easy / 2 medium / 2 hard),
* (b) the promotion rule (only the subset winner gets the full 24-task
  run; the JSONL row carries ``subset_score``, ``full_score``, ``delta``
  and the ``drift`` flag),
* (c) the CLI accepting ``--screen 6`` for arms A and V.

All model calls go through an injected fake, so the suite runs offline.
"""

from __future__ import annotations

import json
from collections import Counter

import pytest

from memnc.bench.tasks import load_tasks
from memnc.bench_screen import (
    SCREEN_SIZE,
    append_jsonl,
    draw_subset,
    main,
    promote,
    run_staged,
)


@pytest.fixture()
def task_tiers():
    """The real 24-task baseline suite as {task_id: tier}."""
    return {t.id: t.tier for t in load_tasks()}


def _count_tiers(ids, task_tiers):
    return Counter(task_tiers[tid] for tid in ids)


# ---------------------------------------------------------------- (a) draw


def test_draw_is_deterministic_for_same_seed(task_tiers):
    first = draw_subset(task_tiers, seed=42)
    for _ in range(5):
        assert draw_subset(task_tiers, seed=42) == first


def test_draw_is_exactly_two_per_tier(task_tiers):
    ids = draw_subset(task_tiers, seed=7)
    assert len(ids) == SCREEN_SIZE == 6
    assert len(set(ids)) == 6, "subset ids must be unique"
    assert _count_tiers(ids, task_tiers) == {"easy": 2, "medium": 2, "hard": 2}


def test_different_seeds_may_differ(task_tiers):
    seen = {tuple(draw_subset(task_tiers, seed=s)) for s in range(25)}
    assert len(seen) > 1, "a sweep of seeds must produce differing subsets"


def test_draw_rejects_bad_screen_size(task_tiers):
    with pytest.raises(ValueError):
        draw_subset(task_tiers, seed=0, screen_size=5)  # not divisible by 3 tiers
    with pytest.raises(ValueError):
        draw_subset(task_tiers, seed=0, screen_size=0)


# ------------------------------------------------------- fake model plumbing


class FakeModel:
    """Records every (task_id, arm) call; scores come from fixed maps."""

    def __init__(self, scores, default=0.5):
        # scores: {(task_id, arm): value}; anything else -> default.
        self.scores = dict(scores)
        self.default = default
        self.calls: list[tuple[str, str]] = []

    def __call__(self, task_id: str, arm: str) -> float:
        self.calls.append((task_id, arm))
        return self.scores.get((task_id, arm), self.default)

    def calls_for(self, arm: str):
        return [tid for tid, a in self.calls if a == arm]


# --------------------------------------------------------- (b) promotion


def test_only_subset_winner_runs_full_suite(task_tiers):
    subset = set(draw_subset(task_tiers, seed=3))
    # Arm A dominates the subset tasks, arm V dominates everything else,
    # so A must win the screen and be the only arm run on the full suite.
    scores = {(tid, "A"): (0.9 if tid in subset else 0.1) for tid in task_tiers}
    scores.update({(tid, "V"): (0.1 if tid in subset else 0.9) for tid in task_tiers})
    model = FakeModel(scores)

    row = promote(task_tiers, model=model, candidates=["A", "V"], seed=3)

    assert row["arm"] == "A"
    assert row["candidates"] == ["A", "V"]
    # V was only ever scored on the 6 subset tasks, never the full suite.
    assert set(model.calls_for("V")) == subset
    assert len(model.calls_for("V")) == SCREEN_SIZE
    # The winner was scored on all 24 tasks of the full suite.
    assert set(model.calls_for("A")) == set(task_tiers)
    assert len(task_tiers) == 24


def test_jsonl_row_has_score_delta_and_drift_keys(task_tiers, tmp_path):
    # Arm A: 0.5 on the subset tasks, 0.8 elsewhere -> positive delta.
    subset = set(draw_subset(task_tiers, seed=3))
    scores = {(tid, "A"): (0.5 if tid in subset else 0.8) for tid in task_tiers}
    model = FakeModel(scores)
    row = run_staged(task_tiers, model=model, arm="A", seed=3)

    out = tmp_path / "results.jsonl"
    append_jsonl(out, row)
    lines = out.read_text(encoding="utf-8").strip().splitlines()
    assert len(lines) == 1
    parsed = json.loads(lines[0])
    for key in ("subset_score", "full_score", "delta", "drift"):
        assert key in parsed, f"JSONL row missing {key!r}"
    assert parsed["subset_score"] == pytest.approx(0.5)
    expected_full = (6 * 0.5 + 18 * 0.8) / 24
    assert parsed["full_score"] == pytest.approx(expected_full)
    assert parsed["delta"] == pytest.approx(parsed["full_score"] - parsed["subset_score"])
    # delta 0.225 exceeds the default 0.15 margin -> drift flag set.
    assert parsed["drift"] is True


def test_drift_flag_false_within_margin(task_tiers, tmp_path):
    # Flat scores: delta == 0, never exceeds any positive margin.
    model = FakeModel({}, default=0.42)
    row = run_staged(task_tiers, model=model, arm="A", seed=3, subset_margin=0.15)
    assert row["delta"] == pytest.approx(0.0)
    assert row["drift"] is False

    out = tmp_path / "flat.jsonl"
    append_jsonl(out, row)
    parsed = json.loads(out.read_text(encoding="utf-8").strip())
    assert parsed["drift"] is False


def test_promote_rejects_unknown_arm(task_tiers):
    model = FakeModel({})
    with pytest.raises(ValueError):
        promote(task_tiers, model=model, candidates=["A", "B"])


# --------------------------------------------------------------- (c) CLI


def test_cli_accepts_screen_6_for_arm_a(tmp_path):
    out = tmp_path / "arm-a.jsonl"
    model = FakeModel({}, default=0.5)
    rc = main(["--screen", "6", "--arm", "A", "--out", str(out)], model=model)
    assert rc == 0
    parsed = json.loads(out.read_text(encoding="utf-8").strip())
    assert parsed["screen_size"] == 6
    assert parsed["arm"] == "A"
    assert len(parsed["subset_ids"]) == 6


def test_cli_accepts_screen_6_for_arm_v(tmp_path):
    out = tmp_path / "arm-v.jsonl"
    model = FakeModel({}, default=0.5)
    rc = main(["--screen", "6", "--arm", "V", "--out", str(out)], model=model)
    assert rc == 0
    parsed = json.loads(out.read_text(encoding="utf-8").strip())
    assert parsed["arm"] == "V"
    assert parsed["screen_size"] == 6


def test_cli_rejects_nonpositive_screen(tmp_path):
    out = tmp_path / "bad.jsonl"
    with pytest.raises(SystemExit):
        main(["--screen", "0", "--arm", "A", "--out", str(out)],
             model=FakeModel({}, default=0.5))

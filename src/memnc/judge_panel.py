"""E6 score panel: independent blind judges, log-odds pooling, ledger weights.

Deterministic, dependency-free module (no RNG, no network). Three pieces:

* :func:`pool_log_odds` — converts each judge verdict score to log-odds,
  weights them by the judge's current ledger weight and sums them, then maps
  the pool back to a probability.
* :func:`decayed_weight` — half-life decay of ledger weights:
  ``weight(age) = weight0 * 0.5 ** (age / half_life)``.
* :func:`parse_verdict` — strict-JSON verdict parsing. Prose-wrapped or
  malformed verdicts are rejected outright (no code-fence or prose extraction).
"""

from __future__ import annotations

import json
import math
from dataclasses import dataclass

# Verdict scores are clamped into this open interval before the log-odds
# transform so extreme scores (0.0, 1.0, 1e-30) can never produce +/-inf.
SCORE_MIN = 1e-6
SCORE_MAX = 1.0 - 1e-6


@dataclass(frozen=True)
class JudgeVerdict:
    """One judge's verdict: a score in [0, 1] plus a free-form note."""

    score: float
    note: str = ""


@dataclass(frozen=True)
class PanelResult:
    """Outcome of the panel.

    ``decision`` is ``True`` when the pooled score exceeds 0.5, ``False``
    otherwise, and ``None`` when the panel abstains (no valid verdicts).
    """

    decision: bool | None
    score: float | None
    n_judges: int


def clip_score(score: float) -> float:
    """Clamp a raw verdict score into (SCORE_MIN, SCORE_MAX)."""
    return min(max(float(score), SCORE_MIN), SCORE_MAX)


def to_log_odds(score: float) -> float:
    """Logit of a clipped score: ``log(p / (1 - p))``."""
    p = clip_score(score)
    return math.log(p / (1.0 - p))


def to_probability(log_odds: float) -> float:
    """Inverse logit (sigmoid), clamped to avoid overflow in ``exp``."""
    return 1.0 / (1.0 + math.exp(-max(min(log_odds, 500.0), -500.0)))


def decayed_weight(weight0: float, age: float, half_life: float) -> float:
    """Half-life decay: the weight halves after exactly one half-life.

    Zero age leaves the weight unchanged; a non-positive half-life is treated
    as "no decay" to keep the function total.
    """
    if half_life <= 0:
        return float(weight0)
    return float(weight0) * 0.5 ** (age / half_life)


def pool_log_odds(
    scores: list[float],
    weights: list[float] | None = None,
) -> PanelResult:
    """Pool judge verdicts into one decision via weighted log-odds.

    Each score is clipped, mapped to log-odds, multiplied by the judge's
    ledger weight and summed; the pool is mapped back through the sigmoid.
    An empty verdict list abstains (``decision is None``).
    """
    if not scores:
        return PanelResult(decision=None, score=None, n_judges=0)
    if weights is None:
        weights = [1.0] * len(scores)
    if len(weights) != len(scores):
        raise ValueError("scores and weights must have the same length")
    pooled = 0.0
    total_weight = 0.0
    for score, weight in zip(scores, weights):
        pooled += weight * to_log_odds(score)
        total_weight += weight
    if total_weight <= 0:
        return PanelResult(decision=None, score=None, n_judges=len(scores))
    pooled /= total_weight
    p = to_probability(pooled)
    return PanelResult(decision=p > 0.5, score=p, n_judges=len(scores))


def pool_verdicts(verdicts: list[tuple[JudgeVerdict, float]]) -> PanelResult:
    """Panel fallback path.

    ``verdicts`` is a list of ``(verdict, ledger_weight)`` pairs. A single
    valid verdict passes through with its ledger weight; zero valid verdicts
    abstain.
    """
    if len(verdicts) == 1:
        (verdict, weight) = verdicts[0]
        p = to_probability(weight * to_log_odds(verdict.score))
        return PanelResult(decision=p > 0.5, score=p, n_judges=1)
    return pool_log_odds(
        [v.score for v, _ in verdicts],
        [w for _, w in verdicts],
    )


def parse_verdict(text: str) -> JudgeVerdict:
    """Strict-JSON verdict parsing.

    Accepts only strict JSON objects with a numeric ``score`` field. Any
    prose wrapper, code fence or malformed JSON raises ``ValueError`` —
    there is deliberately no extraction/fallback logic.
    """
    stripped = text.strip()
    if not stripped.startswith("{"):
        raise ValueError("verdict must be a strict JSON object")
    try:
        obj = json.loads(stripped)
    except json.JSONDecodeError as exc:
        raise ValueError(f"malformed verdict JSON: {exc}") from exc
    if not isinstance(obj, dict):
        raise ValueError("verdict must be a JSON object")
    score = obj.get("score")
    if isinstance(score, bool) or not isinstance(score, (int, float)):
        raise ValueError("verdict must contain a numeric 'score' field")
    if not math.isfinite(float(score)):
        raise ValueError("verdict score must be finite")
    note = obj.get("note", "")
    if not isinstance(note, str):
        raise ValueError("verdict 'note' must be a string")
    return JudgeVerdict(score=float(score), note=note)

"""Score panel: independent blind judges, log-odds pooling, ledger weights.

Deterministic, dependency-free module (no RNG, no network, no LLM calls).
Four pieces:

* :func:`parse_verdict` \u2014 strict-JSON blind verdict: per-criterion scores in
  ``[0, 1]`` plus a list of defect ids, no prose. Malformed verdicts raise
  ``ValueError``; nothing is salvaged from prose or code fences.
* :func:`pool_panel` \u2014 weighted log-odds pooling per criterion and then
  across criteria; defect ids from all judges are unioned for the gate.
* :func:`pool_log_odds` / :func:`pool_verdicts` \u2014 the flat scalar path and
  the one-judge fallback.
* :func:`decayed_weight` / :func:`ledger_weight` \u2014 half-life decay of ledger
  weights. :func:`ledger_weight` reuses the capacity math (decay the hit/miss
  counters, then take the Wilson lower bound), so a judge is weighted by its
  verified hit rate, never by its self-reported confidence.
"""

from __future__ import annotations

import json
import math
from dataclasses import dataclass, field
from enum import StrEnum

from .capacity import Z_95, wilson_lower

# Verdict scores are clamped into this open interval before the log-odds
# transform so extreme scores (0.0, 1.0, 1e-30) can never produce +/-inf.
SCORE_MIN = 1e-6
SCORE_MAX = 1.0 - 1e-6

# The only keys a blind verdict may carry. Anything else (prose, reasoning,
# judge identity, self-reported confidence) is a schema violation.
VERDICT_KEYS = frozenset({"score", "criteria", "defects", "note"})

# Artifact keys the panel reads. They are shared with the ledger report script,
# so they live here instead of being spelled as literals at every call site.
JUDGE_SCORES_KEY = "judge_scores"
ARTIFACT_ID_KEY = "artifact_id"


class PanelVerdict(StrEnum):
    """Gate shorthand derived from the pooled decision.

    ``REVISE`` is a pass that still carries scrapes, so the coder revises
    instead of shipping as-is.
    """

    APPROVE = "approve"
    REVISE = "revise"
    REJECT = "reject"


@dataclass(frozen=True)
class JudgeVerdict:
    """One judge's blind verdict.

    Either a flat ``score`` or per-criterion ``criteria`` scores (or both);
    ``defects`` carries stable defect ids, never prose. :meth:`overall` is
    the scalar the flat pooling path uses.
    """

    score: float | None = None
    note: str = ""
    criteria: dict[str, float] = field(default_factory=dict)
    defects: tuple[str, ...] = ()

    def overall(self) -> float | None:
        """Scalar score: the flat score, else the mean of the criteria."""
        if self.score is not None:
            return clip_score(self.score)
        if self.criteria:
            return clip_score(sum(self.criteria.values()) / len(self.criteria))
        return None


@dataclass(frozen=True)
class PanelResult:
    """Outcome of the panel.

    ``decision`` is ``True`` when the pooled score exceeds 0.5, ``False``
    otherwise, and ``None`` when the panel abstains (no usable verdict).
    ``criteria`` holds the pooled per-criterion scores, ``defects`` the union
    of the defect ids the judges named, and ``verdict`` the gate shorthand:
    :class:`PanelVerdict` ``approve`` (pass, no defects), ``revise`` (pass
    with scrapes) or ``reject``.
    """

    decision: bool | None
    score: float | None
    n_judges: int
    criteria: dict[str, float] = field(default_factory=dict)
    defects: tuple[str, ...] = ()
    verdict: PanelVerdict | None = None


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
    as \"no decay\" to keep the function total.
    """
    if half_life <= 0:
        return float(weight0)
    return float(weight0) * 0.5 ** (age / half_life)


def ledger_weight(
    hits: float,
    misses: float,
    age: float,
    half_life: float,
    z: float = Z_95,
) -> float:
    """Judge weight from its verified ledger hit rate.

    The hit/miss counters are decayed by age (``0.5 ** (age / half_life)``)
    and the Wilson lower bound of the decayed hit rate becomes the weight.
    A judge with no recorded evidence has no proven accuracy: it gets the
    neutral weight ``1.0`` so it neither dominates nor gets excluded.
    """
    h = float(hits) * decayed_weight(1.0, age, half_life)
    m = float(misses) * decayed_weight(1.0, age, half_life)
    if h + m <= 0.0:
        return 1.0
    return max(wilson_lower(h, h + m, z), SCORE_MIN)


def pool_log_odds(
    scores: list[float],
    weights: list[float] | None = None,
) -> PanelResult:
    """Pool scalar verdicts into one decision via weighted log-odds.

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
    for score, weight in zip(scores, weights, strict=True):
        pooled += weight * to_log_odds(score)
        total_weight += weight
    if total_weight <= 0:
        return PanelResult(decision=None, score=None, n_judges=len(scores))
    pooled /= total_weight
    p = to_probability(pooled)
    return PanelResult(decision=p > 0.5, score=p, n_judges=len(scores))


def pool_criteria(
    verdicts: list[tuple[JudgeVerdict, float]],
) -> dict[str, float]:
    """Pool each criterion separately over the judges that scored it."""
    names: list[str] = []
    for verdict, _ in verdicts:
        for name in verdict.criteria:
            if name not in names:
                names.append(name)
    pooled: dict[str, float] = {}
    for name in names:
        scores: list[float] = []
        weights: list[float] = []
        for verdict, weight in verdicts:
            score = verdict.criteria.get(name)
            if score is None:
                continue
            scores.append(score)
            weights.append(weight)
        result = pool_log_odds(scores, weights)
        if result.score is not None:
            pooled[name] = result.score
    return pooled


def pool_panel(verdicts: list[tuple[JudgeVerdict, float]]) -> PanelResult:
    """Pool a whole panel: per-criterion log-odds, defect ids unioned.

    The overall score is the sigmoid of the mean per-criterion log-odds, so
    criteria count once each regardless of how many judges scored them. A
    verdict naming defects still passes on score but returns ``revise``.
    """
    if not verdicts:
        return PanelResult(decision=None, score=None, n_judges=0)
    usable = [
        (verdict, weight)
        for verdict, weight in verdicts
        if verdict.overall() is not None and weight > 0
    ]
    if not usable:
        return PanelResult(decision=None, score=None, n_judges=0)

    criteria = pool_criteria(usable)
    defects: list[str] = []
    for verdict, _ in usable:
        for defect in verdict.defects:
            if defect not in defects:
                defects.append(defect)

    if criteria:
        mean_log_odds = sum(to_log_odds(p) for p in criteria.values()) / len(criteria)
        pooled = to_probability(mean_log_odds)
    else:
        flat = pool_log_odds(
            [verdict.overall() for verdict, _ in usable],
            [weight for _, weight in usable],
        )
        if flat.score is None:
            return PanelResult(decision=None, score=None, n_judges=0)
        pooled = flat.score

    decision = pooled > 0.5
    if not decision:
        verdict_word = PanelVerdict.REJECT
    elif defects:
        verdict_word = PanelVerdict.REVISE
    else:
        verdict_word = PanelVerdict.APPROVE
    return PanelResult(
        decision=decision,
        score=pooled,
        n_judges=len(usable),
        criteria=criteria,
        defects=tuple(defects),
        verdict=verdict_word,
    )


def pool_verdicts(verdicts: list[tuple[JudgeVerdict, float]]) -> PanelResult:
    """Panel entry point with the one-judge fallback.

    ``verdicts`` is a list of ``(verdict, ledger_weight)`` pairs. A single
    valid verdict passes through with its ledger weight; zero valid verdicts
    abstain; two or more go through :func:`pool_panel`.
    """
    if len(verdicts) == 0:
        return PanelResult(decision=None, score=None, n_judges=0)
    if len(verdicts) == 1:
        verdict, weight = verdicts[0]
        score = verdict.overall()
        if score is None or weight <= 0:
            return PanelResult(decision=None, score=None, n_judges=0)
        p = to_probability(weight * to_log_odds(score))
        word = (
            PanelVerdict.REJECT
            if p <= 0.5
            else (PanelVerdict.REVISE if verdict.defects else PanelVerdict.APPROVE)
        )
        return PanelResult(
            decision=p > 0.5,
            score=p,
            n_judges=1,
            criteria=dict(verdict.criteria),
            defects=tuple(verdict.defects),
            verdict=word,
        )
    return pool_panel(verdicts)


def _criterion_scores(raw: object) -> dict[str, float]:
    """Normalise one judge's criterion scores to ``{criterion: 0..1}``.

    Accepts a mapping of criterion to a bare score or to ``{score|value: n}``;
    anything else (a list, a string, a missing key) contributes no score rather
    than raising, because a judge may omit criteria it cannot assess.
    """
    """Validate a ``criteria`` object: 1..N named scores in [0, 1].

    Expected shape: ``{"correctness": 0.8, "tests": 1.0}`` — a flat JSON
    object with non-empty string names and finite numeric values. Raises
    ``ValueError`` for any other shape, so a malformed verdict fails at parse
    time instead of poisoning the pooled score.
    """
    if not isinstance(raw, dict) or not raw:
        raise ValueError("verdict 'criteria' must be a non-empty JSON object")
    criteria: dict[str, float] = {}
    for name, value in raw.items():
        if not isinstance(name, str) or not name.strip():
            raise ValueError("verdict criterion names must be non-empty strings")
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError(f"criterion {name!r} must carry a numeric score")
        score = float(value)
        if not math.isfinite(score):
            raise ValueError(f"criterion {name!r} must be finite")
        if not 0.0 <= score <= 1.0:
            raise ValueError(f"criterion {name!r} must be in [0, 1], got {score}")
        criteria[name] = score
    return criteria


def _defect_ids(raw: object) -> tuple[str, ...]:
    """Validate a ``defects`` list: non-empty, prose-free ids."""
    if raw is None:
        return ()
    if not isinstance(raw, list):
        raise ValueError("verdict 'defects' must be a JSON list")
    defects: list[str] = []
    for item in raw:
        if not isinstance(item, str) or not item.strip():
            raise ValueError("defect ids must be non-empty strings")
        if item not in defects:
            defects.append(item)
    return tuple(defects)


def parse_verdict(text: str) -> JudgeVerdict:
    """Strict-JSON blind verdict parsing.

    Accepts only a bare JSON object with known keys, per-criterion scores
    (and/or a flat ``score``) in [0, 1], and an optional defect-id list. Any
    prose wrapper, code fence, unknown key or out-of-range score raises
    ``ValueError`` \u2014 there is deliberately no extraction/fallback logic.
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
    unknown = set(obj) - VERDICT_KEYS
    if unknown:
        raise ValueError(f"verdict carries unknown keys: {sorted(unknown)}")

    criteria: dict[str, float] = {}
    if "criteria" in obj:
        criteria = _criterion_scores(obj["criteria"])
    score: float | None = None
    if "score" in obj:
        raw_score = obj["score"]
        if isinstance(raw_score, bool) or not isinstance(raw_score, (int, float)):
            raise ValueError("verdict 'score' must be a number")
        score = float(raw_score)
        if not math.isfinite(score):
            raise ValueError("verdict score must be finite")
        if not 0.0 <= score <= 1.0:
            raise ValueError(f"verdict score must be in [0, 1], got {score}")
    if score is None and not criteria:
        raise ValueError("verdict must carry 'criteria' or a numeric 'score'")

    note = obj.get("note", "")
    if not isinstance(note, str):
        raise ValueError("verdict 'note' must be a string")
    return JudgeVerdict(
        score=score,
        note=note,
        criteria=criteria,
        defects=_defect_ids(obj.get("defects")),
    )

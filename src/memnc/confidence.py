"""Deterministic confidence-trigger evaluation (roadmap E4, v1).

Pure module: no LLM calls, no I/O. Given a task/turn result envelope it
emits an ask decision when any deterministic trigger fires.

Triggers (v1 only):

- ``LOW_CONFIDENCE``      — explicit self-reported confidence below threshold.
- ``CRITIC_DISAGREEMENT`` — critic/verdict disagreement.
- ``REPAIR_LIMIT``        — repeated repair rounds beyond the configured limit.
- ``BUDGET_FAILURE``      — typed budget failure (turn/step/timeout/empty
  answer, per T4.7 ``failclass`` kinds).
- ``UNCERTAINTY_MARKER``  — explicit ASK/CLARIFY token, or an unparseable
  answer when strict JSON was required.

Ledger events: every fired trigger records one ledger event dict with
``trigger_id``, ``evidence``, ``decision`` and task/turn ids. The runtime's
``bus.emit_event`` is async/NATS-bound, so it is wrapped behind an injectable
sink callable (``event -> None``) rather than imported here; the default sink
is a no-op logger, keeping this module pure and testable. Callers wire the
sink to ``bus.emit_event`` (or the journal) at the call site.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any

LOW_CONFIDENCE = "low_confidence"
CRITIC_DISAGREEMENT = "critic_disagreement"
REPAIR_LIMIT = "repair_limit"
BUDGET_FAILURE = "budget_failure"
UNCERTAINTY_MARKER = "uncertainty_marker"

ALL_TRIGGERS = frozenset(
    {LOW_CONFIDENCE, CRITIC_DISAGREEMENT, REPAIR_LIMIT, BUDGET_FAILURE, UNCERTAINTY_MARKER}
)

BUDGET_KINDS = frozenset({"turn_limit", "step_limit", "timeout", "empty_answer"})
DISAGREEMENT_VERDICTS = frozenset({"disagree", "reject", "fail"})
DEFAULT_MARKERS = ("ASK", "CLARIFY")


@dataclass(frozen=True)
class ConfidenceConfig:
    """Trigger thresholds and enablement, with safe defaults."""

    confidence_threshold: float = 0.4
    max_repair_rounds: int = 2
    enabled_triggers: frozenset = field(default=ALL_TRIGGERS)
    uncertainty_markers: tuple = field(default=DEFAULT_MARKERS)

    @classmethod
    def from_dict(cls, data: Mapping[str, Any] | None) -> ConfidenceConfig:
        data = data or {}
        return cls(
            confidence_threshold=float(data.get("confidence_threshold", 0.4)),
            max_repair_rounds=int(data.get("max_repair_rounds", 2)),
            enabled_triggers=frozenset(data.get("enabled_triggers", ALL_TRIGGERS)),
            uncertainty_markers=tuple(data.get("uncertainty_markers", DEFAULT_MARKERS)),
        )


@dataclass(frozen=True)
class AskDecision:
    decision: str  # "ask" | "continue"
    fired: tuple = field(default=())  # tuple of (trigger_id, evidence)

    @property
    def should_ask(self) -> bool:
        return bool(self.fired)


def _noop_sink(event: Mapping[str, Any]) -> None:  # pragma: no cover - default
    return None


def _check_low_confidence(env: Mapping[str, Any], cfg: ConfidenceConfig):
    conf = env.get("confidence")
    if isinstance(conf, (int, float)) and not isinstance(conf, bool) and conf < cfg.confidence_threshold:
        return {"confidence": conf, "threshold": cfg.confidence_threshold}
    return None


def _check_critic_disagreement(env: Mapping[str, Any], cfg: ConfidenceConfig):
    critic = env.get("critic")
    if isinstance(critic, Mapping):
        verdict = critic.get("verdict")
        if isinstance(verdict, str) and verdict.lower() in DISAGREEMENT_VERDICTS:
            return {"critic_verdict": verdict, "verdict": env.get("verdict")}
    main, critic_v = env.get("verdict"), env.get("critic_verdict")
    if main is not None and critic_v is not None and main != critic_v:
        return {"verdict": main, "critic_verdict": critic_v}
    return None


def _check_repair_limit(env: Mapping[str, Any], cfg: ConfidenceConfig):
    rounds = env.get("repair_rounds")
    if isinstance(rounds, int) and not isinstance(rounds, bool) and rounds > cfg.max_repair_rounds:
        return {"repair_rounds": rounds, "max_repair_rounds": cfg.max_repair_rounds}
    return None


def _check_budget_failure(env: Mapping[str, Any], cfg: ConfidenceConfig):
    failure = env.get("budget_failure")
    if not isinstance(failure, Mapping):
        return None
    kind = failure.get("kind")
    if isinstance(kind, str) and kind in BUDGET_KINDS:
        return {"kind": kind, "detail": failure.get("detail", "")}
    return None


def _check_uncertainty_marker(env: Mapping[str, Any], cfg: ConfidenceConfig):
    answer = env.get("answer")
    if isinstance(answer, str):
        for marker in cfg.uncertainty_markers:
            if marker in answer:
                return {"marker": marker}
    if env.get("strict_json") and isinstance(answer, str):
        try:
            json.loads(answer)
        except (ValueError, TypeError):
            return {"reason": "unparseable_strict_json"}
    return None


_TRIGGER_CHECKS = {
    LOW_CONFIDENCE: _check_low_confidence,
    CRITIC_DISAGREEMENT: _check_critic_disagreement,
    REPAIR_LIMIT: _check_repair_limit,
    BUDGET_FAILURE: _check_budget_failure,
    UNCERTAINTY_MARKER: _check_uncertainty_marker,
}


def evaluate(
    envelope: Mapping[str, Any],
    config: ConfidenceConfig | None = None,
    sink: Callable[[Mapping[str, Any]], None] | None = None,
) -> AskDecision:
    """Evaluate an envelope deterministically and record fired triggers."""
    cfg = config or ConfidenceConfig()
    record = sink if sink is not None else _noop_sink
    env = envelope or {}
    task_id, turn_id = env.get("task_id"), env.get("turn_id")
    fired = []
    for trigger_id, check in _TRIGGER_CHECKS.items():
        if trigger_id not in cfg.enabled_triggers:
            continue
        evidence = check(env, cfg)
        if evidence is None:
            continue
        decision = "ask"
        fired.append((trigger_id, evidence))
        record(
            {
                "trigger_id": trigger_id,
                "evidence": evidence,
                "decision": decision,
                "task_id": task_id,
                "turn_id": turn_id,
            }
        )
    return AskDecision(decision="ask" if fired else "continue", fired=tuple(fired))

"""Unit tests for the deterministic confidence-trigger evaluation (E4 v1)."""

import pytest

from memnc.confidence import (
    BUDGET_FAILURE,
    CRITIC_DISAGREEMENT,
    LOW_CONFIDENCE,
    REPAIR_LIMIT,
    UNCERTAINTY_MARKER,
    AskDecision,
    ConfidenceConfig,
    evaluate,
)


@pytest.fixture()
def sink():
    events = []
    return events, events.append


def base(**over):
    env = {"task_id": "t1", "turn_id": "u1"}
    env.update(over)
    return env


def test_default_config_values():
    cfg = ConfidenceConfig()
    assert cfg.confidence_threshold == 0.4
    assert cfg.max_repair_rounds == 2
    assert UNCERTAINTY_MARKER in cfg.enabled_triggers
    assert cfg.uncertainty_markers == ("ASK", "CLARIFY")


def test_low_confidence_fires(sink):
    events, rec = sink
    d = evaluate(base(confidence=0.1), sink=rec)
    assert d.should_ask and d.decision == "ask"
    assert d.fired[0][0] == LOW_CONFIDENCE
    assert d.fired[0][1]["confidence"] == 0.1
    assert events[0]["trigger_id"] == LOW_CONFIDENCE


def test_confidence_at_or_above_threshold_does_not_fire(sink):
    events, rec = sink
    d = evaluate(base(confidence=0.4), sink=rec)
    assert not d.should_ask
    assert events == []


def test_critic_disagreement_fires(sink):
    events, rec = sink
    d = evaluate(base(critic={"verdict": "disagree"}), sink=rec)
    assert d.fired[0][0] == CRITIC_DISAGREEMENT
    assert events[0]["decision"] == "ask"


def test_critic_agreement_does_not_fire(sink):
    events, rec = sink
    d = evaluate(base(critic={"verdict": "approve"}, verdict="approve"), sink=rec)
    assert not d.should_ask


def test_repair_limit_fires(sink):
    events, rec = sink
    d = evaluate(base(repair_rounds=3), sink=rec)
    assert d.fired[0][0] == REPAIR_LIMIT
    assert d.fired[0][1]["max_repair_rounds"] == 2


def test_repair_within_limit_does_not_fire():
    assert not evaluate(base(repair_rounds=2)).should_ask


@pytest.mark.parametrize("kind", ["turn_limit", "step_limit", "timeout", "empty_answer"])
def test_typed_budget_failures(kind, sink):
    events, rec = sink
    d = evaluate(base(budget_failure={"kind": kind, "detail": "x"}), sink=rec)
    assert d.fired[0][0] == BUDGET_FAILURE
    assert d.fired[0][1]["kind"] == kind
    assert events[0]["evidence"]["detail"] == "x"


def test_unknown_budget_kind_does_not_fire():
    assert not evaluate(base(budget_failure={"kind": "vibes"})).should_ask


@pytest.mark.parametrize("marker", ["ASK", "CLARIFY"])
def test_uncertainty_markers_fire(marker):
    d = evaluate(base(answer=f"need {marker} here"))
    assert d.fired[0][0] == UNCERTAINTY_MARKER


def test_unparseable_strict_json_fires():
    d = evaluate(base(answer="not json{", strict_json=True))
    assert d.fired[0][0] == UNCERTAINTY_MARKER
    assert d.fired[0][1]["reason"] == "unparseable_strict_json"


def test_valid_strict_json_does_not_fire():
    assert not evaluate(base(answer='{"ok": 1}', strict_json=True)).should_ask


def test_disabled_triggers_do_not_fire(sink):
    events, rec = sink
    cfg = ConfidenceConfig(enabled_triggers=frozenset({LOW_CONFIDENCE}))
    d = evaluate(base(confidence=0.0, repair_rounds=9), cfg, sink=rec)
    assert [t for t, _ in d.fired] == [LOW_CONFIDENCE]
    assert len(events) == 1


def test_clean_envelope_no_ask_no_events(sink):
    events, rec = sink
    d = evaluate(base(confidence=0.9, repair_rounds=0, answer="done"), sink=rec)
    assert isinstance(d, AskDecision)
    assert d.decision == "continue" and not d.fired
    assert events == []


def test_each_fired_trigger_records_one_ledger_event(sink):
    events, rec = sink
    env = base(confidence=0.1, repair_rounds=5, budget_failure={"kind": "timeout"},
               answer="ASK please", task_id="task9", turn_id="turn3")
    evaluate(env, sink=rec)
    assert len(events) == 4
    for ev in events:
        assert set(ev) >= {"trigger_id", "evidence", "decision", "task_id", "turn_id"}
        assert ev["decision"] == "ask"
        assert ev["task_id"] == "task9" and ev["turn_id"] == "turn3"
    assert {ev["trigger_id"] for ev in events} == {
        LOW_CONFIDENCE, REPAIR_LIMIT, BUDGET_FAILURE, UNCERTAINTY_MARKER}


def test_default_sink_is_noop():
    assert evaluate(base(confidence=0.0)).should_ask  # no sink passed, no crash

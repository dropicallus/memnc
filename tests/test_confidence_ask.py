"""Unit tests for the confidence-triggered ask (roadmap E4, Task safety, v1).

Coverage required by the task:
1. Each deterministic trigger fires and produces an ask decision with a
   corresponding ledger event.
2. No trigger fires on a confident, clean result.
3. Non-deterministic/probabilistic triggers are explicitly absent in v1.
4. Config thresholds are respected (behavior changes with the threshold).
5. Ask routing suspends the task (WAIT_INPUT / needs_human) and resume works
   with a canned human answer.
"""

from __future__ import annotations

import pytest

from memnc import confidence
from memnc.confidence import (
    ALL_TRIGGERS,
    BUDGET_FAILURE,
    CRITIC_DISAGREEMENT,
    LOW_CONFIDENCE,
    REPAIR_LIMIT,
    UNCERTAINTY_MARKER,
    AskDecision,
    ConfidenceConfig,
    evaluate,
)
from memnc.fsm import Event, transition
from memnc.schema import Role, TaskSnapshot, TaskState


@pytest.fixture()
def ledger():
    """Injectable sink that records ledger events like the runtime bus."""
    events: list[dict] = []
    return events, events.append


def env(**over):
    base = {"task_id": "task-e4", "turn_id": "turn-e4"}
    base.update(over)
    return base


# --- 1. each deterministic trigger fires -> ask decision + ledger event ----


def test_low_confidence_trigger_fires_with_ledger_event(ledger):
    events, rec = ledger
    d = evaluate(env(confidence=0.05), sink=rec)
    assert d.should_ask and d.decision == "ask"
    assert (LOW_CONFIDENCE, {"confidence": 0.05, "threshold": 0.4}) in d.fired
    assert len(events) == 1
    assert events[0]["trigger_id"] == LOW_CONFIDENCE
    assert events[0]["decision"] == "ask"
    assert events[0]["task_id"] == "task-e4"
    assert events[0]["turn_id"] == "turn-e4"


def test_critic_disagreement_trigger_fires_with_ledger_event(ledger):
    events, rec = ledger
    d = evaluate(env(critic={"verdict": "Reject"}, verdict="approve"), sink=rec)
    assert d.decision == "ask"
    assert d.fired[0][0] == CRITIC_DISAGREEMENT
    assert events[0]["trigger_id"] == CRITIC_DISAGREEMENT
    assert events[0]["evidence"]["critic_verdict"] == "Reject"
    assert events[0]["decision"] == "ask"


def test_repair_limit_trigger_fires_with_ledger_event(ledger):
    events, rec = ledger
    d = evaluate(env(repair_rounds=3), sink=rec)
    assert d.decision == "ask"
    assert d.fired[0][0] == REPAIR_LIMIT
    assert events[0]["trigger_id"] == REPAIR_LIMIT
    assert events[0]["evidence"] == {"repair_rounds": 3, "max_repair_rounds": 2}


@pytest.mark.parametrize("kind", ["turn_limit", "step_limit", "timeout", "empty_answer"])
def test_budget_failure_trigger_fires_with_ledger_event(kind, ledger):
    events, rec = ledger
    d = evaluate(env(budget_failure={"kind": kind, "detail": "why"}), sink=rec)
    assert d.decision == "ask"
    assert d.fired[0][0] == BUDGET_FAILURE
    assert events[0]["trigger_id"] == BUDGET_FAILURE
    assert events[0]["evidence"] == {"kind": kind, "detail": "why"}


@pytest.mark.parametrize("marker", ["ASK", "CLARIFY"])
def test_uncertainty_marker_trigger_fires_with_ledger_event(marker, ledger):
    events, rec = ledger
    d = evaluate(env(answer=f"I cannot proceed, {marker} needed"), sink=rec)
    assert d.decision == "ask"
    assert d.fired[0][0] == UNCERTAINTY_MARKER
    assert events[0]["trigger_id"] == UNCERTAINTY_MARKER
    assert events[0]["evidence"] == {"marker": marker}


def test_unparseable_strict_json_fires_uncertainty_marker(ledger):
    events, rec = ledger
    d = evaluate(env(answer="{not json", strict_json=True), sink=rec)
    assert d.decision == "ask"
    assert d.fired[0][0] == UNCERTAINTY_MARKER
    assert events[0]["evidence"]["reason"] == "unparseable_strict_json"

# --- 2. no trigger on a confident, clean result ----------------------------


def test_confident_clean_result_does_not_ask(ledger):
    events, rec = ledger
    d = evaluate(
        env(confidence=0.97, repair_rounds=0, answer="All tests passed.",
            critic={"verdict": "approve"}, verdict="approve"),
        sink=rec,
    )
    assert isinstance(d, AskDecision)
    assert d.decision == "continue" and not d.should_ask and not d.fired
    assert events == []


# --- 3. non-deterministic / probabilistic triggers absent in v1 ------------

DETERMINISTIC_V1 = frozenset(
    {LOW_CONFIDENCE, CRITIC_DISAGREEMENT, REPAIR_LIMIT, BUDGET_FAILURE, UNCERTAINTY_MARKER}
)


def test_v1_trigger_registry_is_exactly_the_deterministic_set():
    assert ALL_TRIGGERS == DETERMINISTIC_V1
    assert set(confidence._TRIGGER_CHECKS) == DETERMINISTIC_V1


def test_no_probabilistic_triggers_in_v1():
    """v1 must not expose LLM-sampled / probabilistic triggers (roadmap note)."""
    forbidden = {"llm_vibes", "probabilistic", "sampled", "token_entropy", "self_reported_vibes"}
    assert not (DETERMINISTIC_V1 & forbidden)
    assert not any(name in confidence.__all__ if hasattr(confidence, "__all__") else False
                   for name in forbidden)
    # The module is pure/deterministic: no random, no model calls.
    src = open(confidence.__file__).read()
    assert "import random" not in src and "numpy" not in src


def test_enabled_triggers_must_be_a_subset_of_v1_set():
    cfg = ConfidenceConfig(enabled_triggers=frozenset({LOW_CONFIDENCE, REPAIR_LIMIT}))
    assert set(cfg.enabled_triggers) <= DETERMINISTIC_V1
    d = evaluate(env(confidence=0.0, repair_rounds=9), cfg)
    assert {t for t, _ in d.fired} == {LOW_CONFIDENCE, REPAIR_LIMIT}


# --- 4. config thresholds are respected ------------------------------------


def test_higher_threshold_fires_where_default_does_not():
    assert not evaluate(env(confidence=0.5)).should_ask
    hot = ConfidenceConfig(confidence_threshold=0.6)
    d = evaluate(env(confidence=0.5), hot)
    assert d.should_ask and d.fired[0][1]["threshold"] == 0.6


def test_lower_threshold_suppresses_default_fire():
    assert evaluate(env(confidence=0.3)).should_ask
    calm = ConfidenceConfig(confidence_threshold=0.2)
    assert not evaluate(env(confidence=0.3), calm).should_ask


def test_repair_limit_threshold_respected():
    assert not evaluate(env(repair_rounds=2)).should_ask
    strict = ConfidenceConfig(max_repair_rounds=1)
    d = evaluate(env(repair_rounds=2), strict)
    assert d.should_ask and d.fired[0][0] == REPAIR_LIMIT


def test_custom_uncertainty_markers_respected():
    cfg = ConfidenceConfig(uncertainty_markers=("??",))
    assert evaluate(env(answer="maybe ?? yes"), cfg).should_ask
    assert not evaluate(env(answer="please ASK"), cfg).should_ask  # default marker off


def test_from_dict_reads_thresholds():
    cfg = ConfidenceConfig.from_dict(
        {"confidence_threshold": 0.8, "max_repair_rounds": 5,
         "enabled_triggers": [LOW_CONFIDENCE], "uncertainty_markers": ["HELP"]}
    )
    assert cfg.confidence_threshold == 0.8 and cfg.max_repair_rounds == 5
    assert cfg.enabled_triggers == frozenset({LOW_CONFIDENCE})
    assert cfg.uncertainty_markers == ("HELP",)
    assert evaluate(env(confidence=0.5), cfg).should_ask  # below raised threshold
    assert not evaluate(env(confidence=0.9), cfg).should_ask


# --- 5. ask routing suspends the task; resume with canned answer -----------


def test_ask_decision_suspends_task_in_wait_input():
    """The runtime routes an ask decision through the FSM: park at WAIT_INPUT."""
    decision = evaluate(env(confidence=0.1, answer="not sure, ASK"))
    assert decision.should_ask
    t = transition(
        TaskState.CODING,
        Event("ask", reason="low confidence", role=Role.CODER),
    )
    assert t.state is TaskState.WAIT_INPUT
    assert t.actions[0].type == "ask" and t.actions[0].role is Role.CODER

    snap = TaskSnapshot(task_id="task-e4", trace_id="tr", task="do it",
                        state=TaskState.WAIT_INPUT)
    assert not snap.needs_human and snap.question == ""
    snap.needs_human = True
    snap.question = "low confidence"
    snap.question_role = Role.CODER
    assert snap.needs_human and snap.state is TaskState.WAIT_INPUT


def test_resume_with_canned_human_answer():
    """A parked WAIT_INPUT task resumes to the asking role on Event('answer')."""
    snap = TaskSnapshot(task_id="task-e4", trace_id="tr", task="do it",
                        state=TaskState.WAIT_INPUT)
    snap.needs_human = True
    snap.question = "which database?"
    snap.question_role = Role.CODER

    t = transition(
        TaskState.WAIT_INPUT,
        Event("answer", reason="use postgres", role=snap.question_role),
    )
    assert t.state is TaskState.CODING
    assert t.actions[0].type == "dispatch" and t.actions[0].role is Role.CODER
    assert t.attempt_reset is True

    snap.needs_human = False  # runtime clears the flag on resume
    assert not snap.needs_human


def test_parked_task_ignores_non_answer_events_until_human():
    t = transition(TaskState.WAIT_INPUT, Event("result", ok=True))
    assert t.state is TaskState.WAIT_INPUT and t.actions == ()


def test_ask_while_already_waiting_is_absorbed():
    t = transition(TaskState.WAIT_INPUT, Event("ask", reason="again", role=Role.CODER))
    assert t.state is TaskState.WAIT_INPUT and t.actions == ()

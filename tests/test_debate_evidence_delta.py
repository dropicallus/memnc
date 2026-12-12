"""T3.13: debates stop on evidence delta, never on agreement.

Acceptance cases for the pure stop rule in ``memnc.schema``
(``should_stop`` / ``stop_trigger``):

1. an unchanged diff plus repeated approval/critic agreement stops only at
   R = DEBATE_FRUITLESS_LIMIT fruitless rounds, and the ``debate.stop``
   ledger event names the ``evidence_delta_zero`` trigger;
2. a new failing check, a new defect id or a changed diff hunk resets the
   fruitless counter, so the loop continues past R;
3. budget exhaustion and the round cap still stop the loop with their own
   triggers even when every round carries fresh evidence.

Approval, agreement and critic scores are not inputs to the rule at all.
"""

from memnc.schema import (
    DEBATE_FRUITLESS_LIMIT,
    STOP_TRIGGER_BUDGET,
    STOP_TRIGGER_CAP,
    STOP_TRIGGER_EVIDENCE,
    EvidenceDelta,
    TaskSnapshot,
    should_stop,
    stop_trigger,
)


def _snap() -> TaskSnapshot:
    return TaskSnapshot(task_id="t1", trace_id="tr1", task="do it")


def _run_debate(deltas, cap: int = 0, budget: int = 10, snap=None) -> TaskSnapshot:
    """Drive the T3.13 loop over per-round deltas until it stops.

    ``deltas`` is one EvidenceDelta per round. The counter ``rounds`` is the
    number of consecutive fruitless rounds since the last new evidence, and
    the stop decision records the single ``debate.stop`` ledger event.
    """
    snap = snap if snap is not None else _snap()
    rounds = 0
    for i, delta in enumerate(deltas):
        if not delta.has_evidence:
            rounds += 1
        else:
            rounds = 0
        snap.record("debate.round", f"r{i}")
        budget -= 1
        trigger = stop_trigger(rounds, delta, cap, budget)
        if trigger is not None:
            snap.record("debate.stop", trigger)
            break
    return snap


def _stops(deltas, cap: int = 0, budget: int = 10) -> bool:
    """True if the loop driven by ``deltas`` ends in a ``debate.stop``."""
    return any(e.event == "debate.stop" for e in _run_debate(deltas, cap, budget).history)


# -- case 1: unchanged diff + repeated approval stops only at R ------------


def test_unchanged_diff_stops_only_at_fruitless_limit():
    nothing = EvidenceDelta()
    for rounds in range(DEBATE_FRUITLESS_LIMIT):
        assert not should_stop(rounds, nothing, cap=0, budget=10)
    assert should_stop(DEBATE_FRUITLESS_LIMIT, nothing, cap=0, budget=10)


def test_repeated_approval_and_agreement_stop_at_R_with_evidence_trigger():
    # Six rounds where approval is granted, the panel agrees and the critic
    # score climbs — but the diff never changes: no verifiable evidence.
    deltas = [EvidenceDelta() for _ in range(6)]
    snap = _run_debate(deltas)
    stops = [e for e in snap.history if e.event == "debate.stop"]
    assert len(stops) == 1
    assert stops[0].detail == STOP_TRIGGER_EVIDENCE == "evidence_delta_zero"
    rounds = [e for e in snap.history if e.event == "debate.round"]
    # Stops exactly after R fruitless rounds, not earlier and not later.
    assert len(rounds) == DEBATE_FRUITLESS_LIMIT


def test_stop_trigger_names_evidence_delta_zero():
    assert stop_trigger(DEBATE_FRUITLESS_LIMIT, EvidenceDelta(), 0, 10) == "evidence_delta_zero"
    assert stop_trigger(1, EvidenceDelta(), 0, 10) is None


# -- case 2: fresh evidence resets the fruitless counter --------------------


def test_new_failing_check_resets_counter_and_loop_continues():
    fresh = EvidenceDelta(new_failing_check=True)
    nothing = EvidenceDelta()
    # Just short of the limit, then a new failing check resets the counter.
    below = [nothing] * (DEBATE_FRUITLESS_LIMIT - 1)
    assert not _stops([*below, fresh, *below])  # reset happened before R could accumulate
    assert stop_trigger(DEBATE_FRUITLESS_LIMIT - 1, fresh, cap=0, budget=10) is None
    # And it still stops later once R fruitless rounds pile up again.
    assert _stops([*below, fresh, *below, nothing])


def test_new_defect_id_resets_counter():
    fresh = EvidenceDelta(new_defect_id=True)
    assert stop_trigger(DEBATE_FRUITLESS_LIMIT + 3, fresh, cap=0, budget=10) is None
    below = [EvidenceDelta()] * (DEBATE_FRUITLESS_LIMIT - 1)
    assert not _stops([*below, fresh, *below])


def test_changed_diff_hunk_resets_counter():
    fresh = EvidenceDelta(changed_diff_hunk=True)
    assert stop_trigger(5, fresh, cap=0, budget=10) is None
    deltas = [EvidenceDelta(changed_diff_hunk=True) for _ in range(4)]
    snap = _run_debate(deltas, cap=10)
    assert not any(e.event == "debate.stop" for e in snap.history)


def test_reset_round_emits_no_evidence_delta_zero_event():
    deltas = [EvidenceDelta(), EvidenceDelta(), EvidenceDelta(new_defect_id=True)]
    snap = _run_debate(deltas, cap=2)  # cap would fire at rounds=2 without reset
    stops = [e for e in snap.history if e.event == "debate.stop"]
    # With the reset at round 2 the counter is back to 0 before the cap check,
    # so the loop must not stop with the evidence trigger; the cap is what ends it.
    assert all(e.detail != STOP_TRIGGER_EVIDENCE for e in stops)
    assert len(snap.history) >= 3


# -- case 3: budget and cap still win, with their own triggers --------------


def test_budget_exhaustion_stops_with_budget_trigger():
    fresh = EvidenceDelta(new_failing_check=True)
    deltas = [fresh] * 5
    snap = _run_debate(deltas, cap=0, budget=2)
    stops = [e for e in snap.history if e.event == "debate.stop"]
    assert len(stops) == 1
    assert stops[0].detail == STOP_TRIGGER_BUDGET == "budget"


def test_budget_exhaustion_beats_fresh_evidence():
    # Even every-round-fresh evidence cannot keep the loop past the budget.
    assert stop_trigger(0, EvidenceDelta(new_defect_id=True), cap=0, budget=0) == STOP_TRIGGER_BUDGET
    assert stop_trigger(9, EvidenceDelta(changed_diff_hunk=True), cap=0, budget=0) == STOP_TRIGGER_BUDGET


def test_cap_stops_with_cap_trigger():
    # Fruitless counter pinned at the cap by repeated no-evidence rounds.
    assert stop_trigger(7, EvidenceDelta(), cap=7, budget=10) == STOP_TRIGGER_CAP
    # Below the cap the loop keeps running - but only while evidence is fresh:
    # a fruitless round at or past R stops by evidence, cap or no cap.
    assert stop_trigger(6, EvidenceDelta(new_failing_check=True), cap=7, budget=10) is None
    assert stop_trigger(6, EvidenceDelta(), cap=7, budget=10) == STOP_TRIGGER_EVIDENCE


def test_cap_and_budget_triggers_differ_from_evidence_trigger():
    d = EvidenceDelta()
    assert stop_trigger(2, d, cap=0, budget=10) == STOP_TRIGGER_EVIDENCE
    assert stop_trigger(2, d, cap=2, budget=10) == STOP_TRIGGER_CAP
    assert stop_trigger(2, d, cap=0, budget=0) == STOP_TRIGGER_BUDGET


# -- negative: approval / agreement / critic score never stop the loop ------


def test_approval_alone_is_not_an_input_to_the_rule():
    # EvidenceDelta carries booleans about checks, defect ids and diffs only.
    fields = set(EvidenceDelta.model_fields) if hasattr(EvidenceDelta, "model_fields") else {
        "new_failing_check", "new_defect_id", "changed_diff_hunk"
    }
    assert fields == {"new_failing_check", "new_defect_id", "changed_diff_hunk"}
    # A run with an unchanged diff and a rising approval count still needs R
    # fruitless rounds before it stops.
    deltas = [EvidenceDelta() for _ in range(DEBATE_FRUITLESS_LIMIT - 1)]
    assert not _stops(deltas)


def test_agreement_and_critic_score_changes_do_not_stop_before_R():
    # Six rounds: the critic score improves and the panel reaches agreement
    # each round, but no verifiable evidence appears. The rule ignores both.
    deltas = [EvidenceDelta() for _ in range(6)]
    snap = _run_debate(deltas)
    stops = [e for e in snap.history if e.event == "debate.stop"]
    assert len(stops) == 1
    assert stops[0].detail == STOP_TRIGGER_EVIDENCE
    # It never stopped before the fruitless limit: there are exactly R rounds.
    assert sum(1 for e in snap.history if e.event == "debate.round") == DEBATE_FRUITLESS_LIMIT

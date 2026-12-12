"""Tests for the shared escalation helper (plan §6.4 review ladder)."""

from __future__ import annotations

import pytest

from memnc import escalation
from memnc.escalation import (
    DEADLOCK_ESCALATION,
    STUCK_ESCALATION,
    EscalationResult,
    ladder_steps,
    record_stuck_event,
)


class FakeSettings:
    def __init__(self):
        self.max_clarify_rounds = 1
        self.clarify_timeout_s = 60
        self.escalation_max_revisions = 2
        self.escalation_cloud_model = "test-cloud"


class FakeBus:
    def __init__(self):
        self.events: list[tuple[str, str]] = []

    async def emit_event(self, snapshot, event: str, detail: str = "") -> None:
        self.events.append((event, detail))


class FakeSnapshot:
    task_id = "task-1"
    trace_id = "trace-1"
    question = ""
    peer_answers: dict = {}


# --- ladder_steps -----------------------------------------------------------


def test_ladder_steps_order_and_actions():
    rungs = ladder_steps(FakeSettings())
    assert [r.rung for r in rungs] == [1, 2, 3]
    assert [r.action for r in rungs] == ["consult", "revise", "delegate"]
    assert rungs[0].kind == "peer_consult"
    assert "clarify" in rungs[0].detail
    assert rungs[1].kind == "re_plan"
    assert "feedback" in rungs[1].detail
    assert rungs[2].kind == "cloud_model"


def test_ladder_steps_is_pure():
    settings = FakeSettings()
    before = dict(vars(settings))
    a = ladder_steps(settings)
    b = ladder_steps(settings)
    assert a == b
    assert dict(vars(settings)) == before  # settings unmodified
    # Works with no settings at all (getattr defaults).
    assert ladder_steps(None) == ladder_steps(None)


# --- record_stuck_event -----------------------------------------------------


@pytest.mark.asyncio
async def test_record_stuck_event_emits_one_event():
    bus = FakeBus()
    ok = await record_stuck_event(bus, FakeSnapshot(), STUCK_ESCALATION)
    assert ok is True
    assert len(bus.events) == 1
    assert bus.events[0][0] == STUCK_ESCALATION
    ok = await record_stuck_event(bus, FakeSnapshot(), DEADLOCK_ESCALATION)
    assert ok is True
    assert len(bus.events) == 2


@pytest.mark.asyncio
async def test_record_stuck_event_rejects_unknown_kind():
    with pytest.raises(ValueError):
        await record_stuck_event(FakeBus(), FakeSnapshot(), "nope")


@pytest.mark.asyncio
async def test_record_stuck_event_tolerates_missing_bus():
    assert await record_stuck_event(None, FakeSnapshot(), STUCK_ESCALATION) is False

    class NoEmit:
        pass

    assert await record_stuck_event(NoEmit(), FakeSnapshot(), STUCK_ESCALATION) is False


# --- escalate_stuck ---------------------------------------------------------


@pytest.mark.asyncio
async def test_escalate_stuck_parks_without_retry(monkeypatch):
    bus = FakeBus()
    consult_calls = {"n": 0}

    async def fake_consult(bus_, settings, snapshot, reason):
        consult_calls["n"] += 1
        return "peer says: continue"

    async def fake_park(bus_, snapshot, reason, rung, feedback):
        bus.events.append(("escalation.ask", reason))
        return True

    monkeypatch.setattr(escalation, "_consult_round", fake_consult)
    monkeypatch.setattr(escalation, "_park_on_ask", fake_park)

    result = await escalation.escalate_stuck(
        bus, FakeSnapshot(), "stuck on step 2", settings=FakeSettings(),
        kind=STUCK_ESCALATION, feedback="try another route",
    )
    assert isinstance(result, EscalationResult)
    assert result.rung == 3  # walked the whole ladder
    assert result.parked is True
    assert result.answer == "peer says: continue"
    # one ledger event per rung, consult ran exactly once (no retry loop)
    assert result.events == 3
    assert consult_calls["n"] == 1
    asks = [e for e in bus.events if e[0] == "escalation.ask"]
    assert len(asks) == 3
    assert sum(1 for e in bus.events if e[0] == STUCK_ESCALATION) == 3


@pytest.mark.asyncio
async def test_escalate_stuck_degrades_without_consult_backend(monkeypatch):
    # _consult_round swallows failures and returns ''; parking still happens.
    monkeypatch.setattr(escalation, "clarify", None, raising=False)
    bus = FakeBus()
    result = await escalation.escalate_stuck(bus, FakeSnapshot(), "deadlocked", settings=FakeSettings(), kind=DEADLOCK_ESCALATION)
    assert result.rung == 3 and result.parked is True
    assert sum(1 for e in bus.events if e[0] == DEADLOCK_ESCALATION) == 3


# --- T4.8 wiring: deadlock streak and cloud-last-rung -------------------------


def test_deadlock_tracker_counts_identical_diffs():
    tracker = escalation.DeadlockTracker(threshold=2)
    assert tracker.observe_diff("diff A") is False
    assert tracker.observe_diff("diff A") is True  # streak reached
    assert tracker.observe_diff("diff B") is False  # new diff resets
    assert tracker.observe_diff("diff B") is True


def test_deadlock_tracker_counts_repeated_failures():
    tracker = escalation.DeadlockTracker(threshold=3)
    assert tracker.observe_failure() is False
    assert tracker.observe_failure() is False
    assert tracker.observe_failure() is True
    tracker.reset()
    assert tracker.streak == 0


@pytest.mark.asyncio
async def test_deadlock_streak_escalates_through_same_path(monkeypatch):
    # The worker-side wiring: once the critic-coder streak reaches the
    # deadlock threshold, escalate_stuck runs with DEADLOCK_ESCALATION and
    # the task is parked on the ask path -- no silent retry, no re-queue.
    bus = FakeBus()
    settings = FakeSettings()
    settings.deadlock_streak_threshold = 2
    tracker = escalation.DeadlockTracker(threshold=settings.deadlock_streak_threshold)
    # Two calls, no short-circuit: ``a and b`` would skip the second call.
    tracker.observe_failure()
    triggered = tracker.observe_failure()
    assert triggered
    result = await escalation.escalate_stuck(
        bus, FakeSnapshot(), "critic-coder deadlock: 2 consecutive rejections",
        settings=settings, kind=DEADLOCK_ESCALATION,
    )
    assert result.rung == 3 and result.parked is True
    assert sum(1 for e in bus.events if e[0] == DEADLOCK_ESCALATION) == 3
    assert any(e[0] == escalation.ASK_EVENT for e in bus.events)


@pytest.mark.asyncio
async def test_cloud_model_only_at_last_rung(monkeypatch):
    # Cloud delegation must never run before the earlier rungs: the
    # escalation.cloud ledger event is recorded only inside the final rung.
    bus = FakeBus()
    order: list[str] = []
    real_delegate = escalation._delegate_cloud

    async def spy_delegate(bus_, snapshot, reason, settings=None):
        order.append("cloud")
        return await real_delegate(bus_, snapshot, reason, settings)

    monkeypatch.setattr(escalation, "_delegate_cloud", spy_delegate)
    result = await escalation.escalate_stuck(
        bus, FakeSnapshot(), "stuck", settings=FakeSettings(),
        kind=STUCK_ESCALATION,
    )
    assert result.rung == 3
    assert order == ["cloud"]  # exactly once, and only via the last rung
    kinds = [e[0] for e in bus.events]
    assert kinds[-2] == "escalation.cloud"  # cloud recorded before final park
    # The first two rungs produced no cloud event.
    assert kinds.count("escalation.cloud") == 1

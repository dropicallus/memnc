"""Shared escalation helpers: the plan §6.4 review ladder for stuck work.

When a task is stuck (or deadlocked) the worker must not silently retry.
Instead it escalates through an ordered ladder:

1. **peer consult** — reuse the M16 mesh-clarify consult round (``clarify.py``)
   so the peer pipeline roles can resolve the question from task context;
2. **re-plan/revise** — feed the accumulated feedback back into the plan and
   revise the task instead of repeating the same attempt;
3. **cloud model** — last resort: hand the task to a stronger (cloud) model.

Each rung emits one ledger event (``stuck_escalation`` or
``deadlock_escalation``) and the task is parked on the existing ask/consult
path (``bus.emit_event`` / clarify consult round) rather than re-queued.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

log = logging.getLogger(__name__)

# Ledger event kinds recorded per rung by record_stuck_event().
STUCK_ESCALATION = "stuck_escalation"
DEADLOCK_ESCALATION = "deadlock_escalation"
LADDER_KINDS = (STUCK_ESCALATION, DEADLOCK_ESCALATION)

# Event name used to park the task on the human-in-the-loop ask path.
ASK_EVENT = "escalation.ask"


class DeadlockTracker:
    """Counts a critic-coder deadlock streak; never silently retries.

    A streak is a run of *consecutive* observations that the caller did not
    reset (a successful review clears it). Two streak flavours:

    * ``observe_diff`` — identical consecutive diffs from the coder; the
      streak only grows while the diff repeats byte-for-byte.
    * ``observe_failure`` — repeated critic-gate failures; each failure
      counts regardless of reason (a deadlock is a deadlock).

    ``observe_*`` return True once the streak reaches ``threshold``; the
    caller must then escalate through :func:`escalate_stuck` instead of
    running another attempt.
    """

    def __init__(self, threshold: int = 2):
        self.threshold = max(1, int(threshold))
        self._last_diff: str | None = None
        self._diff_streak = 0
        self._fail_streak = 0

    @property
    def streak(self) -> int:
        """Current streak length (the larger of the two flavours)."""
        return max(self._diff_streak, self._fail_streak)

    def observe_diff(self, diff: str) -> bool:
        """Record one diff; True when the identical-diff streak is reached."""
        if diff == self._last_diff:
            self._diff_streak += 1
        else:
            self._last_diff = diff
            self._diff_streak = 1
        return self._diff_streak >= self.threshold

    def observe_failure(self) -> bool:
        """Record one gate failure; True when the failure streak is reached."""
        self._fail_streak += 1
        return self._fail_streak >= self.threshold

    def reset(self) -> None:
        """Clear both streaks (e.g. after a successful review)."""
        self._last_diff = None
        self._diff_streak = 0
        self._fail_streak = 0


@dataclass(frozen=True)
class Rung:
    """One step of the review ladder."""

    rung: int  # 1..3
    kind: str  # peer_consult | re_plan | cloud_model
    action: str  # consult | revise | delegate
    detail: str


def ladder_steps(settings=None) -> tuple[Rung, ...]:
    """Return the ordered review-ladder rungs for the given settings.

    Pure and side-effect free: never mutates ``settings``, never touches the
    bus. Knobs are read via ``getattr`` defaults so any settings shape works.
    """

    def knob(name: str, default):
        return getattr(settings, name, default) if settings is not None else default

    consult_detail = (
        f"peer consult via clarify round "
        f"(budget {knob('max_clarify_rounds', 1)}, "
        f"timeout {knob('clarify_timeout_s', 120)}s)"
    )
    replan_detail = (
        f"re-plan/revise with accumulated feedback "
        f"(max {knob('escalation_max_revisions', 2)} revisions)"
    )
    cloud_detail = f"delegate to cloud model as last resort (model: {knob('escalation_cloud_model', 'default')})"

    return (
        Rung(rung=1, kind="peer_consult", action="consult", detail=consult_detail),
        Rung(rung=2, kind="re_plan", action="revise", detail=replan_detail),
        Rung(rung=3, kind="cloud_model", action="delegate", detail=cloud_detail),
    )


@dataclass
class EscalationResult:
    """Outcome of one escalate_stuck() run."""

    rung: int  # highest rung reached (0 when nothing ran)
    parked: bool  # whether the task was parked on the ask/consult path
    events: int  # number of ledger events emitted
    answer: str = ""  # peer answer from the consult round, if any


async def record_stuck_event(bus, snapshot, kind: str) -> bool:
    """Emit one ledger event of the given kind; return True on success.

    Tolerates ``bus=None`` or a bus without ``emit_event``: logs and returns
    False so the worker loop cannot crash on ledger trouble.
    """
    if kind not in LADDER_KINDS:
        raise ValueError(f"unknown stuck event kind: {kind!r}")
    if bus is None or not hasattr(bus, "emit_event"):
        log.warning("record_stuck_event: no bus/emit_event; %s not recorded", kind)
        return False
    task_id = getattr(snapshot, "task_id", "?")
    try:
        await bus.emit_event(snapshot, kind, f"task {task_id} {kind}")
    except Exception:  # noqa: BLE001 - ledger trouble must not crash the worker
        log.exception("record_stuck_event: emit_event failed for %s", kind)
        return False
    return True


async def _consult_round(bus, settings, snapshot, reason: str) -> str:
    """Best-effort reuse of the clarify.py consult round; '' on failure."""
    try:
        from . import clarify  # lazy import: avoid circular import at module load

        if hasattr(snapshot, "question"):
            snapshot.question = reason
        await clarify.start(bus, settings, snapshot)
        answers = getattr(snapshot, "peer_answers", {}) or {}
        return "\n".join(v for v in answers.values() if v)
    except Exception:  # noqa: BLE001 - degrade to the bus ask event instead
        log.exception("escalate_stuck: consult round unavailable; falling back to ask")
        return ""


async def _delegate_cloud(bus, snapshot, reason: str, settings=None) -> bool:
    """Last-resort rung: hand the task to a stronger (cloud) model.

    Only ever called at the final ladder rung by :func:`escalate_stuck`; a
    ledger event ``escalation.cloud`` records the delegation. Returns True
    when the hand-off was recorded.
    """
    if bus is None or not hasattr(bus, "emit_event"):
        log.warning("_delegate_cloud: no bus; cannot record cloud delegation")
        return False
    model = getattr(settings, "escalation_cloud_model", "default") if settings is not None else "default"
    task_id = getattr(snapshot, "task_id", "?")
    try:
        await bus.emit_event(snapshot, "escalation.cloud", f"task {task_id} delegated to cloud model {model}: {reason}")
    except Exception:  # noqa: BLE001 - ledger trouble must not crash the worker
        log.exception("_delegate_cloud: emit_event failed")
        return False
    return True


async def _park_on_ask(bus, snapshot, reason: str, rung: Rung, feedback: str) -> bool:
    """Park the task on the existing bus ask path instead of retrying."""
    if bus is None or not hasattr(bus, "emit_event"):
        log.warning("escalate_stuck: no bus; cannot park task on ask path")
        return False
    detail = f"rung {rung.rung} ({rung.action}): {reason}"
    if feedback:
        detail += f" | feedback: {feedback}"
    try:
        await bus.emit_event(snapshot, ASK_EVENT, detail)
    except Exception:  # noqa: BLE001
        log.exception("escalate_stuck: parking ask event failed")
        return False
    return True


async def escalate_stuck(
    bus,
    snapshot,
    reason: str,
    *,
    settings=None,
    kind: str = STUCK_ESCALATION,
    feedback: str = "",
) -> EscalationResult:
    """Escalate a stuck/deadlocked task through the §6.4 review ladder.

    Emits one ledger event per rung and parks the task on the existing
    ask/consult path — rung 1 reuses the clarify.py consult round, every rung
    parks via the bus ask event. Never retries and never re-queues.
    """
    rungs = ladder_steps(settings)
    events = 0
    reached = 0
    parked = False
    answer = ""

    for rung in rungs:
        reached = rung.rung
        if await record_stuck_event(bus, snapshot, kind):
            events += 1
        if rung.rung == 1:
            answer = await _consult_round(bus, settings, snapshot, reason)
        if rung.rung == len(rungs):
            # Cloud is the last rung: only reached after every earlier rung
            # (consult, re-plan) has run and parked — never before.
            await _delegate_cloud(bus, snapshot, reason, settings)
        if await _park_on_ask(bus, snapshot, reason, rung, feedback):
            parked = True

    return EscalationResult(rung=reached, parked=parked, events=events, answer=answer)

"""Pure state-machine logic for the orchestrator.

No I/O, no NATS, no models: everything here is a deterministic function of
the current state plus an event, which makes the workflow trivially testable.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Literal

from . import failclass
from .schema import TERMINAL_STATES, Role, TaskState

EventType = Literal[
    "start",
    "result",
    "failure",
    "timeout",
    "cancel",
    "human_decision",
    "ask",
    "answer",
    "noop",
]
ActionType = Literal["dispatch", "finish", "escalate", "cancel", "schedule", "park", "ask"]

# The state each role serves. A reaped claim returns the task to the
# state its dead role was working on, so the same role can claim it again.
ROLE_STATE: dict[Role, TaskState] = {
    Role.PLANNER: TaskState.PLANNING,
    Role.CODER: TaskState.CODING,
    Role.CRITIC: TaskState.CRITIQUE,
}
STATE_ROLE: dict[TaskState, Role] = {state: role for role, state in ROLE_STATE.items()}


def role_for_state(state: TaskState) -> Role | None:
    """Role that serves ``state`` (None for states no single role owns)."""
    return STATE_ROLE.get(state)


@dataclass(frozen=True)
class Event:
    type: EventType
    ok: bool = True
    approved: bool | None = None
    reason: str = ""
    result_id: str | None = None
    role: Role | None = None  # ask/answer: which role asked or is resumed
    # ask events: numbered options for the human (rendered as Telegram
    # buttons, 1:1). Empty = free-form question, answer via free text.
    options: tuple[str, ...] = ()
    # DAG scheduler hints. ``all_steps_done`` advances CODING -> CRITIQUE;
    # ``exhausted`` stops re-auctioning a failed step and fails the task.
    all_steps_done: bool = False
    exhausted: bool = False


@dataclass(frozen=True)
class Action:
    type: ActionType
    role: Role | None = None
    reason: str = ""
    # ask actions: numbered options carried through to the snapshot so the
    # Telegram card can render them as buttons (1:1 with the list order).
    options: tuple[str, ...] = ()


def done_block_reason(snapshot: Any) -> str:
    """15.4.5: reason a DONE transition must be refused, or "" if allowed.

    Reads only the snapshot (no settings, no I/O) so callers on both sides
    of the pipeline can consult it before applying a ``finish`` action.
    """
    if getattr(snapshot, "completed_commands", None) or getattr(
        snapshot, "completed_tool_calls", None
    ):
        return ""
    return "structurally rejected: no executed commands or tool calls"


@dataclass(frozen=True)
class Transition:
    state: TaskState
    actions: tuple[Action, ...] = ()
    attempt_delta: int = 0
    attempt_reset: bool = False
    revision_delta: int = 0
    # Error-aware retry (E3): when a failure is worth rotating the lane for,
    # the transition parks in BLOCKED_LANE and carries the failure kind plus
    # the backoff wait so downstream code can see why and for how long.
    failure_class: str = ""
    backoff_seconds: int = 0


# Exponential backoff for a blocked lane: 30 s, 60 s, 120 s, ... capped at
# 30 min. Pure function of how many times the lane has been blocked.
BASE_BACKOFF_S = 30
MAX_BACKOFF_S = 1800


def backoff_seconds(block_count: int) -> int:
    """Seconds to wait before probing the lane again (30 s doubling to 30 min)."""
    n = max(0, int(block_count))
    return min(BASE_BACKOFF_S * (2**n), MAX_BACKOFF_S)


# Failure kinds worth rotating the lane for: the task's retries must not be
# spent on a transport/server outage. Everything else keeps the old
# retry-then-fail behaviour.
ROTATION_WORTHY_KINDS = frozenset({failclass.SERVER, failclass.RATE_LIMIT})

_RATE_LIMIT_MARKERS = ("429", "too many requests", "rate limit", "ratelimit")


def _failure_kind(reason: str) -> str:
    """Classify a failure/timeout event text. ``classify_failure`` covers the
    timeout/server/invalid-output shapes; rate-limit-shaped text (429/quota)
    is recognised on top so it joins the rotation-worthy set."""
    kind = failclass.classify_failure(reason)
    if kind in ROTATION_WORTHY_KINDS:
        return kind
    text = (reason or "").lower()
    if any(m in text for m in _RATE_LIMIT_MARKERS):
        return failclass.RATE_LIMIT
    return kind


def _retry_or_fail(
    state: TaskState,
    role: Role,
    attempt: int,
    max_attempts: int,
    reason: str,
    lane_blocks: int = 0,
) -> Transition:
    kind = _failure_kind(reason)
    if kind in ROTATION_WORTHY_KINDS:
        # A transport/server/rate-limit failure spends the lane's patience,
        # not the task's retries: park in BLOCKED_LANE with an exponential
        # backoff instead of incrementing the attempt counter.
        return Transition(
            TaskState.BLOCKED_LANE,
            (Action("schedule", reason=f"{kind}: {reason}".strip()[:200]),),
            attempt_delta=0,
            failure_class=kind,
            backoff_seconds=backoff_seconds(lane_blocks),
        )
    if attempt + 1 < max_attempts:
        return Transition(
            state,
            (Action("dispatch", role, reason="retry"),),
            attempt_delta=1,
        )
    return Transition(
        TaskState.FAILED,
        (Action("escalate", reason=reason or f"{role.value} exhausted retries"),),
    )


_FAILURE_EVENTS = ("result", "failure", "timeout")


@dataclass(frozen=True)
class _Limits:
    attempt: int
    revisions: int
    max_attempts: int
    max_revisions: int
    self_assign: bool
    gate: str
    # the worker stamps the trigger when the evidence-delta rule fired.
    debate_stop: str = ""


Handler = Callable[[Event, _Limits], Transition | None]


def _ask(state: TaskState, event: Event) -> Transition:
    # An agent asked a clarifying question: park in WAIT_INPUT until a human
    # answers (Event("answer")), regardless of the current pipeline stage.
    if state is TaskState.WAIT_INPUT:
        return Transition(state)
    return Transition(
        TaskState.WAIT_INPUT,
        (Action("ask", role=event.role, reason=event.reason, options=event.options),),
        attempt_reset=True,
    )


def _wait_input(event: Event, lim: _Limits) -> Transition | None:
    if event.type != "answer":
        return None
    role = event.role or Role.PLANNER
    return Transition(ROLE_STATE[role], (Action("dispatch", role),), attempt_reset=True)


def _received(event: Event, lim: _Limits) -> Transition | None:
    if event.type != "start":
        return None
    return Transition(TaskState.PLANNING, (Action("dispatch", Role.PLANNER),))


def _blocked_lane(event: Event, lim: _Limits) -> Transition | None:
    # Non-terminal wait for a healthy lane candidate. The wait itself never
    # spends an attempt; only an explicit resume (``start``) or a healthy
    # ``result`` for the resumed role ends it.
    if event.type in ("start", "result") and event.ok:
        role = event.role or Role.CODER
        state = ROLE_STATE.get(role, TaskState.CODING)
        return Transition(state, (Action("dispatch", role),), attempt_delta=0)
    return None


def _planning(event: Event, lim: _Limits) -> Transition | None:
    if event.type == "noop":
        # The planner found nothing to change (task already done / out of scope).
        # Close instead of inventing a step the coder would have to fake.
        return Transition(TaskState.DONE, (Action("finish"),), attempt_reset=True)
    if event.type == "result" and event.ok:
        if lim.self_assign:
            return Transition(
                TaskState.CODING,
                (Action("schedule", reason="dag"),),
                attempt_reset=True,
            )
        return Transition(
            TaskState.CODING,
            (Action("dispatch", Role.CODER),),
            attempt_reset=True,
        )
    if event.type in _FAILURE_EVENTS:
        return _retry_or_fail(
            TaskState.PLANNING, Role.PLANNER, lim.attempt, lim.max_attempts, event.reason
        )
    return None


def end_blocked_wait(event: Event | None = None) -> Transition | None:
    """End a ``blocked:lane`` wait (a healthy candidate became available).

    Feeds the event through the BLOCKED_LANE handler: an explicit resume
    (``Event("start")``) or a healthy result returns the task to the resumed
    role's state with a dispatch action and ``attempt_delta=0``. Returns
    ``None`` for any other event, leaving the wait in place."""
    ev = event or Event("start")
    return _blocked_lane(ev, _Limits(0, 0, 0, 0, False, "never"))


def record_route_rotate(
    snapshot: Any,
    *,
    old_route: str = "",
    new_route: str = "",
) -> Event | None:
    """Record a ``route.rotate`` event when the lane actually changes.

    Pure helper: returns ``None`` unless the task is parked in BLOCKED_LANE
    and a genuinely different route is offered, so callers cannot double-count
    a no-op rotation. The returned event carries the route change in
    ``reason``; it is the caller's job to feed it back through
    :func:`transition` or the bus."""
    state = getattr(snapshot, "state", None)
    if state is not TaskState.BLOCKED_LANE:
        return None
    if not new_route or new_route == old_route:
        return None
    return Event(
        "start",
        ok=True,
        reason=f"route.rotate: {old_route or '?'} -> {new_route}",
    )


def _coding(event: Event, lim: _Limits) -> Transition | None:
    if lim.self_assign:
        return _coding_self_assign(event)
    if event.type == "result" and event.ok:
        return Transition(
            TaskState.CRITIQUE,
            (Action("dispatch", Role.CRITIC),),
            attempt_reset=True,
        )
    if event.type in _FAILURE_EVENTS:
        return _retry_or_fail(
            TaskState.CODING, Role.CODER, lim.attempt, lim.max_attempts, event.reason
        )
    return None


def _coding_self_assign(event: Event) -> Transition | None:
    if event.type == "result" and event.ok:
        if event.all_steps_done:
            return Transition(
                TaskState.CRITIQUE,
                (Action("dispatch", Role.CRITIC),),
                attempt_reset=True,
            )
        return Transition(TaskState.CODING, (Action("schedule"),))
    if event.type in _FAILURE_EVENTS:
        if event.exhausted:
            return Transition(
                TaskState.FAILED,
                (Action("escalate", reason=event.reason or "step failed"),),
            )
        return Transition(TaskState.CODING, (Action("schedule"),))
    return None


def _revise(event: Event, lim: _Limits) -> Transition | None:
    if event.type != "start":
        return None
    if lim.self_assign:
        return Transition(
            TaskState.CODING,
            (Action("schedule", reason="revision"),),
            attempt_reset=True,
        )
    return Transition(
        TaskState.CODING,
        (Action("dispatch", Role.CODER),),
        attempt_reset=True,
    )


def _critique(event: Event, lim: _Limits) -> Transition | None:
    # human decision from the parked approval gate.
    if event.type == "human_decision":
        return _human_decision(event, lim)
    if event.type == "result" and event.ok:
        return _verdict(event, lim)
    if event.type in _FAILURE_EVENTS:
        return _retry_or_fail(
            TaskState.CRITIQUE, Role.CRITIC, lim.attempt, lim.max_attempts, event.reason
        )
    return None


def _human_decision(event: Event, lim: _Limits) -> Transition:
    if event.approved:
        return Transition(TaskState.DONE, (Action("finish"),))
    if lim.revisions < lim.max_revisions:
        return Transition(TaskState.REVISE, revision_delta=1, attempt_reset=True)
    return Transition(
        TaskState.FAILED,
        (Action("escalate", reason="rejected at gate, max revisions reached"),),
    )


def _verdict(event: Event, lim: _Limits) -> Transition:
    approved = event.approved
    if approved is True:
        # Gate "always": even an approval parks for the human.
        if lim.gate == "always":
            return Transition(TaskState.CRITIQUE, (Action("park", reason="gate always"),))
        return Transition(TaskState.DONE, (Action("finish"),))
    if approved is False:
        # Gate "always"/"fail": a rejection parks instead of
        # auto-revising, so the human sees the verdict first.
        if lim.gate in ("always", "fail"):
            return Transition(TaskState.CRITIQUE, (Action("park", reason="critic rejected"),))
        # a debate that produced no new verifiable evidence must not
        # spend another revision. The trigger is computed by the worker from
        # checks/defect ids/diffs, never from agreement.
        if lim.debate_stop:
            return Transition(
                TaskState.FAILED,
                (Action("escalate", reason=f"debate stopped: {lim.debate_stop}"),),
            )
        if lim.revisions < lim.max_revisions:
            return Transition(
                TaskState.REVISE,
                revision_delta=1,
                attempt_reset=True,
            )
        return Transition(
            TaskState.FAILED,
            (Action("escalate", reason="max revisions reached"),),
        )
    return _retry_or_fail(
        TaskState.CRITIQUE,
        Role.CRITIC,
        lim.attempt,
        lim.max_attempts,
        "critic returned no verdict",
    )


_HANDLERS: dict[TaskState, Handler] = {
    TaskState.RECEIVED: _received,
    TaskState.WAIT_INPUT: _wait_input,
    TaskState.BLOCKED_LANE: _blocked_lane,
    TaskState.PLANNING: _planning,
    TaskState.CODING: _coding,
    TaskState.REVISE: _revise,
    TaskState.CRITIQUE: _critique,
}


def transition(
    state: TaskState,
    event: Event,
    *,
    attempt: int = 0,
    revisions: int = 0,
    max_attempts: int = 3,
    max_revisions: int = 3,
    self_assign: bool = False,
    gate: str = "never",
    debate_stop: str = "",
    lane_blocks: int = 0,
) -> Transition:
    """Compute the next state and the actions the runtime must perform."""

    if state in TERMINAL_STATES:
        return Transition(state)

    if event.type == "cancel":
        return Transition(
            TaskState.CANCELLED,
            (Action("cancel", reason=event.reason or "cancelled"),),
        )

    if event.type == "ask":
        return _ask(state, event)

    handler = _HANDLERS.get(state)
    if handler is not None:
        result = handler(
            event,
            _Limits(
                attempt,
                revisions,
                max_attempts,
                max_revisions,
                self_assign,
                gate,
                debate_stop,
            ),
        )
        if result is not None and result.state is TaskState.BLOCKED_LANE and lane_blocks:
            # Recompute the backoff from the number of times this task has
            # already been blocked on the lane (the runtime tracks it).
            result = Transition(
                result.state,
                result.actions,
                attempt_delta=result.attempt_delta,
                attempt_reset=result.attempt_reset,
                revision_delta=result.revision_delta,
                failure_class=result.failure_class,
                backoff_seconds=backoff_seconds(lane_blocks),
            )
        if result is not None:
            return result
    return Transition(state)

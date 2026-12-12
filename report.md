# Escalation helper — plan §6.4 review ladder

## What was added

- `src/memnc/escalation.py` — shared, worker-agnostic escalation helpers.
- `tests/test_escalation.py` — plain pytest suite with in-file fakes (no network).

## The three rungs (`ladder_steps(settings)`)

`ladder_steps` is pure and side-effect free: it reads knob values off
`settings` via `getattr` defaults (any settings shape or `None` works), never
mutates settings, never touches the bus, and always returns an ordered tuple
of three frozen `Rung` dataclasses (`rung`, `kind`, `action`, `detail`):

1. **Rung 1 — peer consult** (`kind="peer_consult"`, `action="consult"`):
   reuse the M16 mesh-clarify consult round (`clarify.py`) so peer pipeline
   roles can resolve the question from task context. Knobs:
   `max_clarify_rounds`, `clarify_timeout_s`.
2. **Rung 2 — re-plan/revise** (`kind="re_plan"`, `action="revise"`): feed
   accumulated feedback back into the plan and revise the task instead of
   repeating the same attempt. Knob: `escalation_max_revisions`.
3. **Rung 3 — cloud model** (`kind="cloud_model"`, `action="delegate"`): last
   resort, hand the task to a stronger cloud model. Knob:
   `escalation_cloud_model`.

## Ledger events

`record_stuck_event(bus, snapshot, kind)` emits exactly one ledger event per
call via the existing bus API (`Bus.emit_event(snapshot, event, detail)` in
`src/memnc/bus.py`). Allowed kinds are the module constants:

- `STUCK_ESCALATION = "stuck_escalation"`
- `DEADLOCK_ESCALATION = "deadlock_escalation"`

Unknown kinds raise `ValueError`. `bus=None` or a bus lacking `emit_event`
(and any `emit_event` failure) is tolerated: it logs and returns `False` so
the worker loop cannot crash on ledger trouble.

## How `escalate_stuck` parks instead of retrying

`escalate_stuck(bus, snapshot, reason, *, settings=None,
kind=STUCK_ESCALATION, feedback="") -> EscalationResult` walks
`ladder_steps(settings)` once, in order:

- emits one `record_stuck_event` ledger event per rung;
- rung 1 additionally runs the consult round: `clarify` is imported lazily
  inside `_consult_round` to avoid a circular import, the task's question is
  set to `reason`, and `clarify.start()` dispatches the consult envelope;
  peer answers are collected from `snapshot.peer_answers` into
  `EscalationResult.answer`. A missing/broken consult backend degrades
  gracefully — the failure is logged and the bus ask event still parks the
  task;
- every rung parks on the existing ask path via
  `bus.emit_event(snapshot, "escalation.ask", ...)` (human-in-the-loop),
  carrying the rung, reason and feedback.

There is no retry loop and no re-queue: the function makes one pass and
returns an `EscalationResult` (`rung` reached, `parked`, `events` emitted,
`answer` from the consult round).

## Assumptions

- Ledger writes go through `Bus.emit_event(snapshot, event, detail)`
  (`src/memnc/bus.py`); the fake bus in tests mirrors that signature.
- `clarify.start(bus, settings, snapshot)` is the consult-round entry point;
  `escalate_stuck` sets `snapshot.question` before calling it and reads
  results back from `snapshot.peer_answers`. All clarify access is guarded
  with `hasattr`/try-except so unusual snapshot shapes degrade to the ask
  event rather than raising.
- Settings knobs are optional; every ladder detail string has a sensible
  default when the attribute is absent.

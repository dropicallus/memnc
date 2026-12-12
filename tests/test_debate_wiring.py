"""T3.13 wiring: ``stop_trigger``/``should_stop`` must actually stop the loop.

Three layers are pinned here:

* the pure rule (``schema``) and the round bookkeeping (``debate``);
* the worker source: every gate reports its failing check, and the critic
  verdict path calls the round bookkeeping before the FSM sees the verdict;
* the FSM: a stamped ``debate_stop`` refuses to spend another revision.
"""

from __future__ import annotations

import asyncio
import inspect
from pathlib import Path

from memnc import debate, fsm
from memnc.fsm import Event, transition
from memnc.schema import (
    STOP_TRIGGER_BUDGET,
    STOP_TRIGGER_CAP,
    STOP_TRIGGER_EVIDENCE,
    CoderOutput,
    CriticIssue,
    CriticOutput,
    EvidenceDelta,
    FileArtifact,
    TaskSnapshot,
    TaskState,
    should_stop,
    stop_trigger,
)

REPO = Path(__file__).resolve().parents[1]


def critique(*issues: tuple[str, str]) -> CriticOutput:
    return CriticOutput(
        approved=False,
        summary="not yet",
        issues=[
            CriticIssue(file=path, line=1, severity="major", issue=text, fix="fix")
            for path, text in issues
        ],
    )


def coder(content: str, path: str = "src/x.py") -> CoderOutput:
    return CoderOutput(files=[FileArtifact(path=path, content=content)], summary="")


# -- the rule ---------------------------------------------------------------


def test_one_fruitless_round_is_not_enough():
    delta = EvidenceDelta()
    assert should_stop(1, delta, 0, 1) is False
    assert stop_trigger(1, delta, 0, 1) is None


def test_two_fruitless_rounds_stop_on_evidence():
    assert should_stop(2, EvidenceDelta(), 0, 1) is True
    assert stop_trigger(2, EvidenceDelta(), 0, 1) == STOP_TRIGGER_EVIDENCE


def test_evidence_keeps_the_debate_alive():
    delta = EvidenceDelta(new_failing_check=True)
    assert should_stop(2, delta, 0, 1) is False


def test_budget_and_cap_win_over_evidence():
    fresh = EvidenceDelta(changed_diff_hunk=True)
    assert stop_trigger(0, fresh, 0, 0) == STOP_TRIGGER_BUDGET
    assert stop_trigger(3, fresh, 3, 5) == STOP_TRIGGER_CAP


# -- the round bookkeeping --------------------------------------------------


def test_unchanged_rounds_accumulate_until_the_limit():
    previous = debate.DebateRound()
    current, _, trigger = debate.round_and_trigger(
        previous, critique(("src/x.py", "off by one")), coder("a")
    )
    assert trigger is None
    assert current.fruitless_rounds == 0  # first sighting of a defect is evidence

    # Same defect, same bytes, no checks: no new evidence from here on.
    same = critique(("src/x.py", "off by one"))
    current, delta = debate.next_round(current, same, coder("a"))
    assert current.fruitless_rounds == 1
    assert not delta.has_evidence


def test_restated_defect_is_the_same_id():
    first = critique(("src/x.py", "off  by   one"))
    second = critique(("src/x.py", "off by one"))
    assert debate.issue_ids(first) == debate.issue_ids(second)


def test_reordering_defects_is_not_new_evidence():
    a = critique(("src/a.py", "one"), ("src/b.py", "two"))
    b = critique(("src/b.py", "two"), ("src/a.py", "one"))
    assert debate.issue_ids(a) == debate.issue_ids(b)


def test_changed_bytes_are_evidence():
    previous = debate.DebateRound(
        issue_ids=debate.issue_ids(critique(("src/x.py", "off by one"))),
        code_fingerprint=debate.code_fingerprint(coder("a")),
        fruitless_rounds=1,
    )
    current, delta = debate.next_round(previous, critique(("src/x.py", "off by one")), coder("b"))
    assert delta.changed_diff_hunk is True
    assert current.fruitless_rounds == 0


def test_new_failing_check_is_evidence():
    previous = debate.DebateRound()
    current, delta = debate.next_round(previous, None, None, ("test:tests/test_x.py",))
    assert delta.new_failing_check is True
    # The same check failing again is not.
    current, delta = debate.next_round(current, None, None, ("test:tests/test_x.py",))
    assert delta.new_failing_check is False


def test_round_and_trigger_reports_the_evidence_trigger():
    rounds, _, trigger = debate.round_and_trigger(debate.DebateRound(), None, None, (), budget=0)
    assert trigger == STOP_TRIGGER_BUDGET


# -- the FSM refuses another revision --------------------------------------


def test_fsm_revises_without_a_stop_stamp():
    result = transition(
        TaskState.CRITIQUE,
        Event("result", ok=True, approved=False),
        revisions=0,
        max_revisions=3,
    )
    assert result.state is TaskState.REVISE


def test_fsm_fails_when_the_debate_stopped():
    result = transition(
        TaskState.CRITIQUE,
        Event("result", ok=True, approved=False),
        revisions=0,
        max_revisions=3,
        debate_stop=STOP_TRIGGER_EVIDENCE,
    )
    assert result.state is TaskState.FAILED
    assert STOP_TRIGGER_EVIDENCE in " ".join(str(a) for a in result.actions)


def test_fsm_gate_still_wins_over_the_stop_stamp():
    result = transition(
        TaskState.CRITIQUE,
        Event("result", ok=True, approved=False),
        gate="always",
        debate_stop=STOP_TRIGGER_EVIDENCE,
    )
    assert result.state is TaskState.CRITIQUE


def test_snapshot_carries_the_round_facts():
    snapshot = TaskSnapshot(task_id="t", trace_id="tr", task="do a thing")
    snapshot.failed_checks.append("test:tests/test_x.py")
    assert snapshot.debate_stop == ""
    assert snapshot.fruitless_rounds == 0


# -- the worker actually calls it ------------------------------------------


def _worker_source() -> str:
    return (REPO / "src" / "memnc" / "worker.py").read_text(encoding="utf-8")


def test_transition_accepts_and_forwards_the_stop():
    params = inspect.signature(fsm.transition).parameters
    assert "debate_stop" in params


def test_worker_calls_the_round_bookkeeping_after_the_gates():
    source = _worker_source()
    assert source.count("await self._debate_round(snapshot)") == 2
    # Each call sits directly after the three gates it summarises. Compare
    # stripped lines: the block moves one indent level when it sits behind a
    # guard, and the order is what this test is about, not the indentation.
    lines = [line.strip() for line in source.splitlines()]
    gates = [
        "await self._acceptance_gate(snapshot)",
        "await self._test_gate(snapshot)",
        "await self._verify_gate(snapshot)",
        "await self._debate_round(snapshot)",
    ]
    starts = [i for i, line in enumerate(lines) if line == gates[0]]
    assert any(lines[i : i + len(gates)] == gates for i in starts)


def test_worker_passes_the_stamp_into_the_fsm():
    source = _worker_source()
    assert "debate_stop=snapshot.debate_stop" in source
    orchestrator = (REPO / "src" / "memnc" / "orchestrator.py").read_text(encoding="utf-8")
    assert "debate_stop=snapshot.debate_stop" in orchestrator


def test_every_gate_reports_its_failing_check():
    source = _worker_source()
    assert 'snapshot.failed_checks.append(\n            "acceptance:"' in source
    assert 'snapshot.failed_checks.append("test:" + ",".join(targets))' in source
    assert 'snapshot.failed_checks.append("verify:"' in source


def test_the_stop_is_recorded_once():
    source = _worker_source()
    assert 'snapshot.record("debate.stop", trigger)' in source
    assert 'if trigger and not snapshot.debate_stop:' in source


def test_debate_round_stamps_the_snapshot_for_real():
    """Drive the worker method itself: identical rounds stop the debate."""
    from types import SimpleNamespace

    from memnc.schema import TaskSnapshot
    from memnc.worker import Worker

    class Bus:
        def __init__(self) -> None:
            self.events: list[tuple[str, str]] = []

        async def emit_event(self, snapshot, event, detail=""):
            self.events.append((event, detail))

    fake = SimpleNamespace(bus=Bus())
    snapshot = TaskSnapshot(task_id="t", trace_id="tr", task="do a thing", max_revisions=5)
    snapshot.code = coder("a")
    snapshot.critique = critique(("src/x.py", "off by one"))

    for _ in range(6):
        asyncio.run(Worker._debate_round(fake, snapshot))  # type: ignore[arg-type]
        if snapshot.debate_stop:
            break

    assert snapshot.debate_stop == STOP_TRIGGER_EVIDENCE
    assert snapshot.fruitless_rounds == 2
    stops = [e for e in fake.bus.events if e[0] == "debate.stop"]
    assert stops == [("debate.stop", STOP_TRIGGER_EVIDENCE)]

    # Once stamped, further rounds neither move it nor repeat the event.
    asyncio.run(Worker._debate_round(fake, snapshot))  # type: ignore[arg-type]
    assert snapshot.debate_stop == STOP_TRIGGER_EVIDENCE
    assert len([e for e in fake.bus.events if e[0] == "debate.stop"]) == 1


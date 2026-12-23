"""P0.4: what may wake the operator agent, and how often.

The bridge used to forward every state change (task.done included) into a
Hermes webhook, which starts a full agent run. 48 tasks produced 193 runs and
1 588 session messages. These tests pin the policy: FAILED / REAPED / a
question parked for 30 min, one delivery per task-state-class per 6 h.
"""

from __future__ import annotations

import asyncio
import importlib.util
import json
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "mesh_subscribe.py"
_spec = importlib.util.spec_from_file_location("mesh_subscribe", SCRIPT)
assert _spec and _spec.loader
mesh_subscribe = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(mesh_subscribe)


class FakeKV:
    def __init__(self, states: dict[str, str] | None = None) -> None:
        self.states = states or {}

    async def get(self, key: str):
        task_id = key.split(".", 1)[1]
        if task_id not in self.states:
            raise KeyError(key)

        class _Entry:
            value = json.dumps({"state": self.states[task_id], "task": "a task"}).encode()

        return _Entry()


class Msg:
    def __init__(self, event: str, task_id: str, state: str = "", detail: str = "") -> None:
        self.subject = f"mesh.task.{task_id}.events"
        self.data = json.dumps(
            {
                "id": f"{task_id}-{event}-{state}-{detail}",
                "task_id": task_id,
                "kind": "event",
                "state": state,
                "payload": {"event": event, "state": state, "detail": detail},
            }
        ).encode()


def _bridge(tmp_path: Path, states: dict[str, str] | None = None, park_s: float | None = None):
    policy = {k: dict(v) for k, v in mesh_subscribe.DEFAULT_POLICY.items()}
    if park_s is not None:
        for name in ("clarify.dispatch", "human.asked", "clarify.human_question"):
            policy[name]["park_s"] = park_s
    cfg = {
        "nats_url": "nats://127.0.0.1:4222",
        "nkeys_seed": "unused",
        "subjects": ["mesh.task.*.events"],
        "events": list(mesh_subscribe.DEFAULT_EVENTS) + ["task.done", "task.cancelled"],
        "kv_bucket": "workflow_state",
        "chat_id": "1",
        "reconnect_wait": 1,
        "webhook_url": "",
        "webhook_secret": "",
        "policy": policy,
        "dedupe_path": str(tmp_path / "dedupe.json"),
    }
    bridge = mesh_subscribe.Bridge(cfg, dry_run=True)
    bridge.kv = FakeKV(states)
    delivered: list[str] = []

    async def fake_deliver(text, event, fields=None):
        delivered.append(event)

    bridge._deliver = fake_deliver  # type: ignore[assignment]
    return bridge, delivered


def _run(coro):
    return asyncio.run(coro)


def _run_seq(bridge, batches, wait: float = 0.0):
    async def _main():
        for msgs in batches:
            await _feed(bridge, msgs)
        if wait:
            await asyncio.sleep(wait)

    return asyncio.run(_main())


def test_done_and_cancelled_are_log_only(tmp_path):
    bridge, delivered = _bridge(tmp_path)
    _run(
        _feed(
            bridge,
            [Msg("task.done", "t1", "DONE"), Msg("task.cancelled", "t2", "CANCELLED")],
        )
    )
    assert delivered == []


def test_failed_delivered_once_per_window(tmp_path):
    bridge, delivered = _bridge(tmp_path)
    msg = Msg("task.failed", "t1", "FAILED", "ECONNREFUSED 172.17.0.1:8084")
    _run(_feed(bridge, [msg, msg, msg]))
    assert delivered == ["task.failed"]
    # a restart must not replay it
    again, delivered_again = _bridge(tmp_path)
    _run(_feed(again, [msg]))
    assert delivered_again == []


def test_distinct_error_classes_are_not_collapsed(tmp_path):
    bridge, delivered = _bridge(tmp_path)
    _run(
        _feed(
            bridge,
            [
                Msg("task.failed", "t1", "FAILED", "timeout after 900s"),
                Msg("task.failed", "t1", "FAILED", "invalid coder output"),
            ],
        )
    )
    assert delivered == ["task.failed", "task.failed"]


def test_question_answered_before_park_is_dropped(tmp_path):
    bridge, delivered = _bridge(tmp_path, {"t1": "CODING"}, park_s=0.2)
    _run_seq(
        bridge,
        [
            [Msg("clarify.dispatch", "t1", "WAIT_INPUT", "which arm?")],
            [Msg("human.answered", "t1", "CODING", "arm V")],
        ],
        wait=0.4,
    )
    assert delivered == []


def test_question_still_stuck_is_delivered_once(tmp_path):
    bridge, delivered = _bridge(tmp_path, {"t1": "WAIT_INPUT"}, park_s=0.05)
    msg = Msg("clarify.dispatch", "t1", "WAIT_INPUT", "which arm?")
    _run_seq(bridge, [[msg, msg]], wait=0.2)
    assert delivered == ["clarify.dispatch"]


def test_wait_input_state_is_recognised_without_a_question_event(tmp_path):
    """memnc parks a task without emitting human.asked; the state must win."""
    bridge, delivered = _bridge(tmp_path, {"t1": "WAIT_INPUT"}, park_s=0.05)
    _run_seq(bridge, [[Msg("task.claimed", "t1", "WAIT_INPUT")]], wait=0.2)
    assert delivered == ["task.claimed"]


def test_wait_input_that_moved_on_is_not_delivered(tmp_path):
    bridge, delivered = _bridge(tmp_path, {"t1": "CODING"}, park_s=0.05)
    _run_seq(bridge, [[Msg("task.claimed", "t1", "WAIT_INPUT")]], wait=0.2)
    assert delivered == []


def test_replay_of_a_day_stays_under_budget(tmp_path):
    """48 tasks, the 16.12. mix: 2 DONE, 5 FAILED, 9 reaped, 40 questions."""
    bridge, delivered = _bridge(tmp_path, park_s=0.02)
    msgs: list[Msg] = []
    for i in range(48):
        task = f"task{i:02d}"
        msgs.append(Msg("task.claimed", task, "CODING"))  # not in policy
        if i < 2:
            msgs.append(Msg("task.done", task, "DONE"))
        elif i < 7:
            msgs.append(Msg("task.failed", task, "FAILED", "timeout after 900s"))
            msgs.append(Msg("task.failed", task, "FAILED", "timeout after 900s"))
        elif i < 16:
            msgs.append(Msg("claim.reaped", task, "SUBMITTED", "stale claim"))
        else:
            msgs.extend([Msg("clarify.dispatch", task, "WAIT_INPUT", f"question {i}")] * 3)
        if i % 3 == 0:
            msgs.append(Msg("task.cancelled", task, "CANCELLED"))
    # three deliveries of the same stream (bridge restarts)
    _run_seq(bridge, [msgs + msgs + msgs], wait=0.2)
    assert len(delivered) <= 60, delivered
    assert delivered.count("task.failed") == 5
    assert delivered.count("claim.reaped") == 9
    assert delivered.count("clarify.dispatch") == 32


async def _feed(bridge, msgs):
    for m in msgs:
        await bridge._on_message(m)


@pytest.mark.parametrize(
    ("detail", "expected"),
    [
        ("ECONNREFUSED 172.17.0.1:8084", "econnrefused"),
        ("Planner timeout 900s", "timeout"),
        ("invalid coder output: model output must be a JSON object", "invalid_output"),
        ("something odd", ""),
    ],
)
def test_error_class(detail, expected):
    assert mesh_subscribe.error_class({}, detail) == expected

"""T11.5: commands for finished or cancelled tasks are acknowledged, not run.

A command that outlived its task (redelivery after DONE/CANCELLED) must be
acknowledged with a ``terminal-not-run`` reason instead of being executed: the
worker run hook (``_start`` -> ``_execute_command``) must not be invoked. A
command for a live task still runs exactly once.

Fakes only — no live NATS. Mirrors the conventions of tests/test_worker.py.
"""

import asyncio
from types import SimpleNamespace

from memnc.schema import Envelope, TaskSnapshot, TaskState


class FakeBus:
    """In-memory bus double: snapshots plus a record of published acks."""

    def __init__(self, snapshot):
        self.snapshot = snapshot
        self.acks: list[tuple[str, str]] = []  # (command_id, reason)

    async def get_snapshot(self, task_id):
        return self.snapshot if self.snapshot is not None else None

    async def publish_command_ack(self, command, reason="terminal-not-run"):
        self.acks.append((command.id, reason))

    async def dead_letter(self, *args, **kwargs):
        raise AssertionError("unexpected dead letter")

    async def revocation_of(self, node_id):
        return None


def make_envelope(command_id="cmd1", task_id="t1"):
    return Envelope(id=command_id, task_id=task_id, trace_id="tr", kind="command")


class Message:
    def __init__(self, envelope):
        self.data = envelope.model_dump_json()
        self.acked = False

    async def ack(self):
        self.acked = True

    async def nak(self, delay=None):
        raise AssertionError("unexpected nak")


def make_worker(bus):
    """Worker shell wired with fakes; records every execution attempt."""

    worker = SimpleNamespace(
        bus=bus,
        settings=SimpleNamespace(
            prefer_node="", node_name="node-a-coder", enforce_node_version=False
        ),
        runs=[],
    )

    # Worker._start is synchronous (it spawns the run); the run hook itself
    # is _execute_command, which the fake records instead of running.
    def fake_start(task_id, coro):
        pass

    def fake_execute(message, envelope, snapshot):
        worker.runs.append(envelope.task_id)

    async def fake_import(task_id):
        return None

    worker._start = fake_start
    worker._execute_command = fake_execute
    worker._import_artifacts = fake_import

    # Worker._handle reads self.settings/bus via attribute access, so bind
    # the real method to the SimpleNamespace shell.
    from memnc.worker import Worker

    worker._handle = Worker._handle.__get__(worker)
    return worker


def snapshot(state):
    return TaskSnapshot(task_id="t1", trace_id="tr", task="x", state=state)


def test_command_for_done_task_is_acked_and_not_run():
    bus = FakeBus(snapshot(TaskState.DONE))
    worker = make_worker(bus)
    msg = Message(make_envelope())
    asyncio.run(worker._handle(msg))
    assert bus.acks == [("cmd1", "terminal-not-run")]
    assert msg.acked is True
    assert worker.runs == []  # the run hook was never called


def test_command_for_cancelled_task_is_acked_and_not_run():
    bus = FakeBus(snapshot(TaskState.CANCELLED))
    worker = make_worker(bus)
    msg = Message(make_envelope())
    asyncio.run(worker._handle(msg))
    assert bus.acks == [("cmd1", "terminal-not-run")]
    assert msg.acked is True
    assert worker.runs == []  # the run hook was never called


def test_command_for_live_task_still_executes():
    bus = FakeBus(snapshot(TaskState.CODING))
    worker = make_worker(bus)
    msg = Message(make_envelope())
    asyncio.run(worker._handle(msg))
    assert worker.runs == ["t1"]  # executed exactly once
    assert bus.acks == []  # no refusal ack on the happy path
    assert msg.acked is False  # the run acks the message itself


def test_ack_failure_does_not_block_the_skip():
    """A failed best-effort ack still skips execution (ack is best effort)."""

    class BrokenAckBus(FakeBus):
        async def publish_command_ack(self, command, reason="terminal-not-run"):
            raise RuntimeError("bus down")

    bus = BrokenAckBus(snapshot(TaskState.FAILED))
    worker = make_worker(bus)
    msg = Message(make_envelope())
    asyncio.run(worker._handle(msg))
    assert msg.acked is True
    assert worker.runs == []
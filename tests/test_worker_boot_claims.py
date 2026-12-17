"""A restarted worker must not sit on its own dead claims.

``claimed_by`` is the instance id (host~role~model~harness), so after a crash
the ledger still lists the dead process as the owner. Until the orchestrator's
stale reaper fires — claim_ttl = max(900, 2 * (critic_timeout + grace)), about
80 minutes with CRITIC_TIMEOUT_S=2400 — the task is unclaimable by anyone.
Releasing claims older than our own boot fixes that without touching the
orchestrator.
"""

import asyncio
from types import SimpleNamespace

import pytest

from memnc.schema import Role, TaskState
from memnc.worker import Worker

ME = "node-a~coder~m~pi"


def _snapshot(**over):
    base = dict(
        task_id="t-1",
        state=TaskState.CODING,
        claimed_by=ME,
        claimed_at_epoch=100.0,
        needs_human=False,
    )
    base.update(over)
    return SimpleNamespace(**base)


def _worker(snapshots, released=None):
    """Worker carrying only the attributes the sweep touches."""
    worker = Worker.__new__(Worker)
    worker.settings = SimpleNamespace(
        node_name="node-a",
        role=Role.CODER,
        model_for=lambda role: "m",
        harness_coder="pi",
    )
    worker._boot_epoch = 200.0

    async def list_tasks():
        return list(snapshots)

    async def release_claim(task_id, reason, role=None):
        if released is not None:
            released.append((task_id, reason))
        return _snapshot(task_id=task_id)

    async def emit_event(*args, **kwargs):
        return None

    worker.bus = SimpleNamespace(
        list_tasks=list_tasks, release_claim=release_claim, emit_event=emit_event
    )
    return worker


def test_releases_own_claim_from_previous_process():
    released = []
    worker = _worker([_snapshot()], released)
    asyncio.run(worker._release_dead_claims())
    assert [r[0] for r in released] == ["t-1"]


def test_keeps_claim_owned_by_another_instance():
    released = []
    worker = _worker([_snapshot(claimed_by="node-b~coder~m~pi")], released)
    asyncio.run(worker._release_dead_claims())
    assert released == []


def test_keeps_claim_made_after_boot():
    """A claim taken by this process is genuinely in flight."""
    released = []
    worker = _worker([_snapshot(claimed_at_epoch=250.0)], released)
    asyncio.run(worker._release_dead_claims())
    assert released == []


@pytest.mark.parametrize("state", [TaskState.DONE, TaskState.FAILED])
def test_ignores_terminal_tasks(state):
    released = []
    worker = _worker([_snapshot(state=state)], released)
    asyncio.run(worker._release_dead_claims())
    assert released == []


def test_ignores_tasks_waiting_for_human():
    released = []
    worker = _worker([_snapshot(needs_human=True)], released)
    asyncio.run(worker._release_dead_claims())
    assert released == []


async def _raise():
    raise RuntimeError("kv down")


def test_survives_unreadable_ledger():
    worker = _worker([])
    worker.bus = SimpleNamespace(list_tasks=_raise, release_claim=_raise)
    asyncio.run(worker._release_dead_claims())  # must not raise


def test_continues_after_one_release_failure():
    seen = []
    released = []

    async def list_tasks():
        return [_snapshot(task_id="a"), _snapshot(task_id="b")]

    async def release_claim(task_id, reason, role=None):
        seen.append(task_id)
        if len(seen) == 1:
            raise RuntimeError("cas contention")
        released.append(task_id)
        return _snapshot(task_id=task_id)

    async def emit_event(*args, **kwargs):
        return None

    worker = _worker([])
    worker.bus = SimpleNamespace(
        list_tasks=list_tasks, release_claim=release_claim, emit_event=emit_event
    )
    asyncio.run(worker._release_dead_claims())
    assert seen == ["a", "b"]
    assert released == ["b"]


def test_no_release_when_ledger_is_empty():
    released = []
    worker = _worker([], released)
    asyncio.run(worker._release_dead_claims())
    assert released == []

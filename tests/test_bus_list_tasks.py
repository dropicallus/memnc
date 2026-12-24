"""list_tasks must survive one unparseable task snapshot.

A single legacy/corrupt snapshot (``plan.plan[0].acceptance`` stored as a bare
string by an older schema) used to abort every whole-board reader: the dreaming
job died inside ``list_tasks`` before it could consolidate anything, so no
nightly pass ever completed.
"""

import asyncio
import json

from memnc.bus import Bus
from memnc.schema import TaskSnapshot, TaskState


class _Entry:
    def __init__(self, value: bytes) -> None:
        self.value = value
        self.revision = 1


class _FakeKV:
    def __init__(self, values: dict[str, bytes]) -> None:
        self.values = values

    async def keys(self):
        return list(self.values)

    async def get(self, key: str):
        if key not in self.values:
            raise KeyError(key)
        return _Entry(self.values[key])


def _snap(task_id: str) -> dict:
    snap = TaskSnapshot(
        task_id=task_id, trace_id=f"tr-{task_id}", task="t", state=TaskState.DONE
    )
    return json.loads(snap.model_dump_json())


def _good(task_id: str) -> bytes:
    return json.dumps(_snap(task_id)).encode()


def _corrupt() -> bytes:
    # A snapshot written by an older schema: the state value no longer validates.
    payload = _snap("bad")
    payload["state"] = "legacy-state-from-2026-11"
    return json.dumps(payload).encode()


def test_list_tasks_skips_unparseable_snapshot() -> None:
    bus = Bus(None)  # type: ignore[arg-type]
    bus.kv = _FakeKV({"task.a": _good("a"), "task.bad": _corrupt()})  # type: ignore[assignment]
    snaps = asyncio.run(bus.list_tasks())
    assert [s.task_id for s in snaps] == ["a"]


def test_list_tasks_reads_legacy_string_acceptance() -> None:
    payload = _snap("legacy")
    payload["plan"] = {
        "plan": [
            {
                "step": 1,
                "description": "write report",
                "files": ["report.md"],
                "acceptance": "file_exists report.md",
            },
            {
                "step": 2,
                "description": "write prose",
                "files": ["notes.md"],
                "acceptance": "looks good to a reviewer",
            },
        ]
    }
    bus = Bus(None)  # type: ignore[arg-type]
    bus.kv = _FakeKV({"task.legacy": json.dumps(payload).encode()})  # type: ignore[assignment]
    snaps = asyncio.run(bus.list_tasks())
    assert [s.task_id for s in snaps] == ["legacy"]
    steps = snaps[0].plan.plan
    assert [c.kind for c in steps[0].acceptance] == ["file_exists"]
    assert steps[0].changes is True
    assert steps[1].acceptance == []
    assert steps[1].changes is False

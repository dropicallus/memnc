"""Tests for ``meshctl roadmap-sync`` (cmd_roadmap_sync) — without NATS.

The default run only prints a report: ``board_feed.BoardFeeder`` owns the
open rows (☐/🟡) and never lets a row it owns enter the backlog (one owner
per board row). ``--mirror-board-rows`` restores the old import behaviour
and must print the second-dispatcher warning.

The NATS client is replaced via monkeypatch: ``cli._connect`` returns a
fake client whose ``jetstream()`` is backed by the in-memory fakes from
the tests/test_backlog.py fixture style; output is verified via capsys.
"""

import argparse

import pytest
from nats.js.errors import NotFoundError

from memnc import cli
from memnc.backlog import BACKLOG_BUCKET, BacklogStore


class FakeEntry:
    def __init__(self, value: bytes, revision: int) -> None:
        self.value = value
        self.revision = revision


class FakeKV:
    """Minimal KV: get/put/update with revision counting (CAS semantics)."""

    def __init__(self) -> None:
        self.data: dict[str, tuple[bytes, int]] = {}
        self._rev = 0

    async def get(self, key: str) -> FakeEntry:
        if key not in self.data:
            raise NotFoundError()
        value, rev = self.data[key]
        return FakeEntry(value, rev)

    async def put(self, key: str, value: bytes) -> int:
        self._rev += 1
        self.data[key] = (value, self._rev)
        return self._rev

    async def update(self, key: str, value: bytes, last: int) -> int:
        if key not in self.data or self.data[key][1] != last:
            raise RuntimeError("wrong last sequence number")
        return await self.put(key, value)

    async def keys(self) -> list[str]:
        return sorted(self.data)

    async def delete(self, key: str) -> None:
        if key not in self.data:
            raise NotFoundError()
        del self.data[key]


class FakeJS:
    def __init__(self) -> None:
        self.kv = FakeKV()
        self.created: list[str] = []

    async def key_value(self, bucket: str):
        if bucket != BACKLOG_BUCKET:
            raise RuntimeError("no such bucket")
        return self.kv

    async def create_key_value(self, bucket: str = "", **_kwargs):
        self.created.append(bucket)
        return self.kv


class FakeClient:
    """No-op NATS client exposing the in-memory JetStream fake."""

    def __init__(self, js: FakeJS) -> None:
        self._js = js
        self.closed = False

    def jetstream(self):
        return self._js

    async def close(self) -> None:
        self.closed = True


ROADMAP = """# Roadmap

## E1 Substrate and mesh core

| Task | Title | Status | Evidence |
|------|-------|--------|----------|
| T1.4 | node-c back on the bus | 🟡 | 15.4.2 |
| T1.6 | VRAM as a schedulable resource | ☐ | design note |
| T1.8 | old row already done | ✅ | P5.5 |

## E2 Backlog and scheduling

| Task | Title | Status | Evidence |
|------|-------|--------|----------|
| T2.6 | Foreign-harness approval routing | ☐ | P5.5 |
"""


class _S:
    """Settings stand-in: cmd_roadmap_sync never touches it once _connect
    is monkeypatched."""


def _args(path, **kw) -> argparse.Namespace:
    base = dict(file=str(path), plan_id="roadmap", dry_run=False, mirror_board_rows=False)
    base.update(kw)
    return argparse.Namespace(**base)


def _roadmap_file(tmp_path) -> str:
    p = tmp_path / "roadmap.md"
    p.write_text(ROADMAP, encoding="utf-8")
    return p


async def test_default_run_reports_only_store_untouched(tmp_path, monkeypatch, capsys):
    # A store with one pre-seeded task; the default run must not touch it.
    js = FakeJS()
    store = BacklogStore(js)  # type: ignore[arg-type]
    await store.add("pre-existing task", plan_id="plan1")
    connected: list[object] = []

    async def _fake_connect(settings):
        connected.append(settings)
        return FakeClient(js)

    monkeypatch.setattr(cli, "_connect", _fake_connect)

    rc = await cli.cmd_roadmap_sync(_args(_roadmap_file(tmp_path)), _S())
    out = capsys.readouterr().out

    assert rc == 0
    assert connected == []  # default run never reaches the backlog client
    assert "3 open row(s)" in out
    assert "board_feed.BoardFeeder dispatches them (nothing added to the backlog)" in out
    assert "[T1.4]" not in out  # no backlog-style titles emitted
    assert len(await store.list()) == 1  # store untouched


@pytest.mark.asyncio
async def test_mirror_board_rows_adds_open_rows_with_marker(tmp_path, monkeypatch, capsys):
    js = FakeJS()
    client = FakeClient(js)

    async def _fake_connect(settings):
        return client

    monkeypatch.setattr(cli, "_connect", _fake_connect)

    rc = await cli.cmd_roadmap_sync(
        _args(_roadmap_file(tmp_path), mirror_board_rows=True), _S()
    )
    out = capsys.readouterr().out

    assert rc == 0
    assert client.closed is True  # finally-block closed the client
    assert "warning: --mirror-board-rows copies the open rows into memnc-backlog" in out
    assert "second dispatcher" in out

    tasks = await BacklogStore(js).list()  # type: ignore[arg-type]
    titles = sorted(t.title for t in tasks)
    assert titles == [
        "[T1.4] node-c back on the bus",
        "[T1.6] VRAM as a schedulable resource",
        "[T2.6] Foreign-harness approval routing",
    ]
    assert "2 added" not in out  # sanity: report line counts what happened
    assert "3 added, 0 already in the backlog" in out
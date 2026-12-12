"""Cross-node artifact transfer over the NATS object store.

The transport matters because a coder merges into *its* checkout: on a
multi-node mesh the critic elsewhere would otherwise see an untouched tree.
These tests pin the contract without needing a live NATS server.
"""

from __future__ import annotations

import json
import os
import subprocess
from types import SimpleNamespace

import pytest

from memnc.bus import ARTIFACT_MAX_BYTES, Bus
from memnc.config import Settings


class FakeObjectStore:
    """Minimal stand-in for nats.js.object_store.ObjectStore."""

    def __init__(self) -> None:
        self.objects: dict[str, bytes] = {}
        self.headers: dict[str, dict] = {}
        self.puts = 0

    async def put(self, name: str, data: bytes, meta=None) -> SimpleNamespace:
        self.puts += 1
        self.objects[name] = bytes(data)
        self.headers[name] = dict(getattr(meta, "headers", None) or {})
        return SimpleNamespace(name=name, size=len(data))

    async def get(self, name: str) -> SimpleNamespace:
        return SimpleNamespace(name=name, data=self.objects[name])

    async def list(self) -> list[SimpleNamespace]:
        return [SimpleNamespace(name=name) for name in self.objects]


def _bus(**overrides) -> tuple[Bus, FakeObjectStore]:
    settings = Settings(**{"artifact_transfer": True, **overrides})
    bus = Bus(settings)
    store = FakeObjectStore()
    bus._artifacts = store  # ensure_artifacts() then short-circuits
    return bus, store


@pytest.mark.asyncio
async def test_publish_then_import_on_another_node(tmp_path):
    bus, store = _bus()
    name = await bus.publish_artifacts(
        "t1", 3, {"pkg/mod.py": "x = 1\n"}, {"node": "node-a", "commit": "abc123"}
    )
    assert name == "t1/rev-0003.json"
    assert store.headers[name]["sha256"]

    # A second node with an empty checkout imports the same bytes.
    written = await bus.import_artifacts("t1", tmp_path)
    assert written == ["pkg/mod.py"]
    assert (tmp_path / "pkg/mod.py").read_text() == "x = 1\n"


@pytest.mark.asyncio
async def test_newest_revision_wins(tmp_path):
    bus, _ = _bus()
    await bus.publish_artifacts("t1", 1, {"a.py": "old\n"})
    await bus.publish_artifacts("t1", 2, {"a.py": "new\n"})

    assert (await bus.latest_artifacts("t1"))["rev"] == 2
    await bus.import_artifacts("t1", tmp_path)
    assert (tmp_path / "a.py").read_text() == "new\n"


@pytest.mark.asyncio
async def test_import_skips_revisions_already_applied(tmp_path):
    bus, _ = _bus()
    await bus.publish_artifacts("t1", 4, {"a.py": "four\n"})
    assert await bus.import_artifacts("t1", tmp_path, min_rev=4) == []
    assert not (tmp_path / "a.py").exists()


@pytest.mark.asyncio
async def test_import_rejects_path_escape(tmp_path):
    bus, _ = _bus()
    await bus.publish_artifacts("t1", 1, {"../evil.py": "boom\n", "ok.py": "fine\n"})
    written = await bus.import_artifacts("t1", tmp_path)
    assert written == ["ok.py"]
    assert not (tmp_path.parent / "evil.py").exists()


@pytest.mark.asyncio
async def test_oversized_set_is_not_published():
    bus, store = _bus()
    big = "x" * ARTIFACT_MAX_BYTES
    assert await bus.publish_artifacts("t1", 1, {"big.txt": big}) is None
    assert store.puts == 0


@pytest.mark.asyncio
async def test_transfer_can_be_disabled(tmp_path):
    bus, store = _bus(artifact_transfer=False)
    assert await bus.publish_artifacts("t1", 1, {"a.py": "x\n"}) is None
    assert await bus.latest_artifacts("t1") is None
    assert await bus.import_artifacts("t1", tmp_path) == []
    assert store.puts == 0


@pytest.mark.asyncio
async def test_missing_task_is_a_noop(tmp_path):
    bus, _ = _bus()
    assert await bus.latest_artifacts("nope") is None
    assert await bus.import_artifacts("nope", tmp_path) == []


@pytest.mark.asyncio
async def test_reimport_is_a_noop(tmp_path):
    bus, _ = _bus()
    await bus.publish_artifacts("t1", 1, {"a.py": "same\n"})
    assert await bus.import_artifacts("t1", tmp_path) == ["a.py"]
    assert await bus.import_artifacts("t1", tmp_path) == []


@pytest.mark.asyncio
async def test_payload_carries_meta_for_the_next_node():
    bus, store = _bus()
    await bus.publish_artifacts("t1", 7, {"a.py": "x\n"}, {"node": "node-a", "commit": "deadbeef"})
    body = json.loads(store.objects["t1/rev-0007.json"])
    assert body["meta"] == {"node": "node-a", "commit": "deadbeef"}
    assert body["files"] == {"a.py": "x\n"}


def _git(repo, *args):
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    return subprocess.run(
        ["git", *args], cwd=repo, env=env, capture_output=True, text=True
    )


@pytest.mark.asyncio
async def test_import_applies_only_while_file_still_matches_base(tmp_path):
    """A stale revision must never overwrite a file that moved on."""
    _git(tmp_path, "init", "-b", "main", "-q")
    _git(tmp_path, "config", "user.email", "t@t")
    _git(tmp_path, "config", "user.name", "t")
    (tmp_path / "a.py").write_text("base\n")
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-qm", "base")
    base = _git(tmp_path, "rev-parse", "HEAD").stdout.strip()

    bus, _ = _bus()
    await bus.publish_artifacts("t1", 1, {"a.py": "task\n"}, {"base": base})
    assert await bus.import_artifacts("t1", tmp_path) == ["a.py"]
    assert (tmp_path / "a.py").read_text() == "task\n"

    # The checkout moved on after the task branch was cut.
    (tmp_path / "a.py").write_text("newer fix\n")
    await bus.publish_artifacts("t1", 2, {"a.py": "task again\n"}, {"base": base})
    assert await bus.import_artifacts("t1", tmp_path, min_rev=1) == []
    assert (tmp_path / "a.py").read_text() == "newer fix\n"


@pytest.mark.asyncio
async def test_import_without_base_never_clobbers_an_existing_file(tmp_path):
    (tmp_path / "a.py").write_text("local\n")
    bus, _ = _bus()
    await bus.publish_artifacts("t1", 1, {"a.py": "remote\n"})
    assert await bus.import_artifacts("t1", tmp_path) == []
    assert (tmp_path / "a.py").read_text() == "local\n"

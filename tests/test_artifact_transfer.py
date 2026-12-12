"""Cross-node artifact transfer over the NATS object store.

The transport matters because a coder commits onto a branch in *its* checkout:
on a multi-node mesh the critic elsewhere would otherwise inspect an untouched
tree. These tests pin the contract without a live NATS server.
"""

from __future__ import annotations

import json
import os
import subprocess
from types import SimpleNamespace

import pytest

from memnc.artifacts import (
    ArtifactCode,
    ArtifactError,
    ArtifactStore,
    base_manifest,
    blob_sha,
    deleted_since,
)
from memnc.config import Settings


class FakeObjectStore:
    """Minimal stand-in for nats.js.object_store.ObjectStore."""

    def __init__(self) -> None:
        self.objects: dict[str, bytes] = {}
        self.headers: dict[str, dict] = {}
        self.puts = 0
        self.deleted: list[str] = []

    async def put(self, name: str, data: bytes, meta=None) -> SimpleNamespace:
        self.puts += 1
        self.objects[name] = bytes(data)
        self.headers[name] = dict(getattr(meta, "headers", None) or {})
        return SimpleNamespace(name=name, size=len(data))

    async def get(self, name: str) -> SimpleNamespace:
        return SimpleNamespace(name=name, data=self.objects[name])

    async def list(self) -> list[SimpleNamespace]:
        return [SimpleNamespace(name=name) for name in sorted(self.objects)]

    async def delete(self, name: str) -> None:
        self.deleted.append(name)
        self.objects.pop(name, None)


def _store(tmp_path, **overrides) -> tuple[ArtifactStore, FakeObjectStore]:
    settings = Settings(**{"artifact_transfer": True, "node_name": "test-node", **overrides})
    store = ArtifactStore(js=None, settings=settings)
    fake = FakeObjectStore()
    store._store = fake
    return store, fake


def _git(repo, *args) -> str:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    proc = subprocess.run(
        ["git", *args], cwd=repo, env=env, capture_output=True, text=True, check=False
    )
    return proc.stdout


def _repo(tmp_path) -> str:
    _git(tmp_path, "init", "-b", "main", "-q")
    _git(tmp_path, "config", "user.email", "t@t")
    _git(tmp_path, "config", "user.name", "t")
    (tmp_path / "a.py").write_text("base\n")
    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg/gone.py").write_text("bye\n")
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-qm", "base")
    return _git(tmp_path, "rev-parse", "HEAD").strip()


@pytest.mark.asyncio
async def test_publish_then_import_on_another_node(tmp_path):
    store, fake = _store(tmp_path)
    name = await store.publish("t1", files={"pkg/mod.py": b"x = 1\n"}, attempt=3)
    assert name == "t1/test-node/000003-000000.json"
    assert fake.headers[name]["sha256"]

    report = await store.import_latest("t1", tmp_path / "other")
    assert report.written == ("pkg/mod.py",)
    assert (tmp_path / "other/pkg/mod.py").read_bytes() == b"x = 1\n"


@pytest.mark.asyncio
async def test_newest_attempt_wins_not_string_order(tmp_path):
    store, _ = _store(tmp_path)
    await store.publish("t1", files={"a.py": b"nine\n"}, attempt=9)
    await store.publish("t1", files={"a.py": b"ten\n"}, attempt=10)

    assert (await store.latest("t1"))["attempt"] == 10
    await store.import_latest("t1", tmp_path / "mirror")
    assert (tmp_path / "mirror/a.py").read_bytes() == b"ten\n"


@pytest.mark.asyncio
async def test_same_attempt_gets_a_second_sequence_number(tmp_path):
    store, _ = _store(tmp_path)
    first = await store.publish("t1", files={"a.py": b"one\n"}, attempt=1)
    second = await store.publish("t1", files={"b.py": b"two\n"}, attempt=1)
    assert first != second
    assert second.endswith("-000001.json")


@pytest.mark.asyncio
async def test_import_skips_revisions_already_applied(tmp_path):
    store, _ = _store(tmp_path)
    await store.publish("t1", files={"a.py": b"four\n"}, attempt=4)
    report = await store.import_latest("t1", tmp_path / "mirror", min_attempt=4)
    assert report.written == ()
    assert not (tmp_path / "mirror/a.py").exists()


@pytest.mark.asyncio
async def test_import_rejects_path_escape(tmp_path):
    store, _ = _store(tmp_path)
    await store.publish("t1", files={"../evil.py": b"boom\n", "ok.py": b"fine\n"})
    report = await store.import_latest("t1", tmp_path / "mirror")
    assert report.written == ("ok.py",)
    assert report.rejected["../evil.py"] is ArtifactCode.UNSAFE_PATH
    assert not (tmp_path / "evil.py").exists()


@pytest.mark.asyncio
async def test_binary_bytes_survive_the_round_trip(tmp_path):
    payload = bytes(range(256)) * 4
    store, _ = _store(tmp_path)
    await store.publish("t1", files={"logo.bin": payload})
    await store.import_latest("t1", tmp_path / "mirror")
    assert (tmp_path / "mirror/logo.bin").read_bytes() == payload


@pytest.mark.asyncio
async def test_oversized_file_is_refused(tmp_path):
    store, fake = _store(tmp_path, artifact_max_file_bytes=8)
    with pytest.raises(ArtifactError) as exc:
        await store.publish("t1", files={"big.txt": b"x" * 9})
    assert exc.value.code is ArtifactCode.FILE_TOO_LARGE
    assert fake.puts == 0


@pytest.mark.asyncio
async def test_oversized_set_is_refused(tmp_path):
    store, fake = _store(tmp_path, artifact_max_bytes=64)
    with pytest.raises(ArtifactError) as exc:
        await store.publish("t1", files={"a.txt": b"x" * 50, "b.txt": b"y" * 50})
    assert exc.value.code is ArtifactCode.SET_TOO_LARGE
    assert fake.puts == 0


@pytest.mark.asyncio
async def test_transfer_can_be_disabled(tmp_path):
    store, fake = _store(tmp_path, artifact_transfer=False)
    with pytest.raises(ArtifactError) as exc:
        await store.publish("t1", files={"a.py": b"x\n"})
    assert exc.value.code is ArtifactCode.DISABLED
    assert await store.latest("t1") is None
    assert (await store.import_latest("t1", tmp_path / "mirror")).written == ()
    assert fake.puts == 0


@pytest.mark.asyncio
async def test_missing_task_is_a_noop(tmp_path):
    store, _ = _store(tmp_path)
    assert await store.latest("nope") is None
    assert (await store.import_latest("nope", tmp_path / "mirror")).written == ()


@pytest.mark.asyncio
async def test_reimport_is_a_noop(tmp_path):
    store, _ = _store(tmp_path)
    await store.publish("t1", files={"a.py": b"same\n"})
    assert (await store.import_latest("t1", tmp_path / "mirror")).written == ("a.py",)
    assert (await store.import_latest("t1", tmp_path / "mirror")).written == ()


@pytest.mark.asyncio
async def test_shared_checkout_is_never_a_target(tmp_path):
    shared = tmp_path / "shared"
    shared.mkdir()
    _repo(shared)
    store, _ = _store(tmp_path)
    await store.publish("t1", files={"a.py": b"task\n"}, base=_git(shared, "rev-parse", "HEAD").strip())

    with pytest.raises(ArtifactError) as exc:
        await store.import_latest("t1", shared, shared_root=shared)
    assert exc.value.code is ArtifactCode.SHARED_CHECKOUT
    # Nor a primary checkout reached by a different path.
    with pytest.raises(ArtifactError):
        await store.import_latest("t1", shared)
    assert (shared / "a.py").read_text() == "base\n"


@pytest.mark.asyncio
async def test_import_applies_only_while_file_still_matches_base(tmp_path):
    """A stale revision must never overwrite a file that moved on."""
    repo = tmp_path / "repo"
    repo.mkdir()
    base = _repo(repo)
    store, _ = _store(tmp_path)
    manifest = await base_manifest(repo, base)
    mirror = tmp_path / "mirror"
    mirror.mkdir()
    (mirror / "a.py").write_bytes(b"base\n")

    await store.publish(
        "t1", files={"a.py": b"task\n"}, attempt=1, base=base, base_files=manifest
    )
    assert (await store.import_latest("t1", mirror)).written == ("a.py",)
    assert (mirror / "a.py").read_bytes() == b"task\n"

    # The checkout moved on after the task branch was cut.
    (mirror / "a.py").write_bytes(b"newer fix\n")
    await store.publish(
        "t1", files={"a.py": b"task again\n"}, attempt=2, base=base, base_files=manifest
    )
    report = await store.import_latest("t1", mirror, min_attempt=1)
    assert report.written == ()
    assert report.rejected["a.py"] is ArtifactCode.STALE_BASE
    assert (mirror / "a.py").read_bytes() == b"newer fix\n"


@pytest.mark.asyncio
async def test_import_without_base_never_clobbers_an_existing_file(tmp_path):
    mirror = tmp_path / "mirror"
    mirror.mkdir()
    (mirror / "a.py").write_bytes(b"local\n")
    store, _ = _store(tmp_path)
    await store.publish("t1", files={"a.py": b"remote\n"})
    report = await store.import_latest("t1", mirror)
    assert report.written == ()
    assert report.rejected["a.py"] is ArtifactCode.NO_BASE
    assert (mirror / "a.py").read_bytes() == b"local\n"


@pytest.mark.asyncio
async def test_deletion_travels_and_prunes_empty_directories(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    base = _repo(repo)
    manifest = await base_manifest(repo, base)
    deletions = await deleted_since(repo, base, base)
    assert deletions == []

    mirror = tmp_path / "mirror"
    (mirror / "pkg").mkdir(parents=True)
    (mirror / "a.py").write_bytes(b"base\n")
    (mirror / "pkg/gone.py").write_bytes(b"bye\n")
    store, _ = _store(tmp_path)
    await store.publish(
        "t1",
        files={"a.py": b"task\n"},
        deletions=["pkg/gone.py"],
        base=base,
        base_files=manifest,
    )
    report = await store.import_latest("t1", mirror)
    assert "pkg/gone.py" in report.deleted
    assert not (mirror / "pkg/gone.py").exists()
    assert not (mirror / "pkg").exists()


def test_blob_sha_matches_git_hash_object(tmp_path):
    data = b"hello\n"
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    proc = subprocess.run(
        ["git", "hash-object", "--stdin"],
        cwd=tmp_path,
        env=env,
        input=data,
        capture_output=True,
        check=False,
    )
    expected = proc.stdout.decode().strip()
    assert blob_sha(data) == expected


@pytest.mark.asyncio
async def test_payload_carries_meta_for_the_next_node(tmp_path):
    store, fake = _store(tmp_path)
    await store.publish(
        "t1", files={"a.py": b"x\n"}, node="origin-node", attempt=7, base="0" * 40
    )
    body = json.loads(fake.objects["t1/origin-node/000007-000000.json"])
    assert body["node"] == "origin-node"
    assert body["base"] == "0" * 40
    assert body["files"]["a.py"]["op"] == "put"

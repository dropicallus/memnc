"""Tests for the per-host advisory locking around ExperienceStore writes.

Covers the locked load-modify-save cycle (``ExperienceStore.update``) and
the ``exclusive`` lock helper from ``memnc.experience_store``: two writers
on the same file must not lose bullets, the lock file lives next to the
store, and the lock actually serializes concurrent writers.
"""

from __future__ import annotations

import fcntl
import threading
from pathlib import Path

import pytest

from memnc.experience_store import ExperienceStore, exclusive


def _lock_file(path: Path) -> Path:
    return path.with_name(path.name + ".lock")


def test_two_instances_locked_update_no_bullet_lost(tmp_path: Path) -> None:
    store_path = tmp_path / "store.json"
    store_a = ExperienceStore(store_path)
    store_b = ExperienceStore(store_path)

    def mutate_a(store: ExperienceStore) -> None:
        store.append("t", "writer A bullet", source="bench")

    def mutate_b(store: ExperienceStore) -> None:
        store.append("t", "writer B bullet", source="bench")

    # Interleaved locked update cycles on the same backing file.
    store_a.update(mutate_a)
    store_b.update(mutate_b)
    store_a.update(lambda s: s.append("t", "writer A second", source="bench"))

    reloaded = ExperienceStore(store_path).load()
    texts = [b.text for b in reloaded.bullets]
    assert "writer A bullet" in texts
    assert "writer B bullet" in texts
    assert "writer A second" in texts
    ids = [b.id for b in reloaded.bullets]
    assert len(ids) == len(set(ids)), "bullet ids must stay distinct"


def test_lock_file_created_next_to_store(tmp_path: Path) -> None:
    store_path = tmp_path / "store.json"
    store = ExperienceStore(store_path)
    store.update(lambda s: s.append("t", "x", source="bench"))
    lock_path = _lock_file(store_path)
    assert lock_path.parent == tmp_path
    assert lock_path.exists()
    # Also created by the standalone helper.
    lock2 = tmp_path / "other.json"
    with exclusive(lock2):
        pass
    assert _lock_file(lock2).exists()


def test_probe_sees_lock_held_during_update(tmp_path: Path) -> None:
    store_path = tmp_path / "store.json"
    store = ExperienceStore(store_path)
    lock_path = _lock_file(store_path)
    seen_held: list[bool] = []

    def mutator(s: ExperienceStore) -> None:
        # Non-blocking probe from a separate fd while the update holds the lock.
        with open(lock_path, "a", encoding="utf-8") as probe:
            try:
                fcntl.flock(probe.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                seen_held.append(True)
            else:
                seen_held.append(False)
        s.append("t", "held bullet", source="bench")

    store.update(mutator)
    assert seen_held == [True], "lock must be held for the whole update"
    # After release, the same probe succeeds immediately.
    with open(lock_path, "a", encoding="utf-8") as probe:
        fcntl.flock(probe.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)


def test_concurrent_writer_blocks_until_lock_released(tmp_path: Path) -> None:
    store_path = tmp_path / "store.json"
    release = threading.Event()
    first_locked = threading.Event()
    order: list[str] = []

    def first_holder() -> None:
        with exclusive(store_path):
            order.append("first-acquire")
            first_locked.set()
            release.wait(timeout=5.0)
            order.append("first-release")

    def second_writer() -> None:
        with exclusive(store_path):
            order.append("second-acquire")

    t1 = threading.Thread(target=first_holder)
    t1.start()
    assert first_locked.wait(timeout=5.0), "first writer never acquired the lock"
    t2 = threading.Thread(target=second_writer)
    t2.start()
    # Give the second writer a chance to (wrongly) proceed if the lock failed.
    assert "second-acquire" not in order
    release.set()
    t1.join(timeout=5.0)
    t2.join(timeout=5.0)
    assert order == ["first-acquire", "first-release", "second-acquire"]


def test_append_merge_regression_under_lock(tmp_path: Path) -> None:
    store_path = tmp_path / "store.json"
    store = ExperienceStore(store_path)
    bullet = store.append("t", "one detail sentence", source="bench")
    assert bullet.id == "t-1"
    assert bullet.topic == "t"
    store.save()

    reloaded = ExperienceStore(store_path).load()
    assert [b.text for b in reloaded.bullets] == ["one detail sentence"]
    assert reloaded.bullets[0].source == "bench"

    report = reloaded.merge("t", ["one detail sentence", "a second distinct lesson"])
    assert report.added == ["a second distinct lesson"]
    assert report.duplicates == ["one detail sentence"]
    reloaded.save()

    final = ExperienceStore(store_path).load()
    texts = [b.text for b in final.bullets]
    assert texts == ["one detail sentence", "a second distinct lesson"]


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(pytest.main([__file__, "-q"]))
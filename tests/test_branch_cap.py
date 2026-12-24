"""Branch-cap drain gate: counting, cleanup priority, config defaults.

Regression guard for the branch-cap change: after 106 stale ``mem-*`` task
branches accumulated (worktree.close() keeps the branch), the driver now caps
parallel ``mem-*`` branches. At the cap it blocks new claims and queues a
cleanup drain task instead. These tests lock the three deterministic pieces
that do not need NATS:

* ``branch_cap.list_open_mem_branches`` counts only *unmerged* task branches
  (same ``for-each-ref`` + ``merge-base`` pattern as mesh-consolidate.sh),
* ``BacklogStore`` sorts ``cleanup`` tasks first and ``peek_next_claimable``
  inspects without claiming (so the gate can see the drain before it fires),
* ``Settings`` defaults keep the gate off-friendly and the cap configurable.
"""
from __future__ import annotations

import asyncio
import subprocess
from pathlib import Path

import pytest

from memnc import branch_cap, cli
from memnc.backlog import BacklogStore
from memnc.config import Settings

# ---- git fixture ----------------------------------------------------------


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=repo, capture_output=True, text=True, check=True,
    ).stdout.strip()


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    """A bare-ish repo on `main` with one merged and two unmerged mem-* branches."""
    r = tmp_path / "repo"
    r.mkdir()
    _git(r, "init", "-q", "-b", "main")
    _git(r, "config", "user.email", "t@t")
    _git(r, "config", "user.name", "t")
    (r / "f.txt").write_text("base")
    _git(r, "add", "-A")
    _git(r, "commit", "-qm", "base")
    # merged branch: commit lands on main via merge
    _git(r, "checkout", "-qb", "mem-merged")
    (r / "f.txt").write_text("merged")
    _git(r, "add", "-A")
    _git(r, "commit", "-qm", "merged work")
    _git(r, "checkout", "-q", "main")
    _git(r, "merge", "-q", "--no-ff", "mem-merged")
    # two unmerged branches
    for name in ("mem-open-a", "mem-open-b"):
        _git(r, "checkout", "-qb", name)
        (r / "f.txt").write_text(name)
        _git(r, "add", "-A")
        _git(r, "commit", "-qm", f"{name} work")
    _git(r, "checkout", "-q", "main")
    return r


def test_counts_only_unmerged_task_branches(repo: Path) -> None:
    open_branches = asyncio.run(branch_cap.list_open_mem_branches(repo, "main"))
    assert set(open_branches) == {"mem-open-a", "mem-open-b"}
    assert "mem-merged" not in open_branches


def test_ignore_non_task_branches(repo: Path) -> None:
    _git(repo, "branch", "feat/keep")
    open_branches = asyncio.run(branch_cap.list_open_mem_branches(repo, "main"))
    assert "feat/keep" not in open_branches


def test_park_then_unpark_roundtrip(repo: Path) -> None:
    parked = asyncio.run(branch_cap.auto_park_oldest(repo, "main", 1))
    assert len(parked) == 1
    after = asyncio.run(branch_cap.list_open_mem_branches(repo, "main"))
    assert len(after) == 1  # one fewer open branch
    # restore
    asyncio.run(branch_cap.unpark_branch(repo, parked[0]))
    restored = asyncio.run(branch_cap.list_open_mem_branches(repo, "main"))
    assert len(restored) == 2


# ---- backlog cleanup priority ---------------------------------------------


class _FakeEntry:
    def __init__(self, value: bytes, revision: int) -> None:
        self.value = value
        self.revision = revision


class _FakeKV:
    def __init__(self) -> None:
        self._d: dict[str, _FakeEntry] = {}

    async def get(self, key: str):
        return self._d.get(key)

    async def put(self, key: str, value: bytes) -> int:
        self._d[key] = _FakeEntry(value, 1)
        return 1

    async def update(self, key: str, value: bytes, last: int) -> int:
        return await self.put(key, value)

    async def keys(self, filters=None):
        # nats-py applies filters as a plain substring test — mirror that.
        out = list(self._d)
        if filters:
            out = [k for k in out if any(f in k for f in filters)]
        return out

    async def delete(self, key: str):
        self._d.pop(key, None)


class _FakeJS:
    def __init__(self) -> None:
        self.kv = _FakeKV()

    async def key_value(self, bucket: str):
        return self.kv

    async def create_key_value(self, bucket: str = "", **_):
        return self.kv


def _store() -> BacklogStore:
    return BacklogStore(_FakeJS())  # type: ignore[arg-type]


def test_cleanup_task_sorted_first() -> None:
    store = _store()
    regular = asyncio.run(store.add("regular feature work"))
    cleanup = asyncio.run(store.add("drain the branches", cleanup=True))
    # regular added first, but cleanup must come out first
    first = asyncio.run(store.next_claimable("driver-a"))
    assert first is not None
    assert first.id == cleanup.id
    assert first.cleanup is True
    assert regular.cleanup is False


def test_peek_does_not_claim() -> None:
    store = _store()
    asyncio.run(store.add("drain", cleanup=True))
    peeked = asyncio.run(store.peek_next_claimable())
    assert peeked is not None and peeked.cleanup is True
    # peek must not have changed status -> still claimable
    again = asyncio.run(store.peek_next_claimable())
    assert again is not None and again.id == peeked.id


def test_ensure_cleanup_task_is_idempotent() -> None:
    """The gate must not queue a second drain while one is pending."""
    from memnc import cli

    store = _store()
    asyncio.run(store.add("drain", cleanup=True))
    tid = asyncio.run(cli._ensure_cleanup_task(store, 3, 3, ["mem-a", "mem-b", "mem-c"]))
    # already a pending cleanup -> returns existing id, adds nothing
    tasks = asyncio.run(store.list())
    cleanups = [t for t in tasks if t.cleanup]
    assert len(cleanups) == 1
    assert tid == cleanups[0].id


# ---- config defaults ------------------------------------------------------


def test_escalation_publishes_once_per_blocked_state() -> None:
    """A driver ticking every idle cycle must not spam identical cards."""
    from memnc import cli

    state: dict = {}
    sig = (3, 3, ("mem-a", "mem-b", "mem-c"))
    assert cli._branch_cap_should_escalate("d1", sig, state) is True
    assert cli._branch_cap_should_escalate("d1", sig, state) is False
    # a different open-branch set is a new state -> escalate again
    assert cli._branch_cap_should_escalate("d1", (3, 3, ("mem-a", "mem-b", "mem-d")), state) is True
    # and another driver keeps its own state
    assert cli._branch_cap_should_escalate("d2", sig, state) is True


def test_branch_cap_defaults() -> None:
    s = Settings(_env_file=None)
    assert s.branch_cap == 3
    assert s.branch_main_ref == "main"
    assert s.branch_auto_park is False


# ---- Telegram answer queue: driver side -----------------------------------
# The Telegram observer queues numbered-option / free-text branch-cap answers
# as KV keys ``ctrl.branch_cap.answer.<ms>``; the driver consumes them each
# cycle. These tests lock the contract Bot <-> Driver share.


class _FakeClient:
    """Minimal NATS client stub: jetstream() -> the shared _FakeJS."""

    def __init__(self) -> None:
        self.js = _FakeJS()

    def jetstream(self):
        return self.js


def _settings_bc() -> Settings:
    return Settings(_env_file=None, node_name="test-driver")


def test_apply_text_cap_override() -> None:
    client = _FakeClient()
    status = asyncio.run(cli._branch_cap_apply_text(client, _settings_bc(), "cap 5"))
    assert status == "cap override set to 5"
    entry = asyncio.run(client.js.kv.get("ctrl.branch_cap.cap_override"))
    assert entry.value == b"5"
    # cap must be positive; 0 is rejected, not stored
    assert asyncio.run(cli._branch_cap_apply_text(client, _settings_bc(), "cap 0")) == "cap must be > 0"
    assert asyncio.run(client.js.kv.get("ctrl.branch_cap.cap_override")).value == b"5"


def test_apply_text_auto_park_on_off() -> None:
    client = _FakeClient()
    assert asyncio.run(cli._branch_cap_apply_text(client, _settings_bc(), "auto-park on")) == "auto-park enabled"
    assert asyncio.run(client.js.kv.get("ctrl.branch_cap.auto_park")).value == b"1"
    assert asyncio.run(cli._branch_cap_apply_text(client, _settings_bc(), "auto-park off")) == "auto-park disabled"
    assert asyncio.run(client.js.kv.get("ctrl.branch_cap.auto_park")).value == b"0"


def test_apply_text_unrecognized_is_reported() -> None:
    client = _FakeClient()
    status = asyncio.run(cli._branch_cap_apply_text(client, _settings_bc(), "do the thing"))
    assert status.startswith("unrecognized answer:")
    # nothing was stored
    assert asyncio.run(client.js.kv.keys()) == []


def test_apply_option_wait_and_auto_park() -> None:
    client = _FakeClient()
    settings = _settings_bc()
    # 0 = wait: pure status, no side effects
    assert "wait" in asyncio.run(cli._branch_cap_apply_option(client, settings, 0))
    # 2 = auto_park_on: KV override written
    assert asyncio.run(cli._branch_cap_apply_option(client, settings, 2)) == "auto-park enabled"
    assert asyncio.run(client.js.kv.get("ctrl.branch_cap.auto_park")).value == b"1"
    # out-of-range index is reported, never applied
    assert asyncio.run(cli._branch_cap_apply_option(client, settings, 9)) == "option 10 out of range"


def test_consume_answers_oldest_first_and_deleted() -> None:
    """Two queued answers apply in key order and are deleted; other keys stay."""
    import json

    client = _FakeClient()
    settings = _settings_bc()
    kv = client.js.kv
    asyncio.run(kv.put("ctrl.branch_cap.answer.100", json.dumps(
        {"answer": {"kind": "text", "text": "cap 7"}, "via": "test"}).encode()))
    asyncio.run(kv.put("ctrl.branch_cap.answer.200", json.dumps(
        {"answer": {"kind": "option", "idx": 2}, "via": "test"}).encode()))
    asyncio.run(kv.put("backlog.task.1", b"unrelated"))
    asyncio.run(cli._branch_cap_consume_answers(client, settings))
    # both answers applied: cap override 7 + auto-park on
    assert asyncio.run(kv.get("ctrl.branch_cap.cap_override")).value == b"7"
    assert asyncio.run(kv.get("ctrl.branch_cap.auto_park")).value == b"1"
    # answer keys consumed, unrelated key untouched
    from memnc import schema

    assert asyncio.run(kv.keys(filters=[schema.BC_ANSWER_PREFIX])) == []
    assert asyncio.run(kv.get("backlog.task.1")) is not None


def test_consume_answers_never_raises_without_jetstream() -> None:
    """A dead JetStream must not stall the driver cycle."""

    class _DeadClient:
        def jetstream(self):
            raise RuntimeError("nats down")

    # must not raise
    asyncio.run(cli._branch_cap_consume_answers(_DeadClient(), _settings_bc()))


def test_branch_cap_contract_matches_schema() -> None:
    """Pin the shared Bot<->Driver contract against wire literals.

    The expected values below are the on-the-wire format. If the schema
    constants drift, this test fails — divergent copies once caused queued
    answers to be silently dropped ("answer." vs "answers.", "***").
    """
    from memnc import schema

    d = "."
    exp_prefix = "ctrl" + d + "branch_cap" + d + "answer" + d
    exp_cap = "ctrl" + d + "branch_cap" + d + "cap_override"
    exp_park = "ctrl" + d + "branch_cap" + d + "auto_park"
    got_prefix = schema.BC_ANSWER_PREFIX
    got_cap = schema.BC_CAP_OVERRIDE_KEY
    got_park = schema.BC_AUTO_PARK_KEY
    got_subject = schema.SUBJECT_BRANCH_CAP
    assert got_prefix == exp_prefix
    assert got_cap == exp_cap
    assert got_park == exp_park
    assert got_subject == "mesh.control.branch_cap"
    # enum order IS the wire order; card text covers every member 1:1
    assert list(schema.BRANCH_CAP_ACTIONS) == ["wait", "park_oldest", "auto_park_on"]
    assert list(cli._BRANCH_CAP_CARD_TEXT) == list(schema.BranchCapAction)

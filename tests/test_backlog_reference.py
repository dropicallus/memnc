"""A backlog entry that is nothing but an id must be expanded before submission.

Regression (2026-12-10): entry ``b-9382be84`` carried the bare id
``b-d82a4399`` as title *and* prompt. The driver submitted that id, the
planner saw neither a section nor a deliverable, asked "the workspace is
empty", and a coder slot was burned on a meaningless run. The fix resolves
the reference at the claim boundary: backlog id -> referenced entry ->
``[T<id>]`` roadmap marker -> the roadmap row's own task text.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

from memnc import cli
from memnc.backlog import is_bare_ref


def _roadmap(rows: str) -> str:
    return "# Plan\n\n## E5 Sandbox\n| ID | Task | State | Evidence |\n|---|---|---|---|\n" + rows


class FakeStore:
    def __init__(self, entries: dict[str, SimpleNamespace]) -> None:
        self.entries = entries

    async def get(self, backlog_id: str):
        return self.entries.get(backlog_id)

    async def retitle(self, backlog_id: str, *, title: str, prompt: str):
        return None


def _entry(title: str, prompt: str) -> SimpleNamespace:
    return SimpleNamespace(title=title, prompt=prompt)


def _resolve(store, title: str, prompt: str, roadmap: str):
    return asyncio.run(cli._resolve_backlog_task_text(store, title, prompt, roadmap))


def test_is_bare_ref_recognises_backlog_and_mesh_ids():
    assert is_bare_ref("b-d82a4399")
    assert is_bare_ref("  b-d82a4399\n")
    assert is_bare_ref("1a25f3138b7ab135729196d")
    assert not is_bare_ref("b-d82a4399: implement T5.2")
    assert not is_bare_ref("")
    assert not is_bare_ref("do the thing")


def test_reference_follows_to_roadmap_row():
    store = FakeStore({"b-d82a4399": _entry("[T5.2] Worktree sandboxing", "p")})
    roadmap = _roadmap("| T5.2 | Worktree sandboxing | ☐ | **P1** · roadmap §14.10 |\n")
    resolved = _resolve(store, "b-d82a4399", "b-d82a4399", roadmap)
    assert resolved is not None
    title, prompt = resolved
    assert "Worktree sandboxing" in title
    assert "T5.2" in title
    assert "Read docs/roadmap.md first" in prompt
    # the gate can now see the marker and refuse work the roadmap no longer wants
    assert cli._roadmap_claim_block(title, roadmap) is None


def test_marker_in_prompt_resolves_without_backlog_hop():
    store = FakeStore({})
    roadmap = _roadmap("| T5.7 | Consolidation step | ☐ | **P1** · §14.15 |\n")
    resolved = _resolve(store, "some entry", "b-deadbeef [T5.7]", roadmap)
    assert resolved is not None and "Consolidation step" in resolved[1]
    assert resolved[0].startswith("[T5.7]")


def test_completed_roadmap_row_is_blocked_after_resolution():
    store = FakeStore({"b-d82a4399": _entry("[T5.2] Worktree sandboxing", "p")})
    roadmap = _roadmap("| T5.2 | Worktree sandboxing | ✅ | **P1** · done |\n")
    resolved = _resolve(store, "b-d82a4399", "b-d82a4399", roadmap)
    assert resolved is not None
    assert cli._roadmap_claim_block(resolved[0], roadmap) == "roadmap COMPLETED"


def test_substantive_prompt_is_untouched():
    store = FakeStore({})
    resolved = _resolve(store, "b-12345678", "implement the cache eviction fix", "")
    assert resolved == ("b-12345678", "implement the cache eviction fix")


def test_unknown_reference_resolves_to_nothing():
    assert _resolve(FakeStore({}), "b-99999999", "b-99999999", "") is None


def test_reference_cycle_terminates():
    store = FakeStore(
        {
            "b-aaaaaaaa": _entry("b-bbbbbbbb", "b-bbbbbbbb"),
            "b-bbbbbbbb": _entry("b-aaaaaaaa", "b-aaaaaaaa"),
        }
    )
    assert _resolve(store, "b-aaaaaaaa", "b-aaaaaaaa", "") is None


def test_unknown_roadmap_marker_resolves_to_nothing():
    store = FakeStore({"b-aaaaaaaa": _entry("[T99.9] gone", "x")})
    assert _resolve(store, "b-aaaaaaaa", "b-aaaaaaaa", _roadmap("")) is None

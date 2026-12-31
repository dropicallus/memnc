"""Backlog: plans decomposed into locked tasks (scrum for agents).

A plan is a set of BacklogTask entries sharing a plan_id. The driver loop
claims the next claimable task with a CAS update on the KV revision, so two
drivers racing on the same backlog entry: exactly one wins, the loser moves
on. This is the same optimistic-locking pattern as Bus.try_claim one level
above the mesh task queue.
"""

from __future__ import annotations

import os
import re
import uuid
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Any

from nats.js import JetStreamContext
from nats.js.errors import NoKeysError, NotFoundError
from pydantic import BaseModel, Field

BACKLOG_BUCKET = "memnc-backlog"

# a claim older than this is considered abandoned (driver died mid-task)
CLAIM_STALE_S = 15 * 60

# terminal statuses
BACKLOG_DONE = "done"
BACKLOG_FAILED = "failed"
BACKLOG_TERMINAL = {BACKLOG_DONE, BACKLOG_FAILED}

# A watch timeout is not a task failure (T3.20): when the watcher window
# expires but the mesh task is still alive (non-terminal state), the entry is
# parked as "stalled". Stalled keeps the mesh task id, spends no attempt and
# is re-watched (never resubmitted) on the next driver tick.
BACKLOG_STALLED = "stalled"

MAX_ATTEMPTS = 3

# How long the driver waits for one submitted mesh task before it treats the
# attempt as failed. Without a bound, a single task that never turns terminal
# parks the driver forever and the rest of the backlog never starts.
WATCH_TIMEOUT_S = 30 * 60

# Opt-in nightly bench. Off by default so nightly
# driver runs stay cheap; when enabled the driver seeds the bench entry and
# the selection is hard-tier only (see bench/runner.py --help epilog).
BENCH_NIGHTLY_ENV = "MEMNC_BENCH_NIGHTLY"
NIGHTLY_BENCH_TITLE = "nightly bench: swarm-vs-single (hard tier)"
NIGHTLY_BENCH_PROMPT = (
    "Run the swarm-vs-single benchmark with the "
    "nightly hard-tier-only selection: python -m memnc.bench.runner "
    "--arms A,B --reps 1 --tiers hard. Do not widen tiers or reps: the "
    "nightly run must stay cheap."
)


def bench_nightly_enabled() -> bool:
    """True only when MEMNC_BENCH_NIGHTLY is explicitly set to 1."""
    return os.environ.get(BENCH_NIGHTLY_ENV, "").strip() == "1"


def _now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_ts(value: str) -> datetime | None:
    try:
        return datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)
    except (ValueError, TypeError):
        return None


_TASK_LINE = re.compile(r"^\s*(?:[-*]|\d+[.)])\s+")

# An entry whose whole title/prompt is an opaque reference ("b-1a2b3c4d",
# "1a2b3c4d5e6f...") carries no task text. The driver would submit the ID
# alone and the planner ends up asking what the workspace is supposed to
# contain. Such entries are expanded at the claim boundary by
# cli._resolve_backlog_task_text (backlog id -> roadmap row -> task text).
BARE_REF_RE = re.compile(r"^\[?((?:b-)?[0-9a-f]{8}|[0-9a-f]{12,})\]?$", re.IGNORECASE)


def is_bare_ref(text: str) -> bool:
    """True when ``text`` is nothing but a backlog/mesh id."""
    return bool(BARE_REF_RE.match((text or "").strip()))


def decompose_plan(text: str) -> list[str]:
    """Split a plan document into task prompts.

    Numbered (``1.``) or bullet (``- ``/``* ``) lines win when there are at
    least two of them -- that is the canonical shape of a written plan.
    Otherwise blank-line-separated paragraphs are the tasks, and a single
    block becomes one task.
    """
    stripped = text.strip()
    if not stripped:
        return []
    task_lines = [
        _TASK_LINE.sub("", line).strip()
        for line in stripped.splitlines()
        if _TASK_LINE.match(line)
    ]
    tasks = [line for line in task_lines if line]
    if len(tasks) >= 2:
        return tasks
    paragraphs = [
        block.strip()
        for block in re.split(r"\n\s*\n", stripped)
        if block.strip()
    ]
    if len(paragraphs) >= 2:
        return paragraphs
    return [stripped]

def _is_stale_claimed(task: BacklogTask) -> bool:
    claimed_at = _parse_ts(task.claimed_at)
    if claimed_at is None:
        return True  # unparseable timestamp: treat as abandoned
    age = datetime.now(UTC) - claimed_at
    return age.total_seconds() > CLAIM_STALE_S


class BacklogTask(BaseModel):
    """One work item derived from a plan, claimable by exactly one driver."""

    id: str = Field(default_factory=lambda: f"b-{uuid.uuid4().hex[:8]}")
    plan_id: str = ""
    title: str
    prompt: str = ""
    deps: list[str] = Field(default_factory=list)
    status: str = "planned"  # planned | claimed | stalled | done | failed
    claimant: str = ""
    claimed_at: str = ""
    attempts: int = 0
    mesh_task_id: str = ""
    # Weak->strong routing: the driver adds a strong-retry task (prefer_node
    # set) once this one exhausts its attempts on the weak pool.
    strong_retry: bool = False
    prefer_node: str = ""
    # 14.14 per-task harness: forwarded into the TaskSubmission the driver
    # builds ("" = node default Settings.harness_coder).
    harness: str = ""
    # Branch-cap drain marker: a cleanup task that consolidates/lands open
    # mem-* branches. The driver's branch-cap gate EXEMPTS cleanup tasks —
    # they stay claimable even when the cap is reached, otherwise the drain
    # would deadlock against its own trigger. See memnc.branch_cap.
    cleanup: bool = False
    created_at: str = Field(default_factory=_now)
    updated_at: str = Field(default_factory=_now)


class BacklogStore:
    """KV-backed backlog with CAS claiming (the per-task lock)."""

    def __init__(self, js: JetStreamContext, bucket: str = BACKLOG_BUCKET) -> None:
        self.js = js
        self.bucket = bucket or BACKLOG_BUCKET
        self._kv: Any = None

    async def _ensure_kv(self) -> Any:
        if self._kv is None:
            try:
                self._kv = await self.js.key_value(self.bucket)
            except Exception:  # noqa: BLE001 - bucket absent on first use
                self._kv = await self.js.create_key_value(
                    bucket=self.bucket, history=10
                )
        return self._kv

    async def add(
        self,
        title: str,
        prompt: str = "",
        plan_id: str = "",
        deps: list[str] | None = None,
        prefer_node: str = "",
        strong_retry: bool = False,
        harness: str = "",
        cleanup: bool = False,
    ) -> BacklogTask:
        task = BacklogTask(
            title=title,
            prompt=prompt,
            plan_id=plan_id,
            deps=deps or [],
            prefer_node=prefer_node,
            strong_retry=strong_retry,
            harness=harness,
            cleanup=cleanup,
        )
        kv = await self._ensure_kv()
        await kv.put(task.id, task.model_dump_json().encode())
        return task

    async def get(self, backlog_id: str) -> BacklogTask | None:
        kv = await self._ensure_kv()
        try:
            entry = await kv.get(backlog_id)
        except (KeyError, NotFoundError):
            return None
        return BacklogTask.model_validate_json(entry.value)

    async def delete(self, backlog_id: str, force: bool = False) -> bool:
        """Delete a backlog entry (KV tombstone).

        Refuses to delete a live (claimed) entry without ``force`` so a
        driver that is mid-task never loses its work item silently.
        Returns False when the id is unknown.
        """
        task = await self.get(backlog_id)
        if task is None:
            return False
        if task.status == "claimed" and not force:
            raise ValueError(f"{backlog_id} is claimed; delete with force=True to remove it")
        kv = await self._ensure_kv()
        await kv.delete(backlog_id)
        return True

    async def list(self) -> list[BacklogTask]:
        """All backlog entries, oldest created_at first."""
        kv = await self._ensure_kv()
        try:
            keys = await kv.keys()
        except (NotFoundError, NoKeysError):  # empty bucket: nats-py raises instead of []
            return []
        tasks: list[BacklogTask] = []
        for key in keys:
            try:
                entry = await kv.get(key)
                tasks.append(BacklogTask.model_validate_json(entry.value))
            except (KeyError, NotFoundError):  # noqa: PERF203 - deleted mid-scan
                continue
            except Exception:  # noqa: BLE001 - skip corrupt entries
                continue
        tasks.sort(key=lambda t: t.created_at)
        return tasks

    async def claim(self, backlog_id: str, claimant: str) -> BacklogTask | None:
        """CAS-claim: planned -> claimed. Conflict or gone => None."""
        kv = await self._ensure_kv()
        try:
            entry = await kv.get(backlog_id)
        except (KeyError, NotFoundError):
            return None
        task = BacklogTask.model_validate_json(entry.value)
        # planned = free; claimed = only stealable once the claim is stale;
        # stalled = parked with a live mesh task, claimable for re-watch only.
        claimable = (
            task.status == "planned"
            or (task.status == "claimed" and _is_stale_claimed(task))
            or (task.status == BACKLOG_STALLED and bool(task.mesh_task_id))
        )
        if not claimable:
            return None
        if task.status != BACKLOG_STALLED:
            # Re-claiming a stalled entry keeps the stalled status: the driver
            # uses it to re-watch the existing mesh task instead of submitting
            # a second run (T3.20).
            task.status = "claimed"
        task.claimant = claimant
        task.claimed_at = _now()
        try:
            await kv.update(backlog_id, task.model_dump_json().encode(), last=entry.revision)
        except Exception:  # noqa: BLE001 - CAS conflict: someone else claimed
            return None
        return task

    async def mark(
        self,
        backlog_id: str,
        status: str,
        mesh_task_id: str | None = None,
    ) -> BacklogTask | None:
        """Unconditional status update (the driver owns the claimed entry)."""
        kv = await self._ensure_kv()
        try:
            entry = await kv.get(backlog_id)
        except (KeyError, NotFoundError):
            return None
        task = BacklogTask.model_validate_json(entry.value)
        task.status = status
        task.updated_at = _now()
        if mesh_task_id is not None:
            task.mesh_task_id = mesh_task_id
        if status == BACKLOG_FAILED:
            task.attempts += 1
            # retry budget exhausted -> stay failed, otherwise back to planned
            if task.attempts >= MAX_ATTEMPTS:
                # failed-chain semantics: dependents of a terminally failed
                # task can never run, so cascade-fail them (planned only).
                await self.fail_dependents(backlog_id)
            else:
                task.status = "planned"
                task.claimant = ""
        await kv.put(backlog_id, task.model_dump_json().encode())
        return task

    async def retitle(
        self, backlog_id: str, *, title: str, prompt: str
    ) -> BacklogTask | None:
        """Replace a reference-only title/prompt with the resolved task text."""
        kv = await self._ensure_kv()
        try:
            entry = await kv.get(backlog_id)
        except (KeyError, NotFoundError):
            return None
        task = BacklogTask.model_validate_json(entry.value)
        task.title = title
        task.prompt = prompt
        task.updated_at = _now()
        await kv.put(backlog_id, task.model_dump_json().encode())
        return task

    async def fail_dependents(self, failed_id: str) -> list[str]:
        """Cascade-fail every planned task that (transitively) depends on a
        terminally failed task.

        A dependent whose dep can never reach ``done`` would deadlock
        ``next_claimable`` forever. Claimed dependents are left alone: they
        are in flight and will terminate (and cascade) on their own.
        Cascade-failed tasks keep their attempts (they never ran).
        """
        tasks = await self.list()
        by_id = {t.id: t for t in tasks}
        failed = {failed_id}
        cascaded: list[str] = []
        changed = True
        while changed:
            changed = False
            for task in tasks:
                if task.id in failed or task.status != "planned":
                    continue
                if any(dep in failed for dep in task.deps):
                    task.status = BACKLOG_FAILED
                    task.updated_at = _now()
                    failed.add(task.id)
                    cascaded.append(task.id)
                    changed = True
        for task_id in cascaded:
            kv = await self._ensure_kv()
            await kv.put(task_id, by_id[task_id].model_dump_json().encode())
        return cascaded

    async def _find_claimable_candidate(
        self,
        dep_checker: Callable[[str], Awaitable[bool]] | None = None,
    ) -> BacklogTask | None:
        """First claimable task WITHOUT claiming it (for gate inspection).

        Cleanup tasks sort first (drain priority): the branch-cap gate must be
        able to see and claim a cleanup task even when the cap is reached, so
        the drain is never blocked behind regular work. Relative order within
        each group is preserved.
        """
        tasks = await self.list()
        tasks = [t for t in tasks if t.cleanup] + [t for t in tasks if not t.cleanup]
        done_ids = {t.id for t in tasks if t.status == BACKLOG_DONE}

        async def satisfied(dep: str) -> bool:
            if dep in done_ids:
                return True
            if dep.startswith("b-"):
                # Backlog id that is not done (planned/claimed/failed/unknown):
                # stays blocked -- the checker is for mesh task ids only.
                return False
            if dep_checker is not None:
                return bool(await dep_checker(dep))
            return False

        for task in tasks:
            if task.status == BACKLOG_STALLED and task.mesh_task_id:
                pass  # re-watch candidate: claim() enforces the mesh-id rule
            elif task.status != "planned" and not (
                task.status == "claimed" and _is_stale_claimed(task)
            ):
                continue
            deps_ok = True
            for dep in task.deps:
                if not await satisfied(dep):
                    deps_ok = False
                    break
            if not deps_ok:
                continue
            return task
        return None

    async def peek_next_claimable(
        self,
        dep_checker: Callable[[str], Awaitable[bool]] | None = None,
    ) -> BacklogTask | None:
        """Next claimable task without claiming — used by the branch-cap gate
        to decide whether the next work is a cleanup drain (allowed at cap) or
        regular work (blocked at cap). Does NOT mutate claim state.
        """
        return await self._find_claimable_candidate(dep_checker)

    async def next_claimable(
        self,
        claimant: str,
        dep_checker: Callable[[str], Awaitable[bool]] | None = None,
    ) -> BacklogTask | None:
        """First planned task whose deps are all satisfied; claims it atomically.

        A dep is satisfied when it is a done backlog entry, or when the
        optional ``dep_checker`` accepts it (used by the driver to resolve
        deps that reference mesh task ids; see
        docs/roadmap.md). Cleanup tasks are preferred (drain priority).
        """
        candidate = await self._find_claimable_candidate(dep_checker)
        if candidate is None:
            return None
        return await self.claim(candidate.id, claimant)


def should_strong_retry(task: BacklogTask, strong_node: str) -> bool:
    """True when a terminally failed task deserves one strong-node retry.

    A task is terminal when its attempts are exhausted (status stays
    "failed"); only then, only when a strong node is configured, and only
    once per task (strong_retry flag guards against loops).
    """
    return (
        task.status == "failed"
        and task.attempts >= MAX_ATTEMPTS
        and not task.strong_retry
        and bool(strong_node)
    )


def make_strong_retry(task: BacklogTask, strong_node: str) -> BacklogTask:
    """Build the one-shot strong-node retry for a terminally failed task."""
    return BacklogTask(
        title=f"[strong-retry] {task.title}",
        prompt=task.prompt,
        plan_id=task.plan_id,
        deps=list(task.deps),
        strong_retry=True,
        prefer_node=strong_node,
        harness=task.harness,
    )

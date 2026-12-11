"""Durable task records (roadmap 15.4.3 slice 2): work survives a restart.

One-shot work vanishes when the process dies: a failed step simply stops.
This module persists task records (id, kind/payload, state, attempt count)
to a JSON file with the same locking/atomic-write convention as
data/experience-store.json, adds bounded retry with exponential backoff and
deterministically-seeded jitter, and classifies failures via
memnc.failclass.classify_exception so transient backend/network errors are
retried while permanent ones (bad request, auth, unsupported model) fail
fast with a recorded error reason.

Stdlib only; no NATS, no new dependencies.
"""

from __future__ import annotations

import fcntl
import json
import random
import time
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from .failclass import FailureClass, classify_exception
from .fsutil import atomic_write

# Task states (A2A-style lifecycle).
PENDING = "pending"
RUNNING = "running"
RETRYING = "retrying"
SUCCEEDED = "succeeded"
FAILED = "failed"
TERMINAL_STATES = frozenset({SUCCEEDED, FAILED})

DEFAULT_STORE_PATH = Path("data") / "durable-tasks.json"


@dataclass
class TaskRecord:
    """One durable unit of work. ``id`` is stable across restarts."""

    id: str
    kind: str = ""
    payload: dict[str, Any] = field(default_factory=dict)
    state: str = PENDING
    attempts: int = 0
    max_attempts: int = 3
    next_attempt_at: float = 0.0  # epoch seconds; 0 == eligible now
    last_error: str = ""
    last_error_class: str = ""
    created_at: float = field(default_factory=time.time)
    updated_at: float = field(default_factory=time.time)

    @property
    def terminal(self) -> bool:
        return self.state in TERMINAL_STATES

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> TaskRecord:
        known = {f for f in cls.__dataclass_fields__}  # type: ignore[attr-defined]
        return cls(**{k: v for k, v in data.items() if k in known})


@dataclass
class RetryPolicy:
    """Bounded retry: at most ``max_attempts`` attempts, exponential backoff
    ``base_delay * 2**(attempt-1)`` capped at ``max_delay``, plus a jitter
    fraction of the capped delay. ``seed`` makes jitter reproducible."""

    max_attempts: int = 3
    base_delay: float = 1.0
    max_delay: float = 60.0
    jitter: float = 0.1
    seed: int | None = None


def compute_backoff(
    attempt: int,
    base: float = 1.0,
    cap: float = 60.0,
    jitter: float = 0.1,
    seed: int | None = None,
) -> float:
    """Exponential backoff for the given 1-based attempt number, capped and
    optionally jittered. Jitter is uniform in [0, jitter * capped_delay] so
    the result never exceeds cap * (1 + jitter). With ``seed`` the sequence is
    deterministic (tests are reproducible)."""
    attempt = max(1, int(attempt))
    delay = min(base * (2 ** (attempt - 1)), cap)
    if jitter and jitter > 0:
        rng = random.Random(seed) if seed is not None else random.Random()
        delay += rng.uniform(0.0, jitter * delay)
    return delay


class TaskStore:
    """JSON-backed durable task store with the experience-store locking
    convention (advisory ``.lock`` file around load-modify-save) and atomic
    writes via fsutil.atomic_write (temp file + os.replace)."""

    def __init__(self, path: str | Path = DEFAULT_STORE_PATH) -> None:
        self.path = Path(path)

    @contextmanager
    def _locked(self) -> Iterator[None]:
        lock_path = self.path.with_name(self.path.name + ".lock")
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        with open(lock_path, "a", encoding="utf-8") as handle:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)

    def _read_all(self) -> dict[str, Any]:
        if not self.path.exists():
            return {}
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        return data if isinstance(data, dict) else {}

    def _write_all(self, records: dict[str, Any]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write(self.path, json.dumps(records, indent=2, sort_keys=True))

    def create(
        self,
        kind: str = "",
        payload: dict[str, Any] | None = None,
        max_attempts: int = 3,
        task_id: str | None = None,
    ) -> TaskRecord:
        with self._locked():
            records = self._read_all()
            record = TaskRecord(
                id=task_id or uuid.uuid4().hex,
                kind=kind,
                payload=dict(payload or {}),
                max_attempts=max_attempts,
            )
            records[record.id] = record.to_dict()
            self._write_all(records)
            return record

    def get(self, task_id: str) -> TaskRecord | None:
        data = self._read_all().get(task_id)
        return TaskRecord.from_dict(data) if data else None

    def list(self) -> list[TaskRecord]:
        return [
            TaskRecord.from_dict(data) for data in self._read_all().values()
        ]

    def update(self, task_id: str, **changes: Any) -> TaskRecord | None:
        """Merge ``changes`` into the stored record under the lock."""
        with self._locked():
            records = self._read_all()
            data = records.get(task_id)
            if data is None:
                return None
            data.update(changes)
            data["updated_at"] = time.time()
            records[task_id] = data
            self._write_all(records)
            return TaskRecord.from_dict(data)

    def delete(self, task_id: str) -> bool:
        with self._locked():
            records = self._read_all()
            if task_id not in records:
                return False
            del records[task_id]
            self._write_all(records)
            return True

    def recover_interrupted(self) -> list[TaskRecord]:
        """Requeue records left in 'running' after a restart: the process
        died mid-attempt, so the work goes back to 'pending'."""
        recovered: list[TaskRecord] = []
        with self._locked():
            records = self._read_all()
            for task_id, data in records.items():
                if data.get("state") == RUNNING:
                    data["state"] = PENDING
                    data["updated_at"] = time.time()
                    records[task_id] = data
                    recovered.append(TaskRecord.from_dict(data))
            if recovered:
                self._write_all(records)
        return recovered


def should_retry(record: TaskRecord, policy: RetryPolicy | None = None) -> bool:
    """True when the record has remaining retry budget and its last failure
    was classified retryable. Terminal failures and exhausted budgets return
    False — a permanent error (bad request, auth, unsupported model) must
    never be retried."""
    policy = policy or RetryPolicy(max_attempts=record.max_attempts)
    if record.terminal:
        return False
    if record.attempts >= policy.max_attempts:
        return False
    if not record.last_error_class:
        return True  # no recorded failure yet: fresh work is always runnable
    return _is_retryable_class(record.last_error_class)


_RETRYABLE_KINDS = frozenset(
    {
        "timeout",
        "server",
        "rate_limit",
        "cas_conflict",
        "invalid_output",
    }
)


def _is_retryable_class(kind: str) -> bool:
    return kind in _RETRYABLE_KINDS


def classify_failure_exception(exc: BaseException | str | None) -> FailureClass:
    """Convenience wrapper: classify an exception (or raw error string) with
    the error-aware failure classifier."""
    if isinstance(exc, str):
        exc = RuntimeError(exc)
    return classify_exception(exc)


def record_failure(
    record: TaskRecord,
    exc: BaseException | str | None,
    policy: RetryPolicy | None = None,
    now: float | None = None,
) -> TaskRecord:
    """Apply one failed attempt to *record*: increment the attempt count,
    classify the failure, and decide retry vs. fail-fast.

    Terminal failure -> state 'failed' immediately with last_error and
    last_error_class recorded, no further attempts scheduled. Retryable
    failure with budget left -> state 'retrying' with next_attempt_at set
    via compute_backoff. Retryable failure with no budget left -> 'failed'.
    Returns the updated record (does not touch the store)."""
    policy = policy or RetryPolicy(max_attempts=record.max_attempts)
    failure = classify_failure_exception(exc)
    record.attempts += 1
    record.last_error = failure.reason
    record.last_error_class = failure.kind
    now = time.time() if now is None else now
    if not failure.is_retryable or record.attempts >= policy.max_attempts:
        record.state = FAILED
        record.next_attempt_at = 0.0
    else:
        record.state = RETRYING
        record.next_attempt_at = now + compute_backoff(
            record.attempts,
            base=policy.base_delay,
            cap=policy.max_delay,
            jitter=policy.jitter,
            seed=policy.seed,
        )
    return record


def recover_interrupted(store: TaskStore) -> list[TaskRecord]:
    """Module-level convenience: requeue records left 'running' after a
    restart (delegates to TaskStore.recover_interrupted)."""
    return store.recover_interrupted()


def run_durable(
    store: TaskStore,
    task_id: str,
    work: Any,
    policy: RetryPolicy | None = None,
) -> TaskRecord:
    """Execute *work* for a durable task with bounded, error-aware retry.

    ``work`` is a callable taking the TaskRecord. On success the record moves
    to 'succeeded'; failures go through record_failure (retry with backoff or
    fail fast). The record is persisted at every state transition, so a crash
    mid-work leaves the task recoverable via recover_interrupted()."""
    record = store.get(task_id)
    if record is None:
        record = store.create(task_id=task_id)
    assert record is not None
    policy = policy or RetryPolicy(max_attempts=record.max_attempts)

    if record.state == RUNNING:
        # This process found the record mid-flight: either it crashed here or
        # another worker owns it. Requeue and let the next eligible run try.
        store.update(task_id, state=PENDING)
        record.state = PENDING
    if record.terminal:
        return record

    store.update(task_id, state=RUNNING, next_attempt_at=0.0)
    record.state = RUNNING
    try:
        result = work(record)
    except BaseException as exc:  # noqa: BLE001 — classifier decides
        record = record_failure(record, exc, policy)
        store.update(
            task_id,
            state=record.state,
            attempts=record.attempts,
            next_attempt_at=record.next_attempt_at,
            last_error=record.last_error,
            last_error_class=record.last_error_class,
        )
        return record
    else:
        del result
        store.update(task_id, state=SUCCEEDED)
        record.state = SUCCEEDED
        return record

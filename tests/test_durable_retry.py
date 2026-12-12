"""Durable retry behaviours (roadmap 15.4.3): transient errors retry within
budget, terminal errors fail fast with a recorded class, attempt state is
durable across restarts, backoff stays bounded, and requeueing is bounded."""

from __future__ import annotations

import pytest

from memnc.durable_tasks import (
    FAILED,
    PENDING,
    RETRYING,
    SUCCEEDED,
    RetryPolicy,
    TaskRecord,
    TaskStore,
    compute_backoff,
    record_failure,
    run_durable,
    should_retry,
)
from memnc.failclass import AUTH, SERVER, TIMEOUT, classify_exception


@pytest.fixture()
def store(tmp_path):
    return TaskStore(tmp_path / "durable-tasks.json")


def _policy(**kw):
    kw.setdefault("base_delay", 1.0)
    kw.setdefault("max_delay", 8.0)
    kw.setdefault("jitter", 0.0)
    kw.setdefault("seed", 7)
    return RetryPolicy(**kw)


# --- (a) transient error retries and succeeds within the attempt budget -----


@pytest.mark.parametrize(
    "msg,expected_class",
    [
        ("503 service unavailable", SERVER),
        ("read timed out", TIMEOUT),
        ("connection refused", SERVER),
    ],
)
def test_transient_error_retries_then_succeeds(store, msg, expected_class):
    rec = store.create(kind="work", max_attempts=3)
    policy = _policy(max_attempts=3)
    calls = {"n": 0}

    def flaky(record):
        calls["n"] += 1
        if calls["n"] < 3:
            raise RuntimeError(msg)

    for _ in range(2):
        result = run_durable(store, rec.id, flaky, policy)
        assert result.state == RETRYING
        assert result.last_error_class == expected_class
        assert should_retry(store.get(rec.id), policy)
        assert result.next_attempt_at > 0.0
    result = run_durable(store, rec.id, flaky, policy)
    assert result.state == SUCCEEDED
    assert calls["n"] == 3  # two failures + one success, all inside budget
    assert result.attempts == 2  # failures counted; success needs no attempt slot
    assert result.terminal


# --- (b) terminal error is not retried and records the error class ---------


@pytest.mark.parametrize(
    "msg,expected_class",
    [
        ("401 unauthorized: invalid api key", AUTH),
        ("400 bad request: payload too large", "bad_request"),
    ],
)
def test_terminal_error_not_retried(store, msg, expected_class):
    rec = store.create(kind="work", max_attempts=5)
    policy = _policy(max_attempts=5)
    calls = {"n": 0}

    def broken(record):
        calls["n"] += 1
        raise RuntimeError(msg)

    result = run_durable(store, rec.id, broken, policy)
    assert result.state == FAILED
    assert result.attempts == 1  # no retry happened
    assert result.last_error_class == expected_class
    assert result.next_attempt_at == 0.0  # nothing scheduled
    assert not should_retry(store.get(rec.id), policy)
    assert calls["n"] == 1
    # record_failure keeps the classification on the record
    rec2 = store.create(kind="work")
    record_failure(rec2, RuntimeError(msg))
    assert rec2.last_error_class == expected_class
    assert rec2.last_error == classify_exception(RuntimeError(msg)).reason


# --- (c) attempts and state are persisted and reloaded across a restart ----


def test_attempt_state_persisted_and_reloaded(store):
    rec = store.create(kind="work", max_attempts=4)
    policy = _policy(max_attempts=4)

    def flaky(record):
        raise RuntimeError("500 internal server error")

    run_durable(store, rec.id, flaky, policy)
    run_durable(store, rec.id, flaky, policy)

    # simulate a process restart: fresh store instance over the same path
    restarted = TaskStore(store.path)
    reloaded = restarted.get(rec.id)
    assert reloaded.attempts == 2
    assert reloaded.state == RETRYING
    assert reloaded.last_error_class == SERVER
    assert reloaded.next_attempt_at > 0.0

    # interrupted work is requeued, not lost, after a restart
    restarted.update(rec.id, state="running")
    recovered = TaskStore(store.path).recover_interrupted()
    assert [r.id for r in recovered] == [rec.id]
    after = TaskStore(store.path).get(rec.id)
    assert after.state == PENDING
    assert after.attempts == 2  # attempt history survives the restart

    # the retry continues from the persisted counter and succeeds
    def ok(record):
        return None

    result = run_durable(store, rec.id, ok, policy)
    assert result.state == SUCCEEDED


# --- (d) backoff delays stay within configured bounds -----------------------


def test_backoff_within_bounds_and_monotonic():
    base, cap = 2.0, 16.0
    delays = [
        compute_backoff(i, base=base, cap=cap, jitter=0.25, seed=i)
        for i in range(1, 8)
    ]
    assert all(base <= d <= cap * 1.25 for d in delays)  # jitter never exceeds cap
    assert delays[-1] >= cap  # reaches the cap even with jitter
    # without jitter: exactly exponential until the cap, never beyond, monotonic
    exact = [compute_backoff(i, base=base, cap=cap, jitter=0.0) for i in range(1, 8)]
    assert exact == [2.0, 4.0, 8.0, 16.0, 16.0, 16.0, 16.0]
    assert all(a <= b for a, b in zip(exact, exact[1:], strict=False))  # non-decreasing
    # scheduled retry windows respect the bounds too
    rec = TaskRecord(id="x")
    record_failure(rec, RuntimeError("503"), _policy(base_delay=1.0, max_delay=4.0, max_attempts=3), now=100.0)
    assert 1.0 <= rec.next_attempt_at - 100.0 <= 5.0  # base + jitter bound


# --- (e) no infinite requeue loop ------------------------------------------


def test_no_infinite_requeue_loop(store):
    rec = store.create(kind="work", max_attempts=3)
    policy = _policy(max_attempts=3)
    calls = {"n": 0}

    def always_fail(record):
        calls["n"] += 1
        raise RuntimeError("503 service unavailable")

    result = None
    for _ in range(10):  # far more runs than the budget
        result = run_durable(store, rec.id, always_fail, policy)
        if result.terminal:
            break
    assert result is not None and result.state == FAILED
    assert result.attempts == 3  # budget exhausted exactly once
    assert calls["n"] == 3  # work stopped being invoked
    assert not should_retry(store.get(rec.id), policy)
    # once terminal, run_durable is a no-op: no resurrection, no requeue
    again = run_durable(store, rec.id, always_fail, policy)
    assert again.state == FAILED
    assert again.attempts == 3
    assert calls["n"] == 3
    assert SUCCEEDED != store.get(rec.id).state

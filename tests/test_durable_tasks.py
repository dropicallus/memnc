"""Durable-task core (roadmap 15.4.3): persistence, bounded retry with
exponential backoff + jitter, and error-aware retry vs. fail-fast."""

from __future__ import annotations

import pytest

from memnc.durable_tasks import (
    FAILED,
    PENDING,
    RETRYING,
    RUNNING,
    SUCCEEDED,
    RetryPolicy,
    TaskRecord,
    TaskStore,
    classify_failure_exception,
    compute_backoff,
    run_durable,
    should_retry,
)
from memnc.failclass import (
    AUTH,
    BAD_REQUEST,
    MODEL_NOT_FOUND,
    SERVER,
    TIMEOUT,
    UNSUPPORTED_MODEL,
    FailureClass,
    classify_exception,
    classify_failure,
)


@pytest.fixture()
def store(tmp_path):
    return TaskStore(tmp_path / "durable-tasks.json")


class _Boom(Exception):
    pass


# --- (a) a record survives a simulated restart -----------------------------


def test_record_survives_restart(store):
    rec = store.create(kind="bench", payload={"q": "x"}, max_attempts=5)
    store.update(rec.id, state=RUNNING, attempts=2)
    reloaded = TaskStore(store.path).get(rec.id)  # fresh store instance
    assert reloaded is not None
    assert reloaded.state == RUNNING
    assert reloaded.attempts == 2
    assert reloaded.kind == "bench"
    assert reloaded.payload == {"q": "x"}


# --- (b) recover_interrupted requeues 'running' ----------------------------


def test_recover_interrupted(store):
    a = store.create(kind="a")
    b = store.create(kind="b")
    store.update(a.id, state=RUNNING)
    store.update(b.id, state=SUCCEEDED)
    recovered = TaskStore(store.path).recover_interrupted()
    assert [r.id for r in recovered] == [a.id]
    assert TaskStore(store.path).get(a.id).state == PENDING
    assert TaskStore(store.path).get(b.id).state == SUCCEEDED


# --- (c) backoff grows, stays under the cap, jitter bounded ----------------


def test_backoff_grows_under_cap():
    delays = [compute_backoff(i, base=1.0, cap=8.0, jitter=0.0) for i in (1, 2, 3, 4, 5)]
    assert delays == [1.0, 2.0, 4.0, 8.0, 8.0]


def test_jitter_bounded_and_seed_deterministic():
    a = [compute_backoff(2, base=1.0, cap=4.0, jitter=0.5, seed=7) for _ in range(3)]
    b = [compute_backoff(2, base=1.0, cap=4.0, jitter=0.5, seed=7) for _ in range(3)]
    assert a == b  # seeded jitter is reproducible
    assert all(2.0 <= v <= 3.0 for v in a)  # 2.0 + [0, 0.5*2.0]
    unseeded = {compute_backoff(2, jitter=0.5) for _ in range(20)}
    assert len(unseeded) > 1  # unseeded jitter varies


# --- (d) retryable failure retries up to max_attempts then fails -----------


def test_retryable_retries_then_fails(store):
    rec = store.create(kind="work")
    calls = {"n": 0}

    def work(record):
        calls["n"] += 1
        raise _Boom("503 service unavailable")

    policy = RetryPolicy(max_attempts=3, base_delay=0.0, jitter=0.0)
    for _ in range(2):
        rec = run_durable(store, rec.id, work, policy)
        assert rec.state == RETRYING
    rec = run_durable(store, rec.id, work, policy)
    assert calls["n"] == 3
    assert rec.attempts == 3
    assert rec.state == FAILED
    assert rec.last_error_class == SERVER


# --- (e) terminal failure fails on the first attempt -----------------------


@pytest.mark.parametrize(
    "msg,expected",
    [
        ("400 bad request: payload too large", BAD_REQUEST),
        ("401 unauthorized: invalid api key", AUTH),
        ("model not found: llama-99b", MODEL_NOT_FOUND),
        ("unsupported model for this endpoint", UNSUPPORTED_MODEL),
    ],
)
def test_terminal_fails_fast(store, msg, expected):
    rec = store.create(kind="work")

    def work(record):
        raise RuntimeError(msg)

    result = run_durable(store, rec.id, work, RetryPolicy(max_attempts=3))
    assert result.state == FAILED
    assert result.attempts == 1
    assert result.last_error_class == expected
    assert msg.split(":")[0] in result.last_error.lower()
    assert not should_retry(result)
    # no further attempts scheduled
    assert result.next_attempt_at == 0.0


# --- classification basics --------------------------------------------------


def test_classify_exception_shapes():
    assert classify_exception(RuntimeError("connection refused")).is_retryable
    assert classify_exception(TimeoutError("read timed out")).kind == TIMEOUT
    assert classify_exception(RuntimeError("429 too many requests")).is_retryable
    assert not classify_exception(ValueError("bad argument")).is_retryable
    assert isinstance(classify_exception(None), FailureClass)
    assert classify_failure_exception("401 unauthorized").kind == AUTH


def test_should_retry_predicate(store):
    rec = store.create()
    rec.attempts = 3
    rec.last_error_class = SERVER
    assert not should_retry(rec, RetryPolicy(max_attempts=3))
    rec.attempts = 1
    rec.last_error_class = AUTH
    assert not should_retry(rec, RetryPolicy(max_attempts=3))
    rec.last_error_class = SERVER
    assert should_retry(rec, RetryPolicy(max_attempts=3))


# --- (f) backwards-compat smoke test ---------------------------------------


def test_existing_api_still_works():
    assert classify_failure("read timed out") == TIMEOUT
    assert classify_failure(None) == "unknown"
    rec = TaskRecord(id="x")
    assert rec.state == PENDING
    assert rec.to_dict()["id"] == "x"
    assert TaskRecord.from_dict(rec.to_dict()) == rec

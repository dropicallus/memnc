"""Focused tests for the typed budget failure API in memnc.failclass."""

from __future__ import annotations

import pytest

from memnc import failclass as fc


@pytest.fixture(autouse=True)
def _reset_grants():
    fc._reset_extension_grants()
    yield
    fc._reset_extension_grants()


# --- classify_budget_failure ------------------------------------------------


def test_all_four_kinds_have_distinct_string_values():
    assert fc.TURN_LIMIT == "turn_limit"
    assert fc.STEP_LIMIT == "step_limit"
    assert fc.EMPTY_ANSWER == "empty_answer"
    assert fc.BUDGET_FAILURES == {fc.TURN_LIMIT, fc.STEP_LIMIT, fc.TIMEOUT, fc.EMPTY_ANSWER}
    assert len(fc.BUDGET_FAILURES) == 4


def test_timeout_reuses_existing_constant():
    # The budget TIMEOUT kind must be the exact same object/value as the
    # pre-existing TIMEOUT constant so old callers keep working.
    assert fc.TIMEOUT in fc.BUDGET_FAILURES
    assert fc.classify_budget_failure("worker timed out").kind == fc.TIMEOUT


@pytest.mark.parametrize(
    "text, kind, budget",
    [
        ("tool step limit reached", fc.STEP_LIMIT, "steps"),
        ("step limit (10) exceeded", fc.STEP_LIMIT, "steps"),
        ("turn limit exceeded", fc.TURN_LIMIT, "turns"),
        ("worker timed out", fc.TIMEOUT, "timeout"),
        ("empty answer from model", fc.EMPTY_ANSWER, "completion"),
    ],
)
def test_classify_budget_failure_strings(text, kind, budget):
    bf = fc.classify_budget_failure(text)
    assert bf is not None
    assert bf.kind == kind
    assert bf.budget_name == budget


def test_classify_budget_failure_parses_limit_numbers():
    bf = fc.classify_budget_failure("tool step limit (12) exceeded")
    assert bf.limit == 12


def test_classify_budget_failure_exception_input():
    class AgentLimitError(RuntimeError):
        pass

    bf = fc.classify_budget_failure(AgentLimitError("tool step limit (5) exceeded"))
    assert bf is not None
    assert bf.kind == fc.STEP_LIMIT
    assert bf.limit == 5


def test_classify_budget_failure_structured_attributes():
    class CustomError(Exception):
        def __init__(self):
            super().__init__("turn budget blown")
            self.kind = fc.TURN_LIMIT
            self.budget_name = "turns"
            self.limit = 3
            self.used = 3

    bf = fc.classify_budget_failure(CustomError())
    assert bf is not None
    assert bf.kind == fc.TURN_LIMIT
    assert bf.limit == 3
    assert bf.used == 3


def test_classify_budget_failure_none_for_non_budget_text():
    assert fc.classify_budget_failure("connection refused") is None
    assert fc.classify_budget_failure("401 unauthorized") is None
    assert fc.classify_budget_failure("") is None
    assert fc.classify_budget_failure(None) is None
    assert fc.classify_budget_failure(Exception("something else")) is None


def test_budget_failure_defaults():
    bf = fc.BudgetFailure(kind=fc.STEP_LIMIT)
    assert bf.budget_name == ""
    assert bf.limit is None
    assert bf.used is None
    assert bf.message == ""


# --- budget_extension -------------------------------------------------------


def test_extension_not_extensible_for_empty_answer():
    assert fc.budget_extension(fc.EMPTY_ANSWER, {"steps": 10}, 0) is None


def test_extension_granted_once_then_none():
    assert fc.budget_extension(fc.STEP_LIMIT, {"steps": 10}, 0) is not None
    assert fc.budget_extension(fc.STEP_LIMIT, {"steps": 10}, 0) is None


def test_extension_per_task_id():
    assert fc.budget_extension(fc.TURN_LIMIT, {"turns": 4}, 0, task_id="t-1") is not None
    # A different task still gets its own single extension.
    assert fc.budget_extension(fc.TURN_LIMIT, {"turns": 4}, 0, task_id="t-2") is not None
    # Same task again: already granted.
    assert fc.budget_extension(fc.TURN_LIMIT, {"turns": 4}, 0, task_id="t-1") is None


def test_extension_none_when_scaled_not_greater():
    # Factor <= 1 is not an extension.
    assert fc.budget_extension(fc.STEP_LIMIT, {"steps": 10}, 0, factor=1.0) is None
    # Ceiling already reached: scaled value would not exceed the limit.
    assert fc.budget_extension(fc.STEP_LIMIT, {"steps": 64}, 0) is None


def test_extension_bounded_factor_and_ceiling():
    ext = fc.budget_extension(fc.STEP_LIMIT, {"steps": 10}, 0, factor=2.0)
    assert ext is not None
    assert ext.old_limit == 10
    assert ext.new_limit == 20  # 10 * 2.0
    assert ext.factor == 2.0
    assert ext.kind == fc.STEP_LIMIT
    assert ext.budget_name == "steps"

    # Default factor is 1.5.
    fc._reset_extension_grants()
    ext = fc.budget_extension(fc.TURN_LIMIT, {"turns": 10}, 0, task_id="t")
    assert ext is not None
    assert ext.new_limit == 15

    # Absolute ceiling clamps the scaled value.
    fc._reset_extension_grants()
    ext = fc.budget_extension(fc.STEP_LIMIT, {"steps": 50}, 0, task_id="t")
    assert ext is not None
    assert ext.new_limit == fc.MAX_EXTENSION_CEILING["steps"]


def test_extension_none_without_budget_key():
    assert fc.budget_extension(fc.STEP_LIMIT, {}, 0) is None
    assert fc.budget_extension(fc.STEP_LIMIT, {"steps": 0}, 0) is None


# --- classify_exception regression + delegation ------------------------------


@pytest.mark.parametrize(
    "msg, kind",
    [
        ("401 unauthorized", fc.AUTH),
        ("403 forbidden", fc.AUTH),
        ("500 internal server error", fc.SERVER),
        ("connection refused", fc.SERVER),
        ("429 too many requests", fc.RATE_LIMIT),
        ("404 model not found", fc.MODEL_NOT_FOUND),
        ("cas conflict on revision", fc.CAS_CONFLICT),
        ("no json object found in reply", fc.INVALID_OUTPUT),
    ],
)
def test_classify_exception_unchanged(msg, kind):
    assert fc.classify_exception(Exception(msg)).kind == kind


def test_classify_exception_timeout_unchanged():
    result = fc.classify_exception(Exception("upstream timed out"))
    assert result.kind == fc.TIMEOUT
    assert result.is_retryable is True


def test_classify_exception_delegates_budget():
    result = fc.classify_exception(Exception("tool step limit (10) exceeded"))
    assert result.kind == fc.STEP_LIMIT
    assert result.is_retryable is True


def test_classify_exception_none():
    assert fc.classify_exception(None).kind == fc.UNKNOWN

"""Tests for the four typed budget failure kinds and the single bounded
budget extension (memnc.failclass)."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

# Prefer the in-repo sources over any stale installed memnc package so the
# file works both under pytest and when executed directly. If a stale copy
# was already imported (e.g. by conftest), drop it so the reload picks src.
_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

_stale = sys.modules.get("memnc.failclass")
if _stale is None or not hasattr(_stale, "TURN_LIMIT"):
    for _name in [n for n in sys.modules if n == "memnc" or n.startswith("memnc.")]:
        del sys.modules[_name]

from memnc import failclass as fc  # noqa: E402


@pytest.fixture(autouse=True)
def _reset_grants():
    fc._reset_extension_grants()
    yield
    fc._reset_extension_grants()


# --- (a) four distinct kinds -------------------------------------------------


@pytest.mark.parametrize(
    "text, expected_kind",
    [
        ("turn limit exceeded", fc.TURN_LIMIT),
        ("tool step limit (10) reached", fc.STEP_LIMIT),
        ("worker timed out", fc.TIMEOUT),
        ("empty answer from model", fc.EMPTY_ANSWER),
    ],
)
def test_each_marker_classifies_to_its_kind(text, expected_kind):
    bf = fc.classify_budget_failure(text)
    assert bf is not None
    assert bf.kind == expected_kind


def test_four_kinds_are_distinct():
    kinds = {
        fc.classify_budget_failure("turn limit exceeded").kind,
        fc.classify_budget_failure("tool step limit reached").kind,
        fc.classify_budget_failure("deadline exceeded").kind,
        fc.classify_budget_failure("empty_answer").kind,
    }
    assert kinds == {fc.TURN_LIMIT, fc.STEP_LIMIT, fc.TIMEOUT, fc.EMPTY_ANSWER}
    assert len(kinds) == 4
    assert kinds == fc.BUDGET_FAILURES


# --- (b) budget_extension: scaled, ceiling-clamped, once, extensible-only ----


def test_first_attempt_returns_scaled_budget():
    ext = fc.budget_extension(fc.STEP_LIMIT, {"steps": 10}, 0, factor=2.0)
    assert ext is not None
    assert ext.old_limit == 10
    assert ext.new_limit == 20  # 10 * 2.0, scaled up
    assert ext.new_limit > ext.old_limit
    assert ext.kind == fc.STEP_LIMIT
    assert ext.budget_name == "steps"


def test_extension_is_ceiling_clamped():
    # Absurd scale factor: result must be clamped to the absolute ceiling.
    ext = fc.budget_extension(
        fc.STEP_LIMIT, {"steps": 10}, 0, factor=1_000_000.0, task_id="clamp-1"
    )
    assert ext is not None
    assert ext.new_limit == fc.MAX_EXTENSION_CEILING["steps"]
    assert ext.new_limit <= fc.MAX_EXTENSION_CEILING["steps"]

    ext = fc.budget_extension(
        fc.TURN_LIMIT, {"turns": 10}, 0, factor=1000.0, task_id="clamp-2"
    )
    assert ext is not None
    assert ext.new_limit <= fc.MAX_EXTENSION_CEILING["turns"]

    ext = fc.budget_extension(
        fc.TIMEOUT, {"timeout": 100.0}, 0, factor=1000.0, task_id="clamp-3"
    )
    assert ext is not None
    assert ext.new_limit <= fc.MAX_EXTENSION_CEILING["timeout"]


def test_second_attempt_returns_none():
    profile = {"steps": 10}
    first = fc.budget_extension(fc.STEP_LIMIT, profile, 0, task_id="t-retry")
    assert first is not None
    second = fc.budget_extension(fc.STEP_LIMIT, profile, 1, task_id="t-retry")
    assert second is None


def test_non_extensible_kind_returns_none():
    # EMPTY_ANSWER is not in EXTENSIBLE_BUDGETS.
    assert fc.EMPTY_ANSWER not in fc.EXTENSIBLE_BUDGETS
    assert fc.budget_extension(fc.EMPTY_ANSWER, {"completion": 10}, 0) is None


# --- (c) retried task record carries the extension once ----------------------


def test_retried_record_carries_extension_exactly_once():
    # Model a durable task record: each retry may attach at most one bounded
    # extension; the second retry must not attach another.
    record = {"task_id": "task-1", "attempts": 0, "extension": None}
    profile = {"turns": 4}

    def retry(record: dict) -> dict:
        record["attempts"] += 1
        ext = fc.budget_extension(
            fc.TURN_LIMIT, profile, record["attempts"], task_id=record["task_id"]
        )
        if ext is not None:
            record["extension"] = ext
        return record

    retry(record)
    assert record["attempts"] == 1
    first_ext = record["extension"]
    assert isinstance(first_ext, fc.BudgetExtension)
    assert first_ext.old_limit == 4
    assert first_ext.new_limit > first_ext.old_limit

    retry(record)
    assert record["attempts"] == 2
    # The record keeps the first extension; no second one is granted.
    assert record["extension"] is first_ext
    assert fc.budget_extension(
        fc.TURN_LIMIT, profile, 2, task_id=record["task_id"]
    ) is None

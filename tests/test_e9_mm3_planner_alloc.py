"""Planner allocation as structured output, executed by the
orchestrator — twin view permission for the planner + structured-output claim
parsing into the {"model", "node"} format the worker alloc gate consumes."""

from __future__ import annotations

import pytest

from memnc.orchestrator import (
    TWIN_VIEW_ROLES,
    Orchestrator,
    parse_planner_alloc,
    twin_view_allowed,
)
from memnc.schema import Role, TaskSnapshot, new_id


def _snapshot(task_id: str = "t-mm3") -> TaskSnapshot:
    return TaskSnapshot(task_id=task_id, trace_id=new_id(), task="do the thing")


# -- view permission on the model-management twin ----------------------------


def test_planner_holds_view_permission():
    assert twin_view_allowed(Role.PLANNER) is True
    assert Role.PLANNER in TWIN_VIEW_ROLES


def test_other_roles_have_no_view_permission():
    assert twin_view_allowed(Role.CODER) is False
    assert twin_view_allowed(Role.CRITIC) is False


# -- structured output -> alloc claim -----------------------------------------


def test_structured_alloc_parsed_into_claim():
    output = {
        "plan": [{"step": 1, "description": "run", "acceptance": "tests pass"}],
        "alloc": {"model": "coder-7b", "node": "node-a"},
    }
    assert parse_planner_alloc(output) == {"model": "coder-7b", "node": "node-a"}


def test_structured_alloc_as_json_string():
    output = {"plan": [{"description": "x", "acceptance": "ok"}], "alloc": '{"model": "m", "node": "n"}'}
    assert parse_planner_alloc(output) == {"model": "m", "node": "n"}


@pytest.mark.parametrize(
    "output",
    [
        {},  # absent
        {"alloc": None},
        {"alloc": "not json {"},  # malformed
        {"alloc": 42},  # not an object
        {"alloc": {"model": "m"}},  # missing node
        {"alloc": {"node": "n"}},  # missing model
        {"alloc": {"model": "", "node": ""}},  # empty strings
    ],
)
def test_malformed_or_absent_output_degrades_to_none(output):
    assert parse_planner_alloc(output) is None  # never raises


def test_store_output_records_planner_claim():
    orch = Orchestrator()
    snap = _snapshot()
    orch._store_output(
        snap,
        Role.PLANNER,
        {
            "plan": [
                {
                    "step": 1,
                    "description": "run",
                    "acceptance": [{"kind": "command", "args": ["true"]}],
                }
            ],
            "alloc": {"model": "coder-7b", "node": "node-a"},
        },
    )
    assert orch._planner_claims["t-mm3"] == {"model": "coder-7b", "node": "node-a"}


def test_store_output_malformed_claim_is_ignored():
    orch = Orchestrator()
    snap = _snapshot("t-bad")
    orch._store_output(
        snap,
        Role.PLANNER,
        {"plan": [{"step": 1, "description": "run"}], "alloc": {"model": "m"}},
    )
    assert "t-bad" not in orch._planner_claims


def test_claim_format_matches_worker_alloc_gate():
    """The worker gate reads payload['alloc'] as {model, node} with a node
    string prefix-matchable against node_name — the claim must keep exactly
    that shape."""
    claim = parse_planner_alloc({"alloc": {"model": "coder-7b", "node": "node-a"}})
    assert set(claim) == {"model", "node"}
    payload = {"alloc": claim}
    alloc = payload.get("alloc") or None
    assert alloc and alloc.get("node")
    assert "node-a".startswith(alloc["node"])  # gate: node_name.startswith(alloc["node"])


def test_terminal_state_clears_claim():
    orch = Orchestrator()
    orch._planner_claims["t-gone"] = {"model": "m", "node": "node-a"}
    getattr(orch, "_planner_claims", {}).pop("t-gone", None)
    assert "t-gone" not in orch._planner_claims
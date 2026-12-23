"""Unit tests for memnc.behavior.behavior_digest (pure, no LLM/network)."""

from __future__ import annotations

import json
from dataclasses import dataclass, field

import pytest

from memnc.behavior import behavior_digest, is_solved, issue_class


@dataclass
class Row:
    """Attribute-style RunResult-shaped record for tests."""

    arm: str = "A"
    prompt_version: str = "v1"
    llm_calls: int = 0
    revisions: int = 0
    tokens_in: int = 0
    tokens_out: int = 0
    output_files: int = 0
    issues: list = field(default_factory=list)
    tier: str = "1"
    error: str = ""
    # Explicit flags default to None so the derived logic applies.
    success: bool | None = None
    solved: bool | None = None
    pass_: bool | None = field(default=None, repr=False)

    def __post_init__(self):
        if self.pass_ is not None:
            # emulate a record that carries a `pass` attribute
            self.__dict__["pass"] = self.pass_


def test_empty_rows_is_json_serializable():
    out = behavior_digest([])
    assert out == {
        "groups": {},
        "totals": {
            "groups": 0,
            "tasks": 0,
            "median_llm_calls": 0.0,
            "median_revisions": 0.0,
            "solved": 0,
            "solved_tokens": 0,
            "issue_classes": {},
            "solved_by_tier": {},
        },
    }
    json.dumps(out)  # must not raise


def test_medians_per_group_even_and_odd():
    rows = [
        {"arm": "A", "prompt_version": "v1", "llm_calls": 2, "revisions": 1,
         "output_files": 1, "issues": [], "tokens_in": 10, "tokens_out": 5,
         "tier": "1"},
        {"arm": "A", "prompt_version": "v1", "llm_calls": 4, "revisions": 3,
         "output_files": 1, "issues": [], "tokens_in": 1, "tokens_out": 1,
         "tier": "1"},
        {"arm": "A", "prompt_version": "v2", "llm_calls": 7, "revisions": 9,
         "output_files": 0, "issues": ["missing output"], "tier": "2"},
    ]
    out = behavior_digest(rows)
    a_v1 = out["groups"]["A|v1"]
    # even count -> average of the two middles
    assert a_v1["median_llm_calls"] == 3.0
    assert a_v1["median_revisions"] == 2.0
    a_v2 = out["groups"]["A|v2"]
    # odd count -> exact middle value
    assert a_v2["median_llm_calls"] == 7.0
    assert a_v2["median_revisions"] == 9.0
    assert out["totals"]["groups"] == 2
    assert out["totals"]["tasks"] == 3


def test_tokens_summed_only_over_solved_tasks():
    rows = [
        # solved: no issues, output produced
        {"arm": "A", "prompt_version": "v1", "tokens_in": 100, "tokens_out": 50,
         "output_files": 2, "issues": [], "tier": "1"},
        # unsolved: has issues
        {"arm": "A", "prompt_version": "v1", "tokens_in": 999, "tokens_out": 999,
         "output_files": 2, "issues": ["timeout waiting for worker"],
         "tier": "1"},
        # unsolved: no output files
        {"arm": "A", "prompt_version": "v1", "tokens_in": 500, "tokens_out": 500,
         "output_files": 0, "issues": [], "tier": "1"},
    ]
    group = behavior_digest(rows)["groups"]["A|v1"]
    assert group["solved_tokens"] == 150
    assert group["solved"] == 1


def test_issue_class_histogram_first_token():
    rows = [
        {"arm": "A", "prompt_version": "v1",
         "issues": ["Missing output file: sol_x.py", "missing checker script",
                    "timeout: worker never replied"],
         "output_files": 0, "tier": "1"},
        {"arm": "A", "prompt_version": "v1",
         "issues": ["no workspace"], "output_files": 0, "tier": "1"},
    ]
    group = behavior_digest(rows)["groups"]["A|v1"]
    assert group["issue_classes"] == {
        "missing": 2,
        "no": 1,
        "timeout": 1,
    }
    assert issue_class("  Timeout: something") == "timeout"
    assert issue_class("") == "unknown"


def test_solved_count_per_tier():
    rows = [
        {"arm": "A", "prompt_version": "v1", "output_files": 1, "issues": [],
         "tier": "1"},
        {"arm": "A", "prompt_version": "v1", "output_files": 1, "issues": [],
         "tier": "1"},
        {"arm": "A", "prompt_version": "v1", "output_files": 1, "issues": [],
         "tier": "2"},
        {"arm": "A", "prompt_version": "v1", "output_files": 0,
         "issues": ["missing output"], "tier": "2"},
    ]
    group = behavior_digest(rows)["groups"]["A|v1"]
    assert group["solved_by_tier"] == {"1": 2, "2": 1}
    assert group["solved"] == 3


def test_json_round_trip():
    rows = [
        {"arm": "A", "prompt_version": "v1", "llm_calls": 3, "revisions": 1,
         "tokens_in": 10, "tokens_out": 4, "output_files": 1, "issues": [],
         "tier": "1"},
        {"arm": "B", "prompt_version": "v2", "llm_calls": 8, "revisions": 5,
         "tokens_in": 20, "tokens_out": 8, "output_files": 0,
         "issues": ["crash: exit code 1"], "tier": "3"},
    ]
    out = behavior_digest(rows)
    assert json.loads(json.dumps(out)) == out


def test_attribute_objects_match_dicts():
    dict_rows = [
        {"arm": "A", "prompt_version": "v1", "llm_calls": 2, "revisions": 1,
         "tokens_in": 10, "tokens_out": 5, "output_files": 1, "issues": [],
         "tier": "1"},
        {"arm": "A", "prompt_version": "v1", "llm_calls": 4, "revisions": 3,
         "tokens_in": 1, "tokens_out": 1, "output_files": 0,
         "issues": ["missing output"], "tier": "1"},
    ]
    obj_rows = [Row(arm="A", prompt_version="v1", llm_calls=2, revisions=1,
                    tokens_in=10, tokens_out=5, output_files=1, tier="1"),
                Row(arm="A", prompt_version="v1", llm_calls=4, revisions=3,
                    tokens_in=1, tokens_out=1, output_files=0,
                    issues=["missing output"], tier="1")]
    assert behavior_digest(obj_rows) == behavior_digest(dict_rows)


def test_explicit_success_flag_wins():
    row = {"arm": "A", "prompt_version": "v1", "success": True,
           "output_files": 0, "issues": ["weird"], "tokens_in": 3,
           "tokens_out": 4, "tier": "1"}
    assert is_solved(row)
    group = behavior_digest([row])["groups"]["A|v1"]
    assert group["solved"] == 1
    assert group["solved_tokens"] == 7


@pytest.mark.parametrize("row,expected", [
    ({"output_files": 1, "issues": []}, True),
    ({"output_files": 0, "issues": []}, False),
    ({"output_files": 1, "issues": ["x"]}, False),
    ({"output_files": ["a.py"], "issues": []}, True),
    ({"output_files": 1, "issues": [], "error": "boom"}, False),
])
def test_is_solved_conventions(row, expected):
    assert is_solved(row) is expected

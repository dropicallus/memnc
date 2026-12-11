"""T4.4: blinded critic JSON gate — repair retry, blinding, duplicate-diff escalation."""

from __future__ import annotations

import json

import pytest

from memnc.critic_gate import (
    IDENTITY_FIELDS,
    CriticGate,
    CriticGateError,
    build_blinded_critic_prompt,
    get_verdict,
    parse_verdict,
)

TASK = "Add a rate limit to the export endpoint."
DIFF = "--- a/export.py\n+++ b/export.py\n@@ -1,2 +1,3 @@\n+LIMIT = 10\n"
EVIDENCE = "pytest tests/ -q -> 42 passed"
GOOD = json.dumps({"verdict": "approve", "defects": [], "reason": "small, safe change"})


class FakeCritic:
    """Critic stand-in: records prompts, replays canned responses."""

    def __init__(self, *responses: str):
        self.responses = list(responses)
        self.prompts: list[str] = []

    def __call__(self, prompt: str) -> str:
        self.prompts.append(prompt)
        return self.responses.pop(0) if self.responses else ""


# --- (a) valid JSON verdicts parse and validate for each verdict value ---


@pytest.mark.parametrize("verdict", ["approve", "revise", "reject"])
def test_valid_json_verdicts_parse_for_every_value(verdict):
    text = json.dumps({"verdict": verdict, "defects": ["naming"]})
    parsed = parse_verdict(text)
    assert parsed["verdict"] == verdict
    assert parsed["defects"] == ["naming"]


def test_valid_json_verdict_passes_without_retry():
    critic = FakeCritic(GOOD)
    gate = CriticGate(critic)

    outcome = gate.review(TASK, DIFF)

    assert outcome.status == "pass"
    assert outcome.verdict["verdict"] == "approve"
    assert outcome.retries == 0
    assert len(critic.prompts) == 1  # no repair turn


def test_fenced_json_is_tolerated():
    parsed = parse_verdict("```json\n" + GOOD + "\n```")
    assert parsed["verdict"] == "approve"


# --- (b) prose / non-JSON output fails the strict schema ----------------


def test_prose_wrapped_output_fails_parse():
    with pytest.raises(CriticGateError):
        parse_verdict("Sure, I approve: " + GOOD)
    with pytest.raises(CriticGateError):
        parse_verdict(GOOD + "\n\nThat's my final answer.")


@pytest.mark.parametrize(
    "bad",
    [
        "[1, 2, 3]",  # not an object
        "{ not json",  # not JSON at all
        json.dumps({"verdict": "maybe", "defects": []}),  # bad verdict value
        json.dumps({"verdict": "approve"}),  # missing defects list
        json.dumps({"verdict": "approve", "defects": "none"}),  # defects not a list
    ],
)
def test_schema_violations_fail_parse(bad):
    with pytest.raises(CriticGateError):
        parse_verdict(bad)


# --- (c) get_verdict: one repair retry, then a hard gate failure ---------


def test_get_verdict_returns_on_first_valid_reply():
    critic = FakeCritic(GOOD)
    verdict = get_verdict(critic, TASK, DIFF, EVIDENCE)
    assert verdict["verdict"] == "approve"
    assert len(critic.prompts) == 1


def test_get_verdict_retries_exactly_once_then_raises():
    critic = FakeCritic("sure, looks fine", "still prose")
    with pytest.raises(CriticGateError):
        get_verdict(critic, TASK, DIFF)
    assert len(critic.prompts) == 2  # original + one repair, never a third
    assert "not valid JSON" in critic.prompts[1]


def test_get_verdict_passes_after_repair_retry():
    critic = FakeCritic("sure, looks fine to me", GOOD)
    verdict = get_verdict(critic, TASK, DIFF)
    assert verdict["verdict"] == "approve"
    assert len(critic.prompts) == 2


# --- (d) the blinded prompt carries no coder identity --------------------


def test_blinded_prompt_contains_no_coder_identity_fields():
    prompt = build_blinded_critic_prompt(TASK, DIFF, EVIDENCE)
    lowered = prompt.lower()
    for field in IDENTITY_FIELDS:
        assert field not in lowered, f"identity field {field!r} leaked into prompt"
    # task, diff and evidence survive; self-referential context does not
    assert TASK in prompt and DIFF in prompt and EVIDENCE in prompt
    assert "I previously suggested" not in prompt
    assert "as the coder I" not in prompt


def test_gate_prompt_hides_coder_model_and_node():
    critic = FakeCritic(GOOD)
    gate = CriticGate(critic)

    gate.review(TASK, DIFF)

    sent = critic.prompts[0]
    for marker in ("coder-llama", "worker-7", "node-eu-1", "Role.CODER"):
        assert marker not in sent


# --- (e) identical consecutive diffs escalate, not retry -----------------


def test_identical_consecutive_diff_escalates_via_ask_path():
    asks: list[str] = []
    critic = FakeCritic(GOOD, GOOD)
    gate = CriticGate(critic, ask=asks.append)

    first = gate.review(TASK, DIFF)
    assert first.status == "pass"

    second = gate.review(TASK, DIFF)  # same diff again

    assert second.status == "escalated"
    assert second.retries == 0  # escalation, never another retry
    assert "duplicate diff" in second.escalation
    assert asks == [second.escalation]
    assert len(critic.prompts) == 1  # the second review sent no prompt at all


def test_different_diff_still_gets_a_fresh_review():
    critic = FakeCritic(GOOD, GOOD)
    gate = CriticGate(critic)

    assert gate.review(TASK, DIFF).status == "pass"
    outcome = gate.review(TASK, DIFF + "+EXTRA = 1\n")

    assert outcome.status == "pass"
    assert len(critic.prompts) == 2


def test_malformed_json_gets_exactly_one_repair_retry_then_passes():
    critic = FakeCritic("sure, looks fine to me", GOOD)
    gate = CriticGate(critic)

    outcome = gate.review(TASK, DIFF)

    assert outcome.status == "pass"
    assert outcome.retries == 1
    assert len(critic.prompts) == 2


def test_second_malformed_response_escalates_after_one_retry():
    asks: list[str] = []
    critic = FakeCritic("not json", "still not json")
    gate = CriticGate(critic, ask=asks.append)

    outcome = gate.review(TASK, DIFF)

    assert outcome.status == "escalated"
    assert outcome.verdict is None
    assert outcome.retries == 1  # never a third attempt
    assert len(critic.prompts) == 2  # original + one repair, nothing more
    assert "malformed" in outcome.escalation
    assert asks == [outcome.escalation]

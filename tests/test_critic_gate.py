"""T4.4: blinded critic JSON gate — repair retry, blinding, duplicate-diff escalation."""

from __future__ import annotations

import json

import pytest

from memnc.critic_gate import (
    IDENTITY_FIELDS,
    CriticGate,
    CriticGateError,
    build_blinded_prompt,
    parse_verdict,
)

TASK = "Add a rate limit to the export endpoint."
DIFF = "--- a/export.py\n+++ b/export.py\n@@ -1,2 +1,3 @@\n+LIMIT = 10\n"
GOOD = json.dumps({"verdict": "approve", "reason": "small, safe change"})


class FakeCritic:
    """Critic stand-in: records prompts, replays canned responses."""

    def __init__(self, *responses: str):
        self.responses = list(responses)
        self.prompts: list[str] = []

    def __call__(self, prompt: str) -> str:
        self.prompts.append(prompt)
        return self.responses.pop(0) if self.responses else ""


# --- (a) a valid JSON verdict passes the gate ---------------------------


def test_valid_json_verdict_passes_without_retry():
    critic = FakeCritic(GOOD)
    gate = CriticGate(critic)

    outcome = gate.review(TASK, DIFF)

    assert outcome.status == "pass"
    assert outcome.verdict == {"verdict": "approve", "reason": "small, safe change"}
    assert outcome.retries == 0
    assert len(critic.prompts) == 1  # no repair turn


def test_parse_verdict_rejects_non_object_json():
    with pytest.raises(CriticGateError):
        parse_verdict("[1, 2, 3]")
    with pytest.raises(CriticGateError):
        parse_verdict("{ not json")


# --- (b) malformed JSON: one repair retry, then escalate ----------------


def test_malformed_json_gets_exactly_one_repair_retry_then_passes():
    critic = FakeCritic("sure, looks fine to me", GOOD)
    gate = CriticGate(critic)

    outcome = gate.review(TASK, DIFF)

    assert outcome.status == "pass"
    assert outcome.retries == 1
    assert len(critic.prompts) == 2
    assert "not valid JSON" in critic.prompts[1]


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
    assert asks == [outcome.escalation]  # ask/consult path, not a retry
    assert outcome.asks == asks


# --- (c) the blinded prompt carries no coder identity -------------------


def test_blinded_prompt_contains_no_coder_identity_fields():
    prompt = build_blinded_prompt(TASK, DIFF)
    lowered = prompt.lower()
    for field in IDENTITY_FIELDS:
        assert field not in lowered, f"identity field {field!r} leaked into prompt"
    assert TASK in prompt and DIFF in prompt  # the critic still sees the work


def test_gate_prompt_hides_coder_model_and_node():
    critic = FakeCritic(GOOD)
    gate = CriticGate(critic)

    gate.review(TASK, DIFF)

    # The gate never sees identity metadata, so none can leak into the prompt.
    sent = critic.prompts[0]
    for marker in ("coder-llama", "worker-7", "node-eu-1", "Role.CODER"):
        assert marker not in sent


# --- (d) identical consecutive diffs escalate, not retry ----------------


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

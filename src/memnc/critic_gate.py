"""T4.4: blinded critic JSON gate and duplicate-diff escalation.

The critic sees only the task text and the diff — never the coder's
identity (model name, agent id, node/host, worker role). A verdict must be
a single JSON object; malformed JSON earns exactly one repair retry, and a
second malformed response escalates instead of retrying again. An identical
consecutive diff never earns another retry either: it escalates through the
ask/consult path (M16 clarify), so a stuck coder cannot deadlock on the
critic.

Pure and offline: ``run`` delivers prompts to whatever backend the caller
wires in, ``ask`` is the escalation sink. No network access happens here.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass, field

# Identity fields that must never reach the blinded critic prompt.
IDENTITY_FIELDS = frozenset(
    {
        "coder",
        "coder_model",
        "agent_id",
        "agent",
        "node",
        "node_name",
        "host",
        "hostname",
        "worker",
        "worker_id",
        "role",
        "model",
    }
)


class CriticGateError(RuntimeError):
    """Raised when a critic response cannot be parsed as a verdict."""


def parse_verdict(text: str) -> dict:
    """Parse one critic verdict; anything but a JSON object is an error."""
    try:
        verdict = json.loads(text)
    except json.JSONDecodeError as exc:
        raise CriticGateError(f"critic verdict is not valid JSON: {exc}") from exc
    if not isinstance(verdict, dict):
        raise CriticGateError("critic verdict must be a JSON object")
    return verdict


def build_blinded_prompt(task: str, diff: str) -> str:
    """The only view the critic gets: task text + diff, no identity fields."""
    return (
        "You are a code review critic. Verdict the diff as a single JSON "
        'object {"verdict": "approve" | "reject", "reason": "..."}.\n\n'
        f"## Task\n{task}\n\n## Diff\n{diff}\n"
    )


def build_repair_prompt(bad_response: str) -> str:
    """The single repair turn: restate the format rule, nothing else."""
    return (
        "Your previous response was not valid JSON. Reply again with a "
        'single JSON object {"verdict": ..., "reason": ...} and nothing '
        f"else.\n\nPrevious response:\n{bad_response}"
    )


@dataclass
class GateOutcome:
    """Result of one gate review: pass with a verdict, or escalation."""

    status: str  # "pass" | "escalated"
    verdict: dict | None = None
    retries: int = 0
    escalation: str = ""
    asks: list[str] = field(default_factory=list)


class CriticGate:
    """JSON gate with one repair retry and duplicate-diff escalation.

    ``run`` sends a prompt to the critic and returns raw response text.
    ``ask`` is the ask/consult escalation path (M16 clarify); it receives
    the escalation reason and is never used for the repair retry. The gate
    remembers the last diff it saw so an identical consecutive diff
    escalates instead of burning another critic round.
    """

    def __init__(
        self,
        run: Callable[[str], str],
        ask: Callable[[str], None] | None = None,
    ):
        self._run = run
        self._ask = ask
        self._last_diff: str | None = None

    def review(self, task: str, diff: str) -> GateOutcome:
        if self._last_diff is not None and diff == self._last_diff:
            return self._escalate(
                "duplicate diff: the coder repeated the previous diff unchanged",
                retries=0,
            )
        self._last_diff = diff

        prompt = build_blinded_prompt(task, diff)
        raw = self._run(prompt)
        try:
            return GateOutcome(status="pass", verdict=parse_verdict(raw))
        except CriticGateError:
            pass

        # Exactly one repair retry, then escalate — never a third attempt.
        retries = 1
        try:
            verdict = parse_verdict(self._run(build_repair_prompt(raw)))
        except CriticGateError:
            return self._escalate(
                "critic verdict malformed after one repair retry",
                retries=retries,
            )
        return GateOutcome(status="pass", verdict=verdict, retries=retries)

    def _escalate(self, reason: str, retries: int) -> GateOutcome:
        outcome = GateOutcome(status="escalated", retries=retries, escalation=reason)
        if self._ask is not None:
            self._ask(reason)
            outcome.asks.append(reason)
        return outcome

"""T4.4: blinded critic JSON gate and duplicate-diff escalation.

The critic sees only the task text, the diff and verifiable evidence —
never the coder's identity (model name, agent id, node/host, worker role)
and never prior self-referential conversation context. A verdict must be a
single JSON object ``{"verdict": "approve"|"revise"|"reject", "defects":
[...]}``; malformed JSON earns exactly one repair retry, and a second
malformed response raises ``CriticGateError`` so the caller escalates
instead of silently accepting. An identical consecutive diff never earns
another retry either: it escalates through the ask/consult path (M16
clarify), so a stuck coder cannot deadlock on the critic.

Pure and offline: ``run`` delivers prompts to whatever backend the caller
wires in, ``ask`` is the escalation sink. No network access happens here.
"""

from __future__ import annotations

import json
import re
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

# The only verdict values the gate accepts.
VERDICTS = frozenset({"approve", "revise", "reject"})

REPAIR_INSTRUCTION = (
    "Your previous response was not valid JSON. Reply again with ONLY a "
    'single JSON object {"verdict": "approve" | "revise" | "reject", '
    '"defects": [...]} and nothing else — no prose.'
)

_FENCE_RE = re.compile(r"^```[a-zA-Z]*\n(.*)\n?```$", re.DOTALL)


class CriticGateError(RuntimeError):
    """Raised when a critic response cannot be parsed as a verdict."""


def build_blinded_critic_prompt(task: str, diff: str, evidence: str = "") -> str:
    """The only view the critic gets: task + diff + evidence.

    Coder/agent identity, model names, node/host names and any prior
    self-referential conversation context are stripped: the caller must
    pass only the task statement, the diff and verifiable evidence —
    nothing that reveals who wrote the code.
    """
    parts = [
        "You are a code review critic. Verdict the diff as a single JSON "
        'object {"verdict": "approve" | "revise" | "reject", "defects": '
        '[...]} and reply with nothing else — no prose.',
        f"## Task\n{task}",
        f"## Diff\n{diff}",
    ]
    if evidence:
        parts.append(f"## Evidence\n{evidence}")
    return "\n\n".join(parts)


# Backwards-compatible alias.
build_blinded_prompt = build_blinded_critic_prompt


def parse_verdict(text: str) -> dict:
    """Parse one critic verdict; anything but a bare JSON object is an error.

    Surrounding whitespace and one layer of code fences are tolerated;
    prose outside the JSON object is not. The schema is strict: top-level
    object, ``verdict`` in {approve, revise, reject}, ``defects`` a list.
    """
    stripped = text.strip()
    fenced = _FENCE_RE.match(stripped)
    if fenced:
        stripped = fenced.group(1).strip()
    try:
        verdict = json.loads(stripped)
    except json.JSONDecodeError as exc:
        raise CriticGateError(f"critic verdict is not valid JSON: {exc}") from exc
    if not isinstance(verdict, dict):
        raise CriticGateError("critic verdict must be a JSON object")
    if verdict.get("verdict") not in VERDICTS:
        raise CriticGateError(
            f"critic verdict {verdict.get('verdict')!r} not in {sorted(VERDICTS)}"
        )
    if not isinstance(verdict.get("defects"), list):
        raise CriticGateError("critic verdict must carry a 'defects' list")
    return verdict


def get_verdict(llm_call: Callable[[str], str], task: str, diff: str,
                evidence: str = "") -> dict:
    """Run one blinded critic round; exactly one repair retry, then fail.

    Returns the parsed verdict dict. Raises ``CriticGateError`` when the
    reply is still not valid JSON after the single repair retry — the
    caller must escalate, never treat the reply as an approval.
    """
    prompt = build_blinded_critic_prompt(task, diff, evidence)
    raw = llm_call(prompt)
    try:
        return parse_verdict(raw)
    except CriticGateError:
        pass
    # Exactly one repair retry, then a gate failure — never a third attempt.
    repair = llm_call(prompt + "\n\n" + build_repair_prompt(raw))
    try:
        return parse_verdict(repair)
    except CriticGateError as exc:
        raise CriticGateError(
            "critic gate failed: verdict not valid JSON after one repair retry"
        ) from exc


def build_repair_prompt(bad_response: str) -> str:
    """The single repair turn: restate the format rule, nothing else."""
    return (
        f"{REPAIR_INSTRUCTION}\n\nPrevious response:\n{bad_response}"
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

    def review(self, task: str, diff: str, evidence: str = "") -> GateOutcome:
        if self._last_diff is not None and diff == self._last_diff:
            return self._escalate(
                "duplicate diff: the coder repeated the previous diff unchanged",
                retries=0,
            )
        self._last_diff = diff

        prompt = build_blinded_critic_prompt(task, diff, evidence)
        raw = self._run(prompt)
        try:
            return GateOutcome(status="pass", verdict=parse_verdict(raw))
        except CriticGateError:
            pass

        # Exactly one repair retry, then escalate — never a third attempt.
        retries = 1
        try:
            verdict = parse_verdict(self._run(prompt + "\n\n" + build_repair_prompt(raw)))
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

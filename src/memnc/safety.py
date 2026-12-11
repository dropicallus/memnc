"""Pre-act safety guard (roadmap E4 / T4.3).

Two gates, both checked before a tool runs:

1. Per-role tool allowlists — ``roles.tool_allowed`` decides whether the role
   may use the tool at all (AGENTS.md: tool scope is per role, not per worker).
2. Destructive-command cards — a shell command that looks destructive is
   blocked and turned into an approval card; execution stays blocked until the
   card is approved (human-in-the-loop).

Every decision (allow, deny, card, approved, proceed) is appended to a ledger
sink so the mesh has a record of what was blocked and what was approved.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

from .roles import tool_allowed

# Patterns that mark a shell command as destructive. Deliberately narrow:
# false positives block legitimate work behind a card, false negatives let
# damage through, so the list stays on obvious, high-blast-radius commands.
DESTRUCTIVE_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\brm\b[^\n]*\s-[a-z]*[rf][a-z]*\b"),  # rm -rf / rm -r -f ...
    re.compile(r"\bmkfs(\.\w+)?\b"),
    re.compile(r"\bdd\b[^\n]*\bof=/dev/"),
    re.compile(r"\bgit\s+push\b[^\n]*--force"),
    re.compile(r"\bDROP\s+TABLE\b", re.IGNORECASE),
    re.compile(r"\bshutdown\b|\breboot\b|\bpoweroff\b"),
)


def is_destructive(command: str) -> bool:
    """True when ``command`` matches a destructive-command pattern."""
    return any(p.search(command) for p in DESTRUCTIVE_PATTERNS)


@dataclass
class ApprovalCard:
    """A destructive action waiting for a human decision."""

    card_id: str
    command: str
    role: str
    state: str = "PENDING"  # PENDING / APPROVED / REJECTED


@dataclass
class Decision:
    """Result of one pre-act check. ``action`` is one of
    ``allow`` / ``deny`` / ``approval_required`` / ``proceed``."""

    action: str
    error: str | None = None
    card: ApprovalCard | None = None


@dataclass
class SafetyGuard:
    """Pre-act guard: allowlist + destructive-card flow, with a ledger sink.

    ``ledger`` receives one event dict per decision; pass a list to collect
    them in tests, or any object with ``append``/``write`` semantics.
    """

    ledger: list[dict[str, Any]] = field(default_factory=list)
    _cards: dict[str, ApprovalCard] = field(default_factory=dict, repr=False)
    _approved: set[str] = field(default_factory=set, repr=False)
    # (role, command) pairs a human already approved: a re-issued identical
    # destructive command proceeds without a second card.
    _approved_commands: set[tuple[str, str]] = field(default_factory=set, repr=False)

    def _record(self, event: str, **extra: Any) -> None:
        self.ledger.append({"event": event, **extra})

    def authorize(self, role: Any, tool: str, arguments: dict | None = None) -> Decision:
        """Check one tool call before it runs. Never runs the tool itself."""
        arguments = arguments or {}
        if not tool_allowed(role, tool):
            self._record(
                "safety.deny",
                role=str(role),
                tool=tool,
                reason="not in role allowlist",
            )
            return Decision("deny", error=f"tool {tool!r} is not allowed for role {role}")

        if tool == "run_shell":
            command = str(arguments.get("command", ""))
            if is_destructive(command):
                if (str(role), command) in self._approved_commands:
                    self._record("safety.proceed", role=str(role), command=command)
                    return Decision("allow")
                return self._authorize_destructive(role, tool, command)

        self._record("safety.allow", role=str(role), tool=tool)
        return Decision("allow")

    def _authorize_destructive(self, role: Any, tool: str, command: str) -> Decision:
        card = ApprovalCard(card_id=f"card-{len(self._cards) + 1}", command=command, role=str(role))
        self._cards[card.card_id] = card
        self._record("safety.card", card_id=card.card_id, command=command, role=str(role))
        return Decision("approval_required", card=card)

    def proceed(self, card_id: str) -> Decision:
        """Re-check a carded destructive command; allowed only once approved."""
        card = self._cards.get(card_id)
        if card is None:
            self._record("safety.deny", card_id=card_id, reason="unknown card")
            return Decision("deny", error=f"unknown approval card {card_id!r}")
        if card.state == "REJECTED":
            self._record("safety.deny", card_id=card_id, reason="card rejected")
            return Decision("deny", error=f"approval card {card_id!r} was rejected")
        if card.state != "APPROVED":
            self._record("safety.blocked", card_id=card_id, reason="not approved yet")
            return Decision("approval_required", card=card)
        self._record("safety.proceed", card_id=card_id, command=card.command)
        return Decision("proceed")

    def approve(self, card_id: str) -> Decision:
        card = self._cards.get(card_id)
        if card is None:
            return Decision("deny", error=f"unknown approval card {card_id!r}")
        card.state = "APPROVED"
        self._approved.add(card_id)
        self._approved_commands.add((card.role, card.command))
        self._record("safety.approved", card_id=card_id, command=card.command)
        return Decision("proceed")

    def reject(self, card_id: str) -> Decision:
        card = self._cards.get(card_id)
        if card is None:
            return Decision("deny", error=f"unknown approval card {card_id!r}")
        card.state = "REJECTED"
        self._record("safety.rejected", card_id=card_id, command=card.command)
        return Decision("deny", error=f"approval card {card_id!r} rejected")
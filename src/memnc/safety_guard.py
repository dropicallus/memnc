"""Pre-act guard (roadmap E4 / T4.3): per-role tool allowlists + destructive cards.

Two gates, both checked BEFORE a tool or shell command runs:

1. Per-role tool allowlists. Loaded from the ``safety_guard`` config
   section (Settings.safety_guard["allowlists"]); when unconfigured, the
   built-in defaults apply: planner/critic get read-only tool sets, coder
   gets the write/exec set. Fail closed on unknown roles.

2. Destructive-command classifier. Shell commands that look destructive
   (rm -rf, mkfs, dd of=/dev/*, shutdown/reboot, git push --force,
   SQL DROP/TRUNCATE, writes/redirects into secrets/) are not blocked
   outright but turned into an approval card and parked for a human.

Decisions are ``allow`` / ``deny`` / ``require_approval``. Every decision
emits one ledger event (allow, deny, approval_requested, approved, denied)
to a sink: an in-memory list, a JSONL file path, or nothing. The module is
dependency-light and pure Python so it unit-tests without a running mesh.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

# -- decision vocabulary -----------------------------------------------------

ALLOW = "allow"
DENY = "deny"
REQUIRE_APPROVAL = "require_approval"

# -- per-role tool allowlists ------------------------------------------------

READ_ONLY_TOOLS = frozenset(
    {"read_file", "list_dir", "search_text", "run_status", "gpu_status",
     "inference_status", "daemon_status", "mesh_submit"}
)
WRITE_TOOLS = frozenset({"write_file", "edit_file", "run_shell", "patch_file"})

#: Built-in defaults: planner/critic are read-only, coder may write/exec.
DEFAULT_ALLOWLISTS: dict[str, frozenset[str]] = {
    "planner": READ_ONLY_TOOLS,
    "critic": READ_ONLY_TOOLS,
    "coder": READ_ONLY_TOOLS | WRITE_TOOLS,
}

#: Tool names treated as shell execution (their ``command`` argument is
#: classified as a potentially destructive shell command).
SHELL_TOOLS = frozenset({"run_shell", "shell", "bash", "exec", "zsh", "sh"})


def default_allowlists() -> dict[str, frozenset[str]]:
    """Copy of the built-in defaults (callers may mutate freely)."""
    return {role: frozenset(tools) for role, tools in DEFAULT_ALLOWLISTS.items()}


def load_allowlists(settings: Any = None) -> dict[str, frozenset[str]]:
    """Allowlists from the ``safety_guard`` config section, else defaults.

    Accepted shapes (merged over the defaults, role keys case-insensitive):
    ``{"allowlists": {"coder": ["write_file", ...]}}`` on any object with a
    ``safety_guard`` attribute (Settings), or the mapping itself.
    """
    allowlists = default_allowlists()
    section: Any = None
    if isinstance(settings, dict):
        section = settings.get("safety_guard", settings)
    elif settings is not None:
        section = getattr(settings, "safety_guard", None)
    if isinstance(section, dict):
        section = section.get("allowlists", section)
    if isinstance(section, dict):
        for role, tools in section.items():
            if isinstance(tools, (list, tuple, set, frozenset)):
                allowlists[str(role).lower()] = frozenset(str(t) for t in tools)
    return allowlists


# -- destructive-command classifier ------------------------------------------

#: (pattern, risk reason). Deliberately narrow: obvious, high-blast-radius
#: commands only — false positives park legitimate work behind a card.
DESTRUCTIVE_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\brm\b[^\n]*\s-[a-z]*[rf][a-z]*\b"), "rm with recursive/force flag"),
    (re.compile(r"\bmkfs(\.\w+)?\b"), "mkfs formats a filesystem"),
    (re.compile(r"\bdd\b[^\n]*\bof=/dev/"), "dd writes to a raw device"),
    (re.compile(r"\b(shutdown|reboot|poweroff|halt)\b"), "power-state command"),
    (re.compile(r"\bgit\s+push\b[^\n]*--force"), "git push --force rewrites remote history"),
    (re.compile(r"\bDROP\s+(TABLE|DATABASE|SCHEMA)\b", re.IGNORECASE), "SQL DROP removes data"),
    (re.compile(r"\bTRUNCATE\s+(TABLE\b)?", re.IGNORECASE), "SQL TRUNCATE removes data"),
    (re.compile(r"[>>]\s*[\"']?[\w./~-]*secrets/"), "redirect writes into secrets/"),
    (re.compile(r"\b(chmod|chown|mv|cp|tee)\b[^\n]*secrets/"), "write target under secrets/"),
)


def shell_command(arguments: dict[str, Any]) -> str:
    """The command string of a shell tool call.

    MCP schemas use ``cmd`` (memnc.run_shell); some callers/tests use
    ``command``. Accept both so the classifier never sees an empty string
    and silently allows a destructive call.
    """
    for key in ("cmd", "command"):
        value = arguments.get(key)
        if isinstance(value, str) and value.strip():
            return value
    return ""


def classify_destructive(command: str) -> str | None:
    """Return the risk reason when ``command`` looks destructive, else None."""
    for pattern, reason in DESTRUCTIVE_PATTERNS:
        if pattern.search(command):
            return reason
    return None


def is_destructive(command: str) -> bool:
    return classify_destructive(command) is not None


# -- decisions, cards, ledger -------------------------------------------------


@dataclass
class ApprovalCard:
    """A destructive action parked for a human decision."""

    card_id: str
    command: str
    role: str
    risk_reason: str
    state: str = "PENDING"  # PENDING / APPROVED / DENIED

    def payload(self) -> dict[str, Any]:
        return {
            "card_id": self.card_id,
            "command": self.command,
            "role": self.role,
            "risk_reason": self.risk_reason,
            "state": self.state,
        }


@dataclass
class Decision:
    """Result of one pre-act check: ``allow`` / ``deny`` / ``require_approval``."""

    action: str
    error: str | None = None
    card: ApprovalCard | None = None


class SafetyGuard:
    """Pre-act guard: allowlist gate + destructive-command card flow.

    ``ledger`` receives one event dict per decision: a list (in-memory /
    tests), a path-like (JSONL append), or None (no recording).
    """

    def __init__(self, settings: Any = None, ledger: Any = None):
        self.allowlists = load_allowlists(settings)
        self.ledger = ledger
        self._cards: dict[str, ApprovalCard] = {}
        self._approved: set[tuple[str, str]] = set()  # (role, command)

    # -- ledger ---------------------------------------------------------------

    def _record(self, event: str, **extra: Any) -> None:
        entry = {"ts": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
                 "event": event, **extra}
        if isinstance(self.ledger, list):
            self.ledger.append(entry)
        elif self.ledger is not None:
            path = Path(self.ledger)
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(entry) + "\n")

    # -- gates ------------------------------------------------------------------

    def _tool_allowed(self, role: str, tool: str) -> bool:
        role_s = str(role).lower()
        if role_s in ("", "none"):  # no role: read-only, as roles.tool_allowed(None)
            return tool in self.allowlists.get("planner", READ_ONLY_TOOLS)
        allowed = self.allowlists.get(role_s)
        if allowed is None:  # unknown role: fail closed
            return False
        return tool in allowed

    def check(self, role: Any, tool: str, arguments: dict | None = None) -> Decision:
        """Check one tool call before it runs. Never executes anything."""
        arguments = arguments or {}
        role_s = str(getattr(role, "value", role) or "").lower()

        if not self._tool_allowed(role_s, tool):
            self._record(DENY, role=role_s, tool=tool,
                         reason="tool not in role allowlist")
            return Decision(DENY, error=f"tool {tool!r} not allowed for role {role_s!r}")

        if tool in SHELL_TOOLS:
            command = shell_command(arguments)
            risk = classify_destructive(command)
            if risk:
                if (role_s, command) in self._approved:
                    self._record(ALLOW, role=role_s, tool=tool, command=command,
                                 note="previously approved")
                    return Decision(ALLOW)
                return self._require_approval(role_s, tool, command, risk)
        elif tool in ("write_file", "edit_file", "patch_file"):
            path = str(arguments.get("path", ""))
            if "secrets/" in path.replace("\\", "/"):
                self._record(DENY, role=role_s, tool=tool, path=path,
                             reason="write target under secrets/")
                return Decision(DENY, error=f"writes under secrets/ are blocked: {path}")

        self._record(ALLOW, role=role_s, tool=tool)
        return Decision(ALLOW)

    def _require_approval(self, role: str, tool: str, command: str, risk: str) -> Decision:
        card = ApprovalCard(card_id=f"card-{len(self._cards) + 1}",
                            command=command, role=role, risk_reason=risk)
        self._cards[card.card_id] = card
        self._record("approval_requested", role=role, tool=tool,
                     command=command, risk_reason=risk, card_id=card.card_id)
        return Decision(REQUIRE_APPROVAL, card=card)

    # -- human decision ----------------------------------------------------------

    def approve(self, card_id: str) -> Decision:
        """Human approved a card: the command may run; record ``approved``."""
        card = self._cards.get(card_id)
        if card is None:
            return Decision(DENY, error=f"unknown approval card {card_id!r}")
        card.state = "APPROVED"
        self._approved.add((card.role, card.command))
        self._record("approved", card_id=card_id, command=card.command, role=card.role)
        return Decision(ALLOW)

    def deny(self, card_id: str) -> Decision:
        """Human rejected a card: the command stays blocked; record ``denied``."""
        card = self._cards.get(card_id)
        if card is None:
            return Decision(DENY, error=f"unknown approval card {card_id!r}")
        card.state = "DENIED"
        self._record("denied", card_id=card_id, command=card.command, role=card.role)
        return Decision(DENY, error=f"approval card {card_id!r} denied by human")

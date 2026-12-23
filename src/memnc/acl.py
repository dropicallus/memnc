"""subject-carried identity, ACL gate and capability grants (pure logic).

Three ormica/Synadia-derived rules, implemented as NATS-free pure functions so
they are unit-testable without a broker:

* **Sender identity rides the subject** (Cotal/D4): a sender-carried subject is
  ``mesh.<space>.<mode>.<target>.<sender>``; the trailing token *is* the
  claimed identity.  A message claiming identity X on a subject ending in
  ``.Y`` is an impersonation attempt -> deny.
* **Capability gate (ormica permission chain)**: a node may only write to the
  capability registry if it holds a grant issued by the orchestrator (ROOT) or
  a ROOT-granted issuer (CHAIN).  Self-declared authority (AUTO) and *no
  grant* are denied — deny-by-default.
* **Pinned per-agent durable inbox**: the only work subject an agent may
  answer is ``mem.agent.<agent_id>.work`` (plus the anycast ``mem.agent.work``
  for anonymous pickup).  Nobody else's inbox is addressable for it.

Gate decisions are :class:`GateDecision` objects (allowed + machine-readable
reason) — never bare booleans, so denials are loggable/auditable.
"""

from __future__ import annotations

# Allow `python src/memnc/acl.py` smoke runs: make the package importable and
# enable relative imports when the module is executed as a script.
if __package__ in (None, ""):
    import sys
    from pathlib import Path

    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    __package__ = "memnc"

import fnmatch
import time
from collections.abc import Sequence
from dataclasses import dataclass

from .schema import CONTROL_CAPS, GrantLevel, GrantRecord, grant_has_cap

# Subject an agent may subscribe for direct (pinned) work delivery. The
# anycast subject stays open for anonymous pickup.
PINNED_INBOX = "mem.agent.{agent_id}.work"
ANYPAST_INBOX = "mem.agent.work"


@dataclass(frozen=True)
class GateDecision:
    """Result of a gate check — loggable, auditable, deny-by-default."""

    allowed: bool
    reason: str

    def __bool__(self) -> bool:  # convenience: `if not decision:`
        return self.allowed


ALLOW = GateDecision(allowed=True, reason="granted")


def _base_grant_check(
    grant: GrantRecord | None,
    agent_id: str,
    *,
    now: float | None = None,
) -> GateDecision | None:
    """Shared identity/expiry/AUTO/no-grant gate for registry and control.

    Returns a denial :class:`GateDecision`, or ``None`` when the base checks
    pass. Deny-by-default: no grant, a grant for a *different* agent
    (impersonation), AUTO (self-declared) authority, or an expired grant is
    rejected — that is the ormica permission chain: authority is *granted*,
    not claimed.
    """
    if grant is None:
        return GateDecision(False, "no grant on file (deny-by-default)")
    if grant.agent_id != agent_id:
        return GateDecision(
            False,
            f"grant is for {grant.agent_id!r}, not {agent_id!r} (impersonation?)",
        )
    if grant.level == GrantLevel.AUTO:
        return GateDecision(False, "AUTO self-declaration does not authorize this action")
    ts = time.time() if now is None else now
    if grant.expires_at > 0 and ts > grant.expires_at:
        return GateDecision(False, f"grant expired at {grant.expires_at:.0f}")
    return None


def check_registry_write(
    grant: GrantRecord | None,
    agent_id: str,
    *,
    now: float | None = None,
) -> GateDecision:
    """Can ``agent_id`` write/refresh its records in the registry KV?

    Delegates to the shared base check (no-grant / impersonation / AUTO /
    expiry denials); a passing ROOT or CHAIN grant authorizes registry writes.
    """
    denied = _base_grant_check(grant, agent_id, now=now)
    if denied is not None:
        return denied
    return GateDecision(True, f"{grant.level.value} grant by {grant.granted_by}")


def check_control(
    grant: GrantRecord | None,
    agent_id: str,
    action: str,
    *,
    now: float | None = None,
) -> GateDecision:
    """May ``agent_id`` perform control ``action``?

    Runs the shared base gate (no-grant / impersonation / AUTO / expiry),
    then requires the capability mapped from ``action`` via ``CONTROL_CAPS``
    and :func:`grant_has_cap`. Answering a parked task therefore no longer
    needs registry-write authority: an agent holding only ``task.answer``
    may answer, but not submit/cancel/shutdown. A CHAIN grant implies every
    capability, so no existing CHAIN holder loses access.
    """
    denied = _base_grant_check(grant, agent_id, now=now)
    if denied is not None:
        return denied
    capability = CONTROL_CAPS.get(action)
    if capability is None:
        return GateDecision(False, f"unknown control action {action!r}")
    if not grant_has_cap(grant, capability):
        return GateDecision(False, f"missing capability {capability}")
    return ALLOW


def check_grant_issuance(
    issuer: GrantRecord | None,
    *,
    now: float | None = None,
) -> GateDecision:
    """May ``issuer`` hand out grants to other agents?

    Only ROOT may issue grants (CHAIN is a leaf — it can write its own records
    but not mint further authority; that keeps the permission chain depth-1,
    matching the orchestrator as single trust anchor).
    """
    if issuer is None:
        return GateDecision(False, "issuer has no grant (deny-by-default)")
    if issuer.level != GrantLevel.ROOT:
        return GateDecision(False, f"{issuer.level.value} cannot issue grants")
    ts = time.time() if now is None else now
    if issuer.expires_at > 0 and ts > issuer.expires_at:
        return GateDecision(False, "issuer grant expired")
    return ALLOW


def check_sender(subject: str, claimed_sender: str) -> GateDecision:
    """Does a sender-carried subject match the claimed identity?

    ``mesh.<space>.<mode>.<target>.<sender>``: the trailing token must equal
    the claimed sender. Subjects that do not carry a sender token (the plain
    anonymous mesh subjects) are out of this check's scope and pass — wire
    policing for those happens at the NATS ACL level, not in the payload.
    """
    if not claimed_sender:
        return GateDecision(False, "empty claimed sender")
    parts = subject.split(".")
    if len(parts) < 5:
        return GateDecision(True, "subject carries no sender token (ACL-level policing)")
    trailing = parts[-1]
    if trailing == claimed_sender:
        return ALLOW
    return GateDecision(
        False,
        f"subject ends in {trailing!r} but claims sender {claimed_sender!r}",
    )


def matches_any(name: str, patterns: list[str]) -> bool:
    """True if ``name`` matches any glob ``pattern`` (``node-b-*`` style)."""
    return any(fnmatch.fnmatchcase(name, p.strip()) for p in patterns if p.strip())


def auto_grant_agents(subject_node: str, payload: dict, patterns: list[str]) -> list[str]:
    """Agent ids a heartbeat authorizes for a CHAIN grant (bootstrap).

    ``subject_node`` comes from the heartbeat subject (``mesh.node.<node>.
    heartbeat``), never from the payload. A node may only be granted agents
    named after itself, and a payload that declares another node is refused.
    Worker heartbeats carry ``{role}`` (agent id ``<node>-<role>``); adapter
    heartbeats carry ``{agent_id}`` and must start with ``<node>-``. Returns []
    when nothing matches.
    """
    if not patterns or not subject_node:
        return []
    declared = str(payload.get("node", ""))
    if declared and declared != subject_node:
        return []
    role = str(payload.get("role", ""))
    agent_id = str(payload.get("agent_id", ""))
    if role:
        candidate = f"{subject_node}-{role}"
    elif agent_id == subject_node or agent_id.startswith(f"{subject_node}-"):
        candidate = agent_id
    else:
        return []
    return [candidate] if matches_any(candidate, patterns) else []


def pinned_inbox(agent_id: str) -> str:
    """The one work subject pinned to ``agent_id`` (per-agent durable inbox)."""
    if "." in agent_id:
        raise ValueError(f"agent_id must not contain '.': {agent_id!r}")
    return PINNED_INBOX.format(agent_id=agent_id)


# -- per-node subject scopes (zero-trust publish gate) ---------------------
#
# Every roster node gets an *explicit* subject scope instead of wide stream
# grants (``$JS.>`` / ``$KV.*.>``). A message from node X may only touch
# subjects inside X's declared scope; out-of-scope publishes are denied and
# logged. Patterns are fnmatch-style (``*`` wildcards), with the NATS
# ``>``/``*`` token wildcards accepted and translated.


def _scope_glob(pattern: str) -> str:
    """Translate a NATS-style pattern to an fnmatch glob.

    ``node.a.>`` (NATS: everything below ``node.a``) becomes ``node.a.*``;
    a bare ``>`` becomes ``*``. ``*`` tokens pass through (fnmatch ``*``
    spans dots, which is the lenient direction for a scope check).
    """
    p = pattern.strip()
    if p == ">":
        return "*"
    if p.endswith(">.*"):
        p = p[:-2] + ".*"
    if p.endswith(">"):
        p = p[:-1] + "*"
    return p


def default_node_scopes(node_id: str) -> list[str]:
    """The explicit subject scope derived for ``node_id`` when it declares none.

    A node owns its own namespace (``node.<id>.*``), its node-level
    subjects (heartbeat/health), the command/result subjects addressed to
    it, plus the mesh-operational subjects any node legitimately publishes
    (task event fan-out, dead letter). This replaces wide stream grants
    with a concrete, auditable list.
    """
    return [
        f"node.{node_id}.>",        # the node's own namespace
        f"mesh.node.{node_id}.>",   # heartbeat / health for this node
        f"mesh.cmd.{node_id}.>",    # command subjects addressed to it
        f"mesh.res.{node_id}.>",    # result subjects originating from it
        f"mesh.task.submit.{node_id}",  # direct submission to this node
        "mesh.task.*.events",       # task event fan-out (bus emit_event)
        "mesh.dlq",                 # dead-letter queue
        "mesh.agent.*.cmd",         # role command dispatch
        "mesh.agent.*.result",      # role result delivery
    ]


@dataclass(frozen=True)
class SubjectScope:
    """One node's declared subject scope: its id plus allowed patterns."""

    node_id: str
    patterns: tuple[str, ...]

    def allows(self, subject: str) -> bool:
        return subject_in_scope(subject, list(self.patterns))


def subject_in_scope(subject: str, patterns: list[str]) -> bool:
    """True if ``subject`` matches any of the scope ``patterns``."""
    if not subject:
        return False
    return any(
        fnmatch.fnmatchcase(subject, _scope_glob(p)) for p in patterns if p.strip()
    )


def check_node_scope(
    node_id: str,
    subject: str,
    scopes: Sequence[str] | SubjectScope | None,
) -> GateDecision:
    """May ``node_id`` publish to ``subject``? Deny-by-default.

    ``scopes`` is the node's declared scope (pattern list or
    :class:`SubjectScope`). A node with no identity or no declared scope is
    denied — there is no implicit wide grant. Pass
    ``default_node_scopes(node_id)`` for nodes that declare nothing.
    """
    if not node_id:
        return GateDecision(False, "no node identity (deny-by-default)")
    if scopes is None:
        patterns: list[str] = []
    elif isinstance(scopes, SubjectScope):
        patterns = list(scopes.patterns)
    else:
        patterns = list(scopes)
    if not patterns:
        return GateDecision(
            False, f"node {node_id!r} has no declared subject scope (deny-by-default)"
        )
    if subject_in_scope(subject, patterns):
        return ALLOW
    return GateDecision(
        False,
        f"out-of-scope publish: node {node_id!r} may not touch subject {subject!r}",
    )

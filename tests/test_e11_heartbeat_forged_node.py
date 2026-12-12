"""T11.2 regression: a forged node in a heartbeat payload grants nothing.

The orchestrator derives the node id exclusively from the NATS reply subject
(``mesh.node.<node>.heartbeat``) and never from the payload body, and skips
grant bootstrapping entirely for nodes that carry a revocation tombstone.
Sync tests with ``asyncio.run`` (repo test style, no decorators), bus stub
pattern shared with test_heartbeat_regression.
"""

import asyncio
from types import SimpleNamespace

from memnc.config import Settings
from memnc.orchestrator import Orchestrator
from memnc.revocation import RevocationRecord
from memnc.schema import Envelope, Kind


def _orchestrator(revoked: str | None = None) -> tuple[Orchestrator, list]:
    """Orchestrator with a stub bus that records every issued grant.

    ``grant_nodes="*"`` so any agent id would match the pattern — the only
    thing standing between a heartbeat and a grant is the subject/payload
    node check under test.
    """
    bus = SimpleNamespace()
    issued: list[str] = []

    async def _revocation_of(node_id):
        if node_id == revoked:
            return RevocationRecord(node_id=node_id, reason="regression", by="ops")
        return None

    async def _grant_read(agent_id):
        return None  # nothing granted yet

    async def _issue_grant(agent_id, **kwargs):
        issued.append(agent_id)
        return SimpleNamespace(agent_id=agent_id)

    bus.revocation_of = _revocation_of
    bus.grant_read = _grant_read
    bus.issue_grant = _issue_grant

    settings = Settings(node_name="test-node", grant_nodes="*")
    return Orchestrator(settings=settings, bus=bus), issued


def _message(subject_node: str, payload: dict) -> SimpleNamespace:
    """A heartbeat envelope as delivered on ``mesh.node.<subject_node>.heartbeat``."""
    envelope = Envelope(
        task_id="hb-1",
        trace_id="tr-1",
        kind=Kind.HEARTBEAT,
        payload=payload,
    )
    return SimpleNamespace(
        data=envelope.model_dump_json().encode(),
        subject=f"mesh.node.{subject_node}.heartbeat",
    )


def test_forged_node_in_heartbeat_payload_grants_nothing():
    # Legitimate subject node, but the payload claims a different (forged)
    # node id. The node id comes exclusively from the subject, so the forged
    # declaration must not yield a grant for "node-evil-coder".
    orch, issued = _orchestrator()
    message = _message("node-good", {"node": "node-evil", "role": "coder"})
    asyncio.run(orch._on_heartbeat(message))
    assert issued == []
    assert "node-evil-coder" not in issued


def test_revoked_node_heartbeat_is_skipped():
    # The subject node carries a revocation tombstone: the heartbeat must be
    # skipped outright, no grants even though the payload is well-formed.
    orch, issued = _orchestrator(revoked="node-revoked")
    message = _message("node-revoked", {"role": "coder"})
    asyncio.run(orch._on_heartbeat(message))
    assert issued == []


def test_legitimate_node_heartbeat_still_grants():
    # Control: a well-formed heartbeat on its own node subject is granted
    # (agent id ``<subject-node>-<role>``), proving the skip logic is not a
    # blanket rejection.
    orch, issued = _orchestrator()
    message = _message("node-good", {"node": "node-good", "role": "coder"})
    asyncio.run(orch._on_heartbeat(message))
    assert issued == ["node-good-coder"]
"""Regression: trust credit on claim only for ids that hold a grant.

Covers the claim path's trust gate in ``Bus.try_claim``:

* a claimer whose ``grant_read`` returns a record earns trust credit,
* a self-asserted name with no grant earns nothing,
* a revoked claimer earns nothing (the claim gate denies it outright).

All stand-ins: no live NATS, no real KV — only the surfaces ``try_claim``
consults are wired (KV, revocation, grants, trust ledger).
"""

import asyncio

from memnc.bus import Bus
from memnc.revocation import RevocationRecord
from memnc.schema import GrantLevel, GrantRecord, TaskSnapshot, TaskState


class _Entry:
    def __init__(self, value: bytes, revision: int) -> None:
        self.value = value
        self.revision = revision


class _KV:
    def __init__(self, snapshot: TaskSnapshot) -> None:
        self.entry = _Entry(snapshot.model_dump_json().encode(), 1)

    async def get(self, key):
        return self.entry

    async def update(self, key, value, last):
        self.entry = _Entry(value, last + 1)


def _claimable() -> TaskSnapshot:
    return TaskSnapshot(
        task_id="t-claim", trace_id="tr", task="x", state=TaskState.RECEIVED, claimable=True
    )


def _bus(credits: list, *, granted: bool, revoked: bool = False, grant: GrantRecord | None = None) -> Bus:
    """Fake bus wiring only the surfaces ``try_claim`` consults."""
    bus = Bus.__new__(Bus)
    bus.kv = _KV(_claimable())

    async def _noop():
        return None

    async def _revocation_of(node_id):
        return RevocationRecord(node_id=node_id, reason="regression test") if revoked else None

    async def _grant_read(agent_id):
        if not granted:
            return None
        if grant is not None:
            return grant
        return GrantRecord(agent_id=agent_id, level=GrantLevel.CHAIN)

    async def _trust_credit(subject, rating, attribution=None):
        credits.append(subject)

    bus.ensure_trust = _noop  # type: ignore[method-assign]
    bus.ensure_grants = _noop  # type: ignore[method-assign]
    bus.revocation_of = _revocation_of  # type: ignore[method-assign]
    bus.grant_read = _grant_read  # type: ignore[method-assign]
    bus.trust_credit = _trust_credit  # type: ignore[method-assign]
    return bus


def test_claim_by_granted_id_earns_trust():
    credits: list = []
    claimed = asyncio.run(_bus(credits, granted=True).try_claim("t-claim", "node-a:coder"))
    assert claimed is not None and claimed.claimed_by == "node-a:coder"
    assert credits == ["node-a:coder"]


def test_claim_by_self_asserted_name_without_grant_earns_no_trust():
    credits: list = []
    claimed = asyncio.run(_bus(credits, granted=False).try_claim("t-claim", "node-x:coder"))
    # The claim itself still succeeds; only the trust credit is withheld.
    assert claimed is not None
    assert credits == []


def test_claim_by_revoked_id_earns_no_trust():
    credits: list = []
    bus = _bus(credits, granted=True, revoked=True)
    claimed = asyncio.run(bus.try_claim("t-claim", "node-a:coder"))
    # The revocation gate denies the claim outright, so no credit is possible.
    assert claimed is None
    assert credits == []

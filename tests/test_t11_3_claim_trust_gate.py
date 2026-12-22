"""T11.3: trust credit on claim only for ids that hold a *valid* grant.

The claim path gates trust credit with the same deny-by-default check as the
registry write gate (``acl.check_registry_write``):

* a valid, non-expired ROOT/CHAIN grant earns trust credit,
* a grantless id is skipped exactly like the write gate skips it,
* an AUTO (self-declared) grant is denied,
* an expired grant is denied.

All stand-ins: no live NATS, no real KV — only the surfaces ``try_claim``
consults are wired (KV, revocation, grants, trust ledger).
"""

import asyncio
import time

from memnc.bus import Bus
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


def _bus(credits: list, grant: GrantRecord | None) -> Bus:
    """Fake bus wiring only the surfaces ``try_claim`` consults."""
    bus = Bus.__new__(Bus)
    bus.kv = _KV(_claimable())

    async def _noop():
        return None

    async def _revocation_of(node_id):
        return None

    async def _grant_read(agent_id):
        return grant

    async def _trust_credit(subject, rating, attribution=None):
        credits.append(subject)

    bus.ensure_trust = _noop  # type: ignore[method-assign]
    bus.ensure_grants = _noop  # type: ignore[method-assign]
    bus.revocation_of = _revocation_of  # type: ignore[method-assign]
    bus.grant_read = _grant_read  # type: ignore[method-assign]
    bus.trust_credit = _trust_credit  # type: ignore[method-assign]
    return bus


def _claim(credits: list, grant: GrantRecord | None):
    bus = _bus(credits, grant)
    return asyncio.run(bus.try_claim("t-claim", "node-a:coder"))


def test_valid_grant_earns_trust_credit_on_claim():
    credits: list = []
    grant = GrantRecord(agent_id="node-a:coder", level=GrantLevel.CHAIN)
    claimed = _claim(credits, grant)
    # The claim still succeeds and the granted id earns trust credit.
    assert claimed is not None and claimed.claimed_by == "node-a:coder"
    assert credits == ["node-a:coder"]


def test_root_grant_earns_trust_credit_on_claim():
    credits: list = []
    grant = GrantRecord(agent_id="node-a:coder", level=GrantLevel.ROOT, granted_by="orchestrator")
    claimed = _claim(credits, grant)
    assert claimed is not None
    assert credits == ["node-a:coder"]


def test_grantless_id_skipped_for_trust_credit():
    credits: list = []
    claimed = _claim(credits, None)
    # Deny-by-default: no grant on file -> no trust credit, claim unaffected.
    assert claimed is not None and claimed.claimed_by == "node-a:coder"
    assert credits == []


def test_auto_grant_denied_for_trust_credit():
    credits: list = []
    grant = GrantRecord(agent_id="node-a:coder", level=GrantLevel.AUTO)
    claimed = _claim(credits, grant)
    # AUTO is a self-declaration and never authorizes trust credit.
    assert claimed is not None
    assert credits == []


def test_expired_grant_denied_for_trust_credit():
    credits: list = []
    grant = GrantRecord(
        agent_id="node-a:coder",
        level=GrantLevel.CHAIN,
        expires_at=time.time() - 60,  # expired a minute ago
    )
    claimed = _claim(credits, grant)
    # Expired grant -> denied by the same check as the registry write gate.
    assert claimed is not None
    assert credits == []


def test_grant_for_other_agent_denied_for_trust_credit():
    credits: list = []
    grant = GrantRecord(agent_id="node-b:coder", level=GrantLevel.CHAIN)
    claimed = _claim(credits, grant)
    # A grant minted for a different id does not cover the claimer.
    assert claimed is not None
    assert credits == []

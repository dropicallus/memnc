"""CI: trust credit on claim only for ids that hold a valid grant.

Covers the claim path's deny-by-default trust gate in ``Bus.try_claim``
(the ``acl.check_registry_write`` gate that guards ``Bus.trust_credit``):

* (a) an agent id with a valid ROOT or CHAIN grant earns trust credit,
* (b) a grantless id earns nothing (deny-by-default),
* (c) an AUTO-level or expired grant is denied,
* (d) a grant belonging to a different agent id (impersonation) is denied.

All stand-ins: no live NATS, no real KV — only the surfaces ``try_claim``
consults are wired (KV double, revocation/grant lookups, trust ledger).
"""

from __future__ import annotations

import asyncio
import time

import pytest

from memnc.bus import Bus
from memnc.schema import GrantLevel, GrantRecord, TaskSnapshot, TaskState


class _Entry:
    def __init__(self, value: bytes, revision: int) -> None:
        self.value = value
        self.revision = revision


class _KV:
    """Minimal KV double: one entry, CAS update on the revision."""

    def __init__(self, snapshot: TaskSnapshot) -> None:
        self.entry = _Entry(snapshot.model_dump_json().encode(), 1)

    async def get(self, key):
        return self.entry

    async def update(self, key, value, last):
        self.entry = _Entry(value, last + 1)


def _claimable() -> TaskSnapshot:
    return TaskSnapshot(
        task_id="t-claim-trust", trace_id="tr", task="x", state=TaskState.RECEIVED,
        claimable=True,
    )


def _bus(credits: list, grant: GrantRecord | None) -> Bus:
    """Fake bus wiring only the surfaces ``try_claim`` consults."""
    bus = Bus.__new__(Bus)
    bus.kv = _KV(_claimable())

    async def _noop():
        return None

    async def _no_revocation(node_id):
        return None

    async def _grant_read(agent_id):
        return grant

    async def _trust_credit(subject, rating, attribution=None):
        credits.append(subject)

    bus.ensure_trust = _noop  # type: ignore[method-assign]
    bus.ensure_grants = _noop  # type: ignore[method-assign]
    bus.revocation_of = _no_revocation  # type: ignore[method-assign]
    bus.grant_read = _grant_read  # type: ignore[method-assign]
    bus.trust_credit = _trust_credit  # type: ignore[method-assign]
    return bus


WORKER = "node-a:coder"


def _claim(grant: GrantRecord | None) -> tuple[TaskSnapshot | None, list]:
    credits: list = []
    claimed = asyncio.run(_bus(credits, grant).try_claim("t-claim-trust", WORKER))
    return claimed, credits


@pytest.mark.parametrize("level", [GrantLevel.ROOT, GrantLevel.CHAIN])
def test_valid_grant_earns_trust_on_claim(level):
    # (a) ROOT/CHAIN-granted id receives trust credit when the claim wins.
    grant = GrantRecord(agent_id=WORKER, level=level)
    claimed, credits = _claim(grant)
    assert claimed is not None and claimed.claimed_by == WORKER
    assert credits == [WORKER]


def test_grantless_id_gets_no_trust():
    # (b) deny-by-default: no grant on file means no trust credit, even
    # though the claim itself still succeeds.
    claimed, credits = _claim(None)
    assert claimed is not None  # claim path unaffected
    assert credits == []


def test_auto_level_grant_is_denied():
    # (c) AUTO is self-declared authority and never authorizes trust.
    grant = GrantRecord(agent_id=WORKER, level=GrantLevel.AUTO)
    claimed, credits = _claim(grant)
    assert claimed is not None
    assert credits == []


def test_expired_grant_is_denied():
    # (c) an expired grant earns nothing.
    grant = GrantRecord(agent_id=WORKER, level=GrantLevel.CHAIN, expires_at=time.time() - 60)
    claimed, credits = _claim(grant)
    assert claimed is not None
    assert credits == []


def test_grant_of_another_agent_is_denied():
    # (d) impersonation: the grant belongs to a different agent id, so the
    # claiming id must earn nothing.
    grant = GrantRecord(agent_id="node-b:coder", level=GrantLevel.ROOT)
    claimed, credits = _claim(grant)
    assert claimed is not None
    assert credits == []

"""Regression tests for the split control gate (check_control).

Answering a parked task must not require registry-write authority: the
control gate runs the shared base check, then requires the capability
mapped from the action via CONTROL_CAPS.
"""

from __future__ import annotations

import pytest

from memnc import acl
from memnc.schema import CONTROL_CAPS, GrantLevel, GrantRecord


def _grant(agent_id="a1", level=GrantLevel.CHAIN, expires_at=0.0) -> GrantRecord:
    return GrantRecord(agent_id=agent_id, level=level, expires_at=expires_at)


class _CapSetGrant(GrantRecord):
    """A ROOT grant record carrying an explicit capability subset."""

    level: GrantLevel = GrantLevel.ROOT
    caps: list[str] = ["task.answer"]


# -- base gate denials (shared with check_registry_write) ------------------


def test_no_grant_denied():
    d = acl.check_control(None, "a1", "answer")
    assert not d.allowed
    assert "no grant" in d.reason


def test_auto_denied():
    d = acl.check_control(_grant(level=GrantLevel.AUTO), "a1", "answer")
    assert not d.allowed
    assert "AUTO" in d.reason


def test_expired_denied():
    d = acl.check_control(_grant(expires_at=100.0), "a1", "answer", now=200.0)
    assert not d.allowed
    assert "expired" in d.reason


def test_impersonation_denied():
    d = acl.check_control(_grant(agent_id="other"), "a1", "answer")
    assert not d.allowed
    assert "impersonation" in d.reason


# -- CHAIN implies all capabilities -----------------------------------------


@pytest.mark.parametrize("action", sorted(CONTROL_CAPS))
def test_chain_grant_allowed_for_every_action(action):
    d = acl.check_control(_grant(), "a1", action)
    assert d.allowed


def test_chain_implies_all_capabilities():
    for cap in CONTROL_CAPS.values():
        assert acl.grant_has_cap(_grant(), cap)


# -- capability subset grants ------------------------------------------------


@pytest.mark.parametrize("action", sorted(CONTROL_CAPS))
def test_root_subset_grant_allowed_only_for_held_capabilities(action):
    cap = CONTROL_CAPS[action]
    d = acl.check_control(_CapSetGrant(agent_id="a1"), "a1", action)
    assert d.allowed == (cap == "task.answer")


def test_root_missing_capability_denied_with_capability_named():
    d = acl.check_control(_CapSetGrant(agent_id="a1"), "a1", "submit")
    assert not d.allowed
    assert "missing capability task.submit" in d.reason


def test_answer_only_grant_denied_for_shutdown():
    d = acl.check_control(_CapSetGrant(agent_id="a1"), "a1", "shutdown")
    assert not d.allowed
    assert "missing capability mesh.shutdown" in d.reason


# -- unknown actions and AUTO in the capability gate ------------------------


def test_unknown_action_denied():
    d = acl.check_control(_grant(), "a1", "teleport")
    assert not d.allowed
    assert "unknown control action" in d.reason


def test_auto_holds_no_capabilities():
    assert not acl.grant_has_cap(_grant(level=GrantLevel.AUTO), "mesh.answer")
    assert not acl.grant_has_cap(None, "mesh.answer")


# -- check_registry_write unchanged -----------------------------------------


@pytest.mark.parametrize("level", [GrantLevel.ROOT, GrantLevel.CHAIN])
def test_registry_write_chain_root_pass(level):
    assert acl.check_registry_write(_grant(level=level), "a1").allowed


def test_registry_write_auto_denied():
    d = acl.check_registry_write(_grant(level=GrantLevel.AUTO), "a1")
    assert not d.allowed
    assert "AUTO" in d.reason


def test_registry_write_no_grant_denied():
    assert not acl.check_registry_write(None, "a1").allowed

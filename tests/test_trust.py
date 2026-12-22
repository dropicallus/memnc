"""Tests for the zero-trust primitives in memnc.trust.

All NKey-style fixtures are generated in-test with fresh Ed25519 seeds; no
real key material from ``secrets/`` is ever read. Only the ``.pub`` public-key
format (base32 ``U...`` string) is assumed.
"""

from __future__ import annotations

import time

import pytest

from memnc.trust import (
    SHARED_TOKEN_FIELDS,
    TRUST_SHARED_TOKEN,
    TRUST_SIGNATURE,
    MeshMessage,
    SubjectScope,
    TrustError,
    build_roster,
    check_trust,
    flag_shared_token_config,
    load_roster,
    new_user_identity,
    sign_message,
    subject_scope_for,
    verify_message,
    verify_signed_message,
)


@pytest.fixture()
def identities():
    """Two independent NKey-style identities: one roster member, one outsider."""
    roster_pub, roster_seed = new_user_identity()
    outsider_pub, outsider_seed = new_user_identity()
    roster = {"worker-1": roster_pub}
    return {
        "roster_pub": roster_pub,
        "roster_seed": roster_seed,
        "outsider_pub": outsider_pub,
        "outsider_seed": outsider_seed,
        "roster": roster,
    }


def _message(payload: bytes = b"task: run eval") -> MeshMessage:
    return MeshMessage(subject="mesh.node.worker-1.task", payload=payload)


def test_valid_signature_accepted(identities):
    msg = sign_message(_message(), identities["roster_seed"])
    assert msg.trust == TRUST_SIGNATURE
    assert msg.signer == identities["roster_pub"]
    assert verify_message(msg, identities["roster"]) is True
    assert check_trust(msg, identities["roster"]) is True


def test_tampered_payload_rejected(identities):
    msg = sign_message(_message(), identities["roster_seed"])
    tampered = MeshMessage(
        subject=msg.subject,
        payload=b"task: rm -rf /",  # attacker rewrote the payload
        signature=msg.signature,
        signer=msg.signer,
        trust=msg.trust,
    )
    assert verify_message(tampered, identities["roster"]) is False
    assert check_trust(tampered, identities["roster"]) is False


def test_unknown_key_rejected(identities):
    msg = sign_message(_message(), identities["outsider_seed"])
    # The signer is not in the roster, even though the signature is valid.
    assert verify_message(msg, identities["roster"]) is False
    assert check_trust(msg, identities["roster"]) is False


def test_unsigned_rejected(identities):
    msg = _message()  # no signature, no signer, shared-token-only claim
    assert msg.signature is None
    assert verify_message(msg, identities["roster"]) is False
    assert check_trust(msg, identities["roster"]) is False


def test_subject_scope_narrow(identities):
    scope = subject_scope_for("worker-1", roles=["worker"])
    assert isinstance(scope, SubjectScope)
    assert scope.node == "worker-1"
    assert scope.publish == ("mesh.node.worker-1.>",)
    assert scope.subscribe == ("mesh.node.worker-1.>",)
    # Workers must never receive JetStream or KV wildcard scopes.
    assert "$JS.>" not in scope.publish[0]
    assert "$KV.*.>" not in scope.publish[0]
    # Observers and other non-orchestrator roles stay narrow too.
    observer_scope = subject_scope_for("observer-1", roles=["observer"])
    assert observer_scope.publish == ("mesh.node.observer-1.>",)
    assert "$JS.>" not in observer_scope.publish[0]
    # Orchestrators legitimately get the broad mesh scope.
    assert subject_scope_for("orch-1", roles=["orchestrator"]).publish == ("mesh.>",)
    # Node ids with wildcards or separators are refused.
    with pytest.raises(TrustError):
        subject_scope_for("bad node>", roles=["worker"])


def test_scope_descriptor_permission_entries(identities):
    scope = subject_scope_for("worker-1", roles=["worker"])
    entries = scope.permission_entries()
    assert entries == {
        "publish": {"allow": ["mesh.node.worker-1.>"]},
        "subscribe": {"allow": ["mesh.node.worker-1.>"]},
    }
    # The descriptor never leaks the wide worker permissions.
    flat = str(entries)
    assert "$JS" not in flat and "$KV" not in flat
    assert scope.allows("mesh.node.worker-1.task")
    assert not scope.allows("mesh.node.worker-2.task")
    assert not scope.allows("$JS.>")


def test_shared_token_only_rejected(identities):
    # A claim that rests on a shared token alone is never trusted, even when
    # a signature happens to be attached but the claim says otherwise.
    msg = _message()
    assert msg.trust == TRUST_SHARED_TOKEN
    assert check_trust(msg, identities["roster"]) is False

    signed = sign_message(_message(), identities["roster_seed"])
    lying = MeshMessage(
        subject=signed.subject,
        payload=signed.payload,
        signature=signed.signature,
        signer=signed.signer,
        trust=TRUST_SHARED_TOKEN,  # downgrade the trust claim
    )
    assert check_trust(lying, identities["roster"]) is False

    # build_roster validates the .pub format and rejects malformed keys.
    assert build_roster({"worker-1": identities["roster_pub"]}) == identities["roster"]
    with pytest.raises(TrustError):
        build_roster({"worker-1": "not-a-valid-nkey"})


# ---------------------------------------------------------------------------
# load_roster
# ---------------------------------------------------------------------------


def test_load_roster_reads_nk_pub_files(tmp_path, identities):
    (tmp_path / "worker-1.nk.pub").write_text(identities["roster_pub"] + "\n", encoding="ascii")
    other_pub, _ = new_user_identity()
    (tmp_path / "worker-2.nk.pub").write_text(other_pub, encoding="ascii")
    # Non-roster files are ignored.
    (tmp_path / "worker-3.nk").write_text("secret seed material", encoding="ascii")
    (tmp_path / "notes.txt").write_text("hello", encoding="ascii")

    roster = load_roster(tmp_path)
    assert roster == {"worker-1": identities["roster_pub"], "worker-2": other_pub}


def test_load_roster_missing_dir_is_empty(tmp_path):
    assert load_roster(tmp_path / "nope") == {}


def test_load_roster_rejects_malformed_key(tmp_path, identities):
    (tmp_path / "worker-1.nk.pub").write_text("not-a-valid-nkey", encoding="ascii")
    with pytest.raises(TrustError):
        load_roster(tmp_path)


# ---------------------------------------------------------------------------
# verify_signed_message / check_trust: expiry, key mismatch, scope, tokens
# ---------------------------------------------------------------------------


def test_verify_signed_message_valid(identities):
    msg = sign_message(_message(), identities["roster_seed"])
    assert verify_signed_message(msg, identities["roster"]) is True


def test_expired_message_rejected(identities):
    msg = sign_message(_message(), identities["roster_seed"])
    expired = MeshMessage(
        subject=msg.subject,
        payload=msg.payload,
        signature=msg.signature,
        signer=msg.signer,
        trust=msg.trust,
        node="worker-1",
        expires=time.time() - 3600,  # long past expiry, beyond any skew
    )
    assert verify_signed_message(expired, identities["roster"]) is False
    assert check_trust(expired, identities["roster"]) is False
    # Within the skew window it is still trusted.
    fresh = MeshMessage(
        subject=expired.subject,
        payload=expired.payload,
        signature=expired.signature,
        signer=expired.signer,
        trust=expired.trust,
        node="worker-1",
        expires=time.time() + 3600,
    )
    assert verify_signed_message(fresh, identities["roster"]) is True


def test_key_mismatch_rejected(identities):
    # Signed by the outsider, but claims to be worker-1 -> key mismatch.
    msg = sign_message(_message(), identities["outsider_seed"])
    claimed = MeshMessage(
        subject=msg.subject,
        payload=msg.payload,
        signature=msg.signature,
        signer=msg.signer,
        trust=msg.trust,
        node="worker-1",
    )
    assert verify_signed_message(claimed, identities["roster"]) is False
    assert check_trust(claimed, identities["roster"]) is False


def test_out_of_scope_subject_rejected(identities):
    # Correctly signed by worker-1, but publishing on worker-2's subject.
    msg = sign_message(
        MeshMessage(subject="mesh.node.worker-2.task", payload=b"x"),
        identities["roster_seed"],
    )
    claimed = MeshMessage(
        subject=msg.subject,
        payload=msg.payload,
        signature=msg.signature,
        signer=msg.signer,
        trust=msg.trust,
        node="worker-1",
    )
    assert verify_signed_message(claimed, identities["roster"]) is False


def test_unsigned_and_shared_token_flagged(identities):
    msg = _message()
    assert verify_signed_message(msg, identities["roster"]) is False
    assert check_trust(msg, identities["roster"]) is False
    # Empty roster trusts nobody (fail closed).
    assert check_trust(sign_message(_message(), identities["roster_seed"]), {}) is False


def test_flag_shared_token_config():
    assert flag_shared_token_config({"shared_token": "s3cret"}) is True
    assert flag_shared_token_config({"bearer_token": "x"}) is True
    assert "shared_token" in SHARED_TOKEN_FIELDS
    assert flag_shared_token_config({"nats_url": "nats://localhost:4222"}) is False
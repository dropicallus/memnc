"""Tests for SPIFFE-compatible workload identity (roadmap E11).

Covers enrollment-time issuance, the short-lived lifecycle (expiry,
rotation, revocation), attestation verification and the on-disk layout.
The API under test is ``memnc.spiffe``: :class:`SpiffeCA` and
:class:`IdentityToken` for the CA-side lifecycle, :func:`issue_svid` and
:class:`SvidBundle` for enrollment-time issuance.
"""

from __future__ import annotations

import json
import stat

import pytest

from memnc.spiffe import (
    DEFAULT_TTL_SECONDS,
    KEY_FILE,
    SVID_FILE,
    ExpiredTokenError,
    IdentityToken,
    InvalidIDError,
    RevokedTokenError,
    SpiffeCA,
    SpiffeID,
    TamperedTokenError,
    generate_node_keypair,
    issue_svid,
    load_svid,
    svid_expired,
    write_svid_bundle,
)

TD = "mesh.test"


class FakeClock:
    """Monotonic clock the tests can move without sleeping."""

    def __init__(self, start: float = 1000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


@pytest.fixture()
def clock() -> FakeClock:
    return FakeClock()


@pytest.fixture()
def ca(clock: FakeClock) -> SpiffeCA:
    return SpiffeCA(TD, key=b"k" * 32, clock=clock)


# --- SPIFFE ID handling ----------------------------------------------------


def test_spiffe_id_renders_canonical_uri():
    sid = SpiffeID(TD, "node/alpha")
    assert sid.uri() == "spiffe://mesh.test/node/alpha"
    assert str(sid) == "spiffe://mesh.test/node/alpha"
    # a missing leading slash is normalised, the domain is lower-cased
    assert SpiffeID("Mesh.Test", "/node/alpha").uri() == "spiffe://mesh.test/node/alpha"


@pytest.mark.parametrize(
    "domain,path",
    [
        ("", "node/alpha"),
        ("bad domain", "node/alpha"),
        (TD, ""),
        (TD, "/node/Alpha"),
        (TD, "/node/alpha!"),
        (TD, "//node"),
    ],
)
def test_spiffe_id_rejects_malformed(domain, path):
    with pytest.raises(InvalidIDError):
        SpiffeID(domain, path)


# --- short-lived issuance --------------------------------------------------


def test_issue_identity_is_short_lived_by_default(clock, ca):
    token = ca.issue_identity("node/alpha")
    assert token.spiffe_id.uri() == "spiffe://mesh.test/node/alpha"
    assert token.issued_at == clock.now
    assert token.expires_at - token.issued_at == pytest.approx(DEFAULT_TTL_SECONDS)
    assert DEFAULT_TTL_SECONDS <= 3600, "identities must stay short-lived"
    assert ca.verify_attestation(token) == token


def test_issue_identity_honours_requested_ttl(clock, ca):
    token = ca.issue_identity("node/alpha", ttl_seconds=30)
    assert token.expires_at - token.issued_at == pytest.approx(30.0)


def test_token_ids_are_unique_per_issuance(ca):
    first = ca.issue_identity("node/alpha")
    second = ca.issue_identity("node/alpha")
    assert first.token_id != second.token_id


# --- attestation verification ---------------------------------------------


def test_token_survives_the_wire_roundtrip(clock, ca):
    token = ca.issue_identity("node/alpha")
    wire = token.as_token_string()
    parsed = IdentityToken.from_token_string(wire)
    assert parsed.token_id == token.token_id
    assert parsed.spiffe_id == token.spiffe_id
    assert ca.verify_attestation(wire) == parsed


def test_tampered_payload_is_rejected(clock, ca):
    token = ca.issue_identity("node/alpha", ttl_seconds=10)
    claims = json.loads(token.payload_json)
    claims["expires_at"] += 10_000
    forged = IdentityToken(
        token_id=token.token_id,
        spiffe_id=token.spiffe_id,
        issued_at=token.issued_at,
        expires_at=claims["expires_at"],
        payload_json=json.dumps(claims, sort_keys=True, separators=(",", ":")),
        signature=token.signature,
    )
    with pytest.raises(TamperedTokenError):
        ca.verify_attestation(forged)


def test_garbage_wire_form_is_rejected(ca):
    with pytest.raises(TamperedTokenError):
        ca.verify_attestation("not-a-token")


def test_token_from_another_ca_is_rejected(clock):
    ours = SpiffeCA(TD, key=b"a" * 32, clock=clock)
    theirs = SpiffeCA(TD, key=b"b" * 32, clock=clock)
    with pytest.raises(TamperedTokenError):
        ours.verify_attestation(theirs.issue_identity("node/alpha"))


def test_expired_token_is_rejected(clock, ca):
    token = ca.issue_identity("node/alpha", ttl_seconds=60)
    clock.advance(59)
    assert ca.verify_attestation(token) == token
    clock.advance(1)
    with pytest.raises(ExpiredTokenError):
        ca.verify_attestation(token)


# --- rotation and revocation ----------------------------------------------


def test_rotation_issues_a_fresh_token_and_retires_the_old(clock, ca):
    old = ca.issue_identity("node/alpha")
    clock.advance(5)
    fresh = ca.rotate(old)
    assert fresh.spiffe_id == old.spiffe_id
    assert fresh.token_id != old.token_id
    assert fresh.expires_at > old.expires_at
    assert ca.verify_attestation(fresh) == fresh
    with pytest.raises(RevokedTokenError):
        ca.verify_attestation(old)


def test_revocation_rejects_the_token(ca):
    token = ca.issue_identity("node/alpha")
    ca.revoke(token.token_id)
    with pytest.raises(RevokedTokenError):
        ca.verify_attestation(token)


def test_ca_fingerprint_is_stable_and_key_dependent(clock):
    first = SpiffeCA(TD, key=b"a" * 32, clock=clock)
    same = SpiffeCA(TD, key=b"a" * 32, clock=clock)
    other = SpiffeCA(TD, key=b"b" * 32, clock=clock)
    assert first.ca_key_fingerprint() == same.ca_key_fingerprint()
    assert first.ca_key_fingerprint() != other.ca_key_fingerprint()
    assert first.ca_key_fingerprint() not in ("a" * 32, "b" * 32)


# --- enrollment-time SVID issuance ----------------------------------------


def test_generate_node_keypair_yields_an_nkey_user_pair():
    seed, public = generate_node_keypair()
    assert public.startswith("U") and len(public) == 56
    assert seed.startswith("SU") and len(seed) == 58
    assert seed != public


def test_issue_svid_binds_the_node_key_and_short_window(ca):
    seed, public = generate_node_keypair()
    bundle = issue_svid(TD, "node/alpha", ttl_seconds=120, ca=ca, node_public_key=public)
    assert bundle.uri == "spiffe://mesh.test/node/alpha"
    assert bundle.node_public_key == public
    assert bundle.expires_at - bundle.issued_at == pytest.approx(120.0)
    assert bundle.ca_key_fingerprint == ca.ca_key_fingerprint()
    assert ca.verify_attestation(bundle.token).spiffe_id == bundle.spiffe_id
    assert not svid_expired(bundle)
    assert svid_expired(bundle, now=bundle.expires_at)
    assert not svid_expired(bundle, now=bundle.expires_at - 0.001)


# --- on-disk layout -------------------------------------------------------


def test_write_then_load_roundtrip(tmp_path, ca):
    bundle = issue_svid(TD, "node/alpha", ttl_seconds=600, ca=ca, node_public_key="U" + "x" * 55)
    directory = write_svid_bundle(bundle, tmp_path / "identity", key_material="SECRETSEED")

    key_path = directory / KEY_FILE
    assert stat.S_IMODE(key_path.stat().st_mode) == 0o600
    assert key_path.read_text().strip() == "SECRETSEED"
    assert (directory / SVID_FILE).read_text().strip() == bundle.token.as_token_string()

    loaded = load_svid(directory)
    assert loaded.uri == bundle.uri
    assert loaded.token.token_id == bundle.token.token_id
    assert loaded.node_public_key == bundle.node_public_key
    assert loaded.issued_at == pytest.approx(bundle.issued_at)
    assert loaded.expires_at == pytest.approx(bundle.expires_at)
    # the reloaded token still verifies against the issuing CA
    assert ca.verify_attestation(loaded.token).spiffe_id == bundle.spiffe_id


def test_written_meta_does_not_leak_the_token(tmp_path, ca):
    bundle = issue_svid(TD, "node/alpha", ca=ca)
    directory = write_svid_bundle(bundle, tmp_path)
    meta = json.loads((directory / "meta.json").read_text())
    assert "token" not in meta
    assert meta["spiffe_id"] == bundle.uri
    assert meta["ca_key_fingerprint"] == ca.ca_key_fingerprint()


def test_load_svid_rejects_a_tampered_token_file(tmp_path, ca):
    bundle = issue_svid(TD, "node/alpha", ca=ca)
    directory = write_svid_bundle(bundle, tmp_path)
    token_path = directory / SVID_FILE
    body, sig = token_path.read_text().strip().split(".", 1)
    token_path.write_text(f"{body}.{sig[:-4]}AAAA\n")
    with pytest.raises(TamperedTokenError):
        ca.verify_attestation(load_svid(directory).token)

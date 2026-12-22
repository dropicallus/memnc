"""SPIFFE-compatible short-lived, attestable workload identities.

This module implements the workload identity scheme described in plan
section 21.1 rule 3 and roadmap epic E11 (security and trust): identities
are issued at enrollment as short-lived, attestable SPIFFE IDs, replacing
the earlier "no CA" rule. A local trust authority (:class:`SpiffeCA`)
signs identity attestations over canonical JSON with a shared CA key;
tokens carry a monotonic-clock expiry and can be rotated or revoked.

The implementation is stdlib-only (hashlib/hmac/secrets/time/base64/json)
and defines its own trust-domain CA abstraction, since the repo ships no
external SPIFFE library.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import re
import secrets
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

SPIFFE_URI_SCHEME = "spiffe://"
DEFAULT_TTL_SECONDS = 3600.0
ENV_CA_KEY = "MEMNC_SPIFFE_CA_KEY"

_TRUST_DOMAIN_RE = re.compile(
    r"^[a-z0-9]([a-z0-9\-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9\-]*[a-z0-9])?)*$"
)
_PATH_RE = re.compile(r"^(/[a-z0-9][a-z0-9_\-]*)+$")


class SpiffeError(Exception):
    """Base class for all SPIFFE identity errors."""


class ExpiredTokenError(SpiffeError):
    """Raised when an attestation's TTL has elapsed."""


class TamperedTokenError(SpiffeError):
    """Raised when the token payload or signature does not validate."""


class UnknownSignerError(SpiffeError):
    """Raised when a token was signed by an unrecognized CA key."""


class RevokedTokenError(SpiffeError):
    """Raised when a token was revoked or superseded by rotation."""


class InvalidIDError(SpiffeError):
    """Raised when a trust domain or path is malformed."""


@dataclass(frozen=True)
class SpiffeID:
    """A SPIFFE identity: a trust domain plus a workload path.

    Renders in the canonical ``spiffe://<trust-domain>/<path>`` URI form.
    """

    trust_domain: str
    path: str

    def __post_init__(self) -> None:
        domain = self.trust_domain.strip().lower()
        if not domain or not _TRUST_DOMAIN_RE.match(domain):
            raise InvalidIDError(f"invalid trust domain: {self.trust_domain!r}")
        path = self.path if self.path.startswith("/") else f"/{self.path}"
        if not _PATH_RE.match(path):
            raise InvalidIDError(f"invalid path: {self.path!r}")
        object.__setattr__(self, "trust_domain", domain)
        object.__setattr__(self, "path", path)

    def uri(self) -> str:
        return f"{SPIFFE_URI_SCHEME}{self.trust_domain}{self.path}"

    def __str__(self) -> str:  # pragma: no cover - trivial
        return self.uri()


@dataclass(frozen=True)
class IdentityToken:
    """A signed, short-lived identity attestation (an SVID-like token)."""

    token_id: str
    spiffe_id: SpiffeID
    issued_at: float
    expires_at: float
    payload_json: str
    signature: str

    def as_token_string(self) -> str:
        """Compact wire form: ``base64url(payload).base64url(signature)``."""
        body = base64.urlsafe_b64encode(self.payload_json.encode()).decode()
        sig = base64.urlsafe_b64encode(self.signature.encode()).decode()
        return f"{body}.{sig}"

    @classmethod
    def from_token_string(cls, token: str) -> IdentityToken:
        try:
            body, sig = token.split(".", 1)
            payload = base64.urlsafe_b64decode(body.encode()).decode()
            signature = base64.urlsafe_b64decode(sig.encode()).decode()
        except Exception as exc:  # noqa: BLE001 - wire-format failures map to tampered
            raise TamperedTokenError(f"malformed token: {exc}") from exc
        try:
            claims = json.loads(payload)
            spiffe_id = SpiffeID(claims["trust_domain"], claims["path"])
        except (KeyError, ValueError, InvalidIDError) as exc:
            raise TamperedTokenError(f"malformed claims: {exc}") from exc
        return cls(
            token_id=claims["token_id"],
            spiffe_id=spiffe_id,
            issued_at=float(claims["issued_at"]),
            expires_at=float(claims["expires_at"]),
            payload_json=payload,
            signature=signature,
        )


def _canonical(payload: dict) -> bytes:
    """Deterministic JSON encoding used for signing and verification."""
    return json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()


class SpiffeCA:
    """Local trust authority issuing and verifying short-lived identities.

    Signs attestations over canonical JSON with an HMAC-SHA256 CA key
    (loaded from ``MEMNC_SPIFFE_CA_KEY`` or generated at startup). Tokens
    expire against a monotonic clock, can be rotated and revoked, and
    default to :data:`DEFAULT_TTL_SECONDS` unless the caller says otherwise.
    """

    def __init__(
        self,
        trust_domain: str,
        key: bytes | None = None,
        default_ttl_seconds: float = DEFAULT_TTL_SECONDS,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        domain = trust_domain.strip().lower()
        if not domain or not _TRUST_DOMAIN_RE.match(domain):
            raise InvalidIDError(f"invalid trust domain: {trust_domain!r}")
        self.trust_domain = domain
        if key is None:
            key = secrets.token_bytes(32)
        self._key = key
        self._default_ttl = float(default_ttl_seconds)
        self._clock = clock
        self._revoked: set[str] = set()
        self._superseded: set[str] = set()

    @classmethod
    def from_env(
        cls,
        trust_domain: str,
        default_ttl_seconds: float = DEFAULT_TTL_SECONDS,
        clock: Callable[[], float] = time.monotonic,
    ) -> SpiffeCA:
        """Build a CA whose key comes from the environment, or generate one."""
        import os

        raw = os.environ.get(ENV_CA_KEY)
        key = base64.urlsafe_b64decode(raw.encode()) if raw else None
        return cls(trust_domain, key=key, default_ttl_seconds=default_ttl_seconds, clock=clock)

    # -- signing primitives -------------------------------------------------

    def sign(self, payload: dict) -> str:
        """Return the base64-encoded HMAC-SHA256 signature over canonical JSON."""
        digest = hmac.new(self._key, _canonical(payload), hashlib.sha256).digest()
        return base64.b64encode(digest).decode()

    def _signs(self, payload_json: str, signature: str) -> bool:
        expected = self.sign(json.loads(payload_json))
        return hmac.compare_digest(expected, signature)

    # -- lifecycle ----------------------------------------------------------

    def issue_identity(
        self,
        workload_id: str,
        trust_domain: str | None = None,
        ttl_seconds: float | None = None,
    ) -> IdentityToken:
        """Issue a short-lived attestation for ``workload_id`` at enrollment.

        ``workload_id`` is the workload path (with or without a leading
        slash) within the CA's trust domain.
        """
        domain = trust_domain or self.trust_domain
        spiffe_id = SpiffeID(domain, workload_id)
        ttl = self._default_ttl if ttl_seconds is None else float(ttl_seconds)
        now = self._clock()
        claims = {
            "token_id": secrets.token_hex(16),
            "trust_domain": spiffe_id.trust_domain,
            "path": spiffe_id.path,
            "issued_at": now,
            "expires_at": now + ttl,
        }
        payload_json = json.dumps(claims, sort_keys=True, separators=(",", ":"))
        token = IdentityToken(
            token_id=claims["token_id"],
            spiffe_id=spiffe_id,
            issued_at=now,
            expires_at=claims["expires_at"],
            payload_json=payload_json,
            signature=self.sign(claims),
        )
        return token

    def verify_attestation(self, token) -> IdentityToken:
        """Verify a token (object or wire string); return it or raise a typed error."""
        if isinstance(token, str):
            token = IdentityToken.from_token_string(token)
        claims = json.loads(token.payload_json)
        if not self._signs(token.payload_json, token.signature):
            raise TamperedTokenError("token signature does not validate")
        if claims.get("token_id") != token.token_id:
            raise TamperedTokenError("token_id does not match claims")
        if token.token_id in self._revoked:
            raise RevokedTokenError(f"token {token.token_id} has been revoked")
        if token.token_id in self._superseded:
            raise RevokedTokenError(f"token {token.token_id} was superseded by rotation")
        if self._clock() >= token.expires_at:
            raise ExpiredTokenError(f"token {token.token_id} expired")
        return token

    def rotate(self, token) -> IdentityToken:
        """Issue a fresh token for the same identity and retire ``token``."""
        current = self.verify_attestation(token)
        fresh = self.issue_identity(current.spiffe_id.path, current.spiffe_id.trust_domain)
        self._superseded.add(current.token_id)
        return fresh

    def revoke(self, token_id: str) -> None:
        """Add ``token_id`` to the in-memory revocation set."""
        self._revoked.add(token_id)

    def ca_key_fingerprint(self) -> str:
        """Stable public fingerprint of the CA key (safe to publish)."""
        return hashlib.sha256(self._key).hexdigest()


# ---------------------------------------------------------------------------
# Enrollment-time SVID issuance (roadmap E11): one call produces a
# short-lived, attestable SPIFFE-compatible identity plus its on-disk
# layout. Stdlib-only; the Ed25519 identity key comes from PyNaCl, which
# the repo already depends on for NKeys.
# ---------------------------------------------------------------------------

SVID_FILE = "svid.jwt"
KEY_FILE = "svid.key"
BUNDLE_FILE = "bundle.json"
META_FILE = "meta.json"
NKEY_SEED_FILE = "nats.nkey.seed"
NKEY_CREDS_FILE = "nats.creds"
DEFAULT_TRUST_DOMAIN = "memnc.local"


@dataclass(frozen=True)
class SvidBundle:
    """An issued workload identity and everything needed to use it."""

    spiffe_id: SpiffeID
    token: IdentityToken
    issued_at: float  # wall clock (epoch seconds)
    expires_at: float  # wall clock (epoch seconds)
    node_public_key: str  # attested NKey/Ed25519 public key of the node
    ca_key_fingerprint: str

    @property
    def uri(self) -> str:
        return self.spiffe_id.uri()

    def as_dict(self) -> dict:
        return {
            "spiffe_id": self.uri,
            "trust_domain": self.spiffe_id.trust_domain,
            "path": self.spiffe_id.path,
            "issued_at": self.issued_at,
            "expires_at": self.expires_at,
            "node_public_key": self.node_public_key,
            "ca_key_fingerprint": self.ca_key_fingerprint,
            "token": self.token.as_token_string(),
        }


def generate_node_keypair() -> tuple[str, str]:
    """Return ``(private_seed, public_key)`` for a fresh Ed25519 NKey user."""
    import nacl.signing
    import nkeys

    raw = nacl.signing.SigningKey.generate().encode()
    seed = nkeys.encode_seed(raw, nkeys.PREFIX_BYTE_USER).decode()
    return seed, nkeys.from_seed(seed.encode()).public_key.decode()


def issue_svid(
    trust_domain: str,
    node_name: str,
    ttl_seconds: float = DEFAULT_TTL_SECONDS,
    *,
    ca: SpiffeCA | None = None,
    node_public_key: str = "",
    now: float | None = None,
) -> SvidBundle:
    """Issue a short-lived SPIFFE-compatible identity for ``node_name``.

    The identity is ``spiffe://<trust_domain>/<node_name>``. The CA signs
    a short-lived attestation token; ``node_public_key`` (the node's NKey
    public key) is recorded as the attestation subject. Wall-clock
    ``issued_at``/``expires_at`` are captured for persistence; see
    :func:`svid_expired` for the expiry check.
    """
    authority = ca if ca is not None else SpiffeCA.from_env(trust_domain)
    spiffe_id = SpiffeID(trust_domain, node_name)
    token = authority.issue_identity(spiffe_id.path, ttl_seconds=ttl_seconds)
    wall_now = time.time() if now is None else float(now)
    return SvidBundle(
        spiffe_id=spiffe_id,
        token=token,
        issued_at=wall_now,
        expires_at=wall_now + float(ttl_seconds),
        node_public_key=node_public_key,
        ca_key_fingerprint=authority.ca_key_fingerprint(),
    )


def svid_expired(bundle: SvidBundle, now: float | None = None) -> bool:
    """True when the bundle's wall-clock expiry has passed."""
    return (time.time() if now is None else float(now)) >= bundle.expires_at


def load_svid(directory) -> SvidBundle:
    """Reload a previously written SVID bundle from ``directory``."""
    directory = Path(directory)
    meta = json.loads((directory / META_FILE).read_text())
    token = IdentityToken.from_token_string((directory / SVID_FILE).read_text().strip())
    spiffe_id = SpiffeID(meta["trust_domain"], meta["path"])
    return SvidBundle(
        spiffe_id=spiffe_id,
        token=token,
        issued_at=float(meta["issued_at"]),
        expires_at=float(meta["expires_at"]),
        node_public_key=meta.get("node_public_key", ""),
        ca_key_fingerprint=meta.get("ca_key_fingerprint", ""),
    )


def write_svid_bundle(bundle: SvidBundle, directory, *, key_material: str = "") -> Path:
    """Write the deterministic on-disk layout into ``directory``.

    Layout: ``svid.jwt`` (signed attestation), ``svid.key`` (Ed25519
    identity key, mode 0600), ``bundle.json`` (trust bundle metadata) and
    ``meta.json`` (issuance metadata incl. the attested node key).
    Returns the directory path.
    """
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    (directory / SVID_FILE).write_text(bundle.token.as_token_string() + "\n")
    if key_material:
        key_path = directory / KEY_FILE
        key_path.write_text(key_material + "\n")
        os.chmod(key_path, 0o600)
    trust_bundle = {
        "trust_domain": bundle.spiffe_id.trust_domain,
        "ca_key_fingerprint": bundle.ca_key_fingerprint,
        "scheme": "hmac-sha256-attestation",
    }
    (directory / BUNDLE_FILE).write_text(json.dumps(trust_bundle, indent=2) + "\n")
    meta = bundle.as_dict()
    meta.pop("token", None)
    (directory / META_FILE).write_text(json.dumps(meta, indent=2) + "\n")
    return directory

"""Zero-trust primitives for the mesh runtime.

Signed messages are verified against roster public keys (NKey-style Ed25519);
worker nodes get a narrow per-node subject scope; trust claims that rely on a
shared token alone are rejected. Rosters expose public keys only (``.pub``
format): private ``.nk`` seed material is never read by this module — callers
pass seeds explicitly when they need to sign.

Pure functions, no NATS I/O: everything here runs offline and deterministically.
"""

from __future__ import annotations

import base64
import os
import re
import time
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path

import nacl.exceptions
import nacl.signing
from nkeys import PREFIX_BYTE_USER, encode_seed, from_seed

# Trust claim kinds. A message is only trusted when it carries a real
# signature verified against a roster key; shared-token-only claims are not.
TRUST_SIGNATURE = "signature"
TRUST_SHARED_TOKEN = "shared_token"

# Small clock-skew allowance for expiry checks; a message that expires more
# than this far in the past is rejected, one that expires slightly in the
# future is still trusted.
EXPIRY_SKEW_SECONDS = 30.0

# Fields that indicate a config/message still relies on a shared bearer token.
# Zero trust requires per-node signatures instead; these are always flagged.
SHARED_TOKEN_FIELDS = frozenset({"shared_token", "bearer_token", "shared_secret"})

_NODE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")

# Default roster location: NKey public keys, one file per node, named
# ``<node-id>.nk.pub`` under ``secrets/``.
DEFAULT_ROSTER_DIR = "secrets"
_NK_PUB_SUFFIX = ".nk.pub"


class TrustError(Exception):
    """Raised when a message or identity fails a trust check."""


def new_user_identity() -> tuple[str, bytes]:
    """Generate a fresh NKey-style user identity.

    Returns ``(public_key, seed)`` where the public key is the base32
    ``U...`` string (the ``.pub`` format) and the seed is the private
    ``S...`` bytes. Tests and operators generate their own identities;
    this module never reads existing key material from disk.
    """
    seed = encode_seed(os.urandom(32), PREFIX_BYTE_USER)
    pub = from_seed(seed).public_key
    return pub.decode("ascii"), seed


def sign_message(message: MeshMessage, seed: bytes) -> MeshMessage:
    """Sign ``message.payload`` with the NKey identified by ``seed``.

    Returns a copy with ``signature``, ``signer`` (public key) and the
    ``signature`` trust claim set. The input message is not mutated.
    """
    kp = from_seed(seed)
    signed = MeshMessage(
        subject=message.subject,
        payload=message.payload,
        signature=kp.sign(message.payload),
        signer=kp.public_key.decode("ascii"),
        trust=TRUST_SIGNATURE,
    )
    return signed


def _raw_public_key(public_key: str | bytes) -> bytes:
    """Decode an NKey public key (base32, prefix byte + crc16) to raw Ed25519 bytes."""
    if isinstance(public_key, bytes):
        public_key = public_key.decode("ascii")
    try:
        raw = base64.b32decode(public_key.encode("ascii"))
    except Exception as exc:  # noqa: BLE001 - bad encoding is a trust failure
        raise TrustError("malformed public key") from exc
    if len(raw) < 3:
        raise TrustError("malformed public key")
    return bytes(raw[1:-2])  # strip prefix byte and crc16 trailer


def _verify_signature(public_key: str | bytes, payload: bytes, signature: bytes) -> bool:
    try:
        raw = _raw_public_key(public_key)
    except TrustError:
        return False
    try:
        nacl.signing.VerifyKey(raw).verify(payload, signature)
    except (nacl.exceptions.BadSignatureError, ValueError, TypeError):
        return False
    return True


def verify_message(message: MeshMessage, roster: Mapping[str, str | bytes]) -> bool:
    """Return True iff ``message`` carries a valid signature by a roster key.

    ``roster`` maps node id -> public key (``.pub`` format). Unknown signers,
    missing signatures and broken signatures all verify as False.
    """
    if message.signature is None or message.signer is None:
        return False
    if message.signer not in set(roster.values()):
        return False
    return _verify_signature(message.signer, message.payload, message.signature)


@dataclass(frozen=True)
class MeshMessage:
    """A mesh bus message with optional NKey signature metadata.

    ``node`` optionally names the claiming node (the roster id whose key
    signed the message). ``expires`` is an optional UNIX timestamp (seconds)
    after which the message is no longer trusted; a small clock-skew margin
    (``EXPIRY_SKEW_SECONDS``) is tolerated.
    """

    subject: str
    payload: bytes
    signature: bytes | None = None
    signer: str | None = None  # NKey public key (.pub format)
    trust: str = TRUST_SHARED_TOKEN
    node: str | None = None
    expires: float | None = None


@dataclass(frozen=True)
class SubjectScope:
    """Per-node NATS subject scope descriptor.

    A node may only publish/subscribe to subjects prefixed with its own node
    id (or role), replacing the wide ``$JS.>`` / ``$KV.*.>`` worker
    permissions with narrow, auditable patterns.
    """

    node: str
    publish: tuple[str, ...]
    subscribe: tuple[str, ...]
    roles: tuple[str, ...] = field(default_factory=tuple)

    def allows(self, subject: str) -> bool:
        """Return True iff ``subject`` matches one of the allowed patterns."""
        return any(_subject_matches(pattern, subject) for pattern in (*self.publish, *self.subscribe))

    def permission_entries(self) -> dict:
        """NATS user permission entries for this scope.

        ``{"publish": {"allow": [...]}, "subscribe": {"allow": [...]}}`` —
        never contains ``$JS.>`` or ``$KV.*.>`` wildcards for non-
        orchestrator nodes.
        """
        return {
            "publish": {"allow": list(self.publish)},
            "subscribe": {"allow": list(self.subscribe)},
        }


def _subject_matches(pattern: str, subject: str) -> bool:
    """Match a NATS subject pattern (``*`` one token, ``>`` rest) against a subject."""
    if pattern.endswith(">"):
        prefix = pattern[:-1]
        return subject == prefix.rstrip(".") or subject.startswith(prefix)
    if "*" in pattern:
        pat_parts = pattern.split(".")
        sub_parts = subject.split(".")
        if len(pat_parts) != len(sub_parts):
            return False
        return all(p == "*" or p == s for p, s in zip(pat_parts, sub_parts, strict=True))
    return pattern == subject


def _claimed_node(message: MeshMessage) -> str | None:
    """Node id a message claims, from its explicit field or its subject prefix."""
    if message.node:
        return message.node
    prefix = "mesh.node."
    if message.subject.startswith(prefix):
        rest = message.subject[len(prefix):]
        node = rest.split(".", 1)[0]
        if node:
            return node
    return None


def load_roster(roster_dir: str | os.PathLike[str] = DEFAULT_ROSTER_DIR) -> dict[str, str]:
    """Load the mesh roster: node id -> NKey public key (``.pub`` format).

    Reads every ``*.nk.pub`` file under ``roster_dir``; the node id is the
    filename stem before ``.nk.pub``. A missing directory yields an empty
    roster (callers must treat an empty roster as "nobody is trusted").
    Malformed key files raise :class:`TrustError` — a corrupt roster is a
    trust failure, not something to paper over.
    """
    directory = Path(roster_dir)
    if not directory.is_dir():
        return {}
    roster: dict[str, str] = {}
    for path in sorted(directory.glob(f"*{_NK_PUB_SUFFIX}")):
        node_id = path.name[: -len(_NK_PUB_SUFFIX)]
        if not _NODE_ID_RE.match(node_id):
            raise TrustError(f"invalid node id in roster file: {path.name!r}")
        content = path.read_text(encoding="ascii").strip()
        _raw_public_key(content)  # raises TrustError on malformed keys
        roster[node_id] = content
    return roster


def subject_scope_for(node_id: str, roles: Iterable[str] = ()) -> SubjectScope:
    """Return the per-node :class:`SubjectScope` descriptor for ``node_id``.

    Orchestrators get the broad mesh scope; every other role (workers,
    observers) gets a narrow scope pinned to its own node id and must never
    receive the ``$JS.>`` or ``$KV.*.>`` wildcard scopes.
    """
    if not _NODE_ID_RE.match(node_id):
        raise TrustError(f"invalid node id: {node_id!r}")
    role_tuple = tuple(roles)
    if "orchestrator" in role_tuple:
        patterns = ("mesh.>",)
    else:
        patterns = (f"mesh.node.{node_id}.>",)
    return SubjectScope(
        node=node_id,
        publish=patterns,
        subscribe=patterns,
        roles=role_tuple,
    )


def verify_signed_message(
    message: MeshMessage,
    roster: Mapping[str, str | bytes],
    *,
    now: float | None = None,
) -> bool:
    """Full zero-trust verification of one signed message against a roster.

    Returns True only when ALL of the following hold:

    * the message carries a real signature (unsigned -> False);
    * the trust claim is not a shared bearer token (flagged -> False);
    * the message has not expired (``expires`` within ``EXPIRY_SKEW_SECONDS``);
    * the signer is a key in the roster, and — when the message names a
      claiming node — that key matches the roster entry for that node
      (key mismatch -> False);
    * the signature verifies against the payload (tampering -> False);
    * the subject lies inside the claiming node's scope (out-of-scope -> False).

    ``now`` is injectable for deterministic tests; it defaults to the current
    wall-clock time.
    """
    if message.trust == TRUST_SHARED_TOKEN or message.trust != TRUST_SIGNATURE:
        return False
    if message.signature is None or message.signer is None:
        return False

    # Expiry: reject anything past its validity window (with skew).
    if message.expires is not None:
        current = time.time() if now is None else now
        if current > message.expires + EXPIRY_SKEW_SECONDS:
            return False

    roster_map = {k: (v.decode("ascii") if isinstance(v, bytes) else v) for k, v in roster.items()}

    # Key presence and per-node key match.
    node = _claimed_node(message)
    if node is not None:
        expected = roster_map.get(node)
        if expected is None or message.signer != expected:
            return False
    elif message.signer not in set(roster_map.values()):
        return False

    # Scope: a claimed node may only use subjects inside its own scope.
    if node is not None:
        scope = subject_scope_for(node)
        if not scope.allows(message.subject):
            return False

    return _verify_signature(message.signer, message.payload, message.signature)


def check_trust(
    message: MeshMessage,
    roster: Mapping[str, str | bytes] | None = None,
    *,
    now: float | None = None,
) -> bool:
    """Trust gate for a mesh message. Fails closed on every zero-trust rule.

    Rejects unsigned messages, expired messages, key-mismatched signatures,
    out-of-scope subjects, and anything relying on a shared bearer token.
    When ``roster`` is omitted the default ``secrets/*.nk.pub`` roster is
    loaded; an empty roster trusts nobody.
    """
    if message.trust == TRUST_SHARED_TOKEN:
        return False
    if roster is None:
        roster = load_roster()
    if not roster:
        return False
    return verify_signed_message(message, roster, now=now)


def flag_shared_token_config(config: Mapping) -> bool:
    """Return True iff ``config`` still relies on a shared bearer token.

    Zero trust means per-node signatures; any config carrying a shared-token
    field (see :data:`SHARED_TOKEN_FIELDS`) is flagged for migration. Callers
    should refuse to start such a config in trust-enforcing mode.
    """
    return any(key in SHARED_TOKEN_FIELDS for key in config)


def build_roster(nodes: Mapping[str, str]) -> dict[str, str]:
    """Validate a node-id -> public-key mapping and return it as a plain dict."""
    roster: dict[str, str] = {}
    for node_id, pub in nodes.items():
        if not _NODE_ID_RE.match(node_id):
            raise TrustError(f"invalid node id: {node_id!r}")
        _raw_public_key(pub)  # raises TrustError on malformed keys
        roster[node_id] = pub if isinstance(pub, str) else pub.decode("ascii")
    return roster


__all__ = [
    "DEFAULT_ROSTER_DIR",
    "EXPIRY_SKEW_SECONDS",
    "MeshMessage",
    "SHARED_TOKEN_FIELDS",
    "TRUST_SIGNATURE",
    "TRUST_SHARED_TOKEN",
    "SubjectScope",
    "TrustError",
    "build_roster",
    "check_trust",
    "flag_shared_token_config",
    "load_roster",
    "new_user_identity",
    "sign_message",
    "subject_scope_for",
    "verify_message",
    "verify_signed_message",
]
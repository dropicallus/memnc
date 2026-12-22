"""Presence and discovery over the NATS micro-service API (single entry point).

This module is the one place the mesh runtime talks about ``$SRV`` service
endpoints. It provides:

* :func:`register_node` — registers this node as a NATS micro-service
  endpoint (service name + version) under a ``$SRV``-prefixed request
  subject, subscribes ``liveness``/``info`` request handlers, and mirrors
  the registration into the roster KV bucket as the cache layer.
* :func:`discover` / :func:`probe_peer` — peers are found with short,
  timeout-bounded ``$SRV`` request/response calls instead of ad-hoc
  heartbeats. A failing probe falls back to the last-known state cached in
  the roster KV bucket (read-through cache: probe first, KV second).

The NATS connection is injected everywhere so unit tests can pass a fake
and no live server is required, mirroring ``presence.py``.

Synadia Agent Protocol draft — optional interop profile only
------------------------------------------------------------
The Synadia "Agent Protocol" is a *draft* specification. This module treats
it strictly as an optional interop profile: wire-format ideas from the draft
may inform subject naming and JSON payload shapes, but there is **no new
dependency and no import** of any Synadia Agent Protocol package, and no
runtime behaviour depends on it. If a future agent-protocol library appears,
it must be wired in through an extra (like ``[train]``), never as a core
dependency, and this module stays the single entry point for ``$SRV``
presence and discovery.
"""

from __future__ import annotations

import json
import logging
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from typing import Any

log = logging.getLogger(__name__)

#: NATS micro-service API subject prefix (service endpoints live under it).
SRV_PREFIX = "$SRV"
#: Request subject suffix answering "are you alive?".
LIVENESS_ENDPOINT = "liveness"
#: Request subject suffix answering "what are you?".
INFO_ENDPOINT = "info"
#: Prefix for per-node keys in the roster KV cache layer.
CACHE_KEY_PREFIX = f"svc.{LIVENESS_ENDPOINT}."
#: Default request timeout (seconds) for probes and service calls.
DEFAULT_TIMEOUT = 5.0


@dataclass
class ServiceInfo:
    """One registered service endpoint (service name + version + node)."""

    service: str
    version: str
    node_id: str
    capabilities: list[str] = field(default_factory=list)
    registered_at: float = 0.0

    def to_json(self) -> str:
        return json.dumps(asdict(self), sort_keys=True)

    @classmethod
    def from_json(cls, raw: str | bytes) -> ServiceInfo:
        data = json.loads(raw)
        return cls(**{k: v for k, v in data.items() if k in cls.__dataclass_fields__})


def endpoint_subject(service: str, version: str, node_id: str, endpoint: str) -> str:
    """Build the ``$SRV`` request subject for one node endpoint.

    Subject layout: ``$SRV.<service>.<version>.<node_id>.<endpoint>``. The
    version is part of the subject so peers can route to a specific service
    revision; callers that do not version-pin may pass ``"*"``.
    """
    return f"{SRV_PREFIX}.{service}.{version}.{node_id}.{endpoint}"


class MeshService:
    """One node's micro-service endpoint: registration + probe + roster cache."""

    def __init__(
        self,
        nc: Any,
        service: str,
        version: str,
        node_id: str,
        kv: Any | None = None,
        clock: Callable[[], float] = time.time,
        request_timeout: float = DEFAULT_TIMEOUT,
    ):
        self._nc = nc
        self.service = service
        self.version = version
        self.node_id = node_id
        #: Optional roster KV bucket (read-through cache / fallback).
        self._kv = kv
        self._clock = clock
        self.request_timeout = request_timeout
        self.info = ServiceInfo(service=service, version=version, node_id=node_id)
        self._subscriptions: list[str] = []

    # -- subjects -----------------------------------------------------------
    def subject(self, endpoint: str = LIVENESS_ENDPOINT) -> str:
        return endpoint_subject(self.service, self.version, self.node_id, endpoint)

    # -- registration -------------------------------------------------------
    async def register_node(self, capabilities: list[str] | None = None) -> ServiceInfo:
        """Register this node as a micro-service endpoint (service + version).

        Subscribes the ``liveness``/``info`` request handlers, publishes the
        registration record, and mirrors it into the roster KV bucket so a
        later probe failure can fall back to the cached last-known state.
        """
        self.info.capabilities = list(capabilities or [])
        self.info.registered_at = self._clock()
        for endpoint in (LIVENESS_ENDPOINT, INFO_ENDPOINT):
            subject = self.subject(endpoint)
            try:
                sub = self._nc.subscribe(subject, cb=self._make_handler(endpoint))
                if sub is not None:
                    self._subscriptions.append(subject)
            except Exception as exc:  # noqa: BLE001 - registration must survive
                log.warning("$SRV subscribe for %s failed: %s", subject, exc)
        await self._cache_store()
        log.info("registered node %s as %s@%s under %s", self.node_id, self.service, self.version, SRV_PREFIX)
        return self.info

    def _make_handler(self, endpoint: str):
        async def handler(msg: Any) -> None:
            if endpoint == LIVENESS_ENDPOINT:
                await self._respond(msg, b"ok")
            else:
                await self._respond(msg, self.info.to_json().encode())
        return handler

    @staticmethod
    async def _respond(msg: Any, payload: bytes) -> None:
        respond = getattr(msg, "respond", None)
        if respond is not None:
            await respond(payload)

    # -- read-through roster KV cache --------------------------------------
    async def _cache_store(self) -> None:
        if self._kv is None:
            return
        try:
            store = getattr(self._kv, "store", None) or getattr(self._kv, "put", None)
            if store is not None:
                await store(f"{CACHE_KEY_PREFIX}{self.node_id}", self.info.to_json().encode())
        except Exception as exc:  # noqa: BLE001 - cache must never break presence
            log.debug("roster cache store failed for %s: %s", self.node_id, exc)

    async def cached_info(self, node_id: str) -> ServiceInfo | None:
        """Last-known state from the roster KV bucket (best effort)."""
        if self._kv is None:
            return None
        try:
            value = await self._kv.get(f"{CACHE_KEY_PREFIX}{node_id}")
        except Exception as exc:  # noqa: BLE001
            log.debug("roster cache get failed for %s: %s", node_id, exc)
            return None
        raw = getattr(value, "value", value)
        if not raw:
            return None
        try:
            return ServiceInfo.from_json(raw)
        except (ValueError, TypeError, KeyError) as exc:
            log.debug("dropping malformed roster cache entry for %s: %s", node_id, exc)
            return None


async def register_node(
    nc: Any,
    service: str,
    version: str,
    node_id: str,
    capabilities: list[str] | None = None,
    kv: Any = None,
    clock: Callable[[], float] = time.time,
) -> MeshService:
    """Module-level entry point: build a :class:`MeshService` and register it."""
    svc = MeshService(nc, service, version, node_id, kv=kv, clock=clock)
    await svc.register_node(capabilities)
    return svc


async def probe_subject(
    nc: Any, subject: str, timeout: float = DEFAULT_TIMEOUT
) -> Any | None:
    """Send one short ``$SRV`` request to an arbitrary subject."""
    try:
        msg = await nc.request(subject, b"", timeout=timeout)
    except TimeoutError:
        log.debug("no answer for $SRV probe %s", subject)
        return None
    except Exception as exc:  # noqa: BLE001 - probes must never crash callers
        log.debug("$SRV probe %s failed: %s", subject, exc)
        return None
    return getattr(msg, "data", None)


async def probe_peer(
    nc: Any,
    service: str,
    version: str,
    node_id: str,
    endpoint: str = LIVENESS_ENDPOINT,
    timeout: float = DEFAULT_TIMEOUT,
) -> Any | None:
    """Send one ``$SRV`` request to a peer endpoint; ``None`` on failure."""
    subject = endpoint_subject(service, version, node_id, endpoint)
    return await probe_subject(nc, subject, timeout=timeout)


async def discover(
    nc: Any,
    service: str,
    version: str,
    peers: list[str],
    kv: Any | None = None,
    endpoint: str = LIVENESS_ENDPOINT,
    timeout: float = DEFAULT_TIMEOUT,
) -> list[ServiceInfo]:
    """Discover peers via ``$SRV`` request/response with roster KV read-through.

    Probes every known peer first; peers that do not answer fall back to the
    last-known state cached in the roster KV bucket (``ROSTER_BUCKET``).
    """
    found: list[ServiceInfo] = []
    for peer in peers:
        live = await probe_peer(nc, service, version, peer, endpoint=endpoint, timeout=timeout)
        if live is not None:
            found.append(
                ServiceInfo(
                    service=service, version=version, node_id=peer,
                    registered_at=time.time(),
                )
            )
            continue
        svc = MeshService(nc, service, version, peer, kv=kv)
        cached = await svc.cached_info(peer)
        if cached is not None:
            log.info("peer %s unreachable; using cached last-known state", peer)
            found.append(cached)
    return found

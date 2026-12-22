"""Presence and discovery via the NATS micro-service API ($SRV endpoints).

Nodes register a short-lived presence record under a service endpoint
subject (``$SRV.<service>.<node_id>.presence``). Records expire once the
node stops refreshing them, so a dead node falls out of the roster on its
own — the same TTL-as-presence design the registry KV bucket uses in
``bus.py``. The NATS connection is injected so unit tests can pass a fake
and no live server is required. The roster KV bucket stays as the cache
layer: every registration is mirrored into it (best effort), and queries
fall back to cached records when the in-memory view has gone cold.

All ``$SRV`` probing is delegated to :mod:`memnc.nats_services`, the single
entry point for presence and discovery over the NATS micro-service API.
"""

from __future__ import annotations

import json
import logging
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from . import nats_services
from .nats_services import probe_subject

log = logging.getLogger(__name__)

#: NATS micro-service API subject prefix (re-exported from nats_services).
SRV_PREFIX = nats_services.SRV_PREFIX

#: Prefix for per-node presence keys in the roster KV cache layer.
CACHE_KEY_PREFIX = "presence."


@dataclass
class PresenceEntry:
    """One live presence record with its TTL deadline."""

    node_id: str
    service: str
    capabilities: list[str] = field(default_factory=list)
    expires_at: float = 0.0

    def alive(self, now: float) -> bool:
        return self.expires_at > now

    def to_json(self) -> str:
        return json.dumps(
            {
                "node_id": self.node_id,
                "service": self.service,
                "capabilities": self.capabilities,
                "expires_at": self.expires_at,
            },
            sort_keys=True,
        )


class PresenceService:
    """Register and query live nodes over NATS $SRV service endpoints."""

    def __init__(
        self,
        nc: Any,
        service_name: str,
        ttl_s: float,
        clock: Callable[[], float] = time.time,
        kv: Any | None = None,
    ):
        self._nc = nc
        self._service_name = service_name
        self._ttl_s = float(ttl_s)
        self._clock = clock
        #: Optional roster KV bucket used as the cache layer (nats-py KV
        #: bucket or any object exposing async get/store). Best effort only.
        self._kv = kv
        self._entries: dict[str, PresenceEntry] = {}

    # -- subject naming -------------------------------------------------
    def subject(self, node_id: str, endpoint: str = "presence") -> str:
        """$SRV service endpoint subject for one node."""
        return f"{SRV_PREFIX}.{self._service_name}.{node_id}.{endpoint}"

    # -- presence lifecycle --------------------------------------------
    async def register_presence(self, node_id: str, capabilities: list[str]) -> PresenceEntry:
        """Publish (or re-publish) a presence record for one node.

        The record is also mirrored into the roster KV cache layer when a
        bucket is configured; a failing cache write never blocks presence.
        """
        entry = PresenceEntry(
            node_id=node_id,
            service=self._service_name,
            capabilities=list(capabilities),
            expires_at=self._clock() + self._ttl_s,
        )
        self._entries[node_id] = entry
        await self._nc.publish(self.subject(node_id), entry.to_json().encode())
        await self._cache_store(entry)
        log.debug("presence registered %s (%d caps)", node_id, len(capabilities))
        return entry

    #: Backwards-compatible alias for the pre-$SRV method name.
    async def register(self, node_id: str, capabilities: list[str]) -> PresenceEntry:
        return await self.register_presence(node_id, capabilities)

    async def probe_peer(
        self, node_id: str, endpoint: str = "presence", timeout: float = 5.0
    ) -> bytes | None:
        """Probe a peer's $SRV endpoint via nats_services (request/response)."""
        return await probe_subject(self._nc, self.subject(node_id, endpoint), timeout=timeout)

    async def refresh(self, node_id: str) -> PresenceEntry | None:
        """Extend an existing record; None if the node is unknown."""
        entry = self._entries.get(node_id)
        if entry is None:
            return None
        entry.expires_at = self._clock() + self._ttl_s
        await self._nc.publish(self.subject(node_id), entry.to_json().encode())
        await self._cache_store(entry)
        log.debug("presence refreshed %s", node_id)
        return entry

    async def query_presence(self, service: str | None = None) -> list[PresenceEntry]:
        """Live entries, pruned of expired records, optionally filtered.

        When a roster KV cache is configured, cached records missing from
        the in-memory view (e.g. after a restart) are merged in, still
        subject to their TTL deadline.
        """
        now = self._clock()
        live = {k: e for k, e in self._entries.items() if e.alive(now)}
        self._entries = live
        for entry in await self._cache_list():
            if entry.node_id not in live and entry.alive(now):
                live[entry.node_id] = entry
        if service is not None:
            live = {k: e for k, e in live.items() if e.service == service}
        return sorted(live.values(), key=lambda e: e.node_id)

    #: Backwards-compatible alias for the pre-$SRV method name.
    async def query(self, service: str | None = None) -> list[PresenceEntry]:
        return await self.query_presence(service=service)

    # -- roster KV cache layer ------------------------------------------
    async def _cache_store(self, entry: PresenceEntry) -> None:
        if self._kv is None:
            return
        try:
            put = getattr(self._kv, "put", None)
            if put is None:
                put = self._kv.store
            await put(f"{CACHE_KEY_PREFIX}{entry.node_id}", entry.to_json().encode())
        except Exception as exc:  # cache miss must never break presence
            log.debug("presence cache store failed for %s: %s", entry.node_id, exc)

    async def _cache_list(self) -> list[PresenceEntry]:
        if self._kv is None:
            return []
        try:
            records = await self._kv.keys(prefix=CACHE_KEY_PREFIX)
            out: list[PresenceEntry] = []
            for key in records:
                value = await self._kv.get(key)
                if not value:
                    continue
                data = json.loads(bytes(value))
                out.append(
                    PresenceEntry(
                        node_id=data["node_id"],
                        service=data["service"],
                        capabilities=list(data.get("capabilities", [])),
                        expires_at=float(data.get("expires_at", 0.0)),
                    )
                )
            return out
        except Exception as exc:  # cache miss must never break presence
            log.debug("presence cache list failed: %s", exc)
            return []

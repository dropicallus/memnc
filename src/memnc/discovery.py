"""Service discovery via the NATS micro-service API ($SRV endpoints).

Roadmap E11 (security and trust): presence and discovery use the NATS
micro-service API. A service registers its endpoint under a ``$SRV``
subject; clients resolve a service by sending a short, timeout-bounded
request against that subject. If the service does not answer, discovery
falls back to the last known endpoint cached in the roster KV bucket
(:data:`ROSTER_BUCKET`) — the roster stays the cache layer, not the
source of truth. The NATS connection is injected so unit tests can pass a
fake and no live server is required.

The Synadia Agent Protocol draft is an optional interop profile for peer
messaging; it is not a dependency of this module. Discovery relies solely
on the NATS micro-service API (``$SRV`` endpoints) and the roster KV
cache fallback described above.
"""

from __future__ import annotations

import copy as _copy
import json
import logging
import time
from dataclasses import asdict, dataclass
from typing import Any

from .presence import SRV_PREFIX
from .schema import ROSTER_BUCKET

log = logging.getLogger(__name__)

#: Subject suffix probed on a service endpoint (see ``$SRV`` semantics).
DISCOVERY_ENDPOINT = "discover"
#: Prefix used for per-service cache keys in the roster KV bucket.
CACHE_KEY_PREFIX = f"svc.{DISCOVERY_ENDPOINT}."
#: Default request timeout (seconds) for probes and service calls.
DEFAULT_TIMEOUT = 5.0


@dataclass
class ServiceEndpoint:
    """One discovered (or cached) service endpoint."""

    name: str
    subject: str
    reachable: bool = False
    cached: bool = False
    resolved_at: float = 0.0

    def to_json(self) -> str:
        return json.dumps(asdict(self))

    @classmethod
    def from_json(cls, raw: str | bytes) -> ServiceEndpoint:
        data = json.loads(raw)
        return cls(**{k: v for k, v in data.items() if k in cls.__dataclass_fields__})


class ServiceDiscovery:
    """Resolve and call NATS ``$SRV`` services, with roster KV as cache."""

    def __init__(
        self,
        nc: Any | None = None,
        bus: Any | None = None,
        kv: Any | None = None,
        request_timeout: float = DEFAULT_TIMEOUT,
    ):
        """Accept a raw nats-aio client, the bus wrapper (``bus.nc``), or both.

        ``kv`` optionally overrides the roster KV bucket; otherwise the bus
        wrapper's roster bucket (``ROSTER_BUCKET``) is used.
        """
        if bus is not None and nc is None:
            nc = getattr(bus, "nc", None)
        self._nc = nc
        self._bus = bus
        self._kv = kv
        self.request_timeout = request_timeout
        self._endpoints: dict[str, ServiceEndpoint] = {}
        self._services: list[str] = []

    # -- registration ------------------------------------------------------
    def register_service(self, name: str, subject: str | None = None) -> None:
        """Declare a service by name; the endpoint subject defaults to ``$SRV.<name>.discover``."""
        if name not in self._services:
            self._services.append(name)
        if subject is None:
            subject = f"{SRV_PREFIX}.{name}.{DISCOVERY_ENDPOINT}"
        current = self._endpoints.get(name)
        if current is None:
            self._endpoints[name] = ServiceEndpoint(name=name, subject=subject)
        elif not subject == current.subject:
            current.subject = subject

    @property
    def services(self) -> list[str]:
        return list(self._services)

    # -- roster KV cache ---------------------------------------------------
    async def _roster(self) -> Any | None:
        if self._kv is not None:
            return self._kv
        if self._bus is None:
            return None
        ensure = getattr(self._bus, "ensure_roster", None)
        if ensure is not None:
            await ensure()
        self._kv = getattr(self._bus, "_roster", None)
        return self._kv

    async def refresh_cache(self) -> int:
        """Mirror currently known endpoints into the roster KV bucket."""
        kv = await self._roster()
        if kv is None:
            log.debug("no roster KV available; skipping discovery cache refresh")
            return 0
        stored = 0
        for name, endpoint in self._endpoints.items():
            endpoint.resolved_at = time.time()
            await kv.put(f"{CACHE_KEY_PREFIX}{name}", endpoint.to_json().encode())
            stored += 1
        log.info("refreshed discovery cache for %d service(s) in %s", stored, ROSTER_BUCKET)
        return stored

    async def cached_endpoints(self) -> dict[str, ServiceEndpoint]:
        """Return the endpoints stored in the roster KV cache."""
        kv = await self._roster()
        result: dict[str, ServiceEndpoint] = {}
        if kv is None:
            return result
        keys = await kv.keys(prefix=CACHE_KEY_PREFIX)
        for key in keys or []:
            entry = await kv.get(key)
            raw = getattr(entry, "value", None)
            if raw is None:
                continue
            try:
                endpoint = ServiceEndpoint.from_json(raw)
            except (ValueError, TypeError) as exc:
                log.warning("dropping malformed cache entry %r: %s", key, exc)
                continue
            endpoint.cached = True
            result[endpoint.name] = endpoint
        return result

    # -- discovery ---------------------------------------------------------
    async def discover_services(self, names: list[str] | None = None) -> list[ServiceEndpoint]:
        """Probe registered services via ``$SRV`` requests; fall back to the roster cache.

        Returns one :class:`ServiceEndpoint` per service: reachable when the
        ``$SRV`` probe got an answer, otherwise the last cached endpoint (or
        an unreachable placeholder when nothing is cached).
        """
        targets = names if names is not None else self._services
        results: list[ServiceEndpoint] = []
        cache = await self.cached_endpoints()
        for name in targets:
            if name not in self._endpoints:
                self.register_service(name)
            endpoint = self._endpoints[name]
            probe = await self._probe(endpoint.subject)
            if probe is not None:
                endpoint.reachable = True
                endpoint.cached = False
                endpoint.resolved_at = time.time()
            else:
                cached = cache.get(name)
                if cached is not None:
                    log.info(
                        "service %s unreachable; using cached endpoint %s", name, cached.subject
                    )
                    fallback = _copy.deepcopy(endpoint)
                    fallback.subject = cached.subject
                    fallback.reachable = False
                    fallback.cached = True
                    results.append(fallback)
                    continue
                endpoint.reachable = False
                endpoint.cached = False
            results.append(endpoint)
        return results

    async def _probe(self, subject: str) -> bytes | None:
        """Send the short ``$SRV`` probe request; ``None`` when no service answers."""
        nc = self._nc
        if nc is None:
            return None
        try:
            msg = await nc.request(subject, b"", timeout=self.request_timeout)
        except TimeoutError:
            log.debug("no answer for $SRV probe %s", subject)
            return None
        except Exception as exc:  # noqa: BLE001 - probes must never crash callers
            log.debug("$SRV probe %s failed: %s", subject, exc)
            return None
        return getattr(msg, "data", None)

    # -- calls -------------------------------------------------------------
    async def call_service(
        self, name: str, payload: Any, timeout: float | None = None
    ) -> Any | None:
        """Request a discovered service endpoint with a JSON payload.

        Returns the parsed JSON response, or ``None`` when the service is
        unknown, unreachable, or answers with a non-JSON body.
        """
        endpoint = self._endpoints.get(name)
        if endpoint is None:
            cache = await self.cached_endpoints()
            endpoint = cache.get(name)
            if endpoint is None:
                log.warning("no known endpoint for service %r", name)
                return None
            self._endpoints[name] = endpoint
        body = json.dumps(payload).encode()
        nc = self._nc
        if nc is None:
            log.warning("no NATS connection; cannot call service %r", name)
            return None
        try:
            msg = await nc.request(endpoint.subject, body, timeout=timeout or self.request_timeout)
        except TimeoutError:
            log.warning("service call to %r timed out", name)
            return None
        except Exception as exc:  # noqa: BLE001 - callers decide how to retry
            log.warning("service call to %r failed: %s", name, exc)
            return None
        endpoint.reachable = True
        raw = getattr(msg, "data", b"") or b""
        try:
            return json.loads(raw)
        except (ValueError, TypeError):
            log.debug("service %r returned non-JSON payload", name)
            return raw

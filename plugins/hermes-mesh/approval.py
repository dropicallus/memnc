"""Hermes approval bridge (Roadmap E8): the second approval surface.

Telegram stays the primary approval surface; this module forwards a pending
model request to Hermes over the bus and waits for the decision that Hermes
publishes back. It is dependency-injected on purpose: the bus client is handed
in (any object with ``publish`` / ``subscribe``), so tests run against a fake
and no live NATS is required. NATS itself is imported lazily, only inside the
enabled path.

Contract with the bus client (duck-typed):

* ``async publish(subject: str, payload: bytes) -> None``
* ``subscribe(subject: str)`` -> async iterator yielding ``bytes`` messages

Security contract: a timeout never auto-approves. When no decision arrives in
time, :meth:`HermesApprovalSurface.await_decision` returns ``None`` and the
request stays ``pending``.
"""

from __future__ import annotations

import asyncio
import json
import os
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from typing import Any, Protocol

ENABLED_ENV = "HERMES_APPROVAL_ENABLED"
SUBJECT_ENV = "HERMES_APPROVAL_SUBJECT"
DECISION_SUBJECT_ENV = "HERMES_APPROVAL_DECISION_SUBJECT"

DEFAULT_REQUEST_SUBJECT = "mem.hermes.approval.request"
DEFAULT_DECISION_SUBJECT = "mem.hermes.approval.decision"

_ENABLED_TRUE = {"1", "true", "yes", "on"}


class BusLike(Protocol):
    """Minimal bus surface this module needs; satisfied by the real Bus shim."""

    async def publish(self, subject: str, payload: bytes) -> None: ...

    def subscribe(self, subject: str) -> AsyncIterator[bytes]: ...


def _flag_enabled() -> bool:
    return os.environ.get(ENABLED_ENV, "").strip().lower() in _ENABLED_TRUE


@dataclass
class HermesApprovalSurface:
    """Forwards approval requests to Hermes and waits for the decision back.

    Disabled unless ``HERMES_APPROVAL_ENABLED`` is explicitly on *and* a bus
    client is injected; every entry point is then a no-op that publishes
    nothing and reports ``status="disabled"``.
    """

    bus: BusLike | None = None
    request_subject: str = DEFAULT_REQUEST_SUBJECT
    decision_subject: str = DEFAULT_DECISION_SUBJECT
    enabled: bool | None = None  # None -> read the environment flag
    timeout: float = 5.0
    _pending: dict[str, dict[str, Any]] = field(default_factory=dict, repr=False)

    @property
    def is_enabled(self) -> bool:
        if self.enabled is not None:
            return bool(self.enabled) and self.bus is not None
        return _flag_enabled() and self.bus is not None

    # -- entry point: forward one approval request to Hermes ----------------

    async def forward_approval(self, request: dict[str, Any]) -> dict[str, Any]:
        """Publish a pending model request to the Hermes subject.

        Returns a result dict; on the disabled surface it is a no-op that
        publishes nothing. Never blocks on the decision - use
        :meth:`await_decision` for that.
        """
        if not self.is_enabled:
            return {"ok": False, "status": "disabled", "request_id": request.get("request_id")}
        request_id = str(request.get("request_id", ""))
        self._pending[request_id] = {"status": "pending", "request": request}
        envelope = {
            "event": "approval.request",
            "request_id": request_id,
            "request": request,
        }
        await self.bus.publish(  # type: ignore[union-attr]
            self.request_subject, json.dumps(envelope).encode()
        )
        return {"ok": True, "status": "pending", "request_id": request_id}

    # -- entry point: wait for the decision Hermes publishes back -----------

    async def await_decision(
        self, request_id: str, timeout: float | None = None
    ) -> dict[str, Any] | None:
        """Wait up to ``timeout`` seconds for the decision on the decision
        subject. Returns the decision record, or ``None`` on timeout - a
        timeout never auto-approves; the request stays ``pending``.
        """
        if not self.is_enabled:
            return None
        effective = self.timeout if timeout is None else timeout
        try:
            async with asyncio.timeout(effective):
                async for message in self.bus.subscribe(self.decision_subject):  # type: ignore[union-attr]
                    decision = _decode_decision(message, request_id)
                    if decision is None:
                        continue
                    entry = self._pending.get(request_id, {"status": "pending"})
                    entry.update(status=decision["status"], decided_by=decision.get("decided_by", ""))
                    self._pending[request_id] = entry
                    return decision
        except TimeoutError:
            return None

    # -- convenience: apply a decision that arrived out of band --------------

    def apply_decision(self, request_id: str, status: str, decided_by: str = "") -> bool:
        """Record a decision locally (used when the decision arrives via a
        different transport). False when unknown or the surface is disabled."""
        if not self.is_enabled:
            return False
        if request_id not in self._pending:
            return False
        self._pending[request_id].update(status=status, decided_by=decided_by)
        return True

    def pending(self, request_id: str) -> dict[str, Any] | None:
        return self._pending.get(request_id)


def _decode_decision(message: bytes, request_id: str) -> dict[str, Any] | None:
    """Parse a decision message; ignore anything that is not our request."""
    try:
        data = json.loads(message)
    except (json.JSONDecodeError, TypeError, ValueError):
        return None
    if str(data.get("request_id", "")) != request_id:
        return None
    status = str(data.get("status", ""))
    if status not in {"approved", "rejected"}:
        return None
    return {"request_id": request_id, "status": status, "decided_by": str(data.get("decided_by", ""))}


def from_env(bus: BusLike | None = None) -> HermesApprovalSurface:
    """Build a surface from environment configuration. No config -> disabled."""
    return HermesApprovalSurface(
        bus=bus,
        request_subject=os.environ.get(SUBJECT_ENV, DEFAULT_REQUEST_SUBJECT),
        decision_subject=os.environ.get(DECISION_SUBJECT_ENV, DEFAULT_DECISION_SUBJECT),
    )

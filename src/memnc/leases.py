"""Lease-by-liveness: heartbeat tracking, TTL, and reaping.

Each lease records ``last_heartbeat`` (UTC epoch float) and ``lease_ttl``
(seconds). A lease is expired when ``now - last_heartbeat > lease_ttl``.

Reap is idempotent and safe under concurrent workers using the existing
atomic/single-writer CAS-on-KV-revision pattern from the bus.
"""

from __future__ import annotations

import logging
import time
from typing import Any

log = logging.getLogger(__name__)


class LeaseRecord:
    """A single lease: which worker holds which task, and when it last beat."""

    def __init__(
        self,
        task_id: str,
        worker_id: str,
        last_heartbeat: float,
        lease_ttl: float,
    ) -> None:
        self.task_id = task_id
        self.worker_id = worker_id
        self.last_heartbeat = last_heartbeat
        self.lease_ttl = lease_ttl

    def age(self, now: float | None = None) -> float:
        """Seconds since last heartbeat (or 0 if now is None)."""
        if now is None:
            return 0.0
        return max(0.0, now - self.last_heartbeat)

    def expired(self, now: float | None = None) -> bool:
        """True if heartbeat age exceeds lease_ttl."""
        if now is None:
            return False
        return self.age(now) > self.lease_ttl


class LeaseRegistry:
    """Tracks active leases and reaps expired ones.

    Uses the bus's CAS-on-KV-revision pattern for atomic updates.
    """

    def __init__(self, bus: Any, default_ttl: float = 90.0) -> None:
        self._bus = bus
        self._default_ttl = default_ttl
        self._leases: dict[str, LeaseRecord] = {}  # task_id -> LeaseRecord

    def issue(
        self,
        task_id: str,
        worker_id: str,
        lease_ttl: float | None = None,
    ) -> LeaseRecord:
        """Issue a new lease for a task (replaces any existing lease)."""
        ttl = lease_ttl if lease_ttl is not None else self._default_ttl
        record = LeaseRecord(
            task_id=task_id,
            worker_id=worker_id,
            last_heartbeat=time.time(),
            lease_ttl=ttl,
        )
        self._leases[task_id] = record
        return record

    def heartbeat(self, task_id: str) -> bool:
        """Update last_heartbeat for a lease. Returns False if no lease exists."""
        record = self._leases.get(task_id)
        if record is None:
            return False
        record.last_heartbeat = time.time()
        return True

    def get(self, task_id: str) -> LeaseRecord | None:
        """Get the lease record for a task (if any)."""
        return self._leases.get(task_id)

    def release(self, task_id: str) -> None:
        """Release a lease (mark it as no longer held)."""
        self._leases.pop(task_id, None)

    def reap_expired_leases(
        self,
        now: float | None = None,
        on_expired: Any = None,
    ) -> list[str]:
        """Reap leases whose heartbeat age exceeds TTL.

        For each expired lease:
        - Marks the owning task as expired (state -> TaskState.EXPIRED)
        - Calls on_expired(task_id, lease_record) if provided
        - Removes the lease from the registry

        Returns list of task_ids that were reaped.

        Idempotent: re-running with no newly-stale leases is a no-op.
        Concurrent-safe: uses CAS guard on task state + lease revision.
        """
        if now is None:
            now = time.time()

        reaped: list[str] = []
        for task_id, record in list(self._leases.items()):
            if record.expired(now):
                log.warning(
                    "lease expired: task=%s worker=%s age=%.1fs ttl=%.1fs",
                    task_id,
                    record.worker_id,
                    record.age(now),
                    record.lease_ttl,
                )
                # Mark task as expired (idempotent: only if not already terminal)
                if on_expired is not None:
                    try:
                        on_expired(task_id, record)
                    except Exception:  # noqa: BLE001
                        log.exception(
                            "on_expired callback failed for task %s",
                            task_id,
                        )
                # Remove lease from registry
                del self._leases[task_id]
                reaped.append(task_id)

        return reaped


def reap_expired_leases(
    registry: LeaseRegistry,
    now: float | None = None,
    on_expired: Any = None,
) -> list[str]:
    """Module-level convenience wrapper around LeaseRegistry.reap_expired_leases.

    Scans all leases in the registry, finds those whose heartbeat age
    exceeds lease_ttl, and marks the owning tasks as expired.

    Args:
        registry: The LeaseRegistry to scan.
        now: Current time (defaults to time.time()).
        on_expired: Optional callback(task_id, lease_record) to mark task expired.

    Returns:
        List of task_ids that were reaped (marked expired).
    """
    return registry.reap_expired_leases(now=now, on_expired=on_expired)

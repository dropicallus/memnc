"""SSH broker — keys live only here; every use needs a human approval.

Worker containers never hold SSH private keys. A worker that wants remote
access submits a request (target host, command summary, requester node);
the request is parked in a pending store and stays inert until an explicit
human decision arrives via Telegram callback or the CLI hook. Approvals are
single-use: one approval authorizes exactly one execution, after which the
request is consumed. Pending requests expire after a TTL and can never be
approved past that point.

Design notes:
- Stdlib only. Importing this module never touches the network; the
  optional default runner shells out to ``ssh`` only at execute time.
- The audit log (``audit.jsonl``) is append-only: request, decision and
  execution events are never rewritten or removed.
- State (``requests.json``) is rewritten atomically after every mutation so
  the pending store survives restarts; the audit log only ever appends.
- Callback data is untrusted input: ``handle_telegram_callback`` parses a
  strict ``ssh:<request_id>:approve|deny`` shape and ignores everything
  else.
- The broker holds no key material itself; keys are configured out-of-band
  on the broker host (``~/.ssh``), and ``public_view`` of a request never
  contains credentials.
"""

from __future__ import annotations

import json
import logging
import subprocess
import threading
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)

STATUS_PENDING = "PENDING"
STATUS_APPROVED = "APPROVED"
STATUS_DENIED = "DENIED"
STATUS_EXPIRED = "EXPIRED"
STATUS_EXECUTED = "EXECUTED"

DEFAULT_TTL_SECONDS = 900.0
CALLBACK_PREFIX = "ssh:"

TERMINAL_STATUSES = frozenset(
    {STATUS_DENIED, STATUS_EXPIRED, STATUS_EXECUTED}
)

# A request runner takes (target_host, command) and returns (exit_code,
# output). Tests inject fakes; the default shells out to ssh.
SshRunner = Callable[[str, str], tuple[int, str]]


class BrokerError(Exception):
    """Base class for broker errors."""


class RequestNotFound(BrokerError):
    """No request with the given id exists."""


class RequestNotExecutable(BrokerError):
    """A request cannot be executed (not approved, expired, consumed)."""


def _now() -> float:
    return time.time()


def _default_runner(target_host: str, command: str) -> tuple[int, str]:
    """Last-resort runner: real ssh on the broker host (network at call
    time, never at import). Production deployments usually inject their own
    runner or restrict this via the host's ssh config."""
    proc = subprocess.run(  # noqa: S603 - argv list, no shell
        ["ssh", "-o", "BatchMode=yes", target_host, command],
        capture_output=True,
        text=True,
        timeout=60,
    )
    return proc.returncode, (proc.stdout or "") + (proc.stderr or "")


@dataclass
class SSHRequest:
    """One parked SSH-use request. Immutable fields except ``status``
    transitions driven by the broker."""

    request_id: str
    target_host: str
    command: str
    requester: str
    created_at: float
    ttl_seconds: float
    task_id: str = ""
    status: str = STATUS_PENDING
    decided_by: str | None = None
    decided_at: float | None = None
    decision_note: str = ""
    exit_code: int | None = None
    executed_at: float | None = None

    def expires_at(self) -> float:
        return self.created_at + self.ttl_seconds

    def is_expired(self, now: float | None = None) -> bool:
        return (
            self.status == STATUS_PENDING
            and (now if now is not None else _now()) >= self.expires_at()
        )

    def public_view(self) -> dict[str, Any]:
        """Safe dict for logs, UI and API responses. Contains no key
        material and no environment secrets — the broker never stores any,
        and this projection must stay that way."""
        return {
            "request_id": self.request_id,
            "target_host": self.target_host,
            "command": self.command,
            "requester": self.requester,
            "task_id": self.task_id,
            "created_at": self.created_at,
            "expires_at": self.expires_at(),
            "status": self.status,
            "decided_by": self.decided_by,
            "decision_note": self.decision_note,
        }

    def to_dict(self) -> dict[str, Any]:
        """Full persistence form (same as public view plus internals)."""
        d = self.public_view()
        d.update(
            {
                "ttl_seconds": self.ttl_seconds,
                "decided_at": self.decided_at,
                "exit_code": self.exit_code,
                "executed_at": self.executed_at,
            }
        )
        return d

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> SSHRequest:
        return cls(
            request_id=d["request_id"],
            target_host=d["target_host"],
            command=d["command"],
            requester=d["requester"],
            task_id=d.get("task_id", ""),
            created_at=float(d["created_at"]),
            ttl_seconds=float(d["ttl_seconds"]),
            status=d.get("status", STATUS_PENDING),
            decided_by=d.get("decided_by"),
            decided_at=d.get("decided_at"),
            decision_note=d.get("decision_note", ""),
            exit_code=d.get("exit_code"),
            executed_at=d.get("executed_at"),
        )


class SSHBroker:
    """Pending-store + approval gateway for SSH use.

    Lifecycle: submit() -> PENDING -> approve_request()/deny_request()
    (human, via Telegram or CLI) -> execute() consumes a single approval.
    PENDING requests whose TTL elapses transition to EXPIRED on the next
    access and can never be approved afterwards.
    """

    def __init__(
        self,
        state_dir: str | Path,
        runner: SshRunner | None = None,
        default_ttl_seconds: float = DEFAULT_TTL_SECONDS,
    ) -> None:
        self._state_dir = Path(state_dir)
        self._state_dir.mkdir(parents=True, exist_ok=True)
        self._requests_path = self._state_dir / "requests.json"
        self._audit_path = self._state_dir / "audit.jsonl"
        self._runner: SshRunner = runner if runner is not None else _default_runner
        self._default_ttl = float(default_ttl_seconds)
        self._lock = threading.RLock()
        self._requests: dict[str, SSHRequest] = {}
        self._load()

    # ------------------------------------------------------------------
    # persistence
    # ------------------------------------------------------------------

    def _load(self) -> None:
        if not self._requests_path.exists():
            return
        try:
            data = json.loads(self._requests_path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError) as exc:
            log.warning("corrupt request store %s: %s", self._requests_path, exc)
            return
        self._requests = {
            r["request_id"]: SSHRequest.from_dict(r) for r in data.get("requests", [])
        }

    def _save(self) -> None:
        payload = {"requests": [r.to_dict() for r in self._requests.values()]}
        tmp = self._requests_path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        tmp.replace(self._requests_path)

    def _audit(self, event: str, req: SSHRequest, **extra: Any) -> None:
        """Append one event to the audit log. Append-only: never rewrite."""
        record = {
            "ts": _now(),
            "event": event,
            "request_id": req.request_id,
            "target_host": req.target_host,
            "requester": req.requester,
            **extra,
        }
        with self._audit_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, sort_keys=True) + "\n")

    # ------------------------------------------------------------------
    # core API
    # ------------------------------------------------------------------

    def submit(
        self,
        target_host: str,
        command: str,
        requester: str,
        ttl_seconds: float | None = None,
        task_id: str = "",
    ) -> SSHRequest:
        """Park a new SSH-use request as PENDING. No key material is
        carried; the broker executes later with its own keys."""
        if not target_host or not command or not requester:
            raise BrokerError("target_host, command and requester are required")
        req = SSHRequest(
            request_id=uuid.uuid4().hex[:12],
            target_host=target_host,
            command=command,
            requester=requester,
            task_id=task_id,
            created_at=_now(),
            ttl_seconds=float(
                ttl_seconds if ttl_seconds is not None else self._default_ttl
            ),
        )
        with self._lock:
            self._requests[req.request_id] = req
            self._save()
            self._audit("request", req, status=req.status)
        log.info("ssh request %s parked: %s@%s", req.request_id, requester, target_host)
        return req

    def get(self, request_id: str) -> SSHRequest:
        with self._lock:
            req = self._requests.get(request_id)
            if req is None:
                raise RequestNotFound(request_id)
            self._expire_if_due(req)
            return req

    def pending(self) -> list[SSHRequest]:
        with self._lock:
            live = [
                r for r in self._requests.values() if r.status == STATUS_PENDING
            ]
            changed = False
            for req in live:
                if self._expire_if_due(req):
                    changed = True
            if changed:
                self._save()
            return [r for r in live if r.status == STATUS_PENDING]

    def all_requests(self) -> list[SSHRequest]:
        with self._lock:
            return list(self._requests.values())

    def _expire_if_due(self, req: SSHRequest) -> bool:
        """Expire a PENDING request past its TTL. Returns True if the
        status changed. Caller holds the lock."""
        if req.is_expired():
            req.status = STATUS_EXPIRED
            req.decided_at = _now()
            req.decision_note = "TTL expired"
            self._audit("expire", req, status=STATUS_EXPIRED)
            return True
        return False

    def sweep_expired(self) -> list[SSHRequest]:
        """Force-expire all overdue pending requests; returns the newly
        expired ones. Useful for a periodic housekeeping job."""
        expired: list[SSHRequest] = []
        with self._lock:
            for req in self._requests.values():
                if self._expire_if_due(req):
                    expired.append(req)
            if expired:
                self._save()
        return expired

    # ------------------------------------------------------------------
    # human decisions (Telegram callback path and CLI hook both land here)
    # ------------------------------------------------------------------

    def approve_request(
        self, request_id: str, approver: str, note: str = ""
    ) -> SSHRequest:
        """Record an explicit human approval. One approval = one use:
        the request moves to APPROVED and ``execute`` consumes it."""
        if not approver:
            raise BrokerError("an approver identity is required")
        with self._lock:
            req = self._requests.get(request_id)
            if req is None:
                raise RequestNotFound(request_id)
            self._expire_if_due(req)
            if req.status != STATUS_PENDING:
                raise RequestNotExecutable(
                    f"request {request_id} is {req.status}, cannot approve"
                )
            req.status = STATUS_APPROVED
            req.decided_by = approver
            req.decided_at = _now()
            req.decision_note = note
            self._save()
            self._audit("approve", req, approver=approver, note=note)
        log.info("ssh request %s approved by %s", request_id, approver)
        return req

    def deny_request(
        self, request_id: str, approver: str, note: str = ""
    ) -> SSHRequest:
        """Record an explicit human denial. Terminal: the request can
        never be executed or re-approved."""
        if not approver:
            raise BrokerError("an approver identity is required")
        with self._lock:
            req = self._requests.get(request_id)
            if req is None:
                raise RequestNotFound(request_id)
            self._expire_if_due(req)
            if req.status != STATUS_PENDING:
                raise RequestNotExecutable(
                    f"request {request_id} is {req.status}, cannot deny"
                )
            req.status = STATUS_DENIED
            req.decided_by = approver
            req.decided_at = _now()
            req.decision_note = note
            self._save()
            self._audit("deny", req, approver=approver, note=note)
        log.info("ssh request %s denied by %s", request_id, approver)
        return req

    def execute(self, request_id: str) -> tuple[int, str]:
        """Run an APPROVED request exactly once. Any other state (pending,
        denied, expired, already executed) raises RequestNotExecutable, so
        approvals are never reusable."""
        with self._lock:
            req = self._requests.get(request_id)
            if req is None:
                raise RequestNotFound(request_id)
            if req.status == STATUS_PENDING and req.is_expired():
                self._expire_if_due(req)
                self._save()
            if req.status != STATUS_APPROVED:
                raise RequestNotExecutable(
                    f"request {request_id} is {req.status}, not approved for execution"
                )
            req.status = STATUS_EXECUTED
            req.executed_at = _now()
            self._save()
            self._audit("execute_begin", req, approver=req.decided_by)
        exit_code, output = self._runner(req.target_host, req.command)
        with self._lock:
            req.exit_code = exit_code
            self._save()
            self._audit(
                "execute_end", req, approver=req.decided_by, exit_code=exit_code
            )
        return exit_code, output

    # ------------------------------------------------------------------
    # Telegram approval callback path
    # ------------------------------------------------------------------

    def handle_callback(self, callback_data: str, approver: str) -> str:
        """Handle one Telegram inline-button callback. ``callback_data``
        is untrusted: only the strict shape ``ssh:<request_id>:approve|deny``
        is accepted, everything else is ignored. ``approver`` is the
        authenticated Telegram identity (chat id) the observer resolved.
        Returns the answer text to show/edit in the chat."""
        parsed = parse_callback(callback_data)
        if parsed is None:
            return "Unrecognized approval button."
        request_id, action = parsed
        try:
            if action == "approve":
                req = self.approve_request(request_id, approver=approver)
                return f"Approved SSH use {req.request_id} ({req.target_host})."
            req = self.deny_request(request_id, approver=approver)
            return f"Denied SSH use {req.request_id}."
        except RequestNotFound:
            return f"Unknown SSH request {request_id}."
        except RequestNotExecutable as exc:
            return str(exc)


def parse_callback(data: str) -> tuple[str, str] | None:
    """Parse callback_data into (request_id, action). Malformed data or an
    unknown action returns None — callback_data is untrusted input."""
    if not data or not data.startswith(CALLBACK_PREFIX):
        return None
    parts = data.split(":")
    if len(parts) != 3:
        return None
    prefix, request_id, action = parts
    if prefix != CALLBACK_PREFIX.rstrip(":"):
        return None
    if not request_id or action not in ("approve", "deny"):
        return None
    return request_id, action


def handle_telegram_callback(
    broker: SSHBroker, callback_data: str, approver: str
) -> str:
    """Entry point for the Telegram observer: route one SSH approval
    callback into the broker. Same strict parsing as the method form."""
    return broker.handle_callback(callback_data, approver=approver)

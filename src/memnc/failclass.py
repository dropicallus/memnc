"""Failure classification (15.4.3, error-aware retry).

One-shot retries restart the full pipeline on the same broken route. The
first slice of the durable-tasks design classifies WHY a step failed so the
orchestrator can rotate the role's model instead of re-picking the one that
cannot do the job:

- ``timeout`` — the worker or inference call hit a deadline (a too-slow
  model is also a model-level failure: rotating gives a faster one a try).
- ``server`` — HTTP 5xx / connection errors from the inference backend.
- ``invalid_output`` — the model answered but the output did not validate
  (e.g. the small-model JSON loop).
- ``unknown`` — everything else (classification stays honest; rotation
  never fires on unknown failures).
"""

from __future__ import annotations

from dataclasses import dataclass

TIMEOUT = "timeout"
SERVER = "server"
INVALID_OUTPUT = "invalid_output"
UNKNOWN = "unknown"

# Error-aware retry classes (15.4.3): stable codes plus a retry verdict.
RATE_LIMIT = "rate_limit"            # 429 / quota — wait it out, then retry
BAD_REQUEST = "bad_request"          # 4xx-shaped permanent failures
AUTH = "auth"                        # 401/403 — credentials, no retry helps
MODEL_NOT_FOUND = "model_not_found"  # 404 / "model not found"
UNSUPPORTED_MODEL = "unsupported_model"
INVALID_REQUEST = "invalid_request"
CAS_CONFLICT = "cas_conflict"        # optimistic-lock loser — retryable

# Model-level failures: worth trying a different model for the role.
MODEL_LEVEL_KINDS = frozenset({TIMEOUT, SERVER, INVALID_OUTPUT})

_TIMEOUT_MARKERS = (
    "timed out",
    "timeout",
    "timeouterror",
    "readtimeout",
)
_SERVER_MARKERS = (
    "500",
    "502",
    "503",
    "internal server error",
    "connection refused",
    "connectionerror",
    "connectcallfailed",
    "service unavailable",
)
_INVALID_MARKERS = (
    "no json object found",
    "invalid output",
    "validationerror",
    "validation error",
    "parse error",
    "unparsable",
    "not valid json",
)


def classify_failure(error_text: str | None) -> str:
    """Classify a step-failure error string. Timeout wins over the others:
    a ReadTimeout inside a 500-shaped message is still a deadline failure."""
    text = (error_text or "").lower()
    if not text:
        return UNKNOWN
    if any(m in text for m in _TIMEOUT_MARKERS):
        return TIMEOUT
    if any(m in text for m in _INVALID_MARKERS):
        return INVALID_OUTPUT
    if any(m in text for m in _SERVER_MARKERS):
        return SERVER
    return UNKNOWN


@dataclass(frozen=True)
class FailureClass:
    """Error-aware classification: a stable code, a human-readable reason and
    the retry verdict. ``kind`` reuses the existing string constants above so
    old consumers (model rotation) keep working unchanged."""

    kind: str
    reason: str
    is_retryable: bool


# Retryable failure markers: transient backend/network conditions worth
# another attempt. Ordered after the terminal markers below (checked last).
_RETRYABLE_MARKERS = (
    "429",
    "too many requests",
    "rate limit",
    "ratelimit",
    "502",
    "503",
    "504",
    "internal server error",
    "service unavailable",
    "bad gateway",
    "connection refused",
    "connectionerror",
    "connectcallfailed",
    "connection reset",
    "network is unreachable",
    "unreachable",
    "cas conflict",
    "conflict",
    "revision conflict",
    "retry",
)

# Terminal failure markers: permanent conditions — retrying burns the budget
# and fails identically.
_TERMINAL_MARKERS = (
    "400",
    "bad request",
    "401",
    "403",
    "unauthorized",
    "forbidden",
    "invalid api key",
    "authentication",
    "authorization",
    "404",
    "not found",
    "model not found",
    "model_not_found",
    "unknown model",
    "unsupported model",
    "model not supported",
    "invalid_request",
    "invalid request",
    "invalid argument",
    "bad argument",
    "permission denied",
    "quota exceeded",
    "insufficient quota",
)


def classify_exception(exc: BaseException | None) -> FailureClass:
    """Classify an exception (or a failure string wrapped in an exception) into
    a retryable vs. terminal :class:`FailureClass`.

    Built-in exception types decide first (auth errors, bad requests, timeouts,
    connection errors); anything else falls back to marker matching on the
    message, defaulting to the non-retryable ``unknown`` class so the error is
    always recorded honestly.
    """
    if exc is None:
        return FailureClass(UNKNOWN, "no error recorded", False)

    # Type-first decisions for well-known exception shapes.
    type_name = type(exc).__name__.lower()
    text = f"{type_name}: {exc}".lower()

    if any(k in type_name for k in ("timeout", "deadlineexceeded")) or any(
        m in text for m in _TIMEOUT_MARKERS
    ):
        return FailureClass(TIMEOUT, f"deadline exceeded: {exc}"[:200], True)
    if any(k in type_name for k in ("connectionerror", "connecterror")) or any(
        m in text for m in ("connection refused", "network is unreachable")
    ):
        return FailureClass(SERVER, f"backend connection failed: {exc}"[:200], True)
    if any(k in type_name for k in ("permissionerror", "authenticationerror")) or any(
        m in text for m in ("401", "403", "unauthorized", "forbidden")
    ):
        return FailureClass(AUTH, f"authentication failed: {exc}"[:200], False)
    if type_name in ("valueerror", "typeerror", "invalidargumenterror"):
        return FailureClass(BAD_REQUEST, f"invalid input: {exc}"[:200], False)
    if any(m in text for m in ("invalid request", "invalid argument")):
        return FailureClass(INVALID_REQUEST, f"invalid input: {exc}"[:200], False)

    # Message-marker fallback, terminal first ("404 model not found" must not
    # match a generic retry marker), then retryable.
    if any(m in text for m in _TERMINAL_MARKERS):
        if "model" in text and ("404" in text or "not found" in text or "unknown" in text):
            return FailureClass(MODEL_NOT_FOUND, f"model unavailable: {exc}"[:200], False)
        if "unsupported" in text or "not supported" in text:
            return FailureClass(
                UNSUPPORTED_MODEL, f"model unsupported: {exc}"[:200], False
            )
        if any(m in text for m in ("400", "bad request", "payload too large")):
            return FailureClass(BAD_REQUEST, f"invalid request: {exc}"[:200], False)
        for marker, kind in (
            ("429", RATE_LIMIT),
            ("too many requests", RATE_LIMIT),
            ("rate limit", RATE_LIMIT),
            ("cas conflict", CAS_CONFLICT),
            ("conflict", CAS_CONFLICT),
        ):
            if marker in text:
                return FailureClass(kind, f"transient: {exc}"[:200], True)
        if any(m in text for m in ("500", "502", "503", "504")) or any(
            m in text for m in _SERVER_MARKERS
        ):
            return FailureClass(SERVER, f"backend error: {exc}"[:200], True)
        if any(m in text for m in _INVALID_MARKERS):
            return FailureClass(INVALID_OUTPUT, f"invalid output: {exc}"[:200], True)
        return FailureClass(UNKNOWN, f"unknown failure: {exc}"[:200], False)

    if any(m in text for m in _RETRYABLE_MARKERS):
        return FailureClass(SERVER, f"transient error: {exc}"[:200], True)
    return FailureClass(UNKNOWN, f"unknown failure: {exc}"[:200], False)

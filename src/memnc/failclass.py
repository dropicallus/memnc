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

import re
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

# Typed budget failure kinds. TIMEOUT reuses the existing constant verbatim
# so current callers (rotation, journals) keep working unchanged.
TURN_LIMIT = "turn_limit"
STEP_LIMIT = "step_limit"
EMPTY_ANSWER = "empty_answer"
BUDGET_FAILURES = frozenset({TURN_LIMIT, STEP_LIMIT, TIMEOUT, EMPTY_ANSWER})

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


@dataclass(frozen=True)
class BudgetFailure:
    """A typed budget failure: which limit was hit, on which budget, and how
    much of it was used. ``limit``/``used`` stay ``None`` when the source
    (a bare error string) does not carry the numbers."""

    kind: str
    budget_name: str = ""
    limit: int | None = None
    used: int | None = None
    message: str = ""


_BUDGET_STEP_MARKERS = ("tool step limit", "step limit", "step_limit")
_BUDGET_TURN_MARKERS = ("turn limit", "turn_limit", "turns exceeded")
_BUDGET_TIMEOUT_MARKERS = ("timed out", "timeout exceeded", "deadline exceeded")
_BUDGET_EMPTY_MARKERS = ("empty answer", "empty_answer")


def _budget_text(exc_or_text: BaseException | str | None) -> str:
    if exc_or_text is None:
        return ""
    if isinstance(exc_or_text, BaseException):
        return f"{type(exc_or_text).__name__}: {exc_or_text}".lower()
    return str(exc_or_text).lower()


def classify_budget_failure(
    exc_or_text: BaseException | str | None,
) -> BudgetFailure | None:
    """Map an AgentLimitError-style exception or a worker/agent failure string
    onto a typed :class:`BudgetFailure`, or return ``None`` when nothing
    budget-shaped matches.

    Duck-typing covers exceptions that carry structured attributes
    (``kind``/``budget_name``/``limit``/``used``) or whose class name ends in
    ``LimitError``; free-text failures are matched by marker strings."""
    exc = exc_or_text if isinstance(exc_or_text, BaseException) else None
    text = _budget_text(exc_or_text)
    if not text:
        return None

    # Structured exceptions first: honour explicit attributes when present.
    if exc is not None:
        kind = str(getattr(exc, "kind", "") or "").lower()
        if kind in BUDGET_FAILURES:
            return BudgetFailure(
                kind=kind,
                budget_name=str(getattr(exc, "budget_name", "") or ""),
                limit=getattr(exc, "limit", None),
                used=getattr(exc, "used", None),
                message=str(exc)[:200],
            )

    def _numbers() -> tuple[int | None, int | None]:
        m = re.search(r"limit[^0-9]{0,8}(\d+)", text)
        limit = int(m.group(1)) if m else None
        u = re.search(r"used[^0-9]{0,8}(\d+)", text)
        return limit, (int(u.group(1)) if u else None)

    if any(m in text for m in _BUDGET_EMPTY_MARKERS):
        return BudgetFailure(EMPTY_ANSWER, "completion", message=str(exc or text)[:200])
    if any(m in text for m in _BUDGET_STEP_MARKERS):
        limit, used = _numbers()
        return BudgetFailure(STEP_LIMIT, "steps", limit, used, str(exc or text)[:200])
    if any(m in text for m in _BUDGET_TURN_MARKERS):
        limit, used = _numbers()
        return BudgetFailure(TURN_LIMIT, "turns", limit, used, str(exc or text)[:200])
    if any(m in text for m in _BUDGET_TIMEOUT_MARKERS):
        return BudgetFailure(TIMEOUT, "timeout", message=str(exc or text)[:200])
    return None


@dataclass(frozen=True)
class BudgetExtension:
    """One bounded budget extension: the route budget scaled up once."""

    kind: str
    budget_name: str
    old_limit: int
    new_limit: int
    factor: float


# Kinds that may be extended. EMPTY_ANSWER is not extensible: more of the
# same budget will just burn tokens on the same dead end.
EXTENSIBLE_BUDGETS = frozenset({TURN_LIMIT, STEP_LIMIT, TIMEOUT})

# Default scale factor and absolute ceiling for one extension.
DEFAULT_EXTENSION_FACTOR = 1.5
MAX_EXTENSION_CEILING = {
    "steps": 64,
    "turns": 64,
    "timeout": 3600.0,
}
DEFAULT_EXTENSION_CEILING = 3600.0

# Exactly one extension per task, tracked module-side so the module stays
# dependency-free (no agent/worker imports).
_GRANTED_EXTENSIONS: set[str] = set()


def _reset_extension_grants() -> None:
    """Test seam: forget which tasks already received an extension."""
    _GRANTED_EXTENSIONS.clear()


def budget_extension(
    kind: str,
    profile: dict,
    attempt: int = 0,
    *,
    task_id: str | None = None,
    factor: float | None = None,
    ceiling: float | None = None,
) -> BudgetExtension | None:
    """Return a bounded :class:`BudgetExtension` for ``kind``, or ``None``.

    Exactly one extension per task is granted (``task_id`` keys the module-side
    grant set; fall back to the attempt counter). The per-route budget is read
    from the route ``profile`` (``steps``/``turns``/``timeout`` keys), scaled by
    a bounded factor (default :data:`DEFAULT_EXTENSION_FACTOR`) and clamped by
    an absolute ceiling. ``None`` is returned when the kind is not extensible,
    when an extension was already granted, or when the scaled value would not
    exceed the current limit."""
    if kind not in EXTENSIBLE_BUDGETS:
        return None
    budget_name = {STEP_LIMIT: "steps", TURN_LIMIT: "turns", TIMEOUT: "timeout"}[kind]

    key = task_id if task_id is not None else f"attempt:{attempt}"
    if key in _GRANTED_EXTENSIONS:
        return None

    current = profile.get(budget_name)
    if not isinstance(current, (int, float)) or current <= 0:
        return None
    current = float(current)

    scale = factor if factor is not None else DEFAULT_EXTENSION_FACTOR
    if not isinstance(scale, (int, float)) or scale <= 1.0:
        return None
    cap = ceiling if ceiling is not None else MAX_EXTENSION_CEILING.get(
        budget_name, DEFAULT_EXTENSION_CEILING
    )

    scaled = min(current * float(scale), float(cap))
    if scaled <= current:
        return None

    _GRANTED_EXTENSIONS.add(key)
    new_limit = int(scaled) if budget_name in ("steps", "turns") else scaled
    return BudgetExtension(kind, budget_name, int(current), new_limit, float(scale))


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

    # Budget-shaped failures are typed first; non-budget text falls through to
    # the existing AUTH/SERVER/TIMEOUT logic below unchanged.
    budget = classify_budget_failure(exc)
    if budget is not None:
        return FailureClass(
            budget.kind,
            f"budget failure ({budget.kind}): {budget.message}"[:200],
            True,
        )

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

    # Typed transient kinds before the generic marker fallback: "429 too many
    # requests" is not a 5xx and "no json object found" is not terminal, but
    # both used to land in SERVER/UNKNOWN and lose their retry handling.
    for marker, kind in (
        ("429", RATE_LIMIT),
        ("too many requests", RATE_LIMIT),
        ("rate limit", RATE_LIMIT),
        ("cas conflict", CAS_CONFLICT),
        ("conflict", CAS_CONFLICT),
    ):
        if marker in text:
            return FailureClass(kind, f"transient: {exc}"[:200], True)
    if type_name not in ("valueerror", "typeerror") and any(
        m in text for m in _INVALID_MARKERS
    ):
        return FailureClass(INVALID_OUTPUT, f"invalid output: {exc}"[:200], True)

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

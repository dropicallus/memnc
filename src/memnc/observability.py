"""OpenTelemetry GenAI semantic-convention facade.

Thin, dependency-free facade over OpenTelemetry following the GenAI
semantic conventions (agent/client spans, token usage, cost). The module
imports ``opentelemetry`` lazily and guarded: when the library (or its
SDK) is not installed every primitive degrades to an internal no-op, so
importing :mod:`memnc.observability` never fails and no new dependency is
mandatory.

Exporter selection is opt-in via environment:

* ``MEMNC_OTEL_EXPORTER`` — ``jsonl`` or ``otlp`` (anything else/absent:
  no export, traces stay in-process no-ops).
* ``MEMNC_OTEL_JSONL_PATH`` — destination file for the JSONL exporter;
  defaults to ``memnc-otel.jsonl`` when ``jsonl`` is selected.
* ``MEMNC_MODEL_PRICES_JSON`` — JSON object mapping model name to a price
  table, e.g. ``{"gpt-4o": {"input": 2.5, "output": 10.0}}`` (per 1K
  tokens). Without a price table, cost is never invented and
  :meth:`Observability.record_cost` emits nothing.

The JSONL exporter writes one JSON object per line, one record per span
or metric event.
"""
from __future__ import annotations

import json
import os
import threading
import time
from collections.abc import Mapping
from typing import Any

__all__ = [
    "Observability",
    "Span",
    "get_observability",
    "configure",
]

ENV_EXPORTER = "MEMNC_OTEL_EXPORTER"
ENV_JSONL_PATH = "MEMNC_OTEL_JSONL_PATH"
ENV_PRICES_JSON = "MEMNC_MODEL_PRICES_JSON"
DEFAULT_JSONL_PATH = "memnc-otel.jsonl"

# GenAI semantic-convention attribute names.
ATTR_MODEL = "gen_ai.request.model"
ATTR_USAGE_INPUT = "gen_ai.usage.input_tokens"
ATTR_USAGE_OUTPUT = "gen_ai.usage.output_tokens"
ATTR_COST = "gen_ai.usage.cost"
ATTR_OPERATION = "gen_ai.operation.name"
ATTR_TOKEN_TYPE = "gen_ai.token.type"

COUNTER_TOKENS = "gen_ai.client.token.usage"
HISTOGRAM_TOKENS = "gen_ai.client.token.usage.histogram"
COUNTER_COST = "gen_ai.client.cost"

_NOOP_VALUE = object()


def _load_prices(raw: str | None) -> dict[str, dict[str, float]]:
    """Parse ``MEMNC_MODEL_PRICES_JSON``; never invent prices."""
    if not raw or not raw.strip():
        return {}
    try:
        data = json.loads(raw)
    except (ValueError, TypeError):
        return {}
    if not isinstance(data, dict):
        return {}
    prices: dict[str, dict[str, float]] = {}
    for model, table in data.items():
        if not isinstance(table, dict):
            continue
        clean = {
            str(k): float(v)
            for k, v in table.items()
            if isinstance(v, (int, float))
        }
        if clean:
            prices[str(model)] = clean
    return prices

class Span:
    """Span handle. Falls back to a no-op recorder when no exporter is on.

    Attributes are always recorded locally so callers can assert on them;
    end-of-span events reach the JSONL sink when configured.
    """

    def __init__(self, name: str, attributes: Mapping[str, Any], sink: JsonlSink | None) -> None:
        self.name = name
        self.attributes: dict[str, Any] = dict(attributes)
        self.trace_id = _new_trace_id()
        self.span_id = _new_span_id()
        self._sink = sink
        self._ended = False
        self._otel_span: Any = None

    def set_attribute(self, key: str, value: Any) -> None:
        self.attributes[key] = value

    def end(self) -> None:
        if self._ended:
            return
        self._ended = True
        if self._sink is not None:
            self._sink.write(
                {
                    "kind": "span",
                    "name": self.name,
                    "trace_id": self.trace_id,
                    "span_id": self.span_id,
                    "timestamp": time.time(),
                    "attributes": self.attributes,
                }
            )


def _new_trace_id() -> str:
    try:
        from opentelemetry import trace as _trace

        span = _trace.get_current_span()
        ctx = span.get_span_context()
        if ctx and ctx.is_valid:
            return format(ctx.trace_id, "032x")
    except Exception:
        pass
    return os.urandom(16).hex()


def _new_span_id() -> str:
    return os.urandom(8).hex()


class JsonlSink:
    """Append-only JSONL writer: one JSON object per line/event."""

    def __init__(self, path: str) -> None:
        self.path = path
        self._lock = threading.Lock()

    def write(self, record: Mapping[str, Any]) -> None:
        line = json.dumps(record, default=str, sort_keys=True)
        with self._lock:
            with open(self.path, "a", encoding="utf-8") as fh:
                fh.write(line + "\n")


def _try_real_tracer():
    """Lazily import opentelemetry; return None when unavailable."""
    try:
        from opentelemetry import trace as otel_trace

        return otel_trace.get_tracer("memnc.observability")
    except Exception:
        return None


def _try_real_meter():
    try:
        from opentelemetry import metrics as otel_metrics

        return otel_metrics.get_meter("memnc.observability")
    except Exception:
        return None


class Observability:
    """Facade: GenAI spans, token/cost metrics, opt-in exporters."""

    def __init__(
        self,
        exporter: str | None = None,
        jsonl_path: str | None = None,
        prices: Mapping[str, Any] | None = None,
    ) -> None:
        env_exporter = os.environ.get(ENV_EXPORTER, "")
        self.exporter = (exporter or env_exporter or "").strip().lower()
        if self.exporter not in ("jsonl", "otlp"):
            self.exporter = ""
        self.jsonl_path = jsonl_path or os.environ.get(ENV_JSONL_PATH) or DEFAULT_JSONL_PATH
        if isinstance(prices, Mapping):
            self.prices: dict[str, dict[str, float]] = {
                str(m): {str(k): float(v) for k, v in t.items()}
                for m, t in prices.items()
                if isinstance(t, Mapping)
            }
        else:
            self.prices = _load_prices(os.environ.get(ENV_PRICES_JSON))
        self._sink: JsonlSink | None = None
        self._otlp_tracer = None
        self._otlp_meter = None
        if self.exporter == "jsonl":
            self._sink = JsonlSink(self.jsonl_path)
        elif self.exporter == "otlp":
            # OTLP export requires the SDK; the guarded import degrades to no-op.
            try:
                self._otlp_tracer = _try_real_tracer()
                self._otlp_meter = _try_real_meter()
            except Exception:
                pass

    # -- spans ---------------------------------------------------------
    def start_agent_span(self, task_id: str, role: str) -> Span:
        """Agent span carrying task_id, trace_id and role."""
        attrs = {
            ATTR_OPERATION: "invoke_agent",
            "task_id": str(task_id),
            "role": str(role),
            "trace_id": _new_trace_id(),
        }
        return self._start_span("agent", attrs)

    def start_client_span(self, model: str) -> Span:
        """Client (LLM call) span carrying gen_ai.request.model."""
        attrs = {ATTR_OPERATION: "chat", ATTR_MODEL: str(model)}
        return self._start_span("client", attrs)

    def _start_span(self, kind: str, attrs: dict[str, Any]) -> Span:
        span = Span(f"{kind}:{attrs.get(ATTR_MODEL, '')}".rstrip(":"), attrs, self._sink)
        if self._otlp_tracer is not None:
            try:
                span._otel_span = self._otlp_tracer.start_span(span.name)
            except Exception:
                span._otel_span = None
        return span

    # -- metrics -------------------------------------------------------
    def record_usage(self, span: Span, usage: Mapping[str, Any]) -> dict[str, int]:
        """Map prompt/completion tokens onto GenAI usage attributes."""
        mapped = {
            ATTR_USAGE_INPUT: int(usage.get("prompt_tokens", 0) or 0),
            ATTR_USAGE_OUTPUT: int(usage.get("completion_tokens", 0) or 0),
        }
        span.set_attribute(ATTR_USAGE_INPUT, mapped[ATTR_USAGE_INPUT])
        span.set_attribute(ATTR_USAGE_OUTPUT, mapped[ATTR_USAGE_OUTPUT])
        return mapped

    def record_tokens(self, model: str, input_tokens: int, output_tokens: int) -> None:
        """Token counter/histogram per GenAI conventions."""
        for direction, count in (("input", int(input_tokens)), ("output", int(output_tokens))):
            attrs = {ATTR_MODEL: str(model), ATTR_TOKEN_TYPE: direction}
            self._emit_metric(COUNTER_TOKENS, attrs, count)
            self._emit_metric(HISTOGRAM_TOKENS, attrs, count)

    def record_cost(self, model: str, cost: float | None = None) -> None:
        """Emit cost only when a price table is configured — never invent."""
        if not self.prices:
            return
        table = self.prices.get(str(model))
        if table is None:
            return
        if cost is None:
            return  # no price for this call: do not guess
        self._emit_metric(COUNTER_COST, {ATTR_MODEL: str(model), ATTR_COST: float(cost)}, float(cost))

    def model_cost(self, model: str, input_tokens: int, output_tokens: int) -> float | None:
        """Compute cost from the configured price table, or None."""
        table = self.prices.get(str(model))
        if not table:
            return None
        inp = float(table.get("input", table.get("prompt", 0.0)))
        out = float(table.get("output", table.get("completion", 0.0)))
        return (int(input_tokens) / 1000.0) * inp + (int(output_tokens) / 1000.0) * out

    def _emit_metric(self, name: str, attrs: Mapping[str, Any], value: float) -> None:
        if self._sink is not None:
            self._sink.write(
                {
                    "kind": "metric",
                    "name": name,
                    "timestamp": time.time(),
                    "attributes": dict(attrs),
                    "value": value,
                }
            )
        if self._otlp_meter is not None:
            try:
                counter = self._otlp_meter.create_counter(name)
                counter.add(value, dict(attrs))
            except Exception:
                pass


_OBS: Observability | None = None
_OBS_LOCK = threading.Lock()


def get_observability() -> Observability:
    """Module-level singleton, configured from the environment."""
    global _OBS
    with _OBS_LOCK:
        if _OBS is None:
            _OBS = Observability()
        return _OBS


def configure(exporter: str | None = None, jsonl_path: str | None = None,
              prices: Mapping[str, Any] | None = None) -> Observability:
    """(Re)configure the singleton from arguments and/or environment."""
    global _OBS
    with _OBS_LOCK:
        _OBS = Observability(exporter=exporter, jsonl_path=jsonl_path, prices=prices)
        return _OBS

"""Tests for the OpenTelemetry GenAI facade (memnc.observability)."""

from __future__ import annotations

import json

import pytest

from memnc import observability as obs


@pytest.fixture(autouse=True)
def _reset_singleton(monkeypatch):
    for var in ("MEMNC_OTEL_EXPORTER", "MEMNC_OTEL_JSONL_PATH", "MEMNC_MODEL_PRICES_JSON"):
        monkeypatch.delenv(var, raising=False)
    obs._OBS = None
    yield
    obs._OBS = None


def test_noop_tracer_without_exporter():
    o = obs.Observability()
    span = o.start_agent_span("task-1", "worker")
    span.end()  # must not raise, nothing written anywhere
    assert span.attributes["task_id"] == "task-1"
    assert span.attributes["role"] == "worker"


def test_noop_meter_and_cost_without_prices():
    o = obs.Observability()
    o.record_tokens("gpt-4o", 10, 20)  # no raise
    o.record_cost("gpt-4o", 0.5)  # no price table -> no emission, no raise
    assert o.prices == {}
    assert o.model_cost("gpt-4o", 1, 1) is None


def test_agent_span_attributes():
    o = obs.Observability()
    span = o.start_agent_span("t-42", "critic")
    assert span.attributes["task_id"] == "t-42"
    assert span.attributes["role"] == "critic"
    assert len(span.trace_id) == 32
    span.end()


def test_client_span_sets_model():
    o = obs.Observability()
    span = o.start_client_span("llama-3")
    assert span.attributes["gen_ai.request.model"] == "llama-3"
    span.end()


def test_record_usage_maps_tokens():
    o = obs.Observability()
    span = o.start_client_span("m")
    mapped = o.record_usage(span, {"prompt_tokens": 7, "completion_tokens": 3})
    assert mapped == {"gen_ai.usage.input_tokens": 7, "gen_ai.usage.output_tokens": 3}
    assert span.attributes["gen_ai.usage.input_tokens"] == 7
    assert span.attributes["gen_ai.usage.output_tokens"] == 3
    span.end()


def test_record_cost_emits_only_with_price_table(tmp_path, monkeypatch):
    monkeypatch.setenv(
        "MEMNC_MODEL_PRICES_JSON",
        json.dumps({"m1": {"input": 1.0, "output": 2.0}}),
    )
    o = obs.configure()
    assert "m1" in o.prices
    # unknown model: never invent a price
    o.record_cost("unknown", 0.1)
    # known model with explicit cost: emits
    o.record_cost("m1", 0.125)
    assert o.model_cost("m1", 500, 250) == pytest.approx(1.0)


def test_configure_reads_env(tmp_path, monkeypatch):
    out = tmp_path / "otel.jsonl"
    monkeypatch.setenv("MEMNC_OTEL_EXPORTER", "jsonl")
    monkeypatch.setenv("MEMNC_OTEL_JSONL_PATH", str(out))
    o = obs.configure()
    assert o.exporter == "jsonl"
    assert o.jsonl_path == str(out)


def test_jsonl_exporter_one_record_per_event(tmp_path, monkeypatch):
    out = tmp_path / "events.jsonl"
    monkeypatch.setenv("MEMNC_OTEL_EXPORTER", "jsonl")
    monkeypatch.setenv("MEMNC_OTEL_JSONL_PATH", str(out))
    o = obs.configure()
    span = o.start_agent_span("t-1", "worker")
    o.record_usage(span, {"prompt_tokens": 5, "completion_tokens": 2})
    span.end()
    o.record_tokens("m", 5, 2)
    lines = out.read_text().strip().splitlines()
    assert len(lines) == 1 + 4  # one span + token counter/histogram per direction
    records = [json.loads(line) for line in lines]
    kinds = {r["kind"] for r in records}
    assert kinds == {"span", "metric"}
    span_rec = next(r for r in records if r["kind"] == "span")
    assert span_rec["attributes"]["task_id"] == "t-1"
    metric = next(r for r in records if r["kind"] == "metric")
    assert metric["name"] == obs.COUNTER_TOKENS
    assert metric["attributes"]["gen_ai.request.model"] == "m"


def test_get_observability_singleton():
    a = obs.get_observability()
    b = obs.get_observability()
    assert a is b
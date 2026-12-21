# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""agentarts metric derivation: every metric, its labels and the counting
rules (spec v4 §4)."""

from __future__ import annotations

import logging

import pytest
from agentarts_instrumentation.config import Projection
from agentarts_instrumentation.metrics import get_metric_derivation
from agentarts_instrumentation.openjiuwen import metrics as derivation
from agentarts_instrumentation.openjiuwen.metrics import derive_agentarts_metrics
from agentarts_instrumentation.projection import project_span
from agentarts_instrumentation.semconv import (
    K_CONVERSATION_ID,
    K_ERROR_TYPE,
    K_MODEL_ID,
    K_REQUEST_MODEL,
    K_RESPONSE_MODEL,
    K_SPAN_KIND,
    K_TTFT,
    K_USAGE_CACHE_CREATION,
    K_USAGE_CACHE_READ,
    K_USAGE_INPUT,
    K_USAGE_OUTPUT,
    K_USER_ID,
)
from opentelemetry.sdk.trace import InstrumentationScope, ReadableSpan
from opentelemetry.trace import SpanContext, SpanKind, Status, StatusCode, TraceFlags

OK = Status(StatusCode.OK)
ERROR = Status(StatusCode.ERROR)
SECONDS = 1e-9  # make_span builds start_time=1, end_time=2
DURATION_BUCKETS = (
    "0.01",
    "0.02",
    "0.04",
    "0.08",
    "0.16",
    "0.32",
    "0.64",
    "1.28",
    "2.56",
    "5.12",
    "10.24",
    "20.48",
    "40.96",
    "81.92",
)
TTFT_BUCKETS = (
    "0.001",
    "0.005",
    "0.01",
    "0.02",
    "0.04",
    "0.06",
    "0.08",
    "0.1",
    "0.25",
    "0.5",
    "0.75",
    "1",
    "2.5",
    "5",
    "7.5",
    "10",
)
ERROR_TYPES = {
    "timeout",
    "rate_limit",
    "model_error",
    "tool_error",
    "memory_error",
    "invalid_request",
    "content_blocked",
    "internal_error",
    "unknown",
}
PUBLIC = {K_USER_ID: "user-1", K_CONVERSATION_ID: "session-1"}
AGENT = {"span_kind": "AGENT", "user_id": "user-1", "conversation_id": "session-1"}
LLM = {"span_kind": "LLM", "user_id": "user-1", "conversation_id": "session-1"}
TOOL = {"span_kind": "TOOL", "user_id": "user-1", "conversation_id": "session-1"}
CALL_METRICS = {
    "genai_call_count",
    "genai_call_duration_seconds_sum",
    "genai_call_duration_seconds_bucket",
}


def by_metric(span) -> dict:
    out: dict = {}
    for name, value, labels in derive_agentarts_metrics(span, span.attributes or {}):
        out.setdefault(name, []).append((value, labels))
    return out


def kind_span(make_span, kind: str, attributes: dict | None = None, status=None):
    return make_span(
        attributes={K_SPAN_KIND: kind, **PUBLIC, **(attributes or {})}, status=status
    )


def timed_span(attributes: dict, start_time: int, end_time: int | None) -> ReadableSpan:
    return ReadableSpan(
        name="x",
        context=SpanContext(
            trace_id=1, span_id=2, is_remote=False, trace_flags=TraceFlags.SAMPLED
        ),
        parent=None,
        resource=None,
        attributes=dict(attributes),
        events=[],
        links=[],
        kind=SpanKind.INTERNAL,
        status=None,
        start_time=start_time,
        end_time=end_time,
        instrumentation_scope=None,
    )


def test_agent_root(make_span):
    result = by_metric(kind_span(make_span, "AGENT"))
    assert set(result) == CALL_METRICS
    assert result["genai_call_count"] == [(1, AGENT)]
    assert result["genai_call_duration_seconds_sum"] == [(SECONDS, AGENT)]
    assert result["genai_call_duration_seconds_bucket"] == [
        (1, {**AGENT, "le": le}) for le in DURATION_BUCKETS + ("+Inf",)
    ]


def test_llm_span(make_span):
    span = kind_span(
        make_span,
        "LLM",
        {
            K_MODEL_ID: "deepseek-v4",
            K_RESPONSE_MODEL: "deepseek-v4-2026",
            K_REQUEST_MODEL: "deepseek-v4-2026-12",
            K_USAGE_INPUT: 100,
            K_USAGE_OUTPUT: 20,
            K_USAGE_CACHE_READ: 10,
            K_USAGE_CACHE_CREATION: 2,
            K_TTFT: 300,
        },
        status=OK,
    )
    result = by_metric(span)
    assert set(result) == CALL_METRICS | {
        "genai_time_to_first_token_seconds_sum",
        "genai_time_to_first_token_seconds_bucket",
        "genai_token_usage_count",
    }
    # gen_ai.model.id wins over the response and request models; names are verbatim.
    labels = {**LLM, "model_name": "deepseek-v4"}
    assert result["genai_call_count"] == [(1, labels)]
    assert result["genai_call_duration_seconds_sum"] == [(SECONDS, labels)]
    assert result["genai_call_duration_seconds_bucket"] == [
        (1, {**labels, "le": le}) for le in DURATION_BUCKETS + ("+Inf",)
    ]
    assert result["genai_time_to_first_token_seconds_sum"] == [(0.3, labels)]
    # 0.3 s falls into every TTFT bucket from 0.5 up, plus +Inf.
    assert result["genai_time_to_first_token_seconds_bucket"] == [
        (1, {**labels, "le": le}) for le in TTFT_BUCKETS[9:] + ("+Inf",)
    ]
    assert result["genai_token_usage_count"] == [
        (100, {**labels, "usage_type": "input"}),
        (20, {**labels, "usage_type": "output"}),
        (10, {**labels, "usage_type": "cache_read"}),
        (2, {**labels, "usage_type": "cache_creation"}),
    ]


@pytest.mark.parametrize(
    ("attributes", "expected"),
    [
        (
            {K_RESPONSE_MODEL: "DeepSeek-V4.5-2026", K_REQUEST_MODEL: "deepseek-v4"},
            "DeepSeek-V4.5-2026",
        ),
        ({K_REQUEST_MODEL: "deepseek-v4"}, "deepseek-v4"),
        ({K_REQUEST_MODEL: ""}, None),
        ({}, None),
    ],
)
def test_llm_model_name_chain(make_span, attributes, expected):
    span = kind_span(make_span, "LLM", attributes, status=OK)
    labels = by_metric(span)["genai_call_count"][0][1]
    assert labels.get("model_name") == expected


def test_llm_zero_tokens_and_missing_ttft_are_not_reported(make_span):
    span = kind_span(make_span, "LLM", {K_USAGE_INPUT: 0}, status=OK)
    result = by_metric(span)
    assert result["genai_call_count"] == [(1, LLM)]
    assert "genai_token_usage_count" not in result
    assert "genai_time_to_first_token_seconds_sum" not in result


def test_tool_span_has_no_model_name(make_span):
    result = by_metric(kind_span(make_span, "TOOL", status=OK))
    assert set(result) == CALL_METRICS
    assert result["genai_call_count"] == [(1, TOOL)]


@pytest.mark.parametrize("kind", ["STEP", "MEMORY"])
def test_step_and_memory_calls_are_counted_without_llm_metrics(make_span, kind):
    result = by_metric(kind_span(make_span, kind, {K_USAGE_INPUT: 5, K_TTFT: 10}, status=OK))
    assert set(result) == CALL_METRICS
    assert result["genai_call_count"] == [(1, {**AGENT, "span_kind": kind})]


@pytest.mark.parametrize("kind", ["WORKFLOW", "workflow", "retrieval", "TOOL "])
def test_other_kinds_yield_nothing(make_span, kind):
    assert by_metric(kind_span(make_span, kind)) == {}


def test_spans_without_a_kind_yield_nothing(make_span):
    assert by_metric(make_span()) == {}


@pytest.mark.parametrize(
    ("kind", "attributes", "status", "expected"),
    [
        ("LLM", {K_ERROR_TYPE: "APITimeoutError"}, ERROR, "timeout"),
        ("LLM", {K_ERROR_TYPE: "RateLimitError"}, ERROR, "rate_limit"),
        ("LLM", {K_ERROR_TYPE: "BadRequestError"}, ERROR, "invalid_request"),
        ("LLM", {K_ERROR_TYPE: "InternalServerError"}, ERROR, "internal_error"),
        ("LLM", {K_ERROR_TYPE: "ContentBlockError"}, ERROR, "content_blocked"),
        ("LLM", {K_ERROR_TYPE: "APIConnectionError"}, ERROR, "model_error"),
        ("LLM", {}, Status(StatusCode.ERROR, "request timed out"), "timeout"),
        ("LLM", {}, ERROR, "model_error"),
        ("TOOL", {K_ERROR_TYPE: "ToolReportedFailure"}, ERROR, "tool_error"),
        ("TOOL", {K_ERROR_TYPE: "ValueError"}, ERROR, "tool_error"),
        ("AGENT", {}, ERROR, "unknown"),
        ("STEP", {}, ERROR, "unknown"),
        ("MEMORY", {}, ERROR, "memory_error"),
    ],
)
def test_failed_calls_carry_an_error_type(make_span, kind, attributes, status, expected):
    assert expected in ERROR_TYPES
    span = kind_span(make_span, kind, attributes, status=status)
    result = by_metric(span)
    assert result["genai_call_errors_count"] == [
        (1, {**AGENT, "span_kind": kind, "error_type": expected})
    ]


def test_successful_calls_have_no_error_metric(make_span):
    assert "genai_call_errors_count" not in by_metric(kind_span(make_span, "LLM", status=OK))


def test_duration_buckets_are_cumulative_within_the_window():
    span = timed_span({K_SPAN_KIND: "TOOL", **PUBLIC}, 0, 2_000_000_000)  # 2 s
    result = by_metric(span)
    assert result["genai_call_duration_seconds_sum"] == [(2.0, TOOL)]
    # le counts what is <= the bound, so 2 s lands in every bucket from 2.56 up.
    assert result["genai_call_duration_seconds_bucket"] == [
        (1, {**TOOL, "le": le}) for le in DURATION_BUCKETS[8:] + ("+Inf",)
    ]


@pytest.mark.parametrize(
    ("ttft_ms", "expected"),
    [
        (1, TTFT_BUCKETS + ("+Inf",)),
        (5, TTFT_BUCKETS[1:] + ("+Inf",)),
        (300, TTFT_BUCKETS[9:] + ("+Inf",)),
        (20_000, ("+Inf",)),
    ],
)
def test_ttft_uses_its_own_buckets(make_span, ttft_ms, expected):
    span = kind_span(make_span, "LLM", {K_TTFT: ttft_ms}, status=OK)
    result = by_metric(span)
    assert result["genai_time_to_first_token_seconds_sum"] == [(ttft_ms / 1000, LLM)]
    assert result["genai_time_to_first_token_seconds_bucket"] == [
        (1, {**LLM, "le": le}) for le in expected
    ]


def test_open_span_yields_no_duration():
    result = by_metric(timed_span({K_SPAN_KIND: "AGENT", **PUBLIC}, 1, None))
    assert set(result) == {"genai_call_count"}


def test_agent_root_tokens_are_not_counted_again(make_span):
    span = kind_span(make_span, "AGENT", {K_USAGE_INPUT: 300, K_USAGE_OUTPUT: 60})
    assert "genai_token_usage_count" not in by_metric(span)


def test_missing_public_labels_become_other_and_warn_once(make_span, caplog, monkeypatch):
    monkeypatch.setattr(derivation, "_warned", set())
    with caplog.at_level(logging.WARNING):
        for _ in range(2):
            result = by_metric(make_span(attributes={K_SPAN_KIND: "AGENT"}))
    assert result["genai_call_count"] == [
        (1, {"span_kind": "AGENT", "user_id": "other", "conversation_id": "other"})
    ]
    assert sum("user_id" in record.getMessage() for record in caplog.records) == 1
    assert sum("conversation_id" in record.getMessage() for record in caplog.records) == 1


def test_projected_clone_feeds_the_derivation(make_span):
    raw = make_span(
        name="agent.main.s1",
        attributes={"openjiuwen.trace.root": True, K_CONVERSATION_ID: "s1"},
    )
    clone = project_span(raw, Projection(preset="agentarts"))
    assert clone.attributes[K_SPAN_KIND] == "AGENT"
    assert by_metric(clone)["genai_call_count"] == [
        (1, {"span_kind": "AGENT", "user_id": "other", "conversation_id": "s1"})
    ]


def test_filtered_span_has_no_metrics(make_span):
    raw = make_span(name="context.window.commit")
    assert project_span(raw, Projection(preset="agentarts")) is None


def test_preset_registers_the_metric_derivation():
    assert get_metric_derivation("agentarts") is derive_agentarts_metrics


def test_missing_public_labels_increment_pipeline_health(make_span):
    from agentarts_instrumentation import MetricsConfig
    from agentarts_instrumentation.metrics import MetricPipeline
    from opentelemetry.sdk.metrics.export import InMemoryMetricReader

    pipeline = MetricPipeline(
        MetricsConfig(
            endpoint="aom-access.example.com",
            attributes={"resource_id": "a", "resource_type": "agent", "probe_version": "0"},
        ),
        "svc",
        derive_agentarts_metrics,
        reader=InMemoryMetricReader(),
    )
    try:
        pipeline.observe(make_span(attributes={K_SPAN_KIND: "AGENT"}))
        assert pipeline.health()["missing_label_fallback"] == 2
    finally:
        pipeline.shutdown()


def test_legacy_root_is_counted_as_agent(make_span):
    raw = make_span(
        "agent.code.s1",
        attributes={"session.id": "s1"},
        instrumentation_scope=InstrumentationScope("jiuwenswarm.agent"),
        kind=SpanKind.SERVER,
    )
    clone = project_span(raw, Projection(preset="agentarts"))
    assert clone.attributes[K_SPAN_KIND] == "AGENT"
    assert by_metric(clone)["genai_call_count"] == [
        (1, {"span_kind": "AGENT", "user_id": "other", "conversation_id": "s1"})
    ]


def test_rail_agent_tier_has_no_metrics(make_span):
    raw = make_span(
        "agent.main_agent.invoke",
        attributes={"openjiuwen.trajectory.record.kind": "agent"},
    )
    clone = project_span(raw, Projection(preset="agentarts"))
    assert clone.attributes[K_SPAN_KIND] == "WORKFLOW"
    assert by_metric(clone) == {}

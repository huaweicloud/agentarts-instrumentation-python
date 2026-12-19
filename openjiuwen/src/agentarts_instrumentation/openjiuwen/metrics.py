# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""The ``agentarts`` metric derivation: projected span → platform metrics.

One function over the projected clone (the export-path hook feeds it).
Every metric is a window value — counts, sums and ``le`` bucket counts for
the current collection window. Token usage is counted on LLM spans only:
the AGENT root's aggregated usage is the same tokens, counting both would
double them.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Mapping
from typing import Any

from agentarts_instrumentation.metrics import OVERFLOW_VALUE, record_metric_issue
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
    L_BUCKET_LE,
    L_CONVERSATION_ID,
    L_ERROR_TYPE,
    L_MODEL_NAME,
    L_SPAN_KIND,
    L_USAGE_TYPE,
    L_USER_ID,
    M_CALL_COUNT,
    M_CALL_DURATION_BUCKET,
    M_CALL_DURATION_SUM,
    M_CALL_ERRORS_COUNT,
    M_TOKEN_USAGE,
    M_TTFT_BUCKET,
    M_TTFT_SUM,
)
from opentelemetry.sdk.trace import ReadableSpan
from opentelemetry.trace import StatusCode

from .preset import _as_int

logger = logging.getLogger(__name__)

#: Projected span kinds the platform counts. The host emits no MEMORY span
#: today; it is listed so such a span is counted if one ever appears.
_KINDS = ("AGENT", "LLM", "TOOL", "STEP", "MEMORY")

#: Bucket boundaries in seconds; ``+Inf`` is always emitted.
_DURATION_BUCKETS = (
    0.01, 0.02, 0.04, 0.08, 0.16, 0.32, 0.64, 1.28,
    2.56, 5.12, 10.24, 20.48, 40.96, 81.92,
)  # fmt: skip
_TTFT_BUCKETS = (
    0.001, 0.005, 0.01, 0.02, 0.04, 0.06, 0.08, 0.1,
    0.25, 0.5, 0.75, 1, 2.5, 5, 7.5, 10,
)  # fmt: skip

#: Keyword -> controlled ``error_type`` value, applied to the span's
#: ``error.type`` (the host writes the exception class name or
#: ``ToolReportedFailure``) and otherwise to the status description.
_ERROR_KEYWORDS = (
    (re.compile(r"toolreportedfailure", re.IGNORECASE), "tool_error"),
    (re.compile(r"timeout|timed out|deadline", re.IGNORECASE), "timeout"),
    (re.compile(r"rate.?limit|429|too many requests", re.IGNORECASE), "rate_limit"),
    (
        re.compile(r"content.?block|content.?filter|safety|moderation", re.IGNORECASE),
        "content_blocked",
    ),
    (
        re.compile(r"bad.?request|invalid.?request|validation|\b400\b", re.IGNORECASE),
        "invalid_request",
    ),
    (
        re.compile(r"internal.?server|internal.?error|server.?error|\b500\b", re.IGNORECASE),
        "internal_error",
    ),
)
_ERROR_FALLBACK = {
    "LLM": "model_error",
    "TOOL": "tool_error",
    "MEMORY": "memory_error",
    "AGENT": "unknown",
    "STEP": "unknown",
}

#: LLM usage attribute -> ``usage_type`` label.
_USAGE_TYPES = (
    (K_USAGE_INPUT, "input"),
    (K_USAGE_OUTPUT, "output"),
    (K_USAGE_CACHE_READ, "cache_read"),
    (K_USAGE_CACHE_CREATION, "cache_creation"),
)

#: Required public labels read from every span: (label, span attribute).
_PUBLIC_LABELS = ((L_USER_ID, K_USER_ID), (L_CONVERSATION_ID, K_CONVERSATION_ID))
_warned: set[str] = set()


def _bucket_labels(seconds: float, bounds: tuple[float, ...]) -> list[str]:
    """Cumulative ``le`` labels an observation of ``seconds`` falls into."""
    return [f"{bound:g}" for bound in bounds if seconds <= bound] + ["+Inf"]


def _public_label(label: str, key: str, attrs: Mapping[str, Any]) -> str:
    value = attrs.get(key)
    if value in (None, ""):
        # Required by the platform, but dropping the span's metrics would
        # undercount the standard queries: fold it into the overflow value.
        if key not in _warned:
            _warned.add(key)
            logger.warning(
                "span has no %s: metric label %s falls back to %s", key, label, OVERFLOW_VALUE
            )
        record_metric_issue("missing_label_fallback")
        return OVERFLOW_VALUE
    return str(value)


def _error_type(attrs: Mapping[str, Any], kind: str, span: ReadableSpan) -> str:
    text = str(attrs.get(K_ERROR_TYPE) or "")
    if not text and span.status is not None:
        text = span.status.description or ""
    for pattern, error_type in _ERROR_KEYWORDS:
        if pattern.search(text):
            return error_type
    return _ERROR_FALLBACK[kind]


def derive_agentarts_metrics(span: ReadableSpan, attrs: Mapping[str, Any]):
    """Yield ``(metric, window delta, labels)`` for one projected span."""
    kind = attrs.get(K_SPAN_KIND)
    if kind not in _KINDS:
        return
    labels: dict[str, Any] = {L_SPAN_KIND: kind}
    for label, key in _PUBLIC_LABELS:
        labels[label] = _public_label(label, key, attrs)
    if kind == "LLM":
        for key in (K_MODEL_ID, K_RESPONSE_MODEL, K_REQUEST_MODEL):
            if attrs.get(key) not in (None, ""):
                labels[L_MODEL_NAME] = str(attrs[key])
                break

    yield M_CALL_COUNT, 1, dict(labels)
    status = span.status
    if status is not None and status.status_code == StatusCode.ERROR:
        yield M_CALL_ERRORS_COUNT, 1, {**labels, L_ERROR_TYPE: _error_type(attrs, kind, span)}

    start, end = span.start_time, span.end_time
    if start is not None and end is not None and end >= start:
        seconds = (end - start) / 1e9
        yield M_CALL_DURATION_SUM, seconds, dict(labels)
        for le in _bucket_labels(seconds, _DURATION_BUCKETS):
            yield M_CALL_DURATION_BUCKET, 1, {**labels, L_BUCKET_LE: le}

    if kind != "LLM":
        return
    ttft_ms = _as_int(attrs.get(K_TTFT))
    if ttft_ms is not None:
        ttft = ttft_ms / 1000
        yield M_TTFT_SUM, ttft, dict(labels)
        for le in _bucket_labels(ttft, _TTFT_BUCKETS):
            yield M_TTFT_BUCKET, 1, {**labels, L_BUCKET_LE: le}
    for key, usage_type in _USAGE_TYPES:
        tokens = _as_int(attrs.get(key))
        if tokens:
            yield M_TOKEN_USAGE, tokens, {**labels, L_USAGE_TYPE: usage_type}


__all__ = ["derive_agentarts_metrics"]

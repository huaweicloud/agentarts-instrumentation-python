# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Exporter factory (design.md §4.6).

Assembly order: official OTLP exporter (inner; protocol/retry/
compression handled upstream) → BufferedOtlpExporter (batch buffering)
→ optional TransformingSpanExporter (attribute projection, applied on
the calling thread before enqueue). With ``config.metrics`` set, the
same chain also feeds the metric channel through the projector's hooks.
"""

from __future__ import annotations

import logging

from opentelemetry.sdk.trace.export import SpanExporter

from .config import ExporterConfig, Projection
from .exporter.buffer import BufferedOtlpExporter, TraceHealth
from .exporter.otlp import build_otlp_exporter
from .exporter.transform import TransformingSpanExporter
from .metrics import MetricPipeline, _safe_endpoint, get_metric_derivation
from .projection import get_derivation, project_span

logger = logging.getLogger(__name__)


def build_exporter(config: ExporterConfig) -> SpanExporter:
    """Assemble the SDK exporter from config.

    Inject into the shared provider via the host runtime's exporter
    override hook (e.g. openjiuwen agent-core
    ``init_observability(..., span_exporter_override=...)``); also
    usable standalone as a plain SpanExporter.
    """
    projection = config.projection
    active = projection is not None and _projection_active(projection)
    if active:
        # Validate the preset name early (clear error instead of a
        # failure deep in the export path).
        get_derivation(projection.preset)
    # Metric channel first: an unknown preset must fail before any
    # exporter thread is started.
    pipeline = (
        _build_metrics(config, projection or Projection()) if config.metrics is not None else None
    )
    effective = projection or Projection()
    logger.info(
        "trace channel enabled: endpoint=%s protocol=%s preset=%s service_name=%s "
        "queue_size=%s batch_size=%s export_attempts=%s flush_interval_ms=%s "
        "export_timeout_ms=%s",
        _safe_endpoint(config.endpoint),
        config.protocol,
        effective.preset,
        effective.service_name,
        config.queue_size,
        config.batch_size,
        config.export_attempts,
        config.flush_interval_ms,
        config.export_timeout_ms,
    )
    health = TraceHealth()
    try:
        inner = build_otlp_exporter(config)
        buffered = BufferedOtlpExporter(inner, config, health=health)
    except Exception:
        if pipeline is not None:
            try:
                pipeline.shutdown()
            except Exception as exc:  # noqa: BLE001 - keep the original build error
                logger.warning("metrics pipeline cleanup failed: %s", exc)
        raise
    if not active and pipeline is None:
        return buffered
    return TransformingSpanExporter(
        buffered,
        transform=lambda span: project_span(span, effective),
        on_span=pipeline.observe if pipeline is not None else None,
        on_shutdown=pipeline.shutdown if pipeline is not None else None,
        on_flush=pipeline.force_flush if pipeline is not None else None,
        health=health,
    )


def _build_metrics(config: ExporterConfig, projection: Projection) -> MetricPipeline:
    """Metric channel for the preset's registered derivation."""
    return MetricPipeline(
        config.metrics, projection.service_name, get_metric_derivation(projection.preset)
    )


def _projection_active(projection: Projection) -> bool:
    return (
        projection.preset not in (None, "", "none")
        or bool(projection.attributes)
        or bool(projection.drop)
        or bool(projection.rename)
        or projection.truncate > 0
        or bool(projection.service_name)
    )


__all__ = ["build_exporter"]

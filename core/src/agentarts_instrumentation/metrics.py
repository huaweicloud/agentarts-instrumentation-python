# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Metric pipeline building blocks (spec §3.3).

``WindowGaugeMetrics`` keeps every metric in process-local window buckets
behind ObservableGauges: the reader's collect is the window boundary, so
every window is snapshotted and zeroed exactly once. ``MetricPipeline``
owns the private MeterProvider that ships those window values to the AOM
channel.
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable, Iterable, Mapping
from dataclasses import replace
from typing import Any

from opentelemetry.metrics import Meter, Observation
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import (
    Gauge,
    Metric,
    MetricExporter,
    MetricExportResult,
    MetricReader,
    MetricsData,
    NumberDataPoint,
    PeriodicExportingMetricReader,
    ResourceMetrics,
    ScopeMetrics,
    Sum,
)
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import ReadableSpan

from ._version import __version__
from .config import MetricsConfig
from .exporter.otlp_metrics import build_otlp_metric_exporter
from .semconv import REQUIRED_METRIC_LABELS

logger = logging.getLogger(__name__)

#: Per-metric cap on distinct dimension sets per window; the last-resort net
#: behind the per-dimension value cap below.
MAX_SERIES_PER_METRIC = 16384
#: Per-metric, per-window cap on distinct values of one dimension key.
#: Session and user ids are required labels, so series would otherwise grow
#: linearly with session count; unseen values beyond the cap fold into
#: OVERFLOW_VALUE instead of being dropped.
MAX_VALUES_PER_DIMENSION = 64
OVERFLOW_VALUE = "other"
#: Failed windows kept for resend (~3 min outage at 60s windows).
MAX_PENDING_WINDOWS = 3
#: Hard cap on points retained across pending windows.
MAX_PENDING_POINTS = 32768


class WindowGaugeMetrics:
    """In-process window counters exported as ObservableGauges.

    ``add`` runs on the export thread; the gauge callback runs on the
    reader's collection thread and takes the whole bucket under the same
    lock, so no window is exported twice and none is lost. A cycle with no
    events yields nothing — the SDK does not re-emit the previous value.

    The unit is empty on purpose: AOM appends a suffix derived from the
    unit (``1`` → ``_ratio``, ``s`` → ``_seconds``), so only an empty unit
    keeps the metric name as the platform queries it (spec §2.1).
    """

    def __init__(
        self,
        meter: Meter,
        attributes: Mapping[str, str] | None = None,
        max_series: int = MAX_SERIES_PER_METRIC,
        max_values: int = MAX_VALUES_PER_DIMENSION,
    ) -> None:
        self._meter = meter
        self._attributes = dict(attributes or {})
        self._max_series = max_series
        self._max_values = max_values
        self._lock = threading.Lock()
        self._windows: dict[str, dict[tuple, list]] = {}
        self._values: dict[str, dict[str, set]] = {}
        self._gauges: dict[str, Any] = {}
        self._overflow_warned: set[str] = set()

    def _capped(self, name: str, dimensions: Mapping[str, Any]) -> Mapping[str, Any]:
        """Dimensions with unseen values beyond the cap folded into OVERFLOW_VALUE."""
        seen = self._values.setdefault(name, {})
        capped = None
        for key, value in dimensions.items():
            values = seen.setdefault(key, set())
            if value in values:
                continue
            if len(values) < self._max_values:
                values.add(value)
                continue
            if capped is None:
                capped = dict(dimensions)
            capped[key] = OVERFLOW_VALUE
        return dimensions if capped is None else capped

    def add(self, name: str, delta: float, dimensions: Mapping[str, Any]) -> None:
        """Count ``delta`` into the current window for one dimension set."""
        with self._lock:
            if self._max_values:
                dimensions = self._capped(name, dimensions)
            key = tuple(sorted(dimensions.items()))
            window = self._windows.setdefault(name, {})
            entry = window.get(key)
            if entry is None:
                if len(window) >= self._max_series:
                    if name not in self._overflow_warned:
                        self._overflow_warned.add(name)
                        logger.warning(
                            "metric %s reached %s dimension sets; dropping new ones",
                            name,
                            self._max_series,
                        )
                    return
                window[key] = [dict(dimensions), delta]
            else:
                entry[1] += delta
            if name not in self._gauges:
                self._gauges[name] = self._meter.create_observable_gauge(
                    name, unit="", callbacks=[self._snapshot(name)]
                )

    def _snapshot(self, name: str):
        def callback(options):
            with self._lock:
                window = self._windows.get(name)
                if not window:
                    return
                series = list(window.values())
                window.clear()
                self._values.pop(name, None)
            for dims, value in series:
                yield Observation(value, {**self._attributes, **dims})

        return callback


def _without_exemplars(metrics_data: MetricsData) -> MetricsData:
    """Copy of ``metrics_data`` whose gauge / sum points carry no exemplars."""
    resource_metrics = []
    for rm in metrics_data.resource_metrics:
        scope_metrics = []
        for sm in rm.scope_metrics:
            metrics = []
            for metric in sm.metrics:
                data = metric.data
                if isinstance(data, (Gauge, Sum)):
                    points = [
                        NumberDataPoint(
                            attributes=point.attributes,
                            start_time_unix_nano=point.start_time_unix_nano,
                            time_unix_nano=point.time_unix_nano,
                            value=point.value,
                        )
                        for point in data.data_points
                    ]
                    data = (
                        Gauge(data_points=points)
                        if isinstance(data, Gauge)
                        else Sum(
                            data_points=points,
                            aggregation_temporality=data.aggregation_temporality,
                            is_monotonic=data.is_monotonic,
                        )
                    )
                metrics.append(
                    Metric(
                        name=metric.name,
                        description=metric.description,
                        unit=metric.unit,
                        data=data,
                    )
                )
            scope_metrics.append(
                ScopeMetrics(scope=sm.scope, metrics=metrics, schema_url=sm.schema_url)
            )
        resource_metrics.append(
            ResourceMetrics(
                resource=rm.resource, scope_metrics=scope_metrics, schema_url=rm.schema_url
            )
        )
    return MetricsData(resource_metrics=resource_metrics)


class _ExemplarFreeExporter(MetricExporter):
    """Official exporter wrapper that drops exemplars (spec §3.3).

    otel 1.28's official metrics encoder raises on an exemplar without a
    span id, and the window-gauge callback thread never has a span. An
    exemplar on a window aggregate would point at one arbitrary span
    anyway.
    """

    def __init__(self, inner: MetricExporter) -> None:
        super().__init__()
        self._inner = inner

    def export(self, metrics_data: MetricsData, timeout_millis: float = 10_000, **kwargs):
        return self._inner.export(
            _without_exemplars(metrics_data), timeout_millis=timeout_millis, **kwargs
        )

    def force_flush(self, timeout_millis: float = 10_000) -> bool:
        return self._inner.force_flush(timeout_millis=timeout_millis)

    def shutdown(self, timeout_millis: float = 30_000, **kwargs) -> None:
        self._inner.shutdown(timeout_millis=timeout_millis, **kwargs)


def _point_count(metrics_data: MetricsData) -> int:
    return sum(
        len(data.data_points)
        for rm in metrics_data.resource_metrics
        for sm in rm.scope_metrics
        for metric in sm.metrics
        for data in (metric.data,)
        if hasattr(data, "data_points")
    )


def _merge_metrics_data(batches: list[MetricsData]) -> MetricsData:
    """Merge window batches; points keep their original timestamps."""
    # The OTLP encoder keys by resource/scope and would overwrite duplicates.
    resources: dict[Any, dict] = {}
    for batch in batches:
        for rm in batch.resource_metrics:
            scopes = resources.setdefault((rm.resource, rm.schema_url), {})
            for sm in rm.scope_metrics:
                metrics = scopes.setdefault((sm.scope, sm.schema_url), {})
                for metric in sm.metrics:
                    key = (metric.name, metric.description, metric.unit, type(metric.data))
                    points = getattr(metric.data, "data_points", ())
                    entry = metrics.get(key)
                    if entry is None:
                        metrics[key] = [metric, list(points)]
                    else:
                        entry[1].extend(points)
    resource_metrics = []
    for (resource, rm_schema), scopes in resources.items():
        scope_metrics = []
        for (scope, sm_schema), metrics in scopes.items():
            merged = []
            for (name, description, unit, _), (metric, points) in metrics.items():
                data = (
                    replace(metric.data, data_points=points)
                    if hasattr(metric.data, "data_points")
                    else metric.data
                )
                merged.append(Metric(name=name, description=description, unit=unit, data=data))
            scope_metrics.append(ScopeMetrics(scope=scope, metrics=merged, schema_url=sm_schema))
        resource_metrics.append(
            ResourceMetrics(resource=resource, scope_metrics=scope_metrics, schema_url=rm_schema)
        )
    return MetricsData(resource_metrics=resource_metrics)


class _RetryingWindowExporter(MetricExporter):
    """Retains failed windows and resends them merged with the next export.

    At-least-once: an ambiguous failure (server received but response lost)
    can duplicate a window on resend.
    """

    def __init__(
        self,
        inner: MetricExporter,
        max_pending_windows: int = MAX_PENDING_WINDOWS,
        max_pending_points: int = MAX_PENDING_POINTS,
    ) -> None:
        super().__init__()
        self._inner = inner
        self._max_windows = max(1, max_pending_windows)
        self._max_points = max(1, max_pending_points)
        self._lock = threading.Lock()
        self._pending: list[MetricsData] = []
        self._pending_points = 0
        self._failures = 0
        self._dropped = 0
        self._shutdown = False

    def _send(self, payload: MetricsData, timeout_millis: float) -> MetricExportResult:
        try:
            return self._inner.export(payload, timeout_millis=timeout_millis)
        except Exception:  # noqa: BLE001 - a failed export must not escape the reader
            logger.exception("metrics export raised")
            return MetricExportResult.FAILURE

    def export(self, metrics_data: MetricsData, timeout_millis: float = 10_000, **kwargs):
        with self._lock:
            if self._shutdown:
                return MetricExportResult.FAILURE
            had_pending = bool(self._pending)
            payload = (
                _merge_metrics_data([*self._pending, metrics_data])
                if had_pending
                else metrics_data
            )
            result = self._send(payload, timeout_millis)
            if result is None or result == MetricExportResult.SUCCESS:
                if had_pending or self._failures:
                    logger.info(
                        "metrics export recovered after %s failure(s); resent %s window(s)",
                        self._failures,
                        len(self._pending) + 1 if had_pending else 1,
                    )
                self._pending = []
                self._pending_points = 0
                self._failures = 0
                return MetricExportResult.SUCCESS
            self._failures += 1
            self._pending.append(metrics_data)
            self._pending_points += _point_count(metrics_data)
            while self._pending and (
                len(self._pending) > self._max_windows or self._pending_points > self._max_points
            ):
                oldest = self._pending.pop(0)
                self._pending_points -= _point_count(oldest)
                self._dropped += 1
            logger.warning(
                "metrics export failed (consecutive=%s); retaining %s window(s) / %s point(s); "
                "%s window(s) dropped in total",
                self._failures,
                len(self._pending),
                self._pending_points,
                self._dropped,
            )
            return result

    def force_flush(self, timeout_millis: float = 10_000) -> bool:
        return self._inner.force_flush(timeout_millis=timeout_millis)

    def shutdown(self, timeout_millis: float = 30_000, **kwargs) -> None:
        with self._lock:
            if self._shutdown:
                return
            self._shutdown = True
            pending = self._pending
            if pending:
                payload = _merge_metrics_data(pending) if len(pending) > 1 else pending[0]
                result = self._send(payload, timeout_millis)
                if result is None or result == MetricExportResult.SUCCESS:
                    logger.info("metrics channel shutdown: sent %s pending window(s)", len(pending))
                else:
                    logger.warning(
                        "metrics channel shutdown: dropping %s pending window(s) / %s point(s)",
                        len(pending),
                        self._pending_points,
                    )
                self._pending = []
                self._pending_points = 0
            self._inner.shutdown(timeout_millis=timeout_millis, **kwargs)


#: ``(span, attrs) -> [(metric name, window delta, labels)]``.
MetricDerivation = Callable[
    [ReadableSpan, Mapping[str, Any]], Iterable[tuple[str, float, Mapping[str, Any]]]
]

_METRIC_DERIVATIONS: dict[str, MetricDerivation] = {}


def register_metric_derivation(name: str, derivation: MetricDerivation) -> None:
    """Register a preset's metric derivation (last registration wins)."""
    _METRIC_DERIVATIONS[name] = derivation


def get_metric_derivation(name: str) -> MetricDerivation:
    """Resolve a preset name to its metric derivation.

    Raises ValueError when nothing is registered — the caller learns at
    construction time instead of running an empty metric channel.
    """
    try:
        return _METRIC_DERIVATIONS[name]
    except KeyError:
        available = ", ".join(sorted(_METRIC_DERIVATIONS)) or "none"
        raise ValueError(
            f"unknown projection preset {name!r}: no metric derivation registered under this "
            f"name (available: {available}). The 'agentarts' preset is provided by "
            f"agentarts-instrumentation-openjiuwen — install it and import "
            f"agentarts_instrumentation.openjiuwen."
        ) from None


class MetricPipeline:
    """Private MeterProvider fed by the trace export path.

    The derivation turns each projected span into window deltas kept in
    :class:`WindowGaugeMetrics`; the periodic reader and the official OTLP
    exporter ship them to the AOM channel once per window. The global
    meter provider is never touched. ``reader`` exists for tests (e.g.
    ``InMemoryMetricReader``).
    """

    def __init__(
        self,
        config: MetricsConfig,
        service_name: str,
        derivation: MetricDerivation,
        reader: MetricReader | None = None,
    ) -> None:
        missing = [label for label in REQUIRED_METRIC_LABELS if not config.attributes.get(label)]
        if missing:
            # The platform filters data without these; failing here beats
            # exporting a channel that silently goes nowhere.
            raise ValueError(f"metrics attributes miss required label(s): {', '.join(missing)}")
        if reader is None:
            reader = PeriodicExportingMetricReader(
                _RetryingWindowExporter(
                    _ExemplarFreeExporter(build_otlp_metric_exporter(config))
                ),
                export_interval_millis=config.export_interval_ms,
                export_timeout_millis=config.export_timeout_ms,
            )
        self._provider = MeterProvider(
            metric_readers=[reader],
            # Not Resource.create(): the SDK's ServiceInstanceIdResourceDetector
            # adds a random service.instance.id, which AOM shows as `instance`.
            resource=Resource({"service.name": service_name} if service_name else {}),
        )
        self._derivation = derivation
        self._shutdown_timeout_ms = config.shutdown_timeout_ms
        self._window = WindowGaugeMetrics(
            self._provider.get_meter("agentarts_instrumentation", __version__),
            config.attributes,
        )

    def observe(self, span: ReadableSpan) -> None:
        """Record one projected span (called on the export thread)."""
        attrs = span.attributes or {}
        for name, delta, dims in self._derivation(span, attrs):
            self._window.add(name, delta, dims)

    def force_flush(self, timeout_millis: float = 10_000) -> bool:
        """Collect and export the current window early."""
        try:
            return bool(self._provider.force_flush(timeout_millis=timeout_millis))
        except Exception as exc:  # noqa: BLE001 - flush must never raise
            logger.warning("metric pipeline force_flush failed: %s", exc)
            return False

    def shutdown(self) -> None:
        """Export the last window, then close within the shutdown budget."""
        budget = self._shutdown_timeout_ms
        deadline = time.monotonic() + budget / 1000.0
        try:
            # 70% reserved for the final flush; in-flight RPCs still bounded
            # by export_timeout_ms.
            self._provider.force_flush(timeout_millis=budget * 0.7)
        except Exception as exc:  # noqa: BLE001 - shutdown must stay idempotent
            logger.warning("metric pipeline final flush failed: %s", exc)
        remaining = max((deadline - time.monotonic()) * 1000, budget * 0.3)
        try:
            self._provider.shutdown(timeout_millis=remaining)
        except Exception as exc:  # noqa: BLE001 - shutdown must stay idempotent
            logger.warning("metric pipeline shutdown failed: %s", exc)


__all__ = [
    "MAX_PENDING_POINTS",
    "MAX_PENDING_WINDOWS",
    "MAX_SERIES_PER_METRIC",
    "MAX_VALUES_PER_DIMENSION",
    "OVERFLOW_VALUE",
    "MetricDerivation",
    "MetricPipeline",
    "WindowGaugeMetrics",
    "get_metric_derivation",
    "register_metric_derivation",
]

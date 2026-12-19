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
from contextvars import ContextVar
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
MAX_SERIES_PER_METRIC = 4096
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

_ISSUE_COUNTERS = (
    "folded_other",
    "series_cap_dropped",
    "missing_label_fallback",
    "observer_errors",
)


class ChannelHealth:
    """Thread-safe counters for the metric channel."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._counts = {
            "export_ok": 0,
            "export_fail": 0,
            "windows_dropped": 0,
            "folded_other": 0,
            "series_cap_dropped": 0,
            "missing_label_fallback": 0,
            "observer_errors": 0,
        }
        self._reported = {name: 0 for name in _ISSUE_COUNTERS}
        self._last_success = 0.0

    def inc(self, name: str, delta: int = 1) -> None:
        with self._lock:
            self._counts[name] = self._counts.get(name, 0) + delta

    def record_export(self, ok: bool) -> None:
        with self._lock:
            if ok:
                self._counts["export_ok"] += 1
                self._last_success = time.time()
            else:
                self._counts["export_fail"] += 1

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            out: dict[str, Any] = dict(self._counts)
            out["last_success_ts"] = int(self._last_success) if self._last_success else 0
            return out

    def issue_delta(self) -> dict[str, int]:
        with self._lock:
            delta = {
                name: self._counts[name] - self._reported[name] for name in _ISSUE_COUNTERS
            }
            for name in _ISSUE_COUNTERS:
                self._reported[name] = self._counts[name]
            return {name: value for name, value in delta.items() if value}


_ACTIVE_HEALTH: ContextVar[ChannelHealth | None] = ContextVar(
    "agentarts_metric_health", default=None
)


def record_metric_issue(kind: str) -> None:
    """Count a derivation-side issue for the active metric pipeline."""
    health = _ACTIVE_HEALTH.get()
    if health is not None:
        health.inc(kind)


def _safe_endpoint(endpoint: str) -> str:
    """Endpoint for logs; strip userinfo if present."""
    if "@" not in endpoint:
        return endpoint
    scheme, sep, rest = endpoint.partition("://")
    host = rest.rsplit("@", 1)[1]
    return f"{scheme}{sep}{host}" if sep else host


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
        health: ChannelHealth | None = None,
    ) -> None:
        self._meter = meter
        self._attributes = dict(attributes or {})
        self._max_series = max_series
        self._max_values = max_values
        self._health = health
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
                capped = self._capped(name, dimensions)
                if capped is not dimensions and self._health is not None:
                    self._health.inc("folded_other")
                dimensions = capped
            key = tuple(sorted(dimensions.items()))
            window = self._windows.setdefault(name, {})
            entry = window.get(key)
            if entry is None:
                if len(window) >= self._max_series:
                    if self._health is not None:
                        self._health.inc("series_cap_dropped")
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
        health: ChannelHealth | None = None,
    ) -> None:
        super().__init__()
        self._inner = inner
        self._max_windows = max(1, max_pending_windows)
        self._max_points = max(1, max_pending_points)
        self._health = health
        self._lock = threading.Lock()
        self._send_lock = threading.Lock()
        self._pending: list[MetricsData] = []
        self._pending_points = 0
        self._failures = 0
        self._dropped = 0
        self._shutdown = False

    @staticmethod
    def _effective_timeout(timeout_millis: float, kwargs: Mapping[str, Any]) -> float:
        values = [float(timeout_millis)]
        if kwargs.get("timeout") is not None:
            values.append(float(kwargs["timeout"]))
        return max(0.0, min(values))

    def pending_state(self) -> tuple[int, int]:
        with self._lock:
            return len(self._pending), self._pending_points

    def _send(self, payload: MetricsData, timeout_millis: float) -> MetricExportResult:
        try:
            result = self._inner.export(payload, timeout_millis=timeout_millis)
        except Exception:  # noqa: BLE001 - a failed export must not escape the reader
            logger.exception("metrics export raised")
            result = MetricExportResult.FAILURE
        if self._health is not None:
            ok = result is None or result == MetricExportResult.SUCCESS
            self._health.record_export(ok)
        return result

    def _log_issue_summary(self) -> None:
        if self._health is None:
            return
        delta = self._health.issue_delta()
        if not delta:
            return
        if delta.get("series_cap_dropped") or delta.get("observer_errors"):
            logger.warning("metrics channel loss counters: %s", delta)
        else:
            logger.info("metrics channel loss counters: %s", delta)

    def export(self, metrics_data: MetricsData, timeout_millis: float = 10_000, **kwargs):
        with self._send_lock:
            with self._lock:
                if self._shutdown:
                    return MetricExportResult.FAILURE
                pending = list(self._pending)
                failures = self._failures
            payload = _merge_metrics_data([*pending, metrics_data]) if pending else metrics_data
            result = self._send(payload, timeout_millis)
            with self._lock:
                if result is None or result == MetricExportResult.SUCCESS:
                    if pending or failures:
                        logger.info(
                            "metrics export recovered after %s failure(s); resent %s window(s)",
                            failures,
                            len(pending) + 1 if pending else 1,
                        )
                    self._pending = []
                    self._pending_points = 0
                    self._failures = 0
                    self._log_issue_summary()
                    return MetricExportResult.SUCCESS
                if self._shutdown:
                    return result
                self._failures += 1
                self._pending.append(metrics_data)
                self._pending_points += _point_count(metrics_data)
                while self._pending and (
                    len(self._pending) > self._max_windows
                    or self._pending_points > self._max_points
                ):
                    oldest = self._pending.pop(0)
                    self._pending_points -= _point_count(oldest)
                    self._dropped += 1
                    if self._health is not None:
                        self._health.inc("windows_dropped")
                logger.warning(
                    "metrics export failed (consecutive=%s); retaining %s window(s) / %s point(s); "
                    "%s window(s) dropped in total",
                    self._failures,
                    len(self._pending),
                    self._pending_points,
                    self._dropped,
                )
                self._log_issue_summary()
                return result

    def force_flush(self, timeout_millis: float = 10_000) -> bool:
        deadline = time.monotonic() + max(timeout_millis, 0) / 1000.0
        flushed = bool(self._inner.force_flush(timeout_millis=timeout_millis))
        with self._lock:
            if self._shutdown or not self._pending:
                return flushed
        remaining_ms = max((deadline - time.monotonic()) * 1000, 0.0)
        if not self._send_lock.acquire(timeout=remaining_ms / 1000.0):
            logger.warning("metrics force_flush: pending windows not resent within timeout")
            return False
        try:
            remaining_ms = max((deadline - time.monotonic()) * 1000, 0.0)
            with self._lock:
                if self._shutdown or not self._pending:
                    return flushed
                pending = list(self._pending)
                points = self._pending_points
            if remaining_ms <= 0:
                logger.warning(
                    "metrics force_flush: no time left to resend %s pending window(s)",
                    len(pending),
                )
                return False
            payload = _merge_metrics_data(pending) if len(pending) > 1 else pending[0]
            result = self._send(payload, remaining_ms)
            if result is None or result == MetricExportResult.SUCCESS:
                with self._lock:
                    self._pending = []
                    self._pending_points = 0
                    self._failures = 0
                logger.info("metrics force_flush resent %s pending window(s)", len(pending))
                return flushed
            logger.warning(
                "metrics force_flush failed to resend %s pending window(s) / %s point(s)",
                len(pending),
                points,
            )
            return False
        finally:
            self._send_lock.release()

    def shutdown(self, timeout_millis: float = 30_000, **kwargs) -> None:
        budget = self._effective_timeout(timeout_millis, kwargs)
        with self._lock:
            if self._shutdown:
                return
            self._shutdown = True
        acquired = self._send_lock.acquire(timeout=budget / 1000.0)
        try:
            if acquired:
                with self._lock:
                    pending = self._pending
                    points = self._pending_points
                    self._pending = []
                    self._pending_points = 0
                if pending:
                    if budget <= 0:
                        if self._health is not None:
                            self._health.inc("windows_dropped", len(pending))
                        logger.warning(
                            "metrics channel shutdown: no time left; "
                            "dropping %s pending window(s) / %s point(s)",
                            len(pending),
                            points,
                        )
                    else:
                        payload = _merge_metrics_data(pending) if len(pending) > 1 else pending[0]
                        result = self._send(payload, budget)
                        if result is None or result == MetricExportResult.SUCCESS:
                            logger.info(
                                "metrics channel shutdown: sent %s pending window(s)", len(pending)
                            )
                        else:
                            if self._health is not None:
                                self._health.inc("windows_dropped", len(pending))
                            logger.warning(
                                "metrics channel shutdown: dropping %s pending window(s) / "
                                "%s point(s)",
                                len(pending),
                                points,
                            )
            else:
                with self._lock:
                    pending_count = len(self._pending)
                    points = self._pending_points
                if self._health is not None and pending_count:
                    self._health.inc("windows_dropped", pending_count)
                if pending_count:
                    logger.warning(
                        "metrics channel shutdown: in-flight export exceeded budget; "
                        "dropping %s pending window(s) / %s point(s)",
                        pending_count,
                        points,
                    )
        finally:
            if acquired:
                self._send_lock.release()
        self._inner.shutdown(timeout_millis=budget, **kwargs)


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
        self._health = ChannelHealth()
        self._retry_exporter: _RetryingWindowExporter | None = None
        if reader is None:
            self._retry_exporter = _RetryingWindowExporter(
                _ExemplarFreeExporter(build_otlp_metric_exporter(config)),
                health=self._health,
            )
            reader = PeriodicExportingMetricReader(
                self._retry_exporter,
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
            health=self._health,
        )
        logger.info(
            "metrics channel enabled: endpoint=%s protocol=%s interval_ms=%s "
            "timeout_ms=%s shutdown_timeout_ms=%s",
            _safe_endpoint(config.endpoint),
            config.protocol,
            config.export_interval_ms,
            config.export_timeout_ms,
            config.shutdown_timeout_ms,
        )

    def observe(self, span: ReadableSpan) -> None:
        """Record one projected span (called on the export thread)."""
        attrs = span.attributes or {}
        token = _ACTIVE_HEALTH.set(self._health)
        try:
            for name, delta, dims in self._derivation(span, attrs):
                self._window.add(name, delta, dims)
        except Exception:
            self._health.inc("observer_errors")
            raise
        finally:
            _ACTIVE_HEALTH.reset(token)

    def health(self) -> dict[str, Any]:
        """Snapshot of channel health counters and pending state."""
        snapshot = self._health.snapshot()
        if self._retry_exporter is not None:
            windows, points = self._retry_exporter.pending_state()
            snapshot["pending_windows"] = windows
            snapshot["pending_points"] = points
        return snapshot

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
        remaining = max((deadline - time.monotonic()) * 1000, 0.0)
        try:
            # SDK refuses timeout <= 0 before reader shutdown; 1ms still runs it.
            self._provider.shutdown(timeout_millis=max(remaining, 1.0))
        except Exception as exc:  # noqa: BLE001 - shutdown must stay idempotent
            logger.warning("metric pipeline shutdown failed: %s", exc)
        snapshot = self.health()
        warn = any(
            snapshot[name]
            for name in (
                "export_fail",
                "windows_dropped",
                "series_cap_dropped",
                "observer_errors",
            )
        )
        (logger.warning if warn else logger.info)(
            "metrics channel shutdown summary: %s", snapshot
        )


__all__ = [
    "ChannelHealth",
    "MAX_PENDING_POINTS",
    "MAX_PENDING_WINDOWS",
    "MAX_SERIES_PER_METRIC",
    "MAX_VALUES_PER_DIMENSION",
    "OVERFLOW_VALUE",
    "MetricDerivation",
    "MetricPipeline",
    "WindowGaugeMetrics",
    "get_metric_derivation",
    "record_metric_issue",
    "register_metric_derivation",
]

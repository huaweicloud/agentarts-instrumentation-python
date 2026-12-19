# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""MetricPipeline, the export-path metric hooks and factory wiring (spec V1)."""

from __future__ import annotations

import logging
import threading
import time

import pytest
from agentarts_instrumentation import MetricsConfig
from agentarts_instrumentation.config import ExporterConfig, Projection
from agentarts_instrumentation.exporter.buffer import BufferedOtlpExporter
from agentarts_instrumentation.exporter.transform import TransformingSpanExporter
from agentarts_instrumentation.factory import build_exporter
from agentarts_instrumentation.metrics import (
    ChannelHealth,
    MetricPipeline,
    _ExemplarFreeExporter,
    _RetryingWindowExporter,
    register_metric_derivation,
)
from agentarts_instrumentation.projection import register_derivation
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import (
    InMemoryMetricReader,
    MetricExporter,
    MetricExportResult,
    PeriodicExportingMetricReader,
)
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SpanExporter, SpanExportResult
from opentelemetry.trace import Status, StatusCode

STATIC = {"resource_id": "agent-1", "resource_type": "agent", "probe_version": "0.0.0-test"}


def _derivation(span, attrs):
    ok = {"gen_ai.call.status": span.status is None or span.status.status_code != StatusCode.ERROR}
    for key, value in attrs.items():
        if key.startswith("count."):
            yield key, int(value), ok
        elif key.startswith("seconds."):
            yield key, float(value), ok


register_metric_derivation("test-metrics", _derivation)
register_derivation("test-metrics", lambda span, attrs, projection: None)


def _points(metrics_data) -> dict:
    out = {}
    for rm in metrics_data.resource_metrics:
        for sm in rm.scope_metrics:
            for m in sm.metrics:
                out[m.name] = [(dict(p.attributes), p.value) for p in m.data.data_points]
    return out


class _RecordingSpanExporter(SpanExporter):
    def __init__(self) -> None:
        self.exported: list = []
        self.shutdown_count = 0

    def export(self, spans):
        self.exported.extend(spans)
        return SpanExportResult.SUCCESS

    def shutdown(self) -> None:
        self.shutdown_count += 1


class _RecordingMetricExporter(MetricExporter):
    def __init__(self) -> None:
        super().__init__()
        self.exports: list = []

    def export(self, metrics_data, timeout_millis=10_000, **kwargs):
        self.exports.append(metrics_data)
        return MetricExportResult.SUCCESS

    def force_flush(self, timeout_millis=10_000) -> bool:
        return True

    def shutdown(self, timeout_millis=30_000, **kwargs) -> None:
        pass


class _FlakyMetricExporter(_RecordingMetricExporter):
    def __init__(self, fail_times: int = 0, raise_times: int = 0) -> None:
        super().__init__()
        self.fail_times = fail_times
        self.raise_times = raise_times
        self.shutdown_count = 0
        self.timeouts: list = []

    def export(self, metrics_data, timeout_millis=10_000, **kwargs):
        self.exports.append(metrics_data)
        self.timeouts.append(timeout_millis)
        if self.raise_times:
            self.raise_times -= 1
            raise RuntimeError("boom")
        if self.fail_times:
            self.fail_times -= 1
            return MetricExportResult.FAILURE
        return MetricExportResult.SUCCESS

    def shutdown(self, timeout_millis=30_000, **kwargs) -> None:
        self.shutdown_count += 1


def _values(metrics_data, name: str) -> list:
    out = []
    for rm in metrics_data.resource_metrics:
        for sm in rm.scope_metrics:
            for metric in sm.metrics:
                if metric.name == name:
                    out.extend(point.value for point in metric.data.data_points)
    return sorted(out)


def _window_data(make_span, value: int):
    reader = InMemoryMetricReader()
    pipeline = MetricPipeline(_metrics_config(), "svc", _derivation, reader=reader)
    pipeline.observe(make_span(attributes={"count.a": value}))
    data = reader.get_metrics_data()
    pipeline.shutdown()
    return data


def _metrics_config(**overrides) -> MetricsConfig:
    return MetricsConfig(endpoint="aom-access.example.com", attributes=STATIC, **overrides)


def test_pipeline_records_window_values(make_span):
    reader = InMemoryMetricReader()
    pipeline = MetricPipeline(_metrics_config(), "AgentArts.agent-1.default", _derivation, reader=reader)
    pipeline.observe(
        make_span(
            attributes={"count.a": 2, "seconds.d": 0.5},
            status=Status(StatusCode.ERROR),
        )
    )
    points = _points(reader.get_metrics_data())
    dims = {**STATIC, "gen_ai.call.status": False}
    assert points["count.a"] == [(dims, 2)]
    assert points["seconds.d"] == [(dims, 0.5)]
    pipeline.shutdown()


def test_shutdown_exports_the_last_window(make_span):
    recorder = _RecordingMetricExporter()
    reader = PeriodicExportingMetricReader(
        recorder, export_interval_millis=600_000, export_timeout_millis=5_000
    )
    pipeline = MetricPipeline(_metrics_config(), "svc", _derivation, reader=reader)
    pipeline.observe(make_span(attributes={"count.a": 4}))
    pipeline.shutdown()
    assert len(recorder.exports) == 1
    assert _points(recorder.exports[0])["count.a"] == [({**STATIC, "gen_ai.call.status": True}, 4)]


def test_missing_required_label_fails_fast():
    with pytest.raises(ValueError, match="resource_id, probe_version"):
        MetricPipeline(
            MetricsConfig(
                endpoint="aom-access.example.com", attributes={"resource_type": "agent"}
            ),
            "svc",
            _derivation,
            reader=InMemoryMetricReader(),
        )


def test_resource_carries_only_the_service_name(make_span):
    recorder = _RecordingMetricExporter()
    reader = PeriodicExportingMetricReader(
        recorder, export_interval_millis=600_000, export_timeout_millis=5_000
    )
    pipeline = MetricPipeline(
        _metrics_config(), "AgentArts.agent-1.default", _derivation, reader=reader
    )
    pipeline.observe(make_span(attributes={"count.a": 1}))
    pipeline.shutdown()
    resource = recorder.exports[0].resource_metrics[0].resource
    # Resource.create() would add the SDK's random service.instance.id, which
    # AOM shows as the instance label.
    assert dict(resource.attributes) == {"service.name": "AgentArts.agent-1.default"}


def test_build_exporter_rejects_preset_without_metric_derivation():
    with pytest.raises(ValueError, match="no metric derivation"):
        build_exporter(
            ExporterConfig(
                endpoint="http://localhost:4318/v1/traces",
                metrics=_metrics_config(),
            )
        )


def test_build_exporter_without_metrics_is_unchanged():
    plain = build_exporter(ExporterConfig(endpoint="http://localhost:4318/v1/traces"))
    projected = build_exporter(
        ExporterConfig(
            endpoint="http://localhost:4318/v1/traces", projection=Projection(drop=["secret*"])
        )
    )
    try:
        assert isinstance(plain, BufferedOtlpExporter)
        assert isinstance(projected, TransformingSpanExporter)
        assert projected._on_span is None
        assert projected._on_shutdown is None
        assert projected._on_flush is None
    finally:
        plain.shutdown()
        projected.shutdown()


def test_build_exporter_wires_metric_hooks():
    pytest.importorskip("opentelemetry.exporter.otlp.proto.grpc.metric_exporter")
    exporter = build_exporter(
        ExporterConfig(
            endpoint="http://localhost:4318/v1/traces",
            projection=Projection(preset="test-metrics"),
            metrics=_metrics_config(),
        )
    )
    try:
        assert isinstance(exporter, TransformingSpanExporter)
        assert exporter._on_span is not None
        assert exporter._on_shutdown is not None
        assert exporter._on_flush is not None
    finally:
        exporter.shutdown()


def test_observer_failure_never_blocks_export(caplog, make_span):
    inner = _RecordingSpanExporter()
    seen: list = []

    def observer(span):
        seen.append(span.name)
        raise RuntimeError("boom")

    exporter = TransformingSpanExporter(inner, transform=lambda span: span, on_span=observer)
    with caplog.at_level(logging.WARNING):
        exporter.export([make_span(name="a"), make_span(name="b")])
    assert [span.name for span in inner.exported] == ["a", "b"]
    assert seen == ["a", "b"]
    assert sum("metric observer failed" in record.getMessage() for record in caplog.records) == 1


def test_build_exporter_cleans_up_pipeline_when_trace_build_fails(monkeypatch):
    class _DummyPipeline:
        def __init__(self):
            self.shutdown_count = 0

        def observe(self, span):
            pass

        def force_flush(self, timeout_millis=10_000):
            return True

        def shutdown(self):
            self.shutdown_count += 1

    dummy = _DummyPipeline()

    def boom(config):
        raise RuntimeError("trace build failed")

    monkeypatch.setattr(
        "agentarts_instrumentation.factory._build_metrics", lambda config, projection: dummy
    )
    monkeypatch.setattr("agentarts_instrumentation.factory.build_otlp_exporter", boom)
    with pytest.raises(RuntimeError, match="trace build failed"):
        build_exporter(
            ExporterConfig(
                endpoint="http://localhost:4318/v1/traces",
                metrics=_metrics_config(),
            )
        )
    assert dummy.shutdown_count == 1


def test_filtered_spans_are_not_observed(make_span):
    inner = _RecordingSpanExporter()
    seen: list = []
    exporter = TransformingSpanExporter(
        inner,
        transform=lambda span: None if span.name == "drop" else span,
        on_span=seen.append,
    )
    exporter.export([make_span(name="drop"), make_span(name="keep")])
    assert [span.name for span in inner.exported] == ["keep"]
    assert [span.name for span in seen] == ["keep"]


def test_on_shutdown_runs_after_the_wrapped_exporter():
    order: list = []

    class _Inner(SpanExporter):
        def export(self, spans):
            return SpanExportResult.SUCCESS

        def shutdown(self) -> None:
            order.append("inner")

    exporter = TransformingSpanExporter(
        _Inner(), transform=lambda span: span, on_shutdown=lambda: order.append("metrics")
    )
    exporter.shutdown()
    assert order == ["inner", "metrics"]


def test_exemplar_free_exporter_drops_exemplars():
    reader = InMemoryMetricReader()
    provider = MeterProvider(metric_readers=[reader])
    counter = provider.get_meter("test").create_counter("c")
    tracer = TracerProvider().get_tracer("test")
    with tracer.start_as_current_span("s"):
        counter.add(1, {"k": "a"})
    data = reader.get_metrics_data()
    point = data.resource_metrics[0].scope_metrics[0].metrics[0].data.data_points[0]
    assert point.exemplars  # a real one; 1.28's encoder chokes when its ids are empty
    inner = _RecordingMetricExporter()
    _ExemplarFreeExporter(inner).export(data)
    forwarded = inner.exports[0].resource_metrics[0].scope_metrics[0].metrics[0].data.data_points[0]
    assert not getattr(forwarded, "exemplars", ())
    assert forwarded.value == 1
    assert dict(forwarded.attributes) == {"k": "a"}


def test_default_reader_wraps_the_official_exporter(monkeypatch, make_span):
    inner = _RecordingMetricExporter()
    monkeypatch.setattr(
        "agentarts_instrumentation.metrics.build_otlp_metric_exporter", lambda config: inner
    )
    pipeline = MetricPipeline(_metrics_config(), "svc", _derivation)
    pipeline.observe(make_span(attributes={"count.a": 1}))
    pipeline.shutdown()
    assert len(inner.exports) == 1


def test_failed_window_is_merged_into_the_next_export(make_span, caplog):
    flaky = _FlakyMetricExporter(fail_times=1)
    reader = PeriodicExportingMetricReader(
        _RetryingWindowExporter(flaky),
        export_interval_millis=600_000,
        export_timeout_millis=5_000,
    )
    pipeline = MetricPipeline(_metrics_config(), "svc", _derivation, reader=reader)
    try:
        with caplog.at_level(logging.INFO):
            pipeline.observe(make_span(attributes={"count.a": 2}))
            reader.collect(timeout_millis=5_000)
            pipeline.observe(make_span(attributes={"count.a": 3}))
            reader.collect(timeout_millis=5_000)
        assert len(flaky.exports) == 2
        assert _values(flaky.exports[0], "count.a") == [2]
        assert _values(flaky.exports[1], "count.a") == [2, 3]
        assert any("metrics export recovered" in r.getMessage() for r in caplog.records)
    finally:
        pipeline.shutdown()


@pytest.mark.parametrize(
    "limits", [{"max_pending_windows": 2}, {"max_pending_points": 2}]
)
def test_pending_windows_are_capped_oldest_dropped(make_span, caplog, limits):
    flaky = _FlakyMetricExporter(fail_times=4)
    reader = PeriodicExportingMetricReader(
        _RetryingWindowExporter(flaky, **limits),
        export_interval_millis=600_000,
        export_timeout_millis=5_000,
    )
    pipeline = MetricPipeline(_metrics_config(), "svc", _derivation, reader=reader)
    try:
        with caplog.at_level(logging.WARNING):
            for value in (1, 2, 3, 4, 5):
                pipeline.observe(make_span(attributes={"count.a": value}))
                reader.collect(timeout_millis=5_000)
        assert _values(flaky.exports[0], "count.a") == [1]
        assert _values(flaky.exports[3], "count.a") == [2, 3, 4]
        assert _values(flaky.exports[4], "count.a") == [3, 4, 5]
        assert any("dropped in total" in r.getMessage() for r in caplog.records)
    finally:
        pipeline.shutdown()


def test_retry_exporter_treats_exception_as_a_failed_window(make_span, caplog):
    flaky = _FlakyMetricExporter(raise_times=1)
    exporter = _RetryingWindowExporter(flaky)
    try:
        with caplog.at_level(logging.ERROR):
            result = exporter.export(_window_data(make_span, 1))
            assert result == MetricExportResult.FAILURE
            result = exporter.export(_window_data(make_span, 2))
        assert result == MetricExportResult.SUCCESS
        assert _values(flaky.exports[1], "count.a") == [1, 2]
    finally:
        exporter.shutdown(timeout_millis=1_000)


def test_shutdown_resends_pending_windows(make_span):
    flaky = _FlakyMetricExporter(fail_times=1)
    exporter = _RetryingWindowExporter(flaky)
    assert exporter.export(_window_data(make_span, 7)) == MetricExportResult.FAILURE
    exporter.shutdown(timeout_millis=1_000)
    exporter.shutdown(timeout_millis=1_000)
    assert len(flaky.exports) == 2
    assert _values(flaky.exports[1], "count.a") == [7]
    assert flaky.shutdown_count == 1


def test_force_flush_exports_the_current_window_once(make_span):
    recorder = _RecordingMetricExporter()
    reader = PeriodicExportingMetricReader(
        recorder, export_interval_millis=600_000, export_timeout_millis=5_000
    )
    pipeline = MetricPipeline(_metrics_config(), "svc", _derivation, reader=reader)
    pipeline.observe(make_span(attributes={"count.a": 4}))
    try:
        assert pipeline.force_flush(timeout_millis=1_000) is True
        assert len(recorder.exports) == 1
        assert _values(recorder.exports[0], "count.a") == [4]
    finally:
        pipeline.shutdown()
    assert len(recorder.exports) == 1


def test_shutdown_exports_last_window_once_within_budget(make_span):
    recorder = _RecordingMetricExporter()
    reader = PeriodicExportingMetricReader(
        recorder, export_interval_millis=600_000, export_timeout_millis=5_000
    )
    pipeline = MetricPipeline(
        _metrics_config(shutdown_timeout_ms=500), "svc", _derivation, reader=reader
    )
    pipeline.observe(make_span(attributes={"count.a": 9}))
    started = time.monotonic()
    pipeline.shutdown()
    assert time.monotonic() - started < 2.0
    assert len(recorder.exports) == 1
    assert _values(recorder.exports[0], "count.a") == [9]


def test_pipeline_force_flush_failure_is_swallowed(monkeypatch, caplog):
    reader = InMemoryMetricReader()
    pipeline = MetricPipeline(_metrics_config(), "svc", _derivation, reader=reader)

    def boom(timeout_millis=10_000):
        raise RuntimeError("boom")

    monkeypatch.setattr(pipeline._provider, "force_flush", boom)
    with caplog.at_level(logging.WARNING):
        assert pipeline.force_flush() is False
    assert any("force_flush failed" in record.getMessage() for record in caplog.records)
    pipeline.shutdown()


def test_force_flush_runs_trace_then_metrics():
    order: list = []

    class _Inner(SpanExporter):
        def export(self, spans):
            return SpanExportResult.SUCCESS

        def force_flush(self, timeout_millis=30000):
            order.append(("trace", timeout_millis))
            return True

    def metric_flush(timeout_millis):
        order.append(("metrics", timeout_millis))
        return True

    exporter = TransformingSpanExporter(_Inner(), transform=lambda span: span, on_flush=metric_flush)
    assert exporter.force_flush(timeout_millis=1234) is True
    assert order[0] == ("trace", 1234)
    assert order[1][0] == "metrics"
    assert 0 < order[1][1] <= 1234


def test_force_flush_skips_metrics_when_trace_exhausts_budget():
    calls: list = []

    class _Slow(SpanExporter):
        def export(self, spans):
            return SpanExportResult.SUCCESS

        def force_flush(self, timeout_millis=30000):
            time.sleep(0.03)
            return True

    exporter = TransformingSpanExporter(
        _Slow(), transform=lambda span: span, on_flush=lambda timeout_millis: calls.append(1) or True
    )
    assert exporter.force_flush(timeout_millis=5) is False
    assert calls == []


def test_force_flush_metric_failure_is_isolated(caplog):
    class _Inner(SpanExporter):
        def export(self, spans):
            return SpanExportResult.SUCCESS

        def force_flush(self, timeout_millis=30000):
            return False

    def bad_flush(timeout_millis):
        raise RuntimeError("boom")

    exporter = TransformingSpanExporter(_Inner(), transform=lambda span: span, on_flush=bad_flush)
    with caplog.at_level(logging.WARNING):
        assert exporter.force_flush() is False
    assert any("metric observer flush failed" in record.getMessage() for record in caplog.records)

    exporter = TransformingSpanExporter(
        _Inner(), transform=lambda span: span, on_flush=lambda timeout_millis: True
    )
    assert exporter.force_flush() is False


def test_force_flush_retries_pending_when_window_is_empty(make_span):
    flaky = _FlakyMetricExporter(fail_times=1)
    reader = PeriodicExportingMetricReader(
        _RetryingWindowExporter(flaky),
        export_interval_millis=600_000,
        export_timeout_millis=5_000,
    )
    pipeline = MetricPipeline(_metrics_config(), "svc", _derivation, reader=reader)
    pipeline.observe(make_span(attributes={"count.a": 5}))
    try:
        reader.collect(timeout_millis=5_000)
        assert _values(flaky.exports[0], "count.a") == [5]
        assert pipeline.force_flush(timeout_millis=1_000) is True
        assert len(flaky.exports) == 2
        assert _values(flaky.exports[1], "count.a") == [5]
        assert pipeline.force_flush(timeout_millis=1_000) is True
        assert len(flaky.exports) == 2
    finally:
        pipeline.shutdown()


def test_shutdown_does_not_wait_for_in_flight_export(make_span):
    class _BlockingExporter(_RecordingMetricExporter):
        def __init__(self) -> None:
            super().__init__()
            self.entered = threading.Event()
            self.release = threading.Event()

        def export(self, metrics_data, timeout_millis=10_000, **kwargs):
            self.entered.set()
            self.release.wait(5)
            self.exports.append(metrics_data)
            return MetricExportResult.SUCCESS

    blocking = _BlockingExporter()
    exporter = _RetryingWindowExporter(blocking)
    data = _window_data(make_span, 1)
    worker = threading.Thread(target=lambda: exporter.export(data))
    worker.start()
    try:
        assert blocking.entered.wait(2)
        started = time.monotonic()
        exporter.shutdown(timeout_millis=50)
        assert time.monotonic() - started < 0.5
    finally:
        blocking.release.set()
        worker.join(2)


def test_shutdown_pending_resend_uses_sdk_timeout(make_span):
    flaky = _FlakyMetricExporter(fail_times=1)
    exporter = _RetryingWindowExporter(flaky)
    assert exporter.export(_window_data(make_span, 3)) == MetricExportResult.FAILURE
    exporter.shutdown(timeout=250)
    assert flaky.timeouts[-1] == 250.0
    assert flaky.shutdown_count == 1


def test_shutdown_does_not_add_extra_budget_after_flush_timeout(monkeypatch):
    reader = InMemoryMetricReader()
    pipeline = MetricPipeline(
        _metrics_config(shutdown_timeout_ms=200), "svc", _derivation, reader=reader
    )

    def slow_flush(timeout_millis=10_000):
        time.sleep(0.3)
        return True

    captured: dict = {}
    real_shutdown = pipeline._provider.shutdown

    def fake_shutdown(timeout_millis=30_000):
        captured["timeout_millis"] = timeout_millis
        return real_shutdown(timeout_millis=50)

    monkeypatch.setattr(pipeline._provider, "force_flush", slow_flush)
    monkeypatch.setattr(pipeline._provider, "shutdown", fake_shutdown)
    started = time.monotonic()
    pipeline.shutdown()
    assert captured["timeout_millis"] <= 5.0
    assert time.monotonic() - started < 0.8


def test_pipeline_logs_startup_summary(caplog):
    with caplog.at_level(logging.INFO):
        pipeline = MetricPipeline(
            _metrics_config(), "svc", _derivation, reader=InMemoryMetricReader()
        )
    try:
        text = "\n".join(record.getMessage() for record in caplog.records)
        assert "metrics channel enabled: endpoint=aom-access.example.com protocol=grpc" in text
        assert "interval_ms=60000" in text
        assert "timeout_ms=30000" in text
        assert "shutdown_timeout_ms=10000" in text
    finally:
        pipeline.shutdown()


def test_shutdown_logs_health_summary(caplog):
    pipeline = MetricPipeline(_metrics_config(), "svc", _derivation, reader=InMemoryMetricReader())
    with caplog.at_level(logging.INFO):
        pipeline.shutdown()
    messages = [record.getMessage() for record in caplog.records]
    assert any("metrics channel shutdown summary:" in message for message in messages)


def test_pipeline_health_tracks_export_results_and_pending(monkeypatch, make_span):
    flaky = _FlakyMetricExporter(fail_times=2)
    monkeypatch.setattr(
        "agentarts_instrumentation.metrics.build_otlp_metric_exporter", lambda config: flaky
    )
    pipeline = MetricPipeline(_metrics_config(), "svc", _derivation)
    pipeline.observe(make_span(attributes={"count.a": 1}))
    try:
        assert pipeline.force_flush(timeout_millis=1_000) is True
        snapshot = pipeline.health()
        assert snapshot["export_fail"] == 2
        assert snapshot["pending_windows"] == 1
        assert snapshot["pending_points"] == 1
    finally:
        pipeline.shutdown()


def test_retry_exporter_logs_issue_counters(caplog, make_span):
    health = ChannelHealth()
    exporter = _RetryingWindowExporter(_FlakyMetricExporter(), health=health)
    health.inc("series_cap_dropped")
    try:
        with caplog.at_level(logging.WARNING):
            result = exporter.export(_window_data(make_span, 1))
        assert result == MetricExportResult.SUCCESS
        assert any("metrics channel loss counters" in r.getMessage() for r in caplog.records)
        assert health.snapshot()["export_ok"] == 1
    finally:
        exporter.shutdown(timeout_millis=1_000)


def test_pipeline_counts_observer_errors(make_span):
    def bad(span, attrs):
        raise RuntimeError("boom")

    pipeline = MetricPipeline(_metrics_config(), "svc", bad, reader=InMemoryMetricReader())
    try:
        with pytest.raises(RuntimeError):
            pipeline.observe(make_span(attributes={"count.a": 1}))
        assert pipeline.health()["observer_errors"] == 1
    finally:
        pipeline.shutdown()

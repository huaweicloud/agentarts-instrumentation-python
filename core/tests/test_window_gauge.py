# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""WindowGaugeMetrics: the reader's collect is the window boundary (spec V1)."""

from __future__ import annotations

import logging
import threading

import pytest
from agentarts_instrumentation.metrics import (
    MAX_SERIES_PER_METRIC,
    MAX_VALUES_PER_DIMENSION,
    OVERFLOW_VALUE,
    ChannelHealth,
    WindowGaugeMetrics,
)
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import InMemoryMetricReader


def collect(reader) -> dict:
    """``{metric: (unit, [(labels, value)])}`` for one collection cycle."""
    data = reader.get_metrics_data()
    out: dict = {}
    if data is None:
        return out
    for rm in data.resource_metrics:
        for sm in rm.scope_metrics:
            for m in sm.metrics:
                out[m.name] = (m.unit, [(dict(p.attributes), p.value) for p in m.data.data_points])
    return out


@pytest.fixture
def window():
    reader = InMemoryMetricReader()
    provider = MeterProvider(metric_readers=[reader])
    gauges = WindowGaugeMetrics(provider.get_meter("test"), attributes={"env": "prod"})
    return gauges, reader


def test_snapshot_and_zero(window):
    gauges, reader = window
    gauges.add("calls", 5, {"k": "a"})
    gauges.add("seconds", 1.5, {"k": "a"})
    gauges.add("calls", 2, {"k": "a"})
    first = collect(reader)
    # Empty unit: AOM appends _ratio / _seconds to gauges that carry one.
    assert first["calls"] == ("", [({"env": "prod", "k": "a"}, 7)])
    assert first["seconds"] == ("", [({"env": "prod", "k": "a"}, 1.5)])
    # The window is zeroed: nothing carries into the next cycle, and the
    # SDK does not re-emit the previous value.
    assert collect(reader) == {}
    gauges.add("calls", 1, {"k": "b"})
    assert collect(reader) == {"calls": ("", [({"env": "prod", "k": "b"}, 1)])}


def test_metrics_are_independent(window):
    gauges, reader = window
    gauges.add("a", 1, {"k": "x"})
    gauges.add("b", 2, {"k": "x"})
    assert collect(reader) == {
        "a": ("", [({"env": "prod", "k": "x"}, 1)]),
        "b": ("", [({"env": "prod", "k": "x"}, 2)]),
    }


def test_series_cap_drops_new_sets_and_warns_once(caplog):
    reader = InMemoryMetricReader()
    provider = MeterProvider(metric_readers=[reader])
    gauges = WindowGaugeMetrics(provider.get_meter("test"), max_series=2)
    with caplog.at_level(logging.WARNING):
        for index in range(5):
            gauges.add("m", 1, {"k": index})
        gauges.add("m", 1, {"k": 0})  # an existing set still counts
    assert len(collect(reader)["m"][1]) == 2
    assert sum("dimension sets" in record.getMessage() for record in caplog.records) == 1


def _gauges(max_values: int):
    reader = InMemoryMetricReader()
    provider = MeterProvider(metric_readers=[reader])
    return WindowGaugeMetrics(provider.get_meter("test"), max_values=max_values), reader


def _values(reader, metric: str, key: str) -> dict:
    return {labels[key]: value for labels, value in collect(reader)[metric][1]}


def test_default_caps_match_the_contract():
    assert MAX_SERIES_PER_METRIC == 4096
    assert MAX_VALUES_PER_DIMENSION == 64
    assert OVERFLOW_VALUE == "other"


def test_health_counts_folded_values_and_series_cap_drops():
    reader = InMemoryMetricReader()
    provider = MeterProvider(metric_readers=[reader])
    health = ChannelHealth()
    gauges = WindowGaugeMetrics(
        provider.get_meter("test"), max_series=2, max_values=1, health=health
    )
    gauges.add("m", 1, {"k": "a"})
    gauges.add("m", 1, {"k": "b"})  # folds b into other -> second series
    gauges.add("m", 1, {"k": "c"})  # folds into existing other series
    gauges.add("m", 1, {"k": "d", "x": "y"})  # new series over cap -> dropped
    snapshot = health.snapshot()
    assert snapshot["folded_other"] == 3
    assert snapshot["series_cap_dropped"] == 1


def test_unseen_dimension_values_beyond_the_cap_fold_into_other():
    gauges, reader = _gauges(2)
    for value in ("a", "b", "c", "d"):
        gauges.add("m", 1, {"conversation_id": value})
    gauges.add("m", 1, {"conversation_id": "a"})  # already seen this window: keeps its series
    assert _values(reader, "m", "conversation_id") == {"a": 2, "b": 1, "other": 2}
    # The value table is per window: the next window tracks new values again.
    gauges.add("m", 1, {"conversation_id": "c"})
    assert _values(reader, "m", "conversation_id") == {"c": 1}


def test_value_cap_is_per_dimension_key_and_per_metric():
    gauges, reader = _gauges(1)
    gauges.add("m", 1, {"conversation_id": "a", "le": "0.01"})
    gauges.add("m", 1, {"conversation_id": "b", "model_name": "x"})
    gauges.add("n", 1, {"conversation_id": "b"})
    assert collect(reader) == {
        "m": (
            "",
            [
                ({"conversation_id": "a", "le": "0.01"}, 1),
                ({"conversation_id": "other", "model_name": "x"}, 1),
            ],
        ),
        "n": ("", [({"conversation_id": "b"}, 1)]),
    }


def test_concurrent_adds(window):
    gauges, reader = window

    def worker():
        for _ in range(1000):
            gauges.add("m", 1, {"k": "a"})

    threads = [threading.Thread(target=worker) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert collect(reader) == {"m": ("", [({"env": "prod", "k": "a"}, 8000)])}

# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Probe metric wiring: access settings → MetricsConfig (spec v4 §3.7).

The trace channel is unaffected whenever the metric channel stays off.
"""

from __future__ import annotations

import agentarts_instrumentation.openjiuwen.inject as inj
import pytest
from agentarts_instrumentation import MetricsConfig
from agentarts_instrumentation.metrics import MetricPipeline
from agentarts_instrumentation.openjiuwen._version import __version__
from opentelemetry.sdk.metrics.export import InMemoryMetricReader


def _settings(**overrides) -> dict:
    settings = {
        inj.ENV_METRIC_ENDPOINT: "https://aom-access.cn-southwest-2.myhuaweicloud.com",
        inj.ENV_METRIC_TOKEN: "access-code",
        inj.ENV_PROJECT_ID: "project-1",
        inj.ENV_METRIC_PROM_ID: "prom-1",
    }
    settings.update(overrides)
    return settings


def test_metrics_config_from_complete_settings():
    config = inj._metrics_config(_settings(), "agent-1")
    assert isinstance(config, MetricsConfig)
    assert config.endpoint == "https://aom-access.cn-southwest-2.myhuaweicloud.com"
    assert config.protocol == "grpc"
    assert config.headers == {
        "authorization": "Bearer access-code",
        "projectid": "project-1",
        "promid": "prom-1",
    }
    assert config.attributes == {
        "resource_id": "agent-1",
        "resource_type": "agent",
        "probe_version": __version__,
    }


def test_project_id_label_comes_from_its_own_variable():
    config = inj._metrics_config(_settings(**{inj.ENV_LABEL_PROJECT_ID: "label-project"}), "agent-1")
    assert config.attributes["agentarts_project_id"] == "label-project"


def test_resource_type_comes_from_settings():
    config = inj._metrics_config(_settings(**{inj.ENV_RESOURCE_TYPE: "workflow"}), "agent-1")
    assert config.attributes["resource_type"] == "workflow"


def test_retired_label_variables_are_ignored():
    config = inj._metrics_config(
        _settings(
            **{
                "agentarts_deploy_env": "prod",
                "agentarts_namespace": "ns",
                "agentarts_app_name": "app",
                "agentarts_region": "cn-southwest-2",
                "agentarts_agent_version": "1.2.3",
                "agentarts_tenant_id": "tenant-1",
            }
        ),
        "agent-1",
    )
    assert set(config.attributes) == {"resource_id", "resource_type", "probe_version"}


def test_probe_config_satisfies_the_required_labels():
    pipeline = MetricPipeline(
        inj._metrics_config(_settings(), "agent-1"),
        "svc",
        lambda span, attrs: (),
        reader=InMemoryMetricReader(),
    )
    pipeline.shutdown()


def test_metrics_off_without_any_metric_variable():
    assert inj._metrics_config({}, "agent-1") is None


@pytest.mark.parametrize(
    "missing",
    [
        inj.ENV_METRIC_ENDPOINT,
        inj.ENV_METRIC_TOKEN,
        inj.ENV_PROJECT_ID,
        inj.ENV_METRIC_PROM_ID,
    ],
)
def test_metrics_off_when_incomplete(missing):
    settings = _settings()
    del settings[missing]
    assert inj._metrics_config(settings, "agent-1") is None


@pytest.mark.parametrize("value", ["false", "0", "no", "off", "OFF"])
def test_metrics_off_by_switch(value):
    assert inj._metrics_config(_settings(**{inj.ENV_AOM_ENABLE: value}), "agent-1") is None


def test_metrics_on_with_explicit_switch():
    assert inj._metrics_config(_settings(**{inj.ENV_AOM_ENABLE: "true"}), "agent-1") is not None


def test_metrics_missing_names_the_absent_variable():
    settings = _settings()
    del settings[inj.ENV_PROJECT_ID]
    assert inj._metrics_missing(settings) == [inj.ENV_PROJECT_ID]
    assert inj._metrics_disabled_reason(settings) == f"missing {inj.ENV_PROJECT_ID}"


def test_metrics_disabled_reason_reports_the_switch():
    settings = _settings(**{inj.ENV_AOM_ENABLE: "off"})
    assert inj._metrics_disabled_reason(settings) == f"disabled by {inj.ENV_AOM_ENABLE}"


def test_metrics_enabled_startup_summary_logs_no_secret(capsys):
    config = inj._metrics_config(_settings(), "agent-1")
    inj._log_metrics_enabled(config)
    err = capsys.readouterr().err
    assert "metrics channel enabled: endpoint=https://aom-access.cn-southwest-2.myhuaweicloud.com" in err
    assert "protocol=grpc interval_ms=60000 timeout_ms=30000 shutdown_timeout_ms=10000" in err
    assert "access-code" not in err


def test_trace_enabled_startup_summary_logs_config(capsys):
    from agentarts_instrumentation.config import ExporterConfig, Projection

    config = ExporterConfig(
        endpoint="https://apm-access.cn-southwest-2.myhuaweicloud.com",
        protocol="grpc",
        projection=Projection(
            preset="none", service_name="AgentArts.agent-1.default"
        ),
        queue_size=123,
        batch_size=7,
        export_attempts=3,
    )
    inj._log_trace_enabled(config)
    err = capsys.readouterr().err
    assert "trace channel enabled: endpoint=https://apm-access.cn-southwest-2.myhuaweicloud.com" in err
    assert "protocol=grpc preset=none service_name=AgentArts.agent-1.default" in err
    assert "queue_size=123 batch_size=7 export_attempts=3" in err
    assert "flush_interval_ms=500 export_timeout_ms=5000" in err

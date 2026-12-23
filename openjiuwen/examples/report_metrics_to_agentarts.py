# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""AgentArts metric connectivity test (trace chain + metric channel).

Emits one synthetic openjiuwen-shaped trace (AGENT root -> LLM + TOOL with
skill) through the SDK exporter and shuts the provider down, which flushes
the last metric window. The metric channel is a separate AOM endpoint with
its own access code / project / prom id; without those four variables only
the trace is reported.

Usage:
    set agentarts_agentops_apm_token=...            # trace token
    set agent_resource_id=...                       # agent id
    set agentarts_agentops_aom_exporter_endpoint=https://aom-access.cn-southwest-2.myhuaweicloud.com
    set agentarts_agentops_aom_access_code=...
    set agentarts_project_id=...
    set agentarts_agentops_aom_prometheus_id=...
    python openjiuwen/examples/report_metrics_to_agentarts.py
"""

from __future__ import annotations

import json
import os

import agentarts_instrumentation.openjiuwen  # noqa: E402, F401 - registers the agentarts derivations

# Requires the workspace packages to be installed (uv sync, or
# pip install -e core -e openjiuwen).
from agentarts_instrumentation import (  # noqa: E402
    ExporterConfig,
    MetricsConfig,
    Projection,
    build_exporter,
)
from opentelemetry.sdk.trace import TracerProvider  # noqa: E402
from opentelemetry.sdk.trace.export import SimpleSpanProcessor  # noqa: E402
from opentelemetry.trace import Status, StatusCode  # noqa: E402


def _env(name: str) -> str:
    return os.environ.get(name, "").strip()


def main() -> None:
    agent_id = _env("agent_resource_id")
    trace_token = _env("agentarts_agentops_apm_token")
    if not agent_id or not trace_token:
        raise SystemExit("Missing agent_resource_id / agentarts_agentops_apm_token")

    common = {"gen_ai.resource.id": agent_id, "gen_ai.resource.type": "agent"}
    endpoint = _env("agentarts_agentops_aom_exporter_endpoint")
    access_code = _env("agentarts_agentops_aom_access_code")
    project_id = _env("agentarts_project_id")
    prom_id = _env("agentarts_agentops_aom_prometheus_id")
    labels = {
        "resource_id": agent_id,
        "resource_type": "agent",
        "probe_version": agentarts_instrumentation.openjiuwen.__version__,
    }
    if _env("AGENTARTS_AGENT_PROJECT_ID"):
        labels["agentarts_project_id"] = _env("AGENTARTS_AGENT_PROJECT_ID")
    metrics = None
    if endpoint and access_code and project_id and prom_id:
        metrics = MetricsConfig(
            endpoint=endpoint,
            # gRPC metadata keys must be lowercase (the DSH probe's header form).
            headers={
                "authorization": f"Bearer {access_code}",
                "projectid": project_id,
                "promid": prom_id,
            },
            # Constant public labels; user_id / conversation_id are read from
            # each span by the derivation. agentarts_project_id is optional.
            attributes=labels,
        )
    else:
        print("metric variables incomplete: reporting the trace only")

    exporter = build_exporter(
        ExporterConfig(
            endpoint=_env("agentarts_agentops_apm_exporter_endpoint")
            or "https://apm-access.cn-southwest-2.myhuaweicloud.com",
            protocol="grpc",
            headers={"authentication": trace_token},
            projection=Projection(
                preset="agentarts",
                service_name=f"AgentArts.{agent_id}.default",
                attributes=common,
            ),
            metrics=metrics,
        )
    )
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    tracer = provider.get_tracer("agentarts-metrics-connectivity")

    # The derivation reads these two off every span.
    session = {"gen_ai.user.id": "demo-user", "gen_ai.conversation.id": "demo-session"}
    with tracer.start_as_current_span("agent.main.metric-test") as root:
        root.set_attribute("openjiuwen.trace.root", True)
        root.set_attribute("openjiuwen.agent.mode", "main")
        for key, value in session.items():
            root.set_attribute(key, value)
        with tracer.start_as_current_span("llm") as llm:
            for key, value in session.items():
                llm.set_attribute(key, value)
            llm.set_attribute("gen_ai.operation.name", "chat")
            llm.set_attribute("gen_ai.system", "openjiuwen")
            llm.set_attribute("gen_ai.provider.name", "demo-provider")
            llm.set_attribute("gen_ai.request.model", "demo-model")
            llm.set_attribute("gen_ai.usage.input_tokens", 100)
            llm.set_attribute("gen_ai.usage.output_tokens", 20)
            llm.set_status(Status(StatusCode.OK))
        with tracer.start_as_current_span("tool.read") as tool:
            for key, value in session.items():
                tool.set_attribute(key, value)
            tool.set_attribute("gen_ai.tool.name", "read_file")
            tool.set_attribute(
                "gen_ai.tool.call.arguments",
                json.dumps({"file_path": "/work/skills/demo/SKILL.md"}),
            )
            tool.set_status(Status(StatusCode.OK))

    # Drains the trace queue, then flushes the last metric window.
    provider.shutdown()
    print("reported one trace; metric channel:", "on" if metrics else "off")


if __name__ == "__main__":
    main()

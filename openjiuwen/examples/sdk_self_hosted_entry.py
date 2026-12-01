#!/usr/bin/env python3
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""SDK 形态接入示例：自建宿主（guide-sdk §4.1）。

适用边界：宿主代码由你掌控——你的代码自己调 ``init_observability``，
把 SDK exporter 作为 ``span_exporter_override`` 传入即可，零 patch、零钩子。

不适用：jiuwenswarm 这类服务型轮子宿主（内部初始化不由你调用）——
免改源码请用探针形态（guide-probe.md），或按 guide-sdk §4.2 的版本化方案。

用法：

    # 1. 只校验配置（凭证解析 + 平台参数，不上报）
    python sdk_self_hosted_entry.py --check

    # 2. 完整跑通：接入 → 产生一条最小演示 trace → 退出前排空缓冲
    AGENTARTS_AGENTOPS_APM_TOKEN=... AGENT_RESOURCE_ID=... \\
        python sdk_self_hosted_entry.py

说明：
- 凭证读取：``load_access_settings()``（进程环境 > env 文件、大小写不敏感）；
  也可 ``load_access_settings(default_env_file=...)`` 复用宿主 env。
- team 场景改调 ``openjiuwen.agent_teams.observability.init_observability``，
  签名相同。
- 真实宿主的业务根 span 必须走 agent-core 的 run span API（guide-sdk §4.4）；
  本示例仅为连通性演示手写了一条 LLM 形态 span。
- 导出是异步缓冲的；宿主正常关闭会经 provider.shutdown 传播排空，本示例
  为独立进程才手动调用。
"""

from __future__ import annotations

import sys

# 导入即注册 agentarts 投影，必须早于宿主初始化观测。
import agentarts_instrumentation.openjiuwen  # noqa: F401
from agentarts_instrumentation import (
    AccessSettings,
    ExporterConfig,
    Projection,
    build_exporter,
    load_access_settings,
)


def build_agentarts_exporter(settings: AccessSettings):
    """SDK 标准组装：投影 + 缓冲 + gRPC（guide-sdk §3 同一段代码）。"""
    return build_exporter(
        ExporterConfig(
            endpoint=settings.endpoint,
            protocol="grpc",  # 网关只开放 gRPC
            headers={"authentication": settings.token},
            projection=Projection(
                preset="agentarts",
                service_name=settings.service_name,
                attributes=settings.projection_attributes(),
            ),
        )
    )


def emit_demo_span() -> None:
    """产生一条最小演示 span（平台按 operation.name/model 归类为 LLM）。"""
    from opentelemetry import trace

    tracer = trace.get_tracer("agentarts.sdk.example")
    with tracer.start_as_current_span("agentarts.sdk.example.smoke") as span:
        span.set_attribute("gen_ai.operation.name", "chat")
        span.set_attribute("gen_ai.request.model", "sdk-self-hosted-demo")
        print("trace_id =", format(span.get_span_context().trace_id, "032x"))


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    settings = load_access_settings()

    if not settings.enabled:
        print("agentarts_agentops_otel_agent_apm_enable 已关闭，跳过接入")
        return 1
    if not settings.configured:
        print(
            "缺少 agentarts_agentops_apm_token / agent_resource_id"
            "（用 AGENTARTS_ENV_FILE 或 default_env_file 指定 env 文件）",
            file=sys.stderr,
        )
        return 2

    print(f"endpoint     = {settings.endpoint}")
    print(f"service_name = {settings.service_name}")
    print(f"display_name = {settings.display_name}")
    print(f"attributes   = {settings.projection_attributes()}")
    if "--check" in args:
        return 0

    # —— guide-sdk §4.1 接入点：宿主自己的 init_observability 调用 ——
    from openjiuwen.extensions.observability.config import ObservabilityConfig
    from openjiuwen.extensions.observability.setup import init_observability

    init_observability(
        ObservabilityConfig(enabled=True, service_name=settings.service_name),
        span_exporter_override=build_agentarts_exporter(settings),
    )
    print("init_observability() done（SDK exporter 已成为 span 汇出口）")

    emit_demo_span()

    # 独立进程退出前手动排空；常驻宿主由自身关闭链触发，无需这行。
    from opentelemetry import trace

    trace.get_tracer_provider().shutdown()
    print("shutdown done（缓冲已排空）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

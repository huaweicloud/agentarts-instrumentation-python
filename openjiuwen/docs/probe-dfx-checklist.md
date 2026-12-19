# 框架探针 DFX 必做 Checklist 与设计参考

适用于 Python / Node.js / Java / Go / .NET 等语言的框架自动插桩探针（SDK 覆盖、import/require hook、
javaagent、启动脚本或 eBPF）。本文档沉淀通用 DFX 要求，并以 `agentarts-instrumentation` 探针作为参考实现。

术语：DFX = Design for X，涵盖可靠性、可观测性、安全、性能、兼容性、可测试性、可维护性、可运维性。

优先级：

- **P0**：必做项，缺失时不应发布。
- **P1**：推荐的工程化增强项。
- **P2**：可选项 / 按场景取舍。

---

## 1. 核心设计原则

1. **观测面不侵入业务面**：业务线程只做内存级轻量工作，网络 I/O、重试、序列化全部在后台线程。
2. **失败必须降级且有界**：探针异常、队列、缓冲、重试、高基数、日志都必须有硬上限和明确丢弃策略。
3. **配置与语义尽早校验**：错误在构造期暴露；“未启用”必须说明原因，不靠启动后静默失败。
4. **自观测是一等公民**：探针必须能回答“通道是否启用、参数是什么、发了多少、丢了多少、最近一次成功时间”。
5. **凭据最小暴露**：token、header、PII 不进入日志；内容采集范围可控。
6. **可回归、可回滚**：纯净环境端到端回归；安装 / 卸载 / 升级幂等。

---

## 2. 参考架构（数据面 / 控制面分离）

```text
宿主进程
├─ Injector / Adapter（启动钩子：.pth / require / javaagent / init）
│    ├─ 延迟激活：目标框架观测模块 import 时才 patch
│    ├─ 幂等标记 + 旧绑定清理
│    ├─ 宿主原生 exporter / 其他探针冲突检测 → standdown
│    └─ 配置/凭据解析（env + 宿主 .env），构造期 fail-fast
├─ 数据面（业务线程）
│    ├─ Normalizer / Projector：span → 平台语义属性（纯函数，失败回退原 span）
│    ├─ Dispatcher：成功投影 → trace 入队 + metrics 增量聚合
│    ├─ TracePipeline：有界队列 + flusher 线程 + 批量有限重试 + 丢弃汇总
│    └─ MetricsPipeline：私有 MeterProvider + 窗口聚合 + 失败窗口 pending 重发
└─ 控制面 / 观测面
     ├─ ChannelHealth：进程内计数 + health() 快照
     ├─ 启动摘要 / 禁用原因 / 限频告警日志
     └─ ShutdownCoordinator：flush/shutdown 时间预算分配 + 异常隔离 + 构造失败清理
```

---

## 3. DFX 必做 Checklist

### A. 注入与宿主兼容性（Integration / Compatibility）

- [ ] **P0 延迟注入**：不在进程启动最早期强制初始化 SDK，等目标框架观测入口实际加载时再 patch，避免导入顺序问题。
- [ ] **P0 幂等**：重复安装、重复 import、多次启动钩子执行都不能重复挂 exporter 或重复上报。
- [ ] **P0 冲突检测**：检测宿主原生 OTLP / 其他探针；冲突时明确日志说明并 standdown，避免双倍 span/metric。
- [ ] **P0 多进程/沙箱传播**：子进程、worker、沙箱进程能重新布防；凭据通过 env 或宿主 `.env` 传播，不依赖父进程内存。
- [ ] **P0 失败不影响宿主**：注入/patch 失败只输出可操作错误，不阻塞宿主启动；卸载/回滚路径可行。
- [ ] **P0 兼容性矩阵**：目标框架版本 × 运行时版本 × 部署形态（同步/异步、多线程、fork）有明确支持范围。
- [ ] **P1** 热重载、动态开关、无重启升级；诊断命令（status / doctor）。

### B. 业务无侵扰 / 故障隔离（Reliability - Isolation）

- [ ] **P0 业务路径零网络**：业务线程禁止同步 exporter 调用、禁止获取可能长时间阻塞的锁。
- [ ] **P0 全回调异常隔离**：投影、observer、指标派生、flush、shutdown 每层 try/except，异常不得抛回宿主。
- [ ] **P0 投影失败回退**：转换失败导出原始 span；过滤是显式行为；失败次数要计数且告警限频。
- [ ] **P0 不污染全局状态**：不修改宿主/其他探针的全局 provider；需要时创建私有 provider。
- [ ] **P0 构造/关闭清理**：构造失败清理已启动线程/channel；trace 关闭异常不能阻止 metrics 关闭。
- [ ] **P0 避免无限等待**：所有 join、acquire、flush 都带 deadline；慢链路不能拖死停机。
- [ ] **P1** 业务延迟/CPU 开销预算纳入基准回归（如 p99 增量、CPU 占比上限）。

### C. 可靠性与容量（Reliability & Capacity）

- [ ] **P0 有界队列**：trace 队列同时限制条数和估算字节；明确超限丢弃策略（通常丢最旧）并记录丢弃数。
- [ ] **P0 有限重试**：批次失败重试次数有限 + 指数退避 + 总 deadline；耗尽计数并提供排查提示（endpoint/凭据/网络）。
- [ ] **P0 重试恢复可观察**：重试成功输出恢复日志；持续失败做状态汇总而不是逐条刷屏。
- [ ] **P0 Metrics 失败窗口保留**：失败窗口进入有界 pending，下一周期合并重发；明确 at-least-once 语义与重复风险。
- [ ] **P0 高基数防护**：每指标 series 上限、单维度取值上限并折叠为 `other`、建议再加 label 字节上限。
- [ ] **P0 优雅关闭与 flush**：flush 共享调用方 deadline；trace/metrics 预算清晰；最终窗口尽力导出；超时不能静默。
- [ ] **P0 进程异常退出语义声明**：崩溃/强杀允许丢哪些数据（队列/当前窗口），除非显式实现磁盘 spool。
- [ ] **P1** 过载降级：采样、按优先级丢弃（先丢低价值 span/高维指标）。

### D. 可观测性（Observability / Self-monitoring）

- [ ] **P0 启动摘要**：每个通道输出是否启用、endpoint（脱敏）、protocol、preset、queue/batch/retry/interval/timeout 等，不打印 token/header。
- [ ] **P0 禁用原因明确**：缺配置时指出缺哪些变量/开关关闭/宿主冲突，不静默关闭。
- [ ] **P0 健康计数**：
  - trace：`enqueued / exported / dropped_queue / dropped_export / export_ok / export_fail / retries / transform_failed / queue 深度 / last_success_ts`
  - metrics：`export_ok / export_fail / pending / dropped_windows / folded_other / series_cap_dropped / missing_label_fallback / observer_errors / last_success_ts`
- [ ] **P0 关键节点汇总日志**：批次丢弃、flush 超时、shutdown、损耗计数变化均输出摘要。
- [ ] **P0 告警限频**：transform 失败首次 + 时间窗口限频 + 累计计数；observer 异常去重；队列丢弃首次 + 汇总。
- [ ] **P0 可查询接口**：进程内 `health()` / status API 或 CLI 诊断，异常时不用翻日志才能判断状态。
- [ ] **P1** 诊断审计模式（逐 span/逐批记录），默认关闭，按需开启。

### E. 安全与隐私（Security）

- [ ] **P0 凭据来源**：仅从环境变量/密钥文件读取；不硬编码、不写入仓库。
- [ ] **P0 日志脱敏**：token、access code、header、userinfo 不进入日志/异常信息；启动摘要做 endpoint 脱敏。
- [ ] **P0 输入校验**：header 值禁止 CRLF；gRPC metadata 键小写；协议/路径/超时组合构造期校验。
- [ ] **P0 传输安全**：TLS 默认开启，明文/跳过校验必须显式 opt-in。
- [ ] **P0 PII 控制**：preset 提供字段白名单/drop/rename/truncate/redact 策略；内容采集有开关。
- [ ] **P0 最小权限**：凭据只给上报最小权限；临时文件 0600；租户/项目隔离 headers 正确。
- [ ] **P1** 制品签名/哈希校验、依赖漏洞扫描、SBOM。

### F. 性能与资源（Performance & Resource）

- [ ] **P0 异步导出**：批处理 + 后台导出线程；指标按窗口聚合而非逐 span 上报。
- [ ] **P0 内存封顶**：队列条数/字节、metrics series、pending 窗口/点数、去重集合全部有硬上限。
- [ ] **P0 日志上限**：限频 + 累计计数，禁止逐 span/逐请求异常打印堆栈。
- [ ] **P0 不做无谓深拷贝**：仅对进入导出的 span 做必要克隆/投影。
- [ ] **P1** 基准测试门禁：延迟、CPU、内存、启动时间、shutdown 时间基线。

### G. 可运维 / 可部署（Operability / Deployability）

- [ ] **P0 一键安装/卸载/回滚**；安装后输出 armed/applied 等启动自检日志。
- [ ] **P0 配置文档与示例**：env/schema 清单、最小可用示例、常见错误排查。
- [ ] **P0 启动健康自检**：宿主就绪后能确认探针是否生效（日志/status）。
- [ ] **P0 纯净环境端到端回归脚本**：每次发布在全新容器/进程安装、重启、发真实请求、验证平台入库。
- [ ] **P1** 升级兼容性说明、版本号与产物/tag 强一致、发布自动化。

### H. 可测试性（Testability）

- [ ] **P0 单元测试覆盖**：正常导出、失败、异常、超时、阻塞、丢弃、重试恢复、flush/shutdown、并发 add/collect。
- [ ] **P0 故障注入测试**：fake/blocking/fail exporter；shutdown 抛异常；observer 异常；导出返回 FAILURE。
- [ ] **P0 契约测试**：span 属性、metric 名、label、必填 label 固定并受 semconv 常量约束。
- [ ] **P0 安全测试**：断言 token 不出现在日志与启动摘要；CRLF 校验。
- [ ] **P0 端到端测试**：纯净 Docker/临时进程验证 trace + metrics 真正入库（平台 API 查询验证）。
- [ ] **P1** 混沌测试：断网 1/3/5 分钟、DNS 抖动、5xx、token 过期、SIGKILL；长稳/内存 soak。
- [ ] **P1** 多框架版本 CI 矩阵。

### I. 可维护性 / 可扩展性（Maintainability）

- [ ] **P0 分层解耦**：注入适配层 / 投影层 / 派生层 / 导出层分离，核心不写死框架细节。
- [ ] **P0 注册机制**：框架适配、投影 preset、指标派生通过注册表扩展，避免 if/else 堆叠。
- [ ] **P0 语义常量集中**：指标名/label/属性 key 集中在 semconv 模块；契约变更可审计。
- [ ] **P0 文档同步**：design、semantics、probe guide、接入指南与代码同步更新。
- [ ] **P1** 版本化契约、弃用策略、CHANGELOG 自动化。

---

## 4. 多框架接入适配要点

| 框架/形态 | 必要额外检查 |
|---|---|
| Python | `.pth`/import hook 延迟布防；fork/spawn 后重新初始化；venv/site-packages 隔离；子进程 env 透传 |
| Node.js | `--require`/ESM loader；`worker_threads`/cluster；AsyncLocalStorage 上下文传播；包管理器兼容 |
| Java | javaagent `premain`；classloader 隔离；依赖 shade 防冲突；线程池/异步上下文传播 |
| Go | 无自动注入时需显式初始化或 eBPF；context 传播；静态二进制体积；内核/CO-RE 兼容 |
| .NET | `ActivitySource`/DiagnosticListener；AssemblyLoadContext；AOT/裁剪兼容 |
| eBPF 探针 | 内核版本矩阵、权限/容器兼容、采样与开销上限、热升级、无事件丢失路径 |

通用要求：注入点幂等、目标模块不存在时安全跳过、多进程/多线程并发初始化加锁、宿主已有 OTLP 配置时检测冲突。

---

## 5. 发布前 Definition of Done（验收 10 问）

1. 全新环境一条命令能安装、生效、卸载/回滚吗？
2. Collector 断网 10 分钟，宿主延迟/内存是否仍然有界，丢弃量是否可见？
3. trace/metrics 各自丢了什么、丢了多少、为什么丢，能否从日志或 `health()` 得到？
4. 启动摘要能否回答“开没开、连哪里、参数是什么、为什么没开”？
5. 投影/派生/observer 异常是否绝不影响宿主与另一通道？
6. flush/shutdown 是否有明确预算，最后一窗能否尽力导出，慢链路是否不会拖死停机？
7. 配置错误（缺 label、header 非法、超时非法、preset 不存在）是否构造期直接报错？
8. token/header/PII 是否确认不进入日志？敏感字段是否可裁剪？
9. 高基数/超长 label 场景内存是否封顶并有丢弃计数？
10. 是否在纯净 Docker/临时进程中完成过 trace + metrics 双通道平台入库验证？

---

## 6. 常见反模式（避免）

- 业务线程里直接同步发送 OTLP 或等待导出锁；
- 无界队列、无界 pending、无界 series、无上限重试；
- 探针异常直接抛给宿主，或转换失败导致整个批次丢失；
- 每个 span 打一条 warning 堆栈（日志风暴）；
- 直接把宿主/全局 provider 替换掉，或与宿主原生 OTLP 叠加导致重复上报；
- token 出现在日志/启动摘要/异常栈里；
- 关闭时无预算 join 或忽略 `shutdown` 异常，导致另一通道数据未收尾；
- 只有“静默丢弃”，没有计数、告警、汇总，导致运维无法判断数据缺失原因。

---

## 7. 本仓库参考实现对照

当前 `agentarts-instrumentation` 探针覆盖上述大部分 P0 项：

- 注入与冲突检测：[inject.py](../src/agentarts_instrumentation/openjiuwen/inject.py)
- 双通道隔离与健康观测：[factory.py](../../core/src/agentarts_instrumentation/factory.py)、
  [metrics.py](../../core/src/agentarts_instrumentation/metrics.py)、
  [buffer.py](../../core/src/agentarts_instrumentation/exporter/buffer.py)
- 投影失败回退与异常隔离：[transform.py](../../core/src/agentarts_instrumentation/exporter/transform.py)
- 纯净 Docker 端到端回归：[probe_smoke.py](../docker/probe_smoke.py)
- 语义契约常量：[semconv.py](../../core/src/agentarts_instrumentation/semconv.py)

按本 checklist 仍可继续补齐的项：

- label 字节级上限（当前仅 series / 维度取值上限）；
- 平台侧自监控指标暴露（当前仅日志 + 进程内 `health()`）；
- 磁盘 spool（明确选择不做时需要在文档声明）；
- 宿主 SIGTERM 下主动触发 exporter `shutdown()` 的约定或适配钩子。

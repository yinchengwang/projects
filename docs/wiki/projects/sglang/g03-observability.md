---
project: sglang
feature: observability
title: 可观测与指标
page_type: feature
schema_version: 1
refs:
  - path: python/sglang/srt/observability/metrics_collector.py
    symbols: [MetricsCollector]
  - path: python/sglang/srt/observability/trace.py
    symbols: [TraceEvent, TraceThreadContext, SpanAttributes]
---

# 可观测与指标

## 一句话职责

把「这个请求花了多久、排队排了多久、缓存命中多少」变成可采集的数字与可串联的 span，让推理服务的性能问题能被定位。

## 机制是什么

推理服务的可观测与普通 Web 服务有一个本质区别：**它的性能瓶颈不在请求处理，而在排队。**

一个 Web 请求的处理时间是确定的（解析 + 查库 + 渲染）；一个推理请求的处理时间由「排队时间 + 实际计算时间」组成，而**排队时间可以差几十倍**——取决于当时 GPU 上有多少别的请求。**这意味着「平均延迟」这个指标几乎没有诊断价值**，必须能分解出「等了多少」与「算了多少」。

**第二个区别是「指标与 trace 的分工」。** 指标回答「整体健康吗」，trace 回答「这一个请求发生了什么」。**推理服务里 trace 尤其重要**，因为单个请求的路径极长：HTTP → tokenizer 进程 → scheduler → 等待批 → GPU 前向 → detokenizer → HTTP。**没有 trace 就看不出时间花在哪一段。**

**第三个区别是「多进程让可观测变难」。** sglang 的调度器、分词器、detokenizer 是三个进程，**它们的指标与 span 必须能拼成一条链**——否则「GPU 用了 200ms」和「客户端看到 2s」之间的 1.8 秒就成了黑洞。

## 怎么实现的

**`trace.py` 集成 OpenTelemetry**，但集成方式是「**可降级**」的：

```python
opentelemetry_imported = False
opentelemetry_initialized = False
_trace_context_propagator = None
tracer: Optional[trace.Tracer] = None

try:
    from opentelemetry import context, propagate, trace
    from opentelemetry.exporter.otlp.proto.grpc.trace_exporter import (
```

**模块级的三个标志位加一个 try/except import**，说明 **OpenTelemetry 是可选依赖**：没装就不导入，trace 功能整体降级为「不产出 span」而不是「启动失败」。**这对推理服务很关键**——生产环境不会为了开监控就强制装一整套 OTel 栈。

**`TRACE_HEADERS = ["traceparent", "tracestate"]` 是 W3C Trace Context 的标准头。** **`extract_trace_headers(headers)` 从 HTTP 头里提取上游传来的 trace 上下文**——这让 sglang 能接进一条跨服务的 trace 链。**「支持 W3C 标准头」意味着不需要为 sglang 单独配置上游系统的埋点。**

**`global_trace_modules` 配合 `--trace-modules` 参数控制「哪些模块可以发 span」**：

```python
# Modules allowed to emit spans (from --trace-modules); None means no filtering.
global_trace_modules: Optional[List[str]] = None
```

**`None` 表示不过滤（全开），否则只有列出的模块能发。** 这是一个「**按需开启**」的设计：**默认全开，出问题时再收紧**。**代价是要在每个发 span 的地方检查一遍自己在不在名单里**。

**`get_global_trace_level()` / `set_global_trace_level(level)` 是一个全局的 trace 级别开关**——**采样率级别的控制**。**「全局」意味着它是进程级的**，多个线程共享。

**`TraceCustomIdGenerator` 负责生成 trace_id 与 span_id**：

```python
def generate_trace_id(self) -> int:
def generate_span_id(self) -> int:
def preset_next_span_id(cls, span_id: int):
```

**`preset_next_span_id` 是个类方法——「预置下一个 span id」。** 这说明**某些场景下 span id 是由外部决定的**（比如从上游的 trace 头继承，或者为了让某个子 span 与另一个进程的 span 对齐）。**「预置」这个词暴露了它的用途：多进程场景下，某个 span 的 id 需要由发起方指定。**

**`_get_host_id()` 是「本机标识」**——多机部署时，**光有 trace_id 不够，还要知道这个 span 是哪台机器发出的**。

**`fastapi_telemetry_disabled_kwargs()` 这个函数名很说明问题**：**FastAPI 本身也有内置的请求遥测**（`/metrics` 端点、请求耗时日志）。**sglang 需要一个函数来「关掉 FastAPI 的自动遥测」**——因为它自己有更细粒度的指标，两套并存会重复采集、且口径不一致。**「关掉框架自带的、只留自己的」是所有自建可观测系统的第一步。**

**`process_tracing_init(...)` 是初始化入口**，它接受配置、初始化 exporter、设置全局 tracer。**注意它的命名是「process」而不是「setup」**——**初始化是一次性的全局副作用**。

**`MetricsCollector` 家族按角色分工**，角色常量说明了有哪些采集点：

```python
STAT_LOGGER_ROLE_SCHEDULER
STAT_LOGGER_ROLE_TOKENIZER
STAT_LOGGER_ROLE_STORAGE
STAT_LOGGER_ROLE_RADIX_CACHE
STAT_LOGGER_ROLE_EXPERT_DISPATCH
```

**五个角色**——调度器、分词器、存储、基数树缓存、专家分发（MoE 专用）。**「按进程/组件分角色」而不是「按指标类型分」**，是因为**采集点分散在不同进程里，指标必须带上「我是谁」这个标签才能被聚合**。

**`SchedulerMetricsCollector` 与 `StorageMetricsCollector` 并列**，说明**「调度侧指标」与「存储侧指标」是分开采集的**。前者关心排队、批大小、token 吞吐；后者关心显存、KV 占用、缓存命中率。**「排队指标」与「资源指标」必须分开**，因为它们的诊断方向完全不同：**排队差 → 批策略问题；资源差 → 显存规划问题。**

**`Routering` 与 `DPBalanceStats` 这类结构在 metrics_collector 里**（`DPCooperationInfo` / `DPBalanceStats`）——**数据并行下的负载均衡指标**。这说明**可观测覆盖到了「多机视角」，不只是「单请求视角」**。

## 关键取舍

**源码事实：** `trace.py` 用模块级标志 `opentelemetry_imported` / `opentelemetry_initialized` 与 try/except import 让 OpenTelemetry 成为可选依赖；未安装时 `tracer` 保持 `None`。

**源码事实：** `TRACE_HEADERS = ["traceparent", "tracestate"]`（W3C Trace Context 标准头），`extract_trace_headers(headers)` 从 HTTP 头提取上游 trace 上下文。

**源码事实：** `global_trace_modules` 注释写「Modules allowed to emit spans (from --trace-modules); None means no filtering」。

**源码事实：** 存在 `get_global_trace_level()` / `set_global_trace_level(level)` 的全局 trace 级别开关。

**源码事实：** `TraceCustomIdGenerator` 提供 `generate_trace_id` / `generate_span_id`，以及**类方法** `preset_next_span_id(cls, span_id)`；另有 `_get_host_id()` 取本机标识。

**源码事实：** 存在 `fastapi_telemetry_disabled_kwargs()`，用于关闭框架自带的遥测。

**源码事实：** 指标采集按角色划分，常量含 `STAT_LOGGER_ROLE_SCHEDULER` / `STAT_LOGGER_ROLE_TOKENIZER` / `STAT_LOGGER_ROLE_STORAGE` / `STAT_LOGGER_ROLE_RADIX_CACHE` / `STAT_LOGGER_ROLE_EXPERT_DISPATCH`；采集器有 `MetricsCollector` / `SchedulerMetricsCollector` / `TokenizerMetricsCollector` / `StorageMetricsCollector` / `RadixCacheMetricsCollector`。

**源码事实：** 另有 `DPCooperationInfo` / `DPBalanceStats` / `SchedulerStats` 等结构，覆盖数据并行下的协作与负载均衡。

**架构推论：** 「OTel 可选、缺失即降级」是**开放服务的标准姿态**。**强制依赖会抬高部署门槛，且很多用户根本不需要分布式追踪**。**代价是「装了但配错」的情形更难排查**——比如 exporter 地址写错时，系统安静地什么都不产出。

**架构推论：** 「按组件分角色打标签」而不是「按指标类型」是**多进程系统的必然选择**。**同一个指标（如「token 吞吐」）在调度器与分词器两个进程里都有各自的版本，必须靠角色标签区分**。**这与分布式日志里的 `service` / `instance` 标签同源**。

**架构推论：** 「调度指标」与「存储指标」分开采集，**是因为它们的诊断方向相反**。排队差说明批策略要调（加大批、减少 prefill 干扰）；显存差说明缓存策略要调（页大小、淘汰策略）。**把两类指标混在一个 dashboard 上，就没法直接读出「该改哪一层」。**

**架构推论：** `preset_next_span_id` 这个类方法的存在，说明**「span id 由外部决定」是多进程 trace 的必要能力**——**一个请求跨三个进程，谁来分配 id 必须在协议里定下来**。sglang 的选择是「发起方预置」，这与 W3C Trace Context 的「上游决定 trace id、下游延续」一致。

**架构推论：** 「关掉 FastAPI 自带遥测」是个容易忽略但很重要的动作。**两套遥测并存会产生「同一个请求被计了两次」的口径混乱**，且 FastAPI 的粒度远低于 sglang 需要的（它不知道排队时间、不知道批大小）。**「自建可观测系统必须先关掉框架的」是一条实用纪律**。

对 agent 工程最直接的价值有五条。其一，**「排队时间与计算时间必须分开」**：agent 的用户感知延迟里，「等模型」通常占大头，**不分离就永远不知道该优化模型还是优化编排**。其二，**「W3C Trace Context 标准头」**：agent 系统横跨多个服务时，**用标准头就能接入现成的追踪链路**。其三，**「按组件打角色标签」**：agent 的模型侧、工具侧、记忆侧各自的指标必须可区分。其四，**「先关掉框架自带遥测」**：agent 若同时用框架日志与自建指标，**口径必然打架**。其五，**「span id 可由发起方预置」**：agent 的多进程链路里，**谁分配 trace id 必须在协议里定死**。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `python/sglang/srt/observability/trace.py` | `TraceEvent` | trace 事件结构 |
| `python/sglang/srt/observability/trace.py` | `TraceThreadContext` | 线程级 trace 上下文 |
| `python/sglang/srt/observability/trace.py` | `SpanAttributes` | span 属性定义 |
| `python/sglang/srt/observability/trace.py` | `TraceCustomIdGenerator` | trace id / span id 生成与预置 |
| `python/sglang/srt/observability/trace.py` | `extract_trace_headers` | 从 HTTP 头提取 W3C trace 上下文 |
| `python/sglang/srt/observability/trace.py` | `global_trace_modules` | 按 `--trace-modules` 过滤发 span 的模块 |
| `python/sglang/srt/observability/trace.py` | `fastapi_telemetry_disabled_kwargs` | 关闭框架自带遥测 |
| `python/sglang/srt/observability/metrics_collector.py` | `MetricsCollector` | 指标采集基类 |
| `python/sglang/srt/observability/metrics_collector.py` | `SchedulerMetricsCollector` | 调度侧指标采集 |
| `python/sglang/srt/observability/metrics_collector.py` | `StorageMetricsCollector` | 存储侧指标采集 |
| `python/sglang/srt/observability/metrics_collector.py` | `RadixCacheMetricsCollector` | 前缀缓存指标采集 |
| `python/sglang/srt/observability/metrics_collector.py` | `STAT_LOGGER_ROLE_*` | 采集角色标签常量 |

## 参考

- [sglang 源码仓库](https://github.com/sgl-project/sglang)
- [sglang 源码：python/sglang/srt/observability/trace.py](https://github.com/sgl-project/sglang/blob/main/python/sglang/srt/observability/trace.py)
- [sglang 源码：python/sglang/srt/observability/metrics_collector.py](https://github.com/sgl-project/sglang/blob/main/python/sglang/srt/observability/metrics_collector.py)
- [OpenTelemetry Python 文档](https://opentelemetry.io/docs/languages/python/)
- [W3C Trace Context 规范](https://www.w3.org/TR/trace-context/)

## 与主核 / AI 的关系

sglang 的可观测与主核（多模态数据库内核）的监控在表面上完全不同——一个盯 GPU 与排队，一个盯页与锁——但**它们面对的诊断问题结构完全一致**，而且**主核其实更依赖这套东西**。

**「排队时间必须与执行时间分开」在数据库里是同样甚至更迫切的需求。** 一个 SQL 查询慢，可能是**等锁**（别的长事务持锁）、**等 IO**（页不在 buffer pool）、**等 CPU**（执行计划本身贵）、**等网络**（分布式事务的协调）。**这四种「等」需要完全不同的修复动作**：等锁要缩短事务、等 IO 要加内存或改索引、等 CPU 要改计划。**PostgreSQL 的 `pg_stat_activity` 把 `wait_event_type`（Lock / IO / Client / Activity）作为一级分类，就是这条原则的体现**。

sglang 的对应分类是「排队 vs 前向 vs detokenize」——**同样是「按等什么分类」**。

**「按组件打角色标签」两边都需要，但主核的角色更细。** PostgreSQL 有 `pg_stat_database`（按库）、`pg_stat_user_tables`（按表）、`pg_stat_activity`（按会话）、`pg_stat_io`（按对象）；sglang 有 scheduler / tokenizer / storage / radix_cache / expert_dispatch。**共同点是「同一个指标在不同组件的视角下含义不同，必须分开」**——**这与分布式系统的「service / instance / operation」标签层次完全一致**。

**「W3C 标准头」在数据库世界里对应 SQL 标准与 JDBC 的连接参数**——**PostgreSQL 通过 `application_name` 让外部系统把请求与数据库活动关联起来**，这与 sglang 用 `traceparent` 头是同一个目的：**让一条端到端的链路能跨越组件边界**。**区别在于数据库用「应用名」（粗粒度、靠人看），sglang 用「trace 上下文」（细粒度、可自动拼接）**。

**「先关掉框架自带遥测」在数据库侧对应「不要同时开 `log_min_duration_statement` 与 pg_stat_statements 而不区分口径」**。**两套统计并存且口径不一时，最常见的误判是「系统变慢了」——其实只是某套统计开始记录了以前不记的东西**。

**「trace 的开销必须可控」是推理服务特有的敏感点。** 数据库的 trace 开销（`pg_stat_statements` 采样）对业务的影响相对小；**推理服务的 trace 是在热路径上**——每个 token 的生成都要记事件。**所以「哪些模块可以发 span」（`--trace-modules`）与「全局 trace 级别」两级开关是必需的**：**默认全开便于排障，出问题时能立刻收紧**。**这是一个「平时要能看、出事要能关」的双重要求**。

**「指标必须能定位到层」是两边共有的最高原则。** 主核的 `pg_stat_statements` 要带 `queryid`（归一化后的语句指纹），sglang 的指标要带 `role` 标签。**没有这个维度，指标就退化成「一个总数」，无法回答「是哪一层出的问题」**。

对 agent 工程最直接的价值有五条。其一，**「排队时间与计算时间必须分开」**：agent 的用户感知延迟里「等模型」通常占大头，**不分离就永远不知道该优化模型还是优化编排**。其二，**「W3C Trace Context 标准头」**：agent 系统横跨多个服务时，用标准头就能接入现成的追踪链路。其三，**「按组件打角色标签」**：agent 的模型侧、工具侧、记忆侧各自的指标必须可区分。其四，**「先关掉框架自带遥测」**：agent 若同时用框架日志与自建指标，口径必然打架。其五，**「trace 开销必须可控」**：agent 的热路径上做 trace，**必须有「默认开、能收紧」的两级开关**。

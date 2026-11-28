---
project: triton-server
feature: tracer
title: 链路追踪
page_type: feature
schema_version: 1
refs:
  - path: src/tracer.h
    symbols: [TraceManager, TraceSetting, TraceFile, TraceStartOptions]
  - path: src/tracer.cc
    symbols: [TraceSetting, TraceFile]
---
## 一句话职责

记录每次推理的完整轨迹：什么时候开始、哪个模型、什么输入输出、耗时多少。

## 机制是什么

**Triton 的追踪系统是「平台级」的**——**它追踪的不是「函数调用」，而是「一次推理活动」**。

**三个核心概念**：

1. **Trace（一次完整轨迹）**：**一个请求从进来到离开的全过程**；
2. **Activity（活动）**：**轨迹里的一个阶段**（**如「推理」「后端执行」「响应发送」**）；
3. **Setting（设置）**：**追踪什么、追多少、追到哪去**。

**三个设置维度值得注意**：

- **`level`**：**追踪级别**（**不追 / 只追错误 / 追全部**）；
- **`rate`**：**采样率**（**千分之一之类的比例**）；
- **`count`**：**追踪多少条后停止**（**「追 100 条就停」**）；
- **`log_frequency`**：**日志打印频率**。

**「`count` 这个维度很特别」**——**它让追踪可以「抓一把样本就停」**，**这对「问题复现后就关掉」的调试场景极有用**。

**第二个要点是「设置可以分层更新」**——**`NewSetting` 结构体的每个字段都是「一个清除标志 + 一个可选新值」**。

## 怎么实现的

**`TraceManager` 是「追踪管理器」**，**它有四种设置状态**：

```cpp
class TraceManager {
 public:
  static constexpr int32_t MIN_TRACE_COUNT_VALUE{-1};
  // The new field values for a setting, 'clear_xxx_' indicates
  // whether to clear the previously specified filed value.
  // If false, 'xxx_' will be used as the new field value.
  // If 'xxx_' is nullptr, the field value will not be updated.
  struct NewSetting {
    NewSetting()
        : clear_level_(false), level_(nullptr), clear_rate_(false),
          rate_(nullptr), clear_count_(false), count_(nullptr),
          clear_log_frequency_(false), log_frequency_(nullptr), mode_(nullptr),
          config_map_(nullptr)
    {
    }
    bool clear_level_;
    const TRITONSERVER_InferenceTraceLevel* level_;

    bool clear_rate_;
    const uint32_t* rate_;

    bool clear_count_;
    const int32_t* count_;

    bool clear_log_frequency_;
    const uint32_t* log_frequency_;

    const InferenceTraceMode* mode_;

    const TraceConfigMap* config_map_;
  };
```

**注释把语义讲得非常清楚**：

> 'clear_xxx_' indicates whether to clear the previously specified filed value. If false, 'xxx_' will be used as the new field value. **If 'xxx_' is nullptr, the field value will not be updated.**

**这是一套「三态更新」的机制**：

| `clear_xxx_` | `xxx_` | 效果 |
|---|---|---|
| `false` | 非空 | **设为新值** |
| `false` | `nullptr` | **保持原值** |
| `true` | 任意 | **清除（恢复默认）** |

**「三态更新」比「传一个可选值」表达力更强**——**因为它能区分「不改」与「清空」**。**如果只用 `Optional`，「清空」与「不改」就无法区分**。

**这个模式在主核的多模态配置里也会需要**——**「某次调用要临时关掉某个选项，调用完要恢复」**。

**「用指针而不是值」是为了表达「可选」**——**`const TRITONSERVER_InferenceTraceLevel* level_` 是 `const` 指针（指向可改的东西）**。

**`TraceManager::Create` 的参数就是那四个维度**：

```cpp
  static TRITONSERVER_Error* Create(
      TraceManager** manager, const TRITONSERVER_InferenceTraceLevel level,
      const uint32_t rate, const int32_t count, const uint32_t log_frequency,
      const std::string& filepath, const InferenceTraceMode mode,
      const TraceConfigMap& config_map
```

**「`filepath` 与 `mode` 说明「追踪结果可以写到文件」**——**平台级的追踪要有落地能力，不能只在内存里**。

**`MIN_TRACE_COUNT_VALUE{-1}` 是「计数追踪的最小值」**——**`-1` 应该表示「不限」**。**「用特殊值表示『无限制』」是常见的做法**（**PG 的 `max_connections = -1` 也是这个意思**）。

**`TraceSetting` 是「单个模型的追踪设置」**——**因为不同模型的追踪需求可能不同**。

**`TraceFile` 是「追踪文件」**——**负责写与轮转**。

**`TraceStartOptions` 是「启动一次追踪的参数」**——**包括追踪的名字、要追踪的模型、要追踪的活动集合**。

**`TraceConfigMap` 是「配置映射」**——**从模型配置文件里读出的追踪相关配置**。

## 关键取舍

**源码事实：** `src/tracer.h` 定义 `class TraceManager`（`static constexpr int32_t MIN_TRACE_COUNT_VALUE{-1}`、`struct NewSetting` 含 `clear_level_` / `level_` / `clear_rate_` / `rate_` / `clear_count_` / `count_` / `clear_log_frequency_` / `log_frequency_` / `mode_` / `config_map_`，注释「'clear_xxx_' indicates whether to clear the previously specified filed value. If false, 'xxx_' will be used as the new field value. If 'xxx_' is nullptr, the field value will not be updated.」、`static Create(...)` 接受 level / rate / count / log_frequency / filepath / mode / config_map）、`class TraceSetting`、`struct TraceStartOptions`、`class TraceFile`；`src/tracer.cc` 含 `TraceSetting` 与 `TraceFile`。

**架构推论：** 「三态更新（设置 / 保持 / 清除）」是**「配置热更新必须支持的最小语义集」**。**只有「设置」与「不变」两态时，**「恢复默认」就无法表达**。**主核若做运行时可改的配置，这个三态模式值得照搬**。

**架构推论：** 「追踪是『推理活动』而非『函数调用』」是**「平台级追踪与库级追踪的分工」**。**平台追踪关心「一次请求的端到端耗时与输入输出」，库追踪关心「内部哪一步慢」**。**Triton 只做前者，**把后者交给推理后端自己**。

**架构推论：** 「采样率 + 计数上限」是**「追踪不能无限开」**的必然约束。**全量追踪在生产环境是不可行的**——**磁盘会被写满、延迟会增加**。**「采样 + 限额」是所有生产追踪系统的标准配置**。

**架构推论：** 「每个模型可以有独立追踪设置」是**「不同模型的调试需求不同」**。**一个大模型要采样追踪，一个小模型可能每次都追**。

**架构推论：** 「`MIN_TRACE_COUNT_VALUE{-1}` 表示不限」是**「用特殊值表达『无限制』」**。**这与 PG 的 `max_connections = -1`（不限）、`shared_buffers = 0`（禁用）是同一族约定**。

**而有一处主核明显更强：「追踪要能回答『当时发生了什么』而不只是『耗时多久』」。** **PG 的 `auto_explain` 能记录执行计划，`log_statement` 能记录 SQL**——**「把当时的现场记录下来」**。**Triton 的追踪记录输入输出，**已经比纯耗时强，**但主核的 `pg_stat_statements` 那种「归一化后的 SQL 指纹 + 统计」是另一个维度**——**「高频查询的统计画像」比「单次追踪」更能发现问题**。

对 agent 工程最直接的价值有五条。其一，**「配置热更新要支持三态（设置 / 保持 / 清除）」**：agent 的运行时配置更新要有这个语义。其二，**「追踪要有采样率与计数上限」**：agent 的追踪在生产环境不能全开。其三，**「追踪的单位是『一次活动』而非『函数调用』」**：agent 的追踪粒度要对齐业务语义。其四，**「不同对象可以有独立设置」**：agent 的不同模型 / 不同工具可以分别配追踪。其五，**「高频对象的统计画像比单次追踪更能发现问题」**：agent 要有类似 pg_stat_statements 的聚合视图。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `src/tracer.h` | `TraceManager` | 追踪管理器 |
| `src/tracer.h` | `TraceManager::NewSetting` | 三态更新结构（设置 / 保持 / 清除） |
| `src/tracer.h` | `TraceManager::Create` | 按 level / rate / count / log_frequency / filepath 建管理器 |
| `src/tracer.h` | `TraceManager::MIN_TRACE_COUNT_VALUE` | 计数下限（-1 表示不限） |
| `src/tracer.h` | `TraceSetting` | 单模型的追踪设置 |
| `src/tracer.h` | `TraceStartOptions` | 启动一次追踪的参数 |
| `src/tracer.h` | `TraceFile` | 追踪文件（写与轮转） |
| `src/tracer.cc` | `TraceSetting` / `TraceFile` | 实现 |

## 参考

- [Triton Inference Server 源码仓库](https://github.com/triton-inference-server/server)
- [Triton 源码：src/tracer.h](https://github.com/triton-inference-server/server/blob/main/src/tracer.h)
- [Triton 文档：请求追踪](https://github.com/triton-inference-server/server/blob/main/docs/user_guide/trace.md)
- [OpenTelemetry 规范](https://opentelemetry.io/docs/specs/otel/)

## 与主核 / AI 的关系

Triton 的链路追踪层与主核（多模态数据库内核）的**可观测性体系**在「**怎么记录一次操作的全过程」**这个问题上同构——**而主核在这个领域（PostgreSQL）积累了近三十年，提供了更完整的答案**。

**「追踪的单位是『推理活动』」在主核里有精确对应：PostgreSQL 的 `pg_stat_activity` 的一行。** **PG 的 `pg_stat_activity` 记录「一个后端当前在做什么」**——**`state`（active / idle / idle in transaction）、`query`（当前查询）、`wait_event_type`（等什么）、`xact_start`（事务开始时间）**。**这就是「一次活动的完整画像」**。

**「采样率 + 计数上限」在主核里有精确对应：PostgreSQL 的 `log_min_duration_statement`。** **PG 默认只记录「超过 N 毫秒的语句」**——**这本质上是「按耗时筛选值得记录的活动」**。**Triton 的 `rate` 与 `count` 是同一思想的不同参数化**。

**「`MIN_TRACE_COUNT_VALUE{-1}` 表示不限」在主核里有精确对应：`max_connections = -1`。** **PG 用 `-1` 表示「不限连接数」**——**「用特殊值表达『无限制』」是数据库与推理框架共有的约定**。

**「每个模型可以有独立追踪设置」在主核里有精确对应：PostgreSQL 的 per-role / per-database 的设置。** **PG 的 `log_statement` 可以全局设、也可以 per-role 设、也可以 per-database 设**——**「不同对象有不同的观测粒度」**。

**「三态更新」在主核里有一个非常值得学习的对照：PostgreSQL 的 `ALTER DATABASE ... RESET`。** **PG 的 `SET` 与 `RESET` 是两个不同的命令**——**`RESET` 恢复的是「会话开始时的值」**，**而 `SET` 设的是「当前会话的值」**。**这本质上就是三态**（**设置新值 / 保持不变 / 恢复默认**）。

**「追踪是『一次活动』而非『函数调用』」在主核里有精确对应：PostgreSQL 的 `log_statement` vs `log_min_messages` 的分工。** **PG 的 `log_statement` 记录 SQL（业务语义层），`log_min_messages` 记录服务器事件（系统语义层）**——**两个粒度并存**。

**而有一处主核明显更强：「统计画像比单次追踪更能发现问题」。** **PG 的 `pg_stat_statements` 按「归一化后的查询指纹」聚合**，**给出每类查询的调用次数、总耗时、平均耗时、缓存命中率**。

**这个能力比单次追踪强大得多**——**它能回答「哪类查询最慢」「哪个索引没被用上」「哪个表的扫描次数最多」**。**Triton 的追踪是逐次的，**没有这样的聚合视图**。

**这对 agent 系统的启示非常直接**：**agent 的工具调用也需要类似的聚合视图**——**「哪个工具最慢」「哪个工具有效率最低」「哪类请求被拒绝最多」**。**只记单次轨迹的观测系统，在长期运行中会被淹没在日志里**。

**「追踪结果要能落地」在主核里有精确对应：PG 的 `log_destination` 支持多种目标**（**`stderr` / `syslog` / `csvlog` / `jsonlog`**）。**「追踪的输出格式要有机器可读形态」**——**`jsonlog` 是 PG 12 加的**，**专门给日志采集器用**。

**而主核在这一点上直接可用「JSON 日志」这个已有能力**——**agent 的追踪日志直接用 JSON 行格式，采集器零成本接入**。

对 agent 工程最直接的价值有五条。其一，**「配置热更新要支持三态」**：agent 的运行时配置更新要有「设置 / 保持 / 恢复默认」。其二，**「追踪要有采样率与计数上限」**：agent 的追踪在生产环境不能全开。其三，**「统计画像比单次追踪更能发现问题」**：agent 要有类似 pg_stat_statements 的聚合视图。其四，**「输出格式要有机器可读形态」**：agent 的追踪日志用 JSON 行。其五，**「追踪的单位是业务语义的活动」**：agent 的追踪粒度要对齐工具调用与推理。

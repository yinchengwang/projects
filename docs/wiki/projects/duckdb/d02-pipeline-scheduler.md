---
project: duckdb
feature: pipeline-scheduler
title: 管线依赖与线程任务调度
page_type: feature
schema_version: 1
refs:
  - path: src/include/duckdb/parallel/pipeline.hpp
    symbols: [Pipeline, PipelineBuildState, AddPipelineOperator, Schedule, GetMaxThreads]
  - path: src/parallel/pipeline.cpp
    symbols: [Pipeline, TryGetMaxThreads, Schedule, ScheduleSequentialTask]
  - path: src/include/duckdb/parallel/pipeline_executor.hpp
    symbols: [PipelineExecutor, Execute]
  - path: src/include/duckdb/parallel/task_scheduler.hpp
    symbols: [TaskScheduler, ScheduleTask, NumberOfThreads]
---
## 一句话职责

`Pipeline` 把物理算子链切成「源—中间算子—汇」的执行单元，`MetaPipeline` 管理依赖，`TaskScheduler` 把可并行管线派发到线程池。

## 机制是什么

向量化只解决「一次处理多少行」，管线并行解决「谁来处理」。DuckDB 把物理计划转为一组 `Pipeline`：每条管线有 `source`（通常是扫描算子）、若干 `operators`、`sink`（通常是 hash table 构建或结果写出）。`PipelineBuildState` 提供 `SetPipelineSource`、`SetPipelineSink`、`SetPipelineOperators`、`AddPipelineOperator`、`CreateChildPipeline`，因此切分是构建期的显式动作，而不是运行期猜测。

`sink` 字段的注释很说明问题：「this is e.g. a hash table to-be-built」。把 hash join 的 build 侧作为 sink，就自然形成「build 管线完成后，probe 管线才能开始」的依赖。`Pipeline` 用 `parents`、`dependencies`、`intra_dependencies`、`dataflow_dependencies` 四类边表达这些关系；`MetaPipeline` 在更高层管理一组相关管线。

`TaskScheduler` 提供 `CreateProducer()`、`ScheduleTask(producer, task, pool_type)`、`NumberOfThreads()`、`ExecuteForever(...)`；任务携带 `ProducerToken`，使调度器能按生产者统计和回收任务。`PipelineTask::ExecuteTask` 是管线在线程池里的执行体。

## 怎么实现的

`Pipeline::Schedule`（`parallel/pipeline.cpp`）先断言 `ready` 与 `sink`，若 `IsExternalInput()` 就走 `ScheduleExternalInputEvent`；否则 `Reset()`，然后 `if (!ScheduleParallel(event)) ScheduleSequentialTask(event)`。**并行是尝试，串行是保底**。

`TryGetMaxThreads`（`:162`）逐项检查：`sink->ParallelSink()`、`source->ParallelSource()`、`GetSourceState()` 是否存在，然后 `max_threads = source_state->MaxThreads()`；每个中间算子还要 `ParallelOperator()`，并在算子锁内取 `MaxThreads()` 取最小值。任一环节不支持并行就返回 false，`Schedule` 退回 `ScheduleSequentialTask`，只推一个 `PipelineTask`。

`ScheduleParallel`（`:203`）在拿到 `max_threads` 后检查 sink 的 `RequiredPartitionInfo()`：若 `partition_info.batch_index` 为真而 `!source->SupportsPartitioning(partition_info)`，直接抛 `InternalException`——并行分区要求是硬契约。之后 `LaunchScanTasks(event, max_threads)` 真正把扫描任务分散到线程。

`Pipeline` 还维护 `base_batch_index`、`RegisterNewBatchIndex()`、`UpdateBatchIndex(old, new)`，用于并行扫描时给批次编号；`GetProgress`/`GetDetailedProgress` 把源和管线分别的进度暴露出来。`Pipeline::InitializeOperatorState` 的注释强调它在算子锁下创建缺失的全局状态，允许并发调度时「第一个调用者初始化，后续调用者观察同一状态」。

## 关键取舍

**源码事实：** `src/parallel/pipeline.cpp` 的 `Pipeline::Schedule` 先 `if (IsExternalInput()) ...`，再 `Reset()`，然后 `if (!ScheduleParallel(event)) ScheduleSequentialTask(event)`；`:162` 的 `TryGetMaxThreads` 检查 `sink->ParallelSink()`、`source->ParallelSource()`、`source_state->MaxThreads()` 与各算子 `ParallelOperator()`；`:213` 对 sink 要求 batch index 而 source 不支持的情况抛 `InternalException`。`pipeline.hpp` 注释 sink 是「e.g. a hash table to-be-built」。

**架构推论：** 「能力检查 + 串行回退」让新算子即使没实现并行也能正确执行，这是可扩展调度器的关键纪律。**把 hash join build 当作 sink** 让依赖关系自然落在数据流的汇点上，比单独维护阶段表更贴近物理计划。

**架构推论：** 分区要求是硬错误而非静默降级，说明 DuckDB 宁可让用户看到不支持的并行组合，也不接受错误结果。

**而有一处主核明显更强：并发状态可追踪。** 主核有 `latch_lock`/`latch_unlock` 成对约定、`pg_locks` 风格的心智模型，WAL 组提交也有 `WAL_GROUP_COMMIT_MAX 128` 常量；DuckDB 的 `Pipeline` 虽有 `GetProgress`/`GetDetailedProgress`，但没有把「哪个任务在哪个 worker 上等什么」暴露成可查询视图。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `src/include/duckdb/parallel/pipeline.hpp` | `Pipeline` | 源—算子—汇执行单元 |
| `src/parallel/pipeline.cpp` | `Schedule` | 并行/串行调度决策 |
| `src/include/duckdb/parallel/pipeline_executor.hpp` | `PipelineExecutor` | 管线任务执行体 |
| `src/include/duckdb/parallel/task_scheduler.hpp` | `TaskScheduler` | 线程池与生产者令牌 |

## 参考

- [DuckDB 源码：pipeline.cpp](https://github.com/duckdb/duckdb/blob/main/src/parallel/pipeline.cpp)
- [DuckDB 源码：pipeline.hpp](https://github.com/duckdb/duckdb/blob/main/src/include/duckdb/parallel/pipeline.hpp)
- [DuckDB 源码：task_scheduler.hpp](https://github.com/duckdb/duckdb/blob/main/src/include/duckdb/parallel/task_scheduler.hpp)
- [DuckDB 文档： parallelism](https://duckdb.org/docs/internals/overview)

## 与主核 / AI 的关系

主核 `engine/db/` 的执行器是单线程模型：`src/query/exec.c` 逐语句执行，`exec_batch.c` 只是把同一线程内的取数改成批式，`BatchCtx` 里没有跨线程队列；并发控制主要落在 `latch_lock`/`latch_unlock` 与 WAL 组提交上。DuckDB 的 `MetaPipeline`/`Pipeline`/`PipelineTask`/`TaskScheduler` 构成完整的并行运行时：依赖在构建期登记（source→operators→sink），`TryGetMaxThreads` 逐算子探测并行能力，`Schedule` 失败就回退单任务。

PG 风格的可观测面在这里差距最大：`pg_stat_activity.wait_event_type` 能查每个后端在等什么，主核用 `latch_lock` 约定与 WAL 组提交实现了并发纪律但没有等待事件视图；DuckDB 虽有 `Pipeline::GetProgress`/`GetDetailedProgress`，也只是源与管线两级进度，没有「哪个 worker 在哪个任务上等待什么」的细粒度状态。主核的 `latch_lock()`/`latch_unlock()` 成对纪律（CLAUDE.md 强制）反而是更扎实的工程约束。

对 agent 工程最直接的价值有五条。其一，**依赖要在构建期显式登记**：agent 的多步 plan 应声明 dataflow 依赖而非运行时猜测。其二，**并行前探测能力**：不是所有工具/节点都并发安全，`ParallelOperator()` 式检查是范例。其三，**失败回退串行**：`ScheduleSequentialTask` 保证正确性优先。其四，**分区不兼容要报错**：sink 要求 batch index 而 source 不支持时抛异常，不静默降级。其五，**进度要分级暴露**：源/管线两级 `GetProgress` 让长任务可观测，agent 编排同样需要「整体进度 + 单步进度」两层。

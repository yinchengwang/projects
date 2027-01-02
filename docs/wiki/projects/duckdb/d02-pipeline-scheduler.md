---
project: duckdb
feature: pipeline-scheduler
title: 管线依赖与线程任务调度
page_type: feature
schema_version: 2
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
<figure class="wiki-viz" data-viz="duckdb-d02-pipeline-scheduler" data-kind="flow-chart" data-title="管线依赖与线程任务调度：Pipeline 的 source/operators/sink 与四类依赖边"></figure>

## 一句话职责


`Pipeline` 把物理算子链切成「源—中间算子—汇」的执行单元，`MetaPipeline` 管理依赖，`TaskScheduler` 把可并行管线派发到线程池。

DuckDB 把物理计划切成以 source 开始、经一串 operators、以 sink 结束的 Pipeline，用四类依赖边与事件表达管线之间的先后关系；Pipeline::Schedule 先经 TryGetMaxThreads 检查源、汇与全部中间算子的并行能力，能并行就按线程数 LaunchScanTasks 把扫描任务铺到 TaskScheduler 线程池，否则退回 ScheduleSequentialTask。

## 先讲个场景

一条查询在 DuckDB 里跑起来时，会用到八个线程：其中有线程在扫描表，有线程在给哈希连接建哈希表，还有线程在读哈希表做探测。这些工作怎么分工？DuckDB 的「向量化执行」讲的是每批处理多少行，而「管线并行」讲的是谁来处理。

它把物理执行计划（一串算子组成的树或图）切成若干条**管线**：每条管线从某个数据源开始（通常是表扫描），穿过一串中间算子，到一个汇结束——汇最常见的例子就是哈希连接要构建的哈希表。管线之间存在数据依赖：建哈希表的那条管线完成之前，探测这条管线不能开始；一个聚合的结果被另一条管线消费之前，那条生产者管线必须先把结果产出。DuckDB 把这些依赖显式表示为管线之间的边（父、依赖、组内依赖、数据流依赖），用事件来触发就绪的管线。

每条管线调度时先尝试并行：检查源、汇与所有中间算子是否都支持并行、能并成多少个线程；能就按这个数启动多个扫描任务铺到线程池上；只要有任何一个环节不支持并行，就退回串行只跑一个任务。这套「并行是尝试，串行是保底」的调度策略就是这一页的主题。

## 数据结构长什么样


### `Pipeline` 的成员（`pipeline.hpp`）

| 成员 | 含义 |
|---|---|
| `optional_ptr<PhysicalOperator> source` | 数据源算子（通常是扫描） |
| `vector<reference<PhysicalOperator>> operators` | 中间算子链 |
| `optional_ptr<PhysicalOperator> sink` | 汇；注释原文「this is e.g. a hash table to-be-built」 |
| `shared_ptr<GlobalSourceState> source_state` | 全局扫描状态（受 `source_state_lock` 保护） |
| `bool ready`、`atomic<bool> initialized` | 就绪/已初始化标志 |
| `vector<weak_ptr<Pipeline>> parents` | 依赖本管线完成的父管线 |
| `vector<weak_ptr<Pipeline>> dependencies` | 跨 MetaPipeline 的依赖 |
| `vector<PipelineDependency> intra_dependencies` | 同一 MetaPipeline 内的依赖（`type` 为 `REQUIRED` 或 `OPTIONAL_DEPENDENCY`） |
| `vector<weak_ptr<Pipeline>> dataflow_dependencies` | 数据流上必须先初始化/产出的前驱 |
| `vector<weak_ptr<Pipeline>> external_input_producers` | 向本管线推送输入的生产者 |
| `PipelineInputMode input_mode` | `SCHEDULED_SOURCE` 或 `EXTERNAL_INPUT` |
| `idx_t base_batch_index` | 批索引基数（多管线共享 source 时递增 `BATCH_INCREMENT`） |

### `PipelineBuildState`

构建期的切分工具，成员包括 `delim_join_dependencies`、`cte_dependencies` 两个映射，以及 `SetPipelineSource`、`SetPipelineSink`、`SetPipelineOperators`、`AddPipelineOperator`、`CreateChildPipeline`、`AddExternalInputCandidate`、`AddBufferedConsumer`、`ResolveExternalInputs` 等方法。`PipelineTask` 的 `PARTIAL_CHUNK_COUNT = 50`、`reserved_batch_index` 字段也在头文件里。

### `PipelineExecutor` 与任务

`PipelineExecutor`（`pipeline_executor.hpp`）是单线程上一轮管线的驱动：`Execute()` 反复从 source 取一个 `DataChunk`，依次交给中间算子，最后进 `sink->Sink(chunk, ...)`（若有 sink）。`PipelineTask` 继承 `ExecutorTask`，持有一个 `PipelineExecutor`，`ExecuteTask` 就是让它跑一轮（最多 `PARTIAL_CHUNK_COUNT` 个 chunk）。`TaskScheduler` 持有线程池，`ScheduleTask(ProducerToken, ...)` 把任务交给某个线程。

### 一条管线的角色与实例的区别

流水线对象描述的是一段执行结构：从哪个源扫描、经过哪些中间算子、最终汇到哪里。它不是一次执行；同一段结构可以在查询过程中被初始化、执行、完成多次（比如当一个汇在收集到一定量后需要重新调度下一轮时）。真正承载「此刻这一轮」状态的是全局扫描状态与执行器：扫描状态里有每个分区或块是否已被领走的原子计数，执行器里有当前算子链的每步中间数据块。把结构对象与执行状态分开的好处是，多个任务线程可以同时挂到同一条管线上，每个任务有自己的一份执行器，却共享同一份全局扫描状态去领活：一个执行器领取一个块，处理完再领下一个，直到全部领完。

### 中间算子链上的约束信息

每个中间算子都会回答几个关于并行的问题：它本身是否支持并行执行，若支持它能容纳多少个并行实例，它是否要求输入按某个分区键或批次号分配，以及它是否需要保持输入顺序。管线在调度前把这些回答汇总起来：有一个不支持，整条线退为串行；需要分区而源不能按该分区提供，就抛出内部错误；需要保序的管线在调度上被特殊对待。这些回答并不是调度时临时询问的，而是物理算子自身的属性；因此管线的并行能力可以在构建完物理计划时就看出来，调度只是照单执行。

## 机制是什么


向量化只解决「一次处理多少行」，管线并行解决「谁来处理」。DuckDB 把物理计划转为一组 `Pipeline`：每条管线有 `source`（通常是扫描算子）、若干 `operators`、`sink`（通常是 hash table 构建或结果写出）。`PipelineBuildState` 提供 `SetPipelineSource`、`SetPipelineSink`、`SetPipelineOperators`、`AddPipelineOperator`、`CreateChildPipeline`，因此切分是构建期的显式动作，而不是运行期猜测。

`sink` 字段的注释很说明问题：「this is e.g. a hash table to-be-built」。把 hash join 的 build 侧作为 sink，就自然形成「build 管线完成后，probe 管线才能开始」的依赖。`Pipeline` 用 `parents`、`dependencies`、`intra_dependencies`、`dataflow_dependencies` 四类边表达这些关系；`MetaPipeline` 在更高层管理一组相关管线。

`TaskScheduler` 提供 `CreateProducer()`、`ScheduleTask(producer, task, pool_type)`、`NumberOfThreads()`、`ExecuteForever(...)`；任务携带 `ProducerToken`，使调度器能按生产者统计和回收任务。`PipelineTask::ExecuteTask` 是管线在线程池里的执行体。

### 为什么把物理计划切成管线，而不是按算子并行

按算子并行（每个算子一个线程、中间用队列相连）看起来更直观，但要求每个算子都有独立的线程与缓冲区，且中间队列的阻塞/背压很难处理；特别是哈希连接，它的 build 与 probe 必须严格分先后，build 侧还要聚合成一个共享哈希表，不是简单的流式管道。DuckDB 把物理计划切成管线：一条管线内部的所有算子在同一批数据上以向量化方式串联执行（同一线程），管线之间才是先后依赖。这样同一条管线的中间结果只存在于寄存器/缓存里，不需要在线程间传；级间只通过 sink（哈希表、聚合结果、物化结果）交换，天然是批处理的。

## 怎么实现的



`Pipeline::Schedule`（`parallel/pipeline.cpp`）先断言 `ready` 与 `sink`，若 `IsExternalInput()` 就走 `ScheduleExternalInputEvent`；否则 `Reset()`，然后 `if (!ScheduleParallel(event)) ScheduleSequentialTask(event)`。**并行是尝试，串行是保底**。

`TryGetMaxThreads`（`:162`）逐项检查：`sink->ParallelSink()`、`source->ParallelSource()`、`GetSourceState()` 是否存在，然后 `max_threads = source_state->MaxThreads()`；每个中间算子还要 `ParallelOperator()`，并在算子锁内取 `MaxThreads()` 取最小值。任一环节不支持并行就返回 false，`Schedule` 退回 `ScheduleSequentialTask`，只推一个 `PipelineTask`。

`ScheduleParallel`（`:203`）在拿到 `max_threads` 后检查 sink 的 `RequiredPartitionInfo()`：若 `partition_info.batch_index` 为真而 `!source->SupportsPartitioning(partition_info)`，直接抛 `InternalException`——并行分区要求是硬契约。之后 `LaunchScanTasks(event, max_threads)` 真正把扫描任务分散到线程。

`Pipeline` 还维护 `base_batch_index`、`RegisterNewBatchIndex()`、`UpdateBatchIndex(old, new)`，用于并行扫描时给批次编号；`GetProgress`/`GetDetailedProgress` 把源和管线分别的进度暴露出来。`Pipeline::InitializeOperatorState` 的注释强调它在算子锁下创建缺失的全局状态，允许并发调度时「第一个调用者初始化，后续调用者观察同一状态」。

### `TryGetMaxThreads` 与 `GetMaxThreads`

`Pipeline::GetMaxThreads()` 返回 1 表示不能并行。私有的 `TryGetMaxThreads`（`pipeline.cpp`）逐项检查：`sink->ParallelSink()` 是否为真、`source->ParallelSource()` 是否为真、`GetSourceState()` 是否非空；取 `max_threads = source_state->MaxThreads()`；然后遍历中间算子，对每个要求 `ParallelOperator()` 为真并把 `MaxThreads()` 的最小值更新到 `max_threads`。任一失败就返回 `false`。调用它的 `ScheduleParallel` 只在取得 `max_threads` 后才检查 sink 的分区要求并 `LaunchScanTasks(event, max_threads)`。

### 事件与就绪：谁来触发下一条管线

每条管线在调度时带一个事件对象。当这条管线的全部扫描任务都完成时，它把自己的事件标记完成；那些把这条管线列为依赖的后续管线收到通知后检查自己的依赖是否全部满足，若满足就进入就绪状态并被调度。测算并行度、分配扫描任务、登记回溯等动作都发生在调度入口里，而数据搬运发生在任务执行体里。这样「调度」是一个短暂、串行的决策过程，「执行」是长时间、并行的搬运过程，二者分离使得依赖图上的事件顺序可以被精确控制。对于由外部推送输入的管线，它不等自己的扫描任务，而是等生产者把输入完成并通知它，这也是同一种事件机制的一种变体。

## 一次操作里数据怎么变



### 一次哈希连接的两个管线怎样先后运行

设执行 `A JOIN B ON A.x = B.y`。执行计划被切成两条管线：build 管线（扫描 `B`，把元组插进哈希表 sink）与 probe 管线（扫描 `A`，把每个元组拿去哈希表 probe）。build 管线的 sink 就是那张哈希表，其 `PipelineSink` 的 `Finalize` 会返回一次「建表完成」的结果；probe 管线的源需要这张表，因此二者之间有一条依赖边。调度开始后只有 build 管线被推上任务队列，它按 `max_threads` 启动多个扫描任务并行扫 `B`，每个任务把一批 B 行插入共享的哈希表（并发安全的 sink）。当最后一个 build 任务完成后，它对应的事件被触发，唤醒 probe 管线：probe 管线再按同样逻辑并行扫 `A`，把每行拿去探测哈希表。probe 不需要等 build 的所有中间状态清掉，只要表已经可读就可以开始。

### 一条管线从就绪到结束的编号变化

多个管线共享同一个源时，每个执行器需要从全局扫描状态里领到一个批次编号，用它去决定领取哪一个数据块或分区。管线开始时先登记一个初始批次编号；执行器每领一块就把这个编号往后推，推进后的最小值要反映回管线，以便进度统计时知道最小的已完成进度。执行器把自己的进度记为「已处理的块数加偏移」，管线把各执行器的最小值当作自己的整体进度。当某个任务因达到切片上限而暂停时，它把自己保留的批次编号归还，另一个被调度的任务接着从这个编号往后处理——于是仅在逻辑上存在「正在由谁处理哪一个编号」，实际上线程与数据块没有绑定，谁拿到谁做。

### 一个任务跑满五十个数据块之后会怎样

一个任务开始执行时，它从全局扫描状态领到一个批次编号并建立自己的执行器；随后反复向源要数据块、穿过中间算子、送到汇，每处理完一个数据块就把计数加一。当计数达到五十，或者源暂时给不出更多数据块时，它把当前持有的批次编号（或分区信息）登记回共享状态，并结束本次任务。调度器线程此时可能立刻把它重新入队，也可能由另一个空闲线程领走同一个编号继续从那一块往下处理；无论哪种情况，它都已经释放了线程一段时间，使其他排队的工作能插进来。若源的数据已经全部领完，所有任务先后结束，最后一个完成的触发的就是该管线的事件：下游依赖这条管线的那些管线此刻才被唤醒，进入可调度状态。整个过程中数据块只是从源流向汇，任务的身份换来换去，管线的结构与依赖关系不变。

## 边界与常见误解


1. **「每条管线都会被并行执行」——不一定。** `TryGetMaxThreads` 只要发现 sink、source 或任一个中间算子不支持并行，就返回失败并退回 `ScheduleSequentialTask`，只推一个任务。
2. **「并行度由命令行设置决定」——设置给的是上限。** 线程数由 `SET threads` 等配置决定，但一条管线实际用多少线程还受 `source_state->MaxThreads()` 与各算子 `MaxThreads()` 的最小值限制。
3. **「管线之间没有顺序」——有依赖图。** 四个依赖向量（parents、dependencies、intra_dependencies、dataflow_dependencies）加 external_input_producers 共同构成事件触发的有向图。
4. **「源不支持分区也能满足 sink 的分区要求」——不能。** `ScheduleParallel` 检查 sink 的 `RequiredPartitionInfo()`，若需要 `batch_index` 而 `source->SupportsPartitioning(...)` 为假，直接抛 `InternalException`，这是构建期就应避免的硬契约。
5. **「外部输入管线就是普通管线」——不是。** `EXTERNAL_INPUT` 模式下管线不扫描自己的源，而由生产者调用 sink 推进 chunk，状态机为 `ExternalInputEventState`。
6. **「一个任务会一直跑完整个管线」——不一定。** `PipelineTask` 一次只处理受 `PARTIAL_CHUNK_COUNT` 限制的若干 chunk，然后可能被重新调度或由别的线程接续，这让线程池调度更公平。

7. **「任务与数据块是静态绑定的」——不是。** 任务从全局扫描状态动态领取下一个块或分区，领完再领；被切片的执行器会把未完成的位置交还，由后续任务接着处理，这正是负载均衡的来源。
8. **「需要保序的源也能照常并行」——会被特殊对待。** 管线会回答自己是否「依赖顺序」；依赖顺序的管线在调度上被单独处理以保证输出顺序，而不是像普通扫描那样任意抢占领块。

## 关键取舍


**源码事实：** `src/parallel/pipeline.cpp` 的 `Pipeline::Schedule` 先 `if (IsExternalInput()) ...`，再 `Reset()`，然后 `if (!ScheduleParallel(event)) ScheduleSequentialTask(event)`；`:162` 的 `TryGetMaxThreads` 检查 `sink->ParallelSink()`、`source->ParallelSource()`、`source_state->MaxThreads()` 与各算子 `ParallelOperator()`；`:213` 对 sink 要求 batch index 而 source 不支持的情况抛 `InternalException`。`pipeline.hpp` 注释 sink 是「e.g. a hash table to-be-built」。

**架构推论：** 「能力检查 + 串行回退」让新算子即使没实现并行也能正确执行，这是可扩展调度器的关键纪律。**把 hash join build 当作 sink** 让依赖关系自然落在数据流的汇点上，比单独维护阶段表更贴近物理计划。

**架构推论：** 分区要求是硬错误而非静默降级，说明 DuckDB 宁可让用户看到不支持的并行组合，也不接受错误结果。

**而有一处主核明显更强：并发状态可追踪。** 主核有 `latch_lock`/`latch_unlock` 成对约定、`pg_locks` 风格的心智模型，WAL 组提交也有 `WAL_GROUP_COMMIT_MAX 128` 常量；DuckDB 的 `Pipeline` 虽有 `GetProgress`/`GetDetailedProgress`，但没有把「哪个任务在哪个 worker 上等什么」暴露成可查询视图。

### 按分区并行与「谁拿哪一块」

扫描源通常能把数据划成若干块（行组、分区、文件段）。多个 `PipelineTask` 共享同一个 `GlobalSourceState`，各自调用 `GetData` 获取下一个块（或按 `batch_index` 取自己的分区）——这是动态的、抢占式的：一个线程处理完一块再来拿，不必预先静态绑定线程与数据。好处是负载均衡（某块处理得慢不影响别的线程继续拿后面的），坏处是输出顺序不确定（所以有 `IsOrderDependent` 与 `GetExecutionOrder` 这类概念来处理需要保序的源）；对于要求分区顺序的 sink，则通过 `RequiredPartitionInfo` 规定每个任务处理哪个 batch index。

## 源码落点


| 路径 | 符号 | 作用 |
|---|---|---|
| `src/include/duckdb/parallel/pipeline.hpp` | `Pipeline` | 源—算子—汇执行单元 |
| `src/parallel/pipeline.cpp` | `Schedule` | 并行/串行调度决策 |
| `src/include/duckdb/parallel/pipeline_executor.hpp` | `PipelineExecutor` | 管线任务执行体 |
| `src/include/duckdb/parallel/task_scheduler.hpp` | `TaskScheduler` | 线程池与生产者令牌 |

### 符号与文件对应

- `src/include/duckdb/parallel/pipeline.hpp`：`Pipeline`、`PipelineBuildState`、`PipelineTask`、`PipelineDependency`、`PipelineInputMode`、`ExternalInputEventState`、各依赖向量。
- `src/parallel/pipeline.cpp`：`Pipeline::Schedule`、`TryGetMaxThreads`、`ScheduleParallel`、`ScheduleSequentialTask`、`GetMaxThreads`、`LaunchScanTasks`。
- `src/include/duckdb/parallel/pipeline_executor.hpp`：`PipelineExecutor::Execute`。
- `src/include/duckdb/parallel/task_scheduler.hpp` / `src/parallel/task_scheduler.cpp`：`TaskScheduler`、`ScheduleTask`、`CreateProducer`、`NumberOfThreads`、`ExecuteForever`。

## 参考



- [DuckDB 源码：pipeline.cpp](https://github.com/duckdb/duckdb/blob/main/src/parallel/pipeline.cpp)
- [DuckDB 源码：pipeline.hpp](https://github.com/duckdb/duckdb/blob/main/src/include/duckdb/parallel/pipeline.hpp)
- [DuckDB 源码：task_scheduler.hpp](https://github.com/duckdb/duckdb/blob/main/src/include/duckdb/parallel/task_scheduler.hpp)
- [DuckDB 文档： parallelism](https://duckdb.org/docs/internals/overview)

- [DuckDB 博客：查询执行与并行管线](https://duckdb.org/2021/06/25/query-execution.html)
- [DuckDB 源码：pipeline.cpp](https://github.com/duckdb/duckdb/blob/main/src/parallel/pipeline.cpp)
- [DuckDB 源码：pipeline.hpp](https://github.com/duckdb/duckdb/blob/main/src/include/duckdb/parallel/pipeline.hpp)

- [DuckDB 博客：查询执行与并行管线调度](https://duckdb.org/2021/06/25/query-execution.html)
- [DuckDB 源码：pipeline.cpp](https://github.com/duckdb/duckdb/blob/main/src/parallel/pipeline.cpp)
- [DuckDB 源码：task_scheduler.hpp](https://github.com/duckdb/duckdb/blob/main/src/include/duckdb/parallel/task_scheduler.hpp)

## 与主核 / AI 的关系

主核 `engine/db/` 的执行器是单线程模型：`src/query/exec.c` 逐语句执行，`exec_batch.c` 只是把同一线程内的取数改成批式，`BatchCtx` 里没有跨线程队列；并发控制主要落在 `latch_lock`/`latch_unlock` 与 WAL 组提交上。DuckDB 的 `MetaPipeline`/`Pipeline`/`PipelineTask`/`TaskScheduler` 构成完整的并行运行时：依赖在构建期登记（source→operators→sink），`TryGetMaxThreads` 逐算子探测并行能力，`Schedule` 失败就回退单任务。

PG 风格的可观测面在这里差距最大：`pg_stat_activity.wait_event_type` 能查每个后端在等什么，主核用 `latch_lock` 约定与 WAL 组提交实现了并发纪律但没有等待事件视图；DuckDB 虽有 `Pipeline::GetProgress`/`GetDetailedProgress`，也只是源与管线两级进度，没有「哪个 worker 在哪个任务上等待什么」的细粒度状态。主核的 `latch_lock()`/`latch_unlock()` 成对纪律（CLAUDE.md 强制）反而是更扎实的工程约束。

对 agent 工程最直接的价值有五条。其一，**依赖要在构建期显式登记**：agent 的多步 plan 应声明 dataflow 依赖而非运行时猜测。其二，**并行前探测能力**：不是所有工具/节点都并发安全，`ParallelOperator()` 式检查是范例。其三，**失败回退串行**：`ScheduleSequentialTask` 保证正确性优先。其四，**分区不兼容要报错**：sink 要求 batch index 而 source 不支持时抛异常，不静默降级。其五，**进度要分级暴露**：源/管线两级 `GetProgress` 让长任务可观测，agent 编排同样需要「整体进度 + 单步进度」两层。

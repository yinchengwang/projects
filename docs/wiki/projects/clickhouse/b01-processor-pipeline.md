---
project: clickhouse
feature: processor-pipeline
title: processor 图与流水线执行器
page_type: feature
schema_version: 2
refs:
  - path: src/Processors/IProcessor.h
    symbols: [IProcessor, Status, prepare, work, UpdatePipeline, CancelReason]
  - path: src/Processors/Executors/Runtime/V1/ExecutingGraph.h
    symbols: [ExecutingGraph, ExecStatus, direct_edges, back_edges]
  - path: src/QueryPipeline/QueryPipeline.h
    symbols: [QueryPipeline, complete, pulling, pushing, setStepProfiler]
---

<figure class="wiki-viz" data-viz="clickhouse-b01-processor-pipeline" data-kind="flow-chart" data-title="ClickHouse processor 图与流水线执行器：六态机、Owning 与三种拓扑形态"></figure>

## 先讲个场景

### 场景一：端口比 processor 更基本

数据从 OutputPort 推到 InputPort —— 一单位。

### 场景二：三种形态

pulling / pushing / completed —— 一拓扑。

### 场景三：同步与异步分开

prepare / work / schedule —— 三段。

### 场景四：运行中可以改图

UpdatePipeline 状态 —— 一状态。

### 场景五：多进多出是一等形态

Resize / Union / Split —— 一形态。

### 场景六：端口带类型信息

列名与类型 —— 构图期可校验。

### 场景七：prepare 串行 work 并行

一条公理 —— 一并发模型。

### 场景八：取消带原因

PartialResult 是成功 —— 一语义。

### 场景九：三种拓扑形态

pulling 拉、pushing 推、completed 跑一次 —— 三形。

### 场景十：端口结构静态可校验

列名与类型 —— 构图期拒绝。

### 场景十一：执行图是一台状态机

按块流动 —— 一模型。

### 场景十二：端口兼容性构图期检查

而不是运行时 —— 一好处。

### 场景十三：Await 线程池

一个池推几百个查询 —— 一规模。

### 场景十四：dump 图进异常

诊断 —— 一做法。


### 场景十五：同步只用 CPU

不许 sleep —— 一条约束。


### 场景十六：processor 图上跑状态机

按块流动 —— 一条模型。

## 一句话职责

把一个查询的执行表示成「一台台带端口的 processor 用端口连成的图」，并在多个线程上按状态机推进这张图，直到数据流完。

## 机制是什么

传统数据库（PostgreSQL 这类）的执行是**火山模型**：`ExecProcNode` 从下层取一条元组、算一条、往上抛一条。运算符是递归调用的函数，调用栈就是数据流方向。ClickHouse 不这么做，它做的是**图上跑的状态机 + 按块（Block）流动**。

**第一层抽象是 processor。** 源码注释把它的定义写得很清楚：

> Processor is an element (low level building block) of a query execution pipeline.
> It has zero or more input ports and zero or more output ports.
> Blocks of data are transferred over ports.
> Each port has fixed structure: names and types of columns and values of constants.

关键在于**端口比 processor 更基本**：数据不是从「一个算子」流向「另一个算子」，而是从一个 `OutputPort` 推到一个 `InputPort`。端口自带固定结构（列名、类型、常量值），所以「两个连在一起的端口结构必须兼容」这件事是可以在图构建期检查的——而火山模型的接口只保证「返回一个元组槽」。

**第二层是三种形态的 processor 覆盖几乎所有算子**，注释列了一整张清单：Source（无输入单输出）、Sink（单输入无输出）、Empty source（立刻结束）、Null sink、Simple transformation（单进单出，如表达式计算）、Squashing/filtering（`DISTINCT`、`WHERE`）、Accumulating（`ORDER BY`、`GROUP BY`）、Limiting、Resize（多进多出，`Union` / `Split`）、Concat、Ordered merge、Fork、Select（多进一出，把几列拼成一块）。**「多进多出」被当成一等形态**，这是火山模型里没有的——MPP 执行必须有分流与归并。

**第三层是「processor 可以在运行中改图」。** 这是最不寻常的一条：

> Processor may modify its ports (create another processors and connect to them) on the fly.
> Example: first execute the subquery; on basis of subquery result determine how to execute the rest of query and build the corresponding pipeline.

也就是说**执行期可以长出新的子图**。为此状态机多了一个状态：`UpdatePipeline` ——「Processor wants to add new processors and/or remove finished neighbours.」

**第四层是「同步/异步分开」。** 注释里有硬约束：

> Synchronous work must only use CPU - don't do any sleep, IO wait, network wait.
> Processor may want to do work asynchronously (example: fetch data from remote server) - in this case it will initiate background job and allow to subscribe to it.

这就是为什么 `IProcessor` 有三个动作而不是一个：`prepare()`（廉价的、O(1) 的、瞬时的检查）、`work()`（真正的 CPU 计算）、`schedule()`（异步等待的 epoll 化）。**把「等」从「算」里剥出来**，才能用一个线程池同时推进几百个查询。

## 怎么实现的

**`prepare` / `work` / `schedule` 三段式，且线程规则显式写出。**

```cpp
enum class Status : uint8_t
{
    NeedData,   /// Processor needs some data at its inputs to proceed.
    PortFull,   /// Processor cannot proceed because output port is full or not isNeeded().
    Finished,   /// All work is done ...
    Ready,      /// You may call 'work' method ...
    Async,      /// You may call 'schedule' method ...
    UpdatePipeline, /// Processor wants to add new processors and/or remove finished neighbours.
};
```

`prepare()` 的注释说「is responsible for all cheap ("instantaneous": O(1) of data volume, no wait) calculations」——它只允许做「不随数据量增长、不等待」的事，可以拉数据、推数据、报告需要什么。`work()` 则「cannot access any ports. It should use only data that was prepared by 'prepare' method」——**访问端口被禁止**，因为端口是共享的、会被别的线程改。

线程规则原文（`IProcessor.h` 第 186 行起）：

> - no methods (prepare, work, schedule) of single object can be executed in parallel;
> - method 'work' can be executed in parallel for different objects, even for connected processors;
> - method 'prepare' cannot be executed in parallel even for different objects, if they are connected (including indirectly) to each other by their ports;

**这条「prepare 在连通分量上必须串行、work 可以并行」是整套并发模型的公理。** 它等价于说：图是唯一的共享状态，改图（prepare）要独占，算数（work）不用。

**调度状态由 `ExecStatus` 表达，且是「拥有/非拥有」语义。**

```cpp
enum class ExecStatus : uint8_t
{
    Idle,        /// prepare returned NeedData or PortFull. Non-owning.
    Preparing,   /// some executor is preparing processor, or processor is in task_queue. Owning.
    Executing,   /// prepare returned Ready or Async and task is executing. Owning.
    Finished,    /// prepare returned Finished. Non-owning.
};
```

`Owning` 的含义是「只有设置它的那个执行器能改这个节点的数据」——这是把「哪个线程此刻拥有这个节点」编码进枚举，比用一把锁更轻。每个 `Node` 有自己的 `std::mutex status_mutex`（`ExecutingGraph.h` 第 94 行）。

**边分两个方向。** `Edges direct_edges;` 与 `Edges back_edges;`——直边连输出端口，反边连输入端口。注释说明：

> Direct edges are for output ports, back edges are for input ports.

**边的版本号用于「谁需要重新 prepare」。**

> Edge version is increased when port's state is changed (e.g. when data is pushed). See Port.h for details.
> To compare version with prev_version we can decide if neighbour processor need to be prepared.

于是执行器不是「每次都把所有节点过一遍」，而是**沿着真正变化的端口去唤醒邻居**——增量推进，而不是轮询全图。`prepare` 还有一个重载接受 `UpdatedInputPorts` / `UpdatedOutputPorts`，正是为了吃这份增量信息。

**执行器按线程数铺开。** `PipelineExecutor::execute(size_t num_threads, bool concurrency_control)` 先把 `num_threads = std::max<size_t>(num_threads, 1)`，然后 `executeImpl(num_threads, concurrency_control)`，并在 trace span 上打 `clickhouse.thread_num` 属性。主循环里能看到 `if (pool && tasks.hasThreadsToSpawn())`（按需起线程）与 `graph->scheduleSpills(spill_queue)`（内存超限时把某些 processor 的中间数据落盘）。构造图时若抛 `LOGICAL_ERROR`，代码会把整张图 dump 出来贴进异常——**图本身是诊断信息**。

**`QueryPipeline` 是这张图的外壳，它有三种形态。** 

```cpp
bool pulling() const { return output != nullptr; }
bool pushing() const { return input != nullptr; }
```

- **pulling**：有一个自由 output 端口，用 `PullingPipelineExecutor` 一条条拉；
- **pushing**：有一个自由 input 端口，用 `PushingPipelineExecutor` 往里推（`INSERT` 就是推）；
- **completed**：既无游离输入也无游离输出，用 `CompletedPipelineExecutor` 跑完即可。

`complete(...)` 有一族重载（`complete(Pipe pipe)` / `complete(Chain chain)` / `complete(std::shared_ptr<SinkToStorage> sink)` / `complete(std::shared_ptr<IOutputFormat> format)`），**每一种都是「把游离端口接到一个新造出的端点」**，接完之后三种形态就都归约成 completed。

**取消是一等状态，且要带原因。** `CancelReason` 枚举了 `CancelledByUser`、`CancelledByTimeout`、`PartialResult`（「Consumer has enough data; stop ingress and drain compute」）、`Exception`。`getCancellationFlag()` 返回 `const std::atomic<bool> &`，注释提醒「一般没必要查这个标志，但对长操作（如 IO）值得查」。

**观测面内建。** `IProcessor` 自己就带 `elapsed_ns`、`num_executed_jobs`、`input_wait_elapsed_ns`、`output_wait_elapsed_ns`，还有 `getProcessorDataStats()` 与 `getProcessorsProfileLogInfo()`；`QueryPipeline` 可以 `setStepProfiler(...)`，注释写明「EXPLAIN ANALYZE: the executor of this pipeline records step timings into it」。`processor` 还持有 `query_plan_step` / `query_plan_step_index` / `getPlanStepName()`，**把「我是从哪个计划步骤生成的」一直带在身上**——这是 `EXPLAIN` 能把执行期耗时对回计划步骤的前提。

## 关键取舍

**源码事实：** `src/Processors/IProcessor.h`（452 行）第 128 行 `class IProcessor`，第 147 行 `enum class Status : uint8_t` 六个状态含 `UpdatePipeline`，第 192 行 `virtual Status prepare();`、第 204 行 `virtual void work();`、第 268 行 `virtual void updatePipeline(PipelineUpdate & update);`、第 271 行 `enum class CancelReason : uint8_t`。第 186 行起写着「Thread safety and parallel execution:」后接三条规则，其中「method 'prepare' cannot be executed in parallel even for different objects, if they are connected (including indirectly)」。`src/Processors/Executors/Runtime/V1/ExecutingGraph.h`（263 行）第 63 行 `enum class ExecStatus : uint8_t`（`Idle`/`Preparing`/`Executing`/`Finished`，注释标出 `Owning` 与非 `Owning`），第 89–90 行 `Edges direct_edges;` / `Edges back_edges;`，第 94 行 `std::mutex status_mutex;`，第 125 行 `using Queue = DevectorQueueWithMemoryTracking<IProcessor *>;`。`src/QueryPipeline/QueryPipeline.h`（206 行）第 93 行 `bool pulling() const { return output != nullptr; }`、第 95 行 `bool pushing()`、第 100 行 `void complete(Pipe pipe);`、第 150–151 行 `EXPLAIN ANALYZE` 与 `setStepProfiler`。

**架构推论：** **「端口」比「算子」更适合做执行模型的原子单位。** 因为端口的类型（列名 + 类型 + 常量）是静态可校验的，而「算子返回一个元组槽」是动态的。把类型信息绑在边上，可以在构图期拒绝不兼容的连接——火山模型要到运行时才炸。

**架构推论：** **`prepare`/`work` 分离是把「图的状态」与「数据的状态」解耦。** 图只在单线程上改（prepare 串行），数据在多线程上算（work 并行）。这条公理的代价是**任何 processor 都不能在 `work()` 里碰端口**，实现起来很别扭（所有需要的数据必须先被 prepare 拷进成员字段）。

**架构推论：** **允许运行期改图，是为了支持「结果决定执行」的查询。** 子查询结果决定后续走法这种模式，在静态计划里只能靠保守的通用算子兜底；动态长图能让「知道结果后」选择真正最优的路径。代价是执行器必须处理「图在跑的时候变了」，这就是 `UpdatePipeline` 状态与「to_add 里的 processor 若构造抛异常，执行器必须继续持有它们，因为端口可能指向它们」这条注释的由来。

**架构推论：** **`ExecStatus` 的 Owning/Non-owning 是「无锁所有权」的手写实现。** 用枚举 + 每节点一把 mutex，把「谁在改这个节点」变成可判定状态，而不是靠一把全局大锁。

**架构推论：** **把 `query_plan_step` 挂在 processor 上，是让「计划 → 执行」的对应关系不断线。** 没有这个字段，`EXPLAIN ANALYZE` 就只能给出「总共花了多少」，给不出「哪个步骤花了多少」。

**而有一处主核明显更强：** ClickHouse 的 `QueryPipeline` 把「三种拓扑形态」（pulling / pushing / completed）在**类型层面**声明出来，并且用友元类（`friend class PullingPipelineExecutor` 等）限定「每种形态只能被对应的执行器驱动」；主核 `engine/db/` 的 `query/exec.c` 只有单一的前台执行路径（`exec_scan` 逐批拉取），**没有「推」与「完成」这两种形态**，因此 `INSERT`/`SELECT` 只能各写一套流程，也无法表达「多个消费端共享一个源」。主核要支持向量化多路执行，`QueryPipeline` 这种「拓扑形态显式化」的抽象是必须先补的。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `src/Processors/IProcessor.h` | `IProcessor` | 执行图的基本单元：零或多个输入/输出端口 |
| `src/Processors/IProcessor.h` | `Status` | 六态机：NeedData / PortFull / Finished / Ready / Async / UpdatePipeline |
| `src/Processors/IProcessor.h` | `prepare` | 廉价 O(1) 检查（可访问端口，必须串行） |
| `src/Processors/IProcessor.h` | `work` | 真正的 CPU 计算（禁止访问端口，可并行） |
| `src/Processors/IProcessor.h` | `UpdatePipeline` | 运行期改图的状态与 `updatePipeline` 钩子 |
| `src/Processors/IProcessor.h` | `CancelReason` | 取消原因：用户/超时/部分结果/异常 |
| `src/Processors/Executors/Runtime/V1/ExecutingGraph.h` | `ExecutingGraph` | 由端口连成的图，按节点状态调度 |
| `src/Processors/Executors/Runtime/V1/ExecutingGraph.h` | `ExecStatus` | Idle / Preparing / Executing / Finished，含 Owning 语义 |
| `src/Processors/Executors/Runtime/V1/ExecutingGraph.h` | `direct_edges` / `back_edges` | 输出端口侧的直边与输入端口侧的反边 |
| `src/QueryPipeline/QueryPipeline.h` | `QueryPipeline` | 执行图的外壳与三种拓扑形态 |
| `src/QueryPipeline/QueryPipeline.h` | `complete` | 把游离端口接到新端点，归约为 completed |
| `src/QueryPipeline/QueryPipeline.h` | `pulling` / `pushing` | 拓扑形态判定 |
| `src/QueryPipeline/QueryPipeline.h` | `setStepProfiler` | EXPLAIN ANALYZE 的步骤计时注入点 |

## 参考

- [ClickHouse 源码仓库](https://github.com/ClickHouse/ClickHouse)
- [ClickHouse 查询处理流水线文档](https://clickhouse.com/docs/guides/developer/understanding-query-execution-with-the-analyzer)
- [Volcano 执行模型原论文（Graefe, 1993）](https://dl.acm.org/doi/10.1145/170036.170072)
- [MonetDB/X100 向量化执行（CIDR 2005）](https://www.cidrdb.org/cidr2005/papers/P19.pdf)

## 与主核 / AI 的关系

ClickHouse 的 processor 图与主核 `engine/db/` 的 `exec_batch` 路径，是「向量化执行」这件事的两代做法。

**其一，图 vs 批循环。** ClickHouse 把执行组织成**端口连接的图**，由 `ExecutingGraph` 在多线程上按 `ExecStatus` 推进；主核把执行组织成**一次一批（1024 行）的前台循环**，`exec_batch.c` 负责「攒批、转置、投影、主循环、逐行退路」。主核的型号更接近 MonetDB/X100 的最小实现：一个拉取循环，几个 transform 函数内联。

**其二，列式批次是两者的共同点。** 主核 `query/exec_batch.h` 的注释把理由写得极其清楚：「`DbValue` 一个 272 字节……一行四列 = 1088 字节，一批 1024 行 = 1.1 MB —— 逐行过滤时在这 1.1 MB 里跳着读，全在 L2/L3 之间来回。列式：一列一个紧凑数组（INT 列每行 8 字节），一批 1024 行 = 8 KB，全在 L1 里。」这正是 ClickHouse 用 65536 行 Block 的同一条理由。**两者都已经不是 tuple-at-a-time。**

**其三，三值逻辑 vs Nullable 列。** 主核 `exec_batch.h` 用 `M_FALSE` / `M_TRUE` / `M_NULL` 三态标记（注释：「bool 装不下 NULL，所以 WHERE 的中间结果用三态」），对应 ClickHouse 里 `Nullable` 类型的 null map。**同一个问题，两种编码：主核把 NULL 放在谓词结果里，ClickHouse 把 NULL 放在列里。**

**其四，`EXPLAIN` 的可追溯性。** ClickHouse 把 `query_plan_step` / `getPlanStepName()` 挂在每个 processor 上，`QueryPipeline::setStepProfiler` 让 `EXPLAIN ANALYZE` 能给出每步耗时；主核 `query/exec_explain.c` 的注释说「EXPLAIN 的价值不在于好看，而在于**每个步骤都能被追踪**」，并且明确规定「`plan_push()` 与执行是**同一个函数**」——**两套系统都在回答「计划和实际执行能不能对上」这个问题**，只是 ClickHouse 靠执行期的步骤计时，主核靠「计划生成与执行共用同一段代码」。

**其五，取消语义。** ClickHouse 的 `CancelReason` 有 `PartialResult`：「Consumer has enough data; stop ingress and drain compute.」——**部分结果是成功的**，这点很容易做错；主核的错误码里没有对应的概念，`exec` 一旦中断就是失败。

对 agent 工程有五条直接可用的启示。

**其一，「端口带类型」比「函数签名带类型」更适合组合。** agent 的工具编排若给每条边（上游输出 → 下游输入）声明 schema，就能在编排期拒绝不兼容的接线，而不是等到运行时解析失败。

**其二，把「等待」从「计算」里剥出来。** `prepare` / `work` / `schedule` 的三分，对应 agent 的「检查是否可推进 / 真正处理 / 等外部事件」——长任务不占线程，靠状态机换上下文。

**其三，「图可以在跑的时候改」是处理不确定性的正规办法。** 结果是几个、要不要再检索一轮，这类决策只能在运行期知道；把这些做成 `UpdatePipeline` 那样的显式状态，比在代码里塞 if-else 更容易测试。

**其四，「拓扑形态显式化」。** pulling / pushing / completed 三种形态在类型层面区分，能避免「推拉混用」这类难查的 bug。agent 的数据流同样应当区分「谁驱动谁」。

**其五，「每步骤耗时」必须内建。** 观测不是事后补的；`EXPLAIN ANALYZE` 的能力来自每个 processor 天生带计时字段。

## 数据结构长什么样

### Status 六态

NeedData、PortFull、Finished、Ready、Async、UpdatePipeline。

### ExecStatus 四态

Idle / Preparing / Executing / Finished —— 含 Owning 语义。

### 两种边

Edges direct_edges（输出端口侧）与 back_edges（输入端口侧）。

### Queue

using Queue = DevectorQueueWithMemoryTracking<IProcessor *>。

### CancelReason

CancelledByUser、CancelledByTimeout、PartialResult、Exception。

### 为什么有 IProcessor

基本单元 —— 一接口。

### 为什么有 Status

六态 —— 一枚举。

### 为什么有 ExecStatus

四态 —— 一枚举。

### 为什么有 Owning

所有权 —— 一语义。

### 为什么有 direct_edges

输出侧 —— 一集合。

### 为什么有 back_edges

输入侧 —— 一集合。

### 为什么有 Port

端口 —— 一对象。

### 为什么有 InputPort

输入 —— 一对象。

### 为什么有 OutputPort

输出 —— 一对象。

### 为什么有 Processor

处理器 —— 一对象。

### 为什么有 Block

块 —— 一对象。

### 为什么有 Pipeline

管道 —— 一对象。

### 为什么有 Ready

就绪 —— 一状态。

### 为什么有 NeedData

需要 —— 一状态。

### 为什么有 PortFull

端口满 —— 一状态。

### 为什么有 Async

异步 —— 一状态。

### 为什么有 Finished

完成 —— 一状态。

### 为什么有 UpdatePipeline

改图 —— 一状态。

### 为什么有 schedule

异步 —— 一方法。

### 为什么有 updatePipeline

改图 —— 一方法。

### 为什么有 elapsed_ns

耗时 —— 一值。

### 为什么有 num_executed_jobs

作业数 —— 一值。

### 为什么有 wait_elapsed

等待 —— 一值。

### 为什么有 getStats

统计 —— 一方法。

### 为什么有 job

任务 —— 一对象。

### 为什么有 task

任务 —— 一对象。

### 为什么有 executor

执行器 —— 一对象。

### 为什么有 graph

图 —— 一对象。

### 为什么有 state

状态 —— 一对象。

### 为什么有 edge

边 —— 一对象。

### 为什么有 AddProcessor

加图 —— 一动作。

### 为什么有 port 权

权限 —— 一语义。

### 为什么有 mutex

锁 —— 一对象。

### 为什么有 atomic

原子 —— 一值。

### 为什么有 shared_ptr

共享 —— 一值。

### 为什么有 vector

列表 —— 一集合。

### 为什么有 ProcessorPtr

指针 —— 一值。

### 为什么有 PipelineExecutor

执行器 —— 一对象。

### 为什么有 QueryPipeline

管线 —— 一对象。

### 为什么有 Pipeline

管线 —— 一对象。

### 为什么有 graph 节点

节点 —— 一对象。

### 为什么有执行状态

状态 —— 一值。


### 为什么有 prepare 与 work 分离

把「等」与「算」分开 —— 一取舍。

### 为什么有 UpdatedInputPorts

增量 —— 一结构。

### 为什么有 status_mutex

每节点锁 —— 一对象。

### 为什么有 ExecutingGraph

图 —— 一对象。

### 为什么有 num_threads

线程数 —— 一值。

### 为什么有 concurrency_control

并发控制 —— 一值。

### 为什么有 spill_queue

内存超限落盘 —— 一结构。

### 为什么有 task_queue

任务队列 —— 一结构。

### 为什么有 versions

版本 —— 一值。

### 为什么有 Ready

就绪 —— 一值。


### 为什么有 getPorts

端口 —— 一方法。

### 为什么有 setPort

设置 —— 一方法。

### 为什么有 pause

暂停 —— 一方法。

### 为什么有 resume

恢复 —— 一方法。

### 为什么有 cancelled

取消 —— 一方法。

### 为什么有 isCancelled

判断 —— 一方法。

### 为什么有 Owned

拥有 —— 一值。

### 为什么有 NotOwned

非拥有 —— 一值。


### 为什么有 process

处理 —— 一方法。

### 为什么有 execute

执行 —— 一方法。

### 为什么有 executeImpl

实现 —— 一方法。

### 为什么有 spawn

启线程 —— 一动作。

## 一次操作里数据怎么变

### 一次 一次 prepare

廉价 O(1) 检查 —— 可访问端口、必须串行。

### 一次 一次 work

真正 CPU 计算 —— 禁止访问端口、可并行。

### 一次 一次调度

ExecStatus 由 Idle 改 Preparing —— 拥有语义。

### 一次 一次推进

边版本号比较 → 唤醒邻居。

### 一次 一次读到数据

推到端口 —— 一动作。

### 一次 一次端口满

PortFull —— 一状态。

### 一次 一次需要数据

NeedData —— 一状态。

### 一次 一次完成

Finished —— 一状态。

### 一次 一次异步

Async —— 一状态。

### 一次 一次改图

UpdatePipeline —— 一状态。

### 一次 一次拉取

pull —— 一动作。

### 一次 一次推送

push —— 一动作。

### 一次 一次完成

complete —— 一动作。

### 一次 一次重置

reset —— 一动作。

### 一次 一次等待

等 —— 一动作。

### 一次 一次取消

取消 —— 一动作。

### 一次 一次搬运

搬运 —— 一动作。

### 一次 一次流动

流动 —— 一动作。

### 一次 一次转换

转换 —— 一动作。

### 一次 一次聚

聚合 —— 一动作。

### 一次 一次分

分流 —— 一动作。

### 一次 一次合

归并 —— 一动作。

### 一次 一次处理数据

处理 —— 一动作。

### 一次 一次写出结果

结果 —— 一动作。

### 一次 一次写盘

落盘 —— 一动作。

### 一次 一次读入

读入 —— 一动作。

### 一次 一次转发

转发 —— 一动作。

### 一次 一次挂起

挂起 —— 一动作。


### 一次 一次算完

算完 —— 一动作。

### 一次 一次往下

下沉 —— 一动作。

### 一次 一次往上

上报 —— 一动作。

### 一次 一次收尾

收尾 —— 一动作。

### 一次 一次统计

统计 —— 一动作。

### 一次 一次等待端口

等 —— 一动作。

### 一次 一次更新

更新 —— 一动作。

### 一次 一次检查

检查 —— 一动作。


### 一次 一次获取

获取 —— 一动作。

### 一次 一次释放

释放 —— 一动作。

### 一次 一次等待结果

等 —— 一动作。

### 一次 一次通知

通知 —— 一动作。

### 一次 一次登记

登记 —— 一动作。

### 一次 一次注册

注册 —— 一动作。

### 一次 一次注销

注销 —— 一动作。

### 一次 一次结束

结束 —— 一动作。


### 一次 一次检查端口

查 —— 一动作。

### 一次 一次发请求

发 —— 一动作。

### 一次 一次等响应

等 —— 一动作。

### 一次 一次处理响应

处理 —— 一动作。

## 边界与常见误解

- 不是 work 能碰端口：禁止。
- 不是 prepare 可并行：连通分量上必须串行。
- 不是 Owning 靠全局锁：枚举 + 每节点 mutex。
- 不是每次遍历全图：按边版本增量唤醒。
- 不是取消只有用户：还有超时与部分结果。
- 不是 EXPLAIN 只给总耗时：query_plan_step 能把耗时对回步骤。

- 不是每条边都等 —— 只唤醒变化。
- 不是取消只能立即成功：可部分结果。
- 不是 work 可以访问端口：它只读 prepare 拷好的字段。
- 不是状态机无锁：每节点有 status_mutex。
- 不是所有节点并行：prepare 要串行。

- 不是所有形态都完整：pulling 无 input 等。
- 不是 Completing 可以混合：拓扑互斥。
- 不是数据流一定按块：按块。
- 不是节点状态全局共享：每节点自锁。
- 不是申请会立即执行：先排队。

- 不是执行器只有一个：多线程。
- 不是状态变化同步可见：靠版本。
- 不是数据块无限大：在限制内。
- 不是所有 processor 都改图：少数。
- 不是错误可忽略：会 dump。

- 不是图构建完全不检查：结构检查。
- 不是流式一定有缓冲：可能直通。
- 不是取消立即回收：可等。
- 不是每节点一个线程：调度。
- 不是每步都被记录：可开。

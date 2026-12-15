---
project: milvus
feature: compaction-executor-pool
title: Compaction 执行器与任务池：取活、限流与取消的边界
page_type: feature
schema_version: 2
refs:
  - path: internal/datanode/compactor/executor.go
    symbols: [Executor, executor, taskState, NewExecutor, getTaskSlotUsage, Enqueue, Slots, Resource, completeTask, RemoveTask, cancelQueued, Start, compactionOutcome, executeTask, GetResults]
  - path: internal/datanode/compactor/pool.go
    symbols: [initExecPool, resizeExecPool, GetExecPool, execPool, execPoolInitOnce]
  - path: internal/datanode/services.go
    symbols: [CompactionV2, compactionV2, DropCompactionPlan, GetCompactionState]
  - path: pkg/util/conc/pool.go
    symbols: [Pool, NewPool, Submit, Cap]
  - path: pkg/util/funcutil/func.go
    symbols: [CheckCtxValid]
---

# Compaction 执行器与任务池：取活、限流与取消的边界

## 先讲个场景

一个 DataNode 同时收到 DataCoord 下发的十几个压缩计划：有 L0 删除合并、Mix 归并、聚类重排，还有一个刚导入完的大集合要做排序压缩。这些任务大小差别极大——L0 只重写几份 deltalog，几十毫秒就完；聚类压缩要采样、训练、搬运上千万行，可能跑十几分钟。如果收到一个任务就同步做掉，后面的小任务会被前面那个大任务堵死，段碎片一直没人清理，查询端就要跨越来越多的段。

Milvus 的做法是把"接收任务"和"执行任务"拆开。DataNode 的 `CompactionV2` 收到计划后只做参数解析、构造具体 task、记一笔资源账，然后把 task 丢进一个容量 1024 的 channel 就返回成功；真正干活的是 `executor.Start` 起的一个消费循环，它从 channel 里取任务，投进一个大小由 `MaxCompactionConcurrency` 决定的 goroutine 池。慢任务占着池里的一个 worker，其他 worker 照样取活，所以"一个大聚类压缩不会饿死别的段维护"。

这里有两个容易踩空的点，先摆出来：第一，队列不是"池满就拒绝"的排队——`Enqueue` 的拒绝条件只有停止信号和重复 planID，池满时表现为 `Submit` 阻塞而不是返回错误；第二，"取消"也不等于强杀正在跑的 goroutine——`cancelQueued` 只结算还留在队列里没开工的任务，已经进了 `executeTask` 的任务靠自己的 ctx 检查点自然退出。这一页按源码里这两条真实边界讲。

## 一句话职责

`executor` 用 `taskCh` 缓冲待办、用 `tasks` 表记录每个 planID 的状态与资源账、用 `conc.Pool` 限制同时执行的压缩任务数：`Enqueue` 负责去重入队与记账，`Start` 取活投递，`executeTask` 调 `Compact` 并把成功或带 `FailStatus` 的结果写回 `taskState`，`cancelQueued` 只取消尚未开工的排队任务。

## 机制是什么

### 它解决什么

**第一，把 RPC 受理与耗时执行解耦。** `compactionV2` 解析 `jsonParams` 得到 `compaction.Params`，创建 chunk manager，按 `CompactionType` 构造 `mixCompactionTask` / `LevelZeroCompactionTask` / `clusteringCompactionTask` 等具体任务，最后调 `node.compactionExecutor.Enqueue(task, resource)`。只要入队成功就返回 `merr.Success()`，DataCoord 不必等任务跑完。任务结果走另一条路：`GetCompactionState` / `GetResults` 由 DataCoord 轮询取回。

**第二，用两级控制管并发。** 第一级是 `usingSlots` 与 `usingResource`：入队时对 planID 去重后，把 `getTaskSlotUsage(task)` 与调用方传进来的 CPU/内存加到账上，任务终态时减掉。第二级是 `GetExecPool()` 返回的 `conc.Pool[any]`，它的 worker 数取自 `DataNodeCfg.MaxCompactionConcurrency`，并且监听该配置键支持运行时 `Resize`。前者是"记账与可见性"，后者才是"真正限制同时在跑几个"。

**第三，让取消有明确的作用范围。** `Start` 用 `context.AfterFunc(ctx, e.cancelQueued)` 注册取消回调；`cancelQueued` 在 `stopped` 上做一次性的 close，遍历 `tasks` 表，只对 `queuedAt` 非零（也就是还没被 worker 领走）的任务记指标并把 `queuedAt` 清零，随后逐个 `completeTask(id, nil)` 把它们结算成 `failed`。已经开工的任务 `queuedAt` 已被 `executeTask` 清零，不会在这个循环里被误杀。

### 它不解决什么

- **不保证任务按入队顺序执行。** `Start` 从 `taskCh` 取活是 FIFO，但取出来之后投进池、由哪个 worker 何时真正开始，取决于池的调度；`queuedAt` 记录的是"入队到被 worker 领走"的等待，不是完成顺序。
- **不在池满时返回"拒绝"。** `conc.Pool.Submit` 的注释写明"池里没有空闲 worker 时会阻塞"，所以 `Start` 循环会卡在投递点上，直到有 worker 空出来。
- **不主动抢占正在执行的 goroutine。** Go 没有强杀协程的机制；`cancelQueued` 只结算排队项，执行中的任务由各自的 `CheckCtxValid` 与返回的错误自然收尾。
- **不自行决定资源估算。** `resource` 由 DataCoord 放在 `CreateTask` 的 properties 里下发；旧版本协调者只给 `task_slot` 时，`compactionV2` 用 `taskcost.ResourceFromSlot` 归一化，DataNode 不重新推导。
- **不永久保存终态任务。** `RemoveTask` 只在任务处于 `completed` / `failed` 时删除 map 项；`executing` 状态的删除请求被忽略。另有 `getAllCompactionResults` 会在汇总时顺手清掉已完成的 L0 任务。

### 上下游是谁

- **上游**：DataCoord 通过 `CompactionV2` 或 `CreateTask` 下发计划；前者带 `CompactionPlan`，后者把计划打包进 properties，并额外携带任务类型、slot 与资源估算。
- **执行侧**：`Compactor` 接口定义 `Compact` / `Stop` / `Complete` / `GetSlotUsage` 等九个方法，五种具体压缩任务都实现它；`executor` 只面向这个接口，不知道任务内部是 kmeans 还是 deltalog 重写。
- **下游**：DataCoord 通过 `GetCompactionState` 查询状态，拿到 `CompactionPlanResult` 后把输出段登记进元数据；失败结果里的 `FailStatus` 保留类型化错误，供协调端判断能否重试。`DropCompactionPlan` 则调用 `RemoveTask` 清理终态项。

<figure class="wiki-viz" data-viz="milvus-compaction-queue-state" data-kind="collection-state" data-title="任务池此刻的排队、执行中与记账计数"></figure>

## 数据结构长什么样

### Executor 接口：六个方法的契约

`Executor` 定义 `Start(ctx)`、`Enqueue(task Compactor, resource taskcommon.Resource) (bool, error)`、`Slots() int64`、`Resource() taskcommon.Resource`、`RemoveTask(planID)`、`GetResults(planID)`。后两个标了 `Deprecated in 2.6`，但 `DropCompactionPlan` 仍在调 `RemoveTask`，`GetCompactionState` 仍能走到 `GetResults`，所以不能当成死代码。接口注释明确说 `resource` 是 DataCoord 对这份计划 CPU/内存的估算，随 `CreateTask` 的 properties 一起下发，并在任务的整个生命周期内被预订。

### taskState：一个 planID 的全部可变状态

`taskState` 有五个字段：`queuedAt time.Time` 是排队起点，`compactor Compactor` 是任务本体，`state datapb.CompactionTaskState` 是状态机当前值，`result *datapb.CompactionPlanResult` 是终态结果，`resource taskcommon.Resource` 是入队时预订、完成时释放的资源。状态转换只有两条：executing → completed（成功）与 executing → failed（失败）；一旦进入终态就不再变，直到被 `RemoveTask` 删除。这个"终态不可变"的约束让 `GetResults` 的并发读变得简单——它只需要判断 `result != nil` 就返回已存结果。

### executor：一把锁保护的五份状态

`executor` 持有 `mu sync.RWMutex`、`tasks map[int64]*taskState`、`taskCh chan Compactor`、`stopped chan struct{}`、`usingSlots int64`、`usingResource taskcommon.Resource`。`tasks` 是身份表，`taskCh` 是工作队列（容量 `maxTaskQueueNum = 1024`），`stopped` 是停机信号，`usingSlots` 与 `usingResource` 是两份资源账。结构体注释留了一条诚实的 TODO：`Slots`（给 DataCoord 看的容量口径）与 `ExecPool`（`MaxCompactionConcurrency`）都在控制并发与资源，造成不必要的复杂度，未来应该合并成单一资源池。这条注释本身就是一个明确的架构债记录。

### getTaskSlotUsage：兼容旧计划的后备值

`getTaskSlotUsage` 先读 `task.GetSlotUsage()`；若返回值 ≤ 0（老 DataCoord 或异常请求），就按 `GetCompactionType()` 分支取默认配置：聚类压缩取 `ClusteringCompactionSlotUsage`，Mix 取 `MixCompactionSlotUsage`，L0 删除取 `L0DeleteCompactionSlotUsage`，schema 版本升级取 `BumpSchemaVersionCompactionSlotUsage`，并打一条 Warn。这个后备逻辑解释了为什么 `usingSlots` 与 `task.resource` 会分开记账——前者是任务自己报的"占几个执行槽"，后者是协调方给的"占多少 CPU 与内存"。

### conc.Pool：池的内部形态

`GetExecPool()` 用 `sync.Once` 保证 `initExecPool` 只跑一次：`conc.NewPool[any](MaxCompactionConcurrency)` 创建池，再用 `pt.Watch(key, config.NewHandler(key, resizeExecPool))` 监听配置变化。`conc.Pool` 内部包了一层 `ants.Pool`，`Submit(method)` 提交异步任务并在 worker 上执行，注释写明池满且无空闲 worker 时会阻塞；`Cap()` 暴露当前 worker 数。这个池与 executor 自己的 `taskCh` 是两级不同层次的东西：channel 负责"接住 RPC 波峰"，池负责"限制真正同时在跑的 goroutine 数"。

### 结果对象的三种形态

`CompactionPlanResult` 在 executor 内部有三种实际形态。第一种是完整的成功结果：`completeTask` 收到非 nil 的 result 后原样保存，`GetResults` 可以直接把它回给 DataCoord，里面有输出段列表、行数与统计。第二种是类型化失败结果：`executeTask` 在 `Compact` 返回错误时现场构造，state 为 failed，`FailStatus` 装着 `merr.Status(err)`，PlanID / Channel / Type 都从 task 上回填——这一形态让协调端能读到错误码与原因，而不是只有一个裸 failed。第三种是轻量状态结果：`getCompactionResult` 在任务还在 executing 或 result 尚未写入时返回，只带 state 与 PlanID；`getAllCompactionResults` 汇总时的 executing 项也是这种形态。三种形态共用同一个 proto 类型，靠 result 是否为 nil 与 state 字段区分。

### taskCh 与 stopped 的容量语义

`taskCh` 是容量 `maxTaskQueueNum = 1024` 的缓冲 channel。它不设"任务总数上限"，只提供波峰缓冲——真正入队多少由 `tasks` map 的规模决定，而 map 只在终态被 `RemoveTask` 或 L0 汇总清理。`stopped` 则是一个只关闭一次的信号量：`cancelQueued` 用 `select` 检查它是否已关闭，未关闭才 `close(e.stopped)`，重复调用直接返回。这两个 channel 一个管"工作缓冲"、一个管"一次性停机"，职责完全不同。

<figure class="wiki-viz" data-viz="milvus-compaction-dispatch-seq" data-kind="sequence-diagram" data-title="从 CompactionV2 到 Compact 再到结果回报的往返"></figure>

## 怎么实现的

### 第一步：受理并构造具体任务

`CompactionV2` 先做健康检查，然后 `tracer.Propagate(ctx, node.ctx)` 把 trace 上下文接到节点上下文上，`compaction.ParseParamsFromJSON(req.GetJsonParams())` 解析压缩参数，`storageFactory.NewChunkManager` 建存储访问对象，最后按 `req.GetType()` 分派：Mix / L0 / 聚类 / 排序 / schema 版本升级各有自己的构造函数。SortCompaction 还会额外校验预分配段 ID 范围，并用 `importutilv2.SortFieldIDs` 取排序字段。任何分支失败都在入队之前返回错误状态，不会留下半成品任务。

### 第二步：资源归一化与入队

新路径 `CreateTask` 从 properties 里取 taskType 与 `GetTaskResource()`；若资源为零且 properties 里有正数 `task_slot`，就用 `machineCapacity()`、`index.CalculateNodeSlots` 与 `taskCapacityForMachine` 经 `taskcost.ResourceFromSlot` 换算成资源。随后Unmarshal 出对应请求，调用 `compactionV2`。老路径 `CompactionV2` 则直接带着请求里已有的 resource 进来。两条路最终都汇入同一个 `Enqueue(task, resource)`。

### 第三步：Enqueue 的去重与记账顺序

`Enqueue` 先拿写锁，检查 `stopped` 是否已关闭；接着按 planID 查 `tasks`，重复就返回 `merr.WrapErrDuplicatedCompactionTask()`，不重复记账。通过后把 `getTaskSlotUsage(task)` 加到 `usingSlots`，把 `resource` 加到 `usingResource`，并在 `tasks` 里写入一个新 `taskState`：`queuedAt = time.Now()`、state 为 `executing`、result 为 nil。释放锁之后才把 task 送进 `taskCh`；如果此时停机信号到达，返回 `context.Canceled`——注意记账已经发生，停机路径靠 `cancelQueued` 统一结算。

### 第四步：Start 消费循环与池投递

`Start` 用 `context.AfterFunc(ctx, e.cancelQueued)` 注册取消回调，然后进入 select：ctx 结束就调一次 `cancelQueued` 返回；从 `taskCh` 收到任务就把 `e.executeTask(task)` 包成闭包交给 `GetExecPool().Submit`。注释点明"池提交可能在所有 worker 都忙时阻塞"——这正是并发上限的实际落点：channel 能一直收，真正开工的 goroutine 数受池约束。

### 第五步：executeTask 的开工与计时

`executeTask` 先用写锁查 `tasks[planID]`，若为 nil 或 `queuedAt` 已被清零就直接返回（这正是"任务已被取消，不再开工"的判定）。它把 `queuedAt` 清零并记录等待时长，以 `DataNodeCompactionLatencyInQueue` 的 `started` 标签上报；随后打日志、记 `started := time.Now()`，调用 `task.Compact()`。这里的关键点是：**取消与开工用同一个 `queuedAt` 清零动作做互斥**——谁先清零谁生效，不会重复执行。

### 第六步：结果分类与指标

`compactionOutcome(result, err)` 把结果压成五种标签：`context.Canceled` 与 `merr.ErrSegcoreFollyCancel` 归为 cancel，`context.DeadlineExceeded` 或结果状态 timeout 归为 timeout，`err != nil || result == nil` 归为 fail，completed / unknown 归为 success，其余归为 fail。`executeTask` 用这个标签给 `DataNodeCompactionLatency` 打标，并从结果 segments 汇总 `entityCount`（行数）与 `deleteCount`（deltalog 条目数），上报 `DataNodeWriteDataCount`。

### 第七步：失败结果的类型化保留

`Compact` 返回错误时，`executeTask` 并不把任务简单标成 failed 就完事，而是构造一个带 `FailStatus: merr.Status(err)` 的 `CompactionPlanResult`，state 设为 `failed`，并填上 PlanID / Channel / Type。注释解释得很清楚：把类型化错误带回 DataCoord，才能让协调端持久化可诊断的 `fail_reason` 并决定能否重试（比如 OOM 应该重新入队）。成功路径则把原始 result 交给 `completeTask`。

### 第八步：completeTask 的账目结算

`completeTask` 拿写锁找到 taskState：result 非 nil 时，若状态是 unknown 就归一成 completed，然后把 `task.state` 与 `task.result` 都写成结果里的值；result 为 nil 则标 failed。接着把 `usingSlots` 减去该任务 `GetSlotUsage()`（下限夹到 0），并把 `usingResource.CPU/Memory` **精确减去入队时记的那一份**——注释强调"release exactly what enqueue booked, never a re-derived value"，因为任务执行过程中资源估算配置可能已经变了，重新推导会对不上账。释放锁后才调 `task.compactor.Complete()`，让任务做自己的资源清理。

### 第九步：取消的作用范围

`cancelQueued` 在 `stopped` 上做一次性 close（重复调用直接返回）。它在同一把锁内遍历 `tasks`，只挑 `queuedAt` 非零的项：上报 `DataNodeCompactionLatencyInQueue` 的 `CancelLabel`、清零 `queuedAt`、收集 planID；解锁后逐个 `completeTask(id, nil)` 结算成 failed。已经在 `executeTask` 里把 `queuedAt` 清零的任务不在名单中。这实现了"取消排队任务，不打断执行中任务"的语义。

### 第十步：读取结果的两个口径

`getCompactionResult(planID)` 对单个 planID：找到任务且 result 非 nil 就返回完整结果；否则只返回当前 state 与 PlanID 的轻量结果；找不到任务则返回一个 failed 状态。planID 为 0 时 `GetResults` 走 `getAllCompactionResults`，遍历所有任务，把 executing 的填成轻量状态、有 result 的填成完整结果，并在汇总时删掉已完成的 L0 任务。两个口径对应 DataCoord 的"查单个计划"与"全量对账"。

### 第十一步：任务侧的自愿退出点

池不会强杀 goroutine，所以每个具体任务在执行期会自己检查 ctx。`mixCompactionTask.preCompact` 首行就是 `funcutil.CheckCtxValid(t.ctx)`，失效则返回 `t.ctx.Err()`；`CheckCtxValid` 的实现只判断 `ctx.Err()` 是不是 `DeadlineExceeded` 或 `Canceled`。`l0CompactionTask`、`clusteringCompactionTask`、`sortCompactionTask` 的 Compact 入口都有同样的检查。这些检查点是"取消最终生效"的地方，与 executor 的排队取消是互补的两半。

<figure class="wiki-viz" data-viz="milvus-compaction-cancel-fork" data-kind="flow-chart" data-title="取消与完成的出口分叉：排队项结算、执行项自然退出"></figure>

## 一次操作里数据怎么变

看一个最小实例：DataCoord 下发 3 个压缩计划，planID 分别是 101（L0，需 1 slot）、102（Mix，需 2 slot）、103（聚类，需 4 slot），池大小 `MaxCompactionConcurrency = 2`。

| 步 | 动作 | 数据形态 | 说明 |
|---|---|---|---|
| 0 | 收到 101 | `tasks{101: executing}`、`usingSlots=1`、`taskCh=[101]` | `Enqueue` 去重后记账 |
| 1 | 收到 102 | `usingSlots=3`、`taskCh=[101,102]` | 资源账同步加 CPU/Memory |
| 2 | Start 取 101 | `Submit(executeTask(101))`、101 的 `queuedAt` 清零 | 池占 1/2 |
| 3 | Start 取 102 | `Submit(executeTask(102))`、池占 2/2 | 并发上限生效 |
| 4 | 收到 103 | `usingSlots=7`、`taskCh=[103]` | 入队成功，不因池满被拒 |
| 5 | 101 完成 | `completeTask(101, result)`、`usingSlots=6`、state=completed | 精确减掉入队时记的账 |
| 6 | Start 取 103 | `Submit(executeTask(103))`、池占 2/2 | 慢任务没有饿死 103 |
| 7 | 102 失败 | result 带 `FailStatus`、`usingSlots=4`、state=failed | 类型化错误回传 DataCoord |
| 8 | ctx 取消 | 仅结算 `queuedAt` 非零的排队项 | 执行中的 103 不受影响 |
| 9 | 103 自然退出 | 任务侧 `CheckCtxValid` 返回 canceled → failed | 自愿退出而非强杀 |
| 10 | DropPlan(101) | `RemoveTask` 删除 completed 项 | executing 项删不掉 |

两个观察点。第一，第 4 步是理解"排队而非拒绝"的关键：`usingSlots` 已经涨到 7，池也已经满了，但 `Enqueue` 依然返回成功——因为 `usingSlots` 只是记账，真正限制开工数的是池的 worker 数；池满时阻塞的是 `Start` 的投递循环，不是 RPC 受理。第二，第 8 与第 9 步是一对互补机制：executor 只清理"还没被 worker 领走"的任务，已经在Compact里的任务必须靠自己检查 ctx 才能退出；如果某个具体任务没有检查点，取消对它就没有效果。

再看账目不变量：任何时刻 `usingSlots` 等于所有 `state == executing` 任务的 `GetSlotUsage()` 之和，`usingResource` 等于这些任务入队时记的 resource 之和。完成、失败、取消三条出口都汇入 `completeTask`，由它统一做减法；这就保证了"任务失败在任一步都不会漏还资源"。`RemoveTask` 只删终态项，不再动账——因为账已经在 `completeTask` 里还过了。

把资源归还的时序再展开一层。第 5 步 `completeTask(101)` 先在锁内把 `task.state` 写成 completed、`task.result` 写成完整结果，然后才减 `usingSlots` 与 `usingResource`，最后释放锁并调 `task.compactor.Complete()`。也就是说，外部通过 `Slots()` / `Resource()` 读到的账目变化，与任务状态变化发生在同一把写锁的临界区里，不存在"状态已变但账还没还"的中间态。这正是为什么 `getAllCompactionResults` 能在一次 RLock 下安全地遍历所有任务并汇总——读到的状态与资源账永远自洽。

第 7 步的失败路径也一样：`executeTask` 构造的失败 result 带着 `FailStatus` 交给 `completeTask`，账目在同一个函数里归还。区别只在结果形态——失败 result 的 state 是 failed，`FailStatus` 有别；成功 result 是任务原样返回的对象。对账目而言两条路完全对称，这正是"三条出口汇入一个结算函数"的价值。

## 关键取舍

**源码事实：** `Enqueue` 的去重条件是 planID 已存在，池满时不返回拒绝；`taskCh` 容量 `maxTaskQueueNum = 1024`，`conc.Pool.Submit` 在无空闲 worker 时阻塞；`cancelQueued` 只结算 `queuedAt` 非零的排队任务；`completeTask` 精确减去入队时记的 resource；`compactionOutcome` 把取消、超时、失败、成功分成五类标签；`DropCompactionPlan` 调用的 `RemoveTask` 只删除终态任务。

**架构推论：**

- 受理与执行解耦让 RPC 不被长任务拖住，代价是状态查询要走轮询而不是同步返回。
- 两级并发控制（记账 + worker 池）兼顾了可观测性与真实限流，代价是源码自己承认的"不必要复杂度"与未来合并计划。
- 排队取消 + 任务自愿退出的组合避免强杀 goroutine，代价是取消生效依赖每个具体任务都写好检查点。
- 类型化 `FailStatus` 让重试决策上移到 DataCoord，代价是错误必须在 RPC 边界完整序列化。
- 终态不可变让并发读结果无需额外同步，代价是清理旧任务必须显式调用 `RemoveTask` 或等待 L0 汇总。

而主核 `engine/db/` 的后台维护走的是"事务内可见性 + 显式 vacuum 进度视图"，任务状态与数据可见性在同一套快照里；Milvus 把任务编排放在 DataCoord/DataNode 两侧，状态解释要跨 RPC 拼起来。

## 边界与常见误解

- **误解一：池满时 `Enqueue` 会返回"任务过多"错误。** 不会。它只拒绝停止状态和重复 planID；池满时是 `Start` 里的 `Submit` 阻塞，任务仍留在队列里等空位。
- **误解二：`usingSlots` 就是并发上限。** 不是。它是给 DataCoord 看的记账值，真正的并发上限是 `GetExecPool()` 的 worker 数；源码注释把两者并列为"不必要的复杂度"。
- **误解三：取消会杀掉正在跑的压缩任务。** 不会。`cancelQueued` 只结算 `queuedAt` 非零的排队项；执行中的任务靠自身 `CheckCtxValid` 检查点退出。
- **误解四：`RemoveTask` 可以取消执行中的任务。** 不行。它只对 `completed` / `failed` 状态生效，`executing` 状态的任务删不掉。
- **误解五：失败任务的结果被压成裸 failed 状态。** 不是。`executeTask` 构造带 `FailStatus: merr.Status(err)` 的结果，保留类型化错误供 DataCoord 判断重试。
- **误解六：任务执行完就立刻从 `tasks` 表消失。** 不会。终态任务留在表里供 `GetResults` 查询，只在 `RemoveTask` 被调用或 L0 结果汇总时被清掉。
- **误解七：`queuedAt` 只是日志字段。** 不是。它同时是"是否已开工"的互斥标志：取消与 `executeTask` 谁先把它清零，谁就获得处理权。
- **误解八：资源账在任务完成时重新计算。** 不。`completeTask` 精确减去入队时记的那一份 resource，注释明确禁止 re-derived value。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `internal/datanode/compactor/executor.go` | `Enqueue` / `taskState` | 去重入队与资源记账 |
| `internal/datanode/compactor/executor.go` | `Start` / `executeTask` | 取活投递与结果回报 |
| `internal/datanode/compactor/executor.go` | `cancelQueued` / `completeTask` | 排队取消与账目结算 |
| `internal/datanode/compactor/pool.go` | `GetExecPool` / `resizeExecPool` | worker 池创建与热调整 |
| `internal/datanode/services.go` | `compactionV2` / `DropCompactionPlan` | 受理分派与终态清理 |
| `pkg/util/conc/pool.go` | `Submit` / `Cap` | 异步提交与阻塞语义 |
| `pkg/util/funcutil/func.go` | `CheckCtxValid` | 任务侧自愿退出的判定 |

## 参考

- [Milvus compaction executor 源码](https://github.com/milvus-io/milvus/blob/master/internal/datanode/compactor/executor.go)
- [Milvus compaction 执行池源码](https://github.com/milvus-io/milvus/blob/master/internal/datanode/compactor/pool.go)
- [Milvus compaction 文档](https://milvus.io/docs/compaction.md)

## 与主核 / AI 的关系

执行器与池的分工，对应主核 `engine/db/` 的后台维护线程模型：请求侧只登记任务，工作线程按有限并发取活，取消通过协作式检查点生效。差别在于主核的任务与数据可见性在同一事务快照里，Milvus 则把任务状态放在 DataNode 内存表、把结果交给 DataCoord 元数据，跨 RPC 才能拼出全貌。

对 agent 工程有三条可搬用的经验：其一，用"入队记账 + 执行限流"两级结构接住波峰，同时保留可观测的槽位计数；其二，取消要写明作用范围，排队项可结算、执行项靠检查点退出，不要假装能强杀；其三，失败结果保留类型化错误，把重试决策交给更了解全局的上层。

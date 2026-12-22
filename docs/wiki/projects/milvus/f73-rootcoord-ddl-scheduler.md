---
project: milvus
feature: rootcoord-ddl-scheduler
title: DDL 任务调度：建删改的串行任务队列
page_type: feature
schema_version: 2
refs:
  - path: internal/rootcoord/scheduler.go
    symbols: [IScheduler, scheduler, newScheduler, Start, Stop, execute, taskLoop, syncTsLoop, updateLatestTsoAsMinDdlTs, setID, setTs, enqueue, AddTask, GetMinDdlTs, setMinDdlTs, executeTaskWithLock, GetTaskHeapOrder]
  - path: internal/rootcoord/task.go
    symbols: [LockLevel, ClusterLock, DatabaseLock, CollectionLock, LockerKey, task, baseTask, newBaseTask, WaitToFinish, NotifyDone, IsFinished, taskLockerKey, NewClusterLockerKey, NewDatabaseLockerKey, NewCollectionLockerKey]
  - path: internal/rootcoord/root_coord.go
    symbols: [Core, initInternal, sendTimeTick, sendMinDdlTsAsTt, startTimeTickLoop, startServerLoop, CreateCollection, HasCollection, DropCollection, ListDatabases, DescribeCollection, ShowCollections, HasPartition, ShowPartitions, DescribeDatabase]
  - path: internal/rootcoord/ddl_ts_lock_manager.go
    symbols: [DdlTsLockManager, ddlTsLockManager, GetMinDdlTs, AddRefCnt, Lock, Unlock, UpdateLastTs, newDdlTsLockManager]
  - path: internal/rootcoord/ddl_callbacks_drop_collection.go
    symbols: [broadcastDropCollectionV1, dropCollectionV1AckCallback, newCollectionTombstone]
  - path: internal/rootcoord/ddl_callbacks_drop_database.go
    symbols: [broadcastDropDatabase, dropDatabaseV1AckCallback]
  - path: internal/rootcoord/create_collection_task.go
    symbols: [createCollectionTask]
  - path: internal/rootcoord/drop_collection_task.go
    symbols: [dropCollectionTask, validate]
  - path: internal/rootcoord/tombstone/scheduler.go
    symbols: [NewTombstoneSweeper, AddTombstone, background, triggerGCTombstone]
  - path: pkg/util/paramtable/component_param.go
    symbols: [UseLockScheduler, TimeTickInterval]
---

# DDL 任务调度：建删改的串行任务队列

## 先讲个场景

某天集群重启后，控制台上一口气涌进来十几条建表、删表、删别名、查表请求。它们来自多个客户端，几乎同时到达同一个 RootCoord。于是问题来了：如果这些操作乱哄哄地同时跑，会出现哪些麻烦？可能是刚删掉的集合又被建了出来，可能是两个删库请求同时开始清理同一块元数据，也可能是一个读请求只看到一半已被删掉的集合，从而返回一个自相矛盾的结果。更麻烦的是，修改类操作还会牵动下游的数据节点、查询节点与索引服务，它们各自按自己看到的时间线处理消息，若没有一个统一的「到哪儿了」的标记，谁也不知道该等到什么时候才安全。

读这页你会看到 `scheduler` 的真实形状：一个 10240 容量的通道、一个按时间戳排序的最小堆，以及两条完全不同的调度路径（默认的「按锁分层」与可配置关闭的「单通道串行」）。也会看到几处容易凭直觉想错的地方——比如 `taskHeap` 其实没有参与「谁先跑」的决策。

<figure class="wiki-viz" data-viz="milvus-ddls-steps" data-kind="step-machine" data-title="一个 DDL 任务从入队到回调通知的推进步骤"></figure>

## 一句话职责

RootCoord 用一个 `scheduler` 把 DDL 请求变成 `task`：它从 TSO 与 ID 分配器取时间戳和 ID，按集合/库/集群三级锁或单通道串行地执行 `Prepare` + `Execute`，用 `NotifyDone` 通知等待者并更新 `minDdlTs`，再让 RootCoord 把最小未完成时间戳当作时间戳水位广播出去。

## 机制是什么

### 两条调度路径，由配置开关选

`AddTask(task)` 开头读 `Params.RootCoordCfg.UseLockScheduler.GetAsBool()`。该参数在 `component_param.go` 里默认 `"true"`，版本 2.4.15 起可热刷新。开关为真且任务实现了 `GetLockerKey()`（返回非 nil 的 `LockerKey`）时，走 `executeTaskWithLock`。其余情况走另一条路径：加 `s.lock`，从 `idAllocator.AllocOne()` 取 ID，从 `tsoAllocator.GenerateTSO(1)` 取时间戳，然后在锁内 `enqueue` 到 `taskChan`。

### 默认路径：按三级锁分层

`executeTaskWithLock` 是递归实现。`lockerKey` 为 nil 时，它直接 `execute(task)` 同步执行（此时若任务已有、或在这里取 ID 并取 TS）。`lockerKey` 非 nil 时，它按 `Level()` 从 `s.lockMapping`（`ClusterLock` / `DatabaseLock` / `CollectionLock` 分别对应三个 `lock.NewKeyLock[string]()`）取出对应层级锁，按 `IsWLock()` 选择 `Lock` 或 `RLock`，执行完由 defer 释放，再递归处理 `lockerKey.Next()`。

结果是：不同集合的读写锁互不阻塞，可以并行；同集合的写锁独占；锁链可以有多层，例如「集群读 + 库读 + 集合写」，按层次顺序逐层获取。没有 `LockerKey` 的任务（如查询类）则退化为直接执行，可以被任意并发。

### 堆不决定执行顺序

`newScheduler` 构造了一个 `taskHeap` 最小堆，`setTs` 每取一个时间戳就 `Push` 进去。但 `taskHeap` 从不被读取来决定「下一个跑谁」：`taskLoop` 只从 `taskChan` 里取，`executeTaskWithLock` 根本不碰它。堆只服务于 `setMinDdlTs`——它从堆顶弹出已完成（`IsFinished()`）的任务，把它们的 `GetTs()` 依次写进 `minDdlTs`，得到「尚未完成的最小时间戳」。换句话说，堆是水位记账工具，不是调度队列。

### 两条路径共用的执行骨架

`execute(task)` 的顺序是固定的：`defer s.setMinDdlTs()` 保证任何结果都会刷新水位；`SetInQueueDuration()` 记录排队耗时；`Prepare(ctx)` 失败就 `NotifyDone(err)` 并返回；否则 `Execute(ctx)` 后 `NotifyDone(err)`。`NotifyDone` 往容量为 1 的 `done` 通道里发错误，等待方用 `WaitToFinish()` 阻塞读它。失败任务同样会被标为已完成并推高水位——`setMinDdlTs` 的注释明确写着「不管任务成败都要更新」。

## 数据结构长什么样

### scheduler 的字段

`scheduler` 持有两类东西。**基础设施**：`ctx`/`cancel`/`wg` 管生命周期，`idAllocator` 取任务 ID，`tsoAllocator` 取时间戳，`lock sync.Mutex` 保护 `setID+setTs+enqueue` 的原子性。**调度状态**：`taskChan chan task`（缓冲 `1024*10`）、`taskHeap typeutil.Heap[task]`、`minDdlTs atomic.Uint64`、三个 `*lock.KeyLock[string]` 与把 `LockLevel` 映射到它们的 `lockMapping`。

### task 接口与 baseTask

`task` 接口有 14 个方法：`GetCtx/SetCtx`、`SetTs/GetTs`、`SetID/GetID`、`GetLockerKey`、`Prepare`、`Execute`、`WaitToFinish`、`NotifyDone`、`IsFinished`、`SetInQueueDuration`、`GetDurationInQueue`。`baseTask` 是内嵌实现：`done chan error` 容量 1、`isFinished *atomic.Bool`、`ctx/core/ts/id` 字段，以及用于算排队耗时的 `timerecord.TimeRecorder`。

### LockerKey 的三级

`LockLevel` 是 `int`：`ClusterLock`、`DatabaseLock`、`CollectionLock`。`taskLockerKey` 是单向链表节点，持有 `key string`、`rw bool`、`level LockLevel`、`next LockerKey`。三个构造函数：`NewClusterLockerKey(rw)` 固定用 key `"$"`，`NewDatabaseLockerKey(db, rw)` 用库名，`NewCollectionLockerKey(coll, rw)` 用集合名。要组成链，把 `next` 指向下一层，读 `Next()` 即得。

### 水位相关的字段与外部对象

`minDdlTs` 初值 0，每次 `setMinDdlTs` 在有已完成堆顶时刷新为那批已完成任务里最大的时间戳（按弹出顺序最后写入的那个）。它和通道容量共同决定了调度器的「可见窗口」：通道最多积压 10240 个未开始的任务，而堆里保留每一个入过队的任务直到被弹出。`taskHeap` 只进不出直到完成，所以长时间运行后堆长度等于尚未越过水位的任务数。

字段之间还有一处容易忽略的关系：`syncTsLoop` 定时注入的空任务走的是 `AddTask` 入口，所以它同样会被 `setID` 分配一个 ID、被 `setTs` 分配时间戳、被 `Push` 进堆。它完成后 `IsFinished` 为真，堆顶若轮到它就会正常弹出。这意味着即使队列里全是来自请求方的长任务，这个空任务也会因为拿到更新的时间戳而排在后面，不会提前把水位推过尚未完成的请求任务。

`RootCoord` 还有一个与 DDL 水位并列的 `ddlTsLockManager`：它不在 `scheduler` 里，而是 `Core` 上的独立字段，和 `scheduler` 共同决定最终广播出去的最小 DDL 时间戳。两条通道独立计算、最后取小，这个结构让后台带锁的 DDL 与普通 DDL 查询各自推进自己的水位，再由 `sendMinDdlTsAsTt` 合成为对外的一个值。

<figure class="wiki-viz" data-viz="milvus-ddls-queue" data-kind="collection-state" data-title="队列里的待执行与执行中任务集合"></figure>

### 三种视图的对照

把字段归成三组更好记：**排队视图**是 `taskChan`（10240 槽的有界队列）与 `taskHeap`（按 Ts 排序的待完成集合）；**隔离视图**是 `lockMapping` 下的三把 `KeyLock[string]`（集群、库、集合各一把，键分别是 `"$"`、库名、集合名）；**水位视图**是 `minDdlTs` 与每个任务的 `isFinished`。三者共享同一批 `task` 对象，却回答三个不同问题——谁该执行、谁能与谁并行、下游能看见到哪个时间点。对照 `scheduler_test.go` 的 `TestExecuteTaskWithLock` 可以验证隔离视图的实际效果：它同时提交集群读、库读、库写与集群写四类任务，靠 `KeyLock` 的读写互斥把总耗时推向约 6 秒以上。

## 怎么实现的

### 构造：容量与堆的初始化

`newScheduler` 用 `ctx` 派生可取消子上下文，建容量 `1024*10` 的 `taskChan`，用 `typeutil.NewObjectArrayBasedMinimumHeap[task, Timestamp](taskArr, GetTaskHeapOrder)` 建堆（排序键 `GetTaskHeapOrder(t)` 就是 `t.GetTs()`），并初始化三个 `lock.NewKeyLock[string]()` 填入 `lockMapping`。`newBaseTask` 的 `done` 通道容量为 1，所以 `NotifyDone` 永不会阻塞。

### Start 与 Stop：两个后台循环

`Start` 启动两个 goroutine。`taskLoop` 是 `select { case <-ctx.Done(): return; case task := <-taskChan: s.execute(task) }`——串行路径的任务由此消费。`syncTsLoop` 用 `Params.ProxyCfg.TimeTickInterval`（默认 200ms）做 ticker，每次调用 `updateLatestTsoAsMinDdlTs`：构造一个 nil `core` 的 `baseTask` 丢进 `AddTask`——这个空任务的作用是拿到一个比所有在队任务都新的 TSO，从而让 `setMinDdlTs` 在它完成后把水位推进到最新值。`Stop` 调 `cancel` 后 `wg.Wait`，等待两个循环退出。

### 锁定路径的细节

`executeTaskWithLock` 的 nil 分支先 `setID`（不经 `s.lock`），再在 `s.lock` 内 `setTs` 后执行。非 nil 分支用 `taskLock := s.lockMapping[lockerKey.Level()]` 取锁，`IsWLock()` 为真则 `Lock`，否则 `RLock`，defer 对应释放，然后 `return s.executeTaskWithLock(task, lockerKey.Next())`。注意读锁多个任务可以并行；而写锁是排他的。一个任务若给出 `NewLockerKeyChain(NewClusterLockerKey(false), NewDatabaseLockerKey("test", false))`，就按集群读、库读两层取锁。

### 串行通道路径的细节

`AddTask` 的 else 分支：`s.lock.Lock()` 后 `setID`、`setTs`、`enqueue`，再解锁。`enqueue` 只是 `s.taskChan <- task`。由于 `taskLoop` 只有一个消费者，通道路径上的任务严格按入队顺序一个接一个执行；容量 10240 意味着积压超过这个数时 `AddTask` 会阻塞（在锁外阻塞于发送，但发送在锁内——实际上阻塞会连同 `s.lock` 一起持有）。

### syncTsLoop 注入的空任务

`syncTsLoop` 的 `updateLatestTsoAsMinDdlTs` 每次造一个 `newBaseTask(context.Background(), nil)`。它的 `Prepare`/`Execute` 是 `baseTask` 的默认空实现，因此能极快完成；但它的时间戳是当下最新 TSO，会排在堆顶。`setMinDdlTs` 从最小堆里不断弹出已完成的堆顶，只要它还比队列里未完成任务新，就会停在那个未完成的堆顶——这正是「最小未完成时间戳」。

### setMinDdlTs 的推进与单调性

`s.setMinDdlTs()` 在 `s.lock` 下循环：`for s.taskHeap.Len() > 0 && s.taskHeap.Peek().IsFinished()` 就 `Pop` 并 `minDdlTs.Store(t.GetTs())`。于是水位单调不减——堆按时间戳升序，弹出的都是已完成，写入的是递增序列。

### 失败、上下文与水位的关系

`execute` 里无论 `Prepare` 失败还是 `Execute` 返回 err，都先 `NotifyDone(err)`（写入 done 通道并置 `isFinished = true`）再 return；`defer setMinDdlTs` 仍在返回时执行。因此失败的任务同样会被视为已完成，不再阻塞水位的增长。业务方若需要「失败即整体失败」，应在 `Execute` 内处理好并传播。

### rootcoord 如何装配与消费调度器

`initInternal` 里先 `initIDAllocator`、`initTSOAllocator`、`initMetaTable`，再 `c.scheduler = newScheduler(...)`；`startInternal` 调 `scheduler.Start()`。`startServerLoop` 启动 `startTimeTickLoop`，它每 `TimeTickInterval` 调 `sendMinDdlTsAsTt()`：取两者较小值，为 0（启动中）或 Max 时跳过，否则 `sendTimeTick(minDdlTs, "timetick loop")` 构造 `ChannelTimeTickMsg` 交给 `chanTimeTick.updateTimeTick`。

### 与 ddlTsLockManager 的双水位合成

`ddlTsLockManager` 是另一条「读水位」通道，为需要锁住 TS 的后台 DDL 准备。`GetMinDdlTs` 在 `inProgressCnt > 0` 时返回 `lastTs`（不分配新值），否则在锁内分配一个 TSO 并写 `lastTs`。`AddRefCnt`、`Lock`、`Unlock`、`UpdateLastTs` 供持有者维护进度。RootCoord 的 `sendMinDdlTsAsTt` 取两路最小，所以任何一路落后，都会拖住对外广播的 DDL 水位。

### 哪些请求真的进这个调度器

`CreateCollection`、`DropCollection`、`DropDatabase`、`AlterCollection*`、`CreatePartition` 等方法**不经过** `scheduler.AddTask`：它们直接调 `broadcastCreateCollectionV1`、`broadcastDropCollectionV1`、`broadcastDropDatabaseV1` 等，把消息写到 streaming WAL 并在 ack 回调里推进（这些方法内部用自己的锁管理器）。真正走 `scheduler.AddTask` 的是读类任务：`listDatabaseTask`、`hasCollectionTask`、`describeCollectionTask`、`showCollectionTask`、`hasPartitionTask`、`showPartitionTask`、`describeDBTask` 等，以及定时注入的空 `baseTask`。所以「队列」当前主要约束的是 RootCoord 的读类 DDL 查询任务，而不是建删改广播本身——后者由各自的广播路径串行。

### 锁键链的构造与读写语义

实际业务怎么拿到带锁的任务，看 `scheduler_test.go` 里的 `TestExecuteTaskWithLock` 最直观：它用 `NewLockerKeyChain(NewClusterLockerKey(false), NewDatabaseLockerKey("test", false))` 构造「集群读 + 库读」；再用 `NewClusterLockerKey(false)` 与 `NewDatabaseLockerKey("test", true)` 构造「集群读 + 库写」；最后用 `NewClusterLockerKey(true)` 单层集群写锁。`rw=true` 的层用 `Lock` 排他，`false` 用 `RLock` 共享。`NewLockerKeyChain` 会校验层次单调：首项必须是 `ClusterLock` 且层级依次变深，否则打印告警并返回 nil（从而退化为不加锁）。

`baseTask.GetLockerKey()` 返回 nil，所以普通任务在默认配置下走 `executeTaskWithLock` 的 nil 分支：直接 `execute`，不被任何锁保护，不同任务可以并行。只有覆写了 `GetLockerKey` 返回 `taskLockerKey` 链的任务，才会被分到对应层级的 `KeyLock` 上。读写由 `rw bool` 控制：`rw=true` 用 `Lock`（排他），`false` 用 `RLock`（共享）。

## 一次操作里数据怎么变

以一条 `HasCollection` 请求为例。**入队前**：`scheduler` 的 `taskChan` 空、`taskHeap` 空、`minDdlTs` 为上一轮值。请求进 `Core.HasCollection`，构造 `hasCollectionTask{baseTask: newBaseTask(ctx, c), Req: in, Rsp: ...}`，调 `scheduler.AddTask`。

**取号**：默认 `UseLockScheduler=true` 且 `GetLockerKey()` 为 nil，走 `executeTaskWithLock` 的 nil 分支：`idAllocator.AllocOne()` 得 ID，`s.lock` 内 `tsoAllocator.GenerateTSO(1)` 得 TS，`taskHeap.Push(t)`，`s.execute(t)`。

**执行**：`SetInQueueDuration` 记排队耗时；`Prepare(ctx)`——`hasCollectionTask` 的 Prepare 是空的；`Execute(ctx)` 查 `t.meta.HasCollection` 填 `t.Rsp`，返回 err 或 nil；`NotifyDone(err)` 往 `done` 写值并置 `isFinished`。此时 `defer setMinDdlTs` 运行：堆顶若正是这个已完成任务就弹出并写 `minDdlTs`；若堆顶是更早未完成的，则不动。

**返回**：`Core.HasCollection` 在 `WaitToFinish` 上取到结果后把 `t.Rsp` 返回。**通道路径（UseLockScheduler=false）**：`AddTask` 在 `s.lock` 内完成取 ID、取 TS、堆 push、`taskChan <- t`；`taskLoop` 取出它并 `execute`；其余相同。

**失败时的轨迹**：若 `Prepare` 就返回错误（比如参数不合法），`Execute` 根本不会被调用，`NotifyDone(err)` 直接把 err 送进 `done` 通道，调用方 `WaitToFinish` 取到它，最终 `Core` 把它折成状态响应。若错误出在 `Execute` 内的元数据读取，也是同样的去向。两种情况下 `t.Rsp` 都不会被写入有意义的结果，但 `isFinished` 都会变为 true，水位都会照常被推动。这正是调度器「失败即完成」的处理方式。

**再补一个汇聚点**：`timetickSync.updateTimeTick` 收到这条 `ChannelTimeTickMsg` 后，把它记到 `sess2ChanTsMap[ddlSourceID]`（`ddlSourceID = -1`）。等所有活跃 proxy 会话都报了本窗口的时间戳，`sendToChannel` 才把这一轮快照送进 `sendChan`；`startWatch` 对每个物理渠道取所有会话（含 DDL 源）中的最小 TS，`sendTimeTickToChannel` 把该最小值包成 `TimeTickMsg` 广播到 DMA 渠道，并写进 `syncedTtHistogram`。因此一个 DDL 任务滞留在 `scheduler` 里，不只是它自己的水位不涨，还会让整个渠道的时间戳广播停在它之前的时间戳上——这正是「等所有节点都看见变更」的实现方式。

### 一条 DDL 请求的完整往返轨迹

下面按任务对象 `t` 的三个字段（`ctx`、`done` 通道、`isFinished`）追踪：请求进来时 `isFinished=false`、`done` 为空；进入 `execute` 后 `SetInQueueDuration` 把创建至今的耗时存到 `queueDur`；`Execute` 里写回响应对象 `t.Rsp`（以 `hasCollectionTask` 为例，写入 `Has` 布尔值）；`NotifyDone(err)` 把 err 写进 `done` 并置 `isFinished=true`；`defer setMinDdlTs` 在堆上弹出已完成项并更新 `minDdlTs`；回到 `Core` 的 `WaitToFinish()` 拿到 err，响应对象里的 `t.Rsp` 已经成为可返回的最终结果。

**水位外送**：`startTimeTickLoop` 每 200ms 调 `sendMinDdlTsAsTt`，读 `minDdlTs` 并 `sendTimeTick` 给 `chanTimeTick.updateTimeTick`；`timetickSync` 按派生出来的最小 DDL 时间戳给 DML 渠道打点。

<figure class="wiki-viz" data-viz="milvus-ddls-drop-trace" data-kind="trace-path" data-title="删集合请求从广播到墓碑确认的全程轨迹"></figure>

## 关键取舍

**锁粒度按集合分层，而不是一把全局锁。** 不同集合的读写互不阻塞，只有同集合写、同库写、同集群写才排队；代价是一个任务必须声明自己的 `LockerKey` 链，写错层级或漏了上层锁就会破坏隔离。这是性能与正确性的权衡。

**两条路径并存，默认锁调度。** `UseLockScheduler=true` 用分层读写锁保证同集合串行、其他并行；关掉则退化到单通道 `taskLoop` 全局串行、更简单但吞吐低。参数可热刷新，运行期切换会让新任务改变路径，已在执行中的不受影响。

**堆只做水位，不做调度。** 好处是 `minDdlTs` 的推进只取决于「最小未完成时间戳」，逻辑清晰；坏处是名字与用途有落差——`taskHeap` 看起来像优先队列，实际不决定执行顺序，读者容易误以为任务是按时间戳先后执行的。

**失败也推进水位。** `execute` 无论成败都 `NotifyDone` 并把任务标记完成，水位随之被推过。好处是失败任务不会永远卡住水位；代价是保守的「等最慢那个」在这里变成「失败即放行」，调用方需自己处理失败语义。

**无锁的读类任务与加锁的后台 DDL 共用同一个调度器。** 简化了装配；但读类任务并不经过任何锁（`baseTask.GetLockerKey()` 是 nil），所以同一集合的读与后台带锁 DDL 之间的隔离要由别的机制保证。

## 边界与常见误解

**误解一：建集合、删集合都经这个队列。** 不。`CreateCollection`、`DropCollection`、`DropDatabase`、`AlterCollection*`、`CreatePartition`、`DropPartition` 等直接走 `broadcast*` 与 streaming WAL ack 回调，不经 `scheduler.AddTask`；经它的是 `ListDatabases`、`HasCollection`、`DescribeCollection`、`ShowCollections`、`HasPartition`、`ShowPartitions`、`DescribeDatabase` 这些读类任务。

**误解二：`taskHeap` 决定谁先执行。** 堆只被 `Push` 和 `setMinDdlTs` 的 `Pop` 使用；`taskLoop` 从 `taskChan` 取任务。执行顺序由锁与否、入队先后决定，不由堆顶顺序决定。

**误解三：所有任务都按集合加锁。** 只有 `GetLockerKey()` 返回非 nil 的任务才会加锁；`baseTask` 默认返回 nil，走直接执行。读类任务正因为是 nil，在默认配置下也是直接执行而非经 `taskLoop`。

**误解四：任务失败会卡住水位。** 不会。失败同样触发 `NotifyDone(err)` 并置 `isFinished=true`，`setMinDdlTs` 照常推进。等待方通过 `WaitToFinish()` 拿到 err 得知失败。

**误解五：`syncTsLoop` 只是心跳。** 它不仅定时检查，还真往堆里注入一个最新 TSO 的空任务，使水位在队列清空后能一路追到最新时间。

**误解六：锁调度一定会让同一集合的所有 DDL 排成一列。** 队列里只有声明了 `LockerKey` 的任务才进锁；读类任务默认不带锁键，因此彼此并发。同一集合的写互斥只对带同键写锁的任务成立。建删改广播本身走 streaming 广播，不靠这里的集合锁互斥，广播冲突由另一层的 `startBroadcastWithCollectionLock` 处理。

**误解七：`minDdlTs` 等于当前 TSO。** 它是堆顶未完成任务之前那一段已完成任务的最大 Ts；只要队列里有更早的任务尚未完成，它就不会超过那个任务。若队列清空，`syncTsLoop` 注入的空任务会推动它追上最新 TSO。

## 源码落点

| 文件 | 符号 | 作用 |
|---|---|---|
| `internal/rootcoord/scheduler.go` | `scheduler` / `newScheduler` | 通道、最小堆、三级锁与映射 |
| `internal/rootcoord/scheduler.go` | `AddTask` / `executeTaskWithLock` | 两条调度路径与锁的递归取得 |
| `internal/rootcoord/scheduler.go` | `taskLoop` / `execute` / `NotifyDone` | 通道消费、执行骨架与完成通知 |
| `internal/rootcoord/scheduler.go` | `syncTsLoop` / `updateLatestTsoAsMinDdlTs` | 定时注入最新 TSO 的空任务 |
| `internal/rootcoord/scheduler.go` | `setMinDdlTs` / `GetMinDdlTs` | 基于堆的最小未完成水位 |
| `internal/rootcoord/task.go` | `task` / `baseTask` / `New*LockerKey` | 任务接口、内嵌实现与锁键链 |
| `internal/rootcoord/root_coord.go` | `initInternal` / `startServerLoop` | 调度器创建与后台循环启动 |
| `internal/rootcoord/root_coord.go` | `sendMinDdlTsAsTt` / `sendTimeTick` | 两路水位取最小后广播 |
| `internal/rootcoord/ddl_ts_lock_manager.go` | `ddlTsLockManager` / `GetMinDdlTs` | 另一条带引用计数与最后时间戳的水位通道 |
| `internal/rootcoord/ddl_callbacks_drop_collection.go` | `dropCollectionV1AckCallback` | 删集广播 ack 后的清理与墓碑注册 |
| `internal/rootcoord/ddl_callbacks_drop_database.go` | `broadcastDropDatabaseV1` | 删库的广播入口 |
| `internal/rootcoord/create_collection_task.go` | `createCollectionTask` | 建集合任务的 Prepare/Execute |
| `pkg/util/paramtable/component_param.go` | `UseLockScheduler` / `TimeTickInterval` | 调度开关（默认 true）与 tick 间隔（默认 200ms） |

## 参考

- [Milvus 源码：rootcoord/scheduler.go](https://github.com/milvus-io/milvus/blob/master/internal/rootcoord/scheduler.go)
- [Milvus 源码：rootcoord/task.go](https://github.com/milvus-io/milvus/blob/master/internal/rootcoord/task.go)
- [Milvus 源码：rootcoord/ddl_ts_lock_manager.go](https://github.com/milvus-io/milvus/blob/master/internal/rootcoord/ddl_ts_lock_manager.go)
- [Milvus 源码：rootcoord/ddl_callbacks_drop_collection.go](https://github.com/milvus-io/milvus/blob/master/internal/rootcoord/ddl_callbacks_drop_collection.go)
- [Milvus 源码：rootcoord/scheduler_test.go](https://github.com/milvus-io/milvus/blob/master/internal/rootcoord/scheduler_test.go)

## 与主核 / AI 的关系

- **锁分层排队的通用形态**：把「同一对象的变更串行」做成锁层级（集群 → 库 → 集合），粒度逐级收敛、互不相关对象并行；主核的 DDL/元数据锁也可照此分解，避免全局互斥。
- **水位与调度分离**：`taskHeap` 只回答「尚未完成的最小时间戳是多少」，执行顺序另由锁或通道决定。给元数据变更做时间点一致读时，二者分开更易验证。
- **失败即完成**：失败不阻塞水位推进，这是可用性取舍；对需要强一致的元数据路径，要在 `Execute` 中显式回滚或补偿，而不能依赖水位停住来阻止后续操作。

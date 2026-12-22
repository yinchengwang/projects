---
project: weaviate
feature: queue-scheduler-partitioning
title: 队列调度器 Scheduler：键分区、同型组批与跨类并行
page_type: feature
schema_version: 2
refs:
  - path: adapters/repos/db/queue/scheduler.go
    symbols: [Scheduler, SchedulerOptions, NewScheduler, Start, runScheduler, schedule, scheduleQueues, dispatchQueue, sendToAvailableWorker, compressTasks, queueState, RetryAfter, Retrying, RetryInterval, ScheduleInterval, Workers, WaitAll, PauseQueue, RegisterQueue, activeTasks, triggerSchedule]
  - path: adapters/repos/db/queue/worker.go
    symbols: [Worker, NewWorker, Run, do, isPermanent]
  - path: adapters/repos/db/queue/task.go
    symbols: [Task, TaskGrouper, Batch, Done, Cancel]
  - path: adapters/repos/db/vector_index_queue.go
    symbols: [Task, TaskGroup, NewGroup, Execute]
  - path: adapters/repos/db/queue/queue.go
    symbols: [DiskQueue, DequeueBatch, OnBatchProcessed]
  - path: adapters/repos/db/repo.go
    symbols: [Config]
  - path: adapters/repos/db/async_replication_scheduler.go
    symbols: [defaultAsyncReplicationSchedulerWorkers, AsyncReplicationScheduler]
---

# 队列调度器 Scheduler：键分区、同型组批与跨类并行

## 先讲个场景

一个分片正在异步维护向量索引，另一个分片在整理后台任务，节点里还可能有异步复制的工作。假设今天排进来了几百条针对同一个对象编号的增删任务，每条都单独做一次索引调用，索引内部会为锁、内存分配和刷盘反复付出代价；假设同一个对象的老删除和新插入分别落到两个线程又同时开工，两条任务就可能互相交换先后顺序；再假设某个队列表项解码一直失败，同时它还占着唯一的调度入口，那么旁边正常的队列也会跟着停摆。`Scheduler` 要解决的是任务拿到线程以后怎样分工，而不是怎样把数据从网络搬到节点的入口处。队列负责把待办记录持久化并交出一批工作，调度器负责把这一批切成有序保障的槽、压缩同类调用，再送给能接活的线程。

这里尤其要把“分类”说准确：队列可以被命名成向量队列、几何队列或后台维护队列，它们共享的是调度器资源，但调度器没有一套高优先级先跑、低优先级只能排队的规则；主调度器也没有固定一半线程做向量、一半线程做倒排。这里的核心结构是按任务键落入槽位，随后把该槽的连续同操作任务合成一组，交由任意一个有空余的执行线程运行。并发能力来自可准备多份槽工作，同时只能有一个正在运行的任务组占住某个队列的下一批资格。

<figure class="wiki-viz" data-viz="weaviate-sched-partition-groups" data-kind="collection-state" data-title="一个队列入队批按键落槽，再按连续操作分组"></figure>

## 一句话职责

`Scheduler` 轮询多个 `Queue`，对没有正在执行工作的队列调用 `DequeueBatch`；按 `Task.Key()` 选择槽位，以 `compressTasks` 把相邻同类 `Op()` 合成可执行的 `TaskGroup`，向任一空闲 worker 通道交付槽批次。它还在自己与队列两级追踪在飞工作、管理重试冷却和暂停，并确保失败槽不会提前宣告整批完成。

## 机制是什么

### 入站是队列，不是优先级队列

`RegisterQueue` 把 `Queue` 的 ID 映射到 `queueState`，没有带数字优先级的注册入口。`scheduleQueues` 收集这个映射里的 ID 后遍历。`schedule()` 在 tick 后反复调用它，只要这一遍有实际去重的任务就继续扫。Go 的 map 遍历不保证 ID 的顺序，因此不能靠队列名称或注册次序推出某种服务等级。另有一个 `Schedule` 请求通道，由 `runScheduler` 处理；连续触发可能合并，或者因为已有待处理请求而直接跳过。这里的调度单位是队列，而不是每条 `Task` 一个等待队列项。

### 让同一键的槽内顺序落在同一批

`dispatchQueue` 先从队列取一批，然后建 `Workers` 个切片。对每个任务执行 `t.Key() % uint64(s.Workers)`，按余数追加。`Task.Key` 的源码注释称为用于影响分区的 hash；具体实现不强制所有实现先做哈希，这里是模 `Workers`，而向量队列的 `Task.Key()` 返回对象内编号。同一个有效键在同一批内一定落入同一槽。组批也只在单槽内进行，所以不会把不同键的增删混成一个无序数组。不同 worker 并发跑不同槽时，彼此之间没有全局任务序号屏障；这一批的“同键有序”与“跨键按入队顺序完成”是两件事。

### 相邻同类任务变成一个工作单位

`compressTasks` 检查该槽第一个任务是否实现 `TaskGrouper`。如果没实现就原样返回；实现时按遍历顺序保留第一个 `cur` 操作码，连续相同 `Op()` 的任务先攒起来，遇到变化就调用 `NewGroup` 封组。`TaskGroup` 仍然占据原先的一段连续位置。向量队列中 `Task.NewGroup` 把每个任务的编号和向量收集起来，`TaskGroup.Execute` 按操作码调用 `AddBatch`、`AddMultiBatch` 或 `Delete` 等批量方法。于是一次索引调用的成本可摊到一组记录，代价是不同操作类型仍然要分别封组，不会为了压缩而跨过删除重排插入。

### 并发而不是按通道一队一池

每个 `Worker` 都拥有一个无缓冲 `chan *Batch`，唯一接收者在自己的 `Run` 中阻塞等待。`dispatchQueue` 对每个非空分区构造 `Batch`，交给 `sendToAvailableWorker` 依次尝试各通道的非阻塞 send，碰到能收的就交出。若所有通道当前都在接活或发活，循环 100ms 后重探，直到调度器或队列上下文结束。分区序号并不锁定某个 worker；同一个索引可能被不同 worker 处理，同一个 worker 也能跨队列、跨索引工作。这既不是每个索引独占的一份连接池，也不是向量索引与倒排索引各自有独立配额。

### 一个队列有意只准备一批在飞

`activeTasks` 同时有调度器全局和队列各自的一份计数。调度器决定发一个队列前，若队列已经有活跃任务就跳过；拿到资格以后另有 `scheduled` 标记，避免并发触发重复取出同一批。`Wait` 先等 scheduled 归零，再等该队列 activeTasks 归零。给每个要交付的非空槽都先记入全局与队列计数，槽的全部批次轮回调之后才释放。这样可以凭计数判断一个分片或队列真正闲下来，但也不会让同一单线程持久队列里的多个文件被提前并发消费。预算不是“空线程多就继续多拿”；真正允许多队列率先后占用并发槽的是这些相互独立的队列。

## 数据结构长什么样

### Scheduler 拥有共享资源，queueState 拥有本地状态

`Scheduler` 内嵌 `SchedulerOptions`，另有受 `queues` 的互斥锁保护的 `m map[string]*queueState`。`ctx`、`cancelFn` 支撑所有 worker 和调度循环的停止，`activeTasks *common.SharedGauge` 是跨队列的计数器，`wg` 在关闭时跟踪启动的 goroutine，`chans []chan *Batch` 保存 worker 的收件通道，`triggerSchedule` 用于把工作释放的通知交给 `runScheduler`。`closeOnce` 与 `closeLock` 分别管回调恰好触发一次与并发关闭。调度器并没有一个保存 `Task` 的队列；任务留在各自 `DiskQueue` 的 chunk 里，通过 `DequeueBatch` 变成一批内存 `Batch`。

`queueState` 由 `newQueueState` 生成：`q Queue` 是队列表接口，`paused` 表示暂停，`retryAfter time.Time` 是下一次允许尝试的时间，`scheduled` 与 `activeTasks` 都是一份独立的 `*common.SharedGauge`。每个状态还持有从调度器上下文派生的 `ctx` 和 `cancelFn`。取消一个注册队列时先暂停并取消它的上下文，再异步等该队列任务收尾，才从表里移除。这里“有暂停标记”与“分片状态已经空闲”不同：`IsQueueIdle` 同时看暂停、没有 scheduled 和活跃任务为零。`PauseQueue` 只是阻止下一次领取，不收回已经交付的工作；提交任务的写路径不是这里被拦截的对象。

### SchedulerOptions：可调的节奏与静态数量

`SchedulerOptions` 的字段包括 `Logger`、`Workers`、`ScheduleInterval`、`RetryInterval`、`OnClose` 和可选的 `Metrics`。`NewScheduler` 遇到 `Workers <= 0` 使用 `max(1, runtime.GOMAXPROCS(0)-1)`；正的间隔直接采用否则从环境变量读。`ScheduleInterval` 默认 `time.Second`，可被 `QUEUE_SCHEDULER_INTERVAL` 覆盖；`RetryInterval` 默认 `5*time.Second`，可由 `QUEUE_RETRY_INTERVAL` 覆盖。`intervalFromEnv` 对解析失败或非正值告警并回退默认。`Start` 才创建 `Workers` 个 worker 和执行通道；数已在调度器内部保存成切片的长度和被用来求余，源码没有调整这个数量的接口。数据库构造 `repo.go` 的配置传入日志与指标，未显式传正数的数量与间隔，因而可走默认值。异步意味着有处配置名叫 workers 并不等于改了这张表。

### 任务、分组和批回调的结构

`task.go` 的 `Task` 接口暴露 `Op`、`Key` 和 `Execute`；`Op` 为 `uint8`，`Key` 为 `uint64`。可选 `TaskGrouper` 的 `NewGroup` 签名接收操作码和若干 `Task`，返回一个仍然是 `Task` 的单位。原批 `Batch` 持 `Tasks []Task`、`Ctx context.Context`、`OnDone`、`OnCanceled` 和一个 `once sync.Once`。`Done` 用 `once.Do` 保护成功回调，`Cancel` 直接转给 `OnCanceled`。实际送到 worker 的不是这个原批本身，而是调度器新包的一批：它的 `Tasks` 是某个槽压缩后的切片，`Ctx` 是该队列的上下文，`OnDone`/`OnCanceled` 除了计数还通过闭包回调原批的聚合判定。

### 组批的最小示意

假定一批有四个向量任务，操作依次为两次插入、一次删除、一次插入，三个 worker 槽的 Worker 编号为 0、1、2。设键依次为 0、3、3、0，对 3 取余得到槽号 0、0、0、0。取完整个分区后，这一槽只看成一个序列：插入键 0、插入键 3、删除键 3、插入键 0。压缩后得到插入组（键 0、3）、删除组（键 3）、插入组（键 0）。第二组与第一组虽然都插对象，却被中间的删除隔开，不做跨组合并。如果原始键的余数依次是 0、1、1、0，压缩则发生在各槽，槽 0 得到两次插入，槽 1 得到插入与删除两个组。该例展示结构处理，不是性能实测；真实任务的键与操作码由调用方决定。

<figure class="wiki-viz" data-viz="weaviate-sched-worker-dispatch-flow" data-kind="flow-chart" data-title="从一次 tick 到多 worker 执行的分叉"></figure>

## 怎么实现的

### 入口与 tick：为什么一个 tick 不是恰好扫一遍

`runScheduler` 建 `time.NewTicker`，等待计时器或 `triggerCh`。计时器到了调 `schedule()`，它会循环跑 `scheduleQueues()`，直到那一遍没有安排任何任务或者上下文结束了；手动触发则直接调用一次 `scheduleQueues()` 并关闭请求方的完成通道。这个差别意味着队列处理完时，worker 的收尾能够唤醒调度端，而不用等到下一个整秒的 tick。但也不代表无界抢占：被调度端自己用 `dispatchQueue` 交付的批尚未结束前，该队列仍有活跃计数。全部槽的 release 完成以后，触发才让继续安排成为可能。

### 队列一超时，别的队列不跟着忍

`dispatchQueue` 开头 `defer recover()`。它先判断该队列上下文有没有取消；再去 `DequeueBatch`，拿到空批次或零任务直接返回。如果取批、解码、压缩或发送中出现 panic，这里记录堆栈后把它转成返回错误，而不是让共享调度 goroutine 退出。调度循环接受到错误就用该队列的 `RetryInterval` 冷却，之后继续考察别的队列。这条处理路径保护的是调度循环本身，并不承诺已经发出去、在 worker 中失败的任务会立即中断。worker `do` 也有独立的 `recover()`，出错时走取消，确保一个坏工作单位不会让执行 goroutine 消失。

### 「跳过」与「领走」是两个不同动作

`scheduleQueues` 的考察顺序把权限判断集中在 `MarkAsScheduled`。它在队列锁下读暂停标志，暂停则返回 false，未暂停才增加 `scheduled` 标记；所以与 `PauseQueue` 的写锁互斥，不能同时读到旧状态后抢入新批。通过以后才调用可选的 `BeforeScheduleHook`，hook 返回跳过会撤销标记；再看 `q.q.Size() == 0` 也撤销标记。其中 `q.q.Size()` 与 `DequeueBatch` 可能受当前空队列的封块策略影响，大小为零不一定意味着没有任何磁盘工作，实际能否得到批仍要看接口返回。收到批后不立刻放掉队列资格，直到 dispatch 把任务发出去并把调度标记减回，该批的 `activeTasks` 还保留着。调度标记和活跃标记分别回答“正在选它”与“它的任务尚未收尾”两个问题。

### 失败的传播：发批、执行和收尾各有边界

调度器不知道具体任务如何执行，但保证成功回调只有在所有已安排的非空槽都成功之后才发生。发送中如果某个通道因上下文取消而返回，源码会对该槽和后续未送出的非空槽调用 `complete(false)`，上面已经送出的那些槽还会分别回报，只有全部回报才结束原批。取消和成功同时出现会被 `failed` 记住；一个槽先成功不能宣布全批完工。这里没有固定长短的累计次数退避公式；冷却由 `RetryAfter` 设置下一次允许时间，之后仍按扫描节奏重试。真正刷盘失败到保留 chunk 的路径，在 `DiskQueue` 的完成回调中处理，不能把这里的每槽执行成功等同于持久化确认。另外，`vector_index_queue.go` 的 `OnBatchProcessed` 若 `Flush` 返回错误，会自行 `retryLater`，并不自动翻转一个已经成功的执行结果。

### 收件、激活和移交通道：发送成功和代码执行并非同一个瞬间

给某个槽做封装时，调度器先增加自己的 `activeTasks` 与该队列的 `activeTasks`，再通过 `wb.OnDone` 或 `wb.OnCanceled` 执行对应聚合与释放。执行者 `Worker` 发回 `Done` 或 `Cancel` 时，聚合计数递减；最后一个槽回来才比较 `failed`。如果成功，原批 `batch.Done` 让持久的队列表去做自己的完成动作；如果失败，先将原批取消，再由队列层决定重放。释放闭包先减队列与全局计数，只要该队列归零就调用 `triggerSchedule`。调度器的通知通道容量为 1，`triggerSchedule` 不会无限积压；若通道恰好有接收压力就直接放行当前触发。当所有 `Workers` 个通道都暂时无人持有的空档，`sendToAvailableWorker` 不分配额外 goroutine 去囤积槽，而是短等重试。这是一段确定的交付等待，线程忙碌会限制同时交付多少批，但不会把“所有线程都忙”自动翻译成“改去跑更高优先级的任务”。

### 从任务组到具体索引：批量路径保留了操作语义

组批单位交给 `Worker.do`，它遍历槽内的 `t.Execute(batch.Ctx)`。如果索引有一个调用传回 recoverable 错误，worker 会退出本槽循环，以错误结束批次；若错误归为 permanent，就收集日志并继续其他任务，最终仍返回成功。`isPermanent` 的判据是非 transient、非 `context.Canceled` 且非 `context.DeadlineExceeded`，也就是说一般可恢复错误和超时不是“一次就扔掉”的语义。对于向量 `TaskGroup`，一批插入调用 `idx.AddBatch`，多向量插入调用 `AddMultiBatch`，删除与多向量删除分别调用对应接口。虽然被批量执行，它们仍然占一个调度单位，不是每个输入记录各占一个 worker。`activeTasks` 默认按非空组批的交付计数，与 `TasksProcessed` 收到的原始去重任务计数用途不同，源码也没有在这里强制公平配额。

### 暂停的边界与恢复后去向

`PauseQueue` 设置 `queueState.paused`，`ResumeQueue` 清掉它；`IsQueueIdle` 用暂停加两个计数判定是注释声明的前置条件。等待全部任务后的安全移除在 `UnregisterQueue` 的流程中体现：暂停，队列上下文取消，等 scheduled 与 activeTasks，删注册表项。`Queue` 接口暂停本身另有协调保护，因而调用者不应把 `PauseQueue` 当成会瞬时停止已经进入 worker 的索引写入的屏障。关闭调度器时 `Close` 取消调度根上下文，等待全局活跃任务及调度启动的 `wg`，再关闭各收件通道并触发唯一的 `OnClose`；同一个 API 在多次关闭下也有保护。这使长任务、排队和去注册在关停时能区分“不再接新批”与“在飞已经收尾”。

## 一次操作里数据怎么变

下面按一次真实的调度往返看，不把异步复制调度器的时间线混进来。先在分片磁盘队列里有一块待读任务，调度器的计时到了，`ScheduleInterval` 后调用 `schedule`，收集队列 ID 并找到目标。目标没有活跃任务、没有调度标记，也不在冷却里，`MarkAsScheduled` 记下一份在飞领取。队列 `DequeueBatch` 返回若干 `Task`；这时磁盘上的待办记录仍等自己的完成规则，尚未因为 worker 启动而被删除。

调度器建 `Workers` 个槽，根据每个键取余放入一个槽；例如键 0、3、3、0 在三个槽中全落 0。槽序列两次插入、一次删除、一次插入压成三个组。调度器先把非空分区数量记为 `pending=3`，然后分别封装这三组到 `Batch`，向 `activeTasks` 的两个计数记入三份执行。空闲 worker 的通道收到第一组，哪些通道先接与槽位编号无必然关系；另两组待其它空闲通道。原批的成功/取消回调在一个闭包之外共享 `pending` 和 `failed`，所以一组结束早于其余两组时，不会把原批提前完成。

每个 worker 执行自己的组。成功则回调 `complete(true)` 并计数减一，失败则回调 `complete(false)` 并同样计数减一。最后一个槽决定全批，一有失败就取消原批、设置该队列 `RetryAfter`；全成功才发 `Done`。如果取消装在任务出错或 panic 后，队列层会清理自己的回调状态，而不是把这个坏槽留到永远占着资源。当某个队列计数归零时，`triggerSchedule` 通知下一次扫描；下一轮可以再次准备同一队列的新批。同时另一个已注册队列可能一直有线程可接，因为共享计数总量不是每个队列各自必须零才轮到别人。

回到数据状态：释放闭包先递减该队列的 `activeTasks`，归零时调用 `triggerSchedule`，这里不是预先清空整个磁盘 chunk；随后原批的成功回调进入持久队列，让它确认刷盘等收尾并决定封块还是留存。失败分两条线：执行层的错误可让调度器把原批取消并延迟该队列下一轮，而 `OnBatchProcessed` 的刷盘错误还能让块保留以等待回放。内存中队列资格从 scheduled 回到零，与队列层完全清掉一个 chunk、磁盘文件真正删除，是两个不同的确认点；采用这套调度逻辑时不能用 worker 返回的那一刻替代后者。

## 关键取舍

- **每个队列一份在飞工作，换有序和可回收**。少量 work 可切成多个槽并发执行，代价是一个队列表不利用多批同时推进，吞吐要靠多个机会与组内批量。
- **键的模运算保住单批内同键顺序，不定义跨键全局完成序**。它避免同对象增删同时落到不同槽，代价是不能据此宣称所有 CPU 线程都收到同一序号窗口。
- **连续操作压缩减少调用开销，保留序列边界**。插入—删除—插入不能整段并成一次插入调用，这是语义限制；不实现分组的任务直接按原槽执行。
- **共享 worker 而非读写独立池**。向量、几何等任务可以并行，某类负载仍可能把通道占满，调度器没有预留配额。
- **交付重试与执行转归分开**。通道未接活会读短等、队列发送失败退避；worker 内一般错误与永久错误处理不同，持久队列是否删块仍取决于它自己的回调。

## 边界与常见误解

- **不是优先级调度器。** 没有先限制高等级集合、再从低等级集合取任务的实现，也没有跨队列抢占；对“高优插队、低优让路”的题目表述，应按当前源码纠正为独立队列的机会预约和失败冷却。
- **不是按任务类别分池，更不是读写隔离。** 所有 `chans` 由同一个可接活逻辑挑出，任务操作码主要服务于组批。
- **这不是另一个异步复制 workers 配置。** `AsyncReplicationSchedulerWorkers` 属于复制照射器，不能拿来证明通用队列 `Scheduler.Workers` 可运行时伸缩。
- **不是每条任务保证恰好执行一次。** 可恢复错误、部分槽失败或完成阶段失败可能使批次重放，具体到磁盘写时，消费者必须按队列表与索引语义考虑重复。
- **暂停不是取消已经发出去的工作。** 标记阻止新的合格领取，正在执行的槽只能按它自己的上下文、索引和暂停协议收尾。
- **组批不是合并不同操作，也不是把全批当失败处理。** `Op` 不同就断开同类组。一个槽内若某个执行错误被判为 permanent，该任务记录错误后跳过，槽中的其它任务可以继续；遇到一般可恢复错误才结束该槽和执行批。所有槽都回归后，原批成功或取消由调度器汇总，不能把每个永久错都推成同一批重试。
- **归还线程不等价于整队空闲。** 某个槽完成只减两个 activeTasks 计数；原批仍在等待别槽。队列表要等完成回调清理自己的批次状态，下一轮读批才能按它的持久化规则推进。

## 源码落点

- `adapters/repos/db/queue/scheduler.go`：`Scheduler`、`scheduleQueues`、`dispatchQueue`、`compressTasks`、`sendToAvailableWorker` 与 `queueState`。
- `adapters/repos/db/queue/worker.go`：`Worker.Run`、失败的取消与 `isPermanent`。
- `adapters/repos/db/queue/task.go`：`Task`、`TaskGrouper`、`Batch.Done` 和 `Batch.Cancel`。
- `adapters/repos/db/vector_index_queue.go`：关键号、按操作码生成的组，以及执行时的批量索引调用。
- `adapters/repos/db/repo.go`：数据库主调度器的默认配置接入。

## 参考

- 源码 [队列调度器](https://github.com/weaviate/weaviate/blob/main/adapters/repos/db/queue/scheduler.go)
- 源码 [worker](https://github.com/weaviate/weaviate/blob/main/adapters/repos/db/queue/worker.go)
- 源码 [向量队列的任务分组](https://github.com/weaviate/weaviate/blob/main/adapters/repos/db/vector_index_queue.go)

## 与主核 / AI 的关系

给多模态内核加异步向量或属性索引时，可复用这套调度约束：持久队列掌握任务和重放，调度器只看可执行的单位；以业务键保序而不锁住所有对象，相邻同型写合成批量；让关停等到源队列与派生回调都收尾。若要为在线查询预留资源，应另设真正的配额或物理隔离，不把这份共享池误称为读写的天然隔离。这页可追到 f65 的队列持久记录交接给新池后的执行位置，二者分工是交出批次和消耗线程。

<figure class="wiki-viz" data-viz="weaviate-sched-interleave-timeline" data-kind="timeline-gantt" data-title="向量与后台任务由同一个池交错执行的例子"></figure>

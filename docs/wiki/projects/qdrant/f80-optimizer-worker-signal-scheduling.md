---
project: qdrant
feature: optimizer-worker-signal-scheduling
title: 优化调度：由谁触发，让哪张段“待优化”，什么时候真正开工
page_type: feature
schema_version: 2
refs:
  - path: lib/collection/src/update_workers/optimization_worker.rs
    symbols: [UpdateWorkers, optimization_worker_fn, process_optimization, launch_optimization, ensure_appendable_segment_with_capacity]
  - path: lib/collection/src/update_handler.rs
    symbols: [UpdateHandler, OptimizerSignal, run_workers, wait_workers_stops]
  - path: lib/collection/src/update_workers/update_worker.rs
    symbols: [UpdateWorkers, update_worker_fn, wait_for_deferred_points_ready]
  - path: lib/collection/src/shards/local_shard/updaters.rs
    symbols: [trigger_optimizers, on_optimizer_config_update]
  - path: lib/shard/src/optimizers/segment_optimizer.rs
    symbols: [OptimizationPlanner, plan_optimizations, plan, expected_segments_number]
  - path: lib/common/common/src/budget.rs
    symbols: [ResourceBudget, get_io_budget]
  - path: lib/common/common/src/cpu.rs
    symbols: [get_cpu_budget, run_with_low_priority]
  - path: lib/shard/src/tracker.rs
    symbols: [Tracker, TrackerLog, TrackerStatus]
  - path: lib/collection/src/update_workers/flush_workers.rs
    symbols: [UpdateWorkers, flush_worker_fn]
---

# 优化调度：由谁触发，让哪张段“待优化”，什么时候真正开工

## 先讲个场景

工程师写入一批点，想要后台将它们转成带索引的形态。他刚返回的是写入结果，不是索引建完的回执。在后台，一次触发带来的是“现在可以看看哪些段需要整理”：某张段足够大，另一张尚有未转为可读形态的延迟点，还有一张正被前一个优化任务使用。此时仅把标记放上去并不够：作业有并发上限，每项任务也要取得资源和建段交付权。

另一个常见念头是把优化理解为一个线程每隔固定秒数从段列表里挑一段，入队，再等任务做完。真实代码把**触发、选工作、启动和完成**拆开：写完或配置变更发信号，选工作由规划器只查看当时可用来源，启动时才决定资源与作业数允许哪些计划。因此有触发而无匹配计划，或计划已成但无开工名额，都是合法状态。

## 一句话职责

优化调度面负责唤醒后台检查、列出可整理的段批次、在每分片作业数和 IO 预算允许时启动独立优化任务，并在资源或状态变化后继续评估；它不定义怎样建图、怎样排序候选段。

## 机制是什么

### 信号驱动检查，而不是作业一提交就执行

写入成功后，更新线程向优化信号通道发送 `OptimizerSignal::Operation(op_num)`。配置重载后，本地分片用 `trigger_optimizers` 发送 `UpdateSignal::Nop`，交给更新线程再转送至优化线程。若更新端不挤出更多写入，它可以安静等信号；等待延迟点就绪的任务会另发重触发。

### 规划表是当前调度用的视图

`OptimizationPlanner` 的 `remaining` 除了是段号到段对象的映射，还有一项明确用途：前面一位优化器取过的候选，后面的优化器不能再取。`launch_optimization` 使用这次的规划结果，并在真正启动前检查作业上限和失败状态。两次快速触发只意味着再检查，不意味着生成两份持久任务或重复优化同一来源。

### 资源门与任务并发是两个约束

`ResourceBudget` 以许可控制 CPU、IO 共享供给；每分片另有 `max_optimization_threads`。`optimization_worker_fn` 先检查全局预算和本分片的运行句柄数，再由 `launch_optimization` 检查预算是否够、任务是否失败。即使真正线程数可以更大，启动端也不会为了填满并发而越过许可。

## 数据结构长什么样

- 磁盘与内存有两种不同身份。`SegmentId` 是 holder 中的索引；每次候选换段有目标 `new_segment_uuid`，来源另有代表其目录的 UUID。`TrackerSegmentInfo` 同时保留 `id`、`uuid` 与 `points_count`，因而从日志指向某个输入段不必只靠一个大段号。新建目标是尚未写完的 UUID；把它命名为一个文件，不是已经准备好给活动集合读取的成品。轨迹的 `progress_view` 由只写端更新、只读端观察，是可监控状态的引用共享。

- `UpdateHandler` 不是一张内存表，而是分片后台任务的连接点。它保存 `optimizers`、`optimizer_resource_budget`、`segments`、`optimization_handles: Arc<TokioMutex<Vec<StoppableTaskHandle<bool>>>>`、`max_optimization_threads`、`has_triggered_optimizers`、优化日志和 `prevent_unoptimized`。`run_workers` 分开生成更新、优化、刷盘循环；`flush_worker_fn` 还有独立的定时通道和 `flush_interval_sec`。
- `Stop` 与关闭通道都会结束 worker 主循环；收到停止前已经写好的普通计划和以后已经提交的停止，不是同一类持久变更。预算等待器是可选的后台子任务名柄：是否已经有活跃等待者只用于避免同时创建重复的通知任务，然后在 IO 许可变得足够时给它发送 Nop。实际执行任务在回收并 `join` 之前仍在 holder 之外保存的对象向量中。运行任务数仅限制并发作业数，不等同于占有者之间的沟通协议。
- `flush_worker_fn` 的定时器等待与停止通道任凭先到，收到停止后结束；刷盘监督循环不是优化等待循环，也不与优化列表共享同一种信号。`flush_interval_sec` 在配置变更后更新，不会把原来已经在跑的刷盘过程暂停到某一固定偏移，任务之间的同步边界以实际信号与读锁为准。调度传入的是共享 `LockedSegmentHolder` 和 `ResourceBudget`，因此多个拥有者能够配合，而每个个体并不保存一份段数据副本。
- `OptimizerSignal` 有要执行的编号 `Operation(SeqNumberType)`、停止、空触发 `Nop`。worker 的定时等待是 `timeout(OPTIMIZER_CLEANUP_INTERVAL, receiver.recv())`；`OPTIMIZER_CLEANUP_INTERVAL` 为五秒，等待超时后先调用 `cleanup_optimization_handles`。超时本身不是每五秒获取资源或发起所有规划的保证。
- `OptimizationPlanner` 的 `remaining` 是 `BTreeMap<SegmentId, &Arc<RwLock<Segment>>>`；普通槽进入迭代，已经注册为 `LockedSegment::Proxy` 的对象不在正常来源里。`scheduled` 存 `(Option<Arc<Optimizer>>, Vec<SegmentId>)`，`plan` 从 remaining 移除来源然后追加；`optimizer` 是指向本次具体实现状态的共享引用，不是拷贝的静态名字。`running` 供规划估算段数，而真资源占用另外由许可和实际任务状态决定。
- `ResourceBudget` 含 `cpu_semaphore`、`io_semaphore`、`cpu_budget`、`io_budget`。`main` 用 `optimizer_cpu_budget`、`optimizer_io_budget` 经解析函数创建这个结构。正 CPU 值按指定数量，负值从可用数量减去，零按自动并至少留出一个的规则计算，结果下限为一。`get_io_budget`：非零采用指定 IO，零随 CPU 值自动。这不代表 `max_optimization_threads=0` 会沿用同一含义。
- `Tracker` 是单次作业的观测对象：`name`、`uuid`、输入 `segments`、共享 `state`、只读 `progress_view`。`TrackerLog` 是对应的 `VecDeque<Tracker>`；状态 `Optimizing`、`Done`、`Cancelled(String)` 或 `Error(String)`。分配新段 UUID 时先建只写规划进度句柄；正式启动成功回调再登记，之后状态有完成或失败的回执。它并不代替后台执行向量或权威的持久化检查点。

## 怎么实现的

### 1. 一个事件进入优化队列，普通写入仍先完成自己的路径

`update_worker_fn` 处理成功更新后，`optimization_worker_fn` 从 `sender.send(OptimizerSignal::Operation(op_num)).await` 收到通知。参数虽然是写入序号，优化线程先把收到的信号归为普通检查，而非直接按这个序号执行任意段。新写进入数据面、分片更新结果回传、向后台发信号是不同事件。发送失败在更新代码中会成为错误；随后能不能执行优化工作仍由后台筛选决定。

### 2. “空触发”不是空操作：它让后台再检查一次

`UpdateSignal::Nop` 经更新端转送到 `OptimizerSignal::Nop`。对优化信号，worker 设 `ignore_max_handles=true`，即使当前句柄数量已达到限制，仍会读规划并尝试推进，但 `launch_optimization` 自身仍检查实时许可和失败标记。配置更新先等后台停止或有任务到达停止点，再重建优化器并发出新检查；不是趁旧线程忙直接替换其任务列表。没有可用候选或预算时，重看也可以毫无新作业。

### 3. 五秒等待是补漏节拍，不是无条件轮询

`receiver.recv()` 超时后，先取掉已完成、可 `join` 的句柄。`cleaned_any` 表示这次是否回收过至少一个句柄。回收完成意味着旧的运行数证据刚变化，即使没有另一个普通写入信号，也要重新尝试检查；若没有清理到，则继续等待。这防止“任务已完成但并发数看起来仍满”使分片停在可执行却没人启动的状态。超时空转不发作业，也不证明已经向规划器查询了每张段。

### 4. 循环开头先准备能承接写入的段，之后才看任务上限

`ensure_appendable_segment_with_capacity` 判断是否还存在有容量的活动 appendable 段；全部已满或还带有未刷盘 CoW 移动时，要建立空段，登记 `NewSegmentToken` 并加入 holder。这发生在开始这次 loop 的准备阶段，即使之后因为句柄到上限不再 launch，也可能更新活动集合。循环还调用 `sync_segment_manifest(None)` 作为注册的兜底，通过阻塞线程处理磁盘同步。写路径也能补可写容量：错误在那边只是尽力而为，不直接令写失败。

### 5. 先看有没有处理故障，再看许可与本次可追加数

`try_recover` 从 `failed_operation` 的最小失败号开始重读 WAL；失败时只发完成通知并跳过当前启动检查。它是恢复既存变更，不是给新优化作业换一个段编号。随后 worker 用只读的 `desired_cpus=0`、`desired_io=num_indexing_threads` 询问资源：够不够？不够则等待预算可用，必要时才创建等待子任务，完成后发 Nop。到具体某批时还要取 `try_acquire(0,desired_io)`；只检查全局预算不代表每批都能拿到足够 IO。

### 6. `max_handles` 限制同时在跑的任务，而非固定一个全局队列

worker 将 `max_handles` 的空值视为 `usize::MAX`：`max_optimization_threads=None` 表明不设该分片处理上限；`Some(0)` 则会在启动前被该项限制挡住。正在运行的句柄虽然占位，任务完成也会被回收。handle 列表受异步锁保护；内部 `limit = max_handles.saturating_sub(optimization_handles.lock().await.len())`。这不是对 CPU 的替代，也不是跨分片统一的运行槽数量。

### 7. 两个层次禁止重复来源：规划去重及优化代理

`plan_optimizations` 为每个候选优化器提供同一个 Planning 上下文；选中的段从 `remaining` 删除。`launch_optimization` 为已形成的建议逐个启动。实际 optimize 输入仍要求普通源；源已经被改成 Proxy 时，允许的发布流程不能再拿它作为并行重建输入。规划快照与启动之间有写更新、配置重载、另一个完成等并发，检查并分配的对象必须是足够新且可操作的。

### 8. 启动列表是单次通过，失败会停下后续项

`launch_optimization` 在本次调用中维护 `handles` 与共享的 `is_optimization_failed: AtomicBool`。循环先比 limit，再看前项是否失败；某一个优化线程错误写入该标记，后续建议就不追加。`try_acquire` 返回空则在没有已开工任务时触发延迟回调，并停止当前循环。这种推进方式并不表示一段失败就取消别的分片或取消已创建的同分片进程，源码的说明是避免在失败原因尚未处理时继续反复命中同一批来源。

### 9. IO 先到手，CPU 在瓶颈切换时再取

申请句柄前给每项规划 `new_segment_uuid`，以规划中的实际来源记录轨迹；成功 `try_acquire` 后许可被带进可停止任务。任务由 `spawn_stoppable` 执行，并用 `run_with_low_priority` 降低优化相对前台搜索的优先级。`build_new_segment` 在 IO 复制和预热之后用 `replace_with` 将 IO permit 换作构建需要的 CPU 份额；释放旧类并取得新类受预算约束。若任务在构建前取消，不需要假设还能够继续拿到原来的许可。

### 10. 回调是“时空又满足多少”的信号，不承诺同步立刻开工

正常完成会累加 `total_optimized_points` 并调用回调；回调通知其它组件优化已结束，尝试 `try_send(OptimizerSignal::Nop)`，送到通道不代表所有剩余工作马上获得许可。正常回调由成功分支调用；失败路径写错误并设置失败标记。当消息通道满时，注释把后续唤醒交给其它信号。此处的 `Nop` 是重触发，不是新增数据点。

### 11. 一个作业的执行结束，才腾出按完成回收的名额

`cleanup_optimization_handles` 挑出 `is_finished()` 的句柄倒序 `swap_remove`，继而逐个 `join`，让任务的结果和 panic/错误在后台及时被发现。`Tracker` 的终态先由作业逻辑更新，worker 里清理 handle 是控制面见到的再次机会；两者不是同一个动作。`join` 与许可归还共同改变“下批可以启动多少”的事实，不将某个段已像新段一样可见误读为整个 worker 已核对了全部任务。

### 12. 有并发上限，却没有统一的就近或最小段优先策略

全局调度先让各个规划器按自身的体积规则和优化器顺序选择。规划器对 merge 可提出批列表，其执行循环的顺序就是实际申请资源的顺序。某批 IO 不够会结束该次 launch，不是“从所有待办排里挑最小作业先运行”。超额的不一定全是同一种优化：索引、清理、配置漂移、合批各自有用途，但都进入同一个分片启动表。因此“哪些段同时优化”里的先后不由单独的五秒定时窗控制。

### 13. 正确性依靠完成与停止之间的可等待状态

`wait_workers_stops` 先停止更新并取得可能待处理的接收端，再等后台循环，最后要求已持有的优化句柄停止和 join。它带着现有执行器权限，并非一句空指令就能让所有线程瞬间退出。资源预算 await 得到的触发会再次检查；read 层可以暂不设计固定延迟来防止争用，但停止时已投入的构建仍要经过取消和收尾约定。因此服务优化开关和分片消失、配置重启都需要一起读。

### 14. 观测到的运行名字不是计划队列

`optimization_worker_fn` 启动任务时使用 `Tracker::start(optimizer.name(), new_segment_uuid, segment_infos)`，按名字能区分 `"indexing"`、`"merge"`、`"vacuum"`、`"config mismatch"`。`TrackerLog` 用于状态和进度，`to_optimization` 保留优化器名字、目标 UUID、来源段列表与进度。日志会把大量成功或取消的旧条目截断，但轮询历史最少保留追及常量，错误和运行中不是随手丢弃的同类完成记录。这是对已发任务的跟踪，不能回答所有尚未启动的内部建议；后者需要观察规划条件，而不是只数日志条数。

## 一次操作里数据怎么变

考虑 A0、B0 两张达到索引条件、C0 是空闲的普通可写段；原分片允许一个优化作业在跑。这里把每张来源视为整个段，不讨论一个段已拆成多个大部件时的更细交错。后台发信号早于任何真正的来源规划，重复触发也未必产生新的容器对象。

1. **写入成功。** A0 达到建议索引的体积、B0 中有延迟点，C0 仍是合适的可写段。向后台发一次 Operation；此时没有因为响应有成功状态就直接替换 A0 为新索引段。
2. **后台清理并规划。** worker 收到信号，可能回收上一个已完成句柄。此时 remaining 中是原段。IndexingOptimizer 可以提出把 A0、B0 形成一个来源批，配置漂移的规划若也选中 A0，就看不到这份已经签出准备合并的来源。列表只是本次建议，不是已实际分配资源的作业。
3. **先启动一项。** 若限额只有一个，首项拿到足够 IO，后台创建目标 UUID 并注册启动。后来建议在 limit 分支停下，不会因为已被规划就算已经开始。若连首项许可都没有，延迟触发器等待，已有空槽却暂不带防止碰撞保证。
4. **源被标记为优化中。** 真实优化持有 A0、B0 的代理管理，写入与查询继续。新 Nop、后续 Operation 都只能把任务重新放进控制面检查；同一普通源不可在已有代理的情况下再做一个正向重建。若这期间容量不足，另一条写入准备路线可以新建可写段，新增一段不是异常重复。
5. **完成、回收与重试。** 第一项成功后输出结合 A0 与 B0 活点的新目标，活动 holder 换出旧代理。回调尝试唤起优化线程，等待回收后仍有下发名额；先前因 limit 留下的索引条件会被重看，可能现在采用另外的来源。由此，一段已完成发布不代表对剩余段的优化已经成功；实际资源还可能使循环排期看上去和上一个状态不同。

<figure class="wiki-viz" data-viz="qdrant-sched-queue" data-kind="collection-state" data-title="活动任务与段：规划不是已经写入队列"></figure>

## 关键取舍

1. **用事件重看向量，不设一个到点扫描所有段的硬周期。** 它不必为没有变化的段持续占用调度循环，批量写入还可以合并后续唤醒。代价是故障恢复和空闲后必须有正确回调或预算通知；一个被漏掉的通知可能让工作晚开始。
2. **资源池按使用量收费，单分片按任务数限流。** 不同构建规模留下可配置空间，又可限制活动任务列表增长。代价是一个队列里多项已规划但不一定能第一批启动，不能从任务数直接推导 CPU 饱和度。
3. **优先把失败和停止暴露出来。** 遇错跳过后续新启动与在完成时回收句柄，可防止尚未解决时反复争用同一批来源。它们不构成全局事务；并发存储问题和失败的后置处理还须有独立恢复责任。
4. **按优化器自己的计划而非一套统一价值评分调度。** 各策略能表达自己领域条件：尺寸、删除率、合批等。代价是观察者不宜许诺严格优先级、公平启动或所有种类都以同个成本排序。控制面指导作业顺序，而不能冒充磁盘回收合同。

## 边界与常见误解

- **不是“五秒一次无条件扫描并启动”。** 五秒是等待接收时清理句柄的间隔。循环由信号或等待超时触发；不是每段必定在五秒内优化，也没有固定优化延迟用来保证互不撞车。
- **不是每个告警或写入就占一个队列位置。** `Nop` 只有重看的指令，规划是可随 holder 状态变化的瞬时数组。完成回调也尝试发 Nop；合并、丢弃超额触发或通道已满都不直接破坏已运行任务。
- **不是只靠一个资源数值决定全部并发。** `optimizer_cpu_budget`/`optimizer_io_budget` 为全局共享资源，`max_optimization_threads` 是分片级作业上限。各自规划和执行取许可限制来源与占用；全局段分布和磁盘写流量还影响是否真正得到快进展。
- **不是优化任务可以原地接管同一张原段两次。** 已排段的去重依据 Planning 视图及对象隔离；旧代理和新建追加段可以在同一时间各有角色，后者并不是再次启动对旧段的替换。不要把为写入新建的空段当作“选了同一段”。
- **不是分段列表就是一站到底的公平队列。** 不持久化这个规划结果，也不保证所有被建议项都拿资源。失败前项、本批次资源不足和运行数限制都可能使后面的项这次不启动；下一次看时情况会换。
- **不是在优化过程中优化日志数量就是所有待办数。** `TrackerLog` 是按作业建的状态观察，受日志保留策略约束；尚未启动的计划没有已运行的 tracker，不能把它当全量调度队列。

## 源码落点

- `lib/collection/src/update_workers/optimization_worker.rs`：接收循环、回收、预算唤醒、单次规划和实际 spawn，以及优化完成回调。
- `lib/collection/src/update_handler.rs`、`lib/collection/src/update_workers/update_worker.rs`：后台任务连接、信号分类、更新后的通知和延迟点等待。
- `lib/collection/src/shards/local_shard/updaters.rs`：配置重载、等待旧任务和发空触发。
- `lib/shard/src/optimizers/segment_optimizer.rs`：规划去重、优化器优先选段、来源类型。
- `lib/common/common/src/budget.rs`、`lib/common/common/src/cpu.rs`：共享资源与预算解析。
- `lib/shard/src/tracker.rs`：运行状态、目标 UUID 和观测历史。

## 参考

- [Qdrant：优化器配置](https://qdrant.tech/documentation/guides/optimize/)：面向部署者的优化参数说明；本文以当前源码的任务连接方式为准。
- [Qdrant：源代码仓库](https://github.com/qdrant/qdrant)：各分片有各自的 `UpdateHandler`，配置更新通过本地分片路径连接优化控制。

## 与主核 / AI 的关系

在线 RAG 服务要同时做训练与检索：索引增量更新若抢占前台搜索，会增加尾延迟，若完全关闭则可能让后台数据永远不能采用好结构。把提建议的规划与占用资源的作业分开，好比在 Agent 系统中把任务候选和实际工具调用分开：计划列表并非执行证据。主核可借鉴这一状态分离，同时保留对完成、取消、失败、资源不足的不同观测，避免把“队列已推入”伪装成“任务已完成”。

<figure class="wiki-viz" data-viz="qdrant-sched-gantt" data-kind="timeline-gantt" data-title="错峰来自资源许可与事件，不是固定轮询隧道"></figure>

<figure class="wiki-viz" data-viz="qdrant-sched-fork" data-kind="flow-chart" data-title="触发≠开工：预算、重入和失败都要过"></figure>

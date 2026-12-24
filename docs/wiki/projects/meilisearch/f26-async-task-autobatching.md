---
project: meilisearch
feature: async-task-autobatching
title: "异步任务与自动批：索引内合批、批种积累、heap 提交、部分失败和已提交批视图"
page_type: feature
schema_version: 2
refs:
  - path: crates/index-scheduler/src/lib.rs
    symbols: [IndexSchedulerOptions, IndexScheduler, register_with_custom_metadata_and_network, register, TASK_SCHEDULER_SIZE_THRESHOLD_PERCENT_INT]
  - path: crates/index-scheduler/src/scheduler/autobatcher.rs
    symbols: [AutobatchKind, BatchKind, BatchKind::new, autobatch]
  - path: crates/index-scheduler/src/scheduler/create_batch.rs
    symbols: [Batch, IndexOperation, DocumentOperation, IndexOperation::DocumentOperation, create_next_batch]
  - path: crates/index-scheduler/src/scheduler/mod.rs
    symbols: [TickOutcome, ModifiedTasks, tick]
  - path: crates/index-scheduler/src/scheduler/process_batch.rs
    symbols: [process_batch]
  - path: crates/index-scheduler/src/scheduler/process_index_operation.rs
    symbols: [document_count, received_documents, indexed_documents, Task]
  - path: crates/index-scheduler/src/queue/batches.rs
    symbols: [BatchQueue, Batch, write_batch, get_existing_batches, OnCommit]
  - path: crates/index-scheduler/src/queue/mod.rs
    symbols: [Queue, ProcessingBatch, delete_persisted_task_data]
  - path: crates/index-scheduler/src/utils.rs
    symbols: [ProcessingBatch]
  - path: crates/meilisearch-types/src/batches.rs
    symbols: [BatchId, Batch, BatchEnqueuedAt, BatchStats]
---

# 异步任务与自动批

## 先讲个场景

客户端一次性提交了几份文档，接着删除几条、再导入一些，整个流程期望按原顺序完成。每个 HTTP 请求都有独立的任务号，客户端可以稍后查询；用户也可能看到「Succeeded」后才把结果算进业务，或者导入返回失败就把各条都归为未处理。

提交一片输入后，客户端通常只立即得到任务号和输入文件是否被收下的结果。服务端的循环可能随后才选到这份任务，将它和已经累积的减少再导入或删除动作归为一批；在提交索引前，后面新到的导入不能插到已开始的这一串内部执行。

阅读执行结果时，应观察每份任务的失败项和标注的完成条目，而不能只看同一批的总体标签。即使批没有整批失败，输入解析错误、构造后索引错误与统计未更新也可能发生；即使任务已经终结，队列的记录、相应文档的更新文件和作为索引标准的数据仍须以多个观测对应核实。来源代码需要同时说明每份输入、执行中任务和索引版本，避免哪一个迟迟未提交却先按全局完成报账。通过稳定编号和实际生效的内容核对，客户端才能决定继续等待、重导还是人工修复。

## 一句话职责

`IndexScheduler::tick` 从待处理任务中选出下一批，再调用 `process_batch`；`autobatch` 把同索引、按序相接且相容的动作组织成 `BatchKind`，由 `create_next_batch` 构造带约束的批次。任务以 `TaskId` 返回各自的执行结果，`BatchQueue` 保存批次及其索引，`tick` 协调更新统计、队列和环境提交，并对可重做错误留出恢复路径。

## 机制是什么

### 文档导入不是所有任务没有区别地放在一起

<figure class="wiki-viz" data-viz="meilisearch-g01-autobatch-eligibility" data-kind="step-machine" data-title="按配置选取前项，逐项积累并记录为何停下"></figure>

`create_next_batch` 先查比源任务优先级更高的类别，再取本索引可进的候选。此处优先指有专门分支的工作，并不等于产品里的弹性超时。对于普通索引任务，`create_next_batch_unprioritized` 先取第一个有实际目标索引的已入队项，从该 `index_tasks` 与其待处理状态交集按原顺序收集。它最多接受 `max_number_of_batched_tasks` 项；若 `autobatching_enabled` 为假只用一项。内容文件大小累计超过 `batched_tasks_size_limit` 且已经积累一项时停止，使一件特大数据不被空批夹断。

然后 `autobatch` 尝试以 `BatchKind::new` 初始化，再对余项逐一 `accumulate`。它并不按文本字符串相似度聚类，而是看文档操作、清空、设置、集群变更规则和索引管理等各自允许的组合。例如同样针对存在索引的文档导入可追加，普通按 ID 删除也能加在一串文档操作后；按过滤器删除和先前的文档操作却会触发另一停止原因，需要单独处理。文档导入允许创建索引、任务指定的主键与现索引主键或批内推断冲突均有判断：不能把旧主键当作新猜测路径的合法默认值。若后续任务不受当前类型支持，将已有累计形成结果，并把触发停止的这项留给往后的批选择。

这里合的是调度工作，不是共同键值范围。两个任务每个都只处理一些文档可以同批；词法增量提取和索引合并的细粒逻辑另有章节。一批包含顺序可观察的文档修改、删除或设置，解释器按原始任务序列操作，不是把所有动作当成独立合集同时执行。索引创建、更新、交换等按具体分支另行创建；不存在由图中一张表可以无条件覆盖所有边界的情形。

### Tick 持有调度，结果和批记账靠显式阶段

<figure class="wiki-viz" data-viz="meilisearch-g01-tick-transaction-boundary" data-kind="flow-chart" data-title="任务入队、取得批、执行索引、写统计与稍后回收"></figure>

`tick` 先保存上一个内存处理状态，清理任务队列，再在只读窗口内找下一批。没有任务时保留此前处理中视图并返回 `WaitForSignal`。有批则登记批号和任务号到 `processing_tasks`，启动命名 `batch-operation` 的线程并走 `process_batch`。`apply_index_operation` 处理文档、设置等，索引写事务成功后还计算并写入 stats 元数据。这条路径上的 `index_wtxn.commit` 不是整个 tick 的完成，后面还有把任务成功/失败信息落到 scheduler 的队列环境中。

`apply_index_operation` 返回各任务和 `congestion` 等信息，`tick` 随后逐项写更新任务，并组装 `ProcessingBatch`。某些批被判定没有进展，例如对不存在的索引做删除，或等待某网络条件；不会因此写成持久刚完成的一批。普通成功、普通失败和取消并存的批可以存在。若整段批处理返回中止，某些分类让队列先调整并向再次 tick 退缩；不能把这些全等同于所有任务保存了失败。别的 `Err` 会写失败任务，库满一类又有重新大小调整而重试的分支。

### 文档批里，一个操作失败并非意味其它索引全不入

<figure class="wiki-viz" data-viz="meilisearch-g01-partial-failure-scope" data-kind="state-diff" data-title="读取每份文档统计与整个执行失败的分叉"></figure>

`DocumentOperation` 可以是 `Replace`、`Update`、`Delete` 或 `DeleteByFilter`。`apply_index_operation` 可读取多个内容文件，让它们进入 `IndexOperations`，再由 `into_changes` 给出文档变化、各项 `operation_stats` 和主键。若某份文件读后得到的操作统计已带错误，这一步只将该任务标为失败；其他统计成功时相应变化仍进入后续索引阶段。不能把文档条数乘成「整批没有任何进展」。

如果整个索引函数返回错误，则外层可能进入失败分支给该批次 IDs 一并记结果。两种范围不一样，但也不要推广成任意五类异常都不影响其它任务或旧资料，索引构建还在改写状态。`process_index_operation.rs` 中在处理清空、导入或修改时根据具体路径赋值状态；要确认每个返回码对应的作用域与已提交部分，不单从含有 error 字段猜测。

### 批记录给你什么：解释「哪些任务一起处理」

<figure class="wiki-viz" data-viz="meilisearch-g01-batch-db-graph" data-kind="graph-relate" data-title="批主记录、各维索引、时间桶及在内存处理视图的不同来源"></figure>

`Queue` 中批队列有 7 张数据库：`all-batches` 保存主号到 `Batch` JSON；`status`、`kind`、`index_tasks` 按状态、类型或索引保存 `RoaringBitmap`；`enqueued_at`、`started_at`、`finished_at` 保存时间型键和位图。不能把这些表都当同一张任务表的新名字：后者以任务号为键，这些以批号为集合元素。`Batch::ids` 明确由各操作存放的 `tasks` 或单个任务 UID 合成；一个任务不一定终身属于可提前读到的批，部分批创建时仍在内存选择。

`Batch` 有 `uid`、details、`stats`、`embedder_stats`、`started_at`、`finished_at`、`enqueued_at`、`stop_reason`。部分数据如 `progress` 以 `serde(skip)` 存在代码结构，但实际取批时，对正在处理的那一特定批混入内存 `ProgressView` 和累计耗时；不是持久进度转瞬反过来也总会出现。`BatchStats` 可包含总任务数、状态计数、类型或索引计数、耗时 trace、写入通道拥塞与数据库大小；风格的字段即使呈现也要看真实进展，不能把成功 t​​ask 数当文档数。

时间索引的内容多于简单的一个开始时间字段。版本迁移说明旧批可能没有 `enqueued_at`，由历史更新时间与批内已知范围等恢复；`BatchEnqueuedAt` 中 `earliest`、`oldest` 分别供转化查询，写入时时间桶可能放两个入口。`update_batch` 对旧值和新值分别移除或添加成员，批的索引被删除、类型变化或状态更新时如此；不能因为主记录改了而容许旧集合仍含它。写任务记录与索引变更不是同一个全局提交点。

## 数据结构长什么样

### 调度器配置及其运行视图

`IndexSchedulerOptions` 除对任务、索引、快照、转储等分开的路径外，有实际的 `autobatching_enabled`、`max_number_of_batched_tasks`、`batched_tasks_size_limit`、`task_db_size` 等限制。其中大小阈值是指每批从文件存储累计内容大小用于早停，不是整个进程内存，也不要把两个 limit 当成对原始 HTTP 请求约定的字数。`max_number_of_batched_tasks=0` 是运行循环不进行批次工作，不能把它当成默认值；是否开启自动批与每批可含几个任务分别控制。

`IndexScheduler` 持有主环境 `env`、索引映射和任务队列，`processing_tasks` 另置于锁内。`ProcessingBatch` 包含静态批信息和目前进展，会被复制给查询，之后才 `write_stats` 并写回。`TickOutcome` 至少区分继续、有明确原因等待、或停止处理，也记录处理数；作为 `tick` 返回信号，不等于一切 API 此刻已经成功。`ModifiedTasks` 允许唤醒后查编号的选择。它们的组合使队列推进能受内存观测而不单靠重调 HTTP。

### 批种比任务种类更少，也更受限制

`KindWithContent` 是任务声明，`AutobatchKind` 为同一批可组合的输入提取 `DocumentImport`、`DocumentDeletion`、`Settings` 等适配分支；`BatchKind` 是经过积累的选择，比如 `DocumentOperation`、`DocumentClear`、`ClearAndSettings`、`IndexDeletion`。由此进入调度 `Batch::IndexCreation`、`IndexUpdate`、`IndexSwap`、快照、任务删除/取消、导出和其他可组合操作，批类型并非只有索引的一项。图和示例只展示适合解释主干的名字，不在数据表伪造枚举中每项都支持自由搭配。

`BatchKind` 在 `accumulate` 中有 `ControlFlow` 的停止与继续差异；返回停止时带 `BatchStopReason`，`ReachedTaskLimit`、`ReachedSizeLimit`、`ExhaustedEnqueuedTasks`、因删除或创建的冲突和任务种类冲突有各自语义。`BatchStopReason` 不是专用于失败任务：正常达到数量或成本上限也会准确截断。`Batch`里的停止原因解释调度切边，解决不了业务失败来自何处，这是观测上另一个面。

### 任务完成与批汇总不相等

一份任务中有编号 `uid`、状态、类型与请求内容相关字段、错误和结果详情；另存持久更新文件和 `batch_uid`。批中某些字段如 `details` 解释清空/文档等具体处理，`stats` 是基于状态、类型等聚合信息。`DocumentAdditionResult` 的 `indexed_documents` 与当前索引 `number_of_documents` 是两个指标，前者来自本次候选统计的相加，后者由索引查回；能看见后者，不一定说明所有待处理文件均已处理成功。本页任一批计数的读法都以什么被累加、在哪个阶段写入为准。

## 怎么实现的

### 登记会先去乘成本和空间

`IndexScheduler::register` 委托 `register_with_custom_metadata_and_network`；外层检查队列已用大小相对 LMDB map，超过阈值时通常拒收新任务。删除或取消目标的任务有例外，以免在几乎满时无法清场；投递取消还会尝试让正在处理的批次停止并唤醒循环。检查并不代表任何中间网络副作用带回滚，能拒绝新入队也不能说明前面的已提交批撤回。该检查使用的是环境映射容量，不应拿磁盘物理剩余空间连续解释这条分支的数值。

任务记录登记与结果没有在 API 一开始就发生：用户可以注册一份替换、拿到编号，排队时调度器不一定还没开始运行。这一返回让调用者轮询或订阅处理结果；批合入的若干请求也归各自的任务号，不是把「到此未知队列长度」变成客户端通读的成功承诺。

### 在取选项的窗外，也要认索引的现状与权限

取批在只读窗口开始时查询实际下次选择。某些任务无索引，例如无元素的索引交换走独立分支；有索引还会读取它当时的主键，决定能否加入文档导入或保留原主键。若索引尚不存在，创建能力差异，就可能在删除后导入时直接切分成不同批。有目标索引的普通任务仍受要求的版本限制，版本尚高的任务由 `skip_if` 跳过。这说明「队列最前面的任务」也需要理解约束，而不是永远只取一个最高优先级数字。

自动批开关是取候选数的缩小，不代表开启后所有互不相关的动作都会合并。哪怕是普通文档，过滤删除与编辑各有不能合并到前序文档的规则；变更设置与后随文档有分支，排空后可同批设置与一些操作。清空和设置组合甚至将某些设置任务调整到动作的其他列表记录，保持执行次序。理解这些区别必须追踪各 `BatchKind` 分支和索引是否已经存在，而不是从文件名「批处理」猜可执行任意组合。

### 处理的三种边界：文件、任务 ID、索引事务

在处理前，将各导入文件为 UUID 找到文件，再进行映射，变动资料可由字段、主键、删除候选和嵌入等计算得到，构建并非单次查找。`IndexOperations` 按各 `DocumentOperation` 顺序处理，后面再进入 `into_changes`；算出原操作统计可立即判断哪个任务在准备层失败。只要至少一份任务无错误，索引器可进入完整交付。这使从统计数据位图看不是整批都失败；特定的嵌入器、索引处理错误仍可冒到外层，不应以“独立处理”伪称每个文件都有永不互累的提交。

索引提交后，统计与数据库大小被写到 scheduler 的环境，若这条**非关键写**失败只记录日志，并以提交前大小作为不能确认的新值。任务成功/失败回填还要执行 `update_task`。最终进度保存依赖批是否有实际进展。有进展时还要让取消状态同批保存，并写内存处理通知，然后删内容文件、触发 webhook 等。外部回调具有自己的交投语义，不能视作核心批记录必须等待它成功，且取消又唤醒通知不一定等同内部检索状态。

### 失败之后的多个路径不能剪成一条

`tick` 对 `AbortedIndexation` 或 `AbortedTask` 回退的是尚未提交的队列写入，让再次 tick 时保留相应的已开始记录。`MaxDatabaseSizeReached` 可调整索引映射再试，而非误写整批永久完成。普通错误可以逐任务填失败和错误消息，然后写批。`DatabaseUpgrade` 可能另令处理停止，不能把它的策略翻开匹配任意普通数据错。对于不造成进展的批，不会仅为了让 API 看到 finished 而持久打标；需要后续工作或真实终态才可以多一步。这些处理分支共同决定恢复后哪些任务仍会再试。

### 读到的批次和统计来自不同介质

`get_existing_batches` 第一次取已存的批记录；如果 IDs 等于当前内存 `processing.batch`，会做带进度的临时展示视图。真正的统计写在临时视图组成 `ProcessingBatch` 时仍可修改；查询端读数不是连续地截取同一个共享原始对象。`write_batch` 通过 `all_batches` 保存新快照后才顺手整顿 status/kind/index/time 桶，数据库引擎的写窗口决定同批修改是否可重复读到一致值。旧桶先删除时要连同旧 kinds、indexes 的真实集合操作，而非把旧淘汰了却留索引。

两字段表示时间查询覆盖范围的端点，一个与时间最早测到有关，另一个用于老记录一个批的记录可在不删除任务详情时被截成新的一组，因此时间桶与成员需改。`next_batch_id` 查看当前 all-batches 最大编号加一；没有删除常用尾部时应与持久操作对应，但页面不凭函数名额外断定所有删除都单调，也不假定这里的批号天然与任务号相同。

队列可能一时同时含失败的旧批和成功的新批，按状态或类型过滤是位图运算决定的集合，下面排序、翻页还要看时间字段与它之间的口径。索引有授权限定，批查询也按索引权限过滤，不能把未授权的批号猜测后视为能读它的所有字段。

### 批不是整个系统的事务承诺

`tick` 中的索引环境写事务与外层 queue 环境的写入分开，各函数在此阶段有独立提交时点。索引可已提交再写任务结果，成功返回日志也不能让异常被吞掉，用户应找相关的服务错误、批次和索引版本或人工修复。将一份文档记录最后提交、几个任务的最后完成时间与开始批量处理的时间都看成同一个值，会误判并发窗口。对这些系统，应保留各自的编号和版本再核对，而非用时间戳相同替代什么保证的唯一标识。

内存里的改动在 `set_currently_updating_index` 和 waker 通知期间可读，工作结束还会释放它和内存完成标志。持久事件只取已完成且有进展中的批次。对每个任务 UID、批号、索引存在与查询条件分开验证，才能看清查询视图何时被替换。本页不把尚未读过的所有第三方 API 最终状态语义，或整个分布式部署当成这套单进程调度代码可以保证的。

## 一次操作里数据怎么变

先有两份导入任务和一份按 ID 删除。服务端把各自内容登记为任务、文件与初始入队状态；当中若队列环境容量在限额附近，注册会遇错，不会因允许配方合并而越过全部成本。调度创建一个下一个批，选择的索引下任务顺序是导入→导入→删除，自动批积累为文档操作串。出现随后一份不允许并行的任务时，该批停止原因可以是类型或主键不兼容。批量停顿后，触发器仍留在入队集合，不是把它的状态提前改成成功。如果达到任务数或已累计文件大小的上限，名称可能更直接是该限额。

调度器在索引写事务中按序解析文档、删除候选并索引，再提交索引。正常候选的处理记录挂在自己的任务 ID 上，索引提交后还有统计和队列保存。中间若只有一份数据解析错了，错误可能体现在某个任务的统计，而其余内容被构建；另一个异常若返回整个调用错误，策略会范围更广地为批次编号填失败。失败批也需读回细节，能够中止、保留重试与部分变更是不同的观测。

失败批有另行记录的细节。一个任务的失败提示不应被删掉，也不能只凭进度执行过几个阶段就认定剩余输入都未生效。有不提交状态、中止后保留进度和重新调整容量的路径，分别可以用来解释观察或恢复行为，前提是结合具体错误类别和已做的动作。

索引查询也可以看到特定在处理的批，但需保留动态显示和提交记录的内容差别。随后新批的计划由当前队列、索引现状和信号决定，不保证仍轮到另外未完结的索引。有人随后删去目标任务，也不必然清空索引中内容。

## 关键取舍

- **按时序直接接续同一索引任务，避免每个请求单独打开索引写流程。** 多份文件可共读同一环境、共用一轮变化计算与提交。索引内部、主键和版本不符合时宁可断批，不靠错误顺序来塞。代价包括较复杂的类型选择、资源和停止原因，以及批内失败需要用实际状态恢复，不认为批序天然等价于全局串行化的单事务。
- **批记录独立磁盘索引，换多种前端查询低成本。** 按状态、种类、索引和成组时间可写位图直接筛选，不必为每个批解析完整 JSON。一个批量很大时会增加位图规模与更新时间，旧桶删除、现代与旧批编码的兼容也有成本。这里没有等量于每个排序/过滤字段都自动有索引，读方向也需要匹配。
- **让运行进度与已经保存的结果并存，而不是强作共同的全磁盘视图。** 给内存处理批补动态进度、允许先推进、后写失败的统计，能保持处理状态下查询可见；代价是时间、状态和统计之间有多个提交点。业务方不能把观察到的一次失败当作事务就绪性依据，也不应从短暂不可见推断写从未发生。

## 边界与常见误解

- **“同一批失败就等于是整批回滚，成功就从没有中途错误。”** 普通读/统计失败可只标一份任务，其余仍进入索引；整个执行错误才覆盖更多当前 IDs，且可能与已提交索引分开。取消、中止、重新排期和失败回调的后果不同。读 query 和 journal 要区别「一个条目成功」与「用户每个业务请求的期望都一致」。
- **“所有任务共享一个顺序号所以都会被自动合并；或者批内任务的完成时间相同。”** 类型、主键、创建权限与首索引条件决定能否累积，数量与文件大小只是限制；批次内按顺序解释。各任务可各自成功、失败、取消，统计和实际提交点也不必然相同。`ReachedTaskLimit` 可以是正常结束原因，不等同出错。
- **“任务的 Succeeded、批的统计成功数以及收到一条查询命中也差不多。”** 这三种读数处于不同对象，一个失败的导入可有已处理条目的统计；搜索可见某文档也与全部统计落盘不同。如果把小结放进后端应答，报表要保留能定位此处差异的质量指标，不要凭数字看似整齐先作成功判断。
- **“批里每条没做的都能撤回，批号可从现有任务 JSON 马上计算；处理中的批必已保存在所有索引。”** 编号、查看到的分区与处理中内存进度独立，批记录也不是可任意恢复的完整历史。应查稳定 UID、错误与结果和具体版本，不把中断机制移植成发布撤销；复杂网络、嵌入消费或回调溃败更无法由单个局部构建事务替它还债。

## 源码落点

- `crates/index-scheduler/src/lib.rs`：`IndexSchedulerOptions`、`IndexScheduler`、任务注册和空间阈值。批队列的构造、统计与查询也在同一 crate 的队列层。
- `crates/index-scheduler/src/scheduler/autobatcher.rs`：`BatchKind`、`BatchKind::new`、`autobatch`、停止原因与兼容性；`create_batch.rs` 的 `Batch`、`IndexOperation`、`create_next_batch` 负责选择、大小限制及展开各操作编码。
- `crates/index-scheduler/src/scheduler/mod.rs`：`tick`、`TickOutcome`、动态进度、不同错误路径与释放；`process_batch.rs` 和 `process_index_operation.rs` 分别执行批和索引操作，判断统计／任务状态。
- `crates/index-scheduler/src/queue/batches.rs`：`BatchQueue`、`write_batch`、`get_existing_batches`；`crates/meilisearch-types/src/batches.rs` 定义公开 `BatchId`、`Batch`、`BatchEnqueuedAt`、`BatchStats`。

## 参考

- [Meilisearch 调度器与任务注册](https://github.com/meilisearch/meilisearch/blob/main/crates/index-scheduler/src/lib.rs)：配置、任务注册、空间阈值与运行循环。
- [Meilisearch 自动批相容条件](https://github.com/meilisearch/meilisearch/blob/main/crates/index-scheduler/src/scheduler/autobatcher.rs)：`autobatch`、批种积累、停止原因和主键规则。
- [Meilisearch 选批与索引执行](https://github.com/meilisearch/meilisearch/blob/main/crates/index-scheduler/src/scheduler/create_batch.rs)：选择、大小限制和批的实际形态。
- [Meilisearch 任务轮次与文档处理](https://github.com/meilisearch/meilisearch/blob/main/crates/index-scheduler/src/scheduler/mod.rs)：`tick` 的写入边界、错误处理与快照更新。

## 与主核 / AI 的关系

知识库导入和生成训练例更新常经异步队列进入搜索。客户端拿到任务编号时，查询端何时看得到内容，还要看自身等待的证据是否完整。逐任务和批次的结果可以为回填系统保留失败条目、删除或重导的检查点；不要把一次进程退出引起的重试无条件等同已有嵌入、外部调用和多次用户更新都安全重放。本页上的输入文件和索引提交边界，与模型侧等待和解释证据的任务是不同方法论，但在内容新鲜度判断上都需要分清可读时间与记录状态。


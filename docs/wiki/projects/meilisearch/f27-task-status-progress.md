---
project: meilisearch
feature: task-status-progress
title: "任务状态与进度：TaskView 字段、内存覆盖、位图筛选、计数与任务淘汰"
page_type: feature
schema_version: 2
refs:
  - path: crates/meilisearch-types/src/task_view.rs
    symbols: [TaskView, DetailsView, TaskView, from_task]
  - path: crates/meilisearch-types/src/tasks/mod.rs
    symbols: [Status, Kind, ParseTaskStatusError]
  - path: crates/meilisearch-types/src/batch_view.rs
    symbols: [BatchView, BatchStatsView, from_batch]
  - path: crates/index-scheduler/src/processing.rs
    symbols: [ProcessingTasks, start_processing, stop_processing, BatchProgress, FinalizingIndexStep]
  - path: crates/index-scheduler/src/queue/mod.rs
    symbols: [Queue, Query, cleanup_task_queue, get_stats, without_limits]
  - path: crates/index-scheduler/src/queue/tasks.rs
    symbols: [TaskQueue, get_task_ids, get_tasks_from_authorized_indexes, update_task, register]
  - path: crates/index-scheduler/src/queue/batches.rs
    symbols: [BatchQueue, get_batch_ids, get_existing_batches, get_batches_from_authorized_indexes]
  - path: crates/index-scheduler/src/scheduler/mod.rs
    symbols: [ModifiedTasks, TickOutcome]
---

# 任务状态与进度

## 先讲个场景

应用提交了一个大批导入，很快取得任务 UID；轮询或订阅返回的状态从排队变成处理中，最后成功。用户同时在另一页查看同一个任务，发现当次时间、批号和状态与上一次不同。假如有人直接读取写入磁盘的旧任务值，只能看到上一次写入的快照；假如有人拿到了 `processing` 就以为全部文档已经检索成功，再读取时仍应检查实际任务和内容，不把某次网页显示当成永久账本，也不单凭新动作已经开始就推断旧资料已全部替换。

本页以本版的 `TaskView`、任务与批查询、内存 `ProcessingTasks` 为线，说明哪些字段从磁盘读，哪些是某次查询临时合成，哪些数字由聚合而来。任务本身记录一次提交的调度结果；文档写入、检索可见性、模型上下文或外部系统的处理，仍有自己的状态。还要分清“历史任务被清掉了”并不等于用户内容不存在。

## 一句话职责

`TaskView` 将内部 Task 转换成 `status`、类型、批号、耗时和详情等对外字段。调度循环把当前批、运行中 UID 和处理进度放在 `ProcessingTasks`，查询层将其覆盖到返回视图。位图和时间桶把队列筛选成 UID 集合，`get_stats` 汇总计数，超过容量的 `cleanup_task_queue` 会登记删除旧终态任务的独立任务。

## 机制是什么

### TaskView 是一份渲染后的任务快照

<figure class="wiki-viz" data-viz="meilisearch-g02-taskview-fields" data-kind="struct-layout" data-title="TaskView 把调度信息、处理统计和事件时间分层呈现"></figure>

`TaskView::from_task` 将 `uid`、`batch_uid`、`status`、`kind`、`index_uid`、`details`、`error`、`canceled_by` 等放入视图；错误和业务统计都可有自己的结构。`TaskView` 的时间既有输入时间也有完成后的 `duration`，后者由 `started_at.zip(finished_at)` 计算，而不是一个永远早就定好的估计。未做完可能是 `enqueued` 或 `processing`，不能按数组中是否仍有对象就推断业务成功。

`DetailsView` 是任务型的多义容器，文档操作有收到条数和成功归纳的条数；设置等动作会有不同字段。`details` 与 `error` 可以为不同状态给出不同观测，一个任务失败也可能在 details 中留已有处理量。`canceled_by` 记录引发取消的另一个任务 UID，不等于目标文档在当前索引已删除。`custom_metadata` 是关联线索，不是客户端重新认证的身份；相同信息不同行为由具体接口和存储决定。

### 查询时拼入动态状态，不是持久状态自会前进

<figure class="wiki-viz" data-viz="meilisearch-g02-memory-overlay" data-kind="state-diff" data-title="持久任务与当前批的内存视图有独立读取和覆盖"></figure>

`ProcessingTasks` 有 `batch: Option<Arc<ProcessingBatch>>`、一个活动任务 UID 的 `RoaringBitmap` 和 `progress`。`start_processing` 登记当批与这些 UID 并产生新的 Progress，`stop_processing` 是取出旧值并换成默认空视图；两者不是文档事务。`get_tasks_from_authorized_indexes` 在已取本页任务后，对活动任务临时设置 `Status::Processing`、与当批一致 `batch_uid` 及 `started_at`，其余字段保留 Task。不要把覆盖后的数据当作已经更新过的磁盘对象。

批次路径同样把当前内存批补入候选集，在查询过滤时按活动批的类型或索引包含它。`get_existing_batches` 对命中的当前 UID 构造带实时 `progress` 的批视图，并可能加累计耗时。持久化 Batch 的 `progress` 有跳过序列化的声明，复核时还可以看专用的 `BatchView` 如何把记录字段、停止理由和 `BatchStatsView` 变成 JSON。这些结构并不表示每次查询都看到同一个完全线性的状态。

### 筛选的集合不仅靠 Task 里存几个字段

<figure class="wiki-viz" data-viz="meilisearch-g02-query-bitmaps" data-kind="flow-chart" data-title="从内存集、任务、批桶和时间范围求候选，最后分页"></figure>

`get_task_ids` 从已保存终态、旧入队状态及队列集合构造候选，并用 `Query` 的 `uids`、`batch_uids`、`statuses`、`types`、`index_uids`、`canceled_by`、时间范围逐步取交。`Processing` 从内存活跃集合来而不是直接读终态；`Enqueued` 的旧记录包含正被处理的任务，按具体组合就需要排除重叠。批号对当前处理批读内存任务集，对已提交批则从任务的 `batch_uid` 查相应批，不能用老 JSON 的同一字段弥补未出现的映射。

`canceled_by` 会查相应取消记录，没有命中时返回空而不是所有任务。以索引或类型为条件，同样还要有授权过滤：外层 `get_tasks_from_authorized_indexes` 会在有限索引权限时去掉不属于一个明确索引的全局类型。这里权限是可见范围，不能将看不到的任务理解为已从系统移除。`Query::without_limits` 保留其它筛选但去掉 `from` 与 `limit`，用于计算总数量，因此这两项是一次显示约束，不是任务本身的持久属性。

### 内存时间与磁盘时间不能简单交换

时间范围里尤其要注意 `started_at`。`get_task_ids` 先把候选分为内存活动与不在内存的集，再以当前批的起点对活动子集做边界判断，而非假定磁盘已经写了那个时间。其它未处理任务从持久时间索引用区间过滤。入队、完成也有边界条件，`processing` 无终结时间时不会被虚构一个完成时。一个任务有开始时间，并不意味着业务索引提交、任务表写入和通知都已经完成；在不同阶段检查时也可能看到不同视图。

取消状态、任务类型、索引映射或时间更新，`update_task` 会先用旧值移除对应倒排成员，再写新任务记录。对于网络状态有合并的例外字段，不能因为快照比当前状态更旧便覆盖已经改变的在线拓扑。`TaskQueue::update_task` 保存新内容时若遇数据库写入失败，这句 Err 如实际发生应被看见，不能以先前成功日志代替最终结果。查询结果的时间、批号皆应以它们所代表的对象为范围，而不能混读成一批的时间。

## 数据结构长什么样

### 一个任务怎样关联批次与结果

`Task` 的公开视图包括索引、将任务分配给哪个批、当前状态、动作种类、错误和细节等。`TaskView` 在不同类型上共享形状，因此看到 `details` 时应先看 `kind`：导入统计表现为收到和索引成功的数量，更新文档、编辑文本或清空等各自有不同指标。`indexed_documents` 的外层 Option 表示可缺省，内层还可能为空表示暂未给出统计；本文不把空值转成零。内部存储字段与对外视图不总固定同形，具体值由本次转换构造，响应序列化后再取回来也不会自动多一项实时进度。

`Status` 的枚举实际是 `Enqueued、Processing、Succeeded、Failed、Canceled`，无别称的“重试中”独立状态。多次尝试与其他调度信息可以记录在时间、批次或网络字段中，如果仅凭枚举名字无法说明当前重做回合，就要进一步核对而不是新增一个臆造状态。`Kind` 区分文档添加或更新、文档编辑、删除、设置、索引管理、任务取消、任务删除、快照、转储、网络变更和压实等，它描述用户要做的操作，不等同内部批种或任务失败原因。

### 进度对象比一个百分比有更多层次

`ProcessingTasks` 中进度是共享的内部状态，程序推进 `BatchProgress`（例如 ProcessingTasks 到 WritingTasksToDisk）以及具体的文档处理或收尾步骤。输出的 ProgressView 是当时构造的观察形式，不是最简单的一个数字；不同子步骤可能无固定时长，总体无法用完成任务数替代。`FinalizingIndexStep` 里可区分提交和计算统计，文档处理还有其他细项，失败、被放弃或重复开始会影响报告读法。百分比和阶段若显示，也只是根起那个处理上下文的结果。

`TaskQueue` 以 `all-tasks` 保存 UID 到 Task JSON，按状态、种类、索引及取消关系在具体库中建立位图，注册时会同时写主记录和这些成员，再由环境事务决定提交。时间的过滤传查询层处理，存在时间索引并不意味着枚举所有任务都只读一张表。批队列的成员和任务队列各自有自己的维度和处理视图。`Queue` 还含 `max_number_of_tasks` 与 `file_store`，后者承载任务关联的原始更新文件，任务退出处理要正确清它，而不是只拆内存对象。`Query` 的读取语义包括结果限制、从哪号范围、从新或旧排序、条件和关联的批、发起取消的任务等；它不是一份可写入的任务记录。

### 右端是数据的当前版本，左端是动作的观测

<figure class="wiki-viz" data-viz="meilisearch-g02-state-observers" data-kind="graph-relate" data-title="内存运行状态、持久任务统计和搜索所读索引的边界"></figure>

同一批既能含有成功也能含有失败的任务；任务的处理完成数可以是部分统计。`ProcessingBatch` 在内存中汇聚状态、类型、索引和统计，之后由 `tick` 写为持久批视图；批计数的口径依状态列表而非每个文档的版本。索引环境、任务结果与更新文件是不同的对象，只要拥有同样的 uid 也不等于它们一起原子撤回。不过这两个时间只标记各自的起止，不能当作所有搜索查询都看到相同提交版本的依据。同一处理阶段之中仍可能同时出现其它结果。

## 怎么实现的

### 从任务主内容生成可消费的 API 视图

`TaskView::from_task` 从 Task 取内容形成对外视图。`duration` 只有在起止都存在时由相减形成，待执行任务没开始就不应放一个估计秒数。`DetailsView::from` 按具体细节内容转换，未发生类型调成相同结构。批视图也能把内部统计转换成 nested `BatchStatsView`，同时转出停止主动因等。对批所汇总材料，不能把 `BatchView` 的记录本身等同于内层 `ProcessingBatch`：一个对外可读对象和一个运行状态容器有不一样的来源。

错误字段包含错误链、类型和消息等，为用户定位是哪一个动作的哪一步失败。它不保证用同一个 error 包住每一个副作用，例如文档索引自己批级失败、全局任务错误、网络拓扑异常或内容未成功取回能有着不同范围。详情和错误只是响应字段，不能从一项有错误数字推出整个数据库回滚；也不能只看字段空值就认定所有底层内容已经提交。

### 处理中叠加与处理完成的顺序

调度器跑完工作后更新内存状态，并在 `tick` 中写任务结果、批结果和环境事务；当真正有完成或失败进度时结束处理视图并通知。查询如果在索引提交之后但任务表写入前，能见到文档或索引而任务仍为 processing 的窗口。另一些分类，例如中止或没有进展的情况，可以保留相应处理记录等再调度，不套用同一个直线状态机。`get_tasks_from_authorized_indexes` 的 `Processing` 覆盖与 `get_existing_batches` 的动态进度是当前视图输出，不是强制写回持久记录的动作，所以当一个 Task 正在处理时，同名批号可能在查询层临时出现。

失败和取消后重启时，只有对应路径能留下实际记录；若调度器出错或无进展，不会特意伪造一个结束状态。任务状态可以最终变终态，也可能被保留再试。不能用「时间开始过了」或「以前的进度100%」都统一视为最终可确认；要按对象查返回的 stage、status 与是否真的落盘。

### 流程如何一起筛出这批 UID

`get_task_ids` 并非一次扫描所有 JSON 来比较字段。先得到所有存储过的任务 IDs；UID 条件给位图交；批条件从任务、当前批、历史批关联取并集；Types、Index 用相应复合索引的并集。多次以不同值请求，就是合并多个 OR 值，或取地面集合的交。`from` 会按 reverse 约定移去另一个区间，然后剩余属性再收窄。

开始时间略有不同：如果带范围，活跃任务与不在活跃集的子集分开处理；非活跃部分通过持久时间返回，活跃的起点从当前批元数据找出。其它时间限制仍需要检查已经落下的时间。这样 Cursor 不需由 API 传送一个深层 SQL 语句才得到这些语义。不存在一种保证说，同一类任务匹配数与加工后的值在多次分开请求间恒等；重复用同一 Query 计算总数再分页，也只是接口更好的做法，不是加锁。

### 授权、分页和任务详情转换是不同的阶段

`get_tasks_from_authorized_indexes` 先调 `get_task_ids_from_authorized_indexes` 取当前索引权限下的结果，再取实际 Task 并加工内存状态。内部请求在有限索引权限下，不只交一个索引字段查询，还会去掉不能归属唯一索引的任务，以免仅通过无索引项漏出信息。同一个库才有检查，要求把授权条件放在列表和总数两处一致，不以总数比某页多就断定漏分页。

返回最后 `TaskView` 时，需要核对收到的记录数、reversed 顺序与筛选条件。列表中的 processing 起时或批号可来自不同内存来源，有些值是 `null` 因为尚未完成，有些来自错误请求，不能当成时间轴上等距离的点。例如批已经提交但任务未见成终态就恰好显示当前，下一次读取应是另一观测；若状态似乎回退了先看是否对不同 UID/批、错误或网络分支，不直接假定这实现了某种共识回滚。

### 统计口径和自动清场

`Queue::get_stats` 根据存储状态、内存处理 UID、类型和索引桶取计数。历史磁盘的 `Enqueued` 可能仍包括当前正在处理的成员，所以对应计数的查询要扣减这个交集；`Processing` 从内存计数；其它状态按持久集合。类型、索引统计来自具体位图；它们计数的是任务而不是文档或索引页。如果目标是把成功任务数与提交文档数相比较，必须去 Task details 取另一种口径，避免同名各种 successful 混在一起。

`cleanup_task_queue` 受 `max_number_of_tasks` 门限触发，取出成功、失败、取消等终态集合中的前若干项，如果至少两项，则登记一个新的 `TaskDeletion` 查询和这份 UID 集合。这个自动创建的任务也有自己的 ID，后面的删除执行才处理文件、任务元数据与相关批索引。如果只有 0 或 1 个可完成对象，代码先返回并保留现状，防止每次自己刚生成的删除任务成为唯一可删项而反复忙转。不要把数量阈值解释为总可以立即留下确定空队列。

### 订阅和限时等待只提供额外反馈

`scheduler.waker` 与 `ModifiedTasks` 等用于提醒有新改动，有些客户端等待由消息触发，但可用重查询更新观察；一次唤醒只是触发动作，不是为所有工作承诺相同提交。有的查看流程会按定时器刷新，有的由已建立的通道接受更新；外部客户端应遵循具体端点的等待响应约定。请求等待终止可因为已看见完成或错误，也可能仅收到当前进度就结束观察；后者不自动撤销或停止相应任务。查询、订阅和停止处理分别有自己的出口，不能拿它们的名字代替实际状态机。在离线环境，有些具体端点实现没有在本页源码范围内验证，不保证每个功能都提供固定推送或固定间隔。

内部索引并发的线程工作与这些查询的同步状态层次：字段写入可在 Long-running 操作期间更新进度、加锁的条件变量只协调确定的内部状态；用户应当在稳定的返回视图上检查进度并遵守客户端等待协议，不能直接从该示例推理别的集群锁或每个分片一定有相同当前进度。对一次局部加载而言，CPU 变化、统计周期和合并完成时点都可能使两次下钻状态不同，但不证明后台回滚了已经写入的数据。

## 一次操作里数据怎么变

先提交一个包含有效与无效文档的导入。用户很快收到任务 ID，此时可能只看到已入队。后台调度取得该任务，在得到相应批号与活动集合后，查询某任务即可临时显示处理中、起点和进度字段；批次自身也可查到某个动态进度和多个任务集合。原磁盘记录不一定已经按视图上的每一个覆盖字段改写，阶段性数字也可能从运行进度而来。接着任务执行并有阶段变化。若刚好只写到某段数据、随后进入收尾，索引的更新与任务结果所处时点也可能不一致。

任务执行完，状态通常按结果写入成功、失败或取消。一个任务即使失败，也可在 details 里保留校正后处理量；成功也不承诺同一业务请求的多个具体字段都符合人工期望。若失败，应保留未完整处理的信息；成功的回复说明该项任务确实返回了结果，并不校验业务方手工期望的每个数据字段。`error`、`duration` 与批号可以各自存在，不能把某个字段空缺当成另一个已经失败或完成。之后查询不再用同一输入视作仍在处理，时间和批成员不会凭空持久化到该动作从未提交的批次。

随着大量完成记录累积，达到清理阈值，调度器登记删除旧终态任务的独立动作。删除执行时移走旧任务及不再有用的文件、批元数据；从前按这个任务号查询不再得到原 JSON。这个变化不应被理解成删除了该任务曾经改过的文档。若用户要继续引用知识版本，就用内容标识或外部日志，而不是将任务号永久当作文档的代理键。任务已完成后，模型或应用还需检查命中段落来自哪个文档版本，不能只凭该任务现在显示成功就认定模型材料已使用同一版本。

## 关键取舍

- **静默任务表配即时内存视图，换读取时不强迫所有写都先成终态。** 常见查询需要看到正在运行的实际进展，于是叠加位置、状态、进度与批号；代价要区分临时构造值和持久字段，并处理跨内存、存储与索引的提交窗口。这样比一次性给全部过程打成一个事务点更透明，但也要求调用方不把 UI 几次刷新视为单次测试。
- **压缩 ID 集合与指定索引来筛选，省下逐条 JSON 解释。** 类型、索引、状态与取消关系可先交集再取 page；仅有某个结构化值则不做全表读取。历史批或特殊兼容字段增加逻辑，例如活动起点需要单独处理，统计需扣除对齐，不能只从名字猜每种字段的过滤效率与取值。
- **自动删除完成记录换有限容量，但操作动作与业务数据分离。** 保留原任务后必有查询成本，也有存储限制；终态删除能清历史，而用户更新文件与调度的真实结果留到合适时机。容量阈值、任务号追溯和内容留存不能互为保障，文档是否需要删除使用对应动作，模型上下文中的副本须另管。

## 边界与常见误解

- **“只要输入里有 error 或缺数，就是任务连文档都没处理；成功的数值是收到的原数，索引是一起全成或全回。”** 错误可在确认之前、构建或预备时发生；details 的收到数量、任务标成成功时的数量和其他数据实际版本要分开。一个导入任务可以失败却报告已处理条目，批又可含多个不同结果；取消、回滚、恢复重试需查具体策略。
- **“处理中任务查询没有批号或起时，是因为记录尚未开始执行，所以也没法查看动态进度。”** 查询会把当前内存活跃集合及批号起点覆到 TaskView，批视图对当前批补动态进度；这不是写入持久 Task 的全局操作。没有有效批和 ID 的已排队记录与正在执行对象不同，某个任务同时有不同的结果字段，仍需用有效 UID 查真正已写入的处理位置。
- **“过滤条件为空没结果就表示服务中不存在任务；所有统计的总数都与页面成功数一致。”** 相关性条件如取消来源不符合时可能返回空集，而权限也会约束可读任务。总数用去分页的原筛选重算，列表可只取一页；`get_stats` 扣减重叠后从不同桶加起来，这些不是直接查询文档的计数。无法看到记录不能证明存在被删或业务失败。
- **“删掉任务、删除关联文件、清理批次时间桶就等于删除被导入文档或已导出的内容。”** 自动清理生成新的删除任务，主要管理任务目录及文件、批集合引用；文档的删除、索引重建及用户保留备份有各自动作。模型或外部 RAG 又可能有独立副本，任务元数据消失不能给这些都作撤回承诺。

## 源码落点

- `crates/meilisearch-types/src/task_view.rs`：`TaskView`、`DetailsView`、`TaskView::from_task` 的未完成/完成字段与数据形状；`tasks/mod.rs` 的 `Status`、`Kind`；`batch_view.rs` 的 `BatchView` 与 `BatchStatsView`。
- `crates/index-scheduler/src/processing.rs`：`ProcessingTasks`、`start_processing`、`stop_processing` 与进度枚举；调度器在 `scheduler/mod.rs` 写入更新状态。
- `crates/index-scheduler/src/queue/tasks.rs`：`TaskQueue`、`get_task_ids`、`update_task` 与授权查询；同 crate 的 `queue/mod.rs` 提供 `Query`、`get_stats` 和 `cleanup_task_queue`。
- `crates/index-scheduler/src/queue/batches.rs`：`BatchQueue`、`get_batch_ids`、`get_existing_batches` 和当前批与磁盘成员混合的读取；`queue/tasks.rs` 及队列控制中既有任务索引，也有与 `query` 相关的分页、授权与统计实现。

## 参考

- [Meilisearch 任务公开视图](https://github.com/meilisearch/meilisearch/blob/main/crates/meilisearch-types/src/task_view.rs)：TaskView 和详情统计字段。
- [Meilisearch 调度器中的内存处理视图](https://github.com/meilisearch/meilisearch/blob/main/crates/index-scheduler/src/processing.rs)：当前批、活动任务与进度。
- [Meilisearch 任务队列查询](https://github.com/meilisearch/meilisearch/blob/main/crates/index-scheduler/src/queue/tasks.rs)：位图、取消关系、时间集合、授权、分页与临时状态覆盖。
- [Meilisearch 批次视图与统计](https://github.com/meilisearch/meilisearch/blob/main/crates/meilisearch-types/src/batch_view.rs)：处理中与终态批次的阅读结构。

## 与主核 / AI 的关系

一个模型调用平台查询文档更新时，看到来源任务处于 `processing` 或收到进度百分比，不足以让 RAG 把新版本送进当前上下文。回填程序应跟踪任务和取用的文档版本，统计任意中间条数，并在失败或重导时核实实际资料。当应用为用户展示进度、复习提示或动手更新任务时，也要保存本次完成的事实、期限和范围，而不以历史任务记录替代透明的业务撤销或真实查询成功。


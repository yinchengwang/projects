---
project: milvus
feature: coordinated-segment-dispatch
title: DataCoord：段、封存与压缩的全局调度
page_type: feature
schema_version: 2
refs:
  - path: internal/datacoord/services.go
    symbols: [AllocSegment, SaveBinlogPaths, UpdateSegmentStatistics, Flush, GetSegmentStates]
  - path: internal/datacoord/segment/manager.go
    symbols: [Manager, SegmentManager, AllocNewGrowingSegment, AllocNewGrowingSegmentRequest]
  - path: internal/datacoord/compaction/trigger_v2.go
    symbols: [CompactionTriggerManager, loop, handleTicker, notify, SubmitL0ViewToScheduler, SubmitSingleViewToScheduler, SubmitClusteringViewToScheduler]
  - path: internal/datacoord/compaction/inspector.go
    symbols: [Inspector, schedule, loopSchedule, isFull]
  - path: internal/datacoord/compaction/queue.go
    symbols: [PriorityQueue, CompactionQueue, Enqueue, Dequeue]
  - path: internal/datacoord/task/global_scheduler.go
    symbols: [globalTaskScheduler, Enqueue, schedule, pickNode, newNodeSlotHeap]
---

# DataCoord：段、封存与压缩的全局调度

## 先讲个场景

集群白天有持续写入：同一时间，某个集合刚从导入任务里得到一批新数据，另一些集合还在接收用户更新，还有查询节点正在读已写满的段。每个段的大小、增长速度和过期行比例都不一样。如果每个写节点自行决定何时刷盘、何时把几个段合成一个，它们便无法知道另一个节点是否正在重写同一份数据，也无法给查询侧稳定地解释结果。某一台机器快、另一台机器忙，自己动手的局部策略甚至会把工作堆到更忙的那一侧。

这页以当前源码为准，将三种容易混为一谈的动作分开：一段数据由谁创建并最终封存，协调者凭什么规划压缩，以及一个压缩任务何时真正落到执行节点。还需要特别纠正一种较旧的理解：在这个版本中新增写入段不是“RootCoord 发号、DataCoord 找一台空闲 DataNode 分包”的单一路径；执行侧先产生段身份，协调者登记元数据。因此这里的“调度”是一组由元数据与任务预算驱动的决策，而不是所有写入都走到同一个中央分配函数。

## 一句话职责

DataCoord 管的是段元数据、封存之后的可整理候选和压缩任务。新增记录经 `AllocSegment` 登记，规划由 `CompactionTriggerManager` 驱动，`Inspector` 按预算与互斥筛选，`globalTaskScheduler` 再按执行槽选节点。协调者判断“是否、何时、以什么任务”来做，节点负责读取、重写和写产物。

<figure class="wiki-viz" data-viz="milvus-coordinated-segment-dispatch-dispatch" data-kind="graph-relate" data-title="协调者到执行节点的指令指向"></figure>

## 机制是什么

<figure class="wiki-viz" data-viz="milvus-coordinated-segment-dispatch-seal-cloud" data-kind="step-machine" data-title="封存信号如何变成压缩任务"></figure>

### 元数据是协调者和执行者共同的边界

`AllocSegment` 检查健康状态、集合、分区、渠道和段 ID 参数，随后调用 `SegmentManager.AllocNewGrowingSegment`。这个构造函数接收已有 `SegmentID`，创建 Growing、L1 的初始记录并调用 `meta.AddSegment`。它不是根据负载计算一个新节点：分配的不是“数据该落到谁那里”的位置，而是把已经确定的段登记进协调元数据。`SaveBinlogPaths`、`UpdateSegmentStatistics` 等入口继续接收执行侧关于写盘、行数、大小和日志位置的信息，段的状态、体积与统计由此成为压缩决策的输入。

这里要区分“谁保管账本”和“谁搬运数据”。协调者不需要每插入一行就经手一次，也不必让查询节点猜哪些段还在增长。写入侧的原子性由各自的写入协议提供，协调者把完成事实汇入活跃、封存、垃圾或重写关系等记录。一个段被登记或被看见，并不意味着它的正文已经在一个本地内存数组里准备好。

### 从执行侧创建到协调者命名空间

看 `SegmentManager` 的接口注释比只看函数名可靠：它明确写着流式节点拥有增长段的生命周期，选择 ID、决定满与不满，并通过写路径报告封存，DataCoord 记录段。服务层 `AllocSegment` 的注释还保留“仅供 Streamingnode、未来可能弃用”的迁移期说明。因此服务名字虽然叫分配，当前实现的主要动作是接收、校验并记录已有的段 ID。这也是为什么把“总是存在向 DataNode 的空闲队列”当成核心机制会写错。

记录还需要与存储布局相容。对 StorageV3，注册时能算出 manifest 路径；`AddSegment` 的约束也说明启用段索引摘要的适用版本范围。段不是只记一个数字，它还带有集合、分区、渠道、模式版本等可判断兼容性的信息。后面的压缩要选择哪些旧产物应由新版本替代，依赖这些信息而不是只比较行数。

### 满、封存、可压缩是三张不同的表

满是一个写入进展问题：增长段写满之后，执行侧能够进入封存收尾流程并报告结果。封存是一个存储状态问题：数据边界和文件元数据需要足以让后续处理、索引和查询识别这份输入。可压缩是一个决策问题：即使数据已经完整，它也可能暂时没有值得整合的收益、没有满足策略选中，或没有预算运行。把三者缩成“到阈值就压缩”的流程图，会误认为所有封存一定立即产生任务。

源码里的核心材料是 `SegmentInfo`、驱动器观察的 `CompactionView`，以及已持久化的 `CompactionTask`。视图属于某种策略的判断结果，任务才携带计划 ID、输入段、结果段、参数和状态。输入段的存在与输出册没有被登记是不同观察，协调者既不能把一次规划访问当成完成的重写，也不能仅凭一个封存事件就认定产生了新的索引结构。

### 多类策略由各自的周期驱动

`CompactionTriggerManager.loop` 为 L0、聚类、普通归并、存储版本和 schema 推进准备独立 ticker。`handleTicker` 选择对应策略，检查启用状态和 inspector 是否已满，再调用 `pol.Trigger(ctx)` 获得按触发类型组织的视图。L0 关注删除日志及目标对象，聚类关注处理分区组织的视图，普通策略和迁移策略则是不同的触发器。这些类别共享执行与记账设施，但不共享同一个优先级判断，不能把某一类的到期条件当作所有压缩都需满足的规则。

`notify` 把不同触发类型交付给对应的提交路径。`SubmitSingleViewToScheduler` 等函数分配计划 ID，普通方案还会计算预计结果数量并预分配段 ID；L0 的输入是删除段，聚类任务则携带聚类键字段及分析任务身份。这些字段在任务对象上可见，因此同样叫“写文件”，不同任务形成的产物和后续动作并不一样。策略给出的是方案，提交入口把它翻译成可持久化、可恢复、可重试的任务。

### 调度预算约束了触发器，不只是约束正在跑的节点

`Inspector.isFull` 先看队列长度与容量，再看 `CompactionMaxTaskNum` 是否为正。启用这个上限时，它把排队与执行的数量相加。只要已经满，管理器本轮直接跳过策略触发，记录原因并等待下一周期。这样做的意义是限制压缩决策累积的速度，避免生产远大于执行能力时不断生成任务、占用预分配资源。它不保证每个集合的压缩都能立即启动，也不保证所有后台事件都会被缓存到以后。

进入 `schedule` 后，约束又细一层：L0 按渠道记录互斥，普通归并同时看渠道和标签，聚类看渠道和标签。某个任务开始执行后，另一任务若与它冲突，就会先从待执行队列取出以便检查，但暂时放回。所以队列并非单纯的到达顺序，取出互斥任务也不代表它已经运行或失败。互斥约束让同一份数据不会被同时投入两个产生冲突输出的计划；不同关系的候选可以在条件允许时并存。

### 任务被执行为什么还要调度器再挑节点

`CompactionInspector` 和 `globalTaskScheduler` 是两层。前一层负责从压缩队列与执行中集合中决定哪些任务可以占用本轮的名额；后一层把一般任务做成节点可执行的异步工作，并用执行槽约束投放。`globalTaskScheduler.Enqueue` 识别 Init、InProgress 与 Retry 等任务状态，分别加入待处理或运行中的集合。所有实际运行的工作并不都由 `CompactionTriggerManager` 直接指定某个 node，执行能力这个维度需要另一次选择。

`pickNode` 与可选节点一起判断容量，`pickNodeFromHeap` 返回执行者后扣掉使用的槽位。任务结果、超时和回收会让状态与名额回到新的观察中。协调者保存任务和段关系是为了重启后能追踪、重试或失败清理，并非一张永远新鲜的“某机器正在做什么”的缓存。因此计划已经生成、半成品尚未写妥、输入被新产物替代、旧段等待回收，都是不同的时点。

## 数据结构长什么样

### 从段身份到计划 ID 的三种对象

第一种是 `datapb.SegmentInfo` 的协调记录，装配时具有 ID、CollectionID、PartitionID、InsertChannel、NumOfRows、State 与 Level。`SegmentManager` 还把 StorageVersion、IsCreatedByStreaming、SchemaVersion 和 ManifestPath 放进去。随写入报告和统计更新，同一记录能反映体积、行数、日志与完成进展。协调者用它确定输入属于谁，判定哪些段能供后续任务选择，并用段关系追踪哪些旧产物已经被新产物或变更替代。

第二种是策略的 `CompactionView`。它不是存储文件，也不是下发任务，而是策略对“这些对象是否值得合并、依据是什么”的表达。普通策略有 MixSegmentView，L0 与聚类各有对象。管理器在其中生成计划参数，比如预计行数与大小、最大行数、聚类的期望行数等；任务名争取最高的灵活性，但实际值是各个提交函数从视图与策略配置中算出来的。前端图里的输入集合因此只是形状，不是一份实际运行的集合快照。

第三种是 `datapb.CompactionTask` 和内存中的运行任务。任务有 PlanID、TriggerID、Type、CollectionID、PartitionID、Channel、InputSegments、ResultSegments、PreAllocatedSegmentIDs 和 State。它还要把集合 schema、TTL、量级限制以及特定类型的参数一起带上；例如结果 ID 可能在规划时就被预留，但这不代表结果段已写入对象存储。持久化的任务供恢复和观察，调度器的工作项还包含上下文、重试与执行阶段。

### L0、普通归并与聚类为什么不用同一种明细

L0 提交使用删除段 ID 的列表，重点是带删除位置的广播与清理，通常不产生独立的新普通插入段；聚类计划带有 `ClusteringKeyField`、`AnalyzeTaskID` 和分区的预计切分参数；普通归并复用一段更直接的输入集合，为新的统一产物分配结果身份。三者放在一个队列中，但类型字段会比“全是段”更有解释力。出队必须看类型，预算、后来哪个 writer 来接以及完成后的元数据修订都不能不考虑类型而套用一套公式。

### 队列与执行表回答不同问题

`CompactionQueue` 用带优先级的工作项维护排队；`Inspector` 持有待执行任务队列和 `executingTasks`。`isFull` 同时观察两者：运行中集合的长度加上排队的长度是否越过阈值。互斥检查通常观察执行中的渠道与标签命名空间，而非所有运行进程；具体哪类排斥哪些操作写在调度分支里。运行任务对象可以异步接受结果，计划产生之后仍需要真实的 worker 执行与协调者确认。

## 怎么实现的

### 写入登记不从“寻找空闲节点”开始

从管理边界读代码：协调者接受的是执行侧已经知道的集合、分区、渠道和 ID。`AllocSegment` 为了兼容流式体系而保留入口，但在健康或参数不合法时直接拒绝，不创建空记录。正常分支构造 `AllocNewGrowingSegmentRequest`，由 `SegmentManager` 创建 `SegmentInfo`、设置 `Growing` 和 L1、调用 `AddSegment`，末尾返回一个克隆。这样调用者不能修改协调者内部保存的原对象以越过元数据锁；分配函数的责任结束于登记成功，而非追着某个执行者说“快写”。

`AddSegment` 有防重与锁语义：已存在同样 ID 时按已有对象返回，不在无提示的情况下生成第二份元数据。存储格式需要额外的 manifest 路径，将来读取会使用这份位置。段变成已封存及有日志信息后，其他服务能够据此观察到可供后续阶段使用的输入。更深一层恢复和快照有专门的修复路径，不只靠一条记录来推断数据已经完整；理解本页无需把所有路径当作普通写入顺序。

### 压缩触发器：先积分事实，再判断收益

调度器不会从空段直接创建归并任务。它先由各策略观察符合相关类型的段、删除日志和统计，在 `Trigger` 内将事实转成视图。L0、聚类、普通与版本相关策略常按不同节奏轮询，所以单次刷盘不一定导致某个普通归并马上出现；只有对应策略的观察与周期到来才有可能。如果某些迭代看着没有输出，实际可能处于没有被选中、被其他功能处理、指标还不足或预算暂用完的状态之中，而不仅是“等一会 machines 便会开始”。

`handleTicker` 先检查上下文、策略启用与预算，再从策略返回多个事件类型。代码先提交排序相关视图，再处理其他视图，因为正常索引等内容适合在整理后的段上进行。处理结果不是无条件复制成任务：`notify` 还要经过提交容量的门槛与类型对应的选择器。同为 L0 视图，也能因为集合不存在、集合为外部对象、获取集合失败等情况退出。此处的早退是正常控制分支，并非协调器进入无响应。

### 把策略视图翻成有限的执行计划

进入普通提交函数时，协调者已知选择的视图，接着获取集合、汇总输入行数、读取估计大小与最大行数。如果希望生成一个或若干结果，它会通过分配器申请计划和段 ID 范围，再由任务对象承载这些预置参数。聚类还会预先分配分析部分及输出身份，并把聚类键字段、期望切分等一并放进任务。结果段 ID 在运行前可能是空的或只是预留，不应当作产物表已完成提交的一个证据。

L0 提交是相对简洁的一条路径：申请计划 ID、读取集合、求输入行数，然后构造带渠道和删除位置的删除压缩任务。归并任务需要携带供执行者使用的 schema 与其他参数。两者最后都调用 `enqueueCompaction`，进入 inspector 的队列。规划已经计算或预留的身份不能推送不存在的输出到后续索引；后续要等实际文件和完成信息都合适。

### 队列的“空间”和“时间”是两套限制

`CompactionQueue.Enqueue` 在容量范围内接纳工作项，优先级的比较与交换存放到堆中；`Dequeue` 取当前优先项目。`Inspector.schedule` 先同步优先级器，再从队列选适合执行的工作项，建立 exclusions。当同渠道的 L0 目前已运行时，后来的 L0 不被立即启动；普通归并或排序对渠道与标签也有排他，聚类有自身的渠道与标签限制。这些排除项不是把任务删除，而是暂时放回队列，等运行集合变化时再观察。

所以“按优先级出队”与“已被调度执行”之间存在一层合规性筛选。即便某个候选有最高的优先级，也会因为渠道上的已有操作、执行名额或其他阶段关系被留待。它可能后来被较早的候选追上，也可能随着输入过期而失效。这里不能只看优先级字段推导实际完成次序，更不能认为队列的容量就是整台集群的并发上限。

<figure class="wiki-viz" data-viz="milvus-coordinated-segment-dispatch-deferred" data-kind="flow-chart" data-title="无可用资源时压缩任务如何等待"></figure>

### 一个任务持久化之后如何到机器上

队列中的人只是协调者侧的运行对象。若想查清它如何来到 DataNode，需要接上 inspector 调度到 `scheduler.Enqueue(t)` 这条分支。`globalTaskScheduler` 对每个任务通过 `GetTaskSlot` 读取开支，再交给节点选择逻辑；`pickNodeFromHeap` 通过可用的执行槽调整成本和再入堆。这样最空的节点不必通过遍历所有机器反复测试，增量扣减也不依赖一轮内反复扫描所有负担。守卫或选定的节点能满足它需要的槽位才会执行，资源不足的任务可以留在待处理状态。

普通后台任务有调度器自己的重试、时钟与检查；因此“一个 ticker 到点”只是触发入口，并不是从到点到将来成功完成的全部等待都由实验者设定的间隔控制。一旦分配给执行者，结果通过任务进度回传；重试时不一定生成第二个计划，可能沿用同一个任务去重新执行，失败也可能带着原因离开活动集。读源码应沿着任务生命阶段观察，不要将每次重试读成又一个独立压缩。

### 元数据完成与释放不能只看 worker 返回 nil

后续执行者确实完成了写盘并回报，协调者还要把新段登记、旧产物关系更新、索引和统计的可引用依据先后衔接。某次 RPC 成功不等于查询立刻能看到新段，更不等于旧文件可以删除：仍需满足可读、替代和被引用关系，才可进入清理。这一策略跨过压缩本体，本页只展示协调者与任务的连接，不把“生成方案”当作已完成事务。作为恢复的锚点，持久化处理过程允许新进程继续观察到待跑任务、不完整输出与输入仍被引用的状态。

### 当预算满了：暂停选择，而不是误判封存失败

若 `isFull` 返回真，`handleTicker` 直接返回，说明策略这一周期没有提交新工作量。已经提交而未执行的任务，如果尚未触发去重、过期清理或其他生命周期处理，可能仍在队中；尚没有候选的集合会等下一轮。忙节点场景里，若执行容量稍有释放，旧任务恢复后不会自动使所有资源都瞬间为空闲。已经做掉的预分配 ID 不意味着具备无限并发，可作为下一次限制选用的参考。

顺便对照旧机制：当前源码中增长段 IDs 不是统一的 DataCoord 中央分配命令，DataCoord 做记录、核对、压缩规划与分配任务；所以“没有空闲 DataNode 时，写路径是否有一个等待队列”不能简单回答存在或不存在。写入侧可能在仓库其他协议里遇到自己的背压、封存和恢复路径；本页没有从这段代码推导这些节点层具体 RPC 的阻塞条款。

## 一次操作里数据怎么变

以一次写入完成告知与后台压缩作为场景。开始只有正在增长的段，写入节点的批次并未因为协调者轮询而改变。完成阶段的写路径把结果与足够的信息报告给协调者，更新元数据里的行数、大小、日志和状态；统计和状态新变化让策略以后的观察有材料。此时可能只有完整性已知的段，还没有任何确定要运行的任务。

下一轮压缩时间到来，普通策略可能选中一个混合视图。`CompactionTriggerManager` 获取视图后，检查预算和互斥；若队列没空位，这一轮保持原状态。有空间时，提交入口生成计划身份并写入等待执行的 `CompactionTask`，底层队列持有调度工作项。协调者的元数据尚未变成“已经重写完毕”，数据文件也仍可能是先前那一组。

随后 inspector 观察渠道、标签与预算，选出任务并交给任务调度器。调度器根据任务槽选中节点；空闲节点扣去当前可用槽，开始执行。执行者读取输入、写阶段文件或输出，并报告进展。若过程中失败或被超时，任务状态记录原因，重试与回收逻辑可能回收此前的名额，这就是一次写入对应多次观测的原因。任务完成后，协调者的元数据需要明确的成功和产物确认；只有确认后的调度关系才是新的可引用分布。

查询侧的可见性仍是另一个时点。输入可能在新输出登记后暂时共存，以便查询既能从旧产物找到历史行，也能读新产物，而不是立刻消失。清理段时，协调者要考虑已有引用，再决定释放旧路径的容量。图里把后续将来放在“反馈”，是因为它必须遵守任务状态、统计与元数据关系，不能从单个回调就概括。对一次普通请求而言，封存完成甚至不是本次写入二元返回值的全部命题；这段如何消费这些事实，应读具体的写路径和状态条件。

## 关键取舍

**数据写在哪与是否值得整理分开计算。** 写者掌握本地吞吐和分段时机，协调者掌握全局可见性与整理计划。代价是很多决定靠元数据异步传播，需对“已写完”“可读”“可清理”分开建模；收益是写入不必等待全集群寻找最空的节点，单一协调者在重启后也有重建的依据。

**规则是多种策略而非一个容量开关。** 局部文件太小、清理日志、处理聚类或推进版本都可能产生不同任务。可以各设触发器并选适合的组合，但运行预算变成共享资源，并非每类都一定及时。优先与互斥共同保护输出语义，也意味着会有人等更久。

**预算放在任务生成旁边。** 防止长期满负荷时仍不断生成计划，比完全不限制注册低层任务直观一些；可是它不能证明任何具体候选都能有公平的等待时间。队列、停机与故障重试使名义的优先级并不是可观测的精确服务保证。对时限有要求的运维应观察任务和资源状态，而不是将回调滞后直接诊断为选段算法失效。

## 边界与常见误解

**“DataCoord 会给每次写入挑一台空闲 DataNode。”** 当前 `AllocSegment` 登记的是传进来的段 ID，流式节点承担创建与封存，注释甚至仍将入口视为迁移期兼容。不能用一个旧调度框图解释这段实现。

**“长了、满了，就自动有压缩输出。”** 满与封存只是事情之一，策略依赖于类别、观察和门槛，执行依赖于预算与互斥。封存之后可能还要等待，也可能是这种变化并不对应普通归并类触发。

**“有节点槽，任务就会立刻开始。”** 节点槽是执行阶段的一种约束。此前还有 inspector 的队列容量、总任务数及同渠道标签互斥，它们能在进入节点调度器之前让任务等待。

**“压缩会边读边永久删除输入。”** 计划任务的输入段是新产物的来源，不会再删掉原数据。旧段何时释放需等元数据和新引用可解释，不能由 worker 写完输出文件就推出磁盘已经清空。

**“触发失败说明被排除了，所以不必再次检查。”** 失败可能来自暂时缺少预算、冲突或操作不可用。另一些情况会退出本周期由后续重新触发，不能简单地把某次不成功缓存成永久不选中。

## 源码落点

| 文件 | 符号 | 作用 |
|---|---|---|
| `internal/datacoord/services.go` | `AllocSegment`、`SaveBinlogPaths` | 校验注册、观察与数据报告入口 |
| `internal/datacoord/segment/manager.go` | `SegmentManager`、`AllocNewGrowingSegment` | 按已有 ID 创建 Growing 元数据 |
| `internal/datacoord/compaction/trigger_v2.go` | `CompactionTriggerManager`、`handleTicker` | 策略周期、提交预算与触发路由 |
| `internal/datacoord/compaction/inspector.go` | `Inspector`、`isFull`、`schedule` | 总任务数、互斥与转入任务调度器 |
| `internal/datacoord/compaction/queue.go` | `CompactionQueue` | 有界优先任务队列 |
| `internal/datacoord/task/global_scheduler.go` | `globalTaskScheduler`、`pickNode` | 任务状态、执行槽和节点选择 |

## 参考

- [Milvus 源码：datacoord/services.go](https://github.com/milvus-io/milvus/blob/master/internal/datacoord/services.go)
- [Milvus 源码：datacoord/segment/manager.go](https://github.com/milvus-io/milvus/blob/master/internal/datacoord/segment/manager.go)
- [Milvus 源码：datacoord/compaction/trigger_v2.go](https://github.com/milvus-io/milvus/blob/master/internal/datacoord/compaction/trigger_v2.go)
- [Milvus 源码：datacoord/task/global_scheduler.go](https://github.com/milvus-io/milvus/blob/master/internal/datacoord/task/global_scheduler.go)

## 与主核 / AI 的关系

- **持续写入的全局整理**可以借鉴“生产者拥有封存，协调者拥有观察与计划”。主核若同时处理增量日志和批式索引，别把所有压缩操作做成在一条写事务的临界区内完成。
- **资源预算和输出语义必须分开看。** 工作资源不够时推迟生成任务，管的是过载；哪些输入能被替换，管的是结果正确性。二者共用阈值会让系统看似更忙、实际更难估计吞吐。
- **查询可见是独立状态机。** 只给索引或文件换一个新文件名没有完成新版本发布。应能从元数据说明旧文件为何仍能读，以及何时安全回收；这对基于向量的问答检索同样重要。
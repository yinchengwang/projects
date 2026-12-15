---
project: milvus
feature: compaction-trigger
title: 压缩策略触发：删除比、段状态与时间窗口
page_type: feature
schema_version: 2
refs:
  - path: internal/datacoord/compaction/policy/single.go
    symbols: [SingleCompactionPolicy, TriggerOneCollection, triggerSortCompaction, TriggerSegmentSortCompaction, MixSegmentView]
  - path: internal/datacoord/compaction/policy/helpers.go
    symbols: [HasTooManyDeletions, canTriggerSortCompaction, IsMixCompactionSelectable, GetExpectedSegmentSize, GetSegmentMaxRows, MinRowSize, RowCappedSize, PlanMaxSegmentRows]
  - path: internal/datacoord/compaction/policy/policy.go
    symbols: [CompactionTriggerType, TriggerTypeSegmentSizeViewChange, TriggerTypeSort, GetCompactionType, CompactionPolicy]
  - path: internal/datacoord/compaction/policy/l0.go
    symbols: [L0CompactionPolicy, activeCollections, GetActiveCollections, GroupL0ViewsByPartChan, OnCollectionUpdate]
  - path: internal/datacoord/compaction/trigger_v2.go
    symbols: [CompactionTriggerManager, handleTicker, handleSortSignal, loop, l0Ticker]
  - path: pkg/util/paramtable/component_param.go
    symbols: [SingleCompactionRatioThreshold, SingleCompactionDeltalogMaxNum, SingleCompactionDeltaLogMaxSize, L0CompactionTriggerInterval, SortCompactionTriggerCount]
---

# 压缩策略触发：删除比、段状态与时间窗口

## 先讲个场景

一批数据写进 Milvus 后，删除并不原地抹掉行，而是以 deltalog 的形式挂在段旁边；查询时再把删除位图叠加到索引结果上。随着删除积累，段里"物理还在、逻辑已删"的行越来越多，查询要读的无效数据也越来越多。什么时候该花一次 I/O 把这些行真正清掉？太早，写入与查询都被压缩任务抢资源；太晚，读放大与删除文件数量把延迟拖垮。

`datacoord` 给出的答案是一组"策略"（policy），每种策略负责一类触发条件：L0 段靠 `L0CompactionPolicy` 按删除段数量与时间窗口触发；L2 段靠 `SingleCompactionPolicy` 按删除比、deltalog 数量与删除文件总体积触发；新写入或聚类压缩写出的不可见段靠 sort 信号触发排序；碎片整理与强制合并另有策略。所有策略都实现 `CompactionPolicy` 接口，由 `CompactionTriggerManager` 用各自的 ticker 周期调用 `Trigger`，产出的 `CompactionView` 再按 trigger type 分派给执行器。

这里要纠正清单里两处措辞，否则会把机制讲反。第一，"段碎片过多"在这套代码里对应的不是段数阈值，而是 `HasTooManyDeletions` 的三条判定（deltalog 文件数、删除行占比、删除文件总体积）以及按段大小与行数上限规划的 mix 压缩——没有"段数超过 N 就压缩"这一条。第二，"低峰期批量处理"对应的是 active/idle 集合的区分与 inspector 满时跳过派发，而不是按一天中的时段调度；`L0CompactionTriggerInterval` 是周期性 ticker，不是"夜间窗口"。

## 一句话职责

`CompactionTriggerManager` 用一组 ticker 周期调用各 `CompactionPolicy.Trigger`，后者按删除比、deltalog 数量、段状态与 active/idle 时间窗口筛出候选段，包装成带 `CompactionTriggerType` 的 `CompactionView` 交给执行器；排序视图先于其他视图派发，inspector 满或被保护/不可写的段直接跳过。

## 机制是什么

### 它解决什么

**第一，把"哪些段该压缩"从执行器里剥出来。** 每种 policy 只回答"我现在有哪些候选视图"，不关心任务怎么执行、slot 怎么分配。`CompactionPolicy` 接口只有三个方法：`Enable()`、`Trigger(ctx)`、`Name()`。`Trigger` 返回 `map[CompactionTriggerType][]view.CompactionView`，一个策略可以一次产出多类视图——`SingleCompactionPolicy` 同时返回 single、invisible sort、visible sort 三类，这正是"排序先行"能在一处完成的原因。

**第二，用删除比与文件数同时把关。** `HasTooManyDeletions` 有三条并列判据：deltalog 文件数超过 `SingleCompactionDeltalogMaxNum`（删除写多批后文件数堆积，带来 IO 次数）、删除行数除以段行数达到 `SingleCompactionRatioThreshold`（int64 主键倾向于积累删除行计数）、删除文件总体积超过 `SingleCompactionDeltaLogMaxSize`（varchar 主键倾向于积累文件大小）。三条任一条命中就返回 true，且各自记一条 Info 日志说明命中了哪一种。这三条不是"同一种指标的三种写法"，而是分别对应三种不同的删除形态。

**第三，把"正在写入"的段排除在触发之外。** `canTriggerSortCompaction` 要求段是 `Flushed`、不是 L0、尚未排序、不是 importing、也不在 compacting。`TriggerOneCollection` 里的 single 候选同样要求 `IsFlushed`、`!IsCompacting`、`!GetIsImporting()`、level 为 L2、非 invisible、未被快照保护。这一组条件保证后台压缩不会去动还在写入的段——写路径正往里灌数据，半途合并会读到不一致的行集。

### 它不解决什么

- **不执行压缩。** policy 只产出视图，真正的计划生成、入队与执行在 `Submit*` 与执行器。
- **不保证每次触发都会产生任务。** `handleTicker` 在 inspector 满时直接跳过；`Trigger` 返回的空视图不会 notify；single policy 对外部集合、被阻塞的集合直接跳过。
- **不按自然时间段调度。** L0 的 active/idle 判定基于"最近是否有删除更新 + 被读了多少次 + 距上次刷新多久"，不是"凌晨两点才压缩"。
- **不决定输出段大小。** `GetExpectedSegmentSize` / `GetSegmentMaxRows` 只是提交计划时的配置计算，writer 的切段由计划快照决定。
- **不处理手动压缩的许可判定。** `ManualTrigger` 是另一条入口，外部集合直接返回参数错误。

### 上下游是谁

- **上游**：`CompactionTriggerManager.loop` 里六个 ticker 与一个 sort 信号通道；`OnCollectionUpdate` 在新增 L0 段时通知 active 集合。
- **下游**：`m.notify(ctx, triggerType, views, capped)` 把视图转成任务；`GetCompactionType()` 把 trigger type 映射成 `datapb.CompactionType`（L0 三种 → Level0DeleteCompaction，SegmentSize/Single/ForceMerge/StorageVersion → MixCompaction，Sort → SortCompaction，Clustering → ClusteringCompaction）。
- **邻居**：`datacoord/targets` 的目标协调器、`index.FilterInIndexedSegments`（`IndexBasedCompaction` 开启时先过滤已建索引的段）、`meta.SegmentChangeCompactionExclusions` 与 `GroupSortCandidates` 的段变更排除集合。

<figure class="wiki-viz" data-viz="milvus-compaction-trigger-matrix" data-kind="matrix-grid" data-title="触发条件与动作的判定矩阵"></figure>

## 数据结构长什么样

### CompactionTriggerType：十一种触发类型

`CompactionTriggerType` 是 `int8` 枚举，从 `TriggerTypeLevelZeroViewChange = iota + 1` 开始，依次为 L0 ViewChange、L0 IDLE、L0 Manual、SegmentSizeViewChange、Clustering、Single、Sort、ForceMerge、StorageVersionUpgrade、BumpSchemaVersion。`GetCompactionType()` 把它收敛成五种 `datapb.CompactionType`，`String()` 给出日志里的名字。注意 L0 的三种触发类型映射到同一种压缩类型，Sort 独立成一类——这意味着"为什么触发"与"执行什么"是多对一关系，日志里的 trigger type 比任务类型信息更细。

### CompactionPolicy 接口与策略注册表

接口只有三个方法，但 `CompactionTriggerManager` 用一个 `policies map[TickerType]CompactionPolicy` 把它们按 ticker 类型注册：`L0Ticker`、`ClusteringTicker`、`SingleTicker`、`BumpSchemaVersionTicker`、`StorageVersionTicker`，`EnableTargetBasedCompaction` 开启时再加 `TargetTicker`。`handleTicker` 先查注册、再查 `Enable()`、再查 `inspector.isFull()`，三道门都过才调 `Trigger`。这个顺序很关键：策略的 `Enable` 可能读 paramtable，满负荷时不该白做一次扫描。

### SingleCompactionPolicy 与 MixSegmentView

`SingleCompactionPolicy` 持有 `Meta`、`IndexMeta`、`allocator`、`handler` 四个字段。`TriggerOneCollection` 返回五元组 `(views, invisibleSortViews, visibleSortViews, triggerID, err)`；`Trigger` 把所有集合的结果汇总进两个 map 键：`TriggerTypeSingle` 与 `TriggerTypeSort`（后者是 invisible 在前、visible 在后）。每个候选段被包成 `MixSegmentView`，它实现 `view.CompactionView`，字段是 `Label`、`Segments`、`CollectionTTL`、`TriggerID`；`GetTotalSize()` 用 `view.SumSegmentSize` 累加，`Append()` 允许把多个段视图并进一个视图。排序视图之所以单列，是因为 `handleTicker` 会先 notify 它们：mix 压缩与建索引只吃已排序的段。

### L0 的 activeCollections 时间账本

`activeCollections` 是一个带 `sync.RWMutex` 的 map，每个 `activeCollection` 有 `ID`、`LastRefresh time.Time`、`ReadCount *atomic.Int64`。`OnCollectionUpdate` 调 `Record` 新建或刷新条目（刷新时 `LastRefresh = now`、`ReadCount.Store(0)`）；每次 L0 tick 对每个 active 集合调 `Read`，当 `ReadCount >= 3` 且距上次 `LastRefresh` 超过 `3 * L0CompactionTriggerInterval` 时，把这个集合从 active 里删除，视为 idle。随后 `Trigger` 用 `lo.Difference(activeColls, lo.Keys(latestCollSegs))` 计算 idle 集合——注意这个差集方向得到的是"缓存里有但当前没有可压缩段的集合"，`ClearMissCached` 把它们清掉；真正用来分类的是 `idleCollsSet`，它包含 active 缓存里、且仍有 L0 段的那些集合之外的集合。活动集合产出 `TriggerTypeLevelZeroViewChange`，空闲集合产出 `TriggerTypeLevelZeroViewIDLE`，两者分别派发，避免空闲集合的 L0 压缩抢占活跃写入的资源。

### MixSegmentView 的视图契约

`view.CompactionView` 接口要求实现 `GetGroupLabel`、`GetSegmentsView`、`GetTotalSize`、`GetCollectionTTL`、`Trigger`、`ForceTrigger`、`ForceTriggerAll`、`GetTriggerID`。`MixSegmentView` 实现它们，但 `ForceTrigger`、`ForceTriggerAll` 直接 panic——这两个方法在这个视图上不会被调用，属于接口要求的占位实现。`GetTotalSize` 用 `view.SumSegmentSize(v.Segments)` 累加所有段视图的大小，`Append` 可以把多个段视图并进一个视图。视图里带着 `CollectionTTL`，这样提交计划时不必再回查集合属性；`TriggerID` 由 `allocator.AllocID` 分配，用来把一次触发产生的多个任务关联起来。

### 段视图的来源与标签

`view.GetViewsByInfo(segment)` 把 `meta.SegmentInfo` 转成 `SegmentView`，其中 `Label` 是 collection-partition-channel 三元组。`GroupL0ViewsByPartChan` 正是用 `segView.Label.Key()` 做分组键，保证同一通道同一分区的 L0 段被归到一起——L0 压缩要按删除位点与目标段对齐，跨通道混在一起没有意义。single 侧用 `meta.GetSegmentsChanPart` 拿到同样按通道分区组织的结构，两种策略共享"按通道分组"的视图布局，但过滤条件完全不同：L0 只看 level=L0 且位点够早，single 只看 level=L2 且删除够多。

### 触发类型与派发优先级

`m.notify` 的第一个调用固定是 `TriggerTypeSort`，且 `capped=true`；之后才遍历其他 trigger type。这个顺序写死在 `handleTicker` 里，不依赖 map 的遍历顺序——因为 Go 的 map 遍历是随机的，若排序也混在循环里，就有可能晚于其他视图派发，破坏"先排序后压缩"的前置关系。`TriggerTypeSort` 在循环里被显式跳过，正是为了防止重复派发。这是一个由代码顺序而非数据结构保证的不变量，读源码时容易漏掉。

### 判据常量的可调来源

`HasTooManyDeletions` 的三条判据分别读 `SingleCompactionDeltalogMaxNum`、`SingleCompactionRatioThreshold`、`SingleCompactionDeltaLogMaxSize`，`triggerSortCompaction` 的 visible 限量读 `SortCompactionTriggerCount`，L0 的静默判定读 `L0CompactionTriggerInterval`，它们都在 `pkg/util/paramtable/component_param.go` 里声明为 `ParamItem`。这意味着调整阈值不需要重启协调节点，但每条判据读到的是触发那一刻的值——同一轮扫描里不同集合可能看到不同阈值（若期间发生了刷新），代码没有对一次 Trigger 做快照。

<figure class="wiki-viz" data-viz="milvus-compaction-trigger-curve" data-kind="curve-plot" data-title="删除比阈值与读放大、写放大之间的权衡"></figure>

## 怎么实现的

### 第一步：loop 用 ticker 驱动，sort 走信号通道

`CompactionTriggerManager.loop` 建六个 ticker：`l0Ticker`（`L0CompactionTriggerInterval`）、`clusteringTicker`、`singleTicker`、`storageVersionTicker`（后两者都读 `MixCompactionTriggerInterval`）、`bumpSchemaVersionTicker`、`targetTicker`。`select` 里除了六个 ticker 分支，还有 `case segID := <-meta.GetStatsTaskChSingleton()` 走 `handleSortSignal`。这说明排序压缩不是靠周期轮询发现的，而是段 flush 完成或聚类压缩写出后由 stats task 通道主动报信——"新段写好了，来排一下序"是事件驱动，其余触发是周期驱动。

### 第二步：handleTicker 的三道门与排序先行

`handleTicker` 先查 `m.policies[tickerType]` 是否存在，再查 `pol.Enable()`，再查 `m.inspector.isFull()`（满时记一条按 10 次/秒限频的 RatedInfo），然后才 `pol.Trigger(ctx)`。拿到 events 后，第一件事是 `m.notify(ctx, TriggerTypeSort, events[TriggerTypeSort], true)`——排序视图先派发且 capped；随后遍历其他 trigger type，跳过 Sort 与空视图，逐个 notify。注释写明原因："mix compaction and index builds only take sorted segments"。这保证一个刚写出的段在混压/建索引之前先完成排序。

### 第三步：single policy 遍历集合，跳过被阻塞者

`SingleCompactionPolicy.Trigger` 先取 `CollectionsForPreparation`，逐集合检查 nil、external、`IsCollectionCompactionBlocked`。被阻塞的典型原因是未加载的受保护快照 RefIndex（`IsCollectionCompactionBlocked` 的日志原文）。然后调 `TriggerOneCollection(ctx, id, false)`；单集合失败只记 Warn，不让整个扫描失败——除非 `ctx.Err()` 非空。这个"一个集合坏了不影响其他集合"的策略在批处理里很常见。

### 第四步：TriggerOneCollection 的候选过滤

`TriggerOneCollection` 先取 collection、TTL、分配 triggerID，再调 `triggerSortCompaction` 拿排序视图。若集合关闭了自动压缩（`IsCollectionAutoCompactionEnabled` 为假），直接返回空 single 视图与已算好的排序视图——**排序不依赖自动压缩开关**，因为它是 mix 压缩与建索引的前置条件。single 候选由 `meta.GetSegmentsChanPart` 配合过滤函数筛出：`IsSegmentHealthy`、`IsFlushed`、`!IsCompacting`、`!GetIsImporting()`、level 为 L2、非 invisible、未被快照保护。若 `IndexBasedCompaction` 开启，还要 `index.FilterInIndexedSegments` 把已建索引的段剔掉。

### 第五步：HasTooManyDeletions 的三条判据

对每个候选段调 `HasTooManyDeletions`：先 `EnsureStats()` 拿到统计，取 `DeltaBinlogCount`、`DeleteNumRows`、`DeltaBinlogSize`。第一条 `deltaLogCount > SingleCompactionDeltalogMaxNum`：删除文件数多意味着加载时要打开更多文件。第二条 `float64(totalDeletedRows)/float64(segment.GetNumOfRows()) >= SingleCompactionRatioThreshold`：默认阈值 0.2（从集成测试的注释可见），删除行占比达到两成就排压缩。第三条 `totalDeleteLogSize > SingleCompactionDeltaLogMaxSize`：varchar 主键的删除条目更大，按行数比例判会漏掉它。三条命中任意一条都返回 true，日志分别标注"delta log count exceeds threshold"、"deleted entities rows proportion exceeds threshold"、"total delete entries size exceeds threshold"。

### 第六步：canTriggerSortCompaction 把不可写段挡在外面

`canTriggerSortCompaction` 要求五个条件同时成立：`State == Flushed`、`Level != L0`、`!IsSorted && !IsSortedByNamespace`、`!IsImporting`、`!IsCompacting`。这段判定服务两处：一是 `triggerSortCompaction` 的批量筛选，二是 `TriggerSegmentSortCompaction` 的单段信号入口。后者在判定失败时记一条 Warn，把 state、level、isSorted、isNamespaceSorted、isImporting、isCompacting、isInvisible 全部打进日志——排障时一眼能看出是哪个条件挡住了排序。已被排序的段不再排，正在导入的段不排，正在压缩的段不排，L0 段交给 L0 压缩而不是排序。

### 第七步：排序视图分 invisible 与 visible 两拨

`triggerSortCompaction` 先查 `EnableSortCompaction`，再用 `SegmentChangeCompactionExclusions` 与 `GroupSortCandidates` 取排除/强制集合，选出可触发的段后用 `lo.GroupBy(seg, seg.GetIsInvisible())` 分成两组。invisible 视图全部收下（聚类压缩的输出必须排完才能解锁任务），visible 视图用 `SortCompactionTriggerCount` 限量（循环里 `if i > ... { break }`）。`Trigger` 把两组合并成 `append(invisibleSortViews, visibleSortViews...)`，于是 `handleTicker` 里排序先行的顺序也自然把不可见段排在前面。

### 第八步：sort 信号的 capped 判定

`handleSortSignal` 收到段 ID 后调 `TriggerSegmentSortCompaction`；若返回 nil 记 Warn。随后取段，判断 `clusteringOutput = seg.GetIsInvisible() && seg.GetCreatedByCompaction()` 与 `groupOutput = GroupSortCandidates[...][segID]`。notify 的 capped 参数是 `!clusteringOutput && !groupOutput && m.singlePolicy.Enable()`：聚类输出与分组强制排序不受上限约束（否则可能死锁），普通 flush 段的排序在自动压缩关闭或 inspector 满时会被限流。注释明确"capped sort of a flushed segment is left to the sort sweep"。

### 第九步：L0 的分组与时间窗口

`L0CompactionPolicy.Trigger` 用 `GetCompactableSegmentGroupByCollection` 拿最新可压缩 L0 段，按 active/idle 分类后调 `GroupL0ViewsByPartChan`。它按 `Label.Key()`（collection-partition-channel）把 L0 段分组，每组用 `GetEarliestStartPositionOfGrowingSegments` 取最早 growing 段位置作为 `LatestDeletePos`，只收纳 `DmlPos.Timestamp <= LatestDeletePos.Timestamp` 的段——删除位点早于最早 growing 段，说明这些删除已经能被 growing 段看到，合并才有意义。这个位置过滤是 L0 触发特有的，single 策略没有。

### 第十步：触发类型到任务类型的映射

`CompactionTriggerType.GetCompactionType()` 是最终收口：L0 ViewChange/IDLE/Manual → `Level0DeleteCompaction`；SegmentSizeViewChange/Single/ForceMerge/StorageVersionUpgrade → `MixCompaction`；Clustering → `ClusteringCompaction`；Sort → `SortCompaction`；BumpSchemaVersion → `BumpSchemaVersionCompaction`；未知值也落到 `MixCompaction`（兜底）。`ManualTrigger` 按请求参数分派：给了 targetSize 走 forceMerge、isL0 走 L0 Manual、isClustering 走 clustering；外部集合直接返回参数错误。手动触发与自动触发共用同一套 view → task 提交链。

<figure class="wiki-viz" data-viz="milvus-compaction-trigger-flow" data-kind="flow-chart" data-title="触发评估时跳过正在写入段的分支"></figure>

## 一次操作里数据怎么变

看一个混合场景：集合 C 有一个 L2 段 S（1000 行、200 行被删、4 个 deltalog 文件、删除文件总体积 2 MB）和一个刚 flush 的不可见段 G，两个段的 channel/partition 相同。默认配置 `SingleCompactionRatioThreshold = 0.2`、`SingleCompactionDeltalogMaxNum` 与 `SingleCompactionDeltaLogMaxSize` 取默认值。

| 步 | 事件 | 策略侧状态 | 下游动作 |
|---|---|---|---|
| 0 | S 的删除累积到 200 行 | 统计里 DeleteNumRows=200 | 尚无任务 |
| 1 | `OnCollectionUpdate` 因新 L0 段被调用 | activeCollections 记下 C，ReadCount 归零 | — |
| 2 | singleTicker 到点 | handleTicker 过三道门，调 single.Trigger | — |
| 3 | TriggerOneCollection 检查 C | 非 external、未被阻塞、自动压缩开启 | 继续 |
| 4 | 过滤段 | S 满足 Flushed/L2/非 importing/非 compacting/非 invisible | 进候选 |
| 5 | HasTooManyDeletions(S) | 200/1000=0.2 达阈值；文件数也超 | 命中 |
| 6 | 包成 MixSegmentView | TriggerID 分配，CollectionTTL 写入 | 放入 TriggerTypeSingle |
| 7 | G 的 sort 信号到达 | canTriggerSortCompaction 通过（Flushed、非 L0、未排序） | invisible sort 视图 |
| 8 | notify | 先派 Sort（capped=false，聚类输出例外），再派 Single | 两类任务入队 |

第 4 步与第 6 步之间有一处值得停留：`index.FilterInIndexedSegments` 若开启，会先按索引状态过滤候选。一个已建索引但删除很多的段可能因此被剔出 single 候选——这是为了避免在索引上做重复压缩，代价是这类段要等索引侧自行处理。日志里若看到"删除比达标却没压缩"，先查 `IndexBasedCompaction` 开关，再查段是否被快照保护。

第 5 步的三条判据是"或"关系。本例里删除比恰好 0.2、deltalog 文件数也超阈值，两个条件同时命中；日志会记两条 Info，但视图只生成一个——`HasTooManyDeletions` 一旦命中就返回 true，循环里只 append 一次 `MixSegmentView`。所以"日志条数"不等于"任务数"，排障时别把两条 Info 当成两个候选段。

再看时间窗口。若 C 之后长时间没有删除更新，每次 L0 tick 都会对 C 调 `Read`：`ReadCount` 累加到 3 且距 `LastRefresh` 超过 `3 * L0CompactionTriggerInterval` 时，C 被从 active 缓存删除。下一次 `Trigger` 里 `idleCollsSet` 包含 C，C 的 L0 视图被归到 `TriggerTypeLevelZeroViewIDLE`。这不是"到了夜间就压缩"，而是"这个集合安静了足够久，可以便宜地做一次 L0 合并"。活跃集合的 L0 走 ViewChange，立刻处理；安静集合走 IDLE，错峰处理——这就是代码里"低峰期批量"的真实含义。

最后看 inspector 满的情况。若第 2 步时 `m.inspector.isFull()` 为真，`handleTicker` 直接返回，连 `pol.Enable()` 之后的 `Trigger` 都不会调用；本例的 S 与 G 都不会产生任务，要等下一个 ticker。但 G 的 sort 信号走的是 `handleSortSignal`，不经过 `handleTicker`——它仍会调 `TriggerSegmentSortCompaction`，只是 capped 参数为true，可能被任务上限限流。两条入口的限流语义不同，这是"排序优先"在实际代码里的最后一层保证：即便 inspector 满，排序信号至少还有一次机会。

## 关键取舍

**源码事实：** `HasTooManyDeletions` 用文件数、删除比、删除体积三条"或"判据，默认删除比阈值 0.2；`canTriggerSortCompaction` 同时排除 L0、importing、compacting、已排序与未 Flushed 段；`triggerSortCompaction` 把 invisible 视图全收、visible 视图按 `SortCompactionTriggerCount` 限量；`handleTicker` 在 inspector 满时跳过；L0 的 active/idle 判定基于 `ReadCount >= 3` 与 `3 * L0CompactionTriggerInterval`，不是自然时段。

**架构推论：**

- 多策略共用 `CompactionPolicy` 三方法接口，新增触发类型只需注册 ticker 与实现 Trigger；代价是触发逻辑分散在多个 policy 文件里，要看全貌必须读 `policy.go` 的枚举映射与 `trigger_v2.go` 的派发顺序。
- 排序视图先于其他视图派发，保证 mix 压缩与建索引只吃已排序段；代价是 sort 任务优先占用 inspector 槽位，删除很多的段可能要多等一轮。
- 三条删除判据用"或"而非"与"，覆盖 int64 与 varchar 两种主键的不同积累形态；代价是日志里同一段可能出现多条命中信息，容易被误读成多个任务。
- active/idle 用访问次数与静默时长近似"低峰期"，不需要外部负载信号；代价是"安静"不等于"系统空闲"，一个没人查的冷集合也可能在业务高峰被判为 idle。

## 边界与常见误解

- **误解一：清单里的"段碎片过多"指段数量超过阈值就压缩。** 源码没有这条判据；实际是删除比、deltalog 文件数、删除体积三条，加上按段大小/行数规划的 mix 压缩。
- **误解二："低峰期"是按自然时段调度。** 不是。L0 的 active/idle 由 `ReadCount` 与 `3 * L0CompactionTriggerInterval` 决定；inspector 满时跳过派发，但那是容量保护，不是时段调度。
- **误解三：正在写入的段也会被评估压缩。** 不会。`IsSegmentHealthy`、`IsFlushed`、`!IsCompacting`、`!GetIsImporting()` 把 growing 与 importing 段挡在 single 候选外；sort 侧另有 `canTriggerSortCompaction`。
- **误解四：删除比达标就一定排上压缩。** 不一定。`IndexBasedCompaction` 开启时已建索引段会被过滤；段被快照保护、集合被阻塞、inspector 满、自动压缩关闭（single 侧）都会跳过。
- **误解五：排序也受自动压缩开关控制。** 批量 sort 在 `EnableSortCompaction` 关闭时不产出；但聚类输出与 `GroupSortCandidates` 的强制排序通过 `scheduleRequiredGroupSort` 与 capped=false 绕过自动压缩开关和任务上限，避免死锁。
- **误解六：L0 全部可压缩段都会进视图。** 不会。`GroupL0ViewsByPartChan` 只收纳删除位点早于最早 growing 段的那些 L0 段，晚于该位点的删除当前 growing 段还看不到。
- **误解七：一条命中日志对应一个压缩任务。** 不是。`HasTooManyDeletions` 三条判据可同时命中并各记一条 Info，但只生成一个视图。
- **误解八：`Trigger` 一返回就立刻执行压缩。** 不是。视图经 `notify` 变成任务，还要经历计划生成、入队、slot 分配；`handleTicker` 在 inspector 满时连 Trigger 都不会调。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `internal/datacoord/compaction/policy/policy.go` | `CompactionTriggerType` / `GetCompactionType` | 十一种触发类型到五种任务类型的映射 |
| `internal/datacoord/compaction/policy/single.go` | `SingleCompactionPolicy` / `TriggerOneCollection` | 删除比触发与排序视图的生成 |
| `internal/datacoord/compaction/policy/helpers.go` | `HasTooManyDeletions` / `canTriggerSortCompaction` | 三判据与段状态过滤 |
| `internal/datacoord/compaction/policy/l0.go` | `L0CompactionPolicy` / `activeCollections` | active/idle 时间账本与按位点分组 |
| `internal/datacoord/compaction/trigger_v2.go` | `CompactionTriggerManager` / `handleTicker` | ticker 驱动、三道门与排序先行 |
| `pkg/util/paramtable/component_param.go` | `SingleCompactionRatioThreshold` | 删除比阈值等可调参数 |

## 参考

- [Milvus compaction 策略源码](https://github.com/milvus-io/milvus/tree/master/internal/datacoord/compaction/policy)
- [Milvus compaction 文档](https://milvus.io/docs/compaction.md)
- [Milvus 源码仓库](https://github.com/milvus-io/milvus)

## 与主核 / AI 的关系

触发策略回答的是"后台维护什么时候做"这个问题。主核 `engine/db/` 的 autovacuum 用阈值与间隔两个旋钮决定何时清理死元组，并把"哪些表该清"建在统计信息上；Milvus 把它拆成多个 policy，每个 policy 有自己的判据与视图类型，再由 trigger manager 统一调度。两者都把"维护动作"与"正常请求"隔离开，避免前台延迟被后台任务打穿。

对 agent 工程有三条可搬用的经验：其一，把"触发条件"建模成实现统一接口的策略，而不是散落在调度器里的 if-else，新增条件时不必改调度主干；其二，判据用"或"覆盖不同数据形态，但要在日志里区分是哪条命中，否则多判据会变成不可观测的黑盒；其三，给关键前置动作（这里是排序）独立的优先通道，并在容量满时明确保留它的入口，避免依赖链被容量保护切断。

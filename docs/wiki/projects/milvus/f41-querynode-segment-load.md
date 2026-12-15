---
project: milvus
feature: querynode-segment-load
title: QueryNode 段加载：从目标清单到内存列与可见视图
page_type: feature
schema_version: 2
refs:
  - path: internal/querynodev2/services.go
    symbols: [LoadSegments, loadDeltaLogs, reopenSegments]
  - path: internal/querynodev2/segments/segment_loader.go
    symbols: [segmentLoader, Load, prepare, loadSegmentFunc, waitSegmentLoadDone, LoadSegment, loadSealedSegment, loadingSegments]
  - path: internal/querynodev2/segments/state/load_state_lock.go
    symbols: [LoadStateLock, StartLoadData, loadStateEnum, PinIf]
  - path: internal/querynodev2/qnview/segment_resource_manager.go
    symbols: [SegmentResourceManager, Acquire, prepareView, validateSnapshot, prepare, segmentBinding]
  - path: internal/querynodev2/qnview/query_lease.go
    symbols: [QueryViewLease, AcquireReadyView, acquireReadyView]
  - path: internal/querynodev2/segments/segment.go
    symbols: [ReleaseSegmentData, StartLoadData]
---

# QueryNode 段加载：从目标清单到内存列与可见视图

## 先讲个场景

你调用 `LoadCollection`，协调层把集合的目标切成一份段清单下发给查询节点。每个段带着 SegmentLoadInfo：段 ID、集合与分区 ID、字段 binlog 路径、索引信息、manifest 路径、行数、水位与版本号。查询节点拿到这份清单后要做一件事——把对象存储里的不可变文件读进内存，建成可查的列与索引，然后才让查询流量看到它。

这件事远不止"读文件"三个字。同一份清单可能同时到达多个节点，有些段已经在别的请求里加载中，有些段刚被加载完；申请的资源可能不够，必须排队；单个段加载要开 manifest、筛索引、读列、建索引、补 delta、补 entry number，任何一列失败都不能让这个段半对外；最后，即使段已在内存里，查询视图没到 Ready 状态前它仍不可见。这一页就沿 `LoadSegments` 一路拆到 `AcquireReadyView`，把"从清单到内存列再到可见视图"的完整链路讲清楚，重点放在三个问题上：为什么加载失败要整集重试、为什么部分加载不会半对外、以及渐进加载期间查询为什么只用就绪部分。

## 一句话职责

`QueryNode.LoadSegments` 按 load scope 分发加载请求，`segmentLoader.Load` 过滤已加载/加载中段、预留资源、并行 `LoadSegment` 把段文件读进内存并建列缓存；段的加载状态由 `LoadStateLock` 约束为 OnlyMeta→DataLoading→DataLoaded 单向迁移，查询侧再由 `SegmentResourceManager` 按清单准备物理段、`AcquireReadyView` 只放行 Ready 视图对外服务。

## 机制是什么

### 两条加载通道，不是一条

Milvus 里"段加载"其实有两套并存的机制，理解这一点是读懂全页的前提。第一套是经典的 `segmentLoader.Load` 通道：`LoadSegments` 收到请求后直接调 `node.loader.Load(ctx, collectionID, SegmentTypeSealed, version, infos...)`，加载器按段申请资源、建 `LocalSegment`、读 binlog、建索引，完成后把段 `Put` 进 `manager.Segment`，查询通过段管理器直接访问。第二套是 QueryView 通道：协调层下发的是一份带版本与 manifest 版本的目标视图，查询节点把它交给 `SegmentResourceManager.Acquire`，由资源管理器按 binding 懒加载物理段，查询只通过 `AcquireReadyView` 拿到 Ready 视图的 lease 才能执行。

这两套通道在同一份源码里共存：`services.go` 的 `LoadSegments` 同时具备 `NeedTransfer` 转发、`loadScope` 分发（Delta 只加载删除日志、Stats/Reopen 只重开段、Full 才真正读数据）、以及直接 `loader.Load`。本页以经典通道为主线（它最直接体现"按清单读文件建列"），再用一节讲 QueryView 通道的状态与可见性——因为选题的"清单"与"整集重试"在两套通道里都有对应物，不能只讲一半。

### 请求级校验先于任何 I/O

`LoadSegments` 在真正加载前做三件事：检查节点健康（`node.lifetime.Add(merr.IsHealthy)`）、检查索引（集合有向量字段但没带 `IndexInfoList` 就返回索引未找到）、把 binlog 的 `MemorySize` 为零的项回落到 `LogSize`。第三件是个很实用的兜底：老版本元数据里 binlog 只记了日志字节数没记内存估算，加载器做资源预算时必须有个非零值，否则会低估内存。这三步全部通过才进入分发，任何一步失败都以 `merr.Status` 返回，不触碰对象存储。

### "整集重试"的真实含义

清单里的一段失败，为什么整集重试？答案在 `segmentLoader.Load` 的并行模型里：它先用 `prepare` 过滤掉已加载与加载中的段，把剩下的 `infos` 作为一个批次交给 `ProcessFuncParallel` 并发加载，再用 `waitSegmentLoadDone` 等待**所有原始段**（包括被过滤掉的）都达到终态。如果某个段在等待期间状态是 `failure`，`waitSegmentLoadDone` 返回 `WrapErrSegmentLack`，整次 `Load` 失败。也就是说，请求粒度是"一批清单"，不是"单段"——单段失败会让整批返回错误，协调层只能重新下发整批清单；而重新下发时，已经成功的段被 `prepare` 过滤掉、加载中的段通过 `loadResult.done` 等待复用，不会重复读文件。这就是"整集重试、段级去重"的组合语义。

### 段级单向状态机保证不半对外

`LoadStateLock` 把段状态钉死为 `OnlyMeta → DataLoading → DataLoaded → DataReleasing → Released` 的单向链。`StartLoadData` 只允许从 `OnlyMeta` 进入 `DataLoading`，已经在 `DataLoaded` 时返回 `nil`（表示无需再加载），其余状态直接报错。`loadSealedSegment` 拿到 guard 后，若加载失败就调 `ReleaseSegmentData()` 回滚已加载的部分数据，再通过 `guard.Done(err)` 把状态推进到失败终态。这套机制保证了查询侧用 `PinIf` 取段时，要么看到完整的 `DataLoaded` 段，要么看到还没有数据的 `OnlyMeta` 段，绝不会看到加载了一半的段。

### 上下游是谁

- **上游**：QueryCoord 下发 `LoadSegmentsRequest`（含 `SegmentLoadInfo` 清单、`IndexInfoList`、load scope、version），`NeedTransfer` 为真时先转给 shard delegator，L0 段强制在 delegator 上加载。
- **本层**：`segmentLoader` 负责资源预留、并行加载、失败回滚与终态等待；`LoadStateLock` 负责段内状态；`LoadFieldData` / `segment.Load` 负责把列读进内存、`GetLoadPool` 负责把 CGO 加载放到受控池里执行。
- **下游**：`manager.Segment.Put` 让段进入段管理器；QueryView 通道里 `PrepareReadState` 建立读状态、`AcquireReadyView` 只放行 Ready 视图，查询任务按 lease 访问段。

<figure class="wiki-viz" data-viz="milvus-segload-cross-nodes" data-kind="sequence-diagram" data-title="查询节点按清单拉段的跨节点往返：先领清单再逐段加载"></figure>

## 数据结构长什么样

### SegmentLoadInfo：一段加载的全部输入

`querypb.SegmentLoadInfo` 携带段 ID、集合与分区 ID、insert channel、段级别（Sealed/L0/Growing）、`BinlogPaths`、`Statslogs`、`Deltalogs`、`IndexInfos`、manifest 路径、行数、水位（TransformStartAfterTimetick）与 `schema_version`。`LoadSegments` 里 `fallbackBinlogMemorySize` 会对三类 binlog 逐项把零 `MemorySize` 补成 `LogSize`；`prepareIndexLoadParams` 在每段加载前标准化索引参数。这些字段决定了"读哪些文件、按什么 schema 解释、建哪些索引、预留多少资源"。

### loadResult 与 loadingSegments：去重与等待的账本

`segmentLoader` 持有一个 `ConcurrentMap[int64, *loadResult]`，键是段 ID。`loadResult` 由一个原子状态（`loading`/`success`/`failure`）和一个 `done` channel 组成，`SetResult` 用 `CompareAndSwap` 保证只关闭一次 channel。`prepare` 在正式加载前把未加载未加载中的段插入这个 map；`notifyLoadFinish` 在单段成功后把对应项置 success 并关闭 `done`；`waitSegmentLoadDone` 对清单里每个未完成段等 `done` 关闭，再检查状态。这个账本同时解决了两件事：并发去重复加载与跨请求等待同名段的加载结果。

### LoadResource 与 requestResourceResult

`LoadResource` 只有 `MemorySize` 与 `DiskSize` 两个 uint64 字段，`Add`/`Sub` 做向量加减，`IsZero` 判空。`requestResource` 调用 `requestResourceWithSchema`，后者用 `estimateSegmentLoadingResourceUsageWithSchema` 按段估算内存与磁盘占用，结合当前已提交资源与配置算出并发度 `ConcurrencyLevel`。`loadResourceReservation` 用 `sync.Once` 保证 `Release` 只归还一次。资源预算在加载前一次性完成，避免多个并发段各自超配把节点打爆——这是这一层最重要的稳定性闸门。

### LoadStateLock 的 guard 与引用计数

`LoadStateLock` 用 `sync.RWMutex` 保护状态、`changed` channel 通知状态变化、`refCnt` 原子计数跟踪 pin/unpin。`StartLoadData` 返回 `LoadStateLockGuard`，guard 的 `Done(err)` 负责把状态推到目标态（`DataLoaded` 或回到 `OnlyMeta`）。`PinIf(pred)` 在谓词满足时才增加引用计数，查询侧据此在段未 Ready 时直接跳过而不是阻塞。构造函数只允许 `OnlyMeta` 或 `DataLoaded` 作为初值——sealed 段以 OnlyMeta 起步、growing 段以 DataLoaded 起步，这正好对应两种段的生命周期差异。

### segmentBinding 与 viewResources：QueryView 通道的清单绑定

`SegmentResourceManager.Acquire` 把一份视图请求拆成若干 `segmentBinding`，每个 binding 记着 `view`、`resource`、`partitionID`、`manifest`（清单里的 manifest 版本）与 `snapshot`。`viewResources` 持有该视图的 collection guard、transform log guard、bindings 映射与失败标记。`prepareView` 在后台完成 collection 与 buffer 的依赖准备，任一依赖不可重试就 `failView` 整份视图失败——这是_query view 通道的"整集"语义：视图要么全部依赖就绪，要么整份失败，不存在部分就绪的视图被放行。

### QueryViewLease：可见性的最后一道闸

`acquireReadyView` 只在 `entry.sm.State() == QueryViewStateReady` 时才返回 lease，否则返回 `NewViewInvalidated`；lease 通过 `queryRefs` 计数与 `releasePending` 标记管理释放。也就是说，就算物理段已经加载完成，只要它所属的 QueryView 还没到 Ready，查询就拿不到 lease——"已加载"与"可查"之间隔着一个显式的可见性状态。

### 从清单字段到内存结构的对应关系

把 `SegmentLoadInfo` 的字段和加载后内存里的结构对起来，能看清"读文件"到底改变了什么。`BinlogPaths` 里的列 binlog 经 `LoadFieldData` 变成段内的列数组与列缓存；`IndexInfos` 经 `fieldIndexes.Insert` 变成字段索引表；`Statslogs` 经 `loadBloomFilter` 变成 `BloomFilterSet` 里的历史统计；`Deltalogs` 经 `loadDeltalogs` 变成段内删除位图；`ManifestPath` 决定从哪个 manifest 解析列与 LOB；`TransformStartAfterTimetick` 成为 QueryView 通道里 `transformStartSegment` 的起始水位。这份对应关系说明：加载不是把字节原样搬进内存，而是把每种文件按用途解释成不同的内存结构——列供扫描、索引供加速、统计供裁剪、删除供过滤、水位供一致性判断。

<figure class="wiki-viz" data-viz="milvus-segload-step-machine" data-kind="step-machine" data-title="单段加载推进的步骤：开 manifest、读列建索引、失败整段回滚"></figure>

## 怎么实现的

### 第一步：LoadSegments 做请求级校验与分发

`LoadSegments` 先 `defer node.updateDistributionModifyTS()`，再取 `req.GetInfos()[0]` 作为日志与路由依据。`node.lifetime.Add(merr.IsHealthy)` 检查节点健康；有向量字段却没索引信息就报 `WrapErrIndexNotFoundForCollection`。接着 `fallbackBinlogMemorySize` 对 `BinlogPaths`、`Statslogs`、`Deltalogs` 三类逐项补零值。`NeedTransfer` 为真时按 insert channel 找 delegator，找不到报 `WrapErrChannelNotFound`；L0 段强制把 `DstNodeID` 改成本节点。转发成功后返回，不再走本地加载——这一步决定了"谁加载"：普通段可以转给其他节点，L0 段永远在 delegator 上。

### 第二步：loadScope 决定加载深度

`PutOrRef` 把集合 schema、索引元数据与 load meta 注册进集合管理器并延迟 `Unref`。随后 `switch req.GetLoadScope()`：`Delta` 调 `loadDeltaLogs`（只把删除日志应用到已加载段）、`Stats` 与 `Reopen` 调 `reopenSegments`（按新 load info 重开段）、`Full` 继续往下走真正的段加载；`legacyLoadScopeIndex` 直接报不支持并提示升级 QueryCoord；default 报未知 scope。这一层把"加载"切成四种深度：只补删除、只重开元数据、全量读数据、以及不被支持的旧索引加载。

### 第三步：prepare 过滤已加载与加载中的段

`segmentLoader.Load` 拿到 collection 后，先为每个段 `configureUseTakeForOutput`，再调 `prepare` 过滤。`prepare` 对每段检查两件事：`manager.Segment.GetWithType(segmentID, segmentType) != nil` 表示已加载，`loadingSegments.Contain(segmentID)` 表示加载中；两者都不满足才加入 `infos` 并插入 `loadingSegments`。注释特别说明 `SegmentManager.Exist()` 会把 detached/正在释放的段也算存在，所以这里用 `GetWithType` 而不是 `Exist`——正在释放的段必须允许重新加载。`defer loader.unregister(infos...)` 保证无论成功失败，加载结束都把这些段从加载中账本移除，并把状态置 failure（若尚未置 success），避免卡住后续请求。

### 第四步：requestResource 预留内存与磁盘

`requestResource` 转调 `requestResourceWithSchema`，后者先处理空 infos 的边界（直接返回零结果，避免静态配置误判空加载为资源不足），再用 `estimateSegmentLoadingResourceUsageWithSchema` 按 schema 与段信息估算每个段的资源。估算结果、当前已提交资源与配置共同决定 `requestResourceResult` 里的 `ConcurrencyLevel`。`defer loader.freeRequestResource(...)` 在整批加载结束后归还。若预留失败，`Load` 直接返回错误，整个清单不进入加载阶段——这是"加载失败整集重试"的第一个失败点：不是某段读文件失败，而是整批资源不够，协调层只能重新下发。

### 第五步：为每个待加载段建 LocalSegment

`Load` 遍历 `infos`，先 `prepareIndexLoadParams(loadInfo.GetIndexInfos())`，再 `NewSegment(ctx, collection, manager.Segment, segmentType, version, loadInfo)`。`NewSegment` 按段类型造出 `LocalSegment`（sealed 或 growing），新段被插入 `newSegments` 这个并发 map。`defer` 里有一个兜底：若函数返回时 `newSegments` 还有残留（即建段成功但加载失败的段），逐个 `Release(context.Background())` 释放，避免泄漏。这一步只是造出带元数据与状态的空壳段，还没读任何列——真正的 I/O 在下一步。

### 第六步：并行加载每段并应用删除

`loadSegmentFunc` 是每段的工作单元：对非 L0 段调 `loader.LoadSegment(ctx, segment, loadInfo)`（它内部再读列建索引），然后无论级别都调 `loader.loadDeltalogs` 应用删除日志。`LoadSegment` 内部对 sealed 段走 `loadSealedSegment`，对 growing 段直接 `segment.Load(ctx)`。成功后 `manager.Segment.Put` 把段放进管理器、`newSegments.GetAndRemove` 从待回滚集合移除、`loaded.Insert` 记入结果、`notifyLoadFinish` 通知等待者、`FinalizeLoad` 收尾。`ProcessFuncParallel(len(infos), ConcurrencyLevel, loadSegmentFunc, ...)` 控制并发上限——并发度来自资源预留，不是拍脑袋的固定值。

### 第七步：loadSealedSegment 的段内事务式加载

`loadSealedSegment` 开头注释就承认"应该有一个事务式的加载 API"，现实是在这里串了多步。它先 `segment.StartLoadData()` 拿到 guard：若段已在 `DataLoaded` 返回 nil（幂等），若不在 `OnlyMeta` 则报错。guard 的 defer 里，只要 `err != nil` 就 `segment.ReleaseSegmentData()` 回滚，最后 `stateLockGuard.Done(err)` 推进状态。接着把 `segment.Load(ctx)` 提交到 `GetLoadPool()` 并 `Await()`——CGO 读列建索引放进受控池，避免占住 Go 协程。加载成功后逐条 `loadInfo.IndexInfos` 把字段索引插入 `segment.fieldIndexes` 并标 `IsLoaded: true`，最后 `patchEntryNumber` 修正极少数 binlog 的 entry number 为 0 的历史问题。

### 第八步：waitSegmentLoadDone 等待整批终态

并行加载返回后，`Load` 用原始 `segments`（含被过滤掉的）构造 segmentID 列表，调 `waitSegmentLoadDone`。它对每段先看是否已在段管理器里，是则跳过；否则从 `loadingSegments` 取 `loadResult`，`select` 等 `done` 关闭或 context 取消。若 `status.Load() == failure`，返回 `WrapErrSegmentLack`。等待通过后 `manager.Segment.UpdateBy(IncreaseVersion(version), ...)` 把段版本推进到请求带的 version。这个设计让"被过滤掉的段"也有确定终态：要么别人加载成功（段管理器里已有），要么别人加载失败（状态为 failure），要么正在加载（等它的 done）——整批清单因此能在一次调用里收敛到一致状态。

### 第九步：QueryView 通道的清单绑定与依赖准备

QueryView 通道从 `SegmentResourceManager.Acquire` 开始：它先 `cloneAcquireSegments` 避免修改共享对象，构造 `viewResources`，在 `mu` 锁内检查未关闭且同 key 未重复，再 `buffer.Bind` 注册范围所有权（注释强调 Bind 只做内存注册、绝不 I/O）。然后遍历视图的 partition→segmentIDs，按 `SegmentManifestVersions[i]` 给每个 binding 记下 manifest 版本，唤醒对应 resource。锁外的 goroutine 调 `prepareView`：循环 `collections.Acquire` 与 `buffer.Prepare`，两者都可重试（带指数退避），不可重试错误就 `failView` 整份视图。依赖全部就绪后才把 collection guard 放进 view 并唤醒所有 binding。

### 第十步：单 binding 的校验、筛选与物理加载

`segmentBinding` 被唤醒后由 `segmentResource.prepare` 处理。它先 `validateSnapshot`：检查 collection/segment ID 一致、manifest 路径是已提交的 StorageV3（legacy V2 无 manifest 是唯一例外）、本地 manifest 索引解析不支持 L0、必须有 certified transform replay cursor。然后克隆 loadInfo，按 storage version 打开 manifest 放进 context，筛掉当前集合没选中的索引（有 `ManifestIndexes` 时走 `resolveQueryViewManifestIndexes`，否则按 selected 集合过滤）。接着 `estimator.Reserve` 预留资源、`defer Release`。它还在 `r.bases` 里找可复用的 base：内部集合要求 transformStart 水位不倒退且行数相同，外部集合必须 manifest 版本相同——命中就复用 `ReadState`，没命中才调 `loader.Load` 建新 base 并起 `catchup` goroutine，最后 `PrepareReadState` 产出这次操作专属的读状态。

### 第十一步：可见性——从已加载到可查

物理段加载完成不等于查询可见。`acquireReadyView` 只接受 `QueryViewStateReady` 的视图，否则返回 `ViewInvalidated`。`SegmentResourceManager.AcquireSealedSegmentHandles` 把准备好的 binding 转成查询可持有的段句柄，查询任务通过 `AcquireSearchSegmentTasks` / `AcquireQuerySegmentTasks` 拿到具体段任务。这条链把"段在内存里"和"查询能用它"分开：渐进加载期间，Ready 视图只包含那些已完成物理加载并完成读状态准备的段，未就绪的 binding 不会进入句柄列表——这正是"渐进加载期间查询只用就绪部分"的实现方式。

### 第十二步：失败与取消的传播

三条通道的失败语义一致：请求级失败经 `merr.Status` 返回给 QueryCoord；段级失败经 `loadResult.failure` 在 `waitSegmentLoadDone` 汇成 `WrapErrSegmentLack`，整批 `Load` 失败；QueryView 通道的依赖失败经 `failView` 把整份视图标失败，可重试错误走退避循环、取消上下文直接退出。`loadSealedSegment` 的段内回滚、`Load` 的 `newSegments` 兜底释放、`viewResources` 的 `cleanupOnce` 与 `drain.WaitGroup`，共同保证失败路径不留下半加载段或泄漏的资源。

### 第十三步：资源估算里的多个放大因子

`resourceEstimateFactor` 列出了内存/索引用量因子、delta 数据膨胀因子、JSON key stats 与 text index 膨胀因子、分层淘汰开关与外部集合原始数据因子。这些系数说明"按清单加载"的资源预算不是简单把 binlog 字节相加：索引、删除位图、JSON/文本统计都会放大实际占用，分层淘汰开启时 Go 侧还要避免重复预留。理解这些因子，才能解释为什么请求资源失败的报错发生在读文件之前——预算阶段就把放大后的峰值算进去了。

### 第十四步：为什么这个设计能支撑大规模加载

把整条链连起来：请求级去重避免重复读同一段、资源级并发度防止超配、段级状态机防止半对外、视图级 Ready 闸防止查到未就绪数据、失败级整集返回让协调层有统一的重试单位。五个层次各自拦住一类风险，代价是链路长、状态多——一次加载失败要跨 `loadResult`、`LoadStateLock`、`viewResources` 三层才能定位。这是"不可变段 + 分布式加载 + 在线查询"三者叠加的必然复杂度。

<figure class="wiki-viz" data-viz="milvus-segload-view-state" data-kind="collection-state" data-title="已加载段与待加载段的集合状态：就绪段可查、未就绪段隔离"></figure>

## 一次操作里数据怎么变

看一个最小实例：一份清单含三段 A、B、C，其中 A 已被别的请求加载完成，B 正在被另一个请求加载中，C 未加载。本次请求 version=7。

| 步 | 动作 | 数据形态 | 说明 |
|---|---|---|---|
| 0 | `LoadSegments` 入口 | 清单 {A,B,C} | 校验健康、索引、补 MemorySize |
| 1 | `NeedTransfer` | 按 channel 找 delegator | 普通段可转发 |
| 2 | `loadScope=Full` | 进入 loader.Load | Delta/Reopen 不会走到这里 |
| 3 | `prepare` | `infos={C}` | A 已加载、B 加载中被过滤 |
| 4 | `requestResource` | 并发度=2 | 只按 C 估算 |
| 5 | `NewSegment(C)` | `LocalSegment(OnlyMeta)` | 空壳，尚未读列 |
| 6 | `LoadSegment(C)` | `StartLoadData` → DataLoading | guard 到手 |
| 7 | `segment.Load` | 列进内存、索引建好 | CGO 在 GetLoadPool 执行 |
| 8 | 成功收尾 | `manager.Segment.Put(C)` | `notifyLoadFinish(C)` 关闭 done |
| 9 | `waitSegmentLoadDone` | A 跳过、B 等 done、C 已就绪 | 三者收敛 |
| 10 | `UpdateBy(version=7)` | A/B/C 版本推进到 7 | 整批完成 |

第 3 步是全页的关键：清单里三段，真正读文件的只有 C。A 与 B 没有重复加载，但也没有被忽略——`waitSegmentLoadDone` 用原始清单等它们：A 在段管理器里直接跳过，B 通过 `loadingSegments[B].done` 等待另一个请求的结果。如果 B 在等待期间失败，本请求也失败，协调层重新下发清单时 B 会被重试。这就是"整集重试、段级去重"的具体含义。

第 6、7 步之间有一个易忽略的窗口：C 的状态是 `DataLoading`，查询侧用 `PinIf(IsLoaded)` 会失败并直接跳过它。只有 `segment.Load` 成功、`guard.Done(nil)` 把状态推到 `DataLoaded`，C 才对查询可见。如果 `segment.Load` 中途失败，`ReleaseSegmentData()` 把已读入的部分清掉，状态回到 `OnlyMeta`（或失败终态），C 从头到尾没对查询暴露过——部分加载不会半对外。

第 9 步里 B 的等待也值得细看：`loadResult.status` 是原子值，`done` channel 由 `SetResult` 用 `CompareAndSwap(loading, status)` 保证只关一次。另一个请求加载 B 成功时调 `notifyLoadFinish` 把状态置 success；本请求醒来看到 success 就继续。若那个请求失败，`unregister` 或 guard 会把状态置 failure，本请求醒来看到 failure 就返回 `WrapErrSegmentLack`。一个 channel 加一个原子状态，就把跨请求的加载结果传递做得干净利落。

第 10 步的版本推进在 `waitSegmentLoadDone` 里完成：三段的元数据版本都被 `IncreaseVersion(7)` 更新，段管理器后续按这个版本对外报告。查询视图通道里对应的动作是 `resolveQueryViewManifestIndexes` 按清单里的 manifest 版本筛索引——两条通道都在把"清单里的版本"落到"节点的实际元数据"上，只是一个走段管理器、一个走 binding。

## 关键取舍

**请求级整批返回，段级去重。** 优点是把重试单位收敛到清单，协调层不必为每段单独记账；代价是任一段失败都会让整批返回错误，哪怕其他段已经加载成功。用 `waitSegmentLoadDone` 的原始清单等待，把"过滤掉的段"也纳入同一终态判断，是这个取舍能成立的关键。

**加载前一次性预留资源，而不是边读边申请。** 优点是不会因多个并发段各自超配把节点打爆，多种膨胀因子在预算阶段就算进去；代价是预留失败时整批不加载，即使某些段很小也能装下。稳定性优先于极限并发。

**段内事务式回滚，而不是留下半加载段。** `StartLoadData` 单向状态机加 `ReleaseSegmentData` 回滚，让查询永远看到完整段或空段。代价是加载路径要自己串多步并管好 guard，源码里那句 TODO 直言应该有一个事务式 API。

**已加载与可查分离。** 段进段管理器不等于查询能用它，QueryView 通道还要 Ready 状态与 lease。优点是渐进加载期间查询只用一致的一部分视图，代价是"段加载完了为什么还查不到"成为常见排障问题——需要同时看段状态与视图状态。

## 边界与常见误解

- **误解：清单里的每段都会被重新读一遍。** `prepare` 会过滤已加载与加载中的段，真正读文件的只有未加载段；被过滤的段通过 `waitSegmentLoadDone` 等待复用别人的结果。
- **误解：单段失败只影响那一段。** `waitSegmentLoadDone` 看到任一 `failure` 就返回 `WrapErrSegmentLack`，整次 `Load` 失败，协调层重试整批清单。
- **误解：loadScope 都是全量加载。** `Delta` 只应用删除、`Stats`/`Reopen` 只重开段、只有 `Full` 才读列建索引；旧索引 scope 直接报不支持。
- **误解：段放进段管理器就能查。** 还要 `NotifyLoadFinish` 与 `waitSegmentLoadDone` 收敛到成功终态；QueryView 通道还额外要求视图处于 Ready 才能拿 lease。
- **误解：DataLoading 状态的段也能被查询 pin 到。** `PinIf` 带谓词，未到 `DataLoaded` 的段 pin 失败，查询直接跳过——这正是部分加载不半对外的保证。
- **误解：`LoadStateLock` 可以从任意状态开始加载。** 构造函数只允许 `OnlyMeta` 或 `DataLoaded` 初值；`StartLoadData` 只接受 `OnlyMeta`，重复调用在已加载时返回 nil，其他状态报错。
- **误解：资源预算只看 binlog 字节数。** `resourceEstimateFactor` 含索引、delta、JSON key stats、text index 等多个放大因子，分层淘汰与外部集合还有额外规则。
- **误解：QueryView 通道每次都用新 manifest 加载。** `segmentResource.prepare` 在 `r.bases` 里找可复用 base，内部集合行数相同且水位不倒退、外部集合 manifest 版本相同时直接复用 `ReadState`。
- **误解：L0 段会像普通段一样读列。** `Load` 里 `loadInfo.GetLevel() != L0` 才调 `LoadSegment`，L0 段只应用删除日志；`NeedTransfer` 时 L0 还强制在 delegator 上加载。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `internal/querynodev2/services.go` | `LoadSegments` | 请求校验、转发、loadScope 分发与入口 |
| `internal/querynodev2/segments/segment_loader.go` | `segmentLoader.Load` | 过滤、资源预留、并行加载、终态等待 |
| `internal/querynodev2/segments/segment_loader.go` | `prepare` / `waitSegmentLoadDone` | 加载去重与整批终态收敛 |
| `internal/querynodev2/segments/segment_loader.go` | `loadSealedSegment` | 段内事务式加载与失败回滚 |
| `internal/querynodev2/segments/state/load_state_lock.go` | `LoadStateLock` / `StartLoadData` | 段状态单向机与 pin 谓词 |
| `internal/querynodev2/qnview/segment_resource_manager.go` | `SegmentResourceManager` / `prepare` | QueryView 清单绑定、校验与物理加载 |
| `internal/querynodev2/qnview/query_lease.go` | `AcquireReadyView` | 只放行 Ready 视图的可见性闸 |

## 参考

- [Milvus 源码仓库：segment_loader.go](https://github.com/milvus-io/milvus/blob/master/internal/querynodev2/segments/segment_loader.go)
- [Milvus 架构总览：QueryNode 与 QueryCoord](https://milvus.io/docs/architecture_overview.md)
- [Milvus 文档：Collection 加载与释放](https://milvus.io/docs/load-and-release.md)

## 与主核 / AI 的关系

主核 `engine/db/` 的 buffer pool 把页按需读入内存，页的可见性靠锁与 LSN 约束，读请求不会看到半载入的页；Milvus 因为段是不可变文件且加载要跨节点，把同样的保证拆成了请求级去重、段级状态机与视图级 Ready 三层。两者都坚持"部分加载不半对外"，但一个用页级闩锁、一个用段级状态机加视图 lease。

对 agent 工程有五条启示：其一，把"已加载"与"可查"分成两个显式状态，能避免渐进加载期间查到不一致数据；其二，用"去重账本 + 终态等待"替代简单重试，让并发请求复用彼此的加载结果；其三，资源预算要在 I/O 之前一次性完成并把各类放大因子算进去，稳定性优先于极限并发；其四，加载路径要有显式回滚，失败时不能留下半就绪对象；其五，可见性要有单一闸门（这里是 Ready 视图 lease），所有查询都过这道闸，才不会出现"有的段查得到、有的段查不到"的隐性不一致。

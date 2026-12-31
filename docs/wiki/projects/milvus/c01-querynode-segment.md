---
project: milvus
feature: querynode-segment
title: 查询节点段
page_type: feature
schema_version: 2
refs:
  - path: ./internal/querynodev2/segments/segment.go
    symbols: [Segment]
---

<figure class="wiki-viz" data-viz="milvus-c01-querynode-segment" data-kind="flow-chart" data-title="Milvus 查询节点段：LocalSegment 包装 segcore 与 LoadStateLock"></figure>

## 一句话职责

`segment.go` 用 `LocalSegment` 包装 C 侧 segcore 段，通过 `Segment` 接口把“已加载段的身份、索引、加载/释放、检索与删除回放”统一成 Go 对象，并用一把 `LoadStateLock` 协调读与释放。

## 机制是什么

查询节点的段有两层：`baseSegment` 保存与 C 无关的元数据，`LocalSegment` 再叠加 segcore 句柄和缓存计数。`Segment` 接口的注释写着“Segment is the interface of a segment implementation. Some methods can not apply to all segment types，such as LoadInfo, ResourceUsageEstimate”；它把方法分成属性（`ID`/`Collection`/`Partition`/`Shard`/`Version`/`Level`/`IsSorted`）、生命周期（`PinIfNotReleased`/`Unpin`）、统计（`InsertCount`/`RowNum`/`MemSize`/`ResourceUsageEstimate`）、索引（`GetIndex`/`ExistIndex`/`Indexes`/`HasRawData`）、修改（`Insert`/`Delete`/`LoadDeltaData`/`Load`/`Release`/`Reopen`）、主键候选与 min/max PK、BM25 统计等。

`baseSegment` 的字段很关键：`loadInfo *atomic.Pointer[querypb.SegmentLoadInfo]` 让加载信息可原子替换；`version *atomic.Int64` 配 `CASVersion(old, newVersion)` 做无锁版本推进；`pkCandidate pkoracle.Candidate` 只在 growing 段默认初始化为 `pkoracle.NewBloomFilterSet`；`skipGrowingBF` 来自 `QueryNodeCfg.SkipGrowingSegmentBF`，注释写“Skip generating or maintaining BF for growing segments; deletion checks will be handled in segcore”。

`LocalSegment` 持有 `ptrLock *state.LoadStateLock`、`ptr C.CSegmentInterface`、`csegment segcore.CSegment`，注释说明 “always keep same with csegment.RawPtr(), for eaiser to access”。它还有一组带 `// cached results, to avoid too many CGO calls` 注释的原子字段：`memSize`、`binlogSize`、`relatedDataSize`、`rowNum`、`insertCount`，初值 -1 或 0 表示“尚未计算”。

`SegmentType` 是 `commonpb.SegmentState` 的别名，只有 `SegmentTypeGrowing` 与 `SegmentTypeSealed` 被定义；`ErrSegmentUnhealthy` 是包级错误。

### 为什么 Go 侧要包一层

segcore 在 C 侧：Go 只做生命周期、状态与统计的协调 —— 检索与插入本身在 C 段里完成。

### 为什么用 LoadStateLock

段可能在运行时被释放：读之前 Pin 住、释放时等它 —— 一把锁统一协调所有读者与一次释放。

### 为什么两层的分工

baseSegment 管与 C 无关的元数据（loadInfo、version、pkCandidate）；LocalSegment 叠加句柄与缓存 —— 一层不依赖 C，一层包着 C。

### 为什么缓存要原子

多个 goroutine 可能同时算同一个统计：用原子字段避免重复计算与竞态 —— 不额外加锁。

### 为什么句柄与锁分开放

ptrLock 决定何时能用 ptr；分开持有让锁的获取与释放先于指针访问 —— 防止段被释放时还被引用。

### 为什么统计要 PinIf(IsDataLoaded)

数据没加载时算不了统计 —— 先确认状态再算，避免读到不完整的值。

### 为什么 LoadState 要区分

OnlyMeta 时只有元数据，数据还得另行加载；DataLoaded 就已经可用 —— 状态决定哪些操作能进行。

### 为什么用 atomic.Pointer 而不是互斥

loadInfo 整个替换：原子指针的写与读都不需要加锁，代价是读者可能看到旧版本 —— 用 version 判断。

## 怎么实现的

`NewSegment` 先看 `loadInfo.GetLevel() == datapb.SegmentLevel_L0`，若是就走 `NewL0Segment`；否则 `newBaseSegment` 解析 channel。随后按段类型选初始加载状态：sealed 用 `state.LoadStateOnlyMeta`，growing 用 `state.LoadStateDataLoaded`，其他返回 `illegal segment type %d when create segment %d`。C 段创建提交到 `GetDynamicPool()`，并构造 `segcore.CreateCSegmentRequest`，其中包含 `LoadManifest: packed.LoadManifestFromContext(ctx, loadInfo.GetManifestPath())`，说明 manifest 读取被显式带进创建阶段。

创建成功后 `initializeSegment` 调用 `separateIndexAndBinlog`，把索引信息与 binlog 分开；索引字段记入 `fieldIndexes`，非向量字段在没有 raw data 时记入 `fields`（`FieldInfo{FieldBinlog, RowCount}`）；最后 `insertCount.Store(loadInfo.GetNumOfRows())`。

读操作统一用 `PinIfNotReleased`：失败返回 `merr.WrapErrSegmentNotLoaded(s.ID(), "segment released")`，注释写“Provide ONLY the read lock operations, don't make ptrLock public to avoid abusing of the mutex”。`RowNum` 与 `MemSize` 都先 `PinIf(state.IsDataLoaded)` 或 `IsNotReleased`，再在缓存为负时提交 CGO 调用并回写，从而避免每次读都跨 CGO。

`Search` 转给 `searchWithSegment`：pin 后按 `searchReq.FilterOnly()` 区分两阶段检索，日志带 `mvcc`、`filterOnly`、`withIndex`，调用 `native.Search`，并记录 `QueryNodeSQSegmentLatencyInCore`。`Retrieve` 走 `retrySegmentReadGate`，对 sealed 段的 `IsSegmentReadGateBusy` 做指数退避重试；`RetrieveArrow` 注释明确“There is deliberately NO fallback to the protobuf path”，并说明 `common.interface.zeroCopy` 是回滚开关。

`LoadDeltaData` 先拒绝空删除，再在 `deltaMut` 下把 PK 序列化为 proto blob，通过 `CLoadDeletedRecordInfo` 调 `C.LoadDeletedRecord`；注释解释“Delta-log replay during segment load runs on the load pool, not the online-write mutate pool, so a large post-compaction replay cannot starve online insert/delete”。完成后 `rowNum.Store(-1)` 让行数失效，并 `advanceLastDeltaTimestamp` 用 CAS 推进高水位。

`Release` 按 `ReleaseScopeAll` 或 `ReleaseScopeData` 分流：前者 `C.DeleteSegment`、`Refund()` 并归还 binlog 计量，后者 `C.ClearSegmentData` 并把所有索引 `IsLoaded = false`。`startRelease` 对未知 scope 直接 `panic`，把非法枚举暴露为编程错误。

### 为什么放 DynamicPool

C 段的创建提交到 GetDynamicPool() —— 重活儿丢进池子，Go 侧等结果。

### NewSegment 的三条路

L0 段走 NewL0Segment、sealed 走 LoadStateOnlyMeta、growing 走 LoadStateDataLoaded —— 三个分支先看 level 再看 type。

### 为什么 separateIndexAndBinlog

索引信息与 binlog 分开之后，load 与索引构建各走各的列表 —— 无 raw data 的字段才进 fields。

### GetDynamicPool 的意义

C 段的创建本身耗时，丢进动态池里在别的 goroutine 上跑 —— 创建过程不占当前调用者的时间。

## 关键取舍

**源码事实：** `internal/querynodev2/segments/segment.go`（1881 行）中 `Segment` 接口注释写“a wrapper of the underlying C-structure segment”；`baseSegment` 有 `skipGrowingBF` 与 `resourceUsageCache *atomic.Pointer[ResourceUsage]`；`PinIfNotReleased` 注释写“Provide ONLY the read lock operations”；`LoadDeltaData` 注释解释 load pool 与 mutate pool 的隔离；`ResourceUsageEstimate` 对 growing 段直接返回空 `ResourceUsage{}`。

**架构推论：**

- 用 Go 包装 C 段把内存管理与 CGO 边界集中到一处，代价是所有读路径都必须先 pin。
- 缓存负值表示“未计算”，避免频繁 CGO；代价是失效逻辑分散在 insert/delete/load 各处。
- `LoadStateLock` 把“元数据已就绪”和“数据已加载”区分开，使 sealed 段可以先挂元数据后加载。
- 读门重试把 C 侧短临界区转成可控退避，而不是让查询直接失败。

而有一处主核明显更强：`engine/db/` 的 buffer pool 用 pin/unpin 计数的同时也暴露 `pg_stat_activity` 的等待与 `pg_locks` 的持锁关系；这里的 pin 失败只返回一个错误字符串，无法查询“谁持有、等多久”。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `internal/querynodev2/segments/segment.go` | `Segment` | 段接口，覆盖属性/生命周期/索引/检索 |
| `internal/querynodev2/segments/segment_interface.go` | `Segment` | 接口正文与 `ResourceUsage` 定义 |
| `internal/querynodev2/segments/segment.go` | `LocalSegment` | C 段句柄与缓存计数 |
| `internal/querynodev2/segments/segment.go` | `NewSegment` | 按级别/类型创建段并投递 CGO 创建 |

## 参考

- [Milvus segment 源码](https://github.com/milvus-io/milvus/blob/master/internal/querynodev2/segments/segment.go)
- [Milvus segment 接口源码](https://github.com/milvus-io/milvus/blob/master/internal/querynodev2/segments/segment_interface.go)
- [Milvus QueryNode 文档](https://milvus.io/docs/architecture_overview.md)

## 与主核 / AI 的关系

`LocalSegment` 与 `engine/db/` 的 buffer pool + relation 句柄同构：`PinIfNotReleased` 类似 pin 页，`ReleaseScopeData` 类似从缓存驱逐但不删目录，`rowNum=-1` 失效缓存类似统计失效。CGO 句柄的生命周期与主核 `ResourceOwner`/relcache 引用计数同族。

差异在主核有 MVCC 快照：同一页可有多个版本可见；这里段只按段级 version 与 `lastDeltaTimestamp` 高水位判断新旧，删除记录靠 segcore 内部去重。`RetrieveArrow` 的“不回落”策略像主核的零拷贝 tuple 传输，会用回滚参数而不是静默降级。

给 agent 的启示：

1. 把跨语言句柄封装成一个对象，所有入口先 pin、defer unpin。
2. 缓存以“负值=未知”表达，并在变更后显式失效。
3. 把重负载回放放到独立池，避免饿死在线写入。
4. 零拷贝路径要么明确成功要么明确失败，不设静默 fallback。
5. 资源估算在元数据阶段做一次并缓存，避免查询期重复计算。

## 先讲个场景

### 场景一：Go 对象包装 C 侧段

query node 上的段其实活在 C 侧 segcore 里 —— LocalSegment 用 ptr C.CSegmentInterface 与 csegment segcore.CSegment 把句柄包起来，给 Go 侧统一的 Segment 接口。

### 场景二：读之前先 Pin

读操作统一用 PinIfNotReleased：失败返回 merr.WrapErrSegmentNotLoaded(s.ID(), segment released) —— 指针只能在锁内访问。

### 场景三：统计结果缓存起来

RowNum、MemSize 这类统计字段带缓存（初值 -1 或 0 表示尚未计算）—— 注释说这是为了避免过多 CGO 调用。

### 场景四：growing 段的布隆过滤器

pkCandidate 只在 growing 段默认初始化为 pkoracle.NewBloomFilterSet；skipGrowingBF 来自 QueryNodeCfg.SkipGrowingSegmentBF。

### 场景五：manifest 在创建时就带上

创建 C 段时 LoadManifest 来自 packed.LoadManifestFromContext(ctx, loadInfo.GetManifestPath()) —— 读取被显式带进创建阶段。

### 场景六：无锁版本推进

version 是原子整数，CASVersion(old, newVersion) 做无锁推进 —— 单调递增的版本号用来判断段的新旧。

### 场景七：两种初始加载状态

sealed 段用 LoadStateOnlyMeta（只加载元数据）、growing 段用 LoadStateDataLoaded（数据已加载）—— 段类型决定初始状态。

### 场景八：统计值缓存起来

RowNum、MemSize 等都是原子字段，第一次算完 Store 进去 —— 下一次读就不再跨 CGO。

### 场景九：pkoracle 的候选集

pkCandidate 是 pkoracle.Candidate 接口 —— 主键候选的实现由段类型决定（growing 用 BloomFilterSet）。

## 数据结构长什么样

### baseSegment 的字段

loadInfo（*atomic.Pointer[querypb.SegmentLoadInfo]）、version（*atomic.Int64，配 CASVersion 无锁推进）、pkCandidate（pkoracle.Candidate）、skipGrowingBF bool。

### LocalSegment 的字段

ptrLock *state.LoadStateLock、ptr C.CSegmentInterface、csegment segcore.CSegment，以及原子缓存 memSize、binlogSize、relatedDataSize、rowNum、insertCount。

### SegmentType 与错误

SegmentType 是 commonpb.SegmentState 的别名，只有 SegmentTypeGrowing 与 SegmentTypeSealed 被定义；ErrSegmentUnhealthy 是包级错误。

### 接口方法的分组

属性（ID、Collection、Partition、Shard、Version、Level、IsSorted）、生命周期（PinIfNotReleased、Unpin）、统计（InsertCount、RowNum、MemSize、ResourceUsageEstimate）、索引（GetIndex、ExistIndex、Indexes、HasRawData）、修改（Insert、Delete、LoadDeltaData、Load、Release、Reopen）。

### 原子指针替换 loadInfo

loadInfo 用 atomic.Pointer —— 可以在运行期整体替换加载信息而不加锁；version 用原子整数配合 CASVersion 推进。

### skipGrowingBF 的含义

注释写 Skip generating or maintaining BF for growing segments; deletion checks will be handled in segcore。

### 何时为未计算

memSize、binlogSize 等初值 -1 表示尚未计算；rowNum 与 insertCount 初值 0 —— 调用时懒算并缓存。

### Segment 接口的属性

ID、Collection、Partition、Shard、Version、Level、IsSorted —— 段的身份与位置信息。

### 修改类方法

Insert、Delete、LoadDeltaData、Load、Release、Reopen —— 段的生命周期与数据变更都走它。

### 索引类方法

GetIndex、ExistIndex、Indexes、HasRawData —— 查索引信息与判断是否有原始数据（决定能否做精算）。

### 字段与索引的记录

fieldIndexes（索引字段）、fields（FieldInfo{FieldBinlog, RowCount}）—— initializeSegment 的产物。

### ResourceUsageEstimate 何时用

接口注释说部分方法不能应用于所有段类型，如 LoadInfo、ResourceUsageEstimate —— 属性与实现有关。

### ID 与 Collection 的类型

ID 是段 ID（int64），Collection 与 Partition 是集合与分区标识 —— 都是属性方法。

### Shard 与 Version

Shard 是段所属的 shard 名；Version 是段版本（原子推进）—— 用于判断新旧与查找索引。

### IsSorted 与 Level

IsSorted 表示段内数据是否有序；Level 是 segment level（L0 / L1 / L2）—— 决定怎么参与归并。

### 主键候选与 min/max PK

接口里有主键候选与 min/max PK 方法 —— 用于按主键过滤时的快速排除。

### BM25 统计

接口还暴露 BM25 统计方法 —— 全文检索的评分需要段级统计。

### csegment 与 ptr 这两个句柄

csegment 是 segcore.CSegment（Go 封装）、ptr 是 C.CSegmentInterface（C 指针）—— 注释说 ptr always keep same with csegment.RawPtr()。

### OTM 与 binlog

每字段的 binlog 信息记录在 FieldInfo 里（FieldBinlog 与 RowCount）—— 没有 raw data 的非向量字段记进 fields。

### 段的两类：sealed 与 growing

sealed 段已落盘、growing 段还在接收写入 —— 初始加载状态与段类型绑定。

### 为什么统计字段要原子

多个 goroutine 并发算统计 —— 用 atomic 字段避免重复计算与竞态，不额外加锁。

### core 与 segment 的属性

Segment 的属性来自 baseSegment；core 指针与句柄在 LocalSegment —— 两者分工清楚。

### 缓存字段的四个值

memSize、binlogSize、relatedDataSize、rowNum 与 insertCount —— 初值 -1 或 0 表示尚无值，算出后缓存。

### 字段级索引与数据

fieldIndexes 记录有索引的字段；fields 记录无 raw data 的非向量字段 —— 两个集合共同构成段的字段信息。

### PkCandidate 是接口

pkoracle.Candidate 是一个接口：growing 段默认用 BloomFilterSet、sealed 段可能用别的实现。


### 段的标记与恢复

ErrSegmentUnhealthy 表示段不健康（数据损坏或加载失败）；IsSorted 与 Level 参与归并逻辑 —— 这些属性都从 base 或接口方法拿。

### 接口方法的覆盖度

并非每个段类型都实现 LoadInfo、ResourceUsageEstimate —— 接口注释已经说明部分方法不适用于所有类型。


### 一个段的长相

ID 唯一标识一段；Collection 与 Partition 说明它属于哪个集合分区；Shard 指向通道 —— 四个属性拼出段的地址。

### 为什么把索引与数据分开记

fieldIndexes 管索引，fields 管缺 raw data 的非向量字段 —— 查索引与读数据是两件事。


### 结构小结

Base 与 Local 两层各司其职，字段与方法一一对应，段的生命周期与管理由这两个对象承载。

## 一次操作里数据怎么变

### 一次 NewSegment

先看 loadInfo.GetLevel() 是否 SegmentLevel_L0 → 是则 NewL0Segment，否则 newBaseSegment 解析 channel；再按段类型定初始加载状态：sealed 用 LoadStateOnlyMeta、growing 用 LoadStateDataLoaded；其他报 illegal segment type %d when create segment %d。

### 一次创建 C 段

把创建任务提交到 GetDynamicPool()，构造 segcore.CreateCSegmentRequest，其中 LoadManifest: packed.LoadManifestFromContext(ctx, loadInfo.GetManifestPath()) —— manifest 读取显式带进创建阶段。

### 一次 initializeSegment

调 separateIndexAndBinlog 把索引信息与 binlog 分开：索引字段记入 fieldIndexes，非向量字段无 raw data 时记入 fields（FieldInfo{FieldBinlog, RowCount}）；最后 insertCount.Store(loadInfo.GetNumOfRows())。

### 一次 PinIf(IsDataLoaded)

RowNum 与 MemSize 都先 PinIf(state.IsDataLoaded) 再算 —— 统计函数本身也要过锁。

### 一次 失败路径

PinIfNotReleased 失败返回 merr.WrapErrSegmentNotLoaded —— 调用方拿到的是「段已释放」这种明确错误，而不是空指针。

### 一次 Unpin

读完调用 Unpin —— 与 PinIfNotReleased 成对，释放时才能继续。

### 一次 newBaseSegment 的 channel 解析

newBaseSegment 解析 channel 字段决定段属于哪个 shard；L0 段走另一条路。

### 一次 memSize 的计算

MemSize 先 PinIf(IsDataLoaded) 再算 —— 数据没加载时会失败；算完缓存进原子字段。

### 一次 separateIndexAndBinlog

把索引信息与 binlog 分开：有索引字段的进 fieldIndexes，非向量且无 raw data 的进 fields —— 后续 load 要按这个分类。

### 一次 Load 与 Release 的配对

Load 把段加载进 segcore；Release 释放 —— 释放后 Pin 会失败。

### 一次 Reopen

Reopen 重新打开段句柄 —— 例如加载信息更新后重新引用 C 段。

### 一次 HasRawData

判断字段是否有原始数据 —— 决定能否做精算（无原始数据只能用量化距离）。

### 一次 Delete 回放

Delete 走删除回放路径 —— 段内删除是标记式的，回放时按时间戳。

### 一次 update loadInfo

loadInfo 是原子指针：可以直接整体替换 —— 不需要停下来改字段。

### 一次 CASVersion

CASVersion(old, newVersion) 用比较并交换推进版本 —— 换了说明版本已变，调用方要知道。

### 一次 GetIndex 的调用

GetIndex 查字段的索引 —— 索引存在与否决定搜索走哪条路径。

### 一次 LoadDeltaData

加载增量数据的调用 —— 与 delete 增量有关，保证删除信息及时生效。

### 一次 Unpin 的时机

调用方读完字段、取完统计后 Unpin —— 未 Pin 就调用会不匹配，生命周期跟着出错。

### 一次 Initialize 的结尾

initializeSegment 结束时 insertCount.Store(loadInfo.GetNumOfRows()) —— 初始计数从加载信息里填。

### 一次 data loaded 的判断

PinIf(state.IsDataLoaded) —— 没数据加载就 Pin 不上，统计也就算不了。

## 边界与常见误解

- 「ptrLock 可以让外部用」：接口只暴露读锁操作，注释明说 don't make ptrLock public to avoid abusing of the mutex。
- 「段释放后再读没事」：PinIfNotReleased 会失败并返回 segment released —— 读之前必须先 Pin。
- 「统计字段总是准的」：初值 -1 或 0 表示尚未计算 —— 得算过才有值。
- 「SegmentType 有很多种」：只定义了 growing 与 sealed 两种，其他段类型创建时报 illegal segment type。
- 「L0 段用普通路径创建」：NewSegment 先判断 Level_L0 走 NewL0Segment —— L0 segment 是单独分支。
- 「CGO 调用便宜」：原子缓存字段的存在正是为了避免过多 CGO 调用 —— C 边界每次调用都不便宜。
- 「LoadState 只有两个值」：sealed 用 LoadStateOnlyMeta、growing 用 LoadStateDataLoaded —— 初始加载状态与段类型绑定。
- 「Ptr 与 csegment 各管各的」：注释写明 ptr 始终与 csegment.RawPtr() 一致 —— 便于访问。

- segment released 与 unhealthy：两种不同的错误（已释放用 WrapErrSegmentNotLoaded，不健康用 ErrSegmentUnhealthy）—— 调用方要分辨。
- Pin 必须 Unpin：接口把生命周期的读锁暴露成一对操作 —— 不 Unpin 会让释放永远等下去。

- 接口注释的提醒：Some methods can not apply to all segment types —— 不是每个方法对每种段都有效。
- 缓存字段初值：-1 或 0 都可能表示「尚未计算」，判断要按字段语义。

- Goroutine 安全：读操作在 Pin 之后访问 C 段 —— 同一段可以被多个 goroutine 同时读。
- 不公开 ptrLock：外部拿不到锁 —— 只能通过 Pin / Unpin 这一对方法协调。

- 什么时候 Invalidate：段不健康或被释放时调用方应停止使用并丢弃引用 —— 继续用会拿到 segment released 错误。

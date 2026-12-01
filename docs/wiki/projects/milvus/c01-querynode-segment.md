---
project: milvus
feature: querynode-segment
title: 查询节点段
page_type: feature
schema_version: 1
refs:
  - path: ./internal/querynodev2/segments/segment.go
    symbols: [Segment]
---
## 一句话职责

`segment.go` 用 `LocalSegment` 包装 C 侧 segcore 段，通过 `Segment` 接口把“已加载段的身份、索引、加载/释放、检索与删除回放”统一成 Go 对象，并用一把 `LoadStateLock` 协调读与释放。

## 机制是什么

查询节点的段有两层：`baseSegment` 保存与 C 无关的元数据，`LocalSegment` 再叠加 segcore 句柄和缓存计数。`Segment` 接口的注释写着“Segment is the interface of a segment implementation. Some methods can not apply to all segment types，such as LoadInfo, ResourceUsageEstimate”；它把方法分成属性（`ID`/`Collection`/`Partition`/`Shard`/`Version`/`Level`/`IsSorted`）、生命周期（`PinIfNotReleased`/`Unpin`）、统计（`InsertCount`/`RowNum`/`MemSize`/`ResourceUsageEstimate`）、索引（`GetIndex`/`ExistIndex`/`Indexes`/`HasRawData`）、修改（`Insert`/`Delete`/`LoadDeltaData`/`Load`/`Release`/`Reopen`）、主键候选与 min/max PK、BM25 统计等。

`baseSegment` 的字段很关键：`loadInfo *atomic.Pointer[querypb.SegmentLoadInfo]` 让加载信息可原子替换；`version *atomic.Int64` 配 `CASVersion(old, newVersion)` 做无锁版本推进；`pkCandidate pkoracle.Candidate` 只在 growing 段默认初始化为 `pkoracle.NewBloomFilterSet`；`skipGrowingBF` 来自 `QueryNodeCfg.SkipGrowingSegmentBF`，注释写“Skip generating or maintaining BF for growing segments; deletion checks will be handled in segcore”。

`LocalSegment` 持有 `ptrLock *state.LoadStateLock`、`ptr C.CSegmentInterface`、`csegment segcore.CSegment`，注释说明 “always keep same with csegment.RawPtr(), for eaiser to access”。它还有一组带 `// cached results, to avoid too many CGO calls` 注释的原子字段：`memSize`、`binlogSize`、`relatedDataSize`、`rowNum`、`insertCount`，初值 -1 或 0 表示“尚未计算”。

`SegmentType` 是 `commonpb.SegmentState` 的别名，只有 `SegmentTypeGrowing` 与 `SegmentTypeSealed` 被定义；`ErrSegmentUnhealthy` 是包级错误。

## 怎么实现的

`NewSegment` 先看 `loadInfo.GetLevel() == datapb.SegmentLevel_L0`，若是就走 `NewL0Segment`；否则 `newBaseSegment` 解析 channel。随后按段类型选初始加载状态：sealed 用 `state.LoadStateOnlyMeta`，growing 用 `state.LoadStateDataLoaded`，其他返回 `illegal segment type %d when create segment %d`。C 段创建提交到 `GetDynamicPool()`，并构造 `segcore.CreateCSegmentRequest`，其中包含 `LoadManifest: packed.LoadManifestFromContext(ctx, loadInfo.GetManifestPath())`，说明 manifest 读取被显式带进创建阶段。

创建成功后 `initializeSegment` 调用 `separateIndexAndBinlog`，把索引信息与 binlog 分开；索引字段记入 `fieldIndexes`，非向量字段在没有 raw data 时记入 `fields`（`FieldInfo{FieldBinlog, RowCount}`）；最后 `insertCount.Store(loadInfo.GetNumOfRows())`。

读操作统一用 `PinIfNotReleased`：失败返回 `merr.WrapErrSegmentNotLoaded(s.ID(), "segment released")`，注释写“Provide ONLY the read lock operations, don't make ptrLock public to avoid abusing of the mutex”。`RowNum` 与 `MemSize` 都先 `PinIf(state.IsDataLoaded)` 或 `IsNotReleased`，再在缓存为负时提交 CGO 调用并回写，从而避免每次读都跨 CGO。

`Search` 转给 `searchWithSegment`：pin 后按 `searchReq.FilterOnly()` 区分两阶段检索，日志带 `mvcc`、`filterOnly`、`withIndex`，调用 `native.Search`，并记录 `QueryNodeSQSegmentLatencyInCore`。`Retrieve` 走 `retrySegmentReadGate`，对 sealed 段的 `IsSegmentReadGateBusy` 做指数退避重试；`RetrieveArrow` 注释明确“There is deliberately NO fallback to the protobuf path”，并说明 `common.interface.zeroCopy` 是回滚开关。

`LoadDeltaData` 先拒绝空删除，再在 `deltaMut` 下把 PK 序列化为 proto blob，通过 `CLoadDeletedRecordInfo` 调 `C.LoadDeletedRecord`；注释解释“Delta-log replay during segment load runs on the load pool, not the online-write mutate pool, so a large post-compaction replay cannot starve online insert/delete”。完成后 `rowNum.Store(-1)` 让行数失效，并 `advanceLastDeltaTimestamp` 用 CAS 推进高水位。

`Release` 按 `ReleaseScopeAll` 或 `ReleaseScopeData` 分流：前者 `C.DeleteSegment`、`Refund()` 并归还 binlog 计量，后者 `C.ClearSegmentData` 并把所有索引 `IsLoaded = false`。`startRelease` 对未知 scope 直接 `panic`，把非法枚举暴露为编程错误。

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

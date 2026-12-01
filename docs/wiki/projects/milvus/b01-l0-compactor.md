---
project: milvus
feature: l0-compactor
title: L0 压缩任务
page_type: feature
schema_version: 1
refs:
  - path: ./internal/datanode/compactor/l0_compactor.go
    symbols: [LevelZeroCompactionTask, BatchApplyRet, NewLevelZeroCompactionTask, splitAndWrite]
---
## 一句话职责

`LevelZeroCompactionTask` 把 L0 段中的删除数据按目标段主键 Bloom Filter 拆分，生成新的 delta log；它用内存预算分批处理，并把没有命中的目标段也作为“已确认”结果返回给协调层。

## 机制是什么

L0 压缩不是把所有段重新写成一个大段，而是处理“删除记录应该落到哪个已封存段”的路由问题。计划中的 `SegmentBinlogs` 被分成 `l0Segments`（`Level == SegmentLevel_L0`）和 `targetSegments`（其余级别）。L0 删除记录先合并成 `storage.DeleteData`，然后对每个目标段加载主键统计/Bloom Filter，判断每条删除 PK 是否可能存在于该段。

`LevelZeroCompactionTask` 嵌入 `io.BinlogIO`，持有 allocator、ChunkManager、compaction plan、可取消 context、`done` 通道、时间记录器和参数。`NewLevelZeroCompactionTask` 用计划预分配 log ID 区间创建 `allocator.NewLocalAllocator`，并用 `context.WithCancel` 把生命周期绑定到任务。`Complete` 向 done 通道发信号，`Stop` 取消 context 后等待 done，符合 executor 的异步任务协议。

`BatchApplyRet` 只保留 `StartIdx` 与 `Segment2Hits map[int64][]bool`：每个并行批次的 bool 切片与原始 PK 子切片一一对应。`splitAndWrite` 将命中结果还原成每个 segment 的 PK/时间戳数组，再为每段生成 V1 或 V3 deltalog。这样 Bloom Filter 只做候选过滤，真正的删除记录仍以完整批次写入目标段。

## 怎么实现的

`Compact` 先启动 OTel span，使用 `funcutil.CheckCtxValid` 拒绝已取消/超时任务；没有目标 sealed 段时返回 `illegal compaction plan with empty target segments`，注释明确这是 datacoord 生成计划的内部协议违规而不是用户输入。随后解压 L0 binlog、累加 delta 的内存大小，并调用 `process`。

`process` 读取 `L0BatchMemoryRatio`，将机器空闲内存乘比例得到 `memLimit`；若 L0 内存超过限制，返回 `ErrServiceMemoryLimitExceeded`。`getMaxBatchSize` 以 `memLimit/baseMemSize` 估算一次处理的目标段数，并尊重 `L0CompactionMaxBatchSize`：配置小于等于 0 表示不设上限。目标段按 batch 切片，每批先并行 `loadBF`，再调用 `splitAndWrite`。

`loadBF` 为每个目标段提交 future：旧 V1 路径先解压 stats log，V3 则从 manifest 的 `packed.NewStatsResolver` 取 bloom 路径；manifest 存在但没有主键 bloom 时直接报数据完整性错误。统计 PK 加载后构造 `pkoracle.NewBloomFilterSet`，用互斥锁写入结果 map，最后 `conc.AwaitAll` 等待全部完成。

`applyBFInParallel` 按 `BloomFilterApplyBatchSize` 切分全部删除 PK，在线程池中调用每个段的 `BatchPkExist`，把结果放入并发 map。`splitAndWrite` 遍历命中矩阵，聚合每段 PK 与时间戳；若段有 manifest，路径为 `basePath/_delta/<logID>` 并使用 `StorageV2`，否则用 `BuildDeltaLogPath` 与 V1 writer。它一次构造 Arrow delete record，写入、关闭 writer，并把 log size、entries、时间范围写回 `CompactionSegment`。

处理完有命中的段后，`process` 删除已返回的 segment ID；剩余 batch 目标段追加只有 `SegmentID` 的空结果。源码注释说明这次成功的 BF pass 已经证明它们没有匹配 Delete，协调层可推进 replay cursor 而无需再次采样可能已变化的段集合。

## 关键取舍

**源码事实：** `internal/datanode/compactor/l0_compactor.go`（567 行）中，`Compact` 将计划分成 L0/target 并对空 target 返回内部错误；`getMaxBatchSize` 注释写“batchSize controls the expansion ratio of deltadata in memory”，且 `maxSizeLimit <= 0` 表示无限制；`splitAndWrite` 注释为“spilt all delete data to segments”；`process` 明确对无命中目标追加空 `CompactionSegment`，用于推进 replay cursor。

**架构推论：**

- Bloom Filter 把全量 PK 匹配从精确扫描降为候选筛选，代价是需要维护 stats blob 且误报会额外写 delta。
- 以内存预算决定 batch，避免大 L0 在单次压缩中 OOM，但空闲内存波动会让吞吐不完全稳定。
- V1/V3 双路径按 manifest 选择，保护滚动升级兼容；代价是写路径和错误分类更加复杂。
- 空命中段也返回结果，让协调层前进而不重采样，牺牲一点结果消息体换取确定性。

而有一处主核明显更强：`engine/db/` 的 VACUUM/MVCC 有事务快照与可见性规则，能解释“为何删除对某快照生效”；L0 compactor 只按 PK + 时间戳重写 delta，没有 `EXPLAIN ANALYZE` 式可见性计划或 `pg_locks` 等待链。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `internal/datanode/compactor/l0_compactor.go` | `LevelZeroCompactionTask` | L0 任务状态与生命周期 |
| `internal/datanode/compactor/l0_compactor.go` | `NewLevelZeroCompactionTask` | 绑定取消上下文与预分配 ID |
| `internal/datanode/compactor/l0_compactor.go` | `BatchApplyRet` | 保存并行 Bloom 批次命中矩阵 |
| `internal/datanode/compactor/l0_compactor.go` | `splitAndWrite` | 按段聚合并写 deltalog |

## 参考

- [Milvus L0 compactor 源码](https://github.com/milvus-io/milvus/blob/master/internal/datanode/compactor/l0_compactor.go)
- [Milvus DataNode compaction 文档](https://milvus.io/docs/compaction.md)
- [Milvus segment storage 说明](https://milvus.io/docs/storage.md)

## 与主核 / AI 的关系

L0 compactor 与 `engine/db/` 的 VACUUM、WAL 回放和 segment/page 清理同构：先读取变更日志，再按主键/页目录定位目标，最后写出新的物理记录。Bloom Filter 类似主核索引扫描前的可见性/页目录过滤，但它只给“可能命中”，不能替代真正的 MVCC 判断。

按内存预算分 batch 对应主核 buffer pool 的 dirty-page 淘汰与并行 Hash Join 的内存上限；`ErrServiceMemoryLimitExceeded` 是硬失败，而 PostgreSQL 常通过 work_mem 与 spill 让计划继续执行。V1/V3 路径则像 heap page 与 TOAST 格式兼容。

给 agent 的启示：

1. 先用廉价候选过滤缩小范围，再做精确写入或校验。
2. 让批大小由可观测资源预算驱动，并提供显式上限。
3. 成功处理“无命中”也要产出确认，避免协调层重复采样。
4. 兼容多代物理格式时把分支集中在路径/编码边界。
5. 取消、超时、内存不足都要在任务生命周期中可追踪，而非静默丢弃。

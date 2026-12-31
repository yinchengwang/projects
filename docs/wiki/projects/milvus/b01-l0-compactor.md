---
project: milvus
feature: l0-compactor
title: L0 压缩任务
page_type: feature
schema_version: 2
refs:
  - path: ./internal/datanode/compactor/l0_compactor.go
    symbols: [LevelZeroCompactionTask, BatchApplyRet, NewLevelZeroCompactionTask, splitAndWrite]
---

<figure class="wiki-viz" data-viz="milvus-b01-l0-compactor" data-kind="flow-chart" data-title="Milvus L0 压缩任务：删除路由、Bloom Filter 与空结果确认"></figure>

## 一句话职责

`LevelZeroCompactionTask` 把 L0 段中的删除数据按目标段主键 Bloom Filter 拆分，生成新的 delta log；它用内存预算分批处理，并把没有命中的目标段也作为“已确认”结果返回给协调层。

## 机制是什么

L0 压缩不是把所有段重新写成一个大段，而是处理“删除记录应该落到哪个已封存段”的路由问题。计划中的 `SegmentBinlogs` 被分成 `l0Segments`（`Level == SegmentLevel_L0`）和 `targetSegments`（其余级别）。L0 删除记录先合并成 `storage.DeleteData`，然后对每个目标段加载主键统计/Bloom Filter，判断每条删除 PK 是否可能存在于该段。

`LevelZeroCompactionTask` 嵌入 `io.BinlogIO`，持有 allocator、ChunkManager、compaction plan、可取消 context、`done` 通道、时间记录器和参数。`NewLevelZeroCompactionTask` 用计划预分配 log ID 区间创建 `allocator.NewLocalAllocator`，并用 `context.WithCancel` 把生命周期绑定到任务。`Complete` 向 done 通道发信号，`Stop` 取消 context 后等待 done，符合 executor 的异步任务协议。

`BatchApplyRet` 只保留 `StartIdx` 与 `Segment2Hits map[int64][]bool`：每个并行批次的 bool 切片与原始 PK 子切片一一对应。`splitAndWrite` 将命中结果还原成每个 segment 的 PK/时间戳数组，再为每段生成 V1 或 V3 deltalog。这样 Bloom Filter 只做候选过滤，真正的删除记录仍以完整批次写入目标段。

### 为什么 BF 而不是全查

全量 PK 匹配要从精确扫描降为候选筛选 —— 段的主键统计可以预先算好存成 stats blob。

### 为什么空结果也要返回

协调层靠返回结果推进游标：不返回空结果，它不知道这一批已经处理完，会重采样。

### 为什么按段而不是按 PK 批

批的单位是目标段：每个段有自己的 BF 与输出 —— 以段切分便于并行与追加空结果。

### 为什么 BF 可以惰性构造

stats PK 加载后才构造 BloomFilterSet —— 避免每段都预建。

## 怎么实现的

`Compact` 先启动 OTel span，使用 `funcutil.CheckCtxValid` 拒绝已取消/超时任务；没有目标 sealed 段时返回 `illegal compaction plan with empty target segments`，注释明确这是 datacoord 生成计划的内部协议违规而不是用户输入。随后解压 L0 binlog、累加 delta 的内存大小，并调用 `process`。

`process` 读取 `L0BatchMemoryRatio`，将机器空闲内存乘比例得到 `memLimit`；若 L0 内存超过限制，返回 `ErrServiceMemoryLimitExceeded`。`getMaxBatchSize` 以 `memLimit/baseMemSize` 估算一次处理的目标段数，并尊重 `L0CompactionMaxBatchSize`：配置小于等于 0 表示不设上限。目标段按 batch 切片，每批先并行 `loadBF`，再调用 `splitAndWrite`。

`loadBF` 为每个目标段提交 future：旧 V1 路径先解压 stats log，V3 则从 manifest 的 `packed.NewStatsResolver` 取 bloom 路径；manifest 存在但没有主键 bloom 时直接报数据完整性错误。统计 PK 加载后构造 `pkoracle.NewBloomFilterSet`，用互斥锁写入结果 map，最后 `conc.AwaitAll` 等待全部完成。

`applyBFInParallel` 按 `BloomFilterApplyBatchSize` 切分全部删除 PK，在线程池中调用每个段的 `BatchPkExist`，把结果放入并发 map。`splitAndWrite` 遍历命中矩阵，聚合每段 PK 与时间戳；若段有 manifest，路径为 `basePath/_delta/<logID>` 并使用 `StorageV2`，否则用 `BuildDeltaLogPath` 与 V1 writer。它一次构造 Arrow delete record，写入、关闭 writer，并把 log size、entries、时间范围写回 `CompactionSegment`。

处理完有命中的段后，`process` 删除已返回的 segment ID；剩余 batch 目标段追加只有 `SegmentID` 的空结果。源码注释说明这次成功的 BF pass 已经证明它们没有匹配 Delete，协调层可推进 replay cursor 而无需再次采样可能已变化的段集合。

### applyBFInParallel 的切分

删除 PK 按 BloomFilterApplyBatchSize 切成批，线程池里并行处理 —— 并发 map 收集结果。

### 它依赖谁

allocator 与 ChunkManager 提供 log 存储：写入目标段的 delta —— 任务不自己管存储。

### 未来的并行

applyBFInParallel 用线程池按段并行 —— 段多时加速明显。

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

## 先讲个场景

### 场景一：删除记录该落到哪个段

L0 压缩处理的是「删除记录应该落到哪个已封存段」的路由问题 —— 不是把所有段重写成一个大段。

### 场景二：Bloom Filter 只做候选过滤

每条删除 PK 先问目标段的 Bloom Filter「可能在吗」，命中才在该段里生成删除记录 —— 误报只会多写 delta。

### 场景三：内存预算决定批大小

L0BatchMemoryRatio 乘空闲内存得到 memLimit；一次处理多少目标段由 memLimit 与 baseMemSize 估算。

### 场景四：空结果也要返回

没命中的目标段追加只有 SegmentID 的空 CompactionSegment —— 协调层据此推进 replay cursor。

### 场景五：本轮成功就推进游标

源码注释：这次成功的 BF pass 已经证明它们没有匹配 Delete，协调层可推进 replay cursor 而无需再次采样可能已变化的段集合。

### 场景六：任务被取消时要能停

funcutil.CheckCtxValid 拒绝已取消或超时的任务 —— 取消路径在整个 Compact 入口就被挡住。

### 场景七：五步走完一个任务

Compact 解压、process 分 batch、loadBF、applyBFInParallel、splitAndWrite —— 五步就是 L0 压缩的全部流程。

## 数据结构长什么样

### LevelZeroCompactionTask 的字段

嵌入 io.BinlogIO，持有 allocator、ChunkManager、compaction plan、可取消 context、done 通道、时间记录器与参数。

### BatchApplyRet

只保留 StartIdx 与 Segment2Hits map[int64][]bool —— 每个并行批次的 bool 切片与原始 PK 子切片一一对应。

### 计划的两类段

SegmentBinlogs 分 l0Segments（Level 等于 SegmentLevel_L0）与 targetSegments（其余级别）—— 前者是删除来源、后者是目标。

### 内存与批参数

L0BatchMemoryRatio（空闲内存比例）、L0CompactionMaxBatchSize（单批上限，小于等于 0 不设上限）、BloomFilterApplyBatchSize（切分删除 PK 的粒度）。

### NewLevelZeroCompactionTask

用计划预分配 log ID 区间创建 allocator.NewLocalAllocator，并用 context.WithCancel 把生命周期绑定到任务。

### CompactionSegment 的字段

写回 log size、entries、时间范围 —— splitAndWrite 填它们的值。

### 目标段的 BF 来源

旧 V1 路径解压 stats log；V3 从 manifest 的 packed.NewStatsResolver 取 bloom 路径 —— 两种来源。

### 任务的五个状态字段

allocator（log ID 分配器）、chunkManager（存储）、plan（计划）、ctx（可取消）、done（完成信号）—— 加上时间记录器。

### completeTask 的通道协议

Complete 向 done 通道发信号、Stop 取消 ctx 后等待 done —— 与 executor 的异步任务协议一致。

### Segment2Hits 的 key

map 的 key 是目标段 ID（int64）、值是 bool 切片 —— 与原始 PK 子切片一一对应。

### StartIdx 的含义

一批删除 PK 里的起始下标 —— 与 Segment2Hits 一起还原命中位置。

### CompactionSegment 的输出

写回 log 大小、entries 数与时间范围 —— splitAndWrite 之后填好的结果。

### 任务里嵌入 BinlogIO

LevelZeroCompactionTask 嵌入 io.BinlogIO —— 读写 binlog 的能力直接继承自它。

### 可用内存限制

memLimit 是任务级常量限制：L0 内存超过它返回 ErrServiceMemoryLimitExceeded —— 任务开始前就检查。

### 空闲内存的读取

L0BatchMemoryRatio 与当前机器空闲内存都来自系统调用 —— 结果随机器状态浮动。

### BF 结果的并发写入

loadBF 的 future 结果写进 map 时用互斥锁 —— 并发 map 不安全。

### 统计 blob 的形状

主键统计存成 stats blob：加载后能构造 pkoracle.NewBloomFilterSet —— 每段一份。

### 任务的参数来源

参数来自循环配置：L0BatchMemoryRatio、L0CompactionMaxBatchSize 与 BloomFilterApplyBatchSize 全是全局配置。

### 并发 map 的两个用途

BF 结果 map 与 apply 结果 map：前者 key 是段 ID，后者是每个删除 PK 的命中 —— 都带锁写。

### 一个 PK 一步

删除 PK 按 BloomFilterApplyBatchSize 切块 —— 每一块在每个段上一次 BatchPkExist。


### 结果里带空段的意义

空段的 CompactionSegment 只有 SegmentID —— 它是「确认」的载体，不是数据载体。

### 删除数据的内存账

storage.DeleteData 的内存累加后与 memLimit 比 —— 先算账再开工。


### allocator 的作用

log ID 由 allocator 分配（NewLocalAllocator 预分配区间）—— 每段 delta log 需要一个唯一 log ID。


### 时间记录器与观测

时间记录器记各阶段的耗时：Compact 起 OTel span —— 这一段耗时在 trace 里能查到。

### 一批里的段数

一批的段数由 memLimit 与 baseMemSize 估算再封顶 —— 段越多每批占内存越多。


### 任务与计划的关系

任务持有 plan，plan 里的 SegmentBinlogs 决定来源与目标 —— 任务不自己造批。


### 小结

段、计划、任务与 BF 统计 —— 数据结构都围绕「删除记录该去哪」这一个问题。


### 段 ID 的用法

CompactionSegment 以 SegmentID 标识目标段 —— 协调层按它更新状态。


### 阈值字段

maxSizeLimit 小于等于 0 表示不设上限 —— 与 L0CompactionMaxBatchSize 的含义相同。


### 最后

任务大小写与 plan 一致。


### 数据结构收尾

计划、任务与结果对象共同勾勒出 L0 压缩的轮廓。

## 一次操作里数据怎么变

### 一次 Compact

启动 OTel span，funcutil.CheckCtxValid 拒绝已取消或超时的任务；没有目标 sealed 段返回 illegal compaction plan with empty target segments；随后解压 L0 binlog、累加 delta 内存大小并调 process。

### 一次 loadBF

为每个目标段提交 future；统计 PK 加载后构造 pkoracle.NewBloomFilterSet，用互斥锁写入结果 map，最后 conc.WaitAll 等待全部完成。

### 一次 applyBFInParallel

按 BloomFilterApplyBatchSize 切分全部删除 PK，在线程池里调每段的 BatchPkExist，结果放入并发 map。

### 一次 splitAndWrite

遍历命中矩阵聚合每段的 PK 与时间戳；有 manifest 的段路径是 basePath/_delta/<logID> 且用 StorageV2，否则 Use BuildDeltaLogPath 与 V1 writer；构造 Arrow delete record、写入并关闭 writer，把 log size、entries、时间范围写回 CompactionSegment。

### 一次 process 的批循环

读 L0BatchMemoryRatio 得 memLimit，算 getMaxBatchSize，目标段分批；每批先 loadBF 再 splitAndWrite；处理完有命中的段后删除已返回的 segment ID。

### 一次空结果的追加

剩余 batch 目标段追加只有 SegmentID 的空结果 —— 一次成功的 BF pass 已经证明它们没有匹配的删除。

### 一次 getMaxBatchSize

用 memLimit 除以 baseMemSize 估算一次处理的目标段数，并尊重 L0CompactionMaxBatchSize —— 两个限制取小的。

### 一次 V1 与 V3 的选择

若段有 manifest：路径为 basePath/_delta/(logID) 且用 StorageV2；否则 BuildDeltaLogPath 加 V1 writer。

### 一次删除已返回的段

process 处理完有命中的段后，把这些 segment ID 从剩余目标里删掉 —— 它们已经有结果了。

### 一次 loadBF 的 future

为每个目标段提交 future，统计 PK 加载后构造 BloomFilterSet —— conc.AwaitAll 在别处等。

### 一次 OTel span

Compact 一开始就启动 span —— 任务执行时长可在 trace 里看到。

### 一次解压 L0 binlog

L0 的删除记录先合并成 storage.DeleteData —— 解压完才有完整批次。

### 一次 CompactionSegment 的填词

log 大小、entries 数与时间范围都写在结果里 —— 协调层据此更新元数据。

### 一次 Write 与 Close

Arrow delete record 写入后关闭 writer —— 之后才把尺寸写回结果。

### 一次空结果的消息体

空 CompactionSegment 只有 SegmentID —— 没有 log 路径与大小。

### 一次 Stop 的等待

Stop 取消 ctx 后等待 done —— 任务没跑完不会返回。

### 一次 Complete 的通道

向 done 通道发一次信号 —— 用通道通知而非共享标志。

### 一次 bridge 的不起眼之处

loadBF 的 future 完成后才 splitAndWrite —— BF 要先于写。

### 一次日志与指标

时间记录器记各阶段耗时 —— trace 里能看到。

### 一次 V1 stats log 的解压

V1 路径解压 stats log 得 bloom 路径 —— 旧格式仍支持。

## 边界与常见误解

- 「L0 压缩会重写整个大段」：不会，它只生成新的 delta log —— 是删除路由。
- 「Bloom Filter 命中就一定删」：不会，BF 只是候选过滤，误报会额外写 delta。
- 「空批可以直接返回空」：空批也要返回带 SegmentID 的空结果 —— 否则协调层会重采样已变化的段集合。
- 「V1 与 V3 是一回事」：按 manifest 选择：有 manifest 用 StorageV2 路径，否则走 V1 writer。
- 「manifest 里缺 bloom 没关系」：manifest 存在但缺主键 bloom 会直接报数据完整性错误。
- 「批大小可随便设」：L0CompactionMaxBatchSize 小于等于 0 表示不设上限，否则封顶 —— 且受 memLimit 限制。
- 「内存不够会自动降级」：L0 内存超过 memLimit 返回 ErrServiceMemoryLimitExceeded —— 不自动降级。
- 「空 target 是用户错」：注释明确这是 datacoord 生成计划的内部协议违规 —— 不是用户输入的问题。
- 「Stop 立刻生效」：Stop 取消 context 后还要等待 done —— 要等任务真正停下来。

- 分批的目的：以内存预算决定 batch，避免大 L0 在单次压缩中 OOM —— 空闲内存波动会让吞吐不完全稳定。
- 误报的代价：BF 误报时会在该段多写一条删除 —— 无副作用（删不存在的），只是结果多。

- 内存中的扣除：Compact 会先累加 delta 的内存大小，再与 memLimit 比 —— 不是只算目标段的 BF。
- 数据完整性错误：manifest 存在但没有主键 bloom 时直接报错 —— 不会跳过该段。

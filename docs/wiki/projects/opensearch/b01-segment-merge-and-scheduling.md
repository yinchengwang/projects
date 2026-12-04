---
project: opensearch
feature: segment-merge-and-scheduling
title: 段合并预算与合并调度
page_type: feature
schema_version: 1
refs:
  - path: server/src/main/java/org/opensearch/index/TieredMergePolicyProvider.java
    symbols: [TieredMergePolicyProvider, DEFAULT_MAX_MERGE_AT_ONCE, DEFAULT_SEGMENTS_PER_TIER, DEFAULT_MAX_MERGED_SEGMENT, DEFAULT_FLOOR_SEGMENT, getMergePolicy]
  - path: server/src/main/java/org/opensearch/index/OpenSearchTieredMergePolicy.java
    symbols: [OpenSearchTieredMergePolicy, findForcedMerges]
  - path: server/src/main/java/org/opensearch/index/shard/OpenSearchMergePolicy.java
    symbols: [OpenSearchMergePolicy, shouldUpgrade, findForcedMerges]
  - path: server/src/main/java/org/opensearch/index/LogByteSizeMergePolicyProvider.java
    symbols: [LogByteSizeMergePolicyProvider]
  - path: server/src/main/java/org/opensearch/index/MergePolicyProvider.java
    symbols: [MergePolicyProvider, INDEX_MERGE_ENABLED]
  - path: server/src/main/java/org/opensearch/index/MergeSchedulerConfig.java
    symbols: [MergeSchedulerConfig, getMaxThreadCount, isAutoThrottle, getMaxMergeCount, MAX_FORCE_MERGE_MB_PER_SEC_SETTING]
  - path: server/src/main/java/org/opensearch/index/engine/OpenSearchConcurrentMergeScheduler.java
    symbols: [OpenSearchConcurrentMergeScheduler, maybeStall, doMerge, onGoingMerges]
  - path: server/src/main/java/org/opensearch/index/merge/OnGoingMerge.java
    symbols: [OnGoingMerge]
---
## 一句话职责

用两套策略（tiered / log-byte-size）算「哪几个段该并成一段」，再由合并调度器决定「用几个线程并、并的时候要不要停写」。

## 机制是什么

**默认策略是 `TieredMergePolicy`，但它被两层包装。** 最里层是 Lucene 的 `TieredMergePolicy`，中间是 `OpenSearchTieredMergePolicy`（内部持有两个 `TieredMergePolicy` 实例：`regularMergePolicy` 与 `forcedMergePolicy`，只覆写 `findForcedMerges` 与 `findForcedDeletesMerges` 两个方法），最外层是 `OpenSearchMergePolicy extends FilterMergePolicy`（负责段版本升级）。`MergePolicyProvider` 是这堆东西的统一出口：`INDEX_MERGE_ENABLED` 为 false 时 `getMergePolicy()` 直接返回 `NoMergePolicy.INSTANCE`。

**默认参数是一组公开常量，且已从 Elasticsearch 的取值改过。** `TieredMergePolicyProvider` 声明 `DEFAULT_EXPUNGE_DELETES_ALLOWED = 10d`、`DEFAULT_FLOOR_SEGMENT = 16MB`、`DEFAULT_MAX_MERGE_AT_ONCE = 30`（`MIN_DEFAULT_MAX_MERGE_AT_ONCE = 2`）、`DEFAULT_MAX_MERGED_SEGMENT = 5GB`、`DEFAULT_SEGMENTS_PER_TIER = 10.0d`、`DEFAULT_RECLAIM_DELETES_WEIGHT = 2.0d`、`DEFAULT_DELETES_PCT_ALLOWED = 20.0d`。`floor_segment` 是 16MB 不是 2MB，注释直接给了理由：「Use 16MB floor size to match Lucene default. See https://github.com/apache/lucene/pull/14189」——这是跟随上游 Lucene 的改动，不是 OpenSearch 自己拍的。

**合并策略的判据是「预算 + 最小代价」。** 类注释写得很完整：先算这个索引允许多少段（budget），超了才排；排序按「有效大小」（考虑删除比例）降序；代价 = 偏斜度（最大段 / 最小段）× 总大小 × 回收的删除比例，偏斜小、体积小、回收多的候选胜出；若合并结果会超过 `max_merged_segment` 就减少一次并的段数（极端情况下一次只并 1 个有删除的段）。

**两套策略并存，选择靠索引级 setting。** `LogByteSizeMergePolicyProvider` 提供另一条路径：只并相邻段、按字节大小分级，适合时间序列 / 追加型索引（段的时间顺序就是大小顺序）。`TieredMergePolicyProvider` 则允许并**不相邻**的段。

**调度与策略是两层，线程数有三档回落。** `MergeSchedulerConfig` 管线程：`index.merge.scheduler.max_thread_count`、`max_merge_count`、`auto_throttle`、`max_force_merge_mb_per_sec`。绝对默认值是 `Math.max(1, Math.min(4, allocatedProcessors / 2))`，落在 `ClusterMergeSchedulerConfig.getClusterMaxThreadCountDefault`；`max_merge_count` 的绝对默认是 `max_thread_count + 5`。`ClusterMergeSchedulerConfig` 的注释把这套三档优先级（索引级 > 集群级 > 绝对默认）和「一条铁律：max_thread_count <= max_merge_count」写成了表。

## 怎么实现的

`TieredMergePolicyProvider` 的构造函数逐条读 setting 再 set 到内部策略上：`setNoCFSRatio`、`setForceMergeDeletesPctAllowed`、`setFloorSegmentMB`、`setMaxMergeAtOnce`、`setMaxMergedSegmentMB`、`setSegmentsPerTier`、`setDeletesPctAllowed`。`mergesEnabled == false` 时打一条警告：「this should only be used in tests and can cause serious problems in production environments」。`getMergePolicy()` 就是 `mergesEnabled ? tieredMergePolicy : NoMergePolicy.INSTANCE`。

`OpenSearchTieredMergePolicy` 的类注释一句话交代了它存在的唯一理由：「Wrapper around TieredMergePolicy which does not respect setMaxMergedSegmentMB on forced merges, but DOES respect it on only_expunge_deletes. See LUCENE-7976」。两个实例的分工因此是：`findForcedMerges` 走 `forcedMergePolicy`（**无视** `max_merged_segment`，force-merge 能把段并到任意大），`findForcedDeletesMerges` 走 `regularMergePolicy`（**尊重**该上限）。所有 setter 都同时改两边，只有 `setMaxMergedSegmentMB` 例外，源码里专门留了注释「only setter that must NOT delegate to the forced merge policy」。

`OpenSearchMergePolicy.shouldUpgrade` 是「后台合并顺带升格式」的实现：取段的 Lucene 版本与当前版本比，`cur.major > old.major` 一律升级；`cur.minor > old.minor` 且不在「只升远古段」模式时也升级。`findForcedMerges` 里 `MAX_CONCURRENT_UPGRADE_MERGES = 5` 限制一次返回的升级合并数，注释解释了为什么「只有 0 个段需要升级时才清 `upgradeInProgress`」——因为 IndexWriter 可能静默拒绝一个已经被自然合并掉的段，过早清除标志会让升级半途而废。

`OpenSearchConcurrentMergeScheduler.doMerge` 的骨架是：算 `totalNumDocs` / `totalSizeInBytes` / 起始时间 → `mergeStatsTracker.beforeMerge` → `new OnGoingMerge(merge)` 加进 `onGoingMerges` → `beforeMerge(onGoingMerge)` → 调父类真正合并 → `finally` 里 remove + `afterMerge` + 记耗时。`OnGoingMerge` 只暴露 `getId`、`getTotalBytesSize`、`getMergedSegments`，它的存在本身就是「哪些段正在被合并」的注册表，供 `_nodes/stats` 与「别重复并同一段」的判断使用。

`maybeStall` 是最能说明设计取向的一行：**直接 `return true`**，注释是「Don't stall here, because we do our own index throttling (in InternalEngine.IndexThrottle) when merges can't keep up」。也就是 Lucene 原生的「合并跟不上就停写」被关掉了，改由引擎侧限流。`getMergeThread` 只做一件额外的事：给合并线程改名成 `[index][shardId]: merge-thread` 形式，便于 jstack 定位。

`stats()` 里 `config.isAutoThrottle() ? getIORateLimitMBPerSec() : Double.POSITIVE_INFINITY`，把「自动限流」翻译成统计里的 MB/s 字段；`refreshConfig` 在每次用前同步一次索引设置，所以这些参数可以热改。

## 关键取舍

**源码事实：** `TieredMergePolicyProvider` 的 `DEFAULT_MAX_MERGE_AT_ONCE = 30`、`DEFAULT_FLOOR_SEGMENT = 16MB`（注释指向 Lucene PR 14189）、`DEFAULT_DELETES_PCT_ALLOWED = 20.0d`、`DEFAULT_RECLAIM_DELETES_WEIGHT` 被标 `Property.Deprecated`；`OpenSearchConcurrentMergeScheduler.maybeStall` 的 `return true` 与那句「we do our own index throttling」；`OpenSearchMergePolicy.MAX_CONCURRENT_UPGRADE_MERGES = 5`；`ClusterMergeSchedulerConfig` 的「The One Rule: MAX_THREAD_COUNT <= MAX_MERGE_COUNT」；`MergeSchedulerConfig.getDefaultMergeCount` 的 `+ 5`。

**架构推论：** 「策略 / 调度 / 限流」被拆成三层，各自独立可调：策略回答「并谁」（纯逻辑，无 IO），调度回答「几个线程」（线程池），限流回答「多快」（IO 速率）。`maybeStall` 返回 true 就是把第三层的责任从 Lucene 搬到了 `InternalEngine`，这样限流能感知「索引压力」而不只是「合并积压」。

**架构推论：** `max_merge_count = max_thread_count + 5` 的 `+5` 是给「排队中的合并」留的缓冲：允许 5 个合并在等线程，超过才拒绝新合并请求。这避免「刚提交的合并被立刻打回」导致策略反复重算。

**架构推论：** 16MB floor segment 意味着「小于 16MB 的段被视为同尺寸」，所以一次 flush 产生的小段会被迅速归并；代价是写入初期会有更多 IO 被合并吃掉。这个默认值来自 Lucene 而不是 OpenSearch，改动它会让行为与上游分叉。

**而有一处主核明显更强：** 主核 `engine/db/` 的空间回收（`heap_compact.c`、`freelist.c`、`pager_free.c`）是**页级、可增量**的：能释放单页、能复用 freelist、能在线整理；OpenSearch 的合并是**段级、整段重写**的，合并一个 5GB 段要读写 5GB 数据，且期间旧段仍占磁盘。主核还有 `db_ckpt.c` 之类的检查点把「回收进度」持久化，OpenSearch 的 `MergeStats` 只有计数与时延，没有「这次合并回收了多少字节、还剩多少待回收」的账。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `index/TieredMergePolicyProvider.java` | `DEFAULT_MAX_MERGE_AT_ONCE` | 一次最多并多少段（30） |
| `index/TieredMergePolicyProvider.java` | `getMergePolicy` | 开关式的策略出口 |
| `index/MergePolicyProvider.java` | `INDEX_MERGE_ENABLED` | 全局关合并的开关 |
| `index/LogByteSizeMergePolicyProvider.java` | `LogByteSizeMergePolicyProvider` | 只并相邻段的另一套策略 |
| `index/shard/OpenSearchMergePolicy.java` | `shouldUpgrade` | 后台合并顺带升 Lucene 格式 |
| `index/MergeSchedulerConfig.java` | `MAX_FORCE_MERGE_MB_PER_SEC_SETTING` | force-merge 的速率上限 |
| `index/engine/OpenSearchConcurrentMergeScheduler.java` | `maybeStall` | 关闭 Lucene 原生停写 |
| `index/merge/OnGoingMerge.java` | `OnGoingMerge` | 在飞合并的登记对象 |

## 参考

- [OpenSearch 官方文档：Merge 设置](https://docs.opensearch.org/latest/index-modules/merge/)
- [Lucene 的 TieredMergePolicy](https://lucene.apache.org/core/9_0_0/core/org/apache/lucene/index/TieredMergePolicy.html)
- [Lucene PR 14189：floor segment 默认值调整](https://github.com/apache/lucene/pull/14189)
- [OpenSearch 源码仓库](https://github.com/opensearch-project/OpenSearch)

## 与主核 / AI 的关系

对照主核 `engine/db/`：主核没有「段」这一层，空间单位是固定大小的页（`page.c` / `pager.c`），回收是标记 + freelist 复用；OpenSearch 的最小不可变单位是一整段，回收必须整段重写。主核的 checkpoint 记录回收水位，OpenSearch 靠 `CombinedDeletionPolicy` 记录「安全提交点」，二者都在回答「哪些历史可以丢」。

对 agent 工程的启示：其一，**把「策略」与「执行」拆成两个可独立配置的层**（`MergePolicyProvider` 与 `MergeSchedulerConfig` 分开，agent 调优时能只动一边）；其二，**默认值要带出处**（16MB 那条注释指向具体 PR，agent 才敢判断「改它会不会与上游分叉」）；其三，**关闭某个原生机制时要显式接管它的责任**（`maybeStall` 返回 true 的同时必须有人做限流，否则就是无声的降级）；其四，**给在飞的操作建登记对象**（`OnGoingMerge` 让 agent 能查出「现在在并什么」，而不是只能看日志）；其五，**配置优先级要做成表格写进代码注释**，三档回落 + 一条约束（thread ≤ merge count）比十行散文可靠。

---
project: opensearch
page_type: overview
display_name: OpenSearch
repo: https://github.com/opensearch-project/OpenSearch
license: Apache-2.0
language: Java
stars: 14052
stars_as_of: 2026-11-23
refs:
  - path: server/src/main/java/org/opensearch/index/engine/InternalEngine.java
    symbols: [InternalEngine]
  - path: server/src/main/java/org/opensearch/index/shard/IndexShard.java
    symbols: [IndexShard]
  - path: server/src/main/java/org/opensearch/index/mapper/MapperService.java
    symbols: [MapperService]
  - path: server/src/main/java/org/opensearch/index/TieredMergePolicyProvider.java
    symbols: [TieredMergePolicyProvider]
  - path: server/src/main/java/org/opensearch/index/translog/Translog.java
    symbols: [Translog]
  - path: server/src/main/java/org/opensearch/cluster/routing/allocation/AllocationService.java
    symbols: [AllocationService]
  - path: server/src/main/java/org/opensearch/indices/recovery/RecoverySourceHandler.java
    symbols: [RecoverySourceHandler]
  - path: server/src/main/java/org/opensearch/cluster/coordination/Coordinator.java
    symbols: [Coordinator]
  - path: server/src/main/java/org/opensearch/gateway/PersistedClusterStateService.java
    symbols: [PersistedClusterStateService]
  - path: server/src/main/java/org/opensearch/search/aggregations/Aggregator.java
    symbols: [Aggregator]
---
## 一句话职责

Java 写的分布式搜索与分析引擎：以 Lucene 段为存储单位，靠集群状态 + 分片副本 + translog 提供近实时检索与容错。

## 机制是什么

**OpenSearch 是 Elasticsearch 7.10.2 的 Apache-2.0 分支（2021 年由 AWS 主导 fork）。** 它保留了上游的架构骨架：Lucene 段与合并、分片副本、cluster state、peer recovery、快照；同时改掉了两处最显眼的命名与设计：`MasterService` 变成 `ClusterManagerService`（cluster-manager 词汇全面取代 master），并新增了上游没有的能力（远端存储 / 可搜索快照、段复制、star-tree 聚合预计算、批量 gateway 分配）。

**五个机制域各两篇。** A 组讲映射与分析器、BM25 与查询 DSL；B 组讲段合并与调度、refresh/flush/translog；C 组讲分片分配与均衡、主副本恢复；D 组讲选主与两阶段发布、集群状态落盘与快照；E 组讲 scroll/PIT、聚合框架。每组两篇的分界都是「谁负责算」与「谁负责搬」，这不只是版面安排，而是这份代码里最稳定的分层。

**读这套代码要认三件事。** 其一，**一切以「每分片一个 Lucene 索引」为前提**：`IndexShard` 就是一层薄壳，`InternalEngine` 才对 Lucene 说话；其二，**元数据与数据是两条完全独立的持久化路径**：元数据进裸 Lucene 索引（`PersistedClusterStateService`），数据进段文件 + translog；其三，**分布式部分靠协议不靠锁**：term 单调 + quorum 不相交 + 两阶段发布，正确性由协议保证，出错时只能靠日志反推。

## 怎么实现的

本批 10 篇覆盖的调用链，可以按「写入 → 可见 → 恢复 → 查询」串起来：

写入从 `IndexShard.applyIndexOperationOnPrimary` 进，落 `InternalEngine.index`：先 `indexingStrategyForOperation` 决定「新增 / 更新 / 忽略」，再 `indexIntoLucene`，同时 `translogManager` 追加一条。`IndexingStrategyPlanner` 与 `PrimaryOperationPolicy` 这套「策略对象」是 OpenSearch 自己抽的（上游是方法内分支），目的是让「主 / 副本 / 恢复」三种来源走不同策略而不复制代码。

可见性由 `InternalEngine.refresh` 控制：只换 reader，不写盘；`RefreshListeners` 提供「写完立刻读」的同步后门。持久性由 `flush` 与 translog 负责：`CombinedDeletionPolicy` 算出安全提交点，把「哪些 Lucene 提交可删」与「哪些 translog 代可删」用同一个 local checkpoint 绑定。

容错由两条链负责：`AllocationService.reroute` 把「未分配的分片」摆到节点上（decider 三值投票 + 权重均衡），`PeerRecoverySourceHandler` 与 `LocalStorePeerRecoverySourceHandler` 把数据补齐（先判能否只补操作，否则搬段文件再补 translog）。分片落在哪台机器上这件事，由 `BalancedShardsAllocator` 的本地 / 远端两条路径分别处理。

集群元数据由 `Coordinator` 用带 term 的多数派协议发布：pre-vote → start-join → join → publish → apply-commit 五步，`Publication.onPossibleCommitFailure` 保证「注定失败的发布立刻收敛」。状态落盘用 `PersistedClusterStateService` 的裸 Lucene 索引（global / index 两类文档 + 四个 commit userData 键）。

查询侧分两条：`QueryPhase` 走收集器链（`QueryCollectorContext`），scroll 用 `ScrollContext` 记住「上次读到哪」并靠 `canEarlyTerminate` 跳过；聚合走 `Aggregator` 树 + `SubAggCollectionMode` 两趟扫，最后 `InternalAggregations.reduce` 按聚合名归并。

**盘点数据**：仓内 19533 个文件；`server/src/main/java/org/opensearch/` 下 5110 个 `.java`、约 94.4 万行。按包：`index/` 1030 文件 / 221493 行、`search/` 909 / 175118、`action/` 1056 / 148230、`cluster/` 341 / 89373、`indices/` 162 / 32774、`gateway/` 67 / 19144、`snapshots/` 30 / 11119、`repositories/` 37 / 12532。`index/` 内部最大的是 `mapper/`（132 / 38977）与 `engine/`（163 / 33744）；`search/` 内部 `aggregations/` 独占 540 文件 / 105034 行。

- **v2 新增**：[`f01-inverted-postings.md`](f01-inverted-postings.md) —— 倒排表词项查询到 Lucene 格式与 _id fuzzy 短路的分派链
- **v2 新增**：[`f32-tiered-merge-selection.md`](f32-tiered-merge-selection.md) —— TieredMergePolicy 分层：从大小取整、预算到可控的写放大

- **v2 新增**：[`f33-merge-scheduler-concurrency.md`](f33-merge-scheduler-concurrency.md) —— MergeScheduler 并发：线程槽、在途合并与自适应减速

- **v2 新增**：[`f34-merge-execution-lifecycle.md`](f34-merge-execution-lifecycle.md) —— Merge 的执行过程：从旧段读出、文件集合到原子换段与延迟删除
- **v2 新增**：[`f35-stats-flags-bitset-aggregation.md`](f35-stats-flags-bitset-aggregation.md) —— 索引统计的位图开关：分组位打包进 long，附加选项按版本裁剪，聚合逐分片相加
- **v2 新增**：[`f36-retention-lease-immutable-collection.md`](f36-retention-lease-immutable-collection.md) —— 保留租约：四字段不可变租约、集合带任期与版本、新建全查而读回不查
- **v2 新增**：[`f37-seqno-sentinels-min-max.md`](f37-seqno-sentinels-min-max.md) —— 序号哨兵：-1 无操作 / -2 未分配、min/max 的先认哨兵、三个 checkpoint 只有一条必然不等式
- **v2 新增**：[`f38-segment-replication-stats-lag-ledger-version-guard.md`](f38-segment-replication-stats-lag-ledger-version-guard.md) —— 段复制滞后账本：只统计主分片、两层并发累加、输出可读串、版本号决定字段写不写
- **v2 新增**：[`f39-bucketed-directory-child-prefix-filter.md`](f39-bucketed-directory-child-prefix-filter.md) —— 目录包装只过滤列全部：前缀约定剔子层条目、其余透传；附两个纯接口契约
- **v2 新增**：[`f40-tracer-factory-optional-chain-and-noop.md`](f40-tracer-factory-optional-chain-and-noop.md) —— Optional 映射链与单例空实现、关闭只关一次的原子闸门、三行转发与包级类
- **v2 新增**：[`f41-stream-limiter-pause-and-priority-levels.md`](f41-stream-limiter-pause-and-priority-levels.md) —— 流限速的攒数–门槛–清零–通知、六级优先级枚举的声明次序与字节值、分包取流的位置与大小
- **v2 新增**：[`f42-blobstore-small-types-and-delete-result.md`](f42-blobstore-small-types-and-delete-result.md) —— 删除结果的不可变累加、内容加版本令牌、两方法元数据口子、两个父类不同的失败类型
- **v2 新增**：[`f43-input-stream-with-metadata-closeable.md`](f43-input-stream-with-metadata-closeable.md) —— InputStreamWithMetadata：两个 final 字段、两个读法、close 只关流且判空；流可为空与元数据不判空的不对称

- **v2 新增**：[`f02-immutable-segment.md`](f02-immutable-segment.md) —— 段不可变：写入追加、refresh 换可见、合并重写与提交点回收
- **v2 新增**：[`f03-segment-infos-commit-point.md`](f03-segment-infos-commit-point.md) —— segments_N 提交点、safe/last 提交与重启恢复基座
- **v2 新增**：[`f04-docvalues-columnar.md`](f04-docvalues-columnar.md) —— DocValues 列式字段：写入预建列，排序聚合顺序读，倒排表只管定位
- **v2 新增**：[`f05-stored-fields-row-store.md`](f05-stored-fields-row-store.md) —— Stored Fields 行存：visitor 把字段筛选下推进 Lucene，派生字段走单字段取回
- **v2 新增**：[`f06-norms-field-length.md`](f06-norms-field-length.md) —— Norms 字段长度因子：text/keyword 默认值、单向合并约束与逐字段相似度
- **v2 新增**：[`f07-compound-file-cfs.md`](f07-compound-file-cfs.md) —— 复合文件 CFS：小段打包、hybrid 目录按扩展名分派 mmap 与 NIO

- **v2 新增**：[`f08-indexwriter-lucene-bridge.md`](f08-indexwriter-lucene-bridge.md) —— IndexWriter 与 Lucene 对接：配置翻译、写入门面与失败分类

- **v2 新增**：[`f09-settings-parsing-validation.md`](f09-settings-parsing-validation.md) —— 索引 Settings 解析：四层合并、注册表校验与坏配置早拒绝

- **v2 新增**：[`f10-lock-and-file-handle.md`](f10-lock-and-file-handle.md) —— 分片锁、Lucene 写锁与目录工厂的三层防并发与崩溃清理

- **v2 新增**：[`f11-translog-role.md`](f11-translog-role.md) —— Translog 兜住未提交写：帧格式、checkpoint、先缓冲后 fsync 与崩溃重放窗口

- **v2 新增**：[`f12-translog-writer-append.md`](f12-translog-writer-append.md) —— TranslogWriter 按序追加：帧布局、偏移/序号记账、三层锁与阈值刷盘

- **v2 新增**：[`f13-translog-reader-recovery.md`](f13-translog-reader-recovery.md) —— TranslogReader 与恢复：头部校验、跨代快照去重、按类型分派重放

- **v2 新增**：[`f14-translog-deletion-policy.md`](f14-translog-deletion-policy.md) —— TranslogDeletionPolicy：保留取 max、锁取 min，算出最小必需代后删旧文件

- **v2 新增**：[`f15-translog-fsync-policy.md`](f15-translog-fsync-policy.md) —— Translog fsync 策略：REQUEST 每请求落盘、ASYNC 定时同步的吞吐与安全取舍

- **v2 新增**：[`f16-translog-seqno.md`](f16-translog-seqno.md) —— Translog 与 seqno：seqNo+primaryTerm 身份、反向读去重与主副传递时序（深页）

- **v2 新增**：[`f17-translog-replication.md`](f17-translog-replication.md) —— Translog 与复制：主分片先落日志、副本各自落日志、确认汇总后才返回

- **v2 新增**：[`f18-refresh-near-real-time.md`](f18-refresh-near-real-time.md) —— Refresh 与近实时：定时换 reader 让新 segment 可见，区分 refresh 与 flush、段复制路径

- **v2 新增**：[`f19-refresh-listeners.md`](f19-refresh-listeners.md) —— RefreshListeners：WAIT_UNTIL 写挂起队列、按 location 精确唤醒与队列满强刷兜底

- **v2 新增**：[`f20-translog-checkpoint.md`](f20-translog-checkpoint.md) —— 检查点：用小于 512 字节的原子文件记录已 fsync 的偏移与序号边界，缩短恢复范围

- **v2 新增**：[`f21-translog-rollover.md`](f21-translog-rollover.md) —— 轮转：大小阈值或任期变化触发换文件、冻结旧代，安全提交后再回收

- **v2 新增**：[`f22-translog-corruption-handling.md`](f22-translog-corruption-handling.md) —— 损坏处理：检查点/文件头/checksum/任期层层校验，失败即拒载，远端缓存可丢弃重试

- **v2 新增**：[`f23-refresh-policy.md`](f23-refresh-policy.md) —— RefreshPolicy：NONE/IMMEDIATE/WAIT_UNTIL 三种策略的分支、可见性与等待时序（深页）

- **v2 新增**：[`f24-flush-and-translog-commit.md`](f24-flush-and-translog-commit.md) —— Flush 与 translog 提交：四条件触发、先轮转后提交、写提交点与回收旧日志

- **v2 新增**：[`f25-flush-trigger-conditions.md`](f25-flush-trigger-conditions.md) —— Flush 触发条件：大小阈值、空闲、周期间隔与合并后标志四条自动路径

- **v2 新增**：[`f26-memory-buffer-baseline.md`](f26-memory-buffer-baseline.md) —— Memory buffer 与基准：节点共享内存预算、refresh 翻段清空、超预算 refresh 与 1.5 倍限流（深页）

- **v2 新增**：[`f27-version-map-realtime-read.md`](f27-version-map-realtime-read.md) —— VersionMap 实时读：current/old 双表交接、键锁、墓碑与 unsafe 自动 id 优化

- **v2 新增**：[`f28-segment-warmer.md`](f28-segment-warmer.md) —— Segment warmer：refresh 后预热全局序数与 nested bitset、并行 handle 等待与合并段复制预热

- **v2 新增**：[`f29-flush-lock-concurrency.md`](f29-flush-lock-concurrency.md) —— flush 与写入的双锁协同：读锁放行写入、flushLock 串行提交、提交前 drain 在途 translog 批次

- **v2 新增**：[`f30-recovery-post-flush.md`](f30-recovery-post-flush.md) —— 恢复末段 translog 重放后由 onAfterTranslogRecovery 回调触发 flush，固化提交点并回收旧日志

- **v2 新增**：[`f31-merge-policy-role.md`](f31-merge-policy-role.md) —— MergePolicy 挑合并伙伴控制段数与写放大：tiered 默认策略、包装链、forced 与 regular 的分叉
- **v2 新增**：[`f55-weighted-routing-request-builders.md`](f55-weighted-routing-request-builders.md) —— 加权路由的 ClusterDeleteWeightedRoutingRequestBuilder 与 ClusterGetWeightedRoutingRequestBuilder：setVersion / setRequestLocal / setAwarenessAttribute；两个 Action 类的 NAME 与 INSTANCE
- **v2 新增**：[`f56-weighted-routing-responses.md`](f56-weighted-routing-responses.md) —— 加权路由三个响应：put/delete 继承 AcknowledgedResponse（只 acknowledged），get 继承 ActionResponse + ToXContentObject 带权重与版本
- **v2 新增**：[`f57-ewma-moving-average.md`](f57-ewma-moving-average.md) —— ExponentiallyWeightedMovingAverage：AtomicLong 存 double 位、addValue 用 compareAndSet 循环更新
- **v2 新增**：[`f58-rule-routing-service-registry.md`](f58-rule-routing-service-registry.md) —— OpenSearch 的 RuleRoutingService 接口与 RuleRoutingServiceRegistry：重名与未知都抛 IllegalArgumentException
- **v2 新增**：[`f59-weighted-routing-delete-transport.md`](f59-weighted-routing-delete-transport.md) —— OpenSearch 的 TransportDeleteWeightedRoutingAction：删加权路由权重的传输动作

## 关键取舍

**源码事实：** `MergePolicyProvider` 的 `INDEX_MERGE_ENABLED`；`OpenSearchConcurrentMergeScheduler.maybeStall` 直接 `return true` 并把限流责任交给 `InternalEngine`；`InternalEngine` 的注释「it is intentional that we never refresh both internal / external together」；`Publication.onPossibleCommitFailure` 的「non-failed nodes do not form a quorum」；`PersistedClusterStateService` 用裸 Lucene 索引存元数据（`TYPE_FIELD_NAME` / `DATA_FIELD_NAME` / `GLOBAL_TYPE_NAME` / `INDEX_TYPE_NAME`）；`ShardsBatchGatewayAllocator` 的 `DEFAULT_SHARD_BATCH_SIZE = 2000`；`TieredMergePolicyProvider.DEFAULT_FLOOR_SEGMENT` 是 16MB 并注明对齐 Lucene PR 14189。

**架构推论：** 「元数据 / 数据」两条路径分离，是这套系统可运维性的基础：元数据小、可整体重建、可用 `cluster/state` API 看；数据大、不可重建、只能靠副本与快照。把两者混在一起（例如把 mapping 写进每个段）会让「元数据损坏」变成灾难。

**架构推论：** 「分布式靠协议」意味着调试范式与单机库完全不同：单机库能「重放到一致」，分布式只能「证明不可能更坏」。这解释了为什么这份代码里大量使用断言（`assert Thread.holdsLock(mutex)`、`assert mode == Mode.LEADER`）—— 它们不是给生产用的，是给「证明」用的。

**架构推论：** 命名从 master 改成 cluster-manager 不只是措辞：`ClusterManagerService` 与 `ClusterApplierService` 的职责被明确成「算状态」与「用状态」，这让「谁是决策者」在类名上就成立。

**而有一处主核明显更强：** 主核 `engine/db/` 用一套统一的页格式贯穿所有模态（relational / blob / graph / json / vector / ft / geo / ts），检查点、WAL、freelist 都建立在同一层之上，因此「备份、校验、恢复」三件事只有一份实现。OpenSearch 的对应能力分散在四条互不相通的路径上：段文件（`index/store/`）、translog（`index/translog/`）、集群状态（`gateway/PersistedClusterStateService`）、快照（`repositories/blobstore/`），每条各有自己的格式版本、校验方式与恢复流程；想「证明这份备份是自洽的」需要同时懂四种格式。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `index/engine/InternalEngine.java` | `InternalEngine` | 写入、refresh、flush 的总实现 |
| `index/shard/IndexShard.java` | `IndexShard` | 分片级门面（状态机 + 操作许可） |
| `index/mapper/MapperService.java` | `MapperService` | 映射合并与分析器装配 |
| `index/TieredMergePolicyProvider.java` | `TieredMergePolicyProvider` | 段合并预算 |
| `index/translog/Translog.java` | `Translog` | 操作日志与代际 |
| `cluster/routing/allocation/AllocationService.java` | `AllocationService` | 分片摆放的总控 |
| `indices/recovery/RecoverySourceHandler.java` | `RecoverySourceHandler` | 主副本恢复模板 |
| `cluster/coordination/Coordinator.java` | `Coordinator` | 选主与发布的实现者 |
| `gateway/PersistedClusterStateService.java` | `PersistedClusterStateService` | 元数据落盘 |
| `search/aggregations/Aggregator.java` | `Aggregator` | 聚合收集器基类 |

## 参考

- [OpenSearch 官方文档](https://docs.opensearch.org/latest/)
- [OpenSearch 源码仓库](https://github.com/opensearch-project/OpenSearch)
- [OpenSearch 的 AGENTS.md（构建、测试与兼容性纪律）](https://github.com/opensearch-project/OpenSearch/blob/main/AGENTS.md)
- [Lucene 的索引与段设计](https://lucene.apache.org/core/9_0_0/core/org/apache/lucene/index/package-summary.html)
- [Raft 论文（选主与日志复制的原始设计）](https://raft.github.io/raft.pdf)

## 与主核 / AI 的关系

OpenSearch 与主核（多模态数据库内核 `engine/db/`）在六个问题上同构但取向不同：**写入顺序**（translog 先行 vs WAL 先行）、**可见性**（refresh 换 reader vs MVCC 快照）、**空间回收**（整段重写 vs 页级 freelist）、**元数据**（集群状态 + 裸 Lucene 索引 vs catalog 表）、**容错**（副本 + peer recovery vs 单机重放）、**查询**（收集器树 vs 执行器算子）。

**其一，副本 vs 重放。** OpenSearch 的容错靠「多一份数据」，恢复的代价与分片大小相关；主核靠「重放到一致」，代价与增量相关。前者能扛机器级故障，后者只能扛进程级故障。

**其二，段 vs 页。** 段不可变，所以段内数据结构可以假定只读，省掉并发控制；页可变，所以每页都要 latch 与脏页追踪。段合并要整段重写，页回收只要改 freelist。

**其三，集群状态 vs catalog。** 前者是「一份被广播的状态」，后者是「一个可查询的目录」。主核能 SQL 查元数据，OpenSearch 只能按 API 取。

**其四，收集器树 vs 算子计划。** 前者没有代价模型，靠人调 `collect_mode` 与 filter；后者可 EXPLAIN、可换算子。

**其五，两阶段发布 vs 事务提交。** 前者的正确性来自「quorum 不相交」的数学证明，后者来自「锁 + WAL 顺序」的工程约束。

对 agent 工程的整体启示：其一，**把「谁在写」与「写什么」分开建模**（`MergeReason`、`Operation.Origin`、`RecoverySource` 三处枚举都在做这件事，agent 读一个枚举就能确定分支意图）；其二，**决策必须自解释**（`Decision.Type` 三值 + `_cluster/allocation/explain` 能让 agent 自主定位「为什么红」，只有 yes/no 的系统必须靠人猜）；其三，**临界动作前先证伪**（pre-vote 的教训具有普适性：任何「提升自己地位」的动作前先花一轮确认有可能成功）；其四，**周期性 / 阈值型机制必须能自我失效**（`shouldPeriodicallyFlush` 那段注释值得背下来：任何「达到阈值就做」的机制都要回答「做完之后会不会立刻又满足」）；其五，**给运行期状态留可查面**（`OnGoingMerge`、`MergeStats`、`SnapshotsInProgress`、`PitService` 的逐条结果，都是「让 agent 能问出发生了什么」的最小投入；缺了它们，agent 只能读日志猜）。

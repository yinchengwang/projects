---
project: weaviate
page_type: overview
display_name: Weaviate
repo: https://github.com/weaviate/weaviate
license: NOASSERTION
language: Go
stars: 16959
stars_as_of: 2026-11-23
refs:
  - path: adapters/repos/db/lsmkv/store.go
    symbols: [Store, AcquireBucketConsistentViewForRead]
  - path: adapters/repos/db/vector/hnsw/index.go
    symbols: [hnsw, entryPointID]
  - path: usecases/traverser/hybrid/hybrid_fusion.go
    symbols: [FusionRanked, FusionRelativeScore]
---
## 一句话职责

开源向量数据库：把对象、属性倒排与向量索引装进同一个 shard，用 GraphQL/REST 对外提供语义检索、BM25 与混合搜索。

## 机制是什么

**Weaviate 的价值在于「一个 class 一套存储栈」**：DB 持有每个 collection 的 Index，Index 管 shard 与租户，Shard 同时持有 LSM Store（对象/属性/倒排）、向量索引与 WAL。

**第一个独有面是 `lsmkv` 六种桶策略**（`adapters/repos/db/lsmkv/strategies.go`）：`StrategyReplace` / `StrategySetCollection` / `StrategyMapCollection` / `StrategyRoaringSet` / `StrategyRoaringSetRange` / `StrategyInverted`，同一套 memtable→WAL→segment 机制服务对象、过滤位图与 BM25 词项。

**第二个独有面是向量索引三态**：HNSW 图索引（`entryPointID` / `selectNeighborsHeuristic` / PQ/SQ/BQ/RQ 量化）、Flat 暴力索引、Dynamic 在数据量超过阈值后按持久状态机（`verdictUpgraded` / `upgradingMarkerKey` 两套键空间）升级到 HNSW。

**第三个独有面是检索融合**（`usecases/traverser/hybrid/`）：`sparseSearch` 走 BM25、`denseSearch` 走向量，再由 `FusionRanked`（RRF 风格）或 `FusionRelativeScore`（归一化分数）合并。

## 怎么实现的

本文按 5 个机制域、10 篇机制页组织。**A 对象与索引存储**、**B 向量索引与量化**、**C 全文与混合检索**、**D 多租户与分布式**、**E 接口与模块**，每组 2 篇。

**A 组**：LSM 存储页讲 `Store` 以 `AcquireBucketForRead`/`AcquireBucketConsistentViewForRead` 固定 bucket 生命周期，`Bucket` 用 `lifetimeLock` 外、`flushAndSwitchMu` 内的锁序，WAL 经 `lazyCommitLogger` 懒创建。对象分析页讲 `Object` 的 `Vectors`/`MultiVectors` 多目标向量、`FromBinaryDisk` 系列解码路径，`analyzeProps`/`analyzeValue` 把属性切成 `Countable`，`PropertyOverlay` 支持在线改 tokenization 的迁移。

**B 组**：HNSW 页讲 `hnsw` 的 `entryPointID`/`efConstruction`/`flatSearchCutoff`，`AddBatch` 先校验维度再 `checkAndCompress`，`selectNeighborsHeuristic` 的 Heuristic 1（含全零距离快路径与压缩/非压缩两条分支）。量化与动态页讲 `ProductQuantizer` 的 `DistanceLookUpTable` 预计算表与 8 路展开、`ScalarQuantizer` 的 `a`/`b` 标量映射，以及 Dynamic 的 `TryUpgrading`/`verdictUpgraded`/`upgradingMarkerKey` 中断恢复。

**C 组**：BM25 页讲 `BM25F` 按 `USE_BLOCKMAX_WAND` 环境变量在 `wand`/`wandBlock` 双路径间切换，`queryStats.allBucketsAreInverted` 决定是否可走 BlockMax，`pinnedSearchableBuckets` 固定查询期间的 bucket。混合检索页讲 `sparseSearch`/`denseSearch` 的分数归一化，以及 `FusionRanked`/`FusionRelativeScore` 两种融合。

**D 组**：多租户页讲 `AddTenants`/`validateTenants`/`GetConsistentTenants` 的一致性读，`sharding.State` 的 `Physical` 映射与 `Shard()` 哈希路由、`ValidateShardNames` 的恢复校验。复制与队列页讲 `coordinator` 的两阶段 `broadcast`/`commitAll`、`DiskQueue` 的 chunk 持久化与 `Scheduler.compressTasks` 的批次压缩。

**E 组**：API/模块页讲 `Build` 从 schema 构造 GraphQL、`Provider.Register`/`GetArguments` 让模块注入参数、`MakeAppState`+`registerModules` 的启动装配。聚合页讲 `Aggregator.Do` 复用倒排桶与 `propLenTracker`、`LocalFilter`/`Clause`/`Operator` 的过滤表达。

**盘点范围**：6239 文件、约 165.1 万行 Go；`adapters/repos/db/` 1511 文件/56.8 万行（`vector/` 472、`lsmkv/` 299）。测试与生成代码不建页。

- **v2 新增**：[`f01-collection.md`](f01-collection.md) —— Class/Collection 的结构、命名向量与 legacy 两条路径，以及 validateCanAddClass 的硬互斥校验
- **v2 新增**：[`f02-object-storage.md`](f02-object-storage.md) —— UUID 主键与内部 docID、42 字节载荷头，以及 putOne 的校验→落桶→建索引串行三步
- **v2 新增**：[`f03-reference-refcache.md`](f03-reference-refcache.md) —— beacon 正反向链接、refcache 按层批量去重，以及目标缺失的静默跳过边界
- **v2 新增**：[`f04-object-validation.md`](f04-object-validation.md) —— 三道校验门、DataType 与值形态对照，以及"必填"在源码里并不存在的自审修正

- **v2 新增**：[`f05-batch-ingest.md`](f05-batch-ingest.md) —— 批量对象与引用的两级分组、逐条错误槽与整批拒绝边界

- **v2 新增**：[`f06-tokenizer-modes.md`](f06-tokenizer-modes.md) —— word/whitespace/field 三种切分规则，以及写入与查询必须同模式的命中边界

- **v2 新增**：[`f07-inverted-analyzer.md`](f07-inverted-analyzer.md) —— 文本到倒排帖子列表的分析管线、三桶分发与词元分段布局

- **v2 新增**：[`f11-object-delete-tombstone.md`](f11-object-delete-tombstone.md) —— 删除即时不可见的两层短路、带时戳墓碑与最老段合并才回收
- **v2 新增**：[`f12-reference-depth-planning.md`](f12-reference-depth-planning.md) —— 深度护栏取分支最大值、逐层 MultiGet 与请求级去重缓存
- **v2 新增**：[`f13-bucket-multi-strategy.md`](f13-bucket-multi-strategy.md) —— 六种策略共用的 LSM 入口、三把锁锁序与 WAL 先落盘的写盘路径

- **v2 新增**：[`f08-prop-length-tracker.md`](f08-prop-length-tracker.md) —— 属性长度统计与 BM25 长度归一

- **v2 新增**：[`f09-aggregation-grouped.md`](f09-aggregation-grouped.md) —— 分组两步走与 top-N 选组、度量类型分派、传分布状态跨分片重算均值
- **v2 新增**：[`f10-sort-multi-key.md`](f10-sort-multi-key.md) —— 多键逐层字典序比较、倒排快路与对象桶回退、升降序方向取反

- **v2 新增**：[`f14-memtable-buffer-flush.md`](f14-memtable-buffer-flush.md) —— Memtable 字节账本、三阈值触发与切表刷盘

- **v2 新增**：[`f15-wal-commitlog-recovery.md`](f15-wal-commitlog-recovery.md) —— WAL 预写顺序、链式 CRC32 与崩溃后按序重放恢复

- **v2 新增**：[`f16-segment-immutable-checksum.md`](f16-segment-immutable-checksum.md) —— 不可变段布局、稀疏索引跳读与加载期 CRC32 校验

- **v2 新增**：[`f17-segment-group-multiread.md`](f17-segment-group-multiread.md) —— 段组倒序并查、最新版本裁决、墓碑短路与一致性视图引用固定

- **v2 新增**：[`f18-segment-group-compaction.md`](f18-segment-group-compaction.md) —— 候选段两两挑选、双游标有序归并、墓碑清理条件与原子换段

- **v2 新增**：[`f19-replace-strategy-secondary-index.md`](f19-replace-strategy-secondary-index.md) —— 对象按 UUID 替换、docID 三态裁决、倒排与二级索引差量同步、锁池串行

- **v2 新增**：[`f20-map-strategy-key-value-merge.md`](f20-map-strategy-key-value-merge.md) —— Map 策略：行内键值对的有序双游标归并、稳定去重与墓碑清理边界

- **v2 新增**：[`f21-set-strategy-roaring-bitmap.md`](f21-set-strategy-roaring-bitmap.md) —— Set/RoaringSet：位图增量层的增删折叠、零解码段读取与容器自适应压缩

- **v2 新增**：[`f22-roaring-set-range-query.md`](f22-roaring-set-range-query.md) —— RoaringSetRange：docID→值反转、按位分桶位图与区间查询的位剪枝

- **v2 新增**：[`f23-bloom-filter-negative-lookup.md`](f23-bloom-filter-negative-lookup.md) —— BloomFilter：每段一枚布隆过滤器，负查询在打开段索引前就跳段、误判率固定千分之一

- **v2 新增**：[`f24-blockmax-pruning.md`](f24-blockmax-pruning.md) —— Blockmax：倒排按 128 条分块存块头最大值，查询用块上限不够门槛就整块跳过不打分

- **v2 新增**：[`f25-hnsw-layered-entrypoint.md`](f25-hnsw-layered-entrypoint.md) —— HNSW：随机指数分层、全局入口点晋升与 ef=1 逐层贪心下降，零层才精搜

- **v2 新增**：[`f26-hnsw-greedy-insert.md`](f26-hnsw-greedy-insert.md) —— HNSW 逐条插入的贪心找起点、多样性剪枝与双向连边

- **v2 新增**：[`f27-hnsw-ef-search.md`](f27-hnsw-ef-search.md) —— HNSW 查询的 ef 解析、高层贪心下降与底层双堆搜索

- **v2 新增**：[`f28-hnsw-delete-reconnect.md`](f28-hnsw-delete-reconnect.md) —— HNSW 删除的墓碑标记、后台清理与邻居重连保持图连通

- **v2 新增**：[`f29-hnsw-commitlog-recovery.md`](f29-hnsw-commitlog-recovery.md) —— HNSW 图结构变更的专属提交日志：写入、轮换截断、快照排序文件发现与崩溃重放

- **v2 新增**：[`f30-flat-exact-scan.md`](f30-flat-exact-scan.md) —— Flat 精确索引：向量按编号存 Replace 桶、查询游标全扫描并用 Top-k 堆筛结果，适合小分片

- **v2 新增**：[`f31-dynamic-threshold-upgrade.md`](f31-dynamic-threshold-upgrade.md) —— Dynamic 动态索引：小分片 Flat 全扫、过阈值后台分批建 HNSW，靠 verdict 与 upgrading 标记保证崩溃安全切换

- **v2 新增**：[`f32-product-quantization-pq.md`](f32-product-quantization-pq.md) —— 乘积量化 PQ：子空间码本、一字节码字与 ADC 非对称距离查表

- **v2 新增**：[`f33-binary-quantization-bq.md`](f33-binary-quantization-bq.md) —— 二值量化 BQ：每维一比特打包进 uint64，异或加 popcount 算汉明距离

- **v2 新增**：[`f34-rotational-quantization-rq-rq4.md`](f34-rotational-quantization-rq-rq4.md) —— 旋转量化 RQ/RQ4：FWHT 随机旋转均摊能量、逐维自适应量化与半字节异常值旁路
- **v2 新增**：[`f35-compression-rescore-overfetch.md`](f35-compression-rescore-overfetch.md) —— 压缩助手：粗搜过量候选、按 RescorePolicy 读回原始向量精确重排，以及重缩放量尺边界
- **v2 新增**：[`f36-vector-cache-shard-prefetch.md`](f36-vector-cache-shard-prefetch.md) —— 向量缓存：分片锁驻留热向量、命中零 IO、滚动预取与启动并行预热
- **v2 新增**：[`f37-bm25-term-frequency-saturation.md`](f37-bm25-term-frequency-saturation.md) —— BM25：词频饱和与长度归一的打分公式、k1/b 参数分工与 idf 钳制保护
- **v2 新增**：[`f38-bm25-blockmax-skip-prune.md`](f38-bm25-blockmax-skip-prune.md) —— BM25 块搜索：块头存最大贡献、上限不够整块跳过、够门槛才逐条打分
- **v2 新增**：[`f39-inverted-searcher-filter-score.md`](f39-inverted-searcher-filter-score.md) —— 倒排搜索器：过滤先出候选位图、BM25 只对候选打分、纯过滤跳过打分
- **v2 新增**：[`f40-hybrid-alpha-fusion.md`](f40-hybrid-alpha-fusion.md) —— 混合检索：BM25 与向量两路按 alpha 加权，RRF/相对分两种融合与距离截断
- **v2 新增**：[`f41-near-vector-query.md`](f41-near-vector-query.md) —— 近向量查询：过滤先求候选位图、分片局部 Top-k 全局归并、暴力与图搜索的路径分叉
- **v2 新增**：[`f42-near-text-search.md`](f42-near-text-search.md) —— 近文本查询：概念向量化、moveTo/moveAwayFrom 方向推移，以及复用 nearVector 的统一近邻链路
- **v2 新增**：[`f43-where-filter-operators.md`](f43-where-filter-operators.md) —— 过滤器：操作符分类、嵌套 And/Or/Not 位图求值、deny 标记延迟反转与按索引选桶

- **v2 新增**：[`f44-limit-offset-candidate-pool.md`](f44-limit-offset-candidate-pool.md) —— 分页窗口与候选池：boost 深取与 offset+limit 上界、末尾切窗

- **v2 新增**：[`f45-nested-object-search.md`](f45-nested-object-search.md) —— 嵌套对象搜索：hash12 路径倒排、位置编码同元素 AND 与递归规划回填

- **v2 新增**：[`f46-cross-reference-search.md`](f46-cross-reference-search.md) —— 跨引用搜索：目标类两跳子查询、beacon 回查来源倒排桶与零引用计数

- **v2 新增**：[`f47-certainty-distance-cutoff.md`](f47-certainty-distance-cutoff.md) —— certainty 与 distance 同一距离的双向换算、互斥校验与结果后过滤截断

- **v2 新增**：[`f48-autocut-groupby.md`](f48-autocut-groupby.md) —— Autocut 按分数断崖自动定切口、GroupBy 按属性折叠最优并跨分片归并

- **v2 新增**：[`f49-tenant-activity-tiers.md`](f49-tenant-activity-tiers.md) —— 租户 HOT/COLD/FROZEN 冷热分层、FREEZING 迁移与访问时状态校验自动激活

- **v2 新增**：[`f50-shard-collection-routing.md`](f50-shard-collection-routing.md) —— 分片从 Collection 到节点：UUID 哈希经虚拟环落到物理分片

- **v2 新增**：[`f51-shard-state-machine.md`](f51-shard-state-machine.md) —— 分片状态机：LOADING/READY/INDEXING/READONLY 语义、读写两道门与按节点状态汇总

- **v2 新增**：[`f52-sharding-state-hash.md`](f52-sharding-state-hash.md) —— ShardingState 哈希：State 字段布局、murmur3 落片轨迹与改分片数全量重哈希的因果链

- **v2 新增**：[`f53-raft-meta-consensus.md`](f53-raft-meta-consensus.md) —— 集群元数据 Raft：ApplyRequest 提交链、FSM 确定性重放、版本屏障与 leader 宕机收敛

- **v2 新增**：[`f54-cluster-store-local-broadcast.md`](f54-cluster-store-local-broadcast.md) —— 集群 Store：本地水位、schemaOnly 重放、追平重建 DB 与广播同步

- **v2 新增**：[`f55-node-discovery-health.md`](f55-node-discovery-health.md) —— 节点发现与健康：memberlist gossip、磁盘 push/pull、就绪合取门与故障摘除

- **v2 新增**：[`f56-namespaces-isolation-quota.md`](f56-namespaces-isolation-quota.md) —— 命名空间：限定名隔离、四态状态机、准入边界与按域配额

- **v2 新增**：[`f57-shard-move-replication.md`](f57-shard-move-replication.md) —— 分片在线搬移：COPY/MOVE 七态状态机、变更捕获日志与路由过滤

- **v2 新增**：[`f59-reindex-checkpoint-resume.md`](f59-reindex-checkpoint-resume.md) —— 重建检查点：LastProcessedKey 续跑、先刷桶后写位置、iterating/iterated 信封

- **v2 新增**：[`f58-index-shard-lifecycle.md`](f58-index-shard-lifecycle.md) —— 本地索引状态：Index/Shard 持有链、引用计数、惰性加载与撕裂关闭

## 关键取舍

**源码事实：** `adapters/repos/db/lsmkv/bucket.go`（3148 行）注释明确锁序「lifetimeLock OUTER, flushLock INNER」「flushAndSwitchMu MUST be acquired BEFORE flushLock」，并解释两个并发 `FlushAndSwitch` 会让 `CursorOnDisk` 漏掉 `b.flushing` 里的数据（GH issue 212）。`adapters/repos/db/vector/dynamic/index.go`（1442 行）用 `verdictFlat=0`/`verdictUpgraded=1` 与独立的 `upgradingMarkerKey` 防止中断升级污染共享压缩桶。

**架构推论：** 「多策略单存储」用一套 WAL/segment 基建覆盖对象、过滤与全文，代价是策略分支散落在热路径（注释多次提到 inlining budget）。「向量三态」让小数据免于建图开销，代价是升级状态机复杂。「融合检索」把打分算法放在 traverser 层，底层索引保持可替换。

**而有一处主核明显更强：状态可观测性。** PG 有 `pg_index.indisvalid`、`pg_settings.source`、`pg_stat_activity.wait_event_type`、`EXPLAIN ANALYZE` 回答「索引什么状态、配置从哪来、正在等什么、实际怎么执行」；Weaviate 的升级状态存在 bolt、慢查询靠 `AnnotateSlowQueryLog`，缺少统一的可查询视图。

对 AI 工程：agent 的记忆检索要把「对象存储、全文、向量」当三种可组合的视图；混合检索的融合权重与解释字段（`explainScore`）是可借鉴的溯源机制；升级状态机的双命名空间设计可直接用于 agent 的长期任务中断恢复。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `adapters/repos/db/lsmkv/store.go` | `Store` | 桶集合与读固定视图 |
| `adapters/repos/db/lsmkv/strategies.go` | `StrategyInverted` | 六种桶策略 |
| `entities/storobj/storage_object.go` | `Object` | 对象二进制编码 |
| `adapters/repos/db/vector/hnsw/index.go` | `hnsw` | HNSW 图索引 |
| `adapters/repos/db/vector/dynamic/index.go` | `verdictUpgraded` | 动态升级状态机 |
| `adapters/repos/db/inverted/bm25_searcher.go` | `BM25F` | BM25 双路径 |
| `usecases/traverser/hybrid/hybrid_fusion.go` | `FusionRanked` | 混合融合 |
| `usecases/schema/tenant.go` | `AddTenants` | 租户生命周期 |
| `usecases/replica/coordinator.go` | `coordinator` | 复制协调 |
| `adapters/handlers/graphql/schema.go` | `Build` | GraphQL schema |
| `adapters/repos/db/aggregator/aggregator.go` | `Aggregator` | 统计聚合 |

## 参考

- [Weaviate 源码仓库](https://github.com/weaviate/weaviate)
- [Weaviate 文档：架构](https://docs.weaviate.io/weaviate/architecture)
- [HNSW 论文（arXiv:1603.09320）](https://arxiv.org/abs/1603.09320)
- [BM25 与 BlockMax WAND 说明](https://www.elastic.co/blog/faster-retrieval-of-top-hits-in-a-bm25-based-search-engine)

## 与主核 / AI 的关系

Weaviate 与多模态数据库内核 `engine/db/`（PostgreSQL 风格：catalog / WAL / 向量索引 / shard / MVCC）在五个问题上同构，但可观测性差距明显。

**其一，桶 vs 表访问方法。** `lsmkv` 的 `StrategyReplace`/`StrategyInverted` 相当于 PG 的 `TableAmRoutine`/`IndexAmRoutine`——同一 CRUD 接口挂不同物理实现。

**其二，WAL 与恢复。** `lazyCommitLogger` + `walPath` 对应 PG 的 WAL 与 `pg_stat_replication`；Weaviate 的恢复原则写在注释里，但缺少 PG 那样按 LSN 查询进度的系统视图。

**其三，多租户与 catalog。** `AddTenants` 与 `sharding.State` 对应 PG 的 schema / `pg_namespace` 与分区表；`GetConsistentTenants` 的 consistency 参数相当于 `pg_settings` 的一致性读配置。

**其四，向量索引生命周期。** `verdictUpgraded`/`upgradingMarkerKey` 对应 PG 的 `pg_index.indisvalid` 与 `REINDEX`；Weaviate 用 bolt 键而非系统表暴露状态。

**其五，执行路径。** `FusionRanked`/`FusionRelativeScore` 与 `AnnotateSlowQueryLog` 是「算法选择 + 执行注释」，对应 `EXPLAIN ANALYZE`，但粒度与可查询性远不如 PG。

**而有一处主核明显更强：系统状态、配置来源、等待事件、执行计划四类视图。** PG 有 `pg_index.indisvalid`、`pg_settings.source`、`pg_stat_activity.wait_event_type`、`EXPLAIN ANALYZE`；Weaviate 没有统一入口回答这些问题。

对 agent 的五条启示：其一，把记忆/全文/向量设计为可组合视图；其二，融合权重与解释要可追溯；其三，长任务升级/迁移要有中断恢复状态机；其四，状态与配置要可查询；其五，慢查询注解是最小可行的可观测性起点。
- [f60 分片用量统计：shard_usage 容量盘点与对象数口径](f60-shard-usage-accounting.md)
- [f61 副本 Finder：一致性级别如何决定读写等待](f61-replica-finder-consistency.md)
- [f62 副本 Repairer：摘要比对、读修复与条件覆写](f62-replica-repairer-convergence.md)
- [f63 副本客户端传输：Client/WClient/RClient 双协议与批量请求](f63-replica-transport-batch-clients.md)
- [f64 异步复制配置：三层优先级、Effective 快照与最近一次状态](f64-async-replication-config-effective.md)
- [f65 分片磁盘队列：chunk 任务日志、重启恢复与队列长度观测](f65-disk-queue-chunk-recovery.md)
- [f66 队列调度器 Scheduler：键分区、同型组批与跨类并行](f66-queue-scheduler-partitioning.md)
- [f67 检查点与日志回收：LSMKV 删旧 WAL、HNSW 合并提交日志的持久化门槛](f67-checkpoint-log-reclamation.md)
- [f68 分布式备份 Coordinator：预约、冻结副本与各节点的完成回执](f68-distributed-backup-coordinator.md)
- [f69 备份请求调度 Scheduler：授权、预检、单槽互斥与预算参数](f69-backup-scheduler-window.md)
- [f70 恢复 Restorer：从备份清单拉齐文件、暂存验收与经 Raft 应用](f70-backup-restorer-staging-replay.md)
- [f71 对象 TTL 过期：类级规则、查询过滤与分批墓碑删除](f71-object-ttl-expiration.md)
- [f72 查询准入与背压：节点预算、等待队列与过量回拒](f72-query-admission-backpressure.md)
- [f73 GraphQL Get：类构建器、字段投影与查询计划](f73-graphql-get-field-selection.md)
- [f74 GraphQL Aggregate：入口校验、度量树与跨分片小计](f74-graphql-aggregate-entry.md)
- [f75 REST 对象接口：协议适配、CRUD 与批量边界](f75-rest-object-crud-batch.md)
- [f77 Contextionary 向量化：gRPC 服务、概念解释与词表边界](f77-contextionary-grpc-vectorization.md)
- [f76 text2vec 外部向量模块：写入、查询与复用边界](f76-text2vec-external-vectorization.md)
- [f78 生成式模块：上下文组装、逐对象生成与错误投影](f78-generative-context-answer.md)
- [f79 重排式 Reranker：候选文本、逐项分数与结果顺序](f79-reranker-candidate-rescore.md)
- [f80 模块注册表：名称索引、能力判定与配置校验](f80-module-registry-capabilities.md)
- [f81 Additional：按需投影距离、评分与向量](f81-additional-properties-control.md)
- [f82 引用与嵌套展开：选择子树、按层取数和结果回填](f82-graphql-reference-nested-expansion.md)
- [f83 认证与授权：APIKey 身份、角色策略与读写判定](f83-apikey-rbac-authorization.md)
- [f84 限流与用量：并发闸门、对象计数配额和入口边界](f84-rate-limiter-and-usage-limits.md)

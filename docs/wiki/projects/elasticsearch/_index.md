---
project: elasticsearch
page_type: overview
display_name: Elasticsearch
repo: https://github.com/elastic/elasticsearch
license: NOASSERTION
language: Java
stars: 78794
stars_as_of: 2026-11-23
schema_version: 1
refs:
  - path: server/src/main/java/org/elasticsearch/index/codec/CodecService.java
    symbols: [CodecService, DEFAULT_CODEC]
  - path: server/src/main/java/org/elasticsearch/cluster/routing/IndexRouting.java
    symbols: [IndexRouting, getShard]
  - path: server/src/main/java/org/elasticsearch/cluster/coordination/Coordinator.java
    symbols: [Coordinator, publish]
  - path: server/src/main/java/org/elasticsearch/index/similarity/SimilarityService.java
    symbols: [SimilarityService, DEFAULT_SIMILARITY]
  - path: server/src/main/java/org/elasticsearch/search/internal/ScrollContext.java
    symbols: [ScrollContext]
---
## 一句话职责

Elasticsearch 把 Lucene 的段式倒排索引包装成一个可水平扩展的分布式检索系统：mapping 定义字段、codec 定义物理格式、refresh/flush/translog 定义可见性与耐久性、分片与副本定义扩展性、集群状态与选主定义协调。

## 机制是什么

本组选出的 10 个机制都能在源码里逐行验证，覆盖一条完整链路：**字段进入（A）→ 段与写入（B）→ 分布与恢复（C）→ 协调与选举（D）→ 查询与分页（E）**。

三个独有面值得先点出来。其一，**Lucene 只提供格式框架，具体格式由 Elasticsearch 按字段分派**：`CodecService` 把 `index.codec` 名字映射到 `PerFieldMapperCodec`，后者把 postings / doc values / knn vectors 三件事交给 `PerFieldFormatSupplier` 按字段决定，而 `ElasticsearchCodec` 的注释明确说十一个格式里只有这三个是逐字段记录的，其余八个由 codec 名字选定。

其二，**合并被拆成策略与调度两层，且默认调度器已经不是并发合并器**：`MergePolicyConfig` 同时持有 `TieredMergePolicy` 与 `LogByteSizeMergePolicy`（时间序列只并相邻段），`MergeSchedulerConfig` 只管线程数与自动限流，`ElasticsearchConcurrentMergeScheduler.maybeStall` 恒返回 true 并把「停写」责任让给 `InternalEngine` 自己的索引限流。

其三，**协调层是带 term 的两阶段发布**：`CoordinationState.handlePublishRequest` 只 accept、`handleCommit` 才 commit，`ClusterState.supersedes` 要求 masterNodeId 相同才比版本；持久化落在 `PersistedClusterStateService` 的一个裸 Lucene 索引里，按 `global` / `index` / `mapping` 三类文档增量写。

## 怎么实现的

本文按下列顺序组织 **5 个机制域、共 10 篇机制页**：**A 映射与索引格式（2 篇）、B 段与写入路径（2 篇）、C 分片与恢复（2 篇）、D 集群状态与选举（2 篇）、E 查询与分页（2 篇）**。

**A 组讲「字段怎么进索引」。** 映射那一篇讲 **`MapperService.updateMapping` 先比 `getMappingVersion()` 再解析、`isNoOpUpdate` 用压缩字节判等**，*`MappingLookup` 是查询期的不可变快照*，*`AnalysisRegistry` 把 tokenizer 与 filter 装配成每索引的 `IndexAnalyzers`*。codec 那一篇讲 **`ElasticsearchCodec` 的三档分层（逐字段 / 逐段 / 逐分片）**，*`PerFieldFormatSupplier` 的 postings 瀑布对 `IdFieldMapper` 按索引创建版本选格式*，*`CodecService` 里 `legacy_default` 与 `default` 共用实例并注「We can't remove this now」*。

**B 组讲「段怎么变少、怎么写稳」。** 合并那一篇讲 **`DEFAULT_MERGE_FACTOR = 32`（注释说 Lucene 默认是 8）、`DEFAULT_MAX_TIME_BASED_MERGED_SEGMENT = 100GB`**，*`maybeStall` 恒 true 把停写上移到 `IndexThrottle`*，*`shouldPeriodicallyFlushAfterBigMerge` 用一个布尔把 flush 挂到下一次外部事件*。写入那一篇讲 **refresh 管可见、flush 管耐久、translog 管不丢**，*`.ckp` 小于一个磁盘块所以写它是原子的*，*`CombinedDeletionPolicy.indexOfKeptCommits` 倒扫找安全提交点*。

**C 组讲「数据怎么分布与补齐」。** 路由那一篇讲 **`Unpartitioned.shardId` 是 `routingFunction.shardNum(effectiveRoutingToHash(routing == null ? id : routing))`**，*preference 的任意字符串档用 `31 * hash(preference) + shardId.hashCode()` 实现无状态会话粘性*，*`AllocationService.reroute` 只执行、决策在 `ShardsAllocator`*。恢复那一篇讲 **段复用判据是「大小 + 校验和」、先入组再采样 `endingSeqNo`**，*`RetentionLease` 用一条保留序号下界阻止合并越线*，*`RecoveryState.Stage` 的 id 只因 wire 兼容而「append-only」*。

**D 组讲「谁来决策、决策怎么传播」。** 集群状态那一篇讲 **`ClusterState` 概念不可变、只有 `Metadata` 落盘**，*accept 与 commit 两阶段*，*`getClusterFormationState` 宁可读旧状态也不抢主锁*。选举那一篇讲 **pre-vote 先探再选、`getTermForNewElection` 取 `max(currentTerm, maxTermSeen) + 1`**，*`STALE_STATE_CONFIG_NODE_ID` 用一个伪节点 id 让陈旧副本永不赢选举*，*`GatewayMetaState` 注释明说加载的状态「not necessarily」是权威*。

**E 组讲「查询怎么打分、怎么翻页」。** 打分那一篇讲 **`LegacyBM25Similarity` 把 k1+1 折进 `boost`、`NonZeroNormSimilarity` 把 norm 的 0 clamp 到 1 以防分片损坏**，*改写有四个阶段对应四种信息可得性*，*`finalizeAsTimedOutResult` 造形状正确的空结果而不是抛异常*。分页那一篇讲 **scroll 保 reader、search_after 不保状态**，*`ScrollContext` 只有四个字段、续页锚点是 `lastEmittedDoc`*，*`MAX_OPEN_SCROLL_CONTEXT` 默认 500 是硬上限*。

**盘点范围**：codeload tarball 共 **38894 文件**，其中 Java **26160 文件**。核心子树行数：`index/` 1142 文件 / 286767 行（codec 312、mapper 285、query 101、engine 58、shard 49、analysis 40、store 23、translog 21、similarity 7）、`search/` 867 文件 / 156067 行（aggregations 458、fetch 61、internal 34、sort 16、query 10、searchafter 1）、`cluster/` 408 文件 / 115985 行（routing 155、routing/allocation 106、metadata 83、coordination 62、service 10）、`gateway/` 18 文件 / 6298 行、`indices/` 114 文件 / 28301 行。源码锚点 `elasticsearch@codeload-tarball`（无 .git）。`--src-prefix` 用单前缀 `server/src/main/java`。

- **v2 新增**：[`f01-inverted-postings.md`](f01-inverted-postings.md) —— 倒排表词项到文档号的逐字段分派与 ES812 打包块布局

- **v2 新增**：[`f02-segment-immutable.md`](f02-segment-immutable.md) —— 不可变段：写入只追加，更新靠软删与合并收敛

- **v2 新增**：[`f03-segmentinfos-commit-point.md`](f03-segmentinfos-commit-point.md) —— SegmentInfos 与提交点：重启后可见段集合与安全提交点

- **v2 新增**：[`f04-docvalues-columnar.md`](f04-docvalues-columnar.md) —— DocValues 列式字段：按文档号取值支撑排序与聚合

- **v2 新增**：[`f05-stored-fields-row-store.md`](f05-stored-fields-row-store.md) —— Stored Fields 行存：按段记录压缩格式、按 doc id 取回原文

- **v2 新增**：[`f06-norms-field-length.md`](f06-norms-field-length.md) —— Norms 字段长度因子：逐字段开关、零值钳制与评分读取

- **v2 新增**：[`f07-compound-file-cfs.md`](f07-compound-file-cfs.md) —— 复合文件 CFS：小段打包、开关默认与文件句柄取舍

- **v2 新增**：[`f08-indexwriter-lucene.md`](f08-indexwriter-lucene.md) —— IndexWriter 与 Lucene 对接：配置翻译、软删除写入语义与失败分级

- **v2 新增**：[`f09-index-settings-parsing.md`](f09-index-settings-parsing.md) —— 索引 Settings 解析：语法归一化、语义校验与坏配置拦截

- **v2 新增**：[`f10-lock-and-file-handles.md`](f10-lock-and-file-handles.md) —— 锁与文件句柄：三级写锁、分片独占与目录工厂的句柄包装

- **v2 新增**：[`f11-translog-role.md`](f11-translog-role.md) —— Translog 的作用：写前先记日志、原子检查点与崩溃后重放

- **v2 新增**：[`f12-translog-writer-append.md`](f12-translog-writer-append.md) —— TranslogWriter 的写入：并发追加、锁序与按序落盘

- **v2 新增**：[`f13-translog-recovery.md`](f13-translog-recovery.md) —— TranslogReader 与恢复：按序扫描、按序号去重与重放固化

- **v2 新增**：[`f15-translog-fsync-policy.md`](f15-translog-fsync-policy.md) —— fsync 策略：REQUEST 每次请求落盘与 ASYNC 后台合并同步的吞吐与安全取舍

- **v2 新增**：[`f16-translog-sequence-number.md`](f16-translog-sequence-number.md) —— seqno 与 primary term：op 记录字段、恢复逆序去重与主副检查点汇聚

- **v2 新增**：[`f17-translog-checkpoint.md`](f17-translog-checkpoint.md) —— 检查点文件字段、恢复范围定位与损坏时的显式失败路径

- **v2 新增**：[`f18-translog-rollover.md`](f18-translog-rollover.md) —— Translog 轮转：大小阈值与主 term 触发、锁外同步与写锁内四步切换、旧代回收

- **v2 新增**：[`f19-translog-corruption.md`](f19-translog-corruption.md) —— Translog 损坏处理：多层校验、统一损坏异常、显式失败与 recovery 从头重建

- **v2 新增**：[`f20-translog-replication.md`](f20-translog-replication.md) —— Translog 与复制：主分片先落日志再转发、副本各自写日志、durability 与确认矩阵

- **v2 新增**：[`f21-refresh-near-real-time.md`](f21-refresh-near-real-time.md) —— Refresh 与近实时搜索：内存缓冲变可搜索段、双 reader 视角、定时与空闲跳过、写后等待分流

- **v2 新增**：[`f22-refresh-listeners.md`](f22-refresh-listeners.md) —— RefreshListeners：位置与 checkpoint 双队列、refresh 唤醒分段、槽位耗尽与关闭退出

- **v2 新增**：[`f23-refresh-policy.md`](f23-refresh-policy.md) —— RefreshPolicy：NONE/WAIT_UNTIL/IMMEDIATE 三策略分流、forced_refresh 回传与单条写转 bulk 的策略转移

- **v2 新增**：[`f24-version-map-realtime-get.md`](f24-version-map-realtime-get.md) —— VersionMap 与实时读：内存版本表让刚写入的文档立刻可读

- **v2 新增**：[`f25-segment-warmer.md`](f25-segment-warmer.md) —— Segment 的 warmer：reader 上线前预热全局序数与 bitset 过滤，抹平首查询抖动

- **v2 新增**：[`f26-flush-lock-concurrency.md`](f26-flush-lock-concurrency.md) —— Flush 锁与并发：reset 读锁先于 flushLock、撞锁分流与锁内快照回调

- **v2 新增**：[`f27-version-map-archive-realtime.md`](f27-version-map-archive-realtime.md) —— 归档表与跨分片实时读的提交代数屏障

- **v2 新增**：[`f28-index-warmer-pipeline.md`](f28-index-warmer-pipeline.md) —— reader 缓存键与三层预热开关

- **v2 新增**：[`f29-flush-lock-collision.md`](f29-flush-lock-collision.md) —— 碰撞跳过、锁内回调与恢复屏障

- **v2 新增**：[`f30-recovery-post-flush.md`](f30-recovery-post-flush.md) —— 恢复末段 flush：重放固化、代数轮转与失败下线

- **v2 新增**：[`f31-merge-policy-role.md`](f31-merge-policy-role.md) —— MergePolicy 的作用：段选择、写放大与软删除回收的中枢

- **v2 新增**：[`f32-tiered-merge-policy-layering.md`](f32-tiered-merge-policy-layering.md) —— TieredMergePolicy 分层：参数投射、两端护栏与包装链

- **v2 新增**：[`f33-merge-scheduler-concurrency.md`](f33-merge-scheduler-concurrency.md) —— MergeScheduler 并发：两级调度、排队与写入节流的三重闸门

- **v2 新增**：[`f34-merge-execution-process.md`](f34-merge-execution-process.md) —— Merge 的执行过程：包装裁剪、限速写入、提交采样与失败清理

- **v2 新增**：[`f35-merge-with-deletes.md`](f35-merge-with-deletes.md) —— Merge 与删除文档：软删除标记、保留查询与合并时的物理回收

- **v2 新增**：[`f36-merge-io-throttle.md`](f36-merge-io-throttle.md) —— Merge 的 IO 限流：自适应速率、限速输出与写入侧节流

- **v2 新增**：[`f37-merge-cache-invalidation.md`](f37-merge-cache-invalidation.md) —— Merge 后的缓存失效：段核心键、关闭监听与两级缓存清理

- **v2 新增**：[`f38-force-merge.md`](f38-force-merge.md) —— Force Merge：请求校验、广播执行与段数目标收敛

## 关键取舍

**源码事实：** `ElasticsearchCodec` 的类注释写「of the eleven formats a codec supplies only postings, doc values and knn vectors are NamedSPI and recorded per field. The name selects the other eight」，并且只覆写这三个逐字段格式。`LegacyBM25Similarity.scorer` 是 `bm25Similarity.scorer(boost * (1 + bm25Similarity.getK1()), ...)`。`MergePolicyConfig.DEFAULT_MERGE_FACTOR = 32` 的注释写明与 Lucene 默认的 8 不同；`DEFAULT_MAX_TIME_BASED_MERGED_SEGMENT` 是 `ByteSizeValue.of(100, ByteSizeUnit.GB)`。`ElasticsearchConcurrentMergeScheduler.maybeStall` 恒 `return true` 并注释指向 `InternalEngine.IndexThrottle`。`Translog` 注释写 `.ckp`「is designed to fit in a single disk block such that a write of the file is atomic」。`CoordinationState.handlePublishRequest` 只 `setLastAcceptedState`，`handleCommit` 才 `markLastAcceptedStateAsCommitted`。`RecoveryState.Stage.CREATED` 的注释写「The recovery timer is not running at this stage」。`SearchService.DEFAULT_KEEPALIVE_SETTING` 默认 5 分钟、`MAX_OPEN_SCROLL_CONTEXT` 默认 500。

**架构推论：** 把 Lucene 当格式框架而不是引擎，意味着**能不动外实现就不动**——代价是同一套语义被拆到多个文件里，BM25 的公式就散在 norm 编码、`scorer` 的 boost 乘法与 Lucene 内部三处。

**架构推论：** 决策与执行分离让每一层都能单独解释自己的行为，`explainShardAllocation` 与 `_recovery` 才有内容可讲；代价是多一层转发、读代码要跳文件。

**架构推论：** 用结构保证代替协议保证是这套代码最一致的手法——`.ckp` 小于一块所以写得原子，`STALE_STATE_CONFIG` 让 quorum 永远凑不齐，`NonZeroNormSimilarity` 把 0 clamp 到 1 挡住整条损坏链。**能靠数据结构一劳永逸的地方，不写判空与重试。**

**架构推论：** 降级是正式路径：超时造形状正确的空结果、部分成功可合并、`CREATED` 阶段不计时。**失败与半成功都有明确产物形状**，协调节点只需一条合并逻辑。

**而有一处主核明显更强：** 两者在「元数据 vs catalog」「translog vs WAL」「刷新可见性 vs MVCC 快照」「分片 vs 页」「游标 vs 页级 pin」五个问题上同构，但成熟度差距明显——**主核 `engine/db/` 有可被 SQL 自查的 catalog 系统表、带 `before` 镜像可回滚的 WAL（`WAL_ABORT` 与 `WAL_ABORT_DONE` 显式区分）、由流式游标结构保证的合并内存上界、只 pin 当前页的页级游标、以及 `db_ckpt` 的显式检查点控制流**；Elasticsearch 这五处分别退化为 `_mapping` API、只能前滚的 translog、`indices.merge.thread_pool.max_size_factor` 这类外部旋钮、整份 reader 保活、单一 last-accepted 快照点。

**对 AI 工程，这 10 个机制直接可用。** 其一，**判定分档、便宜的先做**（`mappingVersion` → 压缩字节 → 解析）。其二，**映射与格式都要带版本维度**（`shouldUseShardCountModRouting`）。其三，**可见性与耐久性分开**（refresh vs flush）。其四，**续页锚点取最后一条而非偏移量**（`lastEmittedDoc`）。其五，**降级产物要与正常产物同构**（`finalizeAsTimedOutResult`）。其六，**资源保护用声明下界而非加锁**（`RetentionLease`）。其七，**诊断读旧状态不抢主锁**（`getClusterFormationState`）。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `server/src/main/java/org/elasticsearch/index/mapper/MapperService.java` | `MapperService` | 映射解析、no-op 判定与 Mapper 树替换 |
| `server/src/main/java/org/elasticsearch/index/analysis/AnalysisRegistry.java` | `AnalysisRegistry` | 分析器工厂注册与每索引装配 |
| `server/src/main/java/org/elasticsearch/index/codec/CodecService.java` | `CodecService` | `index.codec` 名字到实例的映射 |
| `server/src/main/java/org/elasticsearch/index/codec/PerFieldMapperCodec.java` | `PerFieldMapperCodec` | 逐字段格式分派的三条入口 |
| `server/src/main/java/org/elasticsearch/index/MergePolicyConfig.java` | `MergePolicyConfig` | 两套合并策略与参数投射 |
| `server/src/main/java/org/elasticsearch/index/MergeSchedulerConfig.java` | `MergeSchedulerConfig` | 合并并发上限与自动限流 |
| `server/src/main/java/org/elasticsearch/index/engine/InternalEngine.java` | `InternalEngine` | refresh / flush / 合并善后 / 索引限流 |
| `server/src/main/java/org/elasticsearch/index/translog/Translog.java` | `Translog` | 分代写入、快照与保留锁 |
| `server/src/main/java/org/elasticsearch/index/translog/TranslogWriter.java` | `TranslogWriter` | 缓冲写与 fsync 落地 |
| `server/src/main/java/org/elasticsearch/index/engine/CombinedDeletionPolicy.java` | `CombinedDeletionPolicy` | 安全提交点选择 |
| `server/src/main/java/org/elasticsearch/cluster/routing/OperationRouting.java` | `OperationRouting` | 分片与副本的选择入口 |
| `server/src/main/java/org/elasticsearch/cluster/routing/IndexRouting.java` | `IndexRouting` | 文档到分片号的策略族 |
| `server/src/main/java/org/elasticsearch/cluster/routing/allocation/AllocationService.java` | `AllocationService` | 在集群状态上执行分配 |
| `server/src/main/java/org/elasticsearch/indices/recovery/RecoverySourceHandler.java` | `RecoverySourceHandler` | 副本恢复三段式编排 |
| `server/src/main/java/org/elasticsearch/index/seqno/ReplicationTracker.java` | `ReplicationTracker` | 全局检查点与保留租约 |
| `server/src/main/java/org/elasticsearch/cluster/ClusterState.java` | `ClusterState` | 不可变集群快照与 diff |
| `server/src/main/java/org/elasticsearch/cluster/coordination/Coordinator.java` | `Coordinator` | 选主与两阶段发布 |
| `server/src/main/java/org/elasticsearch/cluster/coordination/CoordinationState.java` | `CoordinationState` | 带 term 的状态机 |
| `server/src/main/java/org/elasticsearch/gateway/PersistedClusterStateService.java` | `PersistedClusterStateService` | 裸 Lucene 索引形式的增量持久化 |
| `server/src/main/java/org/elasticsearch/lucene/similarity/LegacyBM25Similarity.java` | `LegacyBM25Similarity` | BM25 的 k1+1 折算 |
| `server/src/main/java/org/elasticsearch/index/query/AbstractQueryBuilder.java` | `AbstractQueryBuilder` | 多阶段查询改写入口 |
| `server/src/main/java/org/elasticsearch/search/query/QueryPhase.java` | `QueryPhase` | 分片收集与超时降级 |
| `server/src/main/java/org/elasticsearch/search/internal/ScrollContext.java` | `ScrollContext` | scroll 的分片侧状态 |
| `server/src/main/java/org/elasticsearch/search/searchafter/SearchAfterBuilder.java` | `SearchAfterBuilder` | 无状态游标的参数载体 |
| `server/src/main/java/org/elasticsearch/search/SearchService.java` | `SearchService` | reader context 的打开与保活 |

## 参考

- [Elasticsearch 源码仓库](https://github.com/elastic/elasticsearch)
- [Elasticsearch 官方文档](https://www.elastic.co/guide/en/elasticsearch/reference/current/index.html)
- [Lucene 官方文档](https://lucene.apache.org/core/10_0_0/index.html)
- [ZenWithTerms 形式化模型](https://github.com/elastic/elasticsearch-formal-models)
- [Elasticsearch 索引模块设置](https://www.elastic.co/guide/en/elasticsearch/reference/current/index-modules.html)

## 与主核 / AI 的关系

十篇机制页与主核（多模态数据库内核）在五个核心问题上给出同构答案，而**这五个同构点恰好是本组 10 篇机制页的骨架**。

**其一，元数据 vs catalog。** 主核 `engine/db/src/catalog/` 把表结构与索引定义放进系统表，`catalog_write.c` 写、`catalog_load.c` 读、`catalog_lock.c` 管并发，**可以用 SQL 查自己的 schema**；Es 的 mapping 是集群状态里一段 `CompressedXContent`，只能通过 `_mapping` API 读。**agent 的 schema 应当是一等可查询数据。**

**其二，translog vs WAL。** 主核 `src/wal/wal.h` 的每条记录带 `lsn`/`prev_lsn`/`xid`/`before`+`after` 双镜像与 crc32，且显式区分 `WAL_ABORT`（回滚还没做）与 `WAL_ABORT_DONE`（前像已用掉）；Es 的 translog 只有前滚操作。**要支持撤销就必须留前像。**

**其三，可见性 vs MVCC。** Es 的 refresh 管可见、flush 管耐久，两者频率差两个数量级；主核 `src/txn/mvcc.c` 给每个事务一个快照，`xmin` / `xmax` / `xip` 三段判定。**两者都在回答「读者看到哪一刻」，但主核能同时存在多个不同时刻的视角。**

**其四，分片 vs 页。** Es 的分片是一个 Lucene 索引实例，路由靠 Murmur3 哈希取模，路由函数按索引创建版本冻结；主核的分片对应 `src/storage/pager.c` + `freelist.c` 的页分配，**有持久化空闲表可重建**。**分配结果应当有落盘账本。**

**其五，游标 vs 页级 pin。** Es 的 scroll 保整份 reader 5 分钟，硬上限 500 个；主核 `src/index/btree_cursor.c` 的游标只 pin 当前页。**保活粒度越细，能并发的长任务越多。**

**但有一处成熟度差距值得 agent 特别警惕：「事实要能自查、决策要能解释、错误要能撤销」。** 主核这三件分别有 catalog 系统表、`EXPLAIN` 与 WAL 前像；Es 这十篇机制里，`explainShardAllocation` 与 `CanEarlyTerminate` 是少有的「能解释自己」的地方，而撤销完全缺失。

**对 AI 工程，这十条机制直接可用。** 其一，**判定分档，便宜的先做**（`mappingVersion` → 压缩字节 → 解析）。其二，**格式与映射都要带版本维度**（`shouldUseShardCountModRouting`）。其三，**可见与耐久分开**（refresh vs flush）。其四，**续页锚点取最后一条**（`lastEmittedDoc`）。其五，**降级产物与正常产物同构**（`finalizeAsTimedOutResult`）。其六，**资源保护用声明下界而非加锁**（`RetentionLease`）。其七，**诊断读旧状态不抢主锁**（`getClusterFormationState`）。

- **v2 新增**：[`f39-merge-crash-recovery.md`](f39-merge-crash-recovery.md) —— Merge 恢复：提交点、未提交段与重启后的文件清扫

- **v2 新增**：[`f40-merge-metrics-accounting.md`](f40-merge-metrics-accounting.md) —— Merge 统计指标：任务账本、遥测计数与统计快照

- **v2 新增**：[`f41-mapping-json-to-field-tree.md`](f41-mapping-json-to-field-tree.md) —— Mapping 解析：配置定义树、查找表与文档值处理
- **v2 新增**：[`f42-shard-operation-permits-blocking.md`](f42-shard-operation-permits-blocking.md) —— 分片操作许可：延迟开关先开、收满全部票、释放时还票与放行延迟队列
- **v2 新增**：[`f43-local-checkpoint-bitset-blocks.md`](f43-local-checkpoint-bitset-blocks.md) —— 本地检查点：1024 号一块的位图、整块填满即释放内部位图、两条记账路径各推各的检查点
- **v2 新增**：[`f44-translog-checkpoint-eight-fields-trim.md`](f44-translog-checkpoint-eight-fields-trim.md) —— 检查点八字段：三条方向不等式、裁剪上界与可见上界分离、先校验后解析的读路径
- **v2 新增**：[`f45-computed-key-sort-field-segment-roundtrip.md`](f45-computed-key-sort-field-segment-roundtrip.md) —— 计算键排序壳：两处拒绝算键、一处恒报有序、三字段读写往返与哨兵取值
- **v2 新增**：[`f46-injection-spec-parameter-record.md`](f46-injection-spec-parameter-record.md) —— 注入三阶段的规格 record：紧凑构造器断言、两份参数类型、避开 toString 的既有实例
- **v2 新增**：[`f47-probes-load-reflect-and-readiness-empty-request.md`](f47-probes-load-reflect-and-readiness-empty-request.md) —— 反射探测负载与负一哨兵、缩放保持负值、空请求的四个委托方法、ImpactArea 展示值
- **v2 新增**：[`f48-node-features-consolidation-and-ratchet.md`](f48-node-features-consolidation-and-ratchet.md) —— 节点特性合并与判重、Map.copyOf 不可变、棘轮与兼容边界标志、ShardLock 的幂等 close
- **v2 新增**：[`f49-feature-service-and-version-features.md`](f49-feature-service-and-version-features.md) —— 版本特性从版本号拼名、上一个版本那条为何必须私有、三个特性查询的转调与测试开关
- **v2 新增**：[`f62-small-resource-exceptions-and-status-codes.md`](f62-small-resource-exceptions-and-status-codes.md) —— 四个小异常类：NotFound（final 的 404）、AlreadyExists（400 + Index 构造器）、ParseException（400）、AlreadyUploaded（继承 404）
- **v2 新增**：[`f50-bootstrap-check-result-and-uncaught-handler.md`](f50-bootstrap-check-result-and-uncaught-handler.md) —— 启动检查结果（成功唯一实例、读消息前断言失败）；未捕获异常处理器（Error 才致命、五个退出码加兜底、halt 绕过关闭钩子）
- **v2 新增**：[`f51-dot-prefix-validation.md`](f51-dot-prefix-validation.md) —— dot-prefix-validation 模块：点前缀索引名的警告与拒绝
- **v2 新增**：[`f63-authentication-processing-error.md`](f63-authentication-processing-error.md) —— Elasticsearch 的认证处理错误：认证过程的服务端 5xx、断言只许 500/503
- **v2 新增**：[`f64-timeout-exception-runtime-and-status.md`](f64-timeout-exception-runtime-and-status.md) —— Elasticsearch 的超时异常：运行时版 TimeoutException、status 返回 429
- **v2 新增**：[`f65-action-request-validation-exception.md`](f65-action-request-validation-exception.md) —— Elasticsearch 的 ActionRequestValidationException：空体类、继承 ValidationException
- **v2 新增**：[`f66-generation-exception-three-constructors.md`](f66-generation-exception-three-constructors.md) —— Elasticsearch 的 ElasticsearchGenerationException：三个构造器、无字段无方法
- **v2 新增**：[`f67-role-restriction-forbidden.md`](f67-role-restriction-forbidden.md) —— Elasticsearch 的 ElasticsearchRoleRestrictionException：角色限制固定返回 403
- **v2 新增**：[`f68-coordination-state-rejected.md`](f68-coordination-state-rejected.md) —— Elasticsearch 的 CoordinationStateRejectedException：协调状态拒绝、不总表示故障
- **v2 新增**：[`f69-no-such-node-message.md`](f69-no-such-node-message.md) —— Elasticsearch 的 NoSuchNodeException：nodeId 拼进消息，交给 FailedNodeException
- **v2 新增**：[`f70-bootstrap-exception-wrapper.md`](f70-bootstrap-exception-wrapper.md) —— Elasticsearch 的 BootstrapException：引导阶段受检异常的包装
- **v2 新增**：[`f71-validate-actions-add-error.md`](f71-validate-actions-add-error.md) —— Elasticsearch 的 ValidateActions.addValidationError（空则新建、加上错误、返回累加器）
- **v2 新增**：[`f72-analyze-capabilities-set.md`](f72-analyze-capabilities-set.md) —— Elasticsearch 的 AnalyzeCapabilities：两个能力名的不可变集合
- **v2 新增**：[`f73-request-builder-interface.md`](f73-request-builder-interface.md) —— Elasticsearch 的 RequestBuilder：请求、未来、get 与监听器
- **v2 新增**：[`f74-split-aware-requests.md`](f74-split-aware-requests.md) —— Elasticsearch 的 SplitAwareRequest 与 RetryableSplitAwareRequest（可重试的分片拆分请求）
- **v2 新增**：[`f75-cluster-stats-features.md`](f75-cluster-stats-features.md) —— Elasticsearch 的 ClusterStatsFeatures（一个正式能力、一个测试能力）
- **v2 新增**：[`f76-cluster-stats-request.md`](f76-cluster-stats-request.md) —— Elasticsearch 的 ClusterStatsRequest（三个 boolean 字段、构造器链、两个工厂）
- **v2 新增**：[`f77-limiting-reader.md`](f77-limiting-reader.md) —— Elasticsearch 的 LimitingReader（读到超过上限抛 400）
- **v2 新增**：[`f78-reload-analyzers-request.md`](f78-reload-analyzers-request.md) —— Elasticsearch 的 ReloadAnalyzersRequest（resource、preview 与流式构造）
- **v2 新增**：[`f79-reload-analyzers-response.md`](f79-reload-analyzers-response.md) —— Elasticsearch 的 ReloadAnalyzersResponse（外层 Map、内层 ReloadDetails）
- **v2 新增**：[`f80-cluster-stats-response.md`](f80-cluster-stats-response.md) —— Elasticsearch 的 ClusterStatsResponse（聚合节点响应、写出 JSON）
- **v2 新增**：[`f81-tags-config-snapshot.md`](f81-tags-config-snapshot.md) —— Elasticsearch 的 TagsConfigSnapshot（一个 record 写 tags 配置片段）
- **v2 新增**：[`f82-search-tier-stats.md`](f82-search-tier-stats.md) —— Elasticsearch 的 SearchTierStats（一个 int 的快照、写出 min_search_vcu）
- **v2 新增**：[`f83-project-routing-usage-snapshot.md`](f83-project-routing-usage-snapshot.md) —— Elasticsearch 的 ProjectRoutingUsageSnapshot（十五个 long 计数、两个 add、两个子对象）
- **v2 新增**：[`f84-remote-cluster-stats-response.md`](f84-remote-cluster-stats-response.md) —— Elasticsearch 的 RemoteClusterStatsResponse（裁剪后的集群统计、九个字段）
- **v2 新增**：[`f85-cluster-stats-indices.md`](f85-cluster-stats-indices.md) —— Elasticsearch 的 ClusterStatsIndices（按索引归并分片、ShardStats 的最值平均）
- **v2 新增**：[`f86-ccs-telemetry-snapshot.md`](f86-ccs-telemetry-snapshot.md) —— Elasticsearch 的 CCSTelemetrySnapshot（CCS 遥测快照、合并节点统计）
- **v2 新增**：[`f87-version-stats.md`](f87-version-stats.md) —— Elasticsearch 的 VersionStats（按创建版本汇总索引、分片与字节）
- **v2 新增**：[`f88-cluster-stats-node-response.md`](f88-cluster-stats-node-response.md) —— Elasticsearch 的 ClusterStatsNodeResponse（单节点统计响应、带版本门控的写出）
- **v2 新增**：[`f89-cluster-stats-nodes.md`](f89-cluster-stats-nodes.md) —— Elasticsearch 的 ClusterStatsNodes（节点段统计、Counts 与 fs 去重）
- **v2 新增**：[`f90-mapping-stats.md`](f90-mapping-stats.md) —— Elasticsearch 的 MappingStats（映射用量统计、字段类型与 runtime 字段）
- **v2 新增**：[`f91-analysis-stats.md`](f91-analysis-stats.md) —— Elasticsearch 的 AnalysisStats（分析分量用量统计、同义词规则）
- **v2 新增**：[`f92-cluster-stats-request-builder.md`](f92-cluster-stats-request-builder.md) —— Elasticsearch 的 ClusterStatsRequestBuilder 与 ClusterStatsRequest（两个构造器、三个 boolean、两个静态工厂）
- **v2 新增**：[`f93-transport-cluster-stats-action.md`](f93-transport-cluster-stats-action.md) —— Elasticsearch 的 TransportClusterStatsAction（节点扇出、MetadataStatsCache 缓存与远端扇出）
- **v2 新增**：[`f94-remote-cluster-stats.md`](f94-remote-cluster-stats.md) —— Elasticsearch 远端 stats 三件套（请求、瘦身响应与处理器）
- **v2 新增**：[`f95-search-usage-stats.md`](f95-search-usage-stats.md) —— Elasticsearch 的 SearchUsageStats 与 ExtendedSearchUsageStats（查询用量与扩展指标）
- **v2 新增**：[`f96-nodes-stats-request.md`](f96-nodes-stats-request.md) —— Elasticsearch 的 NodesStatsRequest 与 NodesStatsRequestParameters（节点统计请求的指标范围）
- **v2 新增**：[`f97-cluster-health-request.md`](f97-cluster-health-request.md) —— Elasticsearch 的 ClusterHealthRequest（集群健康检查请求的九个等待条件）
- **v2 新增**：[`f98-cluster-health-request-builder.md`](f98-cluster-health-request-builder.md) —— Elasticsearch 的 ClusterHealthRequestBuilder（健康检查请求的 set 转发与 DEFAULT 换成 NONE）
- **v2 新增**：[`f99-cluster-health-response.md`](f99-cluster-health-response.md) —— Elasticsearch 的 ClusterHealthResponse（健康响应的十九个键与 level 过滤）
- **v2 新增**：[`f100-transport-cluster-health-action.md`](f100-transport-cluster-health-action.md) —— Elasticsearch 的 TransportClusterHealthAction（健康检查的等待条件与两条执行路径）
- **v2 新增**：[`f101-cluster-health-status.md`](f101-cluster-health-status.md) —— Elasticsearch 的 ClusterHealthStatus（健康状态三值枚举与读写）
- **v2 新增**：[`f102-cluster-shard-health.md`](f102-cluster-shard-health.md) —— Elasticsearch 的 ClusterShardHealth（分片级的七个键与不活跃主分片判定）
- **v2 新增**：[`f103-cluster-index-health.md`](f103-cluster-index-health.md) —— Elasticsearch 的 ClusterIndexHealth（索引级的十个键、状态聚合与 level=shards 的展开）
- **v2 新增**：[`f104-cluster-state-health.md`](f104-cluster-state-health.md) —— Elasticsearch 的 ClusterStateHealth（集群级健康汇总、GREEN 短路与 global block 置红）
- **v2 新增**：[`f105-nodes-stats-response.md`](f105-nodes-stats-response.md) —— Elasticsearch 的 NodesStatsResponse（65 行的胶水代码：localOnly 与 nodes 分块输出）
- **v2 新增**：[`f106-nodes-stats-request-builder.md`](f106-nodes-stats-request-builder.md) —— Elasticsearch 的 NodesStatsRequestBuilder（十六个布尔开关到 Metric 的翻译与私有 helper）
- **v2 新增**：[`f107-transport-nodes-stats-action.md`](f107-transport-nodes-stats-action.md) —— Elasticsearch 的 TransportNodesStatsAction（先问 master 再合并分配统计）
- **v2 新增**：[`f108-node-stats.md`](f108-node-stats.md) —— Elasticsearch 的 NodeStats（395 行：十七个可空统计块的读写与 chunk 拼装）
- **v2 新增**：[`f109-transport-await-cluster-state-version-applied-action.md`](f109-transport-await-cluster-state-version-applied-action.md) —— Elasticsearch 的 TransportAwaitClusterStateVersionAppliedAction（在节点上等集群状态版本被应用）
- **v2 新增**：[`f110-cluster-state-request.md`](f110-cluster-state-request.md) —— Elasticsearch 的 ClusterStateRequest（本地取回部分集群状态，五个布尔开关、两个等待参数）
- **v2 新增**：[`f111-cluster-state-response.md`](f111-cluster-state-response.md) —— Elasticsearch 的 ClusterStateResponse（三个字段、可选 ClusterState、最好努力的相等性）
- **v2 新增**：[`f112-remote-cluster-state-request.md`](f112-remote-cluster-state-request.md) —— Elasticsearch 的 RemoteClusterStateRequest 与 TransportRemoteClusterStateAction（远端请求与转发动作）

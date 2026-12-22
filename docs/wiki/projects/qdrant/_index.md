---
project: qdrant
page_type: overview
display_name: Qdrant
repo: https://github.com/qdrant/qdrant
license: Apache-2.0
language: Rust
stars: 35670
stars_as_of: 2026-11-23
refs:
  - path: lib/segment/src/index/hnsw_index/hnsw.rs
    symbols: [HNSWIndex]
  - path: lib/quantization/src/encoded_vectors_u8.rs
    symbols: [EncodedVectorsU8]
  - path: lib/collection/src/shards/replica_set/replica_set_state.rs
    symbols: [ReplicaState]
  - path: lib/wal/src/segment.rs
    symbols: [SEGMENT_MAGIC]
---
## 一句话职责

面向向量的独立搜索引擎：把 REST/gRPC 查询一路压到磁盘上的分段 HNSW 图，并用量化、payload 过滤、分片副本与 WAL 支撑大规模在线检索。

## 机制是什么

Qdrant 的价值在于**把一条向量查询从 API 入口到磁盘的全链路都做成可替换的层**，而不是只提供一个 ANN 算法库。源码仓库（`.cache/repos/qdrant`，commit `0e7061a`）里 Rust 源码 2193 个 `.rs`、约 63 万行，`lib/` 下 19 个 crate 正好对应这条链路：

- **`lib/segment`（895+ 文件）**：一个 segment 是存储与索引的最小单位。`HNSWIndex` 把 id tracker、向量存储、量化向量、payload 索引和图组装起来；`ReadSegmentEntry` / `NonAppendableSegmentEntry` / `SegmentEntry` 三层 trait 在编译期区分只读、不可追加、可追加能力。
- **`lib/quantization`**：`EncodedVectorsU8`（int8 标量量化，靠 offset/alpha/multiplier 还原分数）、`EncodedVectorsPQ`（256 质心 + LUT）、`EncodedVectorsBin`（1/1.5/2 bit）三种编码共存。
- **`lib/sparse` + `lib/segment/src/index/query_optimization`**：稀疏向量走 `InvertedIndex` + `PostingList`；payload 过滤用 `CardinalityEstimation` + `ClauseOrder::by_rejection` 排条件顺序，冷索引用 1024 一批预取。
- **`lib/collection` + `lib/shard`**：`HashRingRouter` 在 resharding 时维护 old/new 双环；`ReplicaSetState` / `ReplicaState` 表达十种副本状态；`SegmentOptimizer` 是 merge/indexing/vacuum/config-mismatch 四种优化器的公共骨架；`SerdeWal` 用 CBOR 把更新记录写入分片 WAL。
- **`src/consensus.rs` + `lib/storage`**：`Consensus` 线程跑 Raft，`RaftMessageBroker` 给每个 peer 一个发送任务（watch 通道只留最新心跳，用序号过滤乱序）；`State` 是集合的完整持久化快照，由共识状态机复制。
- **`src/actix/api` + `src/tonic/api`**：REST 与 gRPC 两条入口汇合到 `Dispatcher::toc()`；请求在 API 层完成鉴权、推理转换与硬件计量。

## 怎么实现的

本文按下列顺序组织 **5 个机制域、共 10 篇机制页**：

**A 存储与索引（2 篇）**、**B 量化与度量（2 篇）**、**C 过滤与稀疏（2 篇）**、**D 分布式与持久化（2 篇）**、**E 集合与服务（2 篇）**。

**A 组讲「段与图」。** HNSW 篇讲 `search_on_level` 的 beam 循环、`SearchAlgorithm::Acorn` 的 2-hop 穿越、`level_factor = 1/ln(m)` 的层级概率、`subgraph_connectivity` 的随机删边连通性估算，以及「先单线程建前 256 点避免断链」的 release 阈值。Segment 篇讲三层 trait 的幂等契约、`VectorStorageEnum` 的 30+ 变体分派、`hnsw_graph()` 的内联图快捷通路，以及「不再自动推断 schema」的显式化取舍。

**B 组讲「压缩与度量」。** 量化篇讲 int8 的 `get_shift()` 按距离类型区分 offset²、PQ 强制 256 质心以换取热路径零边界检查、BQ 的非对称查询编码。度量篇讲 `similarity` 统一为「越大越近」、`CosineMetric::similarity` 转发点积而归一化在 `preprocess` 做、`is_length_zero_or_normalized` 的 `1e-6` 幂等阈值，以及 AVX≥32 / SSE≥16 的运行时分派。

**C 组讲「筛选与稀疏」。** Payload 篇讲 `by_rejection` 的 `conditions/(1-passing)` 排名公式、`CHECK_BATCH_SIZE=1024` 的冷索引批量预取、`resolve_filter` 物化为 bitset/列表。稀疏篇讲 `INDEX_FILE_NAME` 从 `.data` 改 `.dat` 的格式区分技巧、`PostingElementEx.max_next_weight` 的后缀最大值剪枝、RAM 索引禁止持久化的类型层分离。

**D 组讲「多节点与落盘」。** 分片篇讲双环 resharding、十种 `ReplicaState`、本地死亡标记先于共识提交、Raft 心跳 watch 通道 + 序号过滤。WAL 篇讲 8 字节段头（magic `"wal"` + 版本 + 随机 CRC seed）、条目 8 字节对齐 + CRC32-C、启动时对 closed segments 做重叠/缺口双重校验、转移期 `INCREASED_RETENTION_FACTOR=10`。

**E 组讲「集合与入口」。** 集合篇讲 `State` 的六字段快照、`MergeOptimizer` 的「首批 2 个要等第二批」收敛保证、`plan_optimizations_for_test` 的前缀一致性断言。API 篇讲 `query_points` 的七步执行链、鉴权在取 TOC 句柄时完成、推理转换在 API 层、Future 包装注入硬件计量。

**盘点范围**：`lib/` 2061 个 `.rs` 约 59.4 万行、`src/` 131 个约 3.55 万行；`openapi/` 的 ytt spec、`proto` 与 `tests/` 不建页。`--src-prefix` 取 `lib,src`。

- **v2 新增**：[`f01-vector-params.md`](f01-vector-params.md) —— VectorParams 的维度与距离如何定义整个集合，以及四种度量的排序方向分歧只在边界
- **v2 新增**：[`f02-named-vectors.md`](f02-named-vectors.md) —— 多路命名向量如何按名分槽同居一点，以及 upsert 整点替换对缺失名字的清空语义
- **v2 新增**：[`f03-upsert.md`](f03-upsert.md) —— Upsert 先写 WAL 再进段、整点替换三份结构、版本戳如何保证回放幂等
- **v2 新增**：[`f04-delete-version.md`](f04-delete-version.md) —— 删除如何只置删除位与版本戳、物理数据留给优化器、删后重写靠高版本生效
- **v2 新增**：[`f05-set-payload.md`](f05-set-payload.md) —— SetPayload 如何按字段合并旧 payload、按路径筛选并重加字段索引、空操作推进版本
- **v2 新增**：[`f06-payload-clear.md`](f06-payload-clear.md) —— DeletePayload 按名摘键与 ClearPayload 全清的粒度差别、索引回收顺序与 null 索引接管
- **v2 新增**：[`f07-overwrite-payload.md`](f07-overwrite-payload.md) —— OverwritePayload 整份换 payload 不合并旧字段、全量刷新索引与向量不动的边界

- **v2 新增**：[`f08-retrieve-count.md`](f08-retrieve-count.md) —— Retrieve 按 id 经行号直取、跨段版本去重与 Count 的 exact 精确/近似双路径

- **v2 新增**：[`f09-vector-params-diff.md`](f09-vector-params-diff.md) —— VectorParamsDiff 的 Option 字段逐项覆盖与 ConfigMismatchOptimizer 后台重建收敛

- **v2 新增**：[`f10-batch-point-ops.md`](f10-batch-point-ops.md) —— 批量点操作一条 WAL 记录的粒度、32 点分块 Apply 与按操作号回放记账

- **v2 新增**：[`f11-id-tracker-mapping.md`](f11-id-tracker-mapping.md) —— 外部 ID 与内部行号的双向映射、版本槽与软删除墓碑的留槽回收机制

- **v2 新增**：[`f12-segment-unit.md`](f12-segment-unit.md) —— Collection 拆成 UUID 段目录、段内向量与索引分文件组织，以及三件套按行号对齐的持有关系

- **v2 新增**：[`f13-segment-entry-contract.md`](f13-segment-entry-contract.md) —— 四层段 trait 的能力分层、可追加段与只读段的互换，以及 holder 按能力分流的读写路径

- **v2 新增**：[`f14-segment-construction.md`](f14-segment-construction.md) —— Segment 从 build_simple_segment 到版本文件落盘的建段链路、装配顺序与加载/新建分叉

- **v2 新增**：[`f15-segment-flush.md`](f15-segment-flush.md) —— SegmentHolder 攒批刷盘、段内落盘顺序、up_to 钳位与 WAL 可确认水位的推进

- **v2 新增**：[`f16-readonly-updateonly.md`](f16-readonly-updateonly.md) —— 只读段与更新段两种形态的文件布局、live_reload 失败回退与在线换段透明性

- **v2 新增**：[`f17-proxy-segment.md`](f17-proxy-segment.md) —— ProxySegment 冻结段外挂代理：新写记入 pending changes、读时叠加删除与版本去重、优化完成原子换段

- **v2 新增**：[`f18-segment-snapshot-entry.md`](f18-segment-snapshot-entry.md) —— SnapshotEntry 按组件挑文件与可见增量日志入 tar、SegmentManifest 逐文件版本支撑增量快照、代理冻结瞬间而活段继续写

- **v2 新增**：[`f19-segment-load-validate.md`](f19-segment-load-validate.md) —— load_segment 按版本与段内配置逐份打开校验组件、任一步失败整体放弃不返回半装配段

- **v2 新增**：[`f20-deferred-internal-id.md`](f20-deferred-internal-id.md) —— deferred_internal_id 水位线如何把未建图的新点先写后藏、优化建图后再放出

- **v2 新增**：[`f21-deleted-point-tombstone.md`](f21-deleted-point-tombstone.md) —— 删除点如何靠墓碑、删除位图与版本戳实现逻辑不可见，物理清理留给 vacuum 重建

- **v2 新增**：[`f22-point-counts.md`](f22-point-counts.md) —— 三种可用点数如何排除墓碑与延迟点、驱动采样预算与 vacuum 优化

- **v2 新增**：[`f23-hnsw-layers-overview.md`](f23-hnsw-layers-overview.md) —— GraphLayers 多层图：入口点选取、逐层贪心下降与零层束搜索的两段式骨架

- **v2 新增**：[`f24-hnsw-incremental-build.md`](f24-hnsw-incremental-build.md) —— GraphLayersBuilder 逐点插入：抽层、复用查询找候选、按多样性剪枝并同步补反向边

- **v2 新增**：[`f25-hnsw-search-candidates.md`](f25-hnsw-search-candidates.md) —— 贪心下降与 SearchContext 双结构的 ef 束搜索：候选扩散、访问防重与提前终止

- **v2 新增**：[`f26-hnsw-params.md`](f26-hnsw-params.md) —— HNSW 建图参数 m、ef_construct 与全扫阈值的换算与生效路径

- **v2 新增**：[`f27-plain-vector-index.md`](f27-plain-vector-index.md) —— 小段未建图时的精确扫描：位图字扫描、过滤点集与量化精排

- **v2 新增**：[`f28-hnsw-filtered-search.md`](f28-hnsw-filtered-search.md) —— 带过滤 HNSW：FilteredScorer 前置过滤与 ACORN 二跳穿越

- **v2 新增**：[`f29-graph-layers-healer.md`](f29-graph-layers-healer.md) —— 图链修复：GraphLayersHealer 按 old_to_new 扫坏边、穿已删子图补回边界邻居

- **v2 新增**：[`f30-raw-scorer-dispatch.md`](f30-raw-scorer-dispatch.md) —— 打分分工：RawScorer 分派到原始/量化/稀疏打分器，重打分切回 MetricQueryScorer

- **v2 新增**：[`f31-visited-pool.md`](f31-visited-pool.md) —— VisitedPool：批次戳访问表防图搜索重复扩展，池化复用免全表清零

- **v2 新增**：[`f32-maxsim-multivector.md`](f32-maxsim-multivector.md) —— MaxSim 多向量搜索：逐查询向量取最大相似度再累加，变长平铺存储与量化同比较器

- **v2 新增**：[`f33-distance-score.md`](f33-distance-score.md) —— Distance 四度量与归一化：preprocess 前移、原始分排序与排序方向贯穿跨分片归并

- **v2 新增**：[`f34-scalar-quantization.md`](f34-scalar-quantization.md) —— 标量量化：逐维映成0-127字节码、分位截断抗离群、过采样加原始向量重打分补回误差

- **v2 新增**：[`f35-product-quantization.md`](f35-product-quantization.md) —— 乘积量化：切子段训 256 中心码本，查表累加打分

- **v2 新增**：[`f36-binary-quantization.md`](f36-binary-quantization.md) —— 二值量化：每维一位按字打包，异或 popcount 粗召回后原向量重排

- **v2 新增**：[`f37-turboquant-rotation.md`](f37-turboquant-rotation.md) —— TurboQuant：置换加WHT旋转摊匀能量后逐坐标量化，TQ+分位数预扫校正

- **v2 新增**：[`f38-quantized-vectors-mount.md`](f38-quantized-vectors-mount.md) —— 量化挂载：原始存储与量化副本同段共存、按行号对齐与打分分派

- **v2 新增**：[`f39-oversampling-rescore.md`](f39-oversampling-rescore.md) —— 重打分：量化粗筛过采样多捞候选，再用原始向量精确重排截取 TopK

- **v2 新增**：[`f40-quantization-config-decl.md`](f40-quantization-config-decl.md) —— 量化配置面：四型 QuantizationConfig 声明、驻留开关与改配置触发后台重建段

- **v2 新增**：[`f41-quantized-query-scorer.md`](f41-quantized-query-scorer.md) —— 量化打分器：查询预编码成查表结构，图游走逐点扫码累加近似距，末端口径由重打分决定

- **v2 新增**：[`f42-remote-graph-quantized-source.md`](f42-remote-graph-quantized-source.md) —— 远程索引建图：核心只把量化码流经 ReadVectors 送给索引服务，失败按 OnFailure 退回本地构建

- **v2 新增**：[`f43-scalar-quantile-interval.md`](f43-scalar-quantile-interval.md) —— 标量量化分位截断：扫样本取分位定编码上下限，quantile 越大区间越宽、异常值拉伸越重

- **v2 新增**：[`f44-payload-index-schema-types.md`](f44-payload-index-schema-types.md) —— Payload 字段索引按值类型分派专用结构：schema、selector、FieldIndex 与无索引兜底

- **v2 新增**：[`f45-plain-payload-full-scan.md`](f45-plain-payload-full-scan.md) —— PlainPayloadIndex 无索引逐点校验路径：全扫主循环、四侧条件判定与规模拐点

- **v2 新增**：[`f46-range-histogram-numeric-filter.md`](f46-range-histogram-numeric-filter.md) —— 数值 Range 过滤：Histogram 分档估选、有序键取候选点与范围宽度的成本

- **v2 新增**：[`f47-condition-match-hasid-isempty-nested.md`](f47-condition-match-hasid-isempty-nested.md) —— Condition 各变体判定边界：Match 等值、HasId 点标识集合、IsEmpty/IsNull 与 Nested 递归

- **v2 新增**：[`f48-compound-filter-must-should-must-not.md`](f48-compound-filter-must-should-must-not.md) —— 复合过滤四侧逻辑：估计定序、逐点短路/批量分区与交并差集合合成

- **v2 新增**：[`f49-geo-radius-bounding-box.md`](f49-geo-radius-bounding-box.md) —— 地理过滤：GeoHash 分桶、范围到桶翻译与桶内精判的两段式查询

- **v2 新增**：[`f50-bool-index-bitmap.md`](f50-bool-index-bitmap.md) —— BoolIndex 把布尔字段拆成真假两张 Roaring 位图，条件查真或假直接取对应位图迭代，与数值索引共用字段索引骨架

- **v2 新增**：[`f51-nested-subobject-filter.md`](f51-nested-subobject-filter.md) —— Nested 条件把子对象数组当虚拟点查，任一子对象满足子条件即中心点命中，按元素索引可完全在索引上回答

- **v2 新增**：[`f52-full-text-tokenizer-stopwords.md`](f52-full-text-tokenizer-stopwords.md) —— 全文索引：Tokenizer 按类型切词、TokensProcessor 逐词去停用词词干化、register_token 进倒排桶，罕见词桶小查得快

- **v2 新增**：[`f53-bm25-full-text-scoring.md`](f53-bm25-full-text-scoring.md) —— BM25 单项打分公式、k1/b/avg 三参数与 MaxScore 剪枝

- **v2 新增**：[`f54-cardinality-estimation-strategy.md`](f54-cardinality-estimation-strategy.md) —— estimate_cardinality 的 min/exp/max 区间、向量校正与三段策略判定

- **v2 新增**：[`f55-sparse-vector-representation.md`](f55-sparse-vector-representation.md) —— SparseVector 双列表示、唯一性校验、排序规范化与空间账
- **v2 新增**：[`f56-posting-list.md`](f56-posting-list.md) —— PostingList 按词项装订倒排小表、record_id 有序与 max_next_weight 剪枝、InvertedIndex 词到点的映射
- **v2 新增**：[`f57-search-context.md`](f57-search-context.md) —— SearchContext 按 ADVANCE_BATCH_SIZE 扫倒排、同一分数数组累加与 TopK 门槛筛选、单表单表与剪枝收尾
- **v2 新增**：[`f58-compressed-posting-list.md`](f58-compressed-posting-list.md) —— CompressedPostingList 位打包差分编码与权重量化、分块按需解压边扫边累分

- **v2 新增**：[`f59-sparse-storage-formats.md`](f59-sparse-storage-formats.md) —— 稀疏向量在段里的 mmap、内存、空三种形态与共用分派

- **v2 新增**：[`f60-modifier-idf-reweight.md`](f60-modifier-idf-reweight.md) —— 稀疏向量Modifier开关与查询期IDF词权再加权

- **v2 新增**：[`f61-bm25-sparse-interop.md`](f61-bm25-sparse-interop.md) —— BM25文本转稀疏向量与稠密稀疏混合查询融合

- **v2 新增**：[`f62-rrf-score-fusion.md`](f62-rrf-score-fusion.md) —— 多路结果 RRF 倒数秩累加与 DBSF 分布归一化加权融合

- **v2 新增**：[`f63-prefetch-two-stage.md`](f63-prefetch-two-stage.md) —— Prefetch 子查询粗查与上层精查两段式查询计划

- **v2 新增**：[`f64-hybrid-dense-sparse-search.md`](f64-hybrid-dense-sparse-search.md) —— 稠密图与稀疏倒排在段内分组各走各索引、分段并行汇总后由RRF或DBSF融合成一份结果

- **v2 新增**：[`f65-shard-replica-model.md`](f65-shard-replica-model.md) —— 分片数与副本数正交：Collection按shard切分、每片以副本集持多份完整数据，写选主同步读选可读副本归并

- **v2 新增**：[`f66-sharding-key-routing.md`](f66-sharding-key-routing.md) —— 自定义分片键建键建环、带键写入先选环再落片、按键读取只选目标分片并支持回退

- **v2 新增**：[`f67-hashring-shard-placement.md`](f67-hashring-shard-placement.md) —— 分片以一致性哈希环排布、点按ID哈希顺时针落片，增删节点只迁相邻弧段、重分片期新旧双环过渡

- **v2 新增**：[`f68-replica-write-ordering-clocktag.md`](f68-replica-write-ordering-clocktag.md) —— 写按WriteOrdering选主副本、盖ClockTag并发转发、副本按tick裁决新旧、旧时钟换新重试、瞬断摘除故障副本

- **v2 新增**：[`f69-shard-transfer-migration.md`](f69-shard-transfer-migration.md) —— 副本换节点走ShardTransfer、四种手法按数据量与容错选、目标双份追平后切主删源、追不平或失败中止回退

- **v2 新增**：[`f70-resharding-shard-count-change.md`](f70-resharding-shard-count-change.md) —— Resharding 改片数：HashRing 双环重排布、批量迁移与双写、完成才删旧片

- **v2 新增**：[`f71-read-consistency-all-majority-quorum.md`](f71-read-consistency-all-majority-quorum.md) —— 一致性读：ReadConsistencyType 决定扇出副本数与合并规则

- **v2 新增**：[`f72-raft-topology-consensus.md`](f72-raft-topology-consensus.md) —— 集群拓扑与配置经 Raft 过半落盘，状态机按序幂等应用

- **v2 新增**：[`f73-proxy-write-routing-replica-affinity.md`](f73-proxy-write-routing-replica-affinity.md) —— 代理写入路由：写广播至可更新副本、配额失败只退一票、读按一致性与路由在可读副本上执行
- **v2 新增**：[`f74-snapshot-recover-join-cluster.md`](f74-snapshot-recover-join-cluster.md) —— 快照恢复入集群：解包校验后再换入，按 SnapshotPriority 在快照与现有副本间裁决权威
- **v2 新增**：[`f75-quota-manager-memory-disk-gates.md`](f75-quota-manager-memory-disk-gates.md) —— 配额 QuotaManager：内存与磁盘两道闸，共识下发阈值、写入口 check_update 判闸、释放余量防抖
- **v2 新增**：[`f76-indexing-optimizer-proxy-rebuild.md`](f76-indexing-optimizer-proxy-rebuild.md) —— IndexingOptimizer 建图优化：按有效体积选段，以代理承接写、追平变化并发布新段
- **v2 新增**：[`f77-vacuum-optimizer-reclaim-deleted-rows.md`](f77-vacuum-optimizer-reclaim-deleted-rows.md) —— VacuumOptimizer 清删点：点级与索引级删除比选出重建段，活点迁出、旧行延后释放
- **v2 新增**：[`f78-merge-optimizer-cap-segment-merge.md`](f78-merge-optimizer-cap-segment-merge.md) —— MergeOptimizer 合批：按有效体积和段数预算规划，重排点序并合并小段
- **v2 新增**：[`f79-config-mismatch-segment-alignment.md`](f79-config-mismatch-segment-alignment.md) —— ConfigMismatchOptimizer 对齐：按生效段配置漂移提名单段重建，新段交付后采用现行目标
- **v2 新增**：[`f80-optimizer-worker-signal-scheduling.md`](f80-optimizer-worker-signal-scheduling.md) —— 优化调度：写后通知与预算唤醒、规划去重、每分片任务上限和回收句柄的再检查
- **v2 新增**：[`f81-segment-optimizer-shared-rebuild.md`](f81-segment-optimizer-shared-rebuild.md) —— SegmentOptimizer 公共骨架：优化器选段，共用临时建段、追平、刷盘换段与释放协议
- **v2 新增**：[`f82-wal-write-order-and-record-format.md`](f82-wal-write-order-and-record-format.md) —— WAL 写前日志与单条记录的 8 字节对齐布局：写、刷、应用、回收的边界
- **v2 新增**：[`f83-wal-recovery-after-crash.md`](f83-wal-recovery-after-crash.md) —— WAL 恢复：崩溃后按序重演增量，点、段版本守卫与回收确认
- **v2 新增**：[`f84-wal-segment-rotation-and-retention.md`](f84-wal-segment-rotation-and-retention.md) —— SegmentCreator 预建、按段轮换与确认回收，逻辑首号和物理首号的边界
- **v2 新增**：[`f85-segment-holder-swap-new.md`](f85-segment-holder-swap-new.md) —— SegmentHolder 短写窗发布与交接：成员表、旧引用、磁盘清单各有边界
- **v2 新增**：[`f86-ordered-segment-flush-and-versions.md`](f86-ordered-segment-flush-and-versions.md) —— 刷盘顺序、点版本门槛与 WAL 兜底：先落数据不等于整段已确认
- **v2 新增**：[`f87-unified-query-plan-tree.md`](f87-unified-query-plan-tree.md) —— 统一查询计划：叶子工作项与嵌套合并树，谁能完成集合级融合
- **v2 新增**：[`f88-recommend-discover-context.md`](f88-recommend-discover-context.md) —— 推荐、发现、上下文：均值构造与多参照打分，参照数、残差和方向票的差异
- **v2 新增**：[`f89-scroll-cursor-pagination.md`](f89-scroll-cursor-pagination.md) —— Scroll 范围游标：多取一个判尾点、按可见编号接续，区分字段序与相似度搜索
- **v2 新增**：[`f90-facet-payload-value-counts.md`](f90-facet-payload-value-counts.md) —— Facet 分布统计：入口预展开与段内候选抽样，精确路径逐值读取可见点
- **v2 新增**：[`f91-group-by-two-phase-fill.md`](f91-group-by-two-phase-fill.md) —— GroupBy 分组检索：GroupByDriver 登记已读点、发现热组、按未满组白名单补齐
- **v2 新增**：[`f92-formula-score-and-order-by-rescore.md`](f92-formula-score-and-order-by-rescore.md) —— Formula 与 OrderBy：有限前置上重算公式分数，或按字段索引域值重新定序
- **v2 新增**：[`f93-mmr-diversity-rerank.md`](f93-mmr-diversity-rerank.md) —— MMR 多样性重排：候选池、最大已选相似度惩罚与保留原分的贪心选择
- **v2 新增**：[`f94-rest-grpc-dual-protocol.md`](f94-rest-grpc-dual-protocol.md) —— REST 与 gRPC 双协议：校验与转换边界、共用查询核心，以及批量、unary 与索引流的区别
- **v2 新增**：[`f95-search-threshold-and-params.md`](f95-search-threshold-and-params.md) —— Search 参数面：按分数方向过阈，再分开选择候选宽度、精确直扫、量化与过滤策略
- **v2 新增**：[`f96-collection-management-api.md`](f96-collection-management-api.md) —— 集合管理 API：建、改、删的元操作走共识或单机直应用，改配置先落盘再由优化器后台追平，快照另走一条路
- **v2 新增**：[`f97-server-side-inference.md`](f97-server-side-inference.md) —— 服务端推理：文本在请求转换阶段由 InferenceService 算成向量，攒批去重、远端与本地 BM25 分流，失败在核心之前返回
- **v2 新增**：[`f98-auth-and-audit.md`](f98-auth-and-audit.md) —— 鉴权与审计：AuthMiddleware 验凭据并注入 Auth，各操作再按 AccessRequirements 判权；判定结果顺路写入审计事件，JWT 过期即 403 不降级

## 关键取舍

**Qdrant 最重要的取舍是「分层可替换而非单体索引」。** 图结构、向量介质、量化编码、payload 索引各有独立 trait/枚举，HNSW 只是其中一种组装方式。

**第二个取舍是「近似与校准耦合」。** int8/PQ/BQ 都不是纯压缩，分数要靠与距离类型绑定的公式还原——换度量就必须重做校准。

**第三个取舍是「带过滤的搜索不能走朴素 ANN」。** ACORN-1 的 2-hop 穿越、`OptimizedFilter` 的代价模型，都是为「过滤后图/倒排表被切断」准备的补偿。

**第四个取舍是「共识只管元数据，数据靠 WAL + 副本」。** Raft 排序集合状态变更，shard 写入广播到所有副本，任一失败即报错——一致性模型比 PG 的事务简单得多。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `lib/segment/src/index/hnsw_index/hnsw.rs` | `HNSWIndex` | 图索引组装者 |
| `lib/segment/src/entry/entry_point.rs` | `SegmentEntry` | 三层 segment trait |
| `lib/quantization/src/encoded_vectors_u8.rs` | `EncodedVectorsU8` | int8 标量量化 |
| `lib/segment/src/index/query_optimization/optimized_filter.rs` | `OptimizedFilter` | 过滤代价模型 |
| `lib/sparse/src/index/inverted_index/mod.rs` | `InvertedIndex` | 稀疏倒排索引 |
| `lib/collection/src/hash_ring.rs` | `HashRingRouter` | shard 路由/双环 |
| `src/consensus.rs` | `Consensus` | Raft 共识线程 |
| `lib/wal/src/segment.rs` | `SEGMENT_MAGIC` | WAL 段格式 |
| `lib/collection/src/collection_state.rs` | `State` | 集合状态快照 |
| `src/actix/api/query_api.rs` | `query_points` | REST 查询入口 |

## 参考

- [Qdrant 源码仓库](https://github.com/qdrant/qdrant)
- [Qdrant 官方文档](https://qdrant.tech/documentation/)
- [HNSW 论文（arXiv:1603.09320）](https://arxiv.org/abs/1603.09320)
- [Raft 共识算法](https://raft.github.io/)

## 与主核 / AI 的关系

Qdrant 与主核（多模态数据库内核 `engine/db/`，PostgreSQL 风格）在五个核心问题上给出同构答案，但成熟度差距明显——**这五个同构点恰好是本组 10 篇机制页的骨架**。

**其一，索引与数据分离。** `HNSWIndex` 把图（`links.bin`）与向量存储分开，对应 PG 的 `pg_index`（键）与堆表行分离——**索引用于找、堆表用于用**。`DenseGraphInline` 又把两者内联，是「索引组织表」的变体。

**其二，代价模型驱动。** `ClauseOrder::by_rejection` 用 `conditions/(1-passing)` 决定过滤顺序，对应 PG planner 的 selectivity 估算与 join order——**先做最有选择性的操作**。

**其三，预写日志与水位。** qdrant 的 `Wal` 分段 + CRC 对应 PG 的 WAL segment + page checksum；但 PG 有 `pg_current_wal_lsn()` / `pg_stat_replication.flush_lsn` 的对外水位视图，qdrant 的 `first_index` 只是内部字段——**这是差距**。

**其四，后台维护任务。** `MergeOptimizer` 分批合并对应 PG 的 autovacuum 与 `VACUUM`；PG 有 `pg_stat_progress_vacuum` 暴露进度，qdrant 只有内部耗时聚合——**进度可观测性是差距**。

**其五，运行态可观测性。** PG 有 `pg_locks`、`pg_stat_activity.wait_event_type`、`EXPLAIN ANALYZE`、`pg_settings.source`，能回答「谁在等什么、走了哪条路径、配置从哪来、估计准不准」；qdrant 的 SIMD 分派、过滤顺序、SIMD 路径、共识锁都是内部决策，没有对等的查询接口——**「系统当前处于什么状态、为什么这样、跑了什么」必须能回答，这是主核值得坚持的方向**。

对 AI 工程，Qdrant 的十个机制直接可用。**其一，「分层可替换」**：agent 的检索栈要让索引/度量/量化可独立替换。**其二，「带过滤要 2-hop 补偿」**：agent 的条件检索不能直接用朴素 ANN。**其三，「量化与度量耦合」**：agent 换距离函数要重做校准。**其四，「冷数据批量预取」**：agent 访问慢速存储要批量化。**其五，「一致性哈希 + 双视图切换」**：agent 扩容用不可变视图 + 原子切换。**其六，「状态要细分到能力」**：agent 的 worker 状态区分可读/可写。**其七，「消息按序号去重保序」**：agent 的异步消息要防乱序。**其八，「收敛条件要明确」**：agent 的后台优化要保证每轮有进展。**其九，「多协议汇合一处」**：agent 的 HTTP/MCP/CLI 入口共享执行核心。**其十，「运行中请求要可观测」**：agent 的活跃任务要有状态查询接口。

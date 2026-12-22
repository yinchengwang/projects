---
project: milvus
page_type: overview
display_name: Milvus
repo: https://github.com/milvus-io/milvus
license: Apache-2.0
language: Go
stars: 46722
stars_as_of: 2026-11-23
refs:
  - path: ./internal/storage/binlog_writer.go
    symbols: [BinlogType, baseBinlogWriter, InsertBinlogWriter, DeleteBinlogWriter, IndexFileBinlogWriter, BinlogWriterOptions]
  - path: ./internal/querynodev2/segments/search_reduce.go
    symbols: [SearchReduce, SearchCommonReduce, SearchGroupByReduce, ReduceSearchResultData, getSearchResultDedupKey]
---
## 一句话职责

Milvus 是分布式向量数据库：协调层管 DDL、段元数据与加载调度，执行层管写入、压缩与检索，存储层管 binlog、manifest 与索引 codec；本组十篇机制页沿“写入 → 压缩 → 检索 → 协调 → 类型与距离”的顺序切开它的真实代码路径。

## 机制是什么

**Milvus 的核心不是单点算法，而是五类 coordinator/worker 的分工。** **协调层**由 `rootcoord`（DDL）、`datacoord`（段元数据与压缩调度）、`querycoordv2`（加载与均衡）组成；**执行层**由 `proxy`（入口）、`datanode`（写入与压缩）、`querynodev2`（加载与检索）承担；**存储层**是 `internal/storage` 的 binlog / manifest / 索引 codec。

这个分工决定了本项目的十个机制面不是并列功能，而是一条数据生命周期：

**写入与存储格式（A）**处理“记录如何变成可持久化的文件”。`binlog_writer.go` 用 `BinlogType`、`baseBinlogWriter` 把 insert/delete/index 事件封进带魔数和描述头的 binlog；`binlog_record_writer.go` 的 `BinlogRecordWriter` 则把整个记录批次按列组写入，V3 通过 `SegmentManifestBasePath` 和 `CommitManifestUpdates` 把数据与统计原子登记。

**压缩与段管理（B）**处理“文件如何变少、删除如何生效”。`l0_compactor.go` 的 `LevelZeroCompactionTask` 用 Bloom Filter 把 L0 删除按目标段拆分，按内存预算分批重写 delta；`compactor.go` 只声明 `Compactor` 接口，把生命周期、身份与资源查询统一给执行器。

**检索与归并（C）**处理“多个段的局部结果如何变成一个答案”。`segment.go` 的 `LocalSegment` 包装 segcore C 段，用 `LoadStateLock` 管理 pin/release；`search_reduce.go` 用 `SearchCommonReduce` / `SearchGroupByReduce` 做多路 top-k 归并，按 PK 或 (PK, element) 去重。

**协调与元数据（D）**处理“DDL 之后怎么通知别人”。`rootcoord/broker.go` 把释放集合、监听通道、查询段状态收敛成 `Broker`/`ServerBroker`；`ddl_callbacks.go` 按资源族注册 ack 回调，以资源键加锁广播，并在控制通道 ack 后写墓碑、删 DataView、过期缓存。

**类型与距离（E）**处理“字段是什么、向量怎么比”。`schema.go` 的 `SchemaHelper` 缓存主键/分区键/聚类键偏移，`StorageColumnResolver` 区分源列与 manifest 列；`calc_distance.go` 提供 L2/IP/Cosine 的纯实现与批量并发计算。

## 怎么实现的

本组按下列顺序组织 **5 个机制域、共 10 篇机制页**：

**A 写入与存储格式（2 篇）**、**B 压缩与段管理（2 篇）**、**C 检索与归并（2 篇）**、**D 协调与元数据（2 篇）**、**E 类型与距离（2 篇）**。

*这个顺序不是随意的：A 定义物理格式，B 维护段健康，C 在段上回答问题，D 让元数据变更传播到各组件，E 提供字段语义与距离原语。*

**A 组讲「数据如何落盘」。** binlog writer 那一篇讲**`MagicNumber` 与描述事件先写、事件 writer 后写**，*`Finish` 串行计算 offset 并可整体加密*，*三种写入器各自创建事件*，*以及 `BinlogWriterOptions` 如何注入 edek*。打包记录写入器那一篇讲**列组拆分与 `packedBinlogRecordWriterBase` 的双侧状态**，*V2 写 FieldBinlog、V3 写 manifest + StatEntry*，*TTL/null/BM25 统计随写入收集*，*以及 `Close` 的 do-then-commit 原子提交*。

**B 组讲「段如何变干净」。** L0 压缩那一篇讲**`Compact` 把计划切成 L0 与 target**，*内存预算与 `getMaxBatchSize` 分批*，*`applyBFInParallel` 用 `BatchApplyRet` 保存命中矩阵*，*以及 `splitAndWrite` 按 manifest 选择 V1/V3 路径*。压缩接口那一篇讲**37 行文件里的九个方法如何定义任务契约**，*executor 入队去重与 slot 记账*，*取消排队任务时显式失败*，*以及四种实现的编译期断言*。

**C 组讲「答案如何产生」。** 查询节点段那一篇讲**`LocalSegment` 对 C 段的包装**，*sealed/growing 两种 `LoadStateLock` 初始状态*，*缓存负值避免 CGO*，*以及 `LoadDeltaData` 用独立池回放删除*。检索归并那一篇讲**多路选择与 `ComparePK` tie-break**，*元素级去重键*，*group by 的单字段 map 与多字段哈希链*，*以及 `TimestampedRetrieveResult` 的时间戳校验*。

**D 组讲「元数据如何传播」。** broker 那一篇讲**九个方法全部转发到 `mixCoord`**，*`watchInfo` 打包监听参数*，*`GcConfirm` 把三态压成 bool*，*以及 `UnwatchChannels` 的 TODO*。DDL 回调那一篇讲**五组 register 函数**，*RBAC/数据库/集合的资源键锁*，*drop collection 的“先墓碑后删视图”顺序*，*以及 `CacheExpirationsGetter` 的多态过期*。

**E 组讲「语义与原语」。** schema 那一篇讲**构造时校验与偏移缓存**，*三种特殊键的 O(1) 查询*，*大小估算的启发式常量*，*以及源列/manifest 列的分离*。distance 那一篇讲**三个 Pure 函数的真实公式**，*度量校验与参数错误*，*按左向量并发的距离矩阵*，*以及 goroutine 无上限的 TODO*。

- **v2 新增**：[`f01-collection-schema.md`](f01-collection-schema.md) —— CollectionSchema 的字段数组、主键标记与动态字段开关，以及建集那一刻把约束一次定型的三层校验

- **v2 新增**：[`f02-field-types.md`](f02-field-types.md) —— 标量、稠密与稀疏向量共存的 FieldData 分派、Go/C++ 类型镜像与列布局差异

- **v2 新增**：[`f03-partition-key-routing.md`](f03-partition-key-routing.md) —— 分区键的建集校验、哈希路由表与写入分桶、查询按分区裁剪的完整链路

- **v2 新增**：[`f04-dynamic-field.md`](f04-dynamic-field.md) —— 动态字段的 `$meta` 注入、未声明键收集校验与按名读取的翻译链

- **v2 新增**：[`f05-field-attributes.md`](f05-field-attributes.md) —— 主键唯一性与类型约束、自增列由分配器号段回填、系统时间戳列与用户时间字段的分离

- **v2 新增**：[`f06-schema-evolution.md`](f06-schema-evolution.md) —— 加字段强制可空与版本加一、删字段先过引用检查、RootCoord 集合锁广播与旧段默认值补齐

- **v2 新增**：[`f07-sparse-vector-field.md`](f07-sparse-vector-field.md) —— 稀疏行的下标值二元布局、维度由数据推导、按非零数计费的存储与 IP/BM25 检索分派

- **v2 新增**：[`f08-text-analyzer.md`](f08-text-analyzer.md) —— 文本字段分析器的建集校验、运行时切词、Tantivy 索引构建与词项匹配/短语位置校验两条 reader 路径

- **v2 新增**：[`f09-json-dynamic-column.md`](f09-json-dynamic-column.md) —— JSON 路径切成 token 逐层取数、cast 类型投影成标量列、缺字段三态记账与路径过滤

- **v2 新增**：[`f10-alias-namespace.md`](f10-alias-namespace.md) —— 数据库/集合名/集合 ID/别名四层命名空间、别名 DDL 判定与解析链、删集合按 ID 清理别名

- **v2 新增**：[`f11-field-constraints.md`](f11-field-constraints.md) —— 主键列禁空的两道闸、向量维度建集锁定与写入对齐、演进期维度不可改

- **v2 新增**：[`f12-struct-array-fields.md`](f12-struct-array-fields.md) —— 结构子字段改名拆列、写入期元素数校验与摊平、按偏移段重组嵌套路径

- **v2 新增**：[`f13-binlog-field-split.md`](f13-binlog-field-split.md) —— 按 schema 字段拆分事件日志、描述头与事件链格式、Finish 一次性提交与选择性读取

- **v2 新增**：[`f14-event-header-format.md`](f14-event-header-format.md) —— EventHeader 的四字段定长头、八种事件类型码、魔数与描述事件校验，以及读端的两层错误分叉

- **v2 新增**：[`f15-binlog-reader-replay.md`](f15-binlog-reader-replay.md) —— BinlogReader 的逐事件游标、事件头/payload 三层推进、按 FieldID 顺序追加成列与关闭清理路径

- **v2 新增**：[`f16-datacodec-columnar-serde.md`](f16-datacodec-columnar-serde.md) —— DataCodec 按字段转置、定长/定宽/变长三条 payload 编码路径、Arrow 到 Parquet 的收口与读端按列恢复行序

- **v2 新增**：[`f17-delta-delete-data.md`](f17-delta-delete-data.md) —— 增量删除的删除标记独立文件：DeltaData 容器、两种 deltalog 格式、BF 转发与 segcore 按主键置删除位图

- **v2 新增**：[`f18-upsert-partial-update.md`](f18-upsert-partial-update.md) —— Upsert 的删旧插新双消息：按主键查回旧行、字段级 op 合并、CAS 并发保护与 segcore 时序版本切换

- **v2 新增**：[`f19-write-validation-entry.md`](f19-write-validation-entry.md) —— 写入入口的分层门禁：集合与 schema 版本、列集合、主键冲突、类型维度与消息体积的依次拦截

- **v2 新增**：[`f20-segment-flush-seal.md`](f20-segment-flush-seal.md) —— 段封存：软目标跨界判定、seal worker 五路触发、Flush 消息与不可逆 sealed 标记

- **v2 新增**：[`f21-packed-writer-batch.md`](f21-packed-writer-batch.md) —— 打包写入：列组拆分、Arrow RecordBatch 攒批、V3 do-then-commit 与 manifest 原子提交

- **v2 新增**：[`f23-data-sorter.md`](f23-data-sorter.md) —— 写入期排序：DataSorter 按 row_id 比较、全字段同步交换与 nullable 紧凑向量的 Fenwick 换算

- **v2 新增**：[`f24-event-stats-rowcount-check.md`](f24-event-stats-rowcount-check.md) —— 写后自检：写入侧累计统计、加载侧按 binlog 反算行数与 V3 短路的修正分支

- **v2 新增**：[`f25-object-storage-abstraction.md`](f25-object-storage-abstraction.md) —— 对象存储抽象：ChunkManager 统一接口、工厂选后端、原子发布与 SDK 错误翻译

- **v2 新增**：[`f26-import-bulk-ingest.md`](f26-import-bulk-ingest.md) —— 外部文件批量导入：PreImport 统计与 Import 落段两阶段、校验补全、哈希分片与内存预算闸门

- **v2 新增**：[`f22-fielddata-column-encoding.md`](f22-fielddata-column-encoding.md) —— FieldData 列编码：类型决定 Arrow 布局、定长紧排、变长偏移与 nullable 向量紧凑字节

- **v2 新增**：[`f27-l0-delete-merge.md`](f27-l0-delete-merge.md) —— L0 快速合并：Bloom Filter 把删除标记拆分回目标段并写回 deltalog

- **v2 新增**：[`f28-mix-segment-merge.md`](f28-mix-segment-merge.md) —— Mix 压缩：压力触发、逐行过滤删除与 TTL、按目标大小自动切段的归并

- **v2 新增**：[`f29-clustering-compaction-relayout.md`](f29-clustering-compaction-relayout.md) —— 聚类压缩：C++ kmeans 训练簇心与映射、Go 按簇分桶搬运、高水位刷写重排段

- **v2 新增**：[`f30-compaction-executor-pool.md`](f30-compaction-executor-pool.md) —— Compaction 执行器：任务去重入队、资源记账、池限流执行与排队取消的边界

- **v2 新增**：[`f31-mergesort-linear-merge.md`](f31-mergesort-linear-merge.md) —— 归并排序：每路一候选的小顶堆线性归并、入堆前过滤删除、乱序即报错

- **v2 新增**：[`f32-record-materializer.md`](f32-record-materializer.md) —— 记录物化：构造期判定函数输出、批量重算缺失列、派生 Record 的借用与所有权

- **v2 新增**：[`f33-segment-writer.md`](f33-segment-writer.md) —— 段写出器：写前切段判断、行边界拆批、ID 预算耗尽降级与结果描述组装

- **v2 新增**：[`f34-compaction-trigger.md`](f34-compaction-trigger.md) —— 压缩触发：删除比三判据、段状态过滤、active/idle 时间窗口与排序先行派发

- **v2 新增**：[`f35-sort-compaction.md`](f35-sort-compaction.md) —— 单段重排：Schema 推导排序键、整段稳定排序、时间戳覆盖与行数校验

- **v2 新增**：[`f36-garbage-file-cleanup.md`](f36-garbage-file-cleanup.md) —— 孤儿文件清理：按路径扫描减元数据登记的差集回收，时间容忍、快照保护与 checkpoint 多重设闸

- **v2 新增**：[`f37-manifest-version-consistency.md`](f37-manifest-version-consistency.md) —— 段版本与清单一致性：版本编码进清单路径随视图下发，节点按版本绑定、准入校验与缓存复用

- **v2 新增**：[`f38-pk-index-merge.md`](f38-pk-index-merge.md) —— 主键索引维护：压缩期过滤删除并累积主键统计，加载期从主键列重建 pk2offset 与反向压缩数组

- **v2 新增**：[`f39-lob-overflow.md`](f39-lob-overflow.md) —— 大对象与长文本的溢出：TEXT 值的内联与 LOB 外置，以及压缩时的复用/重写/跳过三档策略

- **v2 新增**：[`f40-schema-bump-compaction.md`](f40-schema-bump-compaction.md) —— Schema 升级兼容：按 FieldID 差出删列/缺列/缺函数，分只升版本、增量补列、整段重写三路

- **v2 新增**：[`f41-querynode-segment-load.md`](f41-querynode-segment-load.md) —— QueryNode 段加载：按清单去重预留资源、段内状态机与失败回滚、视图 Ready 可见性

- **v2 新增**：[`f42-growing-segment-insert.md`](f42-growing-segment-insert.md) —— Growing 段增量写入：追加缓冲、主键映射与删除位图

- **v2 新增**：[`f43-sealed-segment-chunked-load.md`](f43-sealed-segment-chunked-load.md) —— Sealed 段分块加载与冷热分层：按块算、按块取、按块换入

- **v2 新增**：[`f44-text-column-cache.md`](f44-text-column-cache.md) —— TextColumnCache：按路径缓存 LOB reader 加速文本列读取

- **v2 新增**：[`f45-vector-search-dispatch.md`](f45-vector-search-dispatch.md) —— 按段能力选路：封存段三组就绪位图、增长段索引覆盖判定，以及局部 top-k 归并

- **v2 新增**：[`f46-distance-metric-adapt.md`](f46-distance-metric-adapt.md) —— 度量到距离核的映射：三个 Pure 核、AVX2 钩子、大小写无关的度量判定与排序方向

- **v2 新增**：[`f47-scalar-filter-pushdown.md`](f47-scalar-filter-pushdown.md) —— 谓词下推到段扫描：按代价重排、AND 短路、排除位图翻转与空集零距离计算

- **v2 新增**：[`f48-deleted-record-bitmap-filter.md`](f48-deleted-record-bitmap-filter.md) —— 删除位图过滤：跳表记时序、deleted_mask_ 去重、原子快照快路径与被删行跳过

- **v2 新增**：[`f49-concurrent-vector-update.md`](f49-concurrent-vector-update.md) —— 并发向量安全更新：单写只追加、ChunkSnapshot pin 代际、MVCC 边界定可见行

- **v2 新增**：[`f50-search-reduce-merge.md`](f50-search-reduce-merge.md) —— 搜索结果归并：多路游标取全局 TopK、去重补位、分组双路径与字节硬闸

- **v2 新增**：[`f51-query-plan-translate.md`](f51-query-plan-translate.md) —— 查询转译 Plan：SLL/LL 两段解析、名字换列 ID、重写归一化与跨节点复用的 protobuf 计划

- **v2 新增**：[`f52-group-aggregate-query.md`](f52-group-aggregate-query.md) —— 分组与聚合查询：五算子双槽位 avg、可归并局部状态、哈希桶按组相加与输出重组

- **v2 新增**：[`f53-fulltext-phrase-bool.md`](f53-fulltext-phrase-bool.md) —— 全文短语与布尔查询：Tantivy 切词置位、PhraseQuery 位置/slop 校验、位图按位组合与 sealed 段缓存

- **v2 新增**：[`f54-vector-array-query.md`](f54-vector-array-query.md) —— VECTOR_ARRAY 向量数组：行内双偏移分段、embedding-list 模式锁定、逐子段比对与父行映射

- **v2 新增**：[`f55-timestamp-range-prune.md`](f55-timestamp-range-prune.md) —— 时间戳索引：前缀最小值贪心切片、单调边界二分定位未决片、TTL 与可见性共享裁剪

- **v2 新增**：[`f56-knowhere-engine.md`](f56-knowhere-engine.md) —— KnowhereEngine 门面：三种驻留构造、创建期组合校验与类型擦除、配置转换与结果解码

- **v2 新增**：[`f57-growing-vector-index.md`](f57-growing-vector-index.md) —— KnowhereGrowingVectorIndex 的写入推进、冷建与快照发布，以及查询按覆盖边界二选一

- **v2 新增**：[`f58-index-type-spectrum.md`](f58-index-type-spectrum.md) —— Flat、IVF、HNSW 与量化索引的谱系：配方参数、名字到家族再到内核的映射，以及召回与空间的选型代价

- **v2 新增**：[`f59-build-session.md`](f59-build-session.md) —— BuildSession 的一次性状态机、文件批并行读取与缺失前缀推导，以及任务级并发与失败重试的边界

- **v2 新增**：[`f60-kmeans-clustering.md`](f60-kmeans-clustering.md) —— KmeansClustering 的采样预算与两条读取路径、内核 Train/Assign 委托、簇心与映射产物以及倾斜门禁

- **v2 新增**：[`f61-scalar-index-range-equal.md`](f61-scalar-index-range-equal.md) —— Sorted 标量索引的排序数组与反向映射、二分定位与等值/范围窗口、命中过半改读补集与整段跳过

- **v2 新增**：[`f62-inverted-posting-list.md`](f62-inverted-posting-list.md) —— 倒排索引的 Tantivy 词项 posting 与 doc_id 回指、逐词/集合查询阈值切换、null 空文档与取反后有效性掩码

- **v2 新增**：[`f63-skip-index-block-prune.md`](f63-skip-index-block-prune.md) —— SkipIndex 的块级 min/max 与布隆/ngram 粗筛、Precheck 全空短路与 fail open、逐块剪枝与 Sealed 整段跳过

- **v2 新增**：[`f64-index-loader-on-demand.md`](f64-index-loader-on-demand.md) —— IndexLoader 的准备/装载两段式、family 注册表与新旧源分叉、按需换入的缓存预算与失败干净回滚

- **v2 新增**：[`f65-packed-index-load-compat.md`](f65-packed-index-load-compat.md) —— 按存储配置选新旧格式、packed 目录前置与 legacy 逻辑 entry 两路解码、版本/缺省字段的非对称兼容

- **v2 新增**：[`f66-pq-sq-binary-quantization.md`](f66-pq-sq-binary-quantization.md) —— PQ/SQ/二值量化的参数形状、位数区间与 refine 粗排精排取舍

- **v2 新增**：[`f67-sparse-bm25-stats.md`](f67-sparse-bm25-stats.md) —— 稀疏索引与BM25统计字段：文档频率累加、IDF加权与长度归一、段视图同步

- **v2 新增**：[`f68-memory-planner-batching.md`](f68-memory-planner-batching.md) —— 按内存预算切批的 MemoryPlanner：单元排序聚合、加载期开销门禁与预算租约

- **v2 新增**：[`f69-index-config-validation.md`](f69-index-config-validation.md) —— 索引配置 ConfigKnowhere 与参数校验：从 Go 入口到内核 ConfigCheck

- **v2 新增**：[`f70-rootcoord-metadata-steward.md`](f70-rootcoord-metadata-steward.md) —— RootCoord 元数据总管：集合、分区、别名与渠道的权威元数据

- **v2 新增**：[`f71-metatable-etcd-persistence.md`](f71-metatable-etcd-persistence.md) —— MetaTable 元数据表与 etcd 持久化：内存视图是从键值表重建出来的
- **v2 新增**：[`f72-broker-coordinator-proxy.md`](f72-broker-coordinator-proxy.md) —— Broker 协调者中介：跨组件的 RPC 代理
- **v2 新增**：[- **v2 新增**：[`f73-rootcoord-ddl-scheduler.md`](f73-rootcoord-ddl-scheduler.md) —— DDL 任务调度：建删改的串行任务队列
- **v2 新增**：[`f74-rootcoord-timetick-sync.md`](f74-rootcoord-timetick-sync.md) —— 时间戳同步 TimetickSync 与水位推进
- **v2 新增**：[`f75-coordinated-segment-dispatch.md`](f75-coordinated-segment-dispatch.md) —— DataCoord：段、封存与压缩的全局调度
- **v2 新增**：[`f76-query-target-distribution.md`](f76-query-target-distribution.md) —— QueryCoord：目标段与副本分布
- **v2 新增**：[`f77-replica-load-balancing.md`](f77-replica-load-balancing.md) —— ReplicaManager：副本、资源组与节点负载
- **v2 新增**：[`f78-distmanager-node-views.md`](f78-distmanager-node-views.md) —— DistManager：节点视图、渠道与段分布
- **v2 新增**：[`f79-resource-group-isolation.md`](f79-resource-group-isolation.md) —— ResourceGroup：节点池、请求下限与转移关系
- **v2 新增**：[`f80-proxy-gateway-routing.md`](f80-proxy-gateway-routing.md) —— Proxy 网关：准入、元数据缓存与后端路由

## 关键取舍

**源码事实：** `internal/storage/binlog_writer.go`（313 行）定义 `BinlogType` 与 `MagicNumber int32 = 0xfffabc`，`Finish` 按事件循环 `SetOffset`/`Finish`/`Write`；`internal/querynodev2/segments/search_reduce.go`（522 行）的 `getSearchResultDedupKey` 在元素级结果中返回 `elementSearchResultKey{pk, elementIndex}`；`internal/datanode/compactor/l0_compactor.go`（567 行）注释写“batchSize controls the expansion ratio of deltadata in memory”；`internal/rootcoord/broker.go`（243 行）的 `UnwatchChannels` 只有 `TODO: release flowgraph on datanodes.` 与 `return nil`。

**架构推论：**

- 物理格式、压缩、检索、协调、语义五层解耦，让每个层可以独立演进，代价是跨层问题要沿多跳 RPC 追。
- 写入和压缩都把“资源预算”放在显眼位置，说明这套系统把稳定性优先于极限吞吐。
- 检索归并用确定性 tie-break 和去重键保证多路一致性，代价是元素级场景需要额外数组与严格校验。
- DDL 靠广播 + ack + 墓碑获得可恢复性，代价是协调逻辑比单事务 catalog 复杂得多。

而有一处主核明显更强：`engine/db/` 的 WAL、MVCC、catalog 与 `pg_stat_activity` / `EXPLAIN ANALYZE` 形成统一可观测闭环；Milvus 把能力分散在多个组件，单个组件故障时缺少跨组件的全链路解释。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `internal/storage/binlog_writer.go` | `BinlogType` / `baseBinlogWriter` | binlog 类型与事件序列化 |
| `internal/storage/binlog_record_writer.go` | `BinlogRecordWriter` / `SegmentManifestBasePath` | 列组写入与 manifest 提交 |
| `internal/datanode/compactor/l0_compactor.go` | `LevelZeroCompactionTask` | L0 删除重写 |
| `internal/datanode/compactor/compactor.go` | `compactor` | 压缩任务接口 |
| `internal/querynodev2/segments/segment.go` | `Segment` | 查询段包装与检索入口 |
| `internal/querynodev2/segments/search_reduce.go` | `SearchReduce` | 多路 top-k 归并 |
| `internal/rootcoord/broker.go` | `Broker` / `ServerBroker` | 协调层对外调用 |
| `internal/rootcoord/ddl_callbacks.go` | `DDLCallback` | DDL ack 回调注册 |
| `pkg/util/typeutil/schema.go` | `SchemaHelper` / `StorageColumnResolver` | 字段语义与物理列映射 |
| `pkg/util/distance/calc_distance.go` | `CalcFloatDistance` | 批量距离计算 |

## 参考

- [Milvus 源码仓库](https://github.com/milvus-io/milvus)
- [Milvus 架构总览](https://milvus.io/docs/architecture_overview.md)
- [Milvus compaction 文档](https://milvus.io/docs/compaction.md)
- [Milvus 相似度度量文档](https://milvus.io/docs/metric.md)

## 与主核 / AI 的关系

Milvus 与主核（多模态数据库内核 `engine/db/`）在五个核心问题上给出同构答案，但工程形态不同。

**其一，逻辑视图与物理布局分离。** Milvus 的 `SegmentManifestBasePath` 与 manifest 把逻辑段映射到物理文件，主核的 catalog 把 relation 映射到 relfilenode 与 buffer pool 页。

**其二，把小 I/O 合并成大块摊销开销。** binlog 的事件数组、V3 的列组提交对应主核的 WAL 组提交与 buffer pool 批量刷脏。

**其三，候选过滤优于全量扫描。** L0 compactor 用 Bloom Filter 缩小删除目标，主核用索引扫描与 MVCC 可见性缩小堆页访问。

**其四，确定性归并。** `SearchReduce` 用 `ComparePK` 做 tie-break，主核的并行 Merge Append 也依赖稳定排序键；两者都把“结果可复现”当成正确性的一部分。

**其五，元数据变更必须有恢复路径。** DDL 回调先写 tombstone 再删 DataView，主核先提交 catalog 再回收文件；顺序反了就无法区分旧副本。

**而有一处主核明显更强：「全链路可观测性」。** 主核有 `pg_stat_activity.wait_event_type`、`pg_locks`、`EXPLAIN ANALYZE` 与 `pg_stat_progress_vacuum`，能把一次查询或维护任务解释到行与页；Milvus 的对应信息散落在各组件的日志与 OTel span 中，需要跨组件关联才有同等视图。

对 agent 工程的五条启示：其一，把状态变更写成可重放消息，并在崩溃恢复路径里保留墓碑；其二，用逻辑映射函数统一物理路径，避免各模块自行拼接；其三，复用确定性归并和去重键，保证多源结果可复现；其四，用内存预算和上限保护高并发路径；其五，主动补齐跨阶段耗时、等待与过滤统计，让 agent 也能解释自己的每一步。

- **v2 新增**：[`f81-proxy-metacache-consistency.md`](f81-proxy-metacache-consistency.md) —— MetaCache：网关元数据缓存与变更失效
- **v2 新增**：[`f82-view-preparation-retry-backoff.md`](f82-view-preparation-retry-backoff.md) —— 加载准备失败：分片退避与失败原因缓存
- **v2 新增**：[`f83-etcd-session-node-discovery.md`](f83-etcd-session-node-discovery.md) —— 节点发现：etcd Session 租约、心跳与协调者视图
- **v2 新增**：[84-msgstream-batch-transfer-dispatch.md](f84-msgstream-batch-transfer-dispatch.md) —— MsgStream：批量收发、分桶与确认边界
- **v2 新增**：[`f85-dml-wire-dispatch-and-delete-visibility.md`](f85-dml-wire-dispatch-and-delete-visibility.md) —— 插入、删除与 Upsert：线格式、分派和那条删除轨迹
- **v2 新增**：[`f86-timetick-ack-boundary-visibility.md`](f86-timetick-ack-boundary-visibility.md) —— TimeTick、已确认边界与查询可见性
- **v2 新增**：[`f87-flush-message-growing-segment.md`](f87-flush-message-growing-segment.md) —— Flush 消息触发的段封存刷盘
- **v2 新增**：[`f88-data-node-replay-checkpoint.md`](f88-data-node-replay-checkpoint.md) —— 消费者位点与重放恢复
- **v2 新增**：[`f89-schema-change-version-alignment.md`](f89-schema-change-version-alignment.md) —— Schema 变更消息与版本对齐
- **v2 新增**：[`f90-proxy-channel-blacklist-retry.md`](f90-proxy-channel-blacklist-retry.md) —— Proxy 渠道黑名单：失败节点的渠道级剔除与重试
- **v2 新增**：[`f91-mvcc-visibility-watermark-read.md`](f91-mvcc-visibility-watermark-read.md) —— 可见性前沿与固定水位读：两套时间刻度的前后分界
- **v2 新增**：[`f92-insert-write-trajectory-batch-flush.md`](f92-insert-write-trajectory-batch-flush.md) —— 插入双入口到统一落盘：小包成批、大包分包的写入轨迹
- **v2 新增**：[`f93-end-to-end-trace-propagation.md`](f93-end-to-end-trace-propagation.md) —— 端到端追踪：写入、压缩、查询各自的上下文边界

---
project: chroma
page_type: overview
display_name: Chroma
repo: https://github.com/chroma-core/chroma
license: Apache-2.0
language: Rust
stars: 29731
stars_as_of: 2026-11-23
refs:
  - path: rust/worker/src/server.rs
    symbols: [WorkerServer]
  - path: rust/wal3/src/writer.rs
    symbols: [LogWriter]
  - path: rust/index/src/hnsw.rs
    symbols: [HnswIndex]
  - path: rust/segment/src/blockfile_metadata.rs
    symbols: [MetadataSegmentWriter]
  - path: rust/types/src/collection.rs
    symbols: [Collection]
  - path: chromadb/api/client.py
    symbols: [Client]
---
## 一句话职责

开源向量数据库：以 Rust worker 执行算子图、WAL3 对象存储日志、HNSW/SPANN 索引与 Python `chromadb` 客户端构成混合架构。

## 机制是什么

**Chroma 的核心不是单一存储引擎，而是「分层装配」。** 一次写入从 Python `Client` 出发，经 Rust Frontend 的 v2 REST 路由鉴权、计量与配额，落到 Worker 的 gRPC 算子图；日志先写入对象存储上的 WAL3 fragment，再由 worker 应用到 segment（metadata / record / embedding），后台 compactor 把日志与 segment 合并成 HNSW/SPANN 索引。

**第一个独有面是 WAL3。** 它不是本地 append-only 文件，而是 S3 上的不可变 parquet fragment + manifest；`LogWriter` 用 `EpochWriter` 表达写入世代，用 `write_quorum` 做多副本仲裁，用三阶段 `GarbageCollector` 回收旧 fragment。日志的「已提交位置」以 manifest 为准，而非文件偏移。

**第二个独有面是算子图驱动的 worker。** `WorkerServer` 持有 dispatcher、log、sysdb、blockfile/hnsw/spann 三类 provider；检索按数据状态分路到 `knn_hnsw`（已成索引）、`knn_log`（仅日志）、`knn_merge`（两者合并），写入则走 `apply_log_to_segment_writer`。分路本身就是「索引滞后于日志」这一事实的显式建模。

**第三个独有面是 embedding function 注册协议。** `EmbeddingFunction` 是一个 `Protocol[D]`，配合全局 `known_embedding_functions` 注册表与 `build_from_config`，让嵌入模型成为可序列化进集合配置的可插拔组件。

## 怎么实现的

本文按 5 个机制域、共 10 篇机制页组织：**A 服务与 API（2 篇）**、**B WAL3 写前日志（2 篇）**、**C 向量索引（2 篇）**、**D Segment 与数据模型（2 篇）**、**E Python 客户端（2 篇）**。

**A 组讲「服务入口」。** Worker 篇讲 `query_service_entrypoint` 从 `CONFIG_PATH` 加载配置、`WorkerServer::try_from_config` 装配 dispatcher/log/provider、`run` 用 tonic 注册 `QueryExecutorServer` 并以 `is_ready()` 驱动健康检查。Frontend 篇讲 `FrontendServer::run` 用 axum 组路由、`/api/v2/...` 层级映射到 tenant/database/collection、`Scorecard` 与 `AdmissionControlledService` 做准入和熔断。

**B 组讲「日志」。** WAL3 日志篇讲 `LogWriter` 的 epoch + `handle_errors_and_contention` 争用重试、`append_many_with_options` 的 pin 语义、`LogReader::scan_from_manifest` 与 `Limits` 的短读裁剪。GC 篇讲三阶段 `garbage_collect_phase0/1/3`、`write_quorum` 的两阶段仲裁、`CursorStore` 与 `INTRINSIC_CURSOR`。

**C 组讲「索引」。** HNSW 篇讲 `HnswIndexConfig` 的 `DEFAULT_MAX_ELEMENTS=100` 取舍、`parse_persisted_hnsw_dim` 从 hnswlib 头部反推维度、`HnswIndexProvider` 按集合缓存与 `fork`。SPANN 篇讲 `GarbageCollectionContext` 双上下文、`SpannProvider` 如何把 HNSW provider 与 blockfile provider 组合起来。

**D 组讲「数据与模型」。** Segment 篇讲 `MetadataSegmentWriter`/`RecordSegmentWriter` 的分片并发写入与 `commit` 返回 flusher。模型篇讲 `CollectionUuid`/`Collection` 字段、`CollectionConfiguration` 到内部配置的 HNSW/SPANN 路由。

**E 组讲「客户端」。** Python 客户端篇讲 `Client` 门面、`SharedSystemClient` 引用计数与 `close()` 的 SQLite 锁规避。Embedding 篇讲 `EmbeddingFunction` 协议、`register_embedding_function` 装饰器与 `config_to_embedding_function` 反序列化。

**盘点范围**：仓内 1173 个代码文件、约 44.7 万行（`rust/` 927 文件；`rust/worker` 4.5 万行、`rust/wal3` 3.55 万行、`rust/types` 3.51 万行、`rust/index` 3.08 万行、`rust/segment` 2.4 万行；`chromadb/api` 1.6 万行）。

- **v2 新增**：[`f01-frontend-http.md`](f01-frontend-http.md) —— v2 路由表、心跳响应体与「四层 layer 里没有一层是鉴权」的分层真相
- **v2 新增**：[`f02-service-frontend.md`](f02-service-frontend.md) —— 门面把读写请求翻译成发往 Executor、SysDb、Log 的 gRPC 调用，OCC 位点与跨分片扇出都在这一层收敛
- **v2 新增**：[`f03-worker-query.md`](f03-worker-query.md) —— worker 的 QueryExecutor 入口把 plan 拆成过滤、近邻、投影与排序编排任务，用 buffered(32) 并发执行
- **v2 新增**：[`f04-logservice-pushpull.md`](f04-logservice-pushpull.md) —— PushLogs/PullLogs 的 gRPC 契约、位点游标、条件写冲突判定与 PullLogs 的满批严格校验
- **v2 新增**：[`f05-occ-conditional-write.md`](f05-occ-conditional-write.md) —— OccReadToken 快照锚点与 read_ids 读集如何翻译成 PushLogsCondition，在已提交日志与在途 append 上双向拦截并发覆盖
- **v2 新增**：[`f06-quota-metering.md`](f06-quota-metering.md) —— Quota 借用视图在执行前挡下超限请求，Metering 线程本地上下文在执行中记账并提交 MeterEvent
- **v2 新增**：[`f07-tenant-database-identity.md`](f07-tenant-database-identity.md) —— 路径裸字符串逐层升级为 AuthzResource 与身份响应，validate_name 只在建库生效，跨租户由 validate_collection_scope 以 NotFound 拒绝

- **v2 新增**：[`f11-manifest-snapshot-pointer.md`](f11-manifest-snapshot-pointer.md) —— Manifest 用 fragments 加 SnapshotPointer 覆盖全日志位点，读方只加载一次清单就能定位任意片段，无需遍历对象存储

- **v2 新增**：[`f12-fragment-seqno.md`](f12-fragment-seqno.md) —— Fragment 的 SeqNo 与 Uuid 两条编号路径、占号与位点校验如何保证写入顺序等于编号顺序

- **v2 新增**：[`f13-logreader-scan-from-manifest.md`](f13-logreader-scan-from-manifest.md) —— scan_from_manifest 在内存里按位点筛片段、Limits 三维截断、scan_with_cache 按需展开快照树实现续读

- **v2 新增**：[`f08-attached-function.md`](f08-attached-function.md) —— 挂载函数：AttachFunctionRequest 与后端编排的位点推进
- **v2 新增**：[`f09-read-request-dispatch.md`](f09-read-request-dispatch.md) —— Count/Get/Search 三条读路径在 handler 处静态分派，各自走向不同 plan 与编排器，Count 最短
- **v2 新增**：[`f10-fork-collection.md`](f10-fork-collection.md) —— 集合分叉：目标 UUID 在重试单元外生成，wal3 复制未压缩日志尾部后由两个减一位点让 sysdb 建出独立新集合

- **v2 新增**：[`f14-writer-batch.md`](f14-writer-batch.md) —— Writer 经 LogWriter 三层门面把 append 包装成 AppendWork，BatchManager 用字节/时间/pin 闸门攒批，一次上传 parquet 并发布清单后逐个回送位点

- **v2 新增**：[`f15-cursor-intrinsic.md`](f15-cursor-intrinsic.md) —— CursorName 把消费方命名成 cursor/{name}.json，CursorStore 用 ETag 乐观并发读写位点，INTRINSIC_CURSOR 是内建 compaction 游标，S3 存文件、复制模式存 Spanner 列并参与 GC 下界计算

- **v2 新增**：[`f16-write-quorum.md`](f16-write-quorum.md) —— write_quorum 两阶段等待法定成功数，超时取消慢副本；ReplicatedFragmentUploader 校验各副本 path/setsum/bytes 一致且达法定数才返回成功，坏副本靠统计掩码与 decimation 自动进出写集合

- **v2 新增**：[`f17-wal3-garbage-collector.md`](f17-wal3-garbage-collector.md) —— GarbageCollector 四阶段回收：游标最小值圈定可删片段，Garbage 计划落盘 gc/GARBAGE，GarbageCollectionState 令牌绑定 ETag，phase 3 校验世代后按批删除，UUID 孤儿靠宽限期保护

- **v2 新增**：[`f18-exponential-backoff.md`](f18-exponential-backoff.md) —— 退避窗口按 elapsed × 吞吐/余量 × 随机比率计算，用吞吐余量补偿停机损失；next_capped 封顶复制写入，GC 删除另设 600 秒双上限，随机采样打散重试时刻防风暴

- **v2 新增**：[`f19-snapshot-cache.md`](f19-snapshot-cache.md) —— SnapshotCache 把指针映射到展开后的快照，读路径与 GC 共享缓存；缓存错误降级为未命中，快照不可变免失效，热读跳过对象存储 GET 与 JSON 解析

- **v2 新增**：[`f20-factory-interfaces.md`](f20-factory-interfaces.md) —— 工厂接口把片段与清单装配成 Publisher/Consumer/Uploader，S3 与复制实现可互换，测试靠包装器注入故障

- **v2 新增**：[`f21-s3-fragment-transfer.md`](f21-s3-fragment-transfer.md) —— 片段经 IfNotExist 上传到唯一路径、puller 按绝对位点解析、ManifestReader 强一致读清单并借缓存展开快照

- **v2 新增**：[`f22-replicated-fragment-manager.md`](f22-replicated-fragment-manager.md) —— 复制工厂装配仲裁写与读修复，write_quorum 校验三元组一致后才由 Spanner 登记成功区域

- **v2 新增**：[`f23-segment-types.md`](f23-segment-types.md) —— 三类 Segment 按用途分存：record/metadata/vector 的枚举分派、文件族与读写依赖边，只查元数据碰不到向量段

- **v2 新增**：[`f24-record-segment-flusher.md`](f24-record-segment-flusher.md) —— commit(self) 消费 writer、take() 转移 blockfile 所有权，flusher 不可变刷盘返回五个逻辑键路径，封段因此可被任意多读者无锁并发读

- **v2 新增**：[`f25-metadata-segment-writer.md`](f25-metadata-segment-writer.md) —— 元数据按值类型分四棵倒排索引，set/delete 在内存位图累积，更新拆成删旧值与写新值，schema 决定哪些 key 建索引

- **v2 新增**：[`f26-arrow-blockfile.md`](f26-arrow-blockfile.md) —— Arrow 列式 Blockfile：段底层的三列 RecordBatch、按列扫描与缓存下沉路径

- **v2 新增**：[`f27-ordered-blockfile-writer.md`](f27-ordered-blockfile-writer.md) —— OrderedBlockfileWriter 有序块写入：靠块栈与单向游标维持块间键序

- **v2 新增**：[`f28-blockfile-provider.md`](f28-blockfile-provider.md) —— BlockfileProvider 统一入口：枚举分派本地与 Arrow 两种读取器
- **v2 新增**：[`f29-version-file-lineage.md`](f29-version-file-lineage.md) —— VersionFile 版本文件与谱系：每版自包含文件清单 + 独立 lineage 谱系，GC 靠引用计数算出无人引用的文件
- **v2 新增**：[`f30-bloom-filter-manager.md`](f30-bloom-filter-manager.md) —— BloomFilterManager 布隆预检：缓存优先、阈值摊薄成本，contains=false 的 key 连 blockfile 都不读
- **v2 新增**：[`f31-local-segment-manager.md`](f31-local-segment-manager.md) —— LocalSegmentManager 本地段管理：索引池+16分区弱引用、删除要 sysdb 双检查授权、单机不碰对象存储

- **v2 新增**：[`f32-distributed-hnsw-writer.md`](f32-distributed-hnsw-writer.md) —— DistributedHNSWSegmentWriter 用 fork/create 建图、add/delete 改图、flush 四文件落盘，多 worker 靠不可变文件并行读

- **v2 新增**：[`f33-segment-uuid-shard-routing.md`](f33-segment-uuid-shard-routing.md) —— SegmentUuid 定段身份与文件路径，集合ID:shard下标 经 rendezvous hashing 定 worker，扩容只迁哈希落点变化的 key

- **v2 新增**：[`f34-hnsw-index-config-params.md`](f34-hnsw-index-config-params.md) —— 两个同名 HnswIndexConfig 的分层、默认值与 legacy 回退；m/ef_construction 建图期烘死、ef_search 加载期可调

- **v2 新增**：[`f35-hnsw-provider-build-load.md`](f35-hnsw-provider-build-load.md) —— HnswIndexProvider 以集合级缓存 + 四文件装配统一 create/fork/open 三条入口，建图与加载不阻塞查询线程

- **v2 新增**：[`f36-default-max-elements-direct.md`](f36-default-max-elements-direct.md) —— 澄清 DEFAULT_MAX_ELEMENTS=100 是初始容量而非不建图开关；小图暴力回退要「删除比例>0.2 且实际元素<100」双条件

- **v2 新增**：[`f37-distributed-hnsw-shard-merge.md`](f37-distributed-hnsw-shard-merge.md) —— 前端按 num_shards 扇出，worker 片内归并日志/图候选，前端再按距离跨片排序去重截断到全局 top-k

- **v2 新增**：[`f38-spann-posting-list.md`](f38-spann-posting-list.md) —— SPANN 只把分区中心放进 HNSW、向量留在以 head_id 为键的 PostingList；写入「先 posting 后图」、删时「先图后 posting」，读侧按 nprobe 开簇并按版本过滤去重

- **v2 新增**：[`f39-quantized-spann-center-search.md`](f39-quantized-spann-center-search.md) —— QuantizedSpann 用随机旋转 + 4 比特码压缩簇内向量，写入/读取各走一个中心图，收尾查量化中心漂移；查询先旋转再搜簇，簇内用 RaBitQ 码粗排并精确匹配版本

- **v2 新增**：[`f40-single-vs-multi-bit-quantization.md`](f40-single-vs-multi-bit-quantization.md) —— 单比特存残差符号位（16B 头含 signed_sum、Hamming 位运算打分），四比特存八档网格码（12B 头、射线搜索、解包点积），两者共用 rabitq_distance_* 距离还原；位数是空间与召回最直接的旋钮

- **v2 新增**：[`f41-spann-fast-writer.md`](f41-spann-fast-writer.md) —— FastSpannIndexWriter 把中心与 posting list 暂存在 DashMap，add 只改内存，commit 一次性顺序写 blockfile；RNG 剪枝将一条向量限写到最多 8 个中心

- **v2 新增**：[`f42-sparse-index-writer.md`](f42-sparse-index-writer.md) —— SparseIndexWriter 把稀疏向量按维度攒进两层 delta，commit 写 offset-value 与 max 两个 blockfile；查询只为零非维度建游标并用块上界跳过不可能进前 k 的文档

- **v2 新增**：[`f43-maxscore-sparse-pruning.md`](f43-maxscore-sparse-pruning.md) —— MaxScore 按 4096 文档窗口重算每维块上界，前缀和把词切为 essential/non-essential，用位图累计候选并按剩余预算 filter_competitive 剪掉进不了前 k 的文档

- **v2 新增**：[`f44-fulltext-bitmap-tokenizer.md`](f44-fulltext-bitmap-tokenizer.md) —— WordAnalyzer 把文本切成哈希桶、trigram 与相邻转移，FullTextBitmapWriter 攒三张 delta 写进 u32→RoaringBitmap blockfile，查询按词集合做位图交并、与向量检索完全分路

- **v2 新增**：[`f45-distance-function-simd-dispatch.md`](f45-distance-function-simd-dispatch.md) —— DistanceFunction 三变体把 L2/余弦/内积统一成一个入口，按编译期 cfg 加运行期检测分派到 AVX-512/AVX/SSE/NEON 内核；归一化前置让余弦与内积共用同一段累加，跨内核结果数学相同而末位可差

- **v2 新增**：[`f46-knn-orchestrator-parallel-branches.md`](f46-knn-orchestrator-parallel-branches.md) —— 过滤先行产出共享的 KnnFilterOutput，每个目标向量 clone 一份起独立 KnnOrchestrator（日志+段两路搜索、第二次 push 才归并），外层 buffered(32) 并发执行，最终由 RankOrchestrator 融合
- **v2 新增**：[`f47-filter-orchestrator.md`](f47-filter-orchestrator.md) —— where 条件先在日志域与已压缩段域各算一次得到 SignedRoaringBitmap 掩码，clone 给每条 Knn 分支；日志侧挡在最大堆外、段侧拆成 allowed/disallowed 约束游走，从而在搜索之前就排除不合格记录
- **v2 新增**：[`f48-knn-three-way-merge.md`](f48-knn-three-way-merge.md) —— 段内 HNSW 与未合拢日志各搜一路 top-k，第二次 push 触发 KnnMerge，Reverse 适配后由 Merge 用 BinaryHeap 按距离归并、offset_id 去重、截断到 k，让刚写入未合拢的数据也能立刻被查到
- **v2 新增**：[`f49-log-fetch-orchestrator.md`](f49-log-fetch-orchestrator.md) —— 以 collection.log_position 为起点按位点批量拉未合拢日志（gRPC 或 parquet fragment 两种取法），切分并发物化后用 pulled_log_offset 记进度，三态响应区分成功/位点修复/函数回填，查询时效性靠拉取进度而非段更新
- **v2 新增**：[`f50-rank-group-by.md`](f50-rank-group-by.md) —— RankExpr 表达式树按 DFS 消费多路结果，RankDomain 的 support/default 决定缺席文档补位还是被过滤，RankedGroupBy 按元数据分组各取 MinK/MaxK 再摊平重排，每组条数可不一致
- **v2 新增**：[`f51-idf-weighting.md`](f51-idf-weighting.md) —— Idf 算子在查询侧按 ln((n−n_t+0.5)/(n_t+0.5)+1) 加权，两个 reader 并行取 n 与 n_t、日志增删改修正计数，clamp 防稀疏索引高估，scaled_query 把常见词压下去
- **v2 新增**：[`f52-count-records.md`](f52-count-records.md) —— CountOrchestrator 按 ReadLevel 三档决定是否拉日志，CountRecordsOperator 用段基数加三张 HashSet 的对账净值算 count，段未初始化回退纯日志，全程不碰向量与排序
- **v2 新增**：[`f53-get-orchestrator.md`](f53-get-orchestrator.md) —— GetOrchestrator 并行预取两段与拉日志，经分片过滤、Filter、Limit 后由 Projection 按三个布尔开关逐字段装配，日志命中走 hydrate、段命中走 reader，未请求字段留空而非丢记录
- **v2 新增**：[`f54-prefetch-segment.md`](f54-prefetch-segment.md) —— PrefetchSegment 在 initial_tasks 阶段按段清单并发预热 blockfile，只支持四类 blockfile 段、按分片号收敛范围，用脱离主链的 span 把远程 I/O 挪出查询关键路径
- **v2 新增**：[`f55-fetch-log-materialize.md`](f55-fetch-log-materialize.md) —— FetchLog 走 gRPC 或 parquet fragment 两路按位点拉回连续日志，MaterializeLogs 按分片把同一 id 的多次操作折叠成带 MaterializedLogOperation 状态的记录，原始日志由此变成可查询形态
- **v2 新增**：[`f56-apply-logs-orchestrator.md`](f56-apply-logs-orchestrator.md) —— ApplyLogsOrchestrator 按段 scope 并发派 apply 任务、用段 uuid 计数表推进 apply→commit→flush，只写新段文件、旧段留作失败回滚
- **v2 新增**：[`f57-tenant-database-collection.md`](f57-tenant-database-collection.md) —— 租户/库/集合三级映射到 tenants/databases/collections 三张表，外键级联加显式删库保证层级一致，Spanner 版冗余层级路径换一次读
- **v2 新增**：[`f58-collection-segment-uuid.md`](f58-collection-segment-uuid.md) —— CollectionUuid/SegmentUuid 是跨目录、日志前缀、段对象、版本文件的稳定身份，引用一律按 uuid，改名与分叉不碰已有引用

- **v2 新增**：[`f59-schema-collection-configuration.md`](f59-schema-collection-configuration.md) —— Schema 按值类型定义索引与字段类型、CollectionConfiguration 定义距离配置，建集合时一并写入目录

- **v2 新增**：[`f60-metadata-value-types.md`](f60-metadata-value-types.md) —— MetadataValue 九个变体与类型标签，写入按变体分列、过滤按类型比较；数字写成字符串会落错列而查不到

- **v2 新增**：[`f61-data-record.md`](f61-data-record.md) —— DataRecord 四字段的合拢、Arrow 四列拆分与按下标拼回，记录段的基本单位

- **v2 新增**：[`f62-operation-record.md`](f62-operation-record.md) —— 五种 OperationRecord 操作如何折叠成四种物化状态，删除只删键不读向量

- **v2 新增**：[`f63-sqlite-sysdb.md`](f63-sqlite-sysdb.md) —— 单机版目录把租户/数据库/集合/段存进本地 SQLite，编号迁移管表演进且明确标注能力边界

- **v2 新增**：[`f64-shard-collection-segments.md`](f64-shard-collection-segments.md) —— 三段快照绑定局部分片路径数组，查集合先问目录再按 scope 与 shard_index 选段

- **v2 新增**：[`f65-conditional-transaction.md`](f65-conditional-transaction.md) —— 条件事务把读立刻执行并钉住 OCC 令牌，写本地缓冲后整批条件提交；读后写被禁止，run 用新事务重跑冲突回调

- **v2 新增**：[`f66-fork-lineage.md`](f66-fork-lineage.md) —— Fork 让新集合共享源集合的不可变段文件而非复制数据，谱系文件记录分叉边，目录与 GC 沿谱系判断引用后才允许硬删

- **v2 新增**：[`f67-indexing-status-feedback.md`](f67-indexing-status-feedback.md) —— 索引状态用 log_position 与侦察上界之差量化已索引/未索引操作数，进度 0 只说明索引落后、查询靠扫描兜底仍可见

- **v2 新增**：[`f68-persistent-client-local.md`](f68-persistent-client-local.md) —— PersistentClient 只改写 settings、由 SharedSystemClient 以目录为标识装配进程内 System，instance(ServerAPI) 解析出 RustBindingsAPI，与远程共用同一 Collection 门面

- **v2 新增**：[`f69-http-client-remote.md`](f69-http-client-remote.md) —— HttpClient 把门面调用翻译成 HTTP：resolve_url 拼基址、orjson 序列化、httpx 连接池、error_types 还原异常，网络细节封在可替换后端内

- **v2 新增**：[`f70-async-client-asyncio.md`](f70-async-client-asyncio.md) —— AsyncClient 的 await 贯穿工厂、门面到会话，按事件循环缓存 httpx.AsyncClient 使多条查询并发等待，校验仍同步、能力不扩张

## 关键取舍

**源码事实：** `rust/wal3/src/writer.rs`（2085 行）第 32-35 行注释「An epoch goes unused→used→discarded」；第 13 行 `DEFAULT_MAX_ELEMENTS = 100`（rust/index/src/hnsw.rs），注释解释小容量是为了减少 S3 拉取字节数、把搬移代价留给后台 compaction；`rust/worker/src/server.rs`（1490 行）第 258 行 `fn is_ready(&self) -> bool { self.log.is_ready() }`；`rust/types/src/collection.rs` 第 101-139 行 `Collection` 有 9 个 `#[serde(skip)]` 运行期字段；`chromadb/api/shared_system_client.py` 第 114 行 `_release_system` 在最后一个引用时 `system.stop()`。

**架构推论：** 「对象存储优先」是贯穿全仓的主线：索引容量、WAL 形态、GC 协议都围绕 S3 的延迟与一致性设计。

**架构推论：** 「装配层与执行层分离」让 worker/frontend 只管生命周期与策略，算子与索引可独立演进。

**架构推论：** 「强类型 + 显式配置路由」把集合身份、HNSW/SPANN 互斥、对外/内部配置转换都做成编译期或校验期约束。

**而有一处主核明显更强：运行期状态可查询。** PG 有 `pg_stat_activity.wait_event_type`、`pg_index.indisvalid`、`pg_settings.source`、`EXPLAIN ANALYZE`，能回答「在等什么、索引是否可用、配置来自哪里、这次查询走了什么」；Chroma 的对应信息散落在源码注释与 OTel 指标里，没有统一的系统视图。

对 agent 工程的五条启示：其一，**存储层级决定索引默认参数**；其二，**日志失败要三态分类**；其三，**破坏性维护要 token 授权与宽限期**；其四，**插件注册表要可查询可隔离**；其五，**运行期状态要有统一视图**，否则 agent 无法自主诊断。

- **v2 新增**：[`f71-collection-sync-api.md`](f71-collection-sync-api.md) —— Collection 同步门面：add/get/query/update/upsert/delete 只转发，校验与嵌入收在 CollectionCommon，非法参数在发请求前拦下

- **v2 新增**：[`f72-async-collection-api.md`](f72-async-collection-api.md) —— AsyncCollection：准备/校验/嵌入/转换仍同步，只在 _client 后端调用处 await，并发由调用方 gather 组织

- **v2 新增**：[`f73-embedding-function-protocol.md`](f73-embedding-function-protocol.md) —— EmbeddingFunction 协议：__init_subclass__ 自动包装 __call__ 做规范化与校验，name + get_config 进注册表按名重建，embed_query 默认可被非对称模型覆盖

- **v2 新增**：[`f74-default-embedding-function.md`](f74-default-embedding-function.md) —— DefaultEmbeddingFunction 默认模型：壳类延迟导入 ONNXMiniLM_L6_V2，首次调用才下载校验解压六个 ONNX 文件，按 32 条分批、每条 ≤256 token，掩码均值池化后 L2 归一化

- **v2 新增**：[`f75-external-embedding-function-family.md`](f75-external-embedding-function-family.md) —— 外部厂商 EmbeddingFunction 家族：同一协议下 OpenAI/Cohere/Jina 等各自封装 SDK 或 httpx，配置只存环境变量名与模型参数，不存 api_key
- **v2 新增**：[`f76-bm25-sparse-embedding.md`](f76-bm25-sparse-embedding.md) —— BM25 稀疏嵌入：Bm25EmbeddingFunction 委托 fastembed 的 Bm25 编码，经 normalize_sparse_vector 规整为升序 indices/values 并列表，集合层按 schema 稀疏字段自动调用与回填
- **v2 新增**：[`f77-rust-bindings-client.md`](f77-rust-bindings-client.md) —— Rust 绑定客户端：RustBindingsAPI 实现 ServerAPI，按文件句柄上限算 hnsw_cache_size，把参数转成字符串/JSON 后直调进程内 Bindings（fork/search/条件事务等抛 NotImplementedError）
- **v2 新增**：[`f78-rust-chroma-client.md`](f78-rust-chroma-client.md) —— Rust chroma 客户端：ChromaCollection 以 Arc 共享模型、modify 先 PUT 后换 Arc；add/upsert/update 写前可本地嵌入，自带 BM25 稀疏与 Ollama/Chroma Cloud 嵌入实现，全部操作异步走 reqwest
- **v2 新增**：[`f79-compaction-scheduler-policy.md`](f79-compaction-scheduler-policy.md) —— Compaction Scheduler 调度策略：日志服务报“有新数据”作候选，禁用名单、进行中表、分派与失败上限过滤后，按剩余容量先放 one-off 再交 SchedulerPolicy 选前 N 个，入队即登记 in_progress_jobs 占位
- **v2 新增**：[`f80-compact-orchestrator-execution.md`](f80-compact-orchestrator-execution.md) —— CompactOrchestrator 执行编排：compact() 经 CompactionContext 串起 run_get_logs→run_apply_logs→run_register，偏移修复与函数回填是正常返回，apply/commit/flush 三 writer 并行，注册先 SysDB 后日志位点并带版本校验
- **v2 新增**：[`f81-local-compaction-manager.md`](f81-local-compaction-manager.md) —— LocalCompactionManager 本地合拢：本地执行器 try_backfill_collection 与 SQLite 日志 push_logs 请求 BackfillMessage / PurgeLogsMessage，按两段水位较小值拉日志、掩码双写 SQLite 元数据与 HNSW，截断前取双段持久水位并验证检查点
- **v2 新增**：[`f82-gc-orchestrator-version-reclaim.md`](f82-gc-orchestrator-version-reclaim.md) —— GarbageCollectorOrchestrator 版本回收：先构建版本图、核对保留约束标删；多集合并发列文件，Keep 加一、Delete 补零后删除零引用，等待日志/文件双回执再逆拓扑硬删目录
- **v2 新增**：[`f83-version-graph-lineage-build.md`](f83-version-graph-lineage-build.md) —— VersionGraph 构建与 lineage 追溯：当前与邻接集合版本文件经 SysDB 批量定位后读入，用历史补 Alive、谱系补 Deleted 占位、加相邻边与分叉边并校验连通性，供版本保留及路径检查
- **v2 新增**：[`f84-compute-unused-files-diff.md`](f84-compute-unused-files-diff.md) —— ComputeUnusedFiles 未用文件计算：校验版本历史与最小保留数，对相邻版本展开稀疏索引根的块并作差，旧 HNSW/USearch 和 Bloom filter 分类型归类到两个输出向量，不直接执行存储删除
- **v2 新增**：[`f85-truncate-dirty-log-gc.md`](f85-truncate-dirty-log-gc.md) —— TruncateDirtyLog：仅按当前成员及游标做旧调度日志的 WAL3 三阶段回收，先持久更新清单再删段；区分跳过与部分失败
- **v2 新增**：[`f86-storage-s3-object-backends.md`](f86-storage-s3-object-backends.md) —— Storage 与 S3Storage：枚举门面统一调用但不抹平后端条件写与流能力；Key、桶与分片边界，ObjectStorage 为 GCS 适配
- **v2 新增**：[`f87-admissioncontrolleds3.md`](f87-admissioncontrolleds3.md) —— AdmissionControlledS3Storage：存储入口的计数槽并发许可与普通读合并，优先级升级、取消、强一致与多段写的真实边界
- **v2 新增**：[`f88-foyer-cache-layer.md`](f88-foyer-cache-layer.md) —— Foyer 缓存层：CacheConfig 四变体的工厂分派，内存与混合缓存的真实参数、加权单位与命中计数
- **v2 新增**：[`f89-local-sqlite-log.md`](f89-local-sqlite-log.md) —— LocalStorage 与 SqliteLog：本地文件存储与 SQLite 日志表实现、能力矩阵与分布式能力缺口

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `rust/worker/src/server.rs` | `WorkerServer` | gRPC 查询服务与依赖装配 |
| `rust/frontend/src/server.rs` | `FrontendServer` | v2 REST 路由与策略层 |
| `rust/wal3/src/writer.rs` | `LogWriter` | 对象存储日志追加写 |
| `rust/wal3/src/gc.rs` | `GarbageCollector` | 三阶段垃圾回收 |
| `rust/index/src/hnsw.rs` | `HnswIndex` | HNSW 薄封装 |
| `rust/index/src/spann/types.rs` | `SpannIndexWriter` | SPANN 分区索引写入 |
| `rust/segment/src/blockfile_metadata.rs` | `MetadataSegmentWriter` | 元数据 segment 写入 |
| `rust/types/src/collection.rs` | `Collection` | 集合与运行元数据结构 |
| `chromadb/api/client.py` | `Client` | Python 客户端门面 |
| `chromadb/utils/embedding_functions/__init__.py` | `known_embedding_functions` | 嵌入函数注册表 |

## 参考

- [Chroma 源码仓库](https://github.com/chroma-core/chroma)
- [Chroma 官方文档](https://docs.trychroma.com/)
- [HNSW 论文（arXiv:1603.09320）](https://arxiv.org/abs/1603.09320)
- [PostgreSQL 系统视图文档](https://www.postgresql.org/docs/current/views.html)

## 与主核 / AI 的关系

Chroma 与主核（多模态数据库内核 `engine/db/`）在「日志、索引、segment、目录层级」四个问题上同构，但取向不同：主核以 WAL + buffer pool + catalog 的统一事务为核心，Chroma 以对象存储上的不可变日志与可组合索引为核心。

**其一，WAL3 vs 主核 WAL。** `LogWriter` 的 epoch 与 manifest CAS 对应主核的 LSN 与 checkpoint；前者把提交点放在对象存储元数据，后者放在共享内存与 control file。

**其二，HNSW/SPANN vs 主核向量索引。** `HnswIndexProvider` 按 MB 缓存整索引，`SpannIndexWriter` 用 versions_map 协调质心与 posting list；主核 `engine/db/index/` 以页为单位纳入 buffer pool 与锁管理。

**其三，segment 写入 vs 多模态算子。** `MetadataSegmentWriter` / `RecordSegmentWriter` 的分片并发对应主核对不同模态分别实现、但统一 SPI 入口。

**其四，集合层级 vs catalog。** tenant/database/collection 的 newtype 层级对应主核 catalog 的数据库/schema/表，但 Chroma 缺少系统目录级依赖追踪。

**其五，插件注册 vs 扩展机制。** `known_embedding_functions` 对应 PG 的 `pg_extension`，后者可 SQL 查询与 schema 隔离。

**而有一处主核明显更强：`EXPLAIN ANALYZE` 与系统目录带来的执行透明度。** Chroma 的算子图在 docstring 里画得很清楚，但运行期没有等价的「这次查询走了哪些分支、各花多久、索引是否最新」的可查询接口。

对 agent 工程的整体启示：其一，**把基础设施选择（对象存储）反映到所有层的默认参数**；其二，**运行期失败要三态化**；其三，**多组件更新要有显式编排协议**；其四，**插件与配置要可发现可校验**；其五，**为自动运维预留可查询状态视图**。

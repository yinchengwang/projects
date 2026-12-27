---
project: quickwit
page_type: overview
display_name: Quickwit
repo: https://github.com/quickwit-oss/quickwit
license: Apache-2.0
language: Rust
stars: 11811
stars_as_of: 2026-11-23
refs:
  - path: quickwit/quickwit-metastore/src/split_metadata.rs
    symbols: [SplitMetadata, SplitState]
  - path: quickwit/quickwit-indexing/src/merge_policy/stable_log_merge_policy.rs
    symbols: [StableLogMergePolicy]
  - path: quickwit/quickwit-actors/src/actor.rs
    symbols: [Actor, ActorExitStatus]
  - path: quickwit/quickwit-search/src/root.rs
    symbols: [root_search]
  - path: quickwit/quickwit-search/src/leaf.rs
    symbols: [leaf_search_single_split, warmup]
  - path: quickwit/quickwit-storage/src/bundle_storage.rs
    symbols: [BundleStorage]
  - path: quickwit/quickwit-cluster/src/cluster.rs
    symbols: [Cluster]
  - path: quickwit/quickwit-janitor/src/actors/delete_task_planner.rs
    symbols: [DeleteTaskPlanner]
---
## 一句话职责

建在 tantivy 之上的云原生日志搜索引擎：把索引切成自包含的 `.split` 单文件放进对象存储，用 metastore 记账，用多阶段检索把它们当成一张表来查。

## 机制是什么

Quickwit 的定位是一句话能说清的：它不做倒排索引，它把 tantivy 的索引原语变成可分布式运维的对象。仓库的 split 格式文档开门见山：「Quickwit's index are divided into small independent immutable piece of index called split.」而 split 的便利之处也写在同一句后面：「For convenience, a split consists in a single file, with the extension `.split`.」——**一个索引分片就是一个文件**，这是后面所有设计的支点。

**三件事被拆成了三个独立可替换的层。** 第一层是**元数据**：`SplitMetadata` 记录文档数、时间范围、tag、footer 偏移、`delete_opstamp` 与 `doc_mapping_uid`，`SplitState` 只有 `Staged`/`Published`/`MarkedForDeletion` 三档；这些条目交给 `MetastoreService`（一个 gRPC 服务）管理，后端可以是 Postgres，也可以是「对象存储上的一堆 JSON 文件」。第二层是**字节**：`Storage` trait 只认「路径 + 字节区间」，S3、Azure、GCS、本地文件、内存都实现它；`BundleStorage` 再把单个 split 文件当成一个小型文件系统。第三层是**计算**：索引侧是一组 actor 组成的流水线，检索侧是 root 与 leaf 两种角色。

**「不可变 + 原子发布」替代了原地更新。** split 一旦发布就不再改变；要改内容只能生成新 split 并让旧的进入 `MarkedForDeletion`。合并与删除都走同一条路径：读入若干 split → 写一个新 split → 一次 `PublishSplits` 把新的置为可搜、旧的标记删除。`MergeOperationType` 只有 `Merge` 与 `DeleteAndMerge` 两档，说明「删除」在物理上就是「合并的一种」。

**检索被切成两个阶段。** `root_search` 的注释写明四步：「1. Sends leaf requests over gRPC to multiple leaf nodes. 2. Merges the search results. 3. Sends fetch docs requests to multiple leaf nodes. 4. Builds the response with docs and returns.」第一阶段只搬「哪个 split 的哪一段的第几个文档」，第二阶段才搬原文——网络量与命中数成正比，而不是与索引体积成正比。

**索引写入是一条 actor 链。** 从 `SourceActor` 到 `DocProcessor`、`Indexer`、`IndexSerializer`、`Packager`、`Uploader`、`Sequencer`、`Publisher`，八个 actor 串成一条链；每个 actor 有邮件箱（带高/低两个优先级）、有可观测状态、有退出状态，外层 `IndexingPipeline` 每秒做一次聚合健康检查，失败就整条重启。

**集群是 gossip 出来的。** 成员表由 chitchat 维护，每个节点把「启用哪些服务、gRPC 地址、是否就绪、可用区、在索引什么」写成键值对；谁该接哪个 split 的检索，由 rendezvous 哈希加节点自报负载决定。

## 怎么实现的

本文按 5 个机制域、共 10 篇机制页组织：**A Split 与合并（2 篇）**、**B 索引流水线与配置（2 篇）**、**C 分布式搜索（2 篇）**、**D 元数据与存储（2 篇）**、**E 删除与集群（2 篇）**。

**A 组讲「分片的一生」。** 生命周期篇讲三态迁移与两条硬约束（「If a split has a file in the storage, it MUST be registered in the metastore」与「Before creating any file, we need to stage the split.」）、`SplitMetadata` 的「读旧写新」版本闸门、`footer_offsets` 为何让打开 split 只需一次范围请求、内嵌 `SplitRecoveryMetadata` 如何在元数据库全丢时自愈。合并篇讲 `StableLogMergePolicy` 的三倍分级、`MergeCandidateSize` 的三档判定（含「不做单 split 合并」这条硬规矩）、`compute_merge_score` 的「(Δsplit 数 << 48) / 总字节数」与 `MergeSchedulerService` 的二叉堆 + 信号量。

**B 组讲「流水线与映射」。** actor 篇讲 `ActorExitStatus` 对标 0/130/141/137 的六个状态、`Mailbox` 的双优先级信道与「最后一个邮件箱被丢弃时发 Nudge」、`HEARTBEAT` 的 30 秒/测试 500 毫秒双默认、`SPAWN_PIPELINE_SEMAPHORE` 的全局 10 条上限，以及 `wait_duration_before_retry` 注释「>=8 → 5mn」与常量 10 分钟之间的漂移。映射篇讲 `Mode` 三态与 `dynamic_mapping` 的互斥校验、`FIELD_PRESENCE_FIELD` 被钉在字段号 0、`RoutingExpr` 对语法树而非字符串做哈希、`OTHER_PARTITION_ID` 这个超限兜底分区、以及 tag 从倒排词典反抽时「超过 1000 个不同值就整体放弃」的取舍。

**C 组讲「两阶段检索」。** 路由篇讲 `SearchJob` 的成本公式（`FIXED_SPLIT_COST = 5`、`DOCS_PER_COST_UNIT = 100_000`）、`Q_WC_LEADING = 125.0` 这类手调权重、`assign_jobs_inner` 的「rendezvous 哈希定序 + 200 毫秒负载超时 + 105% 负载目标」、`merge_fruits` 复用 tantivy 收集器，以及 `max_splits_per_search` 超限直接拒绝。leaf 篇讲 `open_split_bundle` 的一次 `get_slice`、`write_hotcache` 如何用「包一层缓存再回放首次访问」算出启动必读集、`warmup` 的七路并行与「必需词缺失即判空整 split」的负缓存、`SearchPermitProvider` 的悲观内存预留与预热后收缩。

**D 组讲「元数据与字节」。** metastore 篇讲 `STREAM_SPLITS_CHUNK_SIZE = 100` 的流式列举、`FilterRange` 与 `SortBy` 如何把过滤与排序压成可序列化对象、Postgres 后端的必需/延迟双轨迁移与 advisory lock（`424242` / `1789`）、文件后端 `LazyIndexStatus` 的两条「!!! Important note」与「写盘失败即丢缓存」。存储篇讲 `Storage` 的「没有目录概念」与三个粒度的区间读、`default_get_slice_into` 的「多给也算错」、S3 的 `MD5_CHUNK_SIZE = 1_000_000` 与批量删除 1000 键上限、`locate_split_footer_range` 的新 trailer（`QWFT`）优先与旧布局回退。

**E 组讲「删除与集群」。** 删除篇讲 opstamp 水位线语义（新 split 天生带上最新 opstamp）、`DeleteTaskPlanner` 每分钟轮询与 `NUM_STALE_SPLITS_TO_FETCH = 1000`、「先剪元数据再搜一次」的两级判定、`merge_split_attrs` 里 `delete_opstamp` 取 min、GC 的两段宽限期与 `DELETE_SPLITS_BATCH_SIZE = 10_000`。集群篇讲 `ClusterMember` 的「node_id + 启动时间戳」身份、`READINESS_KEY` 的两值就绪、`extra_liveness_predicate` 要求两个键都存在、`compute_cluster_change_events` 的有序 diff、`change_stream_with_initial` 的「同一写锁内取快照并订阅」，以及低代际重入被丢弃。

**盘点范围**：仓内 1393 个文件；Rust workspace 全部位于 `quickwit/` 下，36 个 crate、692 个 `.rs`、约 31.1 万行。主力 crate 与规模：`quickwit-indexing` 77 文件 / 3.57 万行、`quickwit-serve` 79 / 2.27 万、`quickwit-proto` 48 / 3.41 万、`quickwit-query` 49 / 1.47 万、`quickwit-search` 34 / 2.87 万、`quickwit-storage` 54 / 1.72 万、`quickwit-metastore` 44 / 2.18 万、`quickwit-ingest` 35 / 1.98 万、`quickwit-control-plane` 20 / 1.92 万、`quickwit-config` 19 / 1.13 万、`quickwit-doc-mapper` 18 / 1.26 万、`quickwit-common` 55 / 1.26 万、`quickwit-actors` 19 / 0.60 万、`quickwit-cluster` 8 / 0.40 万、`quickwit-directories` 8 / 0.28 万、`quickwit-index-management` 3 / 0.18 万。`quickwit-proto` 的 48 个文件里包含 `protos/` 下的 `.proto` 定义与 `src/codegen/` 下的生成代码，`quickwit-ui` 与 `rest-api-tests` 不含 `.rs`。

- **v2 新增**：[`f01-split-immutable-unit.md`](f01-split-immutable-unit.md) —— Split 不可变单元：元数据字段、bundle 定位与三层拥有关系

- **v2 新增**：[`f02-split-state-checkpoint-publish.md`](f02-split-state-checkpoint-publish.md) —— SplitState 三态跃迁与 checkpoint 原子发布

- **v2 新增**：[`f03-split-maturity.md`](f03-split-maturity.md) —— SplitMaturity 成熟度判定与合并排除

- **v2 新增**：[`f04-checkpoint-position-record.md`](f04-checkpoint-position-record.md) —— Checkpoint 三层位点记录与兼容性推进

- **v2 新增**：[`f05-index-metadata-snapshot.md`](f05-index-metadata-snapshot.md) —— IndexMetadata 配置快照：整份内联、映射 uid 与序列化版本

- **v2 新增**：[`f06-shard-partitioning.md`](f06-shard-partitioning.md) —— Shard 与 split：逻辑分区、partition_id 与 ULID 文件名

- **v2 新增**：[`f07-delete-task-soft-delete.md`](f07-delete-task-soft-delete.md) —— DeleteTask 软删除：opstamp 水位、janitor 三级筛选与两阶段重写

- **v2 新增**：[`f08-index-template.md`](f08-index-template.md) —— 索引模板：名字模式匹配、优先级决胜与一次性展开建索引

- **v2 新增**：[`f09-split-footer-offsets.md`](f09-split-footer-offsets.md) —— Split footer 偏移读取：尾部热区一次读与按需拉正文

- **v2 新增**：[`f10-indexing-pipeline-actor-cascade.md`](f10-indexing-pipeline-actor-cascade.md) —— IndexingPipeline 八子 actor 级联、逆序派生与整代重启监管

- **v2 新增**：[`f14-index-serializer-finalize.md`](f14-index-serializer-finalize.md) —— IndexSerializer 落盘：IoControls 注入、finalize 两路径与整批原子边界

- **v2 新增**：[`f15-packager-split-bundle.md`](f15-packager-split-bundle.md) —— Packager 打包：单段断言、tag 阈值、hotcache 与尾部 footer 布局

- **v2 新增**：[`f16-publisher-commit-loop.md`](f16-publisher-commit-loop.md) —— Publisher 提交闭环：PublishSplits 原子发布、三次重试与两把锁

- **v2 新增**：[`f17-uploader-remote-storage.md`](f17-uploader-remote-storage.md) —— Uploader 与远端存储：先 stage 再上传、失败杀管道、Sequencer 保序发布

- **v2 新增**：[`f18-split-recovery.md`](f18-split-recovery.md) —— Split 恢复：checkpoint 水位续读、内嵌恢复元数据与崩溃边界

- **v2 新增**：[`f19-docmapper-orchestration.md`](f19-docmapper-orchestration.md) —— DocMapper 总控：配置编译成只读对象，同遍算路由与解析字段，读写共用

- **v2 新增**：[`f11-doc-processor-flow.md`](f11-doc-processor-flow.md) —— DocProcessor 文档流：逐条解析分派、坏文档计数跳过、分区键提前固定

- **v2 新增**：[`f12-indexer-tantivy-write.md`](f12-indexer-tantivy-write.md) —— Indexer 写入：按分区 builder 缓冲、三种提交触发与 finalize 封口

- **v2 新增**：[`f13-sequencer-ordering.md`](f13-sequencer-ordering.md) —— Sequencer 顺序保证：oneshot 预约队列、并发上传与按序发布

- **v2 新增**：[`f20-docmapper-builder-validation.md`](f20-docmapper-builder-validation.md) —— DocMapperBuilder 构造校验：三道关卡七步编译，坏配置在启动阶段被拒绝

## 关键取舍

**源码事实：** split 格式文档的「a split consists in a single file, with the extension `.split`」；`metastore.proto` 的「If a split has a file in the storage, it MUST be registered in the metastore」与「Before creating any file, we need to stage the split.」；`split_metadata.rs` 的「can deserialize older format automatically but can only serialize to the last version」与 `footer_offsets` 的「single call to `.get_slice(...)`」；`stable_log_merge_policy.rs` 的「optimized for splits produced by a rather stable stream of splits」与 `merge_candidate_size` 的「We don't perform merge with a single segment.」；`root.rs` 的 `root_search` 四步注释与 `max_splits_per_search` 的 `InvalidArgument`；`cost.rs` 的 `FIXED_SPLIT_COST = 5`、`Q_WC_LEADING = 125.0`；`leaf.rs` 的「Tantivy search does not make it possible to fetch data asynchronously during search」；`storage.rs` 的「Storage does not have the notion of directory separators」；`garbage_collection.rs` 的 `DELETE_SPLITS_BATCH_SIZE = 10_000`；`cluster.rs` 的「live nodes is useful for cases where ready nodes isn't specific enough」。

**架构推论：** 「不可变 split + 原子发布」是全局主线：因为一个 split 发布后永不改动，所以它可以被任意缓存、任意重放、任意并行读，段内并发控制几乎全部消失。

**架构推论：** 「元数据与字节分离」是第二条主线：metastore 只存小对象（`SplitMetadata`，几百字节），split 文件只存数据，于是元数据库可以放进 Postgres，而数据可以放在最便宜的对象存储上。

**架构推论：** 「两阶段 + 成本模型」是第三条主线：先按 split 元数据剪枝，再按文档数×查询复杂度切作业，最后只搬命中的坐标；每一级都在为「少搬字节」服务。

**架构推论：** 三处「先写到暂存、再原子切换」贯穿全局：split 先 `Staged` 再 `Published`、文件先写 `.temp` 再 `persist`、`meta.json` 先 `sync_directory` 再 `atomic_write`——同一个模式在三个抽象层上重复。

**架构推论：** 多处显式的「不做」构成设计边界：不做单 split 合并（`TooSmall`）、不做 range over tag（`tag_pruning` 的「not supported at this point」）、不做 `bytes` 字段的 tag 收集、不做未编译后端的静默降级——这些「不做」都被写进代码而不是留在文档里。

**而有一处主核明显更强：可变存储的事务性与运行期可查询性。** 主核 `engine/db/` 以 WAL + MVCC + buffer pool 为核心，删除是写新版本、目录变更有事务、`EXPLAIN ANALYZE` 与 `pg_stat_*` 给出「估算 vs 实际」的闭环；Quickwit 的删除要等规划器轮询与整 split 重写、三态迁移没有事务包裹、预热决策与代价权重都是进程内的静态表。换来的是 Quickwit 能在对象存储上做到「存储成本与索引体积线性、检索按需拉字节」——用一致性强度换了水平扩展与存储经济性。

- **v2 新增**：[`f21-fieldmappingtype-recursive-expand.md`](f21-fieldmappingtype-recursive-expand.md) —— FieldMappingType 递归展开：嵌套对象与数组拍平成点号路径叶子字段

- **v2 新增**：[`f22-root-leaf-search-partial-hits.md`](f22-root-leaf-search-partial-hits.md) —— 根搜索与叶搜索：先归并候选和计数，再按位置取回文档
- **v2 新增**：[`f23-postgres-publish-splits-atomic-guards.md`](f23-postgres-publish-splits-atomic-guards.md) —— Postgres 发布事务：共享 NOT EXISTS 守卫让 checkpoint、staged 转发布与 replaced 标删同进同退
- **v2 新增**：[`f24-alloc-tracker-callsite-threshold.md`](f24-alloc-tracker-callsite-threshold.md) —— 分配跟踪器：地址表反查调用点、两张表满则停、上报由累计与已报告值的间隔触发
- **v2 新增**：[`f25-scroll-context-paging-cache.md`](f25-scroll-context-paging-cache.md) —— 滚动分页：缓存三道早退、超批长即清、游标 28 字节前缀加 JSON 自包含
- **v2 新增**：[`f26-union-directory-shadow-and-delete.md`](f26-union-directory-shadow-and-delete.md) —— 叠加目录：读穿透取首个命中、写只落首目录、删除扫遍全部且遇错即返
- **v2 新增**：[`f27-top-k-bounded-heap-tie-unspecified.md`](f27-top-k-bounded-heap-tie-unspecified.md) —— 容量 k 的反向堆：堆顶是最差项、`peek_mut` 就地替换、并列时先到者胜但源码明说不保证
- **v2 新增**：[`f28-rendezvous-affinity-hash-order.md`](f28-rendezvous-affinity-hash-order.md) —— 亲和性哈希：一个状态喂两次、反向包装降序、增删节点只影响局部；附 TypeMap 与随机后缀
- **v2 新增**：[`f29-path-hasher-separator-and-cpu-floor.md`](f29-path-hasher-separator-and-cpu-floor.md) —— 路径哈希的分隔字节与叶子/中间之分、可克隆哈希器、CPU 数四层回退与毫核解析
- **v2 新增**：[`f30-put-payload-range-stream-and-stable-deref.md`](f30-put-payload-range-stream-and-stable-deref.md) —— 上传负载的两个必须方法与两条默认实现、给 trait 对象加克隆、StableDeref 包装与孤儿规则
- **v2 新增**：[`f31-tower-box-service-clone-and-box-layer.md`](f31-tower-box-service-clone-and-box-layer.md) —— BoxService/BoxLayer 的类型擦除与可克隆、BoxFuture 与 BoxError 别名、Change 替代品
- **v2 新增**：[`f32-query-dsl-string-or-struct-and-not-nan-boost.md`](f32-query-dsl-string-or-struct-and-not-nan-boost.md) —— 手写访问者接两种写法、deserialize_any 与 MapAccessDeserializer、NotNaNf32 挡 NaN 与手写 Eq
- **v2 新增**：[`f33-split-stream-and-postgres-metrics.md`](f33-split-stream-and-postgres-metrics.md) —— 自引用 SplitStream 的三个字段与 Pin 的两处、四个连接标尺的口径（活跃含空闲）、四个解析器错误变体与延迟指标
- **v2 新增**：[`f34-tower-rate-change-and-mod-reexports.md`](f34-tower-rate-change-and-mod-reexports.md) —— 率的两数定义与两条 panic、rescale 的 u128 乘除、可克隆的 Change 与 tower 模块的 re-export 面
- **v2 新增**：[`f35-wait-drop-guard-oneshot.md`](f35-wait-drop-guard-oneshot.md) —— WaitHandle 与 WaitDropGuard：一条 oneshot 通道、守卫丢弃即关闭、wait 吞掉结果；用来「等一个 ingest 完成」
- **v2 新增**：[`f47-merge-scratch-handoff.md`](f47-merge-scratch-handoff.md) —— MergeScratch 四字段合并现场：下载方构造发送、执行方解构（忽略下载目录）并 as_operation
- **v2 新增**：[`f48-merge-statistics-snapshot.md`](f48-merge-statistics-snapshot.md) —— MergeStatistics：五个公开字段，add_actor_counters 累加两个计数器（上传数原子读），三个 set_* 覆盖
- **v2 新增**：[`f49-janitor-error-service-error.md`](f49-janitor-error-service-error.md) —— quickwit-janitor 的 JanitorError：三个变体与 error_code 的映射（Internal / BadRequest / 底层转调）
- **v2 新增**：[`f50-thread-pool-simple-cpu-intensive.md`](f50-thread-pool-simple-cpu-intensive.md) —— Quickwit 的 thread_pool：rayon 池、run_cpu_intensive 与 Panicked

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `quickwit/quickwit-metastore/src/split_metadata.rs` | `SplitMetadata` | 分片的不可变元数据（文档数、时间范围、tag、footer 偏移） |
| `quickwit/quickwit-metastore/src/split_metadata.rs` | `SplitState` | Staged / Published / MarkedForDeletion |
| `quickwit/quickwit-metastore/src/metastore/mod.rs` | `ListSplitsQuery` | 状态、时间、tag、opstamp、成熟度的组合过滤 |
| `quickwit/quickwit-indexing/src/merge_policy/stable_log_merge_policy.rs` | `StableLogMergePolicy` | 按文档数对数分级选合并候选 |
| `quickwit/quickwit-indexing/src/merge_policy/mod.rs` | `MergeOperation` | Merge 与 DeleteAndMerge 的统一输入 |
| `quickwit/quickwit-indexing/src/actors/indexing_pipeline.rs` | `IndexingPipeline` | 八段 actor 链的编排与聚合健康检查 |
| `quickwit/quickwit-actors/src/actor.rs` | `Actor` | 可观测状态 + 消息处理的统一抽象 |
| `quickwit/quickwit-actors/src/actor.rs` | `ActorExitStatus` | 六个退出状态（对标进程退出码） |
| `quickwit/quickwit-doc-mapper/src/doc_mapping.rs` | `DocMapping` | 声明式字段映射与分区键 |
| `quickwit/quickwit-search/src/root.rs` | `root_search` | 两阶段检索的总入口 |
| `quickwit/quickwit-search/src/leaf.rs` | `leaf_search_single_split` | 单 split 的打开、预热、执行 |
| `quickwit/quickwit-search/src/leaf.rs` | `warmup` | 七路并行预热与「必需词缺失」判空 |
| `quickwit/quickwit-storage/src/storage.rs` | `Storage` | 字节区间级的对象存储抽象 |
| `quickwit/quickwit-storage/src/bundle_storage.rs` | `BundleStorage` | 单 split 文件当多文件目录 |
| `quickwit/quickwit-cluster/src/cluster.rs` | `Cluster` | chitchat 成员表与变更流 |
| `quickwit/quickwit-janitor/src/actors/delete_task_planner.rs` | `DeleteTaskPlanner` | opstamp 水位线驱动的删除规划 |

## 参考

- [Quickwit 源码仓库](https://github.com/quickwit-oss/quickwit)
- [Quickwit 的架构概览文档](https://quickwit.io/docs/overview/architecture)
- [Quickwit 的 split 格式文档](https://github.com/quickwit-oss/quickwit/blob/main/docs/internals/split-format.md)
- [tantivy 源码仓库](https://github.com/quickwit-oss/tantivy)
- [chitchat：quickwit-oss 的 gossip 库](https://github.com/quickwit-oss/chitchat)
- [Quickwit 的部署模式文档](https://quickwit.io/docs/deployment/deployment-modes)
- [Quickwit 的 index config 参考](https://quickwit.io/docs/configuration/index-config)

## 与主核 / AI 的关系

Quickwit 与主核（多模态数据库内核 `engine/db/`）在「分片、元数据、删除可见性、空间回收、分布式入口」五个问题上同构，但取向相反：主核以 WAL + MVCC + buffer pool 的可变存储为核心，Quickwit 以不可变 split + 批量重写为核心。

**其一，split vs 页/表空间。** 前者的不可变性让所有上层结构都能假定「落盘后只读」，因此可以随意缓存与并行；主核的页必须支持原地更新，于是需要 latch、脏页刷盘与 WAL 保护。

**其二，三态迁移 vs 目录事务。** `SplitState` 单向前进、失败靠宽限期收尾；主核 catalog 的变更走两阶段提交，中途失败整体回滚。

**其三，`delete_opstamp` 水位线 vs MVCC 版本链。** 前者用一个 u64 表达「处理到哪」，删除的生效要等整 split 重写；后者每行带 xmin/xmax，删除对后续事务立即可见。

**其四，`warmup` 预热 vs 按页换入。** 前者把 IO 前置成一次显式动作，之后同步检索；后者在访问时按需换入并 pin 住，随机访问可能触发等待。

**其五，gossip 成员表 vs 实例内共享状态。** 前者最终一致、可水平扩展；后者强一致、只能在单实例内回答「谁在等什么」。

对 agent 工程的 5 条启示：其一，**把「不可变」做成架构级假设**，能让每一层省下并发控制与校验开销，代价是把演化成本推给「重写整块」；其二，**元数据与数据要分家**，小对象进事务型数据库、大字节进对象存储，是云原生的基本分工；其三，**每个「不做」都要落在枚举或分支里**，`TooSmall`、`Bounded(0)`、`UnsupportedMetastore` 都是可评审、可测试的边界；其四，**同一模式在不同层重复出现时要命名**，三处「暂存后原子切换」若被识别成一个模式，就不会有人在新代码里另起一套；其五，**静态代价表要标注来源并留出校验手段**，「在基准环境里测出的相对权重」加上「估 vs 实」的对照，才构成可迭代的调度基础。

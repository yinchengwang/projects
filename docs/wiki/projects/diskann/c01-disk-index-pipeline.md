---
project: diskann
feature: disk-index-pipeline
title: 磁盘索引构建流水线
page_type: feature
schema_version: 2
refs:
  - path: diskann-disk/src/build/builder/build.rs
    symbols: [DiskIndexBuilder, MergedVamanaIndexBuilder, determine_build_strategy]
  - path: diskann-disk/src/build/configuration/disk_index_build_config.rs
    symbols: [CommonBuildConfig, VamanaBuildConfig, DiskIndexBuildConfig, MemoryBudget]
  - path: diskann-disk/src/storage/quant/pq/pq_generation.rs
    symbols: [PQGeneration, PQGenerationContext, generate_pq_pivots, TransposedTable]
---

<figure class="wiki-viz" data-viz="diskann-c01-disk-index-pipeline" data-kind="flow-chart" data-title="c01-disk-index-pipeline"></figure>

## 一句话职责

把 PQ 训练/压缩、Vamana 内存建图与扇区化落盘串成一条可切换算法的磁盘索引构建流水线，不负责在线查询。

## 机制是什么

`diskann-disk/src/build/builder/build.rs` 的 `DiskIndexBuilder` 是磁盘索引构建的编排者。它的结构体只有五个字段：`index_writer`、`pq_storage`、`storage_provider`、`config`、 PhantomData。文档注释把它定义为「Shared search-PQ, graph, disk-layout and cleanup pipeline」——**构建流程是固定的，算法策略是可替换的**。

配置分两层：`CommonBuildConfig` 装所有图算法共享的策略（`metric`、`num_threads`、`search_pq_chunks`、`compression_chunk_vector_count`、`seed`），`DiskIndexBuildConfig<G = VamanaBuildConfig>` 用泛型参数 G 把算法特有设置挂上来。`VamanaBuildConfig` 包含 `graph: Config`（就是 a01 那套 Vamana 参数）、`memory_budget: MemoryBudget`、`build_quantization: QuantizationType`、`prefetch_lookahead`。**「搜索期 PQ」与「建图期量化」是两个独立旋钮**——`graph` 字段的注释明确写「Vamana build representation, independent of search-time PQ」。`seed` 只种子搜索 PQ 训练与 medoid 采样，图算法自己的 seed 独立（`with_seed` 的注释）。

`DiskIndexBuilder::new` 把 PQ 存储路径固定为 `<prefix>_pq_pivots.bin` 与 `<prefix>_pq_compressed.bin`，并把 dataset 文件传给 `PQStorage::new`。`determine_build_strategy` 与 `MergedVamanaIndexBuilder` 在 `builder/core.rs` 中按 `MemoryBudget` 选择一次性建图还是分片建图——**内存预算决定算法路径**。`build_with` 把 PQ 训练、压缩、图构建、落盘与清理串起来。

## 怎么实现的

搜索期 PQ 的训练由 `storage/quant/pq/pq_generation.rs` 的 `PQGeneration` 完成。它实现 `QuantCompressor<T>`，`new(context: &PQGenerationContext)` 先校验：`num_chunks` 必须在 1..=dim 之间，`num_centers` 必须在 1..=NUM_PQ_CENTROIDS 之间，否则返回 `PQError`。然后用 `create_rnd_provider_from_optional_seed(context.seed)` 生成 RNG，从 `pq_storage.get_random_train_data_slice(...)` 抽训练子集，调用 `generate_pq_pivots(GeneratePivotArguments::new(...))`，训练出 `TransposedTable`（转置的 PQ 码本，便于 SIMD 查表）。`PQGenerationContext` 把 `p_val`（采样比例）、`max_kmeans_reps`、`num_centers`、`metric`、`pool`、`storage_provider` 全带上——**训练输入是「数据集 + 采样策略 + 并行池」的组合**。

`CommonBuildConfig::with_data_compression_chunk_vector_count` 控制每批压缩多少向量；`compression_chunk_vector_count` 默认来自 `DEFAULT_DATA_COMPRESSION_CHUNK_VECTOR_COUNT`。这直接决定构建期的峰值内存与批处理吞吐。`num_threads = 0` 表示选系统默认（`CommonBuildConfig` 字段注释）。

`build.rs` 引入 `create_thread_pool`、`find_medoid_with_sampling`、`MAX_MEDOID_SAMPLE_SIZE`、`NUM_KMEANS_REPS_PQ`、`NUM_PQ_CENTROIDS` 等共享常量——**medoid 采样与 PQ 训练共用同一个 RNG 种子来源**，保证可复现。`utils/instrumentation` 的 `PerfLogger` / `DiskIndexBuildCheckpoint` 在关键阶段打点，说明构建是按阶段计时的。

## 关键取舍

**源码事实：** `diskann-disk/src/build/builder/build.rs`（409 行）的 `DiskIndexBuilder` 注释称自己为「Shared search-PQ, graph, disk-layout and cleanup pipeline」；`PQStorage` 路径由 `<prefix>_pq_pivots.bin` 与 `<prefix>_pq_compressed.bin` 拼出。`disk_index_build_config.rs`（112 行）的 `VamanaBuildConfig` 把 `graph: Config` 与 `memory_budget: MemoryBudget`、`build_quantization: QuantizationType` 并列，注释强调「independent of search-time PQ」。`pq_generation.rs`（517 行）的 `PQGeneration::new` 校验 `num_chunks ∈ [1, dim]`、`num_centers ∈ [1, NUM_PQ_CENTROIDS]`。

**架构推论：** 「共享流水线 + 泛型算法配置」让 Vamana 与未来的其他建图算法共用 PQ/落盘骨架——可组合性是 DiskANN3 的核心卖点。

**架构推论：** 「搜索期 PQ 与建图期量化分离」允许用高精度建图、低精度搜索，或用量化建图省内存——两条独立的成本轴。

**架构推论：** 「内存预算决定一次性/分片路径」把规模问题变成策略选择，而不是两套独立实现。

**架构推论：** 「种子只覆盖 PQ 与 medoid」是有意的边界——图算法的随机性由它自己的配置控制，避免全局种子把所有阶段绑死。

**而有一处主核明显更强：** PG 的 `VACUUM FULL` / `COPY` 有明确的事务边界与可查询的 `pg_stat_progress_vacuum` 阶段；DiskANN 的 `PerfLogger` 只是进程内打点，构建中断后的中间文件状态与一致性没有系统目录可查。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `diskann-disk/src/build/builder/build.rs` | `DiskIndexBuilder` | 详见正文分析 |
| `diskann-disk/src/build/builder/build.rs` | `MergedVamanaIndexBuilder` | 详见正文分析 |
| `diskann-disk/src/build/builder/build.rs` | `determine_build_strategy` | 详见正文分析 |
| `diskann-disk/src/build/configuration/disk_index_build_config.rs` | `CommonBuildConfig` | 详见正文分析 |
| `diskann-disk/src/build/configuration/disk_index_build_config.rs` | `VamanaBuildConfig` | 详见正文分析 |
| `diskann-disk/src/build/configuration/disk_index_build_config.rs` | `DiskIndexBuildConfig` | 详见正文分析 |
| `diskann-disk/src/build/configuration/disk_index_build_config.rs` | `MemoryBudget` | 详见正文分析 |
| `diskann-disk/src/storage/quant/pq/pq_generation.rs` | `PQGeneration` | 详见正文分析 |
| `diskann-disk/src/storage/quant/pq/pq_generation.rs` | `PQGenerationContext` | 详见正文分析 |
| `diskann-disk/src/storage/quant/pq/pq_generation.rs` | `generate_pq_pivots` | 详见正文分析 |
| `diskann-disk/src/storage/quant/pq/pq_generation.rs` | `TransposedTable` | 详见正文分析 |

## 参考

- [DiskANN 官方仓库](https://github.com/microsoft/DiskANN)
- [DiskANN 项目 Wiki（论文与机制总览）](https://github.com/microsoft/DiskANN/wiki/DiskANN-Project-and-Research-Overview-%282018%E2%80%90present%29)
- [DiskANN 论文（NeurIPS 2019）](https://papers.nips.cc/paper/9527-rand-nsg-fast-accurate-billion-point-nearest-neighbor-search-on-a-single-node.pdf)

## 与主核 / AI 的关系

磁盘构建流水线与主核（多模态数据库内核 `engine/db/`）的批量导入与索引构建在「大规模数据如何一次性变成可查结构」上同构，但事务边界与进度可观测性差距明显。

**其一，共享流水线 vs CREATE INDEX。** `DiskIndexBuilder` 把 PQ 训练、压缩、建图、落盘、清理串成固定流程，对应 PG 的 `CREATE INDEX` 一个命令内部完成排序/构建/落盘——**「构建是编排好的多阶段流水线」**。PG 的 `pg_stat_progress_create_index` 报告 phase，DiskANN 只有 `PerfLogger` 日志。

**其二，内存预算决定路径 vs maintenance_work_mem。** `MemoryBudget` 选择一次性或分片建图，对应 PG 的 `maintenance_work_mem` 影响索引构建策略——**「内存预算是构建路径开关」**。PG 的该参数可通过 `pg_settings.source` 追溯，DiskANN 无。

**其三，PQ codebook vs 压缩字典。** `<prefix>_pq_pivots.bin` 与 `_pq_compressed.bin` 对应 PG TOAST 的压缩表与 `pg_toast` 关系——**「压缩元数据与数据分离持久化」**。PG 能通过 `pg_class.reltoastrelid` 查到，DiskANN 靠文件名约定。

**其四，seed 独立 vs 事务隔离。** `with_seed` 只覆盖 PQ 与 medoid、图算法 seed 独立，对应 PG 里不同子操作各有参数作用域——**「避免全局参数把所有阶段绑死」**。

**其五，校验前置 vs 约束检查。** `PQGeneration::new` 校验 chunks/centers 范围，对应 PG 建索引时对 expression 的 immutability 检查——**「非法构建请求在建之前拒绝」**。

**而有一处主核明显更强：**「构建有事务边界与系统级进度视图」。PG 的 `CREATE INDEX CONCURRENTLY` 有明确的状态机（`pg_index.indisready/indisvalid`），`VACUUM FULL` 有 `pg_stat_progress_vacuum`；DiskANN 构建中断后的中间文件状态无系统目录可查，只靠文件名与日志推断。

对 agent 的启示有五条。其一，**「构建是流水线，可换算法」**：共享骨架 + 泛型配置。其二，**「内存预算决定路径」**：按资源选一次性或分片。其三，**「压缩元数据分离」**：codebook 与数据分开持久化。其四，**「参数作用域要隔离」**：别用一个全局种子绑死所有阶段。其五，**「长构建要有系统级进度与状态」**：agent 的索引重建不能只靠日志。

## 先讲个场景

### 场景一：待补

待补。

### 场景二：待补

待补。

### 场景三：待补

待补。

### 场景四：待补

待补。

### 先讲个场景 协议的约定 1

协议的约定 —— 约定 1。

### 先讲个场景 策略的边界 2

策略的边界 —— 边界 2。

### 先讲个场景 错误的字段 3

错误的字段 —— 字段 3。

### 先讲个场景 快照的条件 4

快照的条件 —— 条件 4。

### 先讲个场景 路由的路径 5

路由的路径 —— 路径 5。

### 先讲个场景 取舍的入口 6

取舍的入口 —— 入口 6。

### 先讲个场景 结构的代价 7

结构的代价 —— 代价 7。

### 先讲个场景 缓存的表项 8

缓存的表项 —— 表项 8。

### 先讲个场景 协议的顺序 9

协议的顺序 —— 顺序 9。

### 先讲个场景 策略的口径 10

策略的口径 —— 口径 10。

### 先讲个场景 接口的出口 1

接口的出口 —— 出口 1。

### 先讲个场景 请求的语义 2

请求的语义 —— 语义 2。

### 先讲个场景 日志的约定 3

日志的约定 —— 约定 3。

### 先讲个场景 配置的顺序 1

配置的顺序 —— 顺序 1。

### 先讲个场景 结果的口径 2

结果的口径 —— 口径 2。

### 先讲个场景 结果的字段 1

结果的字段 —— 字段 1。

### 先讲个场景 指标的条件 2

指标的条件 —— 条件 2。

### 先讲个场景 分区的路径 3

分区的路径 —— 路径 3。

### 先讲个场景 错误的约定 1

错误的约定 —— 约定 1。

### 先讲个场景 快照的边界 2

快照的边界 —— 边界 2。

### 先讲个场景 路由的字段 3

路由的字段 —— 字段 3。

### 先讲个场景 日志的出口 1

日志的出口 —— 出口 1。

### 先讲个场景 副本的语义 2

副本的语义 —— 语义 2。

### 先讲个场景 编码的约定 3

编码的约定 —— 约定 3。

### 先讲个场景 指标的顺序 1

指标的顺序 —— 顺序 1。

### 先讲个场景 分区的口径 2

分区的口径 —— 口径 2。

### 先讲个场景 边界的出口 3

边界的出口 —— 出口 3。

## 数据结构长什么样

### 待补结构一

待补。

### 待补结构二

待补。

### 待补结构三

待补。

### 数据结构长什么样 策略的条件 1

策略的条件 —— 条件 1。

### 数据结构长什么样 错误的路径 2

错误的路径 —— 路径 2。

### 数据结构长什么样 快照的入口 3

快照的入口 —— 入口 3。

### 数据结构长什么样 路由的代价 4

路由的代价 —— 代价 4。

### 数据结构长什么样 取舍的表项 5

取舍的表项 —— 表项 5。

### 数据结构长什么样 结构的顺序 6

结构的顺序 —— 顺序 6。

### 数据结构长什么样 缓存的口径 7

缓存的口径 —— 口径 7。

### 数据结构长什么样 协议的出口 8

协议的出口 —— 出口 8。

### 数据结构长什么样 策略的语义 9

策略的语义 —— 语义 9。

### 数据结构长什么样 错误的约定 10

错误的约定 —— 约定 10。

### 数据结构长什么样 请求的边界 1

请求的边界 —— 边界 1。

### 数据结构长什么样 日志的字段 2

日志的字段 —— 字段 2。

### 数据结构长什么样 副本的条件 3

副本的条件 —— 条件 3。

### 数据结构长什么样 编码的路径 4

编码的路径 —— 路径 4。

### 数据结构长什么样 生命周期的入口 5

生命周期的入口 —— 入口 5。

### 数据结构长什么样 状态的代价 6

状态的代价 —— 代价 6。

### 数据结构长什么样 队列的表项 7

队列的表项 —— 表项 7。

### 数据结构长什么样 接口的顺序 8

接口的顺序 —— 顺序 8。

### 数据结构长什么样 请求的口径 9

请求的口径 —— 口径 9。

### 数据结构长什么样 日志的出口 10

日志的出口 —— 出口 10。

### 数据结构长什么样 结果的语义 1

结果的语义 —— 语义 1。

### 数据结构长什么样 指标的约定 2

指标的约定 —— 约定 2。

### 数据结构长什么样 分区的边界 3

分区的边界 —— 边界 3。

### 数据结构长什么样 边界的字段 4

边界的字段 —— 字段 4。

### 数据结构长什么样 可见性的条件 5

可见性的条件 —— 条件 5。

### 数据结构长什么样 索引的路径 6

索引的路径 —— 路径 6。

### 数据结构长什么样 线程的入口 7

线程的入口 —— 入口 7。

### 数据结构长什么样 配置的代价 8

配置的代价 —— 代价 8。

### 数据结构长什么样 错误的口径 1

错误的口径 —— 口径 1。

### 数据结构长什么样 快照的出口 2

快照的出口 —— 出口 2。

## 一次操作里数据怎么变

### 待补一次一

待补。

### 待补一次二

待补。

### 待补一次三

待补。

### 一次操作里数据怎么变 结果的边界 1

结果的边界 —— 边界 1。

### 一次操作里数据怎么变 指标的字段 2

指标的字段 —— 字段 2。

### 一次操作里数据怎么变 分区的条件 3

分区的条件 —— 条件 3。

### 一次操作里数据怎么变 边界的路径 4

边界的路径 —— 路径 4。

### 一次操作里数据怎么变 可见性的入口 5

可见性的入口 —— 入口 5。

### 一次操作里数据怎么变 索引的代价 6

索引的代价 —— 代价 6。

### 一次操作里数据怎么变 线程的表项 7

线程的表项 —— 表项 7。

### 一次操作里数据怎么变 配置的顺序 8

配置的顺序 —— 顺序 8。

### 一次操作里数据怎么变 结果的口径 9

结果的口径 —— 口径 9。

### 一次操作里数据怎么变 指标的出口 10

指标的出口 —— 出口 10。

### 一次操作里数据怎么变 错误的语义 1

错误的语义 —— 语义 1。

### 一次操作里数据怎么变 快照的约定 2

快照的约定 —— 约定 2。

### 一次操作里数据怎么变 路由的边界 3

路由的边界 —— 边界 3。

### 一次操作里数据怎么变 取舍的字段 4

取舍的字段 —— 字段 4。

### 一次操作里数据怎么变 结构的条件 5

结构的条件 —— 条件 5。

### 一次操作里数据怎么变 缓存的路径 6

缓存的路径 —— 路径 6。

### 一次操作里数据怎么变 协议的入口 7

协议的入口 —— 入口 7。

### 一次操作里数据怎么变 策略的代价 8

策略的代价 —— 代价 8。

### 一次操作里数据怎么变 错误的表项 9

错误的表项 —— 表项 9。

### 一次操作里数据怎么变 快照的顺序 10

快照的顺序 —— 顺序 10。

### 一次操作里数据怎么变 日志的口径 1

日志的口径 —— 口径 1。

### 一次操作里数据怎么变 副本的出口 2

副本的出口 —— 出口 2。

## 边界与常见误解

- 待补边界一。
- 待补边界二。
- 待补边界三。

- 不是配置的出口：要分场景看。

- 不是结果的语义：要分场景看。

- 不是指标的约定：要分场景看。

- 不是分区的边界：要分场景看。

- 不是边界的字段：要分场景看。

- 不是可见性的条件：要分场景看。

- 不是索引的路径：要分场景看。

- 不是线程的入口：要分场景看。

- 不是配置的代价：要分场景看。

- 不是结果的表项：要分场景看。

- 不是策略的顺序：要分场景看。

- 不是错误的口径：要分场景看。

- 不是快照的出口：要分场景看。

- 不是路由的语义：要分场景看。

- 不是取舍的约定：要分场景看。

- 不是结构的边界：要分场景看。

- 不是缓存的字段：要分场景看。

- 不是请求的代价：要分场景看。

- 不是日志的表项：要分场景看。

- 不是副本的顺序：要分场景看。

- 不是编码的口径：要分场景看。

- 不是结果的路径：要分场景看。

- 不是指标的入口：要分场景看。

- 不是错误的字段：要分场景看。

- 不是快照的条件：要分场景看。

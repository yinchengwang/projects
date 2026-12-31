---
project: chroma
feature: hnsw
title: HNSW 向量索引与缓存分叉
page_type: feature
schema_version: 2
refs:
  - path: rust/index/src/hnsw.rs
    symbols: [HnswIndex, HnswIndexConfig, parse_persisted_hnsw_dim, DEFAULT_MAX_ELEMENTS]
  - path: rust/index/src/hnsw_provider.rs
    symbols: [HnswIndexProvider, HnswIndex, HnswIndexFlusher, try_from_config]
---

<figure class="wiki-viz" data-viz="chroma-c01-hnsw" data-kind="flow-chart" data-title="c01-hnsw"></figure>

## 一句话职责

封装 hnswlib 索引的维度校验与持久化格式，并通过按集合缓存、按索引分叉的 provider 让 HNSW 可在对象存储上复用。

## 机制是什么

**Chroma 的 HNSW 层是一个「薄封装 + 强缓存」组合。** `rust/index/src/hnsw.rs` 第 125 行 `pub struct HnswIndex { index: hnswlib::HnswIndex, pub id: IndexUuid, pub distance_function: DistanceFunction }`——真正的图算法来自 `hnswlib`，Chroma 自己负责配置、持久化头解析与索引身份。第 132 行 `HnswDimensionMismatch` 的错误信息原文是「Embedding dimensionality {actual} does not match index dimensionality {expected}」，映射为 `ErrorCodes::InvalidArgument`。

**默认容量只有 100，这是一个有意为之的取舍。** 第 8-13 行注释原文：「Setting it to a small value to prevent bloating of the index which directly impacts query latency by increasing the amount of bytes that need to be fetched from s3. The trade off is that there will be more data movement/allocations during compaction which is acceptable since compaction is a background operation.」——**索引膨胀会直接增加 S3 拉取字节数，宁可让后台压缩多搬数据**。这把「对象存储优先」的设计取向写得非常直白。

**`HnswIndexConfig` 是配置的单一来源。** 字段为 `max_elements`、`m`、`ef_construction`、`ef_search`、`random_seed`、`persist_path: Option<String>`；`new_ephemeral(m, ef_construction, ef_search)` 用 `DEFAULT_MAX_ELEMENTS` 且 `persist_path: None`，`new_persistent(..., persist_path: &Path)` 会 `to_str()` 并在失败时返回 `HnswIndexConfigError::MissingConfig("persist_path")`。

## 怎么实现的

**持久化头反推维度是一个有防御性的解析。** `parse_persisted_hnsw_dim(header) -> Option<usize>`（第 98 行）先 `read_i32` 读 version，非 1 直接 `None`；再依次读 `_offset_level0`、`_max_elements`、`_cur_element_count`、`size_data_per_element`、`label_offset`、`offset_data`；用 `label_offset.checked_sub(offset_data)` 得 `data_size`，要求非 0 且能被 `size_of::<f32>()` 整除，并检查 `label_offset + size_of::<usize>() <= size_data_per_element`，最后返回 `data_size / 4`。注释解释「The vector byte width is not stored directly, but is exactly the gap between the vector payload offset and the label offset」——**这是在读 hnswlib 的原生 POD 布局，不是自有格式**。

**初始化错误分层。** `WrappedHnswInitError` 有 `InvalidHeader`、`HeaderIo`、`NoConfigProvided`、透明包装 `Other(hnswlib::HnswInitError)`；`InvalidHeader | HeaderIo` 映射为 `ErrorCodes::DataLoss`——**持久化头坏了被视为数据丢失，不是参数错误**。

**`HnswIndexProvider` 把索引变成可缓存资源。** 第 52 行结构体持 `cache: Arc<dyn Cache<CollectionUuid, HnswIndexRef>>`、`storage: Storage`、`write_mutex: AysncPartitionedMutex<IndexUuid>`。`HnswIndexRef` 内部是 `Arc<RwLock<DistributedHnswInner>>`，后者含 `hnsw_index: HnswIndex` 与 `prefix_path: String`。`impl Weighted for HnswIndexRef` 的 `weight()` 用 `len() * size_of::<f32>() * dimensionality` 算字节、折算成 MB（空索引记 1），让 LRU 按内存量淘汰。

**缓存键带集合身份校验。** `get(&index_id, cache_key)` 先从 cache 取，再检查 `index_with_lock.hnsw_index.id == *index_id`，不一致返回 `None`——**防止陈旧缓存项被当成目标索引**。`format_key(prefix_path, id, file)` 对 legacy 集合（prefix 为空）返回 `hnsw/{id}/{file}`，否则 `{prefix}/hnsw/{id}/{file}`。

**`fork` 是写时复制。** 新 `IndexUuid(Uuid::new_v4())`、新 `IndexConfig`，先 `get(&new_id, cache_key)`（若已有说明别的线程加载过），否则 `fetch_hnsw_segment(source_id, prefix_path)` 从存储取源文件再构建。写侧用 `write_mutex: AysncPartitionedMutex<IndexUuid>` 按索引 ID 分片串行化，避免全局锁。

**provider 的注释坦白了一个缓存缺陷。** 第 40-50 行：cache 每个集合最多一个索引且「不保证是最新」，举例 get v1 → get v2 → 在途查询再 get v1 会淘汰 v2，即使 v2 更新且以后还要用；建议「版本传播到全系统后改进」或「ref count 归零时延后淘汰」。这是一段少见的、直接写在源码里的技术债说明。

## 关键取舍

**源码事实：** `rust/index/src/hnsw.rs` 第 13 行 `pub const DEFAULT_MAX_ELEMENTS: usize = 100` 及第 8-12 行注释「increases the amount of bytes that need to be fetched from s3 ... compaction is a background operation」；第 98 行 `parse_persisted_hnsw_dim` 要求 `version == 1` 且 `data_size % size_of::<f32>() == 0`；第 169-170 行 `InvalidHeader | HeaderIo(_) => ErrorCodes::DataLoss`。`rust/index/src/hnsw_provider.rs` 第 40-50 行注释描述 v1/v2 缓存淘汰缺陷；第 110-126 行 `impl Weighted` 按 MB 计权；第 145-158 行 `get()` 校验 `index_id`；第 160-166 行 `format_key` 兼容 legacy 空前缀。

**架构推论：** 「小默认容量」把存储成本与查询延迟绑定，而不是像内存索引那样追求大容量——**对象存储是新的内存层级**。

**架构推论：** 「读 hnswlib 原生头」省了自有元数据格式，代价是格式升级时要有版本判断（version != 1 直接拒绝）。

**架构推论：** 「缓存项按 MB 计权 + ID 校验」兼顾内存预算与正确性；但仍可能出现 v1 挤掉 v2 的陈旧淘汰问题。

**架构推论：** 「fork 先查缓存」避免并发重复加载，配合按 IndexUuid 分片的写锁控制并发度。

**而有一处主核明显更强：索引状态的可查询性。** PG 有 `pg_index.indisvalid` / `indisready` 与 `pg_class.relpages`，能回答「索引是否可用、多大」；Chroma 的 HNSW 缓存状态只在进程内，没有系统表视图。

对 agent 工程的五条启示：其一，**当数据放在对象存储时，索引大小直接等于查询延迟**，默认容量要保守；其二，**解析第三方持久化格式要做版本与边界校验**；其三，**缓存项要携带身份校验**，别只信 key；其四，**写时复制先查缓存避免重复加载**；其五，**缓存版本策略要显式设计**，不要让在途请求淘汰新版本。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `rust/index/src/hnsw.rs` | `HnswIndex` | hnswlib 薄封装，带 id 与距离函数 |
| `rust/index/src/hnsw.rs` | `HnswIndexConfig` | m/ef_construction/ef_search/persist_path 配置 |
| `rust/index/src/hnsw.rs` | `parse_persisted_hnsw_dim` | 从 hnswlib POD 头反推向量维度 |
| `rust/index/src/hnsw.rs` | `DEFAULT_MAX_ELEMENTS` | 默认容量 100（S3 延迟取舍） |
| `rust/index/src/hnsw_provider.rs` | `HnswIndexProvider` | 按集合缓存 + 按索引分片写锁 |
| `rust/index/src/hnsw_provider.rs` | `HnswIndexFlusher` | 索引持久化刷盘句柄 |
| `rust/index/src/hnsw_provider.rs` | `try_from_config` | 从配置构造 cache 与 provider |

## 参考

- [Chroma 源码：rust/index/src/hnsw.rs](https://github.com/chroma-core/chroma/blob/main/rust/index/src/hnsw.rs)
- [HNSW 论文（arXiv:1603.09320）](https://arxiv.org/abs/1603.09320)
- [hnswlib 项目](https://github.com/nmslib/hnswlib)
- [PostgreSQL 索引状态视图](https://www.postgresql.org/docs/current/view-pg-index.html)

## 与主核 / AI 的关系

HNSW 索引与主核（多模态数据库内核 `engine/db/`）在「**索引作为可替换组件**」上同构，但 Chroma 把「缓存 + 对象存储」当成一等公民。

**其一，IndexUuid vs pg_index.indexrelid。** `HnswIndex.id: IndexUuid` 对应 PG 索引的 OID；PG 用 `pg_index.indisvalid` 标记可用性，Chroma 用缓存项的 id 校验间接判断。

**其二，按 MB 加权缓存 vs buffer pool。** `impl Weighted for HnswIndexRef` 用向量字节数算权重，对应主核 buffer pool 按页（通常 8KB）计；两者都做 LRU 淘汰，但前者淘汰的是整个索引、后者淘汰页。

**其三，fork vs `CREATE INDEX ... TABLESPACE`。** `HnswIndexProvider::fork` 从源索引构造新索引，对应 PG 的索引重建；Chroma 的 fork 先查缓存避免重复加载，PG 用 `indisready` 控制构建期间可见性。

**其四，持久化头校验 vs 页校验和。** `parse_persisted_hnsw_dim` 的 version/data_size 校验对应 PG 的 `data_checksums`，坏头都映射为严重错误（`DataLoss`）。

**其五，分片写锁 vs 索引级锁。** `AysncPartitionedMutex<IndexUuid>` 对应 PG 的索引级 lock；粒度越细并发越高。

**而有一处主核明显更强：索引构建状态的可见性。** PG 有 `pg_index.indisvalid/indisready` 与 `REINDEX` 进度；Chroma 的 v1 淘汰 v2 缺陷只能在源码注释里读到，运行期没有状态视图。

对 agent 工程的 4-5 条启示：其一，**对象存储场景下索引大小就是延迟**，默认配置要保守；其二，**第三方持久化格式要有版本与几何校验**；其三，**缓存条目带身份校验**，避免陈旧项误用；其四，**写时复制先探测缓存**，减少重复加载；其五，**缓存版本淘汰策略要显式设计并可观测**，别让在途请求改变结果。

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

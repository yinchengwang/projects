---
project: chroma
feature: hnsw
title: HNSW 向量索引与缓存分叉
page_type: feature
schema_version: 1
refs:
  - path: rust/index/src/hnsw.rs
    symbols: [HnswIndex, HnswIndexConfig, parse_persisted_hnsw_dim, DEFAULT_MAX_ELEMENTS]
  - path: rust/index/src/hnsw_provider.rs
    symbols: [HnswIndexProvider, HnswIndex, HnswIndexFlusher, try_from_config]
---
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

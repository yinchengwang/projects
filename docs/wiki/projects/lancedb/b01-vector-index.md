---
project: lancedb
feature: vector-index
title: 向量索引家族与参数
page_type: feature
schema_version: 1
refs:
  - path: rust/lancedb/src/index/vector.rs
    symbols: [VectorIndex, IvfFlatIndexBuilder, IvfSqIndexBuilder, IvfPqIndexBuilder, IvfHnswPqIndexBuilder, num_partitions, num_sub_vectors, ef_construction, sample_rate]
  - path: rust/lancedb/src/index.rs
    symbols: [IndexType, IvfPq, IvfHnswPq, IndexBuilder]
---
## 一句话职责

用 builder 把 IVF 分区、PQ/SQ/RQ 量化与 HNSW 图组合成一族可配置的近似最近邻索引，并给出每种参数的真实语义。

## 机制是什么

LanceDB 的向量索引不是单一算法，而是**一族组合式 builder**，定义在 `rust/lancedb/src/index/vector.rs`：

- `IvfFlatIndexBuilder`：存储原始向量，按 IVF 分区；查询时先比较质心选分区，再在分区内搜原始向量；
- `IvfSqIndexBuilder`：用标量量化（SQ）压缩向量后做 IVF 分区；
- `IvfPqIndexBuilder`：用乘积量化（PQ）压缩，默认子向量数为维度除以 16（不能整除则除以 8），目的是让每个子向量 8 或 16 个值以用高效 SIMD；
- `IvfRqIndexBuilder`：RQ 量化，额外有 `num_bits`；
- `IvfHnswPqIndexBuilder` / `IvfHnswSqIndexBuilder` / `IvfHnswFlatIndexBuilder`：**IVF 分区内再为每分区建一张 HNSW 图**，兼顾 IVF 的粗粒度剪枝与 HNSW 的图搜索。

`VectorIndex` 是面向用户的轻量视图，只有 `columns`、`index_name`、`index_uuid` 三个字段；`new_from_format(manifest, index)` 从 Lance manifest 的 `IndexMetadata.fields` 反查 field_path，若 schema 里不存在就直接 `panic!`——**索引元数据与 schema 必须一致，这是硬不变量**。

参数通过三个宏注入 builder：`impl_distance_type_setter!`（距离类型）、`impl_ivf_params_setter!`（IVF 参数）、`impl_pq_params_setter!`（PQ 参数）、`impl_hnsw_params_setter!`（HNSW 参数）。**用宏而不是继承**，是因为 builder 之间共享同一批 setter 但字段集合不同。

`IndexType`（`rust/lancedb/src/index.rs`）把向量、标量、FTS 与插件索引统一成一个可 serde 反序列化的枚举：`IvfFlat/IvfSq/IvfPq/IvfRq/IvfHnswPq/IvfHnswSq/IvfHnswFlat`、`BTree/Bitmap/LabelList/Fm/ZoneMap/NGram/BloomFilter/RTree`、`FTS`（别名 `INVERTED`）、`Custom(String)` 与 `Unknown`。**别名是兼容层**：`IVF_PQ`、`BTREE`、`ZONE_MAP`、`NGRAM` 等旧写法都能解析。

## 怎么实现的

每个 builder 的 docstring 都把参数与算法步骤对应起来：

**IVF 参数组**（`impl_ivf_params_setter!`）：

- `num_partitions(u32)`：分区数，默认约为行数的平方根。注释明说「If this value is too large then the first part of the search (picking the right partition) will be slow. If this value is too small then the second part of the search (searching within a partition) will be slow.」——**两端都有代价**；
- `sample_rate(u32)`：kmeans 训练采样率，默认 256。训练向量总数是 `sample_rate * num_partitions`；
- `max_iterations(u32)`：kmeans 最大迭代数，默认 50。注释指出多数情况因收敛而用不到，只有不收敛时才起作用；
- `target_partition_size(u32)`：目标分区大小，越大越快但准确率越低。

**PQ 参数组**：`num_sub_vectors(u32)` 决定压缩程度，`num_bits(u32)` 决定码本位数；docstring 特别强调「Having 8 or 16 values per subvector allows us to use efficient SIMD instructions」，若维度不能被 8 整除就退化为 1 个子向量并明确警告「not ideal and will likely result in poor performance」。

**HNSW 参数组**：`num_edges(m)` 默认 20——「The higher the value the more accurate the search but the slower it will be」；`ef_construction` 默认 300——「This value should be set to a value that is not less than `ef` in the search phase」。

**距离类型**有一处很强的正确性要求（宏 docstring 原文）：「The metric type used to train an index MUST match the metric type used to search the index. Failure to do so will yield inaccurate results.」——**训练期与查询期的度量必须一致**，否则结果静默失真。

`IndexType::from_description` 处理「未知索引类型」：先尝试解析 `description.index_type()`，失败则检查第一个 segment 是否为系统索引（是则返回 `Unknown`），否则从 `index_details` 里取插件名，映射成 `Custom(plugin.name())`——**自定义插件索引在类型系统里保留原名，不丢信息**。

## 关键取舍

**源码事实：** `rust/lancedb/src/index/vector.rs`（517 行）定义 `pub struct VectorIndex { columns, index_name, index_uuid }` 与 `new_from_format`（schema 缺字段时 `panic!("field {field_id} of index {} must exist in schema")`）；`IvfFlatIndexBuilder` 默认 `distance_type: L2, num_partitions: None, sample_rate: 256, max_iterations: 50`；`num_partitions` docstring「If this value is too large then the first part of the search (picking the right partition) will be slow…too small…second part…slow」；`num_sub_vectors` docstring「Having 8 or 16 values per subvector allows us to use efficient SIMD instructions」；`ef_construction` 默认 300 且「should be set to a value that is not less than `ef` in the search phase」；距离类型宏「MUST match the metric type used to search the index. Failure to do so will yield inaccurate results.」`rust/lancedb/src/index.rs`（743 行）的 `IndexType` 含 7 个 Ivf* 变体、8 个标量变体、`FTS`（别名 `INVERTED`）、`Custom(String)`、`Unknown`。

**架构推论：** 「组合式 builder（IVF + 量化 + HNSW）」让索引族覆盖不同内存/精度/延迟点，代价是参数空间变大——**训练度量与查询度量不一致会静默失真**就是这种代价的具体表现。

**架构推论：** 「分区数默认取行数平方根」是经验折中：分区太少则分区内扫描慢，太多则质心选择慢。

**架构推论：** 「PQ 偏好 8/16 值子向量」说明算法参数受硬件 SIMD 约束——**参数文档必须暴露硬件层面的理由**，否则用户无从理解为何不能随意取值。

**架构推论：** 「插件索引保留原名」让自定义索引在类型层可枚举、可回显，避免被统一压成 `Unknown` 丢失信息。

**而有一处主核明显更强：索引类型与状态要能被系统表查询。** PG 有 `pg_index.indisvalid` / `pg_class.relam`，能回答「索引是什么类型、构建是否完成」；主核 `engine/db/src/spi/index_am.h` 用访问方法抽象统一索引族；LanceDB 的 `IndexType` 只在 Rust 枚举里，运行时不能通过 SQL 查询所有索引的参数与构建状态。

对 agent 工程最直接的价值有五条。其一，**「组合式 builder 而非算法单选」**：agent 检索可组合分区、量化与图策略。其二，**「参数文档写清两端代价」**：agent 的调参建议要可解释。其三，**「硬件约束写进文档」**：SIMD 这类底层理由必须可见。其四，**「训练/查询度量必须一致」**：agent 的索引与查询配置要在类型层绑定。其五，**「索引类型与状态可查询」**：agent 要能回答「现在有哪些索引、是否可用」。**

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `rust/lancedb/src/index/vector.rs` | `VectorIndex` | 索引的用户视图（列/名称/UUID） |
| `rust/lancedb/src/index/vector.rs` | `IvfFlatIndexBuilder` / `IvfSqIndexBuilder` | IVF + 原始/SQ 向量 |
| `rust/lancedb/src/index/vector.rs` | `IvfPqIndexBuilder` / `IvfRqIndexBuilder` | PQ/RQ 量化索引 |
| `rust/lancedb/src/index/vector.rs` | `IvfHnswPqIndexBuilder` 等三个 | 分区内 HNSW 图索引 |
| `rust/lancedb/src/index/vector.rs` | `num_partitions` / `num_sub_vectors` / `ef_construction` | 核心参数 setter |
| `rust/lancedb/src/index.rs` | `IndexType` / `IndexBuilder` | 索引类型枚举与构建入口 |

## 参考

- [LanceDB 向量索引文档](https://docs.lancedb.com/guides/indexing)
- [LanceDB 源码：index/vector.rs](https://github.com/lancedb/lancedb/blob/main/rust/lancedb/src/index/vector.rs)
- [HNSW 论文（arXiv:1603.09320）](https://arxiv.org/abs/1603.09320)
- [PostgreSQL `pg_index` 文档](https://www.postgresql.org/docs/current/catalog-pg-index.html)

## 与主核 / AI 的关系

LanceDB 的索引家族与主核（多模态数据库内核 `engine/db/`）在「**同一份数据上如何挂载不同访问方法**」这个问题上同构。

**「IVF/PQ/HNSW builder 族」在主核里有精确对应：向量模态的访问方法抽象。** `engine/db/src/modalities/vector/vindex.h` / `hnsw_am.h` 与 `engine/db/src/spi/index_am.h` 把索引表达成可替换的访问方法（AM），与 LanceDB 用不同 builder 生成不同索引类型是同一抽象层次。

**「训练/查询度量必须一致」在主核里有对应：算子注册时的类型契约。** 主核的 `index_am` 与 SQL 函数注册都要求比较函数与索引类型匹配——**错配会产出错误结果而非报错**，与 LanceDB 的静默失真同构。

**「插件索引保留原名 `Custom(String)`」在主核里有对应：模态扩展时的命名注册。** PG 的 `pg_am` 是「访问方法可枚举」的系统表；主核用 `db_<模态>_<动作>` 前缀的公开 API 区分不同模态。

**「buffer pool 页 vs IVF 分区」**：主核 `engine/db/src/storage/page.c` 以页为 I/O 与缓存单元；LanceDB 的 IVF 分区是索引层的逻辑分组，底层仍由列存分片承载——**分区是检索剪枝单元，页是存储换入单元，两者不在同一层**。

**「索引状态可查询」是主核/ PG 更强的一处。** PG 的 `pg_index.indisvalid` 能回答索引是否构建完成，`EXPLAIN ANALYZE` 能回答查询是否真的用了索引；LanceDB 的 `IndexType` 只描述类型，不提供构建状态与命中统计的可查询视图。

对 agent 工程最直接的价值有五条。其一，**「组合式 builder」**：检索策略可组合而非单选。其二，**「参数两端代价写清楚」**：调参建议要能解释。其三，**「硬件约束入文档」**：SIMD 等底层理由要可见。其四，**「训练/查询度量类型绑定」**：防止静默失真。其五，**「索引状态可查询」**：agent 要能回答索引是否可用、是否被命中。**

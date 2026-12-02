---
project: qdrant
feature: sparse-inverted-index
title: 稀疏向量与倒排索引
page_type: feature
schema_version: 1
refs:
  - path: lib/sparse/src/index/inverted_index/mod.rs
    symbols: [InvertedIndex, INDEX_FILE_NAME, get_batch]
  - path: lib/sparse/src/index/posting_list.rs
    symbols: [PostingList]
---
## 一句话职责

用「维度 id → posting list」的倒排表存稀疏向量，给每个 posting 元素附带权重与「后续最大权重」以支持提前剪枝。

## 机制是什么

稠密向量走 HNSW + `VectorStorageEnum`，稀疏向量（只有少量非零维度）走完全不同的路径——`lib/sparse/` crate 的倒排索引。核心抽象是 `InvertedIndex` trait（`inverted_index/mod.rs`，174 行）：

- 数据文件的名字是常量 `INDEX_FILE_NAME = "inverted_index.dat"`。注释解释：旧格式（Qdrant ≤1.9 / sparse ≤0.1.0）没有版本文件，为了区分「旧格式」与「当前格式写了一半的索引」，文件名从 `inverted_index.data` 改成 `inverted_index.dat`。
- `is_cold()` 表示索引是否「冷打开」（留在磁盘上按需换入，读会落盘）；堆上数据与打开时就 populate 的 mmap 返回 false。
- `open_ro` / `open_rw` 两个入口，后者可能做迁移写。
- `get_batch` 按一批 `(user_data, DimOffset)` 取 posting list 迭代器，配合 `Blink` arena 批量访问——这是与 HNSW 层对接的接口。

实现有四种：`InvertedIndexRam`（内存，不持久化，`save()` 直接 panic）、`InvertedIndexCompressedImmutableRam`、`InvertedIndexCompressedMmap`、`inverted_index_ram_builder`。内存版 `InvertedIndexRam`（`inverted_index_ram.rs`，388 行）把 posting 列表拍平成一个 `Vec<PostingList>`，空缺维度填空列表，并预计算 `vector_count`（避免遍历 posting 统计）与 `total_sparse_size`。

**posting 元素有两种**（`posting_list_common.rs`，93 行）：`PostingElement`（`record_id` + `weight`）与 `PostingElementEx`（多一个 `max_next_weight` 字段）。后者是稀疏搜索剪枝的关键：记录「本 posting list 后续元素的最大权重」，如果当前累积分数已经低于「剩余最大可能贡献」，就可以停止扫描。

## 怎么实现的

**`PostingList`（`posting_list.rs`，675 行）** 是一个有序容器，元素按 `record_id` 升序。核心方法有 `upsert` / `delete`，以及供查询用的迭代器 `PostingListIterator`。

**`PostingListIter` trait** 定义了稀疏搜索热路径的全部原语：`peek()`（看下一个元素）、`skip_to(record_id)`（跳到 ≥ id 的位置，找不到就前移到第一个更大 id）、`skip_to_end()`、`len_to_end()`、`current_index()`、`for_each_till_id(id, ctx, f)`（遍历到 id 为止）、`reliable_max_next_weight()`（该迭代器能否相信 `max_next_weight`）。这些原语让搜索层能「多路归并 + 提前终止」：对查询向量的每个非零维度各开一个迭代器，用 `skip_to` 同步推进到相同 record_id，累加 weight 乘积。

**`max_next_weight` 的维护**在 `PostingElementEx::new` 里初始化为 `DEFAULT_MAX_NEXT_WEIGHT = f32::NEG_INFINITY`，注释说「Needs to be updated at insertion time」——插入新元素时，需要回溯更新前面元素的 `max_next_weight`，保证它确实是后缀最大值。这是用「写入时多花一点」换「查询时大量剪枝」。

**`remove` 用 `saturating_sub`** 更新 `total_sparse_size` 与 `vector_count`（`inverted_index_ram.rs`）：删一个不在索引里的旧向量不会下溢。注释说明 `vector_count` 预计算是为了「avoid having to traverse the posting lists」。

**`from_ram_index_impl` 对 RAM 版只是 `ram_index.into_owned()`**——内存索引到内存索引的「转换」是零拷贝（Cow 已拥有时不复制）。而持久化版本（`InvertedIndexCompressedMmap`）才会真正写 `inverted_index.dat`。

## 关键取舍

**源码事实：** `lib/sparse/src/index/inverted_index/mod.rs`（174 行）中 `INDEX_FILE_NAME = "inverted_index.dat"`，注释解释改文件名是为了区分旧格式与写了一半的新格式；`is_cold()` 的 docstring 定义「left on disk and paged in on demand」。inverted_index_ram.rs（388 行）的 `save()` / `open_rw_impl()` 都直接 panic，注释「InvertedIndexRam is never persisted」；`vector_count` 的注释是「pre-computed on build and upsert to avoid having to traverse the posting lists」。posting_list_common.rs（93 行）的 `PostingElementEx::new` 把 `max_next_weight` 初始化为负无穷并注明插入时更新。

**架构推论：** 「改文件扩展名区分格式」是**用命名约定替代版本头**：简单但脆弱，无法表达多选题，只够区分「有版本/无版本」两态。

**架构推论：** 「RAM 索引禁止持久化」把**内存/磁盘实现在类型层彻底分离**：调用方通过 `InvertedIndex` trait 统一使用，但错误用法在编译期/运行期立刻暴露，而不是静默产生半成品文件。

**架构推论：** 「`max_next_weight` 后缀最大值」是**用写入时维护换查询时剪枝**：与 HNSW 的 `lower_bound()` 剪枝是同一思想在不同数据结构上的体现。

**架构推论：** 「按 Blink arena 批量取 posting」把**临时内存分配收敛到 arena**，避免热路径上反复分配——与 HNSW 的 `VisitedPool` 池化同构。

**而有一处主核明显更强：「索引格式版本要能被显式识别与迁移」。** qdrant 用文件名从 `.data` 改 `.dat` 来区分新旧格式，是一种隐式约定；PG 有 `pg_control` 的 `PG_VERSION` 与 `server_version_num`，能明确知道数据目录属于哪个版本并拒绝不兼容打开——**「格式版本显式可查」在主核里是一等公民，在 qdrant 里靠文件名技巧。**

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `lib/sparse/src/index/inverted_index/mod.rs` | `InvertedIndex` | 倒排索引 trait（174 行） |
| `lib/sparse/src/index/inverted_index/mod.rs` | `INDEX_FILE_NAME` / `get_batch` | 格式名与批量取 posting |
| `lib/sparse/src/index/inverted_index/inverted_index_ram.rs` | `InvertedIndexRam` | 内存倒排索引（388 行） |
| `lib/sparse/src/index/posting_list.rs` | `PostingList` | posting 有序容器（675 行） |
| `lib/sparse/src/index/posting_list_common.rs` | `PostingElementEx` | 带 `max_next_weight` 的元素 |

## 参考

- [Qdrant 源码仓库](https://github.com/qdrant/qdrant)
- [Qdrant 文档：稀疏向量](https://qdrant.tech/documentation/concepts/vectors/#sparse-vectors)
- [信息检索倒排索引综述](https://en.wikipedia.org/wiki/Inverted_index)

## 与主核 / AI 的关系

稀疏倒排索引对应主核的**全文索引 / GIN 索引**能力。

**`InvertedIndex` 的 `get_batch`** 对应 PG 的 GIN 索引 `gin_extract_query` + consistent 函数：按查询词批量取 posting list，再逐项判定匹配。

**`max_next_weight` 后缀最大值**对应 PG GIN 的 `gin_tidbitmap` 与 bitmap 合并时的成本估算：用摘要信息提前淘汰不可能的候选，减少回表。

**`is_cold()` 与 mmap 变体**对应 PG 的 `pg_class.relpages` / `pg_stat` 的数据冷热区分与 `effective_cache_size` 参数——**规划器要知道数据在内存还是磁盘**。

**`vector_count` / `total_sparse_size` 预计算**对应 PG 的 `pg_class.reltuples` / `pg_relation_size`——**元数据预先统计，避免每次遍历全量数据**。

**「格式版本靠文件名区分」的差距**对应 PG 的 `pg_control` 版本头和 `pg_upgrade` 的显式迁移协议——**版本要显式可查、可迁移**。

对 agent 工程最直接的价值有五条。其一，**「稀疏与稠密走不同索引」**——agent 的关键词检索与语义检索要分开建索引。其二，**「后缀最大值剪枝」**——agent 的多路归并检索要有提前终止条件。其三，**「内存/磁盘实现类型分离」**——agent 的存储后端别混用错误。其四，**「元数据预计算」**——agent 的统计量（数量/大小）要缓存，别每次全扫。其五，**「格式版本显式化」**——agent 的持久化数据要有明确版本号，别靠文件名猜。

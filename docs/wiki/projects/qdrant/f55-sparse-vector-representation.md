---
project: qdrant
feature: sparse-vector-representation
title: 稀疏向量表示：SparseVector 的 indices 与 values
page_type: feature
schema_version: 2
refs:
  - path: lib/sparse/src/common/sparse_vector.rs
    symbols: [SparseVector, RemappedSparseVector, double_sort, score_vectors, sort_by_indices, is_sorted, cut, combine_aggregate, validate_sparse_vector_impl]
  - path: lib/sparse/src/common/types.rs
    symbols: [DimId, DimId64, DimOffset, DimWeight]
  - path: lib/segment/src/data_types/vectors.rs
    symbols: [VectorInternal, VectorRef, Sparse, preprocess, similarity_cost]
  - path: lib/segment/src/vector_storage/sparse/stored_sparse_vectors.rs
    symbols: [StoredSparseVector, serialize_indices, deserialize_indices]
  - path: lib/segment/src/vector_storage/query_scorer/sparse_custom_query_scorer.rs
    symbols: [SparseCustomQueryScorer, new, score]
  - path: lib/segment/src/index/sparse_index/indices_tracker.rs
    symbols: [IndicesTracker, register_indices, remap_index, remap_vector]
---

# 稀疏向量表示：SparseVector 的 indices 与 values

## 先讲个场景

词袋模型里一篇文档通常只有几百个词，而词典有几十万维。若按稠密向量存，每个点都要为几十万维各留一个浮点数，即使其中九成九是零。稀疏向量的做法相反：只记下"哪几维非零"和"这几维的值是多少"——两列等长的数组，一个存下标，一个存值。一篇 300 词的文档就只有 300 个下标和 300 个值，而不是几十万个零。

qdrant 的稀疏向量类型是 `SparseVector`，只有 `indices: Vec<DimId>` 与 `values: Vec<DimWeight>` 两个字段；`DimId` 是 u32 下标，`DimWeight` 是 f32 权重。这个表示贯穿整条稀疏检索链：写入时它被校验、排序、落盘；打分时它按有序下标做双指针归并；建倒排时每个下标成为一个词项。理解这一页要抓住三点：为什么下标必须有序且唯一、排序在哪几处发生、以及稠密行与稀疏双列在同一个点上差多少空间。下标有序不是可选优化，而是双指针归并的前提；下标唯一则是构造期硬约束，重复会被直接拒绝。

<figure class="wiki-viz" data-viz="qdrant-sparse-dual-column-layout" data-kind="array-segments" data-title="下标与值双列并列的分段存储布局"></figure>

## 一句话职责

用两条等长数组 `indices`（非零维下标）与 `values`（对应权重）表示一个向量，只存非零维度、按下标升序排列且下标唯一，让打分能用双指针归并、存储能省掉所有零维。

## 机制是什么

### 它解决什么

**第一，省掉零维。** 稀疏表示的空间正比于非零个数，而不是总维度。词向量、BM25 向量这类长尾分布的数据，非零维通常只占总维度的百分之一甚至更少，两列数组比同维度的稠密行省一到两个数量级。

**第二，让打分变成有序归并。** `score_vectors` 用两个游标 `i`、`j` 分别扫两个向量的 indices：下标小的一方前进，相等时把两个 values 相乘累加进 score。只有两边都有序，这个 O(nnz_a + nnz_b) 的双指针才能成立；无序就得两两比对，退化成平方级。

**第三，把"下标相等才算重叠"写进语义。** `score_vectors` 用 `overlap` 标记是否至少有一维相等，没有任何重叠就返回 `None` 而不是 0。这让倒排检索能区分"完全相同但分是 0"与"根本没命中"两种情况。

### 它不解决什么

- **不在写入时剔除零值。** 源码里没有"把 value=0 的维度删掉"的步骤——调用方只把非零维放进两列数组；零维从一开始就不在数组里。零值权重若被显式传进来，仍会作为一个下标占位参与打分（乘出来是 0）。
- **不在构造时强制排序。** `SparseVector::new` 只校验两列等长且下标唯一，允许乱序；排序由 `sort_by_indices` 显式做，或由写入路径的 `preprocess` 补做。
- **不在这里做 IDF 加权。** 词权变换由 Modifier 决定（见后续页），这一层只管表示与基本点积。
- **不固定维度。** 稠密向量声明一个全局维度，稀疏向量的"维度"由出现过的最大下标隐含决定，每个点的非零个数可以完全不同。

### 上下游是谁

- **类型层**：`lib/sparse/src/common/types.rs` 定义 `DimId=u32`、`DimId64=u64`、`DimOffset=u32`、`DimWeight=f32`。
- **表示层**：`lib/sparse/src/common/sparse_vector.rs` 的 `SparseVector` 与 `RemappedSparseVector`（后者用段内局部下标）、`double_sort`、`score_vectors`、`validate_sparse_vector_impl`。
- **向量分派层**：`lib/segment/src/data_types/vectors.rs` 的 `VectorInternal::Sparse` 与 `preprocess`；`SparseCustomQueryScorer` 在构造查询时把 query 排序。
- **落盘层**：`stored_sparse_vectors.rs` 把下标提升为 u64 后 `double_sort`，再用 `delta_pack` 差分压缩成字节。
- **倒排层**：`IndicesTracker` 把全局 `DimId` 映射成段内 `DimOffset`，重映射后也 `sort_by_indices`。

<figure class="wiki-viz" data-viz="qdrant-sparse-normalize-steps" data-kind="step-machine" data-title="写入前排序去重非零的规范化推进"></figure>

## 数据结构长什么样

### SparseVector 与它的校验

`SparseVector` 派生 `Debug, PartialEq, Clone, Default, Serialize, Deserialize, JsonSchema`，字段只有 `indices: Vec<DimId>` 与 `values: Vec<DimWeight>`。`validate_sparse_vector_impl` 检查两件事：两列长度必须相等，否则 `values` 报 "must be the same length as indices"；`indices` 必须唯一（`indices.iter().unique().count() == indices.len()`），否则报 "must be unique"。乱序是合法的——测试 `not_sorted = SparseVector::new(vec![1,3,2], ...)` 断言 `is_ok()`。这说明"唯一"是构造期硬约束，"有序"是打分期前置条件，两者被刻意分开。

`Hash` 实现把下标直接 hash，把值先包成 `OrderedFloat` 再 hash——因为 f32 不能直接 hash，包一层后才能把向量当哈希表键。`Blob` 实现用 bincode 序列化整结构，供 blobstore 存取。

### double_sort：按第一列给第二列重新排队

`double_sort<T: Ord+Copy, V: Copy>(indices, values)` 先检查 `indices.array_windows().all(|[a,b]| a<b)`，已严格升序就直接返回（快速路径）。否则把 `(index, value)` 两两 zip 成元组，按 index `sort_unstable_by_key`，再写回两列。它同时服务于 `SparseVector::sort_by_indices` 与 `RemappedSparseVector::sort_by_indices`，也是落盘压缩前的统一入口。注意它排序但不去重——重复下标留给构造期的 `validate` 拒绝。

### score_vectors：双指针点积

`score_vectors(self_indices, self_values, other_indices, other_values) -> Option<ScoreType>` 初始化 `score=0.0`、`overlap=false`、两个游标 i/j。循环里比较两边当前下标：小者前进；相等时 `overlap=true`，`score += self_values[i] * other_values[j]`，两边一起前进。任一边走完就结束，`overlap.then_some(score)` 收尾。`SparseVector::score` 与 `RemappedSparseVector::score` 都调用它，并在 debug 构建里 `debug_assert!(self.is_sorted())`——排序是调用方的责任，函数本身不检查。

### RemappedSparseVector：段内局部下标

`RemappedSparseVector` 与 `SparseVector` 字段相同，但 `indices` 的类型是 `DimOffset`（u32）而不是 `DimId`。`DimId` 是全局词项编号，`DimOffset` 是段内词表的位置——倒排索引按连续的偏移编号开表，因此入段前要把全局 id 映射成局部 offset。`IndicesTracker::remap_vector` 遍历输入的每个 dim，能映射的写到输出前部，映射不到的直接过滤掉，最后 `truncate` 并 `sort_by_indices`。

### cut 与 combine_aggregate：两个派生操作

`cut(top_dims)` 按权重绝对值从大到小保留前 N 维（同权重时下标小者优先），再把结果重新按下标排序——用于限制查询维度数（`max_sparse_dims`）。`combine_aggregate(other, op)` 对两个稀疏向量做逐下标运算：先把两边各自按需排序（用 `Cow` 避免已排序时的拷贝），然后双指针归并，一边有而另一边没有的维用 `op(x, 0.0)` 或 `op(0.0, y)` 处理。结果保持有序且通过 `validate`。

### similarity_cost：稀疏的代价按非零数计

`VectorInternal::similarity_cost()` 对稠密返回 1，对稀疏返回 `sparse.indices.len().div_ceil(SPARSE_DIMS_COST_UNIT)`——打分代价按非零维的规模折算，而不是按总维度。这解释了为什么高维长尾数据用稀疏表示不仅省空间，也省计算。`Blob` 实现用 bincode 把整结构序列化成字节，供 blobstore 按 blob 读写；`Hash` 把下标直接 hash、把值包成 `OrderedFloat` 再 hash，因为 f32 本身不能 hash——包一层后稀疏向量才能当哈希表的键。`TryFrom<Vec<(u32,f32)>>` 提供从下标权重对构造向量的入口，内部仍走 `new` 的校验。这些配套实现都不改变"双列只存非零"的核心，但让结构能接入段的文件与查询体系。

<figure class="wiki-viz" data-viz="qdrant-sparse-space-scale" data-kind="space-scale" data-title="稠密行与稀疏双列同点占用比例缩放图"></figure>

## 怎么实现的

### 第一步：外部输入构造与校验

用户写入稀疏向量时，`SparseVector::new(indices, values)` 构造并调 `validate`。校验只管等长与唯一，不管有序——这是有意的：外部 JSON 数组的顺序不该被强制，排序留到进入打分路径前。若用户传了重复下标，`validate` 返回 `ValidationErrors`，写入被拒。

### 第二步：写入路径补排序

`VectorInternal::preprocess()` 在稀疏分支检查 `if !sparse.is_sorted() { sparse.sort_by_indices(); }`。`is_sorted` 用 `windows(2).all(|w| w[0] < w[1])` 判断严格升序。这一步把外部可能乱序的输入规整为有序，之后所有读路径都能假设下标递增。

### 第三步：查询侧也排序

`SparseCustomQueryScorer::new` 用 `TransformInto::transform(query, &|mut vector| { vector.sort_by_indices(); Ok(vector) })` 把查询向量规整为有序。无论是直接传稀疏查询还是经变换得到，打分器拿到的 query 都是有序的——双指针归并的前提在两侧都成立。

### 第四步：落盘时排序加差分压缩

`StoredSparseVector::from(&SparseVector)` 把 `DimId` 提升为 `DimId64`（u64），拷贝 values，调 `double_sort` 排序，再用 `delta_pack` 把有序下标差分编码成 `Vec<u8>`。反序列化时 `delta_unpack` 还原 u64 下标，再逐个 `DimId::try_from` 转回 u32——超出 u32 范围的视为损坏。差分编码的前提正是下标有序：有序时相邻差值小，位打包省空间；无序时差值大，压缩失效。

### 第五步：全局 id 映射到段内 offset

`IndicesTracker` 维护 `map: AHashMap<DimId, DimOffset>`。`register_indices` 遍历向量下标，每个未见过的全局 id 分配 `map.len()` 作为新 offset。`remap_vector` 把输入向量每个下标查表换成 offset，查不到的直接丢弃（该维在当前段不存在），随后排序。这样倒排索引只需处理连续的局部编号。

### 第六步：打分走双指针

`SparseCustomQueryScorer::score` 调 `example.score(v)`，最终落到 `score_vectors` 的双指针循环。两边都按序前进，只有下标相等才累乘。硬件计数 `hw.cpu(v.indices.len() + example.indices.len())` 按两边非零数计代价；冷存储还额外计 `vector_io_read`。无重叠时 `score_vectors` 返回 None，`unwrap_or(0.0)` 转成 0 分。

### 第七步：限制查询维度

`cut(top_dims)` 在查询侧把维度限制到权重最大的 N 个：用 `select_nth_unstable_by` 按 `(绝对值降序, 下标升序)` 选出前 N，再 `sort_by_indices` 恢复有序。`VectorQueryContext::with_max_sparse_dims` 把这个上限带进查询上下文，长查询因此能截断到最关键的若干维，既省计算又不改变排序前提。

### 第八步：变换与融合中的有序性

`combine_aggregate` 用 `Cow` 处理已排序与未排序两种输入：未排序的克隆后排序，已排序的直接借用。逐下标归并时，"一边缺维"用 `op(x, 0.0)` 补齐——这正是稀疏语义下"零维不占位"的体现：参与运算时按零处理，但不真的在数组里存零。结果 `debug_assert!(result.is_sorted())`，保证下游继续用双指针。

### 空间账的具体数字

假设总维度 100 万、每点非零 200 维。稠密行是 100 万 × 4 字节 = 4 MB；稀疏双列是 200 × 4（下标）+ 200 × 4（值）= 1.6 KB，再经差分压缩下标后更小——相差约 2500 倍。即便总维度只有 1 万、非零 200，稀疏也有约 25 倍优势。正是这个量级差让词向量类数据必须用稀疏表示：稠密行里 99.98% 的字节都在存零。

## 一次操作里数据怎么变

### 一条稀疏向量从写入到打分

用户写入 `{indices:[9,2,7,2], values:[...]}`（故意乱序且重复）→ `SparseVector::new` 校验发现重复下标，写入被拒。改成 `{indices:[9,2,7], values:[0.5,0.3,0.8]}` → 校验通过但保持乱序 → `preprocess` 发现未按升序，调 `sort_by_indices` 变成 indices `[2,7,9]`、values `[0.3,0.8,0.5]` → 入段后 `IndicesTracker::remap_vector` 把全局 id 映射成局部 offset（查不到的维丢弃），再排一次序 → 落盘时 `double_sort` + `delta_pack` 把下标压成差分字节。查询时 query 经 `SparseCustomQueryScorer::new` 排序 → 双指针归并算出点积。

### 一个重复下标的输入

`indices=[1,2,3,2]` 且 `values` 等长：`validate_sparse_vector_impl` 里 `unique().count()=3 != len=4`，`values` 之外 `indices` 报 "must be unique"，构造返回 Err。qdrant 选择在入口拒绝，而不是静默合并——合并会让调用方以为写入成功却得到不同结果。

### 零值的去向

用户传 `indices=[5], values=[0.0]`：校验通过（等长、唯一），这个维度会作为一个真实条目参与打分——`score_vectors` 里相乘得 0，对总分无贡献但占一次下标比对。源码没有"剔除零值"的步骤；零维的省空间来自调用方根本不把它们放进数组，而不是写入时清理。

### 两向量无重叠

查询 `[1,2,3]`，文档 `[4,5,6]`：双指针一路比较，i/j 各自走到末尾，一次相等都没有，`overlap=false`，`score_vectors` 返回 `None`。`SparseCustomQueryScorer` 的 `unwrap_or(0.0)` 把它变成 0 分——这个点被召回候选但分为 0，不会进 Top-k。反过来查询 `[1,2,3]` 与文档 `[2,3,9]`：下标 2、3 各命中一次，只累加这两维的乘积，文档独有的 9 与查询独有的 1 都不参与打分。这正是稀疏点积"只算共同非零维"的含义，也是双指针相比逐维稠密相乘省下的工作。

### 一次维度裁剪

查询有 500 个非零维，`max_sparse_dims=50`：`cut(50)` 按权重绝对值排序取前 50，再按下标升序重排。后续打分只扫 50 维而非 500 维，且下标依旧有序，双指针前提不变。反过来若不裁剪，长查询的 500 个游标要与每个候选点的非零表归并，`similarity_cost` 折算出的代价会成倍上升——这就是 `max_sparse_dims` 作为"留几个最值钱的词"旋钮的意义。

### 一次融合里的零维补齐

假设要把查询向量与另一个向量逐下标相加（`combine_aggregate` 的 `op` 为加法）：查询 `[1:0.2, 3:0.5]`，另一向量 `[2:0.4, 3:0.1]`。两边都已排序 → 双指针归并 → 下标 1 只在左边，写入 `op(0.2, 0.0)=0.2`；下标 2 只在右边，写入 `op(0.0, 0.4)=0.4`；下标 3 两边都有，写入 `op(0.5, 0.1)=0.6`。结果是 `[1:0.2, 2:0.4, 3:0.6]`，仍有序且通过 `validate`。注意"缺维按零补齐"只发生在运算瞬间——零从不被写回数组，这正是稀疏语义的核心：零维不占位。

## 关键取舍

**校验唯一 vs 静默合并。** 重复下标在构造期被拒，而不是合并权重。好处是错误显式暴露；代价是调用方必须自己保证唯一。qdrant 选了"宁可报错也不悄悄改数据"。

**构造不排序 vs 打分前排序。** `new` 允许乱序，把排序推到 `preprocess` 与查询构造。这样外部输入的原始顺序被保留到最后一刻，而所有读路径仍能用双指针——用两处显式排序换来了下游的 simplicity。

**全局 id vs 段内 offset。** 存全局 `DimId` 便于跨段对齐，建倒排时却要连续的 `DimOffset`。`IndicesTracker` 承担映射，代价是每段多一张哈希表，换来倒排表能用数组下标直达。

**不存零 vs 存零再压缩。** 稀疏表示根本不存零维，省掉的是绝大部分空间；代价是任何"零维存在但权重为 0"的语义都无法表达——如果想表达"这一维我考虑过但权重为零"，稀疏格式做不到。

**下标 u32 vs u64。** 内存里用 `DimId=u32` 省空间，落盘时提升为 `DimId64=u64` 再差分压缩，反序列化时检查能否转回 u32。用更宽的中间类型避免压缩时的溢出，同时保持对外的 u32 契约。

## 边界与常见误解

- **以为 `SparseVector::new` 会排序。** 不会。它只校验等长与唯一；测试明确允许乱序构造。排序发生在 `sort_by_indices`、`preprocess` 与 `SparseCustomQueryScorer::new`。
- **以为写入时会剔除 value=0 的维度。** 不会。源码没有剔除零值的步骤；零维之所以不占空间，是因为调用方根本不把它们放进数组。显式传进来的 0.0 会作为一个条目参与打分。
- **以为重复下标会被合并。** 不会。`validate_sparse_vector_impl` 直接拒绝重复下标，写入失败。
- **以为 `score` 能在乱序向量上工作。** 不能。`score_vectors` 用双指针，要求两边有序；debug 构建里 `debug_assert!(is_sorted())`。乱序调用在发布构建里可能给出错误结果而非报错。
- **以为无重叠返回 0。** 返回 `None`——`score_vectors` 用 `overlap` 区分"没命中"与"命中但分是 0"，调用方决定是否 `unwrap_or(0.0)`。
- **以为稀疏向量的维度是固定的。** 不是。总维度由出现过的最大下标隐含决定，每个点的非零个数与下标集合都不同；稠密向量才有全局固定维度。
- **以为落盘直接序列化 u32 下标。** 不是。`StoredSparseVector` 先提升为 u64、排序、`delta_pack` 差分压缩，读取时 `delta_unpack` 再 `DimId::try_from` 检查范围。
- **以为 `DimId` 与 `DimOffset` 是一回事。** 不是。`DimId` 是全局词项编号，`DimOffset` 是段内局部编号；`IndicesTracker::remap_vector` 负责映射并过滤段内不存在的维。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `lib/sparse/src/common/sparse_vector.rs` | `SparseVector` / `double_sort` / `score_vectors` / `validate_sparse_vector_impl` | 双列结构、排序、双指针打分与校验 |
| `lib/sparse/src/common/types.rs` | `DimId` / `DimOffset` / `DimWeight` | 下标与权重的类型别名 |
| `lib/segment/src/data_types/vectors.rs` | `VectorInternal` / `preprocess` / `similarity_cost` | 向量分派、写入前排序与代价估算 |
| `lib/segment/src/vector_storage/sparse/stored_sparse_vectors.rs` | `StoredSparseVector` / `delta_pack` | 下标差分压缩落盘 |
| `lib/segment/src/vector_storage/query_scorer/sparse_custom_query_scorer.rs` | `SparseCustomQueryScorer` | 查询排序与打分入口 |
| `lib/segment/src/index/sparse_index/indices_tracker.rs` | `IndicesTracker` / `remap_vector` | 全局 id 到段内 offset 的映射 |

## 参考

- [Qdrant 源码仓库](https://github.com/qdrant/qdrant)：`lib/sparse/src/common/sparse_vector.rs` 的直接出处。
- [稀疏矩阵与 CSR 格式](https://en.wikipedia.org/wiki/Sparse_matrix)：两列数组表示的经典背景。
- [Qdrant 稀疏向量文档](https://qdrant.tech/documentation/concepts/vectors/#sparse-vectors)：用户侧稀疏向量的声明方式。

## 与主核 / AI 的关系

主核（`engine/db/`）要给 agent 的词向量或 BM25 检索加稀疏能力，这一页给出四条可迁移经验。

1. **只存非零维是最大的空间杠杆。** 高维长尾数据用两列数组，空间正比于非零数而非总维度；差别不是百分比，而是几个数量级。
2. **有序是打分算法的前提，不是可选项。** 把"下标严格升序"作为读路径契约，在写入与查询两端各做一次排序，换来 O(nnz) 的双指针归并。
3. **重复与乱序要分开处理。** 重复下标在入口拒绝（数据完整性），乱序在入口接受但使用前规整（灵活性）；把两种"不规矩"区别对待，比一刀切更清晰。
4. **全局 id 与段内 offset 要显式分层。** 用一张映射表把两者分开，既保留跨段对齐能力，又让倒排表能用连续下标直达。

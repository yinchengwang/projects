---
project: usearch
feature: norms-column-inline
title: 范数列：补偿和与平方和
page_type: feature
schema_version: 2
refs:
  - path: include/usearch/dense/types.hpp
    symbols: [vector_norms, dot_result_type_, dtype_of]
  - path: include/usearch/dense/ram_metric.hpp
    symbols: [convert_to_distances, euclidean_from_dot, angular_from_dot, inner_product_distance_, quads_compensated, invoke_dense_norms_, convert_to_distances, invoke_scores_, reduce_accumulators, vector_norms]
  - path: include/usearch/dense/ram_index.hpp
    symbols: [stores_norms, norms, norm_for, norm_ref_for, create_next_chunk, load_plan_t, memory_usage, norms_]
  - path: include/usearch/dense/shard_checkpoints.hpp
    symbols: [shard_norms_dtype, norms_column_name_k, norms_column_shape_k, norms_column_of]
  - path: include/usearch/dense/nvme_index.hpp
    symbols: [stores_norms_, norms_]
---

# 范数列：把和与平方和放在同一列

## 先讲个场景

假设你要用 USearch 在百万级向量上同时跑三种度量：内积、角距、欧氏。每次点积之后都要把结果「定型」成距离。最直觉的做法是给三种距离各写一套定型：角距把两向量归一化再算点积，欧氏逐维相减平方求和。但这两个定型都需要一次额外的逐维计算——如果只从一个点积出发，推算的算术量就从每个距离 `O(D)` 变成 `O(D)` 加一个常数。

USearch 把这种逐维计算从聚焦的热路径挪到了**插入时刻**。每个向量只算一次丢两块数：元素和 `sum` 与平方和 `sumsq`，合起来构成 `vector_norms<dot_result_type_>`。前者在 i8 VNNI 补偿型 kit 的 finalize 阶段用来减掉指令偏差，后者让角距与欧氏只需一个常数次收尾就把 `dot` 变成距离。代价是每节点多一列 8 字节（f32/i32 标量时），行宽因此略增；收益是查询时对每个候选都少算一次逐维平方。这一页就讲这一列为什么必须和向量行同生共死：它在 chunk 的哪一段、什么条件下才被分配、缺失时怎么回落、以及 `sum` 与 `sumsq` 到底分别用在哪儿。

<figure class="wiki-viz" data-viz="usearch-norms-euclidean-derivation-flow" data-kind="flow-chart" data-title="从点积与两范数推导欧氏距离的流程"></figure>

## 一句话职责

`dense/types.hpp` 的 `vector_norms<dot_result_type_>` 只有 `sum` 与 `sumsq` 两个同宽字段，它把「和」「和平方」固化成一个 8 字节（i32/f32）或 16 字节（i64/f64）的列元素；`ram_index::stores_norms()` 用 `kernel_ != nk_kernel_dot_k || quads_compensated<quads_kit_t>` 决定是否分配 `norms_` 列；`invoke_dense_norms_` 在 `invoke(D)` 插入之前算好它并写进列对应的 location；查询前 `norms()` 算一次查询范数，所有候选则从 `norm_for(location)` 读预存值；`convert_to_distances` 用 `sumsq` 把点积定型成角距或欧氏，用 `sum` 让补偿型 finalize 减掉 VNNI 偏差。

## 机制是什么

### 两个字段各司其职

`sum` 与 `sumsq` 虽然同在一个结构里，用途却完全分开。

- `sum`：向量所有分量的代数和。它只被一种路径读取：`quads_compensated<kit_>` 为真时，`invoke_scores_` 里的 `if constexpr` 会调用八参数的 `reduce_accumulators`，把 `query_norms.sum` 与各候选的 `norms.sum` 传进去，让 Ice Lake 的 `VPDPBUSD` 指令在累加时留下的有符号偏差被减掉。纯浮点 kit 没有这个偏差，`sum` 即便被存下也没有代码读它。
- `sumsq`：向量分量平方和，即 L2 平方范数。`convert_to_distances` 走角距/欧氏分派时，把它并进 `angular_from_dot` / `euclidean_from_dot`。欧氏的收尾公式是 `query.sumsq + target.sumsq - 2·dot`；角距用两个 `rsqrtf`。纯内积走 `inner_product_distance_` 时这两个参数被注释成 unused。

一句话：**`sum` 给 VNNI 偏差修正用，`sumsq` 给角距/欧氏两种推导距离用。** 两个用途互不重叠，所以一个结构能同时服务补偿型点积与推导型度量；也正因如此，`stores_norms()` 的条件里既有「不是纯 dot」又有「是补偿型 kit」这两半。

### stores_norms() 的三条路径

`ram_index::stores_norms()` 的判据是：

```
kernel_ != nk_kernel_dot_k || quads_compensated<quads_kit_t>
```

- 度量是角距或欧氏：第一条为真，不管 kit 是否补偿，`norms_` 都分配。
- 度量是内积（dot），但 kit 的 finalize 是补偿式：第二条为真，`norms_` 分配，因为 finalize 需要每行的 sum。
- 度量是内积，且 kit 不补偿：两条都假，`norms_` 保持空。这是唯一省掉范数列的情形。

`quads_compensated` 是一个 constexpr 概念，靠 `std::is_invocable_v` 检查 `kit_::reduce_accumulators` 的函数指针能否接受八参数签名来判定。函数签名本身被当成了 trait：不需要额外的 `bool compensated` 标记，kit 是否走补偿路径由它的类型直接推出来——所以编译器写错一个参数个数就会立刻判断不同，不会出现「标了补偿但实际没做」的静默错误。

### 为什么省下的不是开方

「让热路径少算一半」指的不是省掉 `sqrt`。欧氏距离公式 `sqrt(Σ(qi−ti)²)` 与平方欧氏 `Σ(qi−ti)²` 在排序上完全等价——USearch 排序用的就是后者，根本不打算开方。真正省掉的是**逐维的减法与平方**：`Σ(qi−ti)² = Σqi² + Σti² − 2Σqi·ti`，其中 `Σqi·ti` 就是一次点积核算出来的东西，而 `Σqi²`、`Σti²` 都是预先存好的。所以对于每个候选，热路径只剩两件事：算点积（逐维乘加，本来就是点积的代价）、再做一个常数次的加法乘法收尾。把「对每个候选逐维平方一次」换成「对这种向量只算一次平方和」，查询时每个候选的算术量从约 3D 降到约 D，源码文件头把这条设计目标写成「2-by-D ... instead of 6-by-D」。

### 范数列与向量列同行：为什么不会被单独换出

`ram_index` 的存储是 `chunked_matrix` / `chunked_column`，三个列用同一套 `chunk_schedule_t::locate(node)` 定位。`norms_` 是 `chunked_column<vector_norms_t, chunk_schedule_t, ...>`，与 `vectors_`（`chunked_matrix`）共用同一个 `location_t`。这个共享位置的意思是：

- `create_next_chunk` 在 cover 完 `vectors_` 之后紧接着 `if (stores_norms()) covered = norms_.cover(covered_rows);` —— 范数列与向量列按同一个节点计数一起扩容。
- `plan_load` 在 cover_uninitialized 时同样按向量、范数、邻接的顺序，三列必须都 cover 成功才 claim 这段行。
- `norm_ref_for(location)` 和 `norm_for(location)` 是这列的两个直接读写口，就是 `norms_[location]` 的引用与拷贝——和 `vectors_[location]` 同一个索引。

因此，范数列不是一份可以从旁路丢掉的派生物：行如果还在，它的范数就还在同一个区块里；行如果被移走，范数跟着走。

<figure class="wiki-viz" data-viz="usearch-norms-column-inline-layout" data-kind="struct-layout" data-title="vector_norms 在行里的两个字段：sum 与 sumsq 紧邻"></figure>

## 数据结构长什么样

### vector_norms 的结构定义

`vector_norms` 在 `dense/types.hpp` 里定义为：

```cpp
template <typename dot_result_type_>
struct vector_norms {
    dot_result_type_ sum;
    dot_result_type_ sumsq;
};
```

两个成员同型，所以没有对齐填充：总宽 = 2 × `sizeof(dot_result_type_)`。对 `bf16`、`f16`、`e4m3` 这些浮点标量，`dot_result_type_` 是 `f32_t`（4 B），一行为 8 字节；对 `i8`、`u8` 这些整型标量，是窄化后的 `i32_t`/`u32_t`（4 B，见下）；对 `f64` 是 8 B，一行为 16 字节。

`dot_result_type_` 不是随手挑的宽度。`invoke_dense_norms_` 里：

```cpp
using dot_result_t = typename scalar_type_::dot_result_t;
...
return {static_cast<dot_result_t>(native_sum), static_cast<dot_result_t>(native_sumsq)};
```

它把 NumKong `nk_reduce_moments` 的 i64/u64 原生输出收窄到 `dot_result_t`。这必须与点积核的输出宽度相同——否则 `norms_[location].sumsq` 交给 `euclidean_from_dot` 时无法与 `dots` 的类型精确匹配。也就是说，`vector_norms` 的宽度不是独立的设计决定，而是「点积核返回什么宽度」的函数。源码注释给出收窄的安全性判断：对任何合理嵌入尺寸，128 维每维 127 的平方和约 2×10⁶，远在 i32 范围之内。

### names() 的三处调用关系

`ram_index` 有三处入口碰范数，职责各自固定：

1. `norms(vector_view_t)`：用 kit 的 `compute_norms` 对一个向量现场算一次。插入新行时在 `wire_` 里调用：`vector_norms_t const new_norms = norms(owned_vector); if (stores_norms()) norm_ref_for(new_location) = new_norms;`。查询之前也调用：`vector_norms_t const query_norms = norms(query_vector);`。
2. `norm_for(location)`：从列里读一个已存节点。游走评分一个邻居时用它，不重算；它检查 `stores_norms()`，为假返回零值。
3. `norm_ref_for(location)`：写指针，只有尚未发布的行的持有者能用。插入（`wire_`）、加载（`load_plan_t::load`）、搬移（重分片）都靠它把算好的范数落到行上。

### 内存占用

`memory_usage()` 把范数列计入总占用：

```cpp
bytes += rows * padded_row_values(geometry_) * sizeof(scalar_t);
if (stores_norms()) bytes += rows * sizeof(vector_norms_t);
bytes += rows * geometry_.connectivity * sizeof(node_id_t);
```

以 bf16 标量、128 维为例：向量行 `128 × 2 = 256` 字节，范数 `8` 字节，邻接 `connectivity × 4`（连通度 16 即 64 字节）。范数列占总字节约 2.4% 左右——与「省一半算术」相比是很小的代价；对 1-bit 索引这类每行只有 16 字节的极端场景，范数列占比会更大，这也是 `u1x8` 走 `a_bits_kit`（另一组 through，不需要 `sumsq`）的原因。

### 一行范数在内存里的两个字节视图

`vector_norms` 虽然只是一个普通聚合，但它不是 CADR 那样按字段拆成多个数组。`norms_[location]` 是直接返回 `vector_norms_t&` 的，也就是一整个 8 字节的对象被存成列里的一行。下面两个对齐视图可以说明 `sum` 与 `sumsq` 在字节层面怎样相邻而不会被别的数据插入：

- 对 f32 点积核，`sum` 占 [0,4)、`sumsq` 占 [4,8)，各自按 4 字节大小对齐，因此这一列若起址 16 字节对齐，整个对象自然落在同一条 cache line 上。
- 对 i64 点积核，`sum` 占 [0,8)、`sumsq` 占 [8,16)，两个 8 字节字段之间同样没有填充，对象总宽为 16 字节。

因为 `norms_` 声明为 `chunked_column<vector_norms_t, ...>`（按值存元素），每次 `norm_ref_for(loc) = v` 都是一次 8 字节或 16 字节的结构体赋值，而不是两条独立的分散写入。之后 prefetcher 读取时 `prefetch(&norms_[location], sizeof(vector_norms_t))` 也把这两个字段当作一个整体预取：一次内存读把 `sum` 与 `sumsq` 一起带上来。

### 与相邻列的三种对齐关系

在一个 chunk 里，三列的字节流各自按 chunk 分配，但逻辑位置共享一个规则：

1. **行号对齐**：node 的 chunk 与偏移由 `chunk_schedule_t::locate(node)` 唯一决定：`vectors_[loc]`、`norms_[loc]`、`neighbors_[loc]` 指向同一个节点。
2. **增长对齐**：每个 chunk 的容量档（如 1024、2048、4096 …）同时适用于三列——`nodes_in(chunk)` 来自 `chunk_schedule`，不是每列独立决定。
3. **填充对齐**：向量行按 `padded_row_values` 填充到 kit 的整步，范数列每行大小恰为 `sizeof(vector_norms_t)`，不需要填充；邻居则是 `connectivity` 个 `node_id_t`，在 `create_next_chunk` 里用 `0xFF` 填满作为终止哨兵。

这三个对齐保证了一个事实：一旦某节点的 `vectors_[location]` 已被写入并覆盖，那么该 location 在 `norms_` 里的 8 字节槽位也已经 cover，只是内容还没写好。因此对 `norms_` 的写入不需要边界检查，也不需要另外的条件分支。

## 怎么实现的

### 第一步：范数计算绑定在 kit 上

`invoke_dense_norms_` 是一个模板函数，第一个参数是 `function_type_ function`——调用时传的是 `kit_::compute_norms`。它是每个 kit 的一个成员函数指针：`bf16_serial_quads_kit_t::compute_norms = nk_reduce_moments_bf16_serial`，`i8_icelake_quads_kit_t::compute_norms = nk_reduce_moments_i8_icelake`，等等。所以「如何为这个标量算和与平方和」不是全局分派，而是由本索引所用的那个 quads kit 自己决定。

这也意味着范数计算会和点积核的 ISA 能力保持一致：如果点积用的是 AVX-512，那么 `compute_norms` 也是 AVX-512 的 moments 归约。两者共享同一个目标属性，不会出现「点积在宽指令集上跑，范数回落到标量循环」这样的性能断面。

### 第二步：invoke_dense_norms_ 收窄原生矩

函数体不自己实现任何算术，它只负责三件事：声明 `native_sum_t` / `native_sumsq_t` 临时值，依次调一次 NumKong 的 `function(...)`，再 `static_cast` 到 `dot_result_t` 返回 `{native_sum, native_sumsq}`。注释里解释了为什么可以收窄：`nk_reduce_moments_*` 的 i64/u64 原生输出足够宽，而「对任何合理的嵌入尺寸」i32/u32 都够装平方和。一个 assert 断言 CPU 层的 moments 归约不会返回非成功状态。

### 第三步：stores_norms 决定是否分配

`stores_norms()` 只有一个表达式。它在四个地方被读：`create_next_chunk`（增长时 cover）、`plan_load`（加载时 cover_uninitialized）、`norm_for`（读）、`memory_usage`（记账）。同一个布尔值同时控制「写不写、读不读、计不计」，所以不会出现「内存没算这一列却分配了」或「分配了但不读」的不一致。

### 第四步：quads_compensated 从函数签名推断

```cpp
template <a_quads_kit kit_>
inline constexpr bool quads_compensated = std::is_invocable_v<
    decltype(kit_::reduce_accumulators),
    const accumulator_t *, ... , std::size_t, dot_result_t,
    const finalized_vec_t *, finalized_vec_t *>;
```

源码注释交代了这么做的原因：kit 的 `reduce_accumulators` 是一个直接指向 `nk_*` 的函数指针，如果包一层 wrapper，参数个数（甚至隐式转换）就可能变，`is_invocable` 也就不可靠了。因此 kit 把 `reduce_accumulators` 保持为直接别名，由签名推补偿属性。这样 `stores_norms()`、`invoke_scores_` 里的 `if constexpr` 和补偿型 finalize 的八参数调用三者会严格同步。

### 第五步：invoke_scores_ 里 sum 的实际使用

`invoke_scores_` 先是整步循环和尾巴循环用 `update_accumulator` 累加四个候选的点积；累加完毕之后、`convert_to_distances` 之前，有一段 `if constexpr (quads_compensated<kit_>)`：

```cpp
alignas(16) quad<dot_result_t> candidates_sums_array {};
for (std::size_t lane = 0; lane != fan_out_; ++lane)
    candidates_sums_array[lane] = candidates_norms[lane].sum;
kit_::reduce_accumulators(&accumulators[0], ..., total_dimensions,
                          query_norms.sum, ..., &dot_products_vec);
```

这一步是 `sum` 在热路径上的唯一用途：把四个候选的 `sum` 打包成 `quad`，连同查询的 `sum` 一起交给八参数的 finalize。没有这一步，VNNI 指令的偏差就会残留在 product 里，导致虽然动作正确但分数整体偏移。

### 第六步：fmt 分派消费 sumsq

`convert_to_distances` 是最末端的分派。它接收四个 dots、`query_sumsq` 以及四个候选的 `sumsq`（打包成 `quad<dot_result_t>` 再 `reinterpret_cast` 成 kit 的 `finalized_vec_t`）。按运行时 `kernel` 值 switch：

```cpp
case nk_kernel_angular_k:   kit_::angular_from_dot(&dots, query_sumsq, &sumsqs, &distances);
case nk_kernel_euclidean_k: kit_::euclidean_from_dot(&dots, query_sumsq, &sumsqs, &distances);
```

然后 `distances_of_<nk_f32_t>(distances)` 把结果转成 f32 四元组。default 分支走 `inner_product_distance_`，它接收同样两个参数但在函数体里被标成 unused。

### 第七步：插入时写范数的准确位置

`wire_` 函数（`insert` 路径）在把新行写进 `vectors_` 之后立刻写范数：

```cpp
vector_span_t const owned_vector = vector_span_for(new_location);
import_row<...>(new_rows, new_row, kernel_, owned_vector, widened);
vector_norms_t const new_norms = norms(owned_vector);
if (stores_norms()) norm_ref_for(new_location) = new_norms;
```

注意这个顺序：先 `import_row` 把新行（可能经过量化）写到 `owned_vector`，然后才对这份**已量化**的字节算范数。所以 `sum` 与 `sumsq` 与行里的数值是同一份，不是原始浮点。后续搜索读到的范数与点积核对同一批字节。

### 第八步：加载时范数列的两个来源

`load_plan_t::load` 面对两种输入：

- `columns.norms` 非空：校验后直接把这一列拷进 `norms_` 对应的位置。
- `columns.norms` 为空：对每一行 `norm_ref_for(row) = index_->norms(index_->vector_for(row))`——从刚被拷进 `vectors_` 的向量重新算一遍。

这就是任务标题里「加载时找不到范数列的回落处理」。它使 `norms` 列不是检查点的必需字段：一个保存时省略了范数列的样本，加载后会被补回来。

<figure class="wiki-viz" data-viz="usearch-norms-missing-fallback-diff" data-kind="state-diff" data-title="加载时找不到范数列的回落处理"></figure>

### 第九步：重建的范数列与原列的数值差异

源码测试（`test/dense.cuh`）里做了一次「丢弃 norms 列再 reshape」的对照：先把 `sum` 与 `sumsq` 的字节轮转保存，然后重读时不提供该列，让加载流程从行重新计算。测试对 8 个样本行比较「重建值 vs 原始值」，`expect_errors("derived norms", ...)` 期望误差为 0。它验证的就是一条：由向量行重新算出来的矩与当初插入时算的矩逐位一致，因为两者用的是同一份量化字节、同一个 `compute_norms`。

### 第十步：检查点里 norms 列的身份

`shard_checkpoints.hpp` 里几个常量定义了范数列在 SafeGraphs monolith 里的身份：

- `norms_column_name_k = "norms"` —— 列名；
- `norms_column_shape_k = vector_shape_t {2}` —— 每行逻辑上是两个值；
- `shard_norms_dtype(shards)` —— 按 `stores_norms()` 返回 `dtype_of(dot_result_t::dtype())` 或 `unknown_k`；后者表示没有这一列。

`norms_column_of` 则读带 headers 的 monolith：若 dtype 是 `unknown_k`、或列不存在、或列名/宽度/行数对不上，返回空。写入时 `monolith_header` 只有在 `layout.norms_dtype != unknown_k` 时才把它挂到 `header.extra_columns`。因此「有没有 norms 列」被编进了 dtype token：`unknown_k` 是一个明确的「不存」信号，而不是「缺失」错误。

## 一次操作里数据怎么变

以 i8 索引 + Ice Lake 补偿 kit、插入一个 128 维向量、随后搜索一次为例（数值为示意）：

| 步骤 | 数据 | 变化 |
|---|---|---|
| 0 | 空索引，`stores_norms()==true`（补偿型） | `norms_` 尚未 cover |
| 1 | `create_next_chunk` | `vectors_.cover(1024, 128)` → `norms_.cover(1024)` → `neighbors_.cover(1024, 16)`；`norms_` 被分配 1024×8 = 8 KB |
| 2 | 新向量 x（128 个 i8）经 `import_row` 落到 `owned_vector` | 向量行已就位 |
| 3 | `norms(owned_vector)` 调 `compute_norms`（`nk_reduce_moments_i8_icelake`） | 产出 `vector_norms<dot_result_t>`（假设 `sum=120`、`sumsq=9500`） |
| 4 | `norm_ref_for(new_location)` | ≥`norms_` 该行写入 `{120, 9500}` |
| 5 | 查询 q 到来 | `query_norms = norms(q)`（假设 `{8, 130}`），只算一次 |
| 6 | 游走中 `norm_for(neighbor_location)` | 对该邻居读出 `{120, 9500}` |
| 7 | `invoke_scores_` 累加点积 4 个候选后 | 补偿型分支调用八参数 `reduce_accumulators`，传入 `query_norms.sum` 与各候选的 `norms.sum` |
| 8 | `convert_to_distances` 用 `sumsq` | 若 kernel 是角距/欧氏：调 `angular_from_dot` / `euclidean_from_dot`；若纯 dot：default 分支走 `inner_product_distance_` |
| 9 | 节点被发布 | `norms_` 该行的范数与向量行同属该节点，对该行不可变 |

要点在于：第 4 步之后，这条候选的 `sum` 与 `sumsq` 在「写入点」和「游走读点」都是同一个 `location`；`norm_ref_for` 只在尚未发布时由持有者调用，发布后经 `norm_for` 只读。因此不会出现「向量已更新、范数还是旧的」的错配。

### 同一操作里范数列被读的三种形态

把一次 `search` 的读点摊开，会发现范数列服务于三种不同粒度：

- **查询范数**：`norms(query_vector)` 现场算一次，得到 `query_norms = {sum_q, sumsq_q}`，它不来自任何行——查询向量是调用方传入的临时输入，本身也参与点积，因此按 `vector_norms` 结构升成 `nk::vector_view` 送入同一个核。
- **候选范数**：走 `norm_for(neighbor_location)` 从列里读，每次一个 8 字节结构体。补偿型 kit 在这一步取 `.sum`，角距或欧氏收尾取 `.sumsq`。
- **批量聚合**：`invoke_scores_` 把四个候选的 `norms` 拆成两个 `quad`：`candidates_sums_array` 装四个 `.sum`，`candidates_sumsqs_array` 装四个 `.sumsq`；前者只能传给补偿型八参数 `reduce_accumulators`，后者只能传给 `convert_to_distances`。同一个 8 字节结构因此在两个不同阶段被不同地拆分。

### 若把度量从角距切到纯 dot

假设同一个索引、同一个 kit 只把 kernel 改成 `nk_kernel_dot_k`：

- 若 kit 是 bf16/f32（不补偿）：`stores_norms()` 从真变假，`norms_` 不再 cover；此前若已有范数列，`memory_usage` 也不再计入这 8 字节一行。加载时即使给了 `columns.norms` 也会因为 `!stores_norms()` 而返回 `config_mismatch_k`——列不再被接受。
- 若 kit 是 i8 Ice Lake（补偿型）：`stores_norms()` 仍为真，范数列继续存在，但 `convert_to_distances` 走 default 分支 `inner_product_distance_`，`sumsq` 不再被读，`sum` 仍被 `reduce_accumulators` 读。此时范数列只买一半价值，但那一半是正确性的一部分。

这一个对照能看出 `stores_norms()` 不是「按度量统一决定」——它是「度量或者 kit 补偿任一需要就存」的或条件。

### 加载时缺少范数列：走的是哪一条路

这一点在 `load_plan_t::load` 里写得很直接：只要 `stores_norms()` 为真，并且 `columns.norms.empty()`，代码就对于本次任务的 `count` 行逐行调用 `norm_ref_for(row) = index_->norms(index_->vector_for(row))`。这里有两个细节值得强调：

- `index_->norms(...)` 用的是 `quads_kit_t::compute_norms`——与插入时用的同一个函数。因此重算出的范数与插入时的范数逐位一致（测试已对照），不存在「插入算的与重算算的用不同公式」的风险。
- 逐行重算的顺序在 `expand_entries_forward` 之后：向量行已被 `copy_entries` 拷贝并补齐为零尾，范数再读这个补齐后的行。i8 补齐的零尾不影响 sum 与 sumsq，但若某标量补的是非零（这里不会），就会算错——注释说明填充值是 `byte_t {0}`。

同一段代码在 `columns.norms` 非空时，先 `copy_entries(columns.norms, ...)` 逐行拷到 `norms_` 对应位置，不做重算。两条分支最后都到 `settle_run_`，只有全部行都写完才进入可发布状态。

## 关键取舍

**范数列的持久化 vs 查询时重算。** 持久化每一行 8 B，换来每个候选一次常数收尾而非一次逐维平方；若改为查询时从向量重算范数，每次访问候选都要读一遍向量并做全部平方，等于把省下的算术又加了回去。对图游走这种「一个向量被访问多次、每次要算一个点积」的负载，预存几乎总是划算的。

**`stores_norms()` 三条件判断而非一律存储。** 纯内积加非补偿 kit 时不分配范数列，省了这 8 B 与对应的 cover 成本；代价是这一个组合失去角距/欧氏时的零值。这是一个「按需分配」的直接体现：存储纪律由度量与 kit 共同决定，不是全局统一。

**`quads_compensated` 从函数签名推断而非显式标记。** 省了一个 kit 均要维护的 `bool`，且不会出现标记与实现不一致；代价是 kit 的成员必须是直接的 NumKong 别名，不能用包装函数——否则签名变了，`is_invocable` 判不出来。

**`sum` 与 `sumsq` 放在同一个结构里。** 补偿型 kit 与推导型度量都需要 per-row 数据，合并成一个字段省了一次按位宽的独立列；代价是纯 dot 非补偿 kit 时尾缀略多（如果只要 `sumsq` 就可以省 4 B）。考虑到 f32 点积核用不上补偿，这点内存省下的收益很小。

**范数列写入口只有一个 `norm_ref_for`。** 保证范数的写入时机与行发布协议一致（只有未发布行的持有者才能写）；代价是读取者必须通过 `norm_for` 做一次 `stores_norms()` 检查，而不是直接下标——多一次分支但避免了「读一个没分配的空列」。

## 边界与常见误解

**误解一：范数列只是可丢弃的缓存。** 不是。i8 Ice Lake 这类补偿型 kit 的 `sum` 是正确性的前提——丢了它，VNNI 指令的偏差就无法被 `reduce_accumulators` 减掉。范数列只对「纯 dot 且不补偿 kit」这一个组合可以被完全省略。

**误解二：norms 列在检查点里是必需的。** 不是。`shard_norms_dtype` 在 `stores_norms()` 为假时返回 `unknown_k`，这一列就不会写进 header。加载端对两个来源都支持：有列就用列，没列就从向量行重算；重算值与原始值逐位一致（`test/dense.cuh`）。

**误解三：向量和范数不在同一块里，可以单独淘汰。** 不是。三列共用同一个 `chunk_schedule_t::locate(node)`，`norm_for` / `norm_ref_for` 通过同一个 `location` 访问；`create_next_chunk` 和 `plan_load` 都是先 cover 向量，再 cover 范数，三列都就位才继续。

**误解四：平方和在查询时每次都重算。** 不是。`norm_for(location)` 读的是 `norms_[location]` 的预存值；只有查询向量自身的范数在每次查询时算一次。候选的范数在插入时由 `norms(owned_vector)` 算好。

**误解五：欧氏距离的热路径省掉的是 `sqrt`。** 不是。排序用平方欧氏，本来就不开方；省掉的是逐维的「减法 + 平方」——改成 `q.sumsq + t.sumsq − 2·dot` 后，逐维只剩点积的乘加。

**误解六：`sum` 在非补偿 kit 上也是必须的。** 不是。浮点 kit 的 finalize 不需要减偏差，`quads_compensated` 为假，八参数分支不会被实例化，`sum` 不会被读。

**误解七：`vector_norms` 的宽度固定是 8 字节。** 不是。它随 `dot_result_type_` 变：float 标量下 `f32_t` → 8 B，f64 下 → 16 B。它的大小由 kit 的点积结果类型决定，不是独立定义。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `include/usearch/dense/types.hpp` | `vector_norms` / `dot_result_type_` | 两个字段的结构定义 |
| `include/usearch/dense/ram_metric.hpp` | `invoke_dense_norms_` | 调 NumKong moments 算范数并收窄 |
| `include/usearch/dense/ram_metric.hpp` | `quads_compensated` / `stores_norms` 判定的补偿 trait | 从 finalize 签名推断补偿 |
| `include/usearch/dense/ram_metric.hpp` | `invoke_scores_` | 整步+尾巴累加，补偿时传 sum 给 finalize |
| `include/usearch/dense/ram_metric.hpp` | `convert_to_distances` | 按 kernel 分派 sumsq 到 angular/euclidean/内积 |
| `include/usearch/dense/ram_index.hpp` | `stores_norms` / `norms` / `norm_for` / `norm_ref_for` | 列分配决策与三个读写入口 |
| `include/usearch/dense/ram_index.hpp` | `create_next_chunk` / `load_plan_t` | 列 cover 与加载时的重算回落 |
| `include/usearch/dense/ram_index.hpp` | `memory_usage` | 范数列的字节记账 |
| `include/usearch/dense/shard_checkpoints.hpp` | `shard_norms_dtype` / `norms_column_of` | SafeGraphs 里 norms 列的登记与读取 |
| `include/usearch/dense/nvme_index.hpp` | `stores_norms_` / `norms_` | NVMe 层的同一判据与到达时重算 |

## 参考

- [USearch 源码仓库](https://github.com/unum-cloud/usearch)：`include/usearch/dense/ram_index.hpp` 的 `stores_norms`、`load_plan_t::load`，`include/usearch/dense/ram_metric.hpp` 的 `invoke_scores_`、`convert_to_distances`。
- [NumKong 张量库](https://github.com/unum-cloud/numkong)：`nk_reduce_moments_*` 归约与 `nk_*_through_*_from_dot_*` 定型函数的定义处。
- [USearch README](https://github.com/unum-cloud/usearch/blob/main/README.md)：量化与召回补偿的说明。
- [USearch 测试 `test/dense.cuh`](https://github.com/unum-cloud/usearch)：`expect_errors("derived norms", ...)` 的范数重建一致性检查。

## 与主核 / AI 的关系

这一页的机制与主核以及 AI 工程中有几处平行的设计。

**预计算派生量。** 主核在查询重写/规划时会物化中间结果（如统计信息、分区裁剪结果），USearch 则物化每行的两个矩。两者都是「在写入或规划时付一次成本，让每次查询少做部分工作」。

**预先存下范数等价于为特征缓存归一化常量。** 在机器学习特征工程中，向量归一化分母常在训练/入库时算一次并缓存；在线推理只读缓存。USearch 的 `sumsq` 就是这个思路：它是 L2 平方范数，插进索引后不再重算。

**用函数签名做类型 trait。** `quads_compensated` 依赖模板元编程判断可调用性——这与数据核里用类型系统区分算子能力（AVX2 有/无）是同一手法。工程上它的启示是：能用类型表达的事实就不该在运行时再判断一次。

**行、范数、邻居三列同生共死。** 数据库列存中，同一行的各列通常按同样的行号对齐（主核的堆页 tuple 与 line pointer 亦如此）；USearch 把这种对齐关系用共享 `location_t` 表达。对 AI 框架的启示：缓存（KV cache、embedding 缓存）与原始数据要绑定生命周期，否则会出现页面状态与缓存不一致的隐患。

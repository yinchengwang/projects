---
project: diskann
feature: pq-lookup-distance
title: PQ 距离表与查表求距：一次预算、整轮复用，把每段乘法换成一次下标寻址
page_type: feature
schema_version: 2
refs:
  - path: diskann-quantization/src/product/tables/transposed/table.rs
    symbols: [TransposedTable, from_parts, process_into, ncenters, nchunks]
  - path: diskann-quantization/src/product/tables/lookup.rs
    symbols: [lookup_single, Lookup, Sum, DotAndNorm, LookupError, InvalidLength, OutOfBounds]
  - path: diskann-disk/src/search/pq/quantizer_preprocess.rs
    symbols: [prepare_query, preprocess_query]
  - path: diskann-disk/src/search/pq/pq_scratch.rs
    symbols: [PQScratch, aligned_pqtable_dist_scratch, aligned_dist_scratch, aligned_pq_coord_scratch, query_scratch, max_vectors]
  - path: diskann-providers/src/model/pq/fixed_chunk_pq_table.rs
    symbols: [pq_dist_lookup, compute_pq_distance, aggregate_coords, NUM_PQ_CENTROIDS, TILE_SIZE]
  - path: diskann-disk/src/storage/quant/pq/pq_dataset.rs
    symbols: [PQData, pq_table, get_num_chunks, pq_compressed_data]
---

# PQ 距离表与查表求距：一次预算、整轮复用，把每段乘法换成一次下标寻址

## 先讲个场景

上一页 f15 已经把上亿条 128 维向量压成每条 8 字节：16 维切成 8 段、每段 256 个中心、每条向量存 8 个中心编号。现在来查一条查询向量的近邻。最直觉的做法是把每条候选的 8 个编号还原成 8 段中心向量、拼回 128 维，再和查询算欧氏距离——但这样每次比较都要读 8 × 16 × 4 = 512 字节的中心数据、做 128 次乘加。图搜索里一次查询要评估几千到几万个候选，解压开销会把 PQ 省下的内存收益全部吃回去。

PQ 的做法是把工作倒过来：**先算一张查询到所有段所有中心的距离表**。段数是 8，每段 256 个中心，这张表只有 8 × 256 = 2048 个浮点数，8 KB——与库里有一万条还是十亿条向量毫无关系。算它的代价是 8 × 256 × 16 = 32768 次乘加，一次查询只付一次。之后评估任何一个候选时，只需读它的 8 个字节码，把每个字节当成表的行下标查一次、把 8 个查到的距离加起来：8 次访存 + 8 次加法，没有一次乘法，也不需要碰原向量。这就是 ADC（asymmetric distance computation）：查询保持全精度，库向量留在压缩态。

这个"一次预算、整轮复用"的结构带来两个必须理解清楚的点。第一，表的形状和库规模无关，只由段数 × 中心数决定，所以它能放进 L1/L2 缓存，被几万个候选反复命中——如果每个候选都重算距离，缓存根本无从谈起。第二，字节码里的每个字节本身就是下标，所以中心数被钉死在 256（一个 `u8` 的取值范围）；DiskANN 的磁盘搜索路径在编译期用 `const assert!(NUM_PQ_CENTROIDS == 256)` 把这条前提写死，违反就不是"精度差一点"而是内存越界。这一页讲清楚这张距离表怎么算出来、存在哪里、候选距离怎么查出来、以及一次搜索里它被复用多少次。

<figure class="wiki-viz" data-viz="diskann-pqlookup-lut-layout" data-kind="struct-layout" data-title="距离表按段与中心二维铺开的排布"></figure>

## 一句话职责

`TransposedTable::process_into` 在查询开始时把查询与各段中心的距离写进一张 `nchunks × ncenters` 的 LUT（`PQScratch::aligned_pqtable_dist_scratch`，至少 256×段数 个 f32、128 字节对齐）；此后 `pq_dist_lookup` 对每个候选只做"取段字节码 → 按 `(chunk, centroid)` 寻址 → 累加"，`aggregate_coords` 先把一批候选的字节码聚合进连续缓冲，`TILE_SIZE=16` 的 16 KB 分块让表常驻 L1，整轮搜索复用同一张表不再重算。

## 机制是什么

### 表是 nchunks × ncenters，不是 npoints × ncenters

LUT 的第一维是段号（chunk），第二维是该段的中心编号（centroid）。`quantizer_preprocess.rs` 里算得很明白：`let expected_len = table.ncenters() * table.nchunks();`，然后把这个长度的前缀视图解释成 `rowmajor::Mut::try_from_data(..., table.nchunks(), table.ncenters())`。也就是说表的元素个数只取决于码本形状，与候选数、库大小完全无关。

这一点是 PQ 可扩展性的根源。全精度扫描的成本是 `O(库规模 × 维度)`；PQ 查表前期是 `O(段数 × 中心数 × 段维度)` 的一次性预算，之后每个候选是 `O(段数)` 的查表加法。库越大，前期预算摊得越薄。反过来，如果查询很短（比如只搜几十个候选），预算反而可能比直接算还贵——PQ 的优势天生属于大库。

### 距离表由谁算：TransposedTable::process_into

`process_into<T, U>(&self, query, partials)` 是 `TransposedTable` 的方法。它先做三条断言：查询长度等于 `dim()`、输出列数等于 `ncenters()`、输出行数等于 `nchunks()`。然后逐段调用 `T::process_into(pivot, &query[range], out)`，把该段查询切片与该段所有中心的距离整行写进 `partials`。类型参数 `T` 决定算什么：`distances::SquaredL2`、`distances::InnerProduct`、`distances::Cosine`。

磁盘搜索只实例化前两个。`quantizer_preprocess.rs` 的 `match metric` 里，`Metric::L2 | Metric::Cosine | Metric::CosineNormalized` 一律走 `SquaredL2`，`Metric::InnerProduct` 才走 `InnerProduct`；源码注释坦白说明 Cosine 系列暂按 L2 处理，"until a more thorough evaluation can be made"。这是当前版本的行为边界——不要以为选了 Cosine 就真的按余弦在算 PQ 距离。

### 表放哪：PQScratch 的四个对齐缓冲

`PQScratch` 一次分配四块缓冲，全部 `Poly<_, AlignedAllocator>` 配 `AlignedAllocator::A128`（测试逐块断言地址 128 字节对齐）：

| 缓冲 | 元素 | 长度约定 | 用途 |
|---|---|---|---|
| `aligned_pqtable_dist_scratch` | f32 | 至少 `256 × nchunks` | 存 LUT |
| `aligned_pq_coord_scratch` | u8 | 至少 `nchunks × max_vectors()` | 存一批候选的字节码 |
| `aligned_dist_scratch` | f32 | `graph_degree` | 存一批候选的查表结果 |
| `query_scratch` | f32 | PQ 表逻辑维度 | 查询的对齐副本 |

`PQScratch::new(graph_degree, dim, nchunks, ncenters)` 按这些约定分配；`set(&query)` 把查询拷进 `query_scratch`（长度不符返回 `DimensionMismatchError`）；`max_vectors()` 返回 `aligned_dist_scratch.len()`，即一批最多能算多少个候选。`prepare_query` 把 `set` 与 LUT 预计算串成一步，是查询路径的入口。

用对象池复用这些缓冲（`PoolOption<DiskSearchScratch>`）避免了每次查询重新分配——LUT 每轮覆盖写，缓冲本身长期存活。对高并发查询服务，这意味着内存占用与并发查询数成正比，而不是与查询次数成正比。

### 候选距离怎么查：aggregate_coords + pq_dist_lookup

`compute_pq_distance(ids, num_pq_chunks, query_centroid_l2_distance, pq_data, pq_coordinate_scratch, pq_distance_scratch)` 分两阶段。第一步 `aggregate_coords` 按 id 从 `pq_compressed_data` 里把每个候选的字节码拷进连续缓冲——原码按 id 交错存储在整张 `rowmajor::Owned<u8>` 里，直接查会随机访存，聚合成连续块后才能批量处理。第二步 `pq_dist_lookup` 在连续字节码上查表累加，结果写进 `pq_distance_scratch`。

`pq_dist_lookup` 先把输入解释成两个行主序视图：`coordinates: n_pts × pq_nchunks`（u8）和 `distances: pq_nchunks × 256`（f32，长度由 `NUM_PQ_CENTROIDS * pq_nchunks` 截出）。`dists_out` 前 `n_pts` 个位置先 `fill(0.0)`，然后按 `TILE_SIZE = 16` 分块：`full_tiles = distances.nrows() / TILE_SIZE`，逐块调 `add_distance_for_a_tile`，尾部余数单独处理。

### 核心累加循环：一次寻址加一次加法

`add_distance_for_a_tile` 的内层是全页最关键的四行：

```rust
for offset in 0..cur_tile_size {
    let chunk = tile_idx * tile_size + offset;
    let centroid: u8 = *coordinates.element_unchecked(point, chunk);
    let row = distances.row_unchecked(chunk);
    *d += row.get_unchecked(centroid as usize);
}
```

每个段只做三件事：取一个字节（中心编号）、取该段在 LUT 中的一行、按编号取该行的元素加到累计距离上。**没有乘法、没有解码、没有分支**。`u8` 天然落在 0..255，配合 256 中心的编译期断言，索引一定安全，所以源码敢用 `element_unchecked` / `row_unchecked` / `get_unchecked` 去掉边界检查。这是"类型约束换掉运行时检查"的又一次实践：安全前提由 `NUM_PQ_CENTROIDS == 256` 的 const assert 与输入校验共同保证，热循环里只剩裸内存访问。

### 为什么 TILE_SIZE 是 16

源码注释给算式：`16 × 256 × 4 = 16 KB`，正好装进典型 L1 数据缓存，还给其他数据留有余地。分块的意义在于：LUT 有 8 段时是 8 KB，本来就能全塞进 L1；但段数多起来（比如 32 段 → 32 KB）就装不下了。按 16 段一块处理，每块 16 KB 常驻 L1，候选的字节码也按同样的段范围连续访问，缓存局部性最好。这是"让表追着缓存走"而不是"让缓存追着表走"。

### diskann-quantization 的 lookup_single：另一种查表抽象

`diskann-quantization/src/product/tables/lookup.rs` 提供通用版 `lookup_single<P, T>(policy, data, indices)`：`data` 是 `nrows × ncols` 矩阵，`indices` 长度必须等于 `nrows`，每个 `indices[i]` 是第 i 行要取的元素下标，用 `policy` 累加。它先查长度一致性（不符返回 `InvalidLength`）与越界（返回 `OutOfBounds`），然后 4 路展开（`UNROLL = 4`）并行累加到 a0..a3，最后 `policy.reduce` 合并再 `finish`。

`Lookup` trait 有 `Accumulator / Output` 两个关联类型与 `default / accumulate / reduce / finish` 四个方法。`Sum` 是最简实现（累加 f32）；`DotAndNorm` 带 `dot` 与 `square_norm` 两个分量，累加时两者各自相加，最后 `finish_cosine(query_norm)` 用 `1 - dot/(sqrt(square_norm)·query_norm)` 得到余弦相似度（并处理范数过小的除零边界）。这条路径服务量化 crate 内的距离测试与余弦重排，磁盘搜索的热路径则走上面那个更专门的 `pq_dist_lookup`——两者是同一思想的不同抽象层级。

### 一次搜索里这张表被复用多少次

LUT 在 `prepare_query` 算一次，之后整个搜索循环（图游走、候选评估、Top-k 维护）都不再重算。每个候选调一次 `pq_distances` → `compute_pq_distance`，读同一张表。若一次搜索评估 5000 个候选，前期 32768 次乘加被摊到每个候选约 6.5 次——而直接算全精度距离每候选要 128 次乘加。复用率越高，PQ 越划算。这也是为什么 `trace-path` 图要画出"同一张表服务了哪些候选"——看懂复用，才算看懂 PQ 为什么快。

### 它不解决什么

- **不重算表。** LUT 只在查询预处理阶段算；数据换了要重建码本，查询换了要重算表，但没有"边搜边更新表"的机制。
- **不解压库向量。** 全程只读字节码与 LUT，不把 PQ 码还原成 128 维浮点。
- **不统一所有度量。** 磁盘搜索把 Cosine 系列当 L2；`lookup_single` 的余弦版是另一条路径，两者不混用。
- **不处理越界字节码。** `pq_dist_lookup` 依赖 `NUM_PQ_CENTROIDS == 256` 的 const assert 与上游聚合校验；恶意/损坏的字节码若通过校验才会安全，否则 `get_unchecked` 会 UB。这是内部函数，不对外暴露任意输入。

### 上下游是谁

- **上游**：`PQData::pq_table()` 返回训练好的 `TransposedTable`（f15 的 `BasicTable` 转布局而来，f17 展开）；`PQData::get_num_chunks()` 给段数；`pq_compressed_data()` 给全部字节码。
- **下游**：`DiskAccessor::pq_distances` 把一批候选的距离回调给图搜索/`DistancesUnordered`；结果进 Top-k 优先队列决定下一步游走方向。
- **邻居**：`PQScratch` 提供缓冲与对齐；`diskann-quantization/src/distances.rs` 提供 `SquaredL2` / `InnerProduct` 的距离核；`lookup.rs` 提供通用查表抽象。

<figure class="wiki-viz" data-viz="diskann-pqlookup-build-step" data-kind="step-machine" data-title="一次查表求距从取码到累加的推进"></figure>

## 数据结构长什么样

### LUT：行主序的 nchunks × ncenters 矩阵

```rust
let expected_len = table.ncenters() * table.nchunks();
let dst = rowmajor::Mut::try_from_data(
    &mut self.aligned_pqtable_dist_scratch[..expected_len],
    table.nchunks(), table.ncenters())?;
```

逻辑上 `dst[chunk][centroid]` 是"查询在第 chunk 段与第 centroid 个中心的距离"。物理上是连续 f32 数组，`ncenters = 256` 时一行 1 KB。行主序保证查表时"取一行"是连续的 1 KB，按 `centroid` 取元素只是行内偏移——这正是 `row_unchecked(chunk)` 后 `get_unchecked(centroid)` 的局部性来源。

### 候选字节码：n_pts × nchunks 的 u8 矩阵

`pq_coordinate_scratch` 被解释成 `rowmajor::Ref::<u8>::try_from_data(pq_coordinates, n_pts, pq_nchunks)`。第 i 行是一个候选的码。原始 `pq_compressed_data` 里按 id 存着同样的码，`aggregate_coords` 做一次"按 id 收集到连续缓冲"的拷贝。注意它用 `std::slice::from_raw_parts` 从 `id_compressed_pivot.as_ptr()` 造临时切片再 `copy_from_slice`——这是零分配聚合，不构造中间 `Vec`。

### 输出缓冲：aligned_dist_scratch

`pq_distance_scratch` 前 `n_pts` 个 f32 被清零后逐个累加；它实际长度是 `graph_degree`（可能大于本次 `n_pts`），源码注释明确说"ideally of size n_pts, but for disk search usage it can be larger than n_pts as well"。`DiskAccessor::pq_distances` 最后按 `ids.iter().enumerate()` 把 `aligned_dist_scratch[i]` 与 `ids[i]` 配对回调——顺序与输入 id 顺序严格一致。

### DotAndNorm：余弦重排的两个分量

```rust
#[repr(C)]
pub struct DotAndNorm { dot: f32, square_norm: f32 }
```

`Add` 实现让两个分量分别相加，因此 `lookup_single(Sum, lut_of_DotAndNorm, code)` 能把各段的部分点积与部分范数一次累加出来。`finish_cosine` 再做一次开方与除法得到相似度。注意磁盘搜索的 LUT 只用 f32，不走 `DotAndNorm`；这套结构属于量化 crate 的余弦路径。

### LookupError 与两种边界

`InvalidLength` 表示 `indices.len() != data.nrows()`——码长与段数不符；`OutOfBounds` 表示某个 `indices[i] >= data.ncols()`——中心编号越界。有个微妙细节：`u8::try_from(data.ncols())` 失败（即列数 ≥ 256）时**不检查越界**，因为所有 u8 下标必然在 0..255 内、对 ≥256 列都合法。这不是疏漏，而是对"256 中心刚好用满 u8"这一事实的利用。

### `NUM_PQ_CENTROIDS`：把 256 写成编译期常量

`diskann-providers/src/model/pq` 里定义了全局常量 `NUM_PQ_CENTROIDS = 256`，`pq_dist_lookup` 用 `const { assert!(NUM_PQ_CENTROIDS == 256, "...") }` 在单态化后检查它。这不是普通断言——它发生在编译期，若常量被改成别的值，含这个函数的二进制直接编译失败。配合 `u8` 字节码，"中心编号一定落在表列范围内"成为类型层面的事实，热循环才能放心用三个 `unchecked`。这个常量还决定 LUT 的物理宽度：`distances` 视图固定 `NUM_PQ_CENTROIDS` 列，`pq_dist_lookup` 用 `&pq_dists[..NUM_PQ_CENTROIDS * pq_nchunks]` 截出有效区间，多余槽位不参与查表。

### 对齐分配器 A128：让缓冲首地址对齐缓存线

四块缓冲都用 `Poly::broadcast(value, len, AlignedAllocator::A128)` 分配，测试 `test_pq_scratch` 逐块断言地址模 128 为 0。128 字节对齐不是随便选的：它让 LUT 每行 1 KB 的边界与缓存线对齐，SIMD 加载与 tiling 分块都不会跨线撕裂。`query_scratch` 是唯一的例外——它是普通 `Vec<f32>`，因为查询只在预算阶段被顺序读取一次，不进热循环，不需要对齐。这个差异说明对齐是按需的：热路径上的缓冲才值得为对齐付出分配器的复杂性。

### `distances` 的两种视图与 `get_unchecked` 的前提

`pq_dist_lookup` 内部把 LUT 解释成 `rowmajor::Ref<f32>`，外层 `quantizer_preprocess` 则把它解释成 `rowmajor::Mut<f32>`——同一段内存，写时按可变视图、读时按只读视图。三个 `unchecked` 调用的安全前提由四件事共同保证：其一，`NUM_PQ_CENTROIDS == 256` 的编译期断言；其二，`pq_dist_lookup` 开头对 `pq_coordinates` 与 `pq_dists` 的 `try_from_data` 形状校验；其三，`dists_out` 的长度检查；其四，`centroid` 类型是 `u8`，取值范围天然被 `0..=255` 覆盖。缺任何一条，热循环的裸访问都可能越界——这也是这个函数不对外暴露任意输入的原因。

<figure class="wiki-viz" data-viz="diskann-pqlookup-reuse-trace" data-kind="trace-path" data-title="一次搜索里距离表被复用到的那些候选"></figure>

## 怎么实现的

### 第一步：查询预处理把 LUT 填满

`PQScratch::prepare_query(pq_data, metric, query)` 先 `self.set(query)?` 把查询拷进 `query_scratch`，再 `preprocess_query`。后者从 `pq_data.pq_table()` 拿到 `TransposedTable`，按 `ncenters() × nchunks()` 算出期望长度，把 `aligned_pqtable_dist_scratch` 的前缀视图解释成 `nchunks × ncenters` 的行主序矩阵 `dst`。这一步不做任何距离累加，只准备输出的形状——真正的距离计算交给 `process_into`。

### 第二步：按度量选距离核

`match metric` 分两支。L2、Cosine、CosineNormalized 都调 `table.process_into::<distances::SquaredL2, _>(&query_scratch, dst)`；InnerProduct 调 `process_into::<distances::InnerProduct, _>`。源码注释指出历史上磁盘索引硬编码 L2，迁移到 PQScratch 时保留了这一行为，Cosine 系列暂按 L2 比较。这是"已知未竟事项"被写进代码而不是藏在 issue 里的例子——读代码的人能立刻知道当前语义。

### 第三步：process_into 逐段写整行

`process_into` 的三条断言把查询长度、输出行数、输出列数钉死在 `dim` / `nchunks` / `ncenters`。然后 `std::iter::zip(self.pivots.iter(), partials.rows_mut()).enumerate()` 逐段推进：对第 i 段取 `offsets.at(i)` 得到维度区间，调 `T::process_into(pivot, &query[range], out)`，把该段查询与 256 个中心的距离整行写进 `out`。底层 `Chunk::process_into` 用块转置布局 + SIMD 一次算 16 个中心的距离，把结果按 `store_simd` 写回行——段内中心连续排布的优势在这里兑现（f17 展开布局）。

### 第四步：编译期钉死 256 中心

`pq_dist_lookup` 开头是 `const { assert!(NUM_PQ_CENTROIDS == 256, "...") }`。这是单态化后的编译期检查：若全局常量被改成别的值，含这个函数的二进制直接编译失败，而不是运行时悄悄越界。配合字节码类型 `u8`，"编号一定落在表列范围内"成为类型层面的事实，热循环才能放心用三个 `unchecked`。

### 第五步：把输入解释成两个矩阵

`coordinates = rowmajor::Ref::<u8>::try_from_data(pq_coordinates, n_pts, pq_nchunks)`，`distances = rowmajor::Ref::try_from_data(&pq_dists[..NUM_PQ_CENTROIDS * pq_nchunks], pq_nchunks, NUM_PQ_CENTROIDS)`。两个视图共享调用方的内存，不复制。`distances` 的第二维固定 256 列，与 LUT 的第二维对齐——这一步把"字节码是行下标"的约定落实成矩阵形状。

### 第六步：清零输出并校验长度

`dists_out.get_mut(..n_pts)` 取前 `n_pts` 个位置，不够就返回带实际长度与期望长度的错误；成功则 `slice.fill(0.0)`。清零是必要的，因为后续是按段累加到同一位置——若沿用上一批候选的残留值，距离会越查越大。这个细节容易被忽略，却是批量复用的正确前提。

### 第七步：按 16 段分块

`full_tiles = distances.nrows() / TILE_SIZE`，循环调 `add_distance_for_a_tile(tile, 16, 16, ...)`；余数 `distances.nrows() - 16 × full_tiles` 非零时再调一次 `add_distance_for_a_tile(full_tiles, 16, remainder, ...)`。`tile_idx` 是块号，`tile_size` 恒为 16，`cur_tile_size` 是本块实际段数。每块覆盖 LUT 的 16 行 = 16 KB，刚好 L1 友好；候选字节码也只读这 16 段对应的列，访存集中。

### 第八步：核心累加——取字节、取行、加元素

`dists_out.iter_mut().enumerate().for_each(|(point, d)| { for offset in 0..cur_tile_size { ... } })` 对每个候选遍历本块的每一段。`centroid` 是 `coordinates.element_unchecked(point, chunk)` 读出的 u8；`row` 是 `distances.row_unchecked(chunk)`；`*d += row.get_unchecked(centroid as usize)`。三次裸访问 + 一次加法，没有任何乘法。这段循环就是"把乘法换成访存"的字面实现——乘加工作已在 `process_into` 阶段一次性做完并固化进 LUT。

### 第九步：compute_pq_distance 把两阶段串起来

`compute_pq_distance` 先 `aggregate_coords(vector_ids, pq_data, num_pq_chunks, pq_coordinate_scratch)`，再 `pq_dist_lookup(&pq_coordinate_scratch[..vector_ids.len()*num_pq_chunks], vector_ids.len(), num_pq_chunks, query_centroid_l2_distance, pq_distance_scratch)`。注意传给 `pq_dist_lookup` 的参数名在签名里是 `query_centroid_l2_distance`——即便度量是内积，这个缓冲里装的也是对应的 LUT；名字是历史遗留，语义是"查询到各段中心的距离表"。读代码时别被名字误导。

### 第十步：aggregate_coords 的零分配收集

`aggregate_coords` 先检查 `pq_coordinate_scratch.len() >= ids.len() * num_pq_chunks`，不够就返回带实际与期望长度的错误。然后把 scratch 按 `num_pq_chunks` 切块，逐个 id 从 `all_coords[id * nchunks .. id * nchunks + nchunks]` 取码。源码用 `unsafe { from_raw_parts(ptr, nchunks) }` 造临时切片再 `copy_from_slice`，不分配中间 `Vec`。原码在 `pq_compressed_data` 里是按 id 连续的，聚合后仍是按 id 顺序，只是换到一块对齐、连续的 scratch 上，方便后续按行主序批量处理。

### 第十一步：DiskAccessor 把结果交给图搜索

`DiskAccessor::pq_distances(ids, f)` 调完 `compute_pq_distance` 后，`for (i, id) in ids.iter().enumerate()` 把 `aligned_dist_scratch[i]` 与 id 配对回调。`DistancesUnordered::distances_unordered` 每次取 `scratch.pq_scratch.max_vectors()` 个 id 组成一批，批内调 `pq_distances`。所以一张 LUT 服务的不是一个候选，而是整轮搜索里一批又一批的候选——直到下一次查询调 `prepare_query` 覆盖它。

## 一次操作里数据怎么变

下面把一次查询从到达直到候选距离回调的数据流逐阶段列出。注意 LUT 只在第三阶段出现一次，此后所有候选阶段都只读它、不写它——这是"一次预算、整轮复用"的结构性保证，而不是靠调用方自觉。

| 阶段 | 数据形态 | 驻留位置 |
|---|---|---|
| 查询到达 | 查询 f32 向量 | 调用方 |
| 预处理 | `query_scratch` 对齐副本 | `PQScratch` |
| 预算 LUT | `nchunks × ncenters` f32 矩阵 | `aligned_pqtable_dist_scratch` |
| 候选 id 批次 | `ids: &[u32]` | `distances_unordered` 局部 |
| 字节码聚合 | `n_pts × nchunks` u8 连续块 | `aligned_pq_coord_scratch` |
| 查表累加 | 每候选一个 f32，按段加 | `aligned_dist_scratch` |
| 回调 | `(distance, id)` 逐个交给搜索 | `FnMut(f32, u32)` |

整个流程里只有两个"写密集"点：第三阶段把 LUT 填满，第六阶段把每个候选的累加和写进 scratch。其余都是拷贝或读取。字节码从 `pq_compressed_data` 到 `pq_coordinate_scratch` 是一次按 id 的重排拷贝，目的是把散在整张码表里的若干行聚成连续块——如果跳过这一步直接查，`element_unchecked` 就要跨大步长访存，缓存局部性会退化。聚合这一步看似多余，实则是把"随机 id"换成"顺序扫描"的关键过渡。

另一个值得注意的边界是批大小。`max_vectors()` 返回 `aligned_dist_scratch.len()`，即图度数；如果它为 0，`distances_unordered` 直接返回 `IndexError`（"pq scratch must support at least one vector"），不会进入查表。批内 id 数可以小于 `max_vectors()`，此时只有前 `n_pts` 个输出槽被读写——PQScratch 按最大批一次性分配，按实际批使用，避免了每批重新分配。这种"按上界分配、按实际使用"的模式在图搜索里很常见，代价是少量内存闲置，换来的是稳定的零分配延迟。

最后要强调表与候选的顺序解耦。`aggregate_coords` 严格按 `ids` 的顺序把码写进连续缓冲，`pq_dist_lookup` 也按同样的行顺序累加，`DiskAccessor::pq_distances` 最后又按 `ids.iter().enumerate()` 把输出配对回调。三次"同序"保证了一个看似平凡却关键的性质：批次里第 i 个距离一定属于第 i 个 id。图搜索拿到 `(distance, id)` 后直接更新 Top-k，不需要额外的 id→距离映射表。把顺序约定贯穿三段代码，比在每段之间传递映射更省内存也更不容易出错——代价是任何一段擅自重排都会静默污染结果，所以这三处都不做并行排序，只按输入序推进。

## 关键取舍

**取舍一：预算一次 vs 逐候选算。** 8 KB 的 LUT 一次算 32768 次乘加，换来每候选 8 次查表加法。库越大越划算；小库上可能不值。这是 ADC 的固有前提，不是实现缺陷。

**取舍二：unchecked 换速度 vs 边界检查换安全。** 热循环用三个 `unchecked`，安全由 const assert + 输入校验 + `u8` 类型共同保证。这是在内部函数里把不变量前置到编译期与入口检查的典型做法；代价是任何绕过入口校验的调用都会 UB，所以函数不对外暴露。

**取舍三：256 中心硬约束 vs 更大码本。** 一个字节一个编号把中心数钉死在 256，换来单字节码与无需掩码的索引。想要 512 中心就得两字节一编号，内存翻倍且失去 u8 的类型保护——DiskANN 选择了前者。

**取舍四：专用 pq_dist_lookup vs 通用 lookup_single。** 磁盘热路径用手写 tiling + unchecked 的专用循环；量化 crate 用带 trait 与错误返回的通用版。两者并行存在，是"热路径极致优化、通用路径清晰可组合"的分层，而不是重复代码。

**取舍五：Cosine 暂按 L2。** 度量匹配里 Cosine 系列走 `SquaredL2`，源码注释承认这是待评估的临时行为。这保证了迁移期行为一致，但也意味着"选了 Cosine 就精确按余弦排序"在这里不成立。

## 边界与常见误解

**误解一：以为 LUT 随库规模增长。** 不会。它是 `nchunks × ncenters`，与候选数、库大小完全无关。库从一万涨到十亿，LUT 都是 8 KB。

**误解二：以为查表时要解码库向量。** 不解码。读的是字节码本身，把它当 LUT 的行下标；原向量从头到尾没被碰过。

**误解三：以为每次候选评估都重算距离表。** 不重算。LUT 在 `prepare_query` 算一次，整轮搜索所有候选共用；这正是 `trace-path` 图要表达的复用关系。

**误解四：以为 `TILE_SIZE=16` 是段数上限。** 不是。它是分块粒度，让每块 16 × 256 × 4 = 16 KB 装进 L1。段数超过 16 就分多块，段数不足 16 就只跑余数块。

**误解五：以为 Cosine 度量在磁盘 PQ 路径按余弦算。** 当前不是。`quantizer_preprocess.rs` 把 Cosine 与 CosineNormalized 都归到 `SquaredL2`，源码注释说明是迁移期保留的旧行为。

**误解六：以为 `lookup_single` 与 `pq_dist_lookup` 是同一份代码。** 不是。前者在量化 crate、带 `Lookup` trait 与错误返回、4 路展开；后者在 providers crate、手写 tiling 与 unchecked，服务磁盘搜索热路径。思想相同，抽象层级不同。

**误解七：以为 `aligned_dist_scratch` 长度恰好等于本批候选数。** 不是。它按 `graph_degree` 分配，通常大于本次 `n_pts`；`pq_dist_lookup` 只清零并写前 `n_pts` 个位置，多余的槽位保留旧值但不会被回调读取。

**误解八：以为参数名 `query_centroid_l2_distance` 意味着只支持 L2。** 不是。它是历史命名；内积度量下这个缓冲装的是内积 LUT，语义统一为"查询到各段中心的距离表"。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `diskann-quantization/src/product/tables/transposed/table.rs` | `TransposedTable::process_into` | 逐段预算 LUT |
| `diskann-quantization/src/product/tables/lookup.rs` | `lookup_single` / `Sum` / `DotAndNorm` | 通用查表抽象与余弦重排 |
| `diskann-disk/src/search/pq/quantizer_preprocess.rs` | `prepare_query` / `preprocess_query` | LUT 形状与度量分派 |
| `diskann-disk/src/search/pq/pq_scratch.rs` | `PQScratch` | 四块对齐缓冲的持有者 |
| `diskann-providers/src/model/pq/fixed_chunk_pq_table.rs` | `pq_dist_lookup` / `add_distance_for_a_tile` | 分块查表核心循环 |
| `diskann-providers/src/model/pq/fixed_chunk_pq_table.rs` | `aggregate_coords` / `compute_pq_distance` | 字节码聚合与两阶段串联 |
| `diskann-disk/src/storage/quant/pq/pq_dataset.rs` | `PQData::pq_table` / `pq_compressed_data` | 码本与字节码的来源 |

## 参考

- [DiskANN 官方仓库](https://github.com/microsoft/DiskANN)：DiskANN3 Rust workspace 上游，PQ 查表求距实现出处。
- [Product Quantization 原始论文（Jégou et al., TPAMI 2011）](https://ieeexplore.ieee.org/document/5946605)：ADC 非对称距离计算与查表求距的奠基工作。
- [Intel：Efficient use of tiling](https://www.intel.com/content/www/us/en/developer/articles/technical/efficient-use-of-tiling.html)：源码注释引用的 16 KB 分块优化依据。
- [DiskANN 项目 Wiki（论文与机制总览）](https://github.com/microsoft/DiskANN/wiki/DiskANN-Project-and-Research-Overview-%282018%E2%80%90present%29)：磁盘索引上的 PQ 搜索背景。

## 与主核 / AI 的关系

ADC 查表求距与主核（多模态数据库内核 `engine/db/`）的查询执行在五个点上同构。五条启示如下：

1. **把可复用计算提到循环外。** LUT 一次算、整轮复用，等价于主核把谓词常量折叠、把索引条件下推到扫描之前。给 agent 设计检索时，凡是"每条候选都要做一遍"的昂贵变换，都该先问一句能否提到循环外预算一次。

2. **热路径的不变量要前置到编译期。** `NUM_PQ_CENTROIDS == 256` 的 const assert 加 `u8` 类型，让热循环不必做边界检查。主核的页大小、槽位宽度同样是编译期常量。agent 系统里的热循环也应尽量把校验移到入口，而不是每次迭代都查。

3. **缓存局部性是性能的一等公民。** 16 KB 一块让 LUT 常驻 L1，比"少几条指令"更影响吞吐。主核的缓冲区命中率有 `pg_buffercache` 可查，DiskANN 的 PQ 命中只能靠分块设计保证——这提醒我们：没有观测面时，更要把局部性做进结构本身。

4. **专用热路径与通用抽象并存是合理的。** `pq_dist_lookup` 快而窄，`lookup_single` 慢而通用，两者不是重复而是分层。agent 平台同理：给用户用的组合式 API 与内部极致优化的执行核可以共存，不必强求统一。

5. **已知偏差要写进代码而不是埋在注释外。** Cosine 暂按 L2 的处理被明确写进 `match` 分支的注释，调用方读代码就知道语义边界。主核的系统视图能回答"当前生效的是哪条路径"，agent 的检索服务也该把"当前用了什么近似"暴露出来，而不是让调用方猜。

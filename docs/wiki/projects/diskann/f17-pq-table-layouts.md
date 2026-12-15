---
project: diskann
feature: pq-table-layouts
title: PQ 表布局：基本表、填充表与转置表如何按访问模式换来吞吐
page_type: feature
schema_version: 2
refs:
  - path: diskann-quantization/src/product/tables/basic.rs
    symbols: [BasicTable, BasicTableBase, BasicTableView, pivots_for, compress_into]
  - path: diskann-quantization/src/product/tables/padded.rs
    symbols: [PaddedTable, from_basic, VTable, Metric, SIMDWidth, RuntimeArch, select_simd_width, DistanceError, SelfDistanceError]
  - path: diskann-quantization/src/product/tables/transposed/table.rs
    symbols: [TransposedTable, from_parts, process_into, compress_batch, RowChunk]
  - path: diskann-quantization/src/product/tables/transposed/pivots.rs
    symbols: [Chunk, CompressionResult, groupsize, batchsize, remainder, find_closest, find_closest_batch]
  - path: diskann-quantization/src/product/tables/mod.rs
    symbols: [BasicTable, PaddedTable, TransposedTable]
---

# PQ 表布局：基本表、填充表与转置表如何按访问模式换来吞吐

## 先讲个场景

f15 训出的 PQ 码本是一张 `ncenters × dim` 的中心矩阵，f16 的查询路径又把同一份中心预算成 `nchunks × ncenters` 的距离表。同一批中心浮点数，在不同环节的访问模式完全不同：建索引时要对几亿条向量逐段找最近中心（每条做一次"段内 256 个中心的近邻扫描"），查询时要一次性把查询和每段所有中心算距离（写一张小 LUT），粗筛阶段还要在两份压缩码之间直接算距离。如果只用一种行主序布局，三种访问里至少有两种会踩在缓存与 SIMD 的痛点上——跨行游走、无法整向量加载、尾部维度不足一个 SIMD 宽度。

DiskANN 的做法不是把中心复制三份各存一种布局，而是提供**三种视角**：`BasicTable` 是训练产物，紧凑行主序，内存最省；`PaddedTable` 从 `BasicTable` 转出，把中心按段分组、每行补齐到 SIMD 宽度，服务量化-量化距离；`TransposedTable` 同样从原始中心构造，用块转置让"同一维度上连续一组中心"相邻，服务批量压缩与查询 LUT 预算。三者共享同一份中心数值，代价是各建一份不同排布的副本——这是典型的"用内存换吞吐"。

这里有个术语陷阱值得先说清楚：选题里说"转置后让同段中心在内存里连续"，但源码里两件事是分开的。**按段分组**是 `PaddedTable` 做的（文档原话 `stores pivots grouped by chunk`）；`TransposedTable` 的块转置是把"连续 16 个中心在同一维度上的值"排到一起（`a0 b0 c0 d0 | a1 b1 c1 d1 | ...`），让一次 SIMD 加载就能拿到多个中心在同一维的分量。前者优化"同段中心连续读"，后者优化"多中心同维批量算"。读代码时把两者分开，才不会误判哪张表在优化什么。

<figure class="wiki-viz" data-viz="diskann-pqlayout-space" data-kind="space-scale" data-title="三种表布局在同一段内存里的切分比例"></figure>

## 一句话职责

`BasicTable` 用 `ncenters × dim` 行主序紧凑存中心、靠 `pivots_for` 的 `Strided` 视图虚拟出段；`PaddedTable::from_basic` 把中心按段重排并把每行补到 `next_multiple_of(simd_width)`（4 或 8），配 `VTable` 做 SIMD 量化距离；`TransposedTable::from_parts` 用 `BlockTransposed<f32, 16>` 把一组中心同维分量连续排布，配 `find_closest_batch`（批大小 4）批量压缩与 `process_into` 预算 LUT。布局跟着访问走，切换由调用方显式完成。

## 机制是什么

### 基本表：紧凑行主序加一个段边界数组

`BasicTableBase<T, U>` 只有两个字段：`pivots: T` 与 `offsets: ChunkOffsetsBase<U>`。拥有数据的别名是 `BasicTable = BasicTableBase<rowmajor::Owned<f32>, Box<[usize]>>`，借用视图是 `BasicTableView<'a> = BasicTableBase<rowmajor::Ref<'a, f32>, &'a [usize]>`。文档里的示意图把列按段分组：`pivot 0 | c000 c001 ... | c010 c011 ... | ...`，`offsets` 记录每段的边界。

`pivots_for(chunk)` 不复制数据，而是用 `Strided::try_from_data(&self.pivots.as_slice()[range.start..], pivots.nrows(), range.len(), pivots.ncols())` 造一个"跨行取本段列"的视图。这让紧凑布局也能按段访问，代价是同一段的不同中心在内存里相隔一整行 `dim × 4` 字节——逐条压缩时就是跨行游走。构造校验只有 `pivots.ncols() == offsets.dim()` 与 `pivots.nrows() != 0`。

`compress_into` 是基本表的压缩入口：段内遍历 `self.pivots.rows()`，对每行用 `SquaredL2::evaluate(slice, &row[range])` 算距离、取最小行号写进字节码。成功路径零分配、单线程；`ncenters > 256`、输入维度不符、输出长度不符、无穷/NaN 四类错误在入口或循环内返回。

### 填充表：按段分组，尾部补到 SIMD 宽度

`PaddedTable` 的文档布局把**段放到行上、中心放到列方向**：第 0 行是 chunk 0 的所有中心，第 1 行是 chunk 1 的所有中心，每行末尾用 `0X` 补到对齐宽度。字段有 `pivots: rowmajor::Owned<f32>`、`offsets`、`pivots_per_chunk`、`simd_width`、`arch`。构造时 `max_chunk_dim = offsets.max_chunk_dim()`，按运行时架构选 SIMD 宽度，再 `padded_dim = max_chunk_dim.get().next_multiple_of(simd_width.as_nonzero().get())`，分配 `rows = pivots_per_chunk × offsets.len()` 行、每行 `padded_dim` 列，把原中心拷进前 `src.len()` 个位置。

`SIMDWidth` 只有四与八两档：标量路径与 Neon 用四；x86_64 V3 在最大段宽 ≤ 4 时用四、否则用八；V4 通过 `retarget()` 归到 V3。补齐的意义是让每个中心行的列数成为 SIMD 宽度的整数倍，这样 `load_simd` 永远不会读越界，尾部不需要掩码分支。`VTable` 按 `(架构, 宽度, 度量)` 三元组分派出 `SquaredL2` / `InnerProduct` / `Cosine` 的具体实现，`distance` 算全精度向量与一份 PQ 码的距离，`self_distance` 算两份 PQ 码之间的距离——后者是粗筛阶段的关键能力，基本表做不到。

### 转置表：块转置让多中心同维分量相邻

`TransposedTable` 的 `pivots` 是 `Box<[pivots::Chunk]>`，每段一个 `Chunk`。`Chunk` 内部是 `BlockTransposed<f32, 16>`，`groupsize() = BlockTransposed::<f32, 16>::const_group_size()`（即 16），`batchsize() = 4`。源码注释给的示意：3 维中心 `a b c ... z` 按分组因子 4 排成 `a0 b0 c0 d0 | a1 b1 c1 d1 | a2 b2 c2 d2`（块 0），下一块是 `e0 f0 g0 h0 | ...`。也就是说一个块里，同一维度上连续 4 个中心的分量紧挨着。

这个布局直接服务 SIMD：`find_closest` 把查询某一维广播到所有 lane，加载一个组（4 或 8 个中心在该维的分量），一次 SIMD 减乘加就得到这一维到多个中心的部分距离，累加完所有维后做一次横向最小值归约，得到最近中心的下标。平方距离用 `||x||² + ||c||² - 2⟨x,c⟩` 展开，中心范数在 `Chunk::new` 时就存进 `square_norms`。`find_closest_batch` 更狠：一次处理 4 个查询（`batchsize()`），BLAS 风格的广播与 FMA 同时推进 4×16 个距离。`compress_batch` 按 `SUB_BATCH_SIZE = Chunk::batchsize() = 4` 把行分批，段外层、行内层，让当前段的 `Chunk` 常驻缓存。

### 三者不是三份训练，是同一份中心的不同排布

`PaddedTable::from_basic(basic.as_view())` 明确从 `BasicTable` 的借用视图构造；`TransposedTable::from_parts(basic.view_pivots(), basic.view_offsets().to_owned())` 同样从原始中心矩阵构造。切布局不重训、不改中心数值，只是换内存排布与配套内核。选择权在调用方：磁盘搜索用 `TransposedTable` 预算 LUT（f16 的 `process_into`），量化距离测试用 `PaddedTable` 的 `VTable`，建图流水线用 `BasicTable` 或转置表做压缩。

<figure class="wiki-viz" data-viz="diskann-pqlayout-access-matrix" data-kind="matrix-grid" data-title="三种布局与访问模式的适配矩阵"></figure>

## 数据结构长什么样

### 三张表的核心字段对照

| 表 | 中心存储 | 段信息 | 附加字段 | 构造入口 |
|---|---|---|---|---|
| `BasicTable` | `ncenters × dim` 行主序 f32 | `ChunkOffsets<Box<[usize]>>` | 无 | `BasicTable::new(packed, offsets)` |
| `PaddedTable` | `nchunks × padded_dim` 行主序 f32 | `ChunkOffsets` | `pivots_per_chunk`、`simd_width`、`arch` | `PaddedTable::from_basic(basic.as_view())` |
| `TransposedTable` | `Box<[Chunk]>`，每 `Chunk` 一个 `BlockTransposed<f32,16>` | `ChunkOffsets` | `largest`、`ncenters` | `TransposedTable::from_parts(pivots, offsets)` |

基本表把段信息放在列的边界上（行是中心）；填充表把段信息放在行的边界上（行是段）；转置表干脆每段一个对象，段边界退化成 `Box<[Chunk]>` 的下标。三种视角对应三种"段在哪里"的答案，这是理解布局差异的最短路径。

### `PaddedTable` 的补齐怎么算

设最大段宽 5、运行时 V3 架构选宽度 8，则 `padded_dim = 5.next_multiple_of(8) = 8`，每行补 3 个 f32（12 字节）的零。若某段只有 1 维，它同样占 8 列、浪费 7 个槽位。段宽越不齐，浪费越多——这正是选题里"填充表为了对齐补了多少空洞"的来源。换来的是每个中心行都能用整向量 SIMD 加载，核函数里没有尾部掩码分支。源码注释坦承有个极端的边界情形：中心矩阵刚好贴近 `isize` 分配上限时补齐会越界，但"对典型数据极为罕见"。

### `Chunk` 的块与余数

`Chunk` 有 `full_blocks()`、`remainder()`、`num_blocks()` 三件套。`num_centers = groupsize × full_blocks + remainder` 是不变量；余数块里多出来的 lane 用掩码填 `±infinity`（平方距离与内积用 `+inf`，内部辅助的 `InnerProductMathematical` 用 `-inf`），确保它们不会在最小值归约中被选中。`find_closest` 先处理所有满块，再单独处理余数块，最后从 `min_distances` / `min_indices` 的 lane 里取全局最小。平局时取最小下标。

### `CompressionResult`：把错误塞进 u32

`pub struct CompressionResult(u32)` 用 `u32::MAX` 表示错误态，`is_okay()` 判断是否有效，`map(ok, err)` 把有效值交给 `ok`、错误交给 `err`。这是"内联错误状态"技巧：批量压缩热循环里不构造 `Result`，只在委托回调时展开。`find_closest_batch` 一次返回 `[CompressionResult; 4]`，四个 lane 各自可能成功或失败，测试专门用 Infinity/NaN 注入验证"只有坏的那条 lane 报错，其余仍给出正确最近中心"。

### `VTable` 与 `RuntimeArch` 的分派

`VTable` 持两个函数指针：`distance: Dispatched3<Result<f32, DistanceError>, ...>` 与 `self_distance: Dispatched3<Result<f32, SelfDistanceError>, ...>`。`RuntimeArch::new()` 用 `dispatch_no_features(GetArch)` 探测；V4 通过 `retarget()` 落到 V3；Neon 只在 aarch64 上出现。`VTable` 与生成它的 `PaddedTable` 绑定——源码明确警告跨表混用不保证正确（不是安全问题，但 SIMD 宽度可能不匹配，`InvalidSimd` 错误即为此设）。

### 三种错误类型

`DistanceError` 有 `ALen`（全向量长度不符）、`BLen`（码长不符）、`OutOfBounds`（码值超出中心数）、`InvalidSimd`（宽度不匹配）；`SelfDistanceError` 对应 `Len`、`OutOfBounds`、`InvalidSimd`。`TableCompressionError` 则是压缩路径的 `CannotCompressToByte`、`InvalidInputDim`、`InvalidOutputDim`、`InfinityOrNaN`。错误类型按操作拆分，调用方能精确知道是哪类校验失败。

`PaddedTable` 的 `arch: RuntimeArch` 与 `simd_width: SIMDWidth` 是构造时固化的两个字段——同一份中心在不同机器上会补到不同的宽度，因此 `PaddedTable` 不是可跨机器序列化的布局，而是运行时按硬件构造的临时视图。相反 `BasicTable` 只含中心与偏移，是可原样落盘的规范形态。这个差异解释了为什么训练产物用基本表持久化、填充表只在查询进程启动时现造。

<figure class="wiki-viz" data-viz="diskann-pqlayout-cache-lines" data-kind="cache-hierarchy" data-title="转置前后同一批查表在缓存行的命中差异"></figure>

## 怎么实现的

### 第一步：转换不改数值，只改排布

`PaddedTable::from_basic_with(basic, arch)` 先取 `basic.view_pivots()` 与 `basic.view_offsets()`，算出 `pivots_per_chunk = pivots.nrows()`，再按段遍历 `basic.pivots_for(i)`，把每个中心行拷进 `padded.row_mut(row)` 的前 `src.len()` 个位置。`TransposedTable::from_parts` 同样按段取 `Strided` 视图，交给 `pivots::Chunk::new(view)` 做块转置。两条路径都只读原始中心，输出新布局；调用方可以选择保留或丢弃 `BasicTable`。

### 第二步：填充表按度量分派内核

`padded.vtable(metric)` 调 `arch.dispatch(simd_width, metric)`，匹配 `(架构, 宽度, 度量)` 返回装好函数指针的 `VTable`。平方距离内核累加 `(x - y)²`，内积内核累加 `x·y` 并在归约时取负（相似度距离约定），余弦内核同时累加点积与两侧范数、最后 `finish_cosine` 处理除零。三个内核都通过 `Op` trait 统一，`VTable::new::<O>(arch)` 用 `arch.dispatch3::<OpTarget<O>>()` 生成具体函数。

### 第三步：填充表的距离循环怎么处理不等长段

`distance` 函数按两段一组展开：先取两段的偏移与对应的中心行指针，算 `common = min(full0, full1)` 个完整 SIMD 步并行处理，剩余部分各自单独处理，尾部不足一个向量用 `load_simd_first(ptr, remaining)` 只读有效 lane。这是为了兼顾"段长差异大"与"SIMD 展平"——源码注释专门解释了为什么不无脑展开两段：相邻段长度悬殊时公共前缀很短，反而浪费。

### 第四步：转置表的逐条压缩

`TransposedTable::compress_into(from, to)` 逐段调 `pivot.find_closest(&from[range])`，把返回的 `u32` 转成 `u8` 写码。循环前同样校验 `ncenters <= 256`、维度与输出长度。`find_closest` 用块转置布局做 SIMD 距离，中心平方范数 precompute 在 `Chunk::new` 里，避免每次重算。

### 第五步：转置表的批量压缩

`compress_batch` 是转置表真正快的路径。它先分配 `largest × SUB_BATCH_SIZE` 的 `packing_buffer`，外层按段推进（让当前 `Chunk` 常驻缓存），内层按 4 行一组：满批时把 4 条向量的本段维度拷进 packing buffer，调 `find_closest_batch` 一次算 4 个最近中心；尾巴不足 4 条时逐条 `find_closest`。`CompressInto<rowmajor::Ref<T>, rowmajor::Mut<u8>>` 把这个批量能力包成 trait 实现，通过 `compression_delegate` 回调把 `(row, chunk, nearest)` 交给调用方，错误带上行号与段号。

### 第六步：转置表预算 LUT

`process_into<T, U>(query, partials)` 按段 zip `self.pivots.iter()` 与 `partials.rows_mut()`，调 `T::process_into(pivot, &query[range], out)`。底层 `ProcessInto<f32>` 对每个块调 `compute_in_block`，把 SIMD 结果 `store_simd` 到输出行；余数块用 `store_simd_first` 只写有效 lane。`ProcessInto<DotAndNorm>` 则把点积与中心范数配对写进 `DotAndNorm`，供余弦重排用。这正是 f16 里 `prepare_query` 调用的那条路径。

## 一次操作里数据怎么变

下面把"从训练产物到三种布局各跑一次操作"的数据流逐阶段列出。三种转换共享同一个输入——`BasicTable` 的中心矩阵与 `ChunkOffsets`，区别只在输出布局与配套内核。

| 操作 | 输入 | 中间态 | 输出 |
|---|---|---|---|
| 训练 | 全精度样本 + 段边界 | 每段 `centers` 矩阵 | `BasicTable`（紧凑行主序） |
| 转填充 | `BasicTableView` | `padded` 零矩阵（含尾部空洞） | `PaddedTable` + `VTable` |
| 转转置 | `view_pivots` + `offsets` | 每段 `BlockTransposed<f32,16>` | `TransposedTable` |
| 批量压缩 | 一批向量 + `TransposedTable` | `packing_buffer`（largest × 4） | `[CompressionResult; 4]` → 字节码 |
| 预算 LUT | 查询 + `TransposedTable` | 每段的 SIMD 累加寄存器 | `partials` 的 `nchunks × ncenters` 行 |

先看两次布局转换。`PaddedTable::from_basic` 拿到 `BasicTableView` 后，先按 `max_chunk_dim` 与运行时 SIMD 宽度算出统一的 `padded_dim`，再分配一张 `nchunks × padded_dim` 的全零矩阵；接着按段遍历 `basic.pivots_for(i)`，把每个中心行拷进 padded 对应行的前段宽个位置，尾部保持零。`TransposedTable::from_parts` 则按段把 `Strided` 视图交给 `Chunk::new`，后者用 `BlockTransposed::<f32,16>::try_from_strided` 把中心切成 16 个一组重排，并同时算好每段的 `square_norms`。两条路径都不修改输入中心——转换是纯函数式的重排，输入 `BasicTable` 仍可继续用于其他用途或落盘。

再看批量压缩这条路径。`compress_batch` 的外层循环按段推进，这样当前段的 `Chunk` 及其块转置数据能在处理所有行期间一直留在缓存里。内层把数据行按 4 条一批切开：满批时用 `pack` 把 4 条向量的当前段维度拷进 `packing_buffer`，调 `find_closest_batch` 一次算出 4 个最近中心；尾巴不足 4 条时退化为逐条 `find_closest`。每条结果通过 `compression_delegate(RowChunk { row, chunk }, result)` 回调给调用方，`RowChunk` 里带上行号与段号，错误发生时能定位到具体位置。整个批量过程只分配一次 `packing_buffer`（大小是 `largest × 4`），与行数无关，这是它比逐条压缩快的结构性原因之一。

最后是 LUT 预算路径。`process_into` 按段把查询切片与该段所有中心的距离写进 `partials` 的一行，底层 `compute_in_block` 每次加载一组 SIMD 分量做乘加，满块用 `store_simd` 整向量写回、余数块用 `store_simd_first` 只写有效 lane。走 `DotAndNorm` 版本时，点积与中心平方范数成对写入，供查询侧 `finish_cosine` 重排。这三段数据流揭示了一个共同模式：布局转换一次、反复使用多次——转换成本被后续成千上万次压缩或查表摊薄，所以"用内存换吞吐"在这里是划算的。

## 关键取舍

**紧凑 vs 对齐。** 基本表零浪费但跨行游走；填充表用尾部零换整向量加载。段宽越齐、节省的分支越多，浪费越少。

**按段连续 vs 按维连续。** 填充表让同段中心连续（适合直接算量化距离），转置表让同维多中心连续（适合 SIMD 广播算距离）。两者优化的是不同的 SIMD 用法，不是同一件事的两种写法。

**显式转换 vs 自动选择。** 三种布局由调用方显式构造，库不替你选。好处是行为可预测、没有隐式复制；代价是调用方必须知道该用哪张表——这也是本页存在的理由。

**内存换吞吐。** 同一份中心最多存三份副本。对上亿条向量、每条 8 字节的库，码本副本的几百 KB 相比主数据可以忽略；对小库则是实打实的浪费。

## 边界与常见误解

**误解一：以为三种表是三次独立训练。** 不是。`PaddedTable::from_basic` 与 `TransposedTable::from_parts` 都从同一份中心矩阵转出，不重训。

**误解二：以为"转置表"就是"同段中心连续"。** 不完全是。按段分组是 `PaddedTable` 的布局；`TransposedTable` 的块转置让同一维度上连续一组中心的分量相邻，便于 SIMD 广播。两者服务于不同的内核。

**误解三：以为填充表对所有段一视同仁地补 4 或 8。** 补到的是 `max_chunk_dim` 向上取整到 SIMD 宽度，所有中心行统一用这个宽度；短段浪费更多。

**误解四：以为 `VTable` 可以和任意 `PaddedTable` 混用。** 不行。源码明确说 VTable 与生成它的表绑定，混用 SIMD 宽度可能返回 `InvalidSimd`，虽然不是内存安全问题。

**误解五：以为 `find_closest_batch` 的批大小是 SIMD lane 数。** 不是。`batchsize() = 4` 是一次处理 4 条查询；SIMD 的 `f32s` 是 8 lane（`f32x8`），两者不同层次。

**误解六：以为压缩和距离预算用同一张表。** 不一定。批量压缩走 `TransposedTable::compress_batch`，查询预算走 `process_into`，填充表走 `VTable`——同一份中心的不同视角。

**误解七：以为 `CompressionResult` 用 `Result` 表示错误。** 它用 `u32::MAX` 内联错误态，只有 `map` 时才展开成 `Result`，避免热循环里构造枚举。

**误解八：以为余数块会算出错误的距离。** 不会。多余 lane 用 `±infinity` 掩码，最小值归约天然不会选中它们；`store_simd_first` 也只写有效 lane。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `diskann-quantization/src/product/tables/basic.rs` | `BasicTable` / `pivots_for` | 紧凑行主序与段视图 |
| `diskann-quantization/src/product/tables/padded.rs` | `PaddedTable` / `from_basic` | 按段分组并补齐到 SIMD 宽度 |
| `diskann-quantization/src/product/tables/padded.rs` | `VTable` / `Metric` / `select_simd_width` | 按架构与度量分派距离内核 |
| `diskann-quantization/src/product/tables/transposed/table.rs` | `TransposedTable` / `compress_batch` | 块转置表与批量压缩 |
| `diskann-quantization/src/product/tables/transposed/pivots.rs` | `Chunk` / `find_closest_batch` | SIMD 近邻搜索与 4 路批内核 |
| `diskann-quantization/src/product/tables/mod.rs` | 三个导出 | 布局选择的公共入口 |

## 参考

- [DiskANN 官方仓库](https://github.com/microsoft/DiskANN)：DiskANN3 Rust workspace 上游，PQ 表布局实现出处。
- [Product Quantization 原始论文（Jégou et al., TPAMI 2011）](https://ieeexplore.ieee.org/document/5946605)：PQ 码本与 ADC 查表背景。
- [Intel Intrinsics 指南](https://www.intel.com/content/www/us/en/docs/intrinsics-guide/index.html)：SIMD 加载、FMA 与 broadcasting 的硬件语义。

## 与主核 / AI 的关系

三种布局共存给主核（多模态数据库内核 `engine/db/`）与 AI 工程的启示集中在五条。

1. **同一份逻辑数据可以有多种物理布局。** 中心数值不变，行主序、按段补齐、块转置各服务一种访问模式。主核的索引页与堆表、agent 的记忆向量与原文也是这种"一份数据、多种视图"的关系，关键是让转换显式而非隐式。

2. **对齐不是微优化，是结构决策。** 补几个零换掉整个尾部掩码分支，让 SIMD 加载永远整向量。agent 系统里批量请求的 padding、定长张量的对齐，本质相同——把分支成本前置到数据布局里。

3. **不同路径需要不同布局，不要强求统一。** 压缩要"多中心同维"、量化距离要"同段中心"、LUT 预算要块转置。主核的 B+ 树页与列存块同理；给 agent 设计记忆索引时，写入路径与召回路径的最优布局往往不同，应当允许各建一份视图。

4. **错误状态内联到返回值可以简化热循环。** `CompressionResult` 用 `u32::MAX` 表示失败，避免在 4 路批内核里构造枚举。对延迟敏感的 agent 检索循环，这类"把分支与分配移出热路径"的技巧比算法层面的微调更直接。

5. **已知边界要写进源码注释。** 补齐越界的极端情形、`VTable` 跨表混用的限制、段长悬殊时展开失效的原因，都以注释形式留在代码里。主核靠系统视图回答"当前状态如何"，DiskANN 靠代码注释回答"为什么这样排"——agent 平台两者都需要：既能查询运行时状态，也能追溯设计取舍。

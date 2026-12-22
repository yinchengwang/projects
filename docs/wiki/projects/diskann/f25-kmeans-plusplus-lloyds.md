---
project: diskann
feature: kmeans-plusplus-lloyds
title: k-means 与 k-means++ 初始化：D² 加权播种、交替分配/更新，以及为什么仓库里没有「收敛阈值」
page_type: feature
schema_version: 2
refs:
  - path: diskann-quantization/src/algorithms/kmeans/plusplus.rs
    symbols: [kmeans_plusplus_into, kmeans_plusplus_into_inner, update_distances, FailureReason, KMeansPlusPlusError, MicroKernel, accum_full, finish]
  - path: diskann-quantization/src/algorithms/kmeans/lloyds.rs
    symbols: [lloyds, lloyds_inner, distances_in_place, update_centroids, LloydsError, update]
  - path: diskann-quantization/src/algorithms/kmeans/common.rs
    symbols: [square_norm]
  - path: diskann-quantization/src/algorithms/kmeans/mod.rs
    symbols: [lloyds, plusplus]
  - path: diskann-quantization/src/product/train.rs
    symbols: [LightPQTrainingParameters, TrainQuantizer, train, PQTrainingError, was_canceled]
  - path: diskann-quantization/src/multi_vector/block_transposed.rs
    symbols: [BlockTransposed, try_from_matrix_view, try_from_strided]
---

# k-means 与 k-means++ 初始化：D² 加权播种、交替分配/更新，以及为什么仓库里没有「收敛阈值」

## 先讲个场景

PQ 码本训练的核心任务，是把某一维的分段切成 256 个簇并求出每簇的中心向量——这 256 个中心就是一个子码本（codebook）。可以直接用随机抽样，但随机初始化碰运气：若最大的一团和一个孤立点同时被选作初始中心，Lloyd 迭代可能卡在局部最优，子码本覆盖不到一半的数据分布。k-means++ 的出路是让初始中心彼此远离：第一个中心随机抽，之后每个点的被选概率正比于它离最近已选中心的平方距离（D² 加权），远点更可能被选，于是几轮抽完初始中心自然铺开。

选定初始中心后，Lloyds 迭代交替做两件事：把每个样本分给最近的当前中心，再把每个中心移到它那一簇样本的均值。朴素实现是 O(迭代 × n × k × d)。DiskANN 的量化 crate 做了两处工程化改造：一是把数据先打包成 `BlockTransposed<f32, 16>`（每 16 行一块、块内转置），用 SIMD 一次算出 16 个样本对同一中心的距离；二是在 k-means++ 的每次「新增一个中心」时把「算距离、取最小值、累加 D²」三个步骤**融合**成一个 `update_distances` 循环，把开销很重的平方距离算一遍的同时更新全部的最远最近距离和总权重。

这一页讲的是这两个盒子：初始化（`plusplus.rs`）和迭代（`lloyds.rs`）各自的算法、共享的 `BlockTransposed` 预处理、迭代何时停（答案是：按传入的 `max_reps` 固定轮数，而不是误差阈值）、以及 PQ 训练 `product/train.rs` 怎样把它们组合起来。同时要纠正选题里一个和源码不一致的说法：代码**没有**「每轮看中心位移」的收敛判据，也**没有**跨线程分块累加中心的部分和——并行只在 PQ 训练层按分段并行，每个分段内部是单线程的。

<figure class="wiki-viz" data-viz="diskann-kmeans-lloyd-cycle" data-kind="step-machine" data-title="Lloyd 一次迭代：计算最近中心、更新分配、移动中心、刷新矩阵"></figure>

## 一句话职责

`kmeans_plusplus_into(centers, data, rng)` 用 D² 加权抽样把 `centers` 的每一行填成 `data` 中选出的一条样本作为初始中心（按需重复而遗弃重复项）；`lloyds(data, centers, max_reps)` 对给定 `centers` 原地迭代 `max_reps` 轮「按平方 L2 分配 + 按簇均值更新」，返回每个样本的簇编号与最后一轮分配的平方 L2 残差。二者共享 `BlockTransposed<f32, 16>` 预处理与 `square_norm` 预计算，上游由 `LightPQTrainingParameters` 按 PQ 分段并行调用。

## 机制是什么

### k-means++：D² 加权抽样

`kmeans_plusplus_into_inner` 先给 `min_distances` 填满 `f32::INFINITY`（每个数据集点尚未有候选中心时的最近平方距离），并把输出矩阵 `points` 整体清零（选不满时未选的行便留为零向量）。第一步从 `Uniform::new(0, data.nrows())` 随机抽一行作 `points` 的第一行，记下它的 `norms[i]` 作为 `previous_square_norm`。然后从 `current = 1` 到 `expected.min(data.nrows())` 反复做：用上一个被选中心调用 `update_distances`，它同时（a）算出每个数据点到该中心的平方距离，（b）与已有 `min_distances` 取逐元素最小值，（c）把更新后的最小值求和返回为该轮总权重 `s`（返回类型 `f64`）。

接下来用 `Uniform::<f64>::new(0.0, s)` 抽一个阈值 `threshold`，遍历 `min_distances` 累加滚动和 `rolling_sum += d`，当 `rolling_sum >= threshold && d > 0.0 && !picked.contains(&i)` 时选中该点，拷贝其行到 `points` 的 `current` 行，记下其范数。这样，距离越大的点对应的区间宽度越大，越容易被阈值砸中。已选过的点通过 `HashSet` 去重，`d > 0.0` 避免选到与已选中心重合的点。

### 初始化可能失败的三类原因

`FailureReason` 枚举给出 `DatasetTooSmall`（数据点少于要的中心数）、`InsufficientDiversity`（存在与已选中心距离为 0 的点导致选不到新中心，或总权重为 0）、`SawInfinity`（算出无穷或 NaN——`update_distances` 的注释说 NaN 也落入此列或将在比较中导致失败）。`KMeansPlusPlusError` 带 `selected`（已选出几个）、`expected`（要选几个）与 `reason`。`is_numerically_recoverable()` 只在原因是 `DatasetTooSmall` 或 `InsufficientDiversity` 且 `selected > 0` 时返回真：意思是「这套数据点太少或不够分散，已选出的中心先拿着一用也无妨」；而 `SawInfinity` 意味着数据里有 NaN/Inf，要继续也只会得到垃圾，所以不可恢复。

`train.rs` 里对 `kmeans_plusplus_into_inner` 的 `or_else` 正是按这个标志区分：不可恢复的错误包装成 `PQTrainingErrorKind::Initialization` 上抛，可恢复的错误吞掉，沿用已经选出的（部分）中心继续进 Lloyd。`centers` 在初始化开始时先被 `points.add_mut_slice().fill(0.0)` 清零，如果早停，未选到的行保持零向量，仍能作为一个（较差的）中心参与后续迭代。

### Lloyd 的分配步：用范数展开算平方距离

`distances_in_place` 是分配步的核心。对每块 16 个样本（`BlockTransposedRef<'_, f32, 16>` 的每块是 16 × d 个 f32）先把当前块的样本范数读进两个 `f32x8` 向量 `d0`、`d1`（`norms` 参数，即预先算好的 ‖x‖²）。对每个中心 `c`（打包成两条 `f32x8` 的广播向量），逐维累加 `d·c` 到四个 SIMD 累加器 s00、s01、s10、s11（`mul_add_simd` 即 FMA，一次算出「16 个样本对 2 个中心」的四路乘积和）。得到的是内积矩阵 `G = X Cᵀ`。然后用展开式算平方距离：

```
‖x − c‖² = ‖x‖² + ‖c‖² − 2 x·c
```

源码里的补偿正是 `n0 - s00 - s00 + d0`（中心范数减两次内积再加样本范数，用加减代替乘 2 的乘法）。这个过程对每一对中心都执行，并用对比 `d1.lt_simd(d0)` 构造掩码，`update` 函数根据掩码在 `(distances, nearest)` 两个元组符号上同时选择，维护 16×2 条通道各自的最小距离与对应中心编号。内层循环结束后 `nearest` 的前 16 位（对余数块取实际个数量）被打包写回 `nearest` 缓冲（`store_simd` / `store_simd_first` 带掩码），同时 `residual` 累加每个样本的最小距离。

### Lloyd 的更新步：用 f64 累计后归还 f32

`update_centroids` 有两张临时表：`sums: rowmajor::Owned<f64>` 的形状是 `center_count × dim`，初始全 0；`counts: Vec<u32>` 长度 `center_count`，初始全 0。遍历数据行与对应分配的 `map`，对每个样本 `counts[c] += 1`，并把样本的每一维加进该簇的累加行（`*s += *r as f64`）。然后对每个中心执行 `count = (*count).max(1)`（空簇不除 0，保持除以 1——空簇的中心被设为 0/1 = 0 吗？不是：空簇 `sum` 全 0，除以 `max(count,1)=1` 得 0，源码注释说「如果 count 为 0 我们不想除它以免 NaN」），`*c = (*s / count as f64) as f32`。用 `f64` 累加是为了成千上万个样本求和时的数值精度；结果通过 `as f32` 返回矩阵需要的小数类型。

### 迭代控制：`for i in 0..max_reps`

`lloyds_inner` 的内部循环标得很直白：`for i in 0..max_reps` 先调 `distances_in_place` 得到 `assignments` 与 `residual`（此时中心是旧的），然后 `update_centroids` 移动中心，再在非最后一轮时重算 `center_square_norms = centers.rows().map(square_norm).collect()`（最后一轮不必再更新范数，因为不会再分配）。它返回 `(assignments, residual)`——注意 `residual` 是**最后一次分配时**（旧中心、刚得到的簇）的残差，而非更新后中心的残差。函数**不计算中心位移**，也不比较前后残差，不做早停：调用方要多少轮就做多少轮。所谓「收敛判据」在此实现里就是 `max_reps` 到点即止。

<figure class="wiki-viz" data-viz="diskann-kmeans-err-curve" data-kind="curve-plot" data-title="迭代轮数与类内平方误差：前几轮下降快，之后趋于平台"></figure>

## 数据结构长什么样

### 三个长期驻留的矩阵视图与缓冲

`lloyds(data: rowmajor::Ref<'_, f32>, centers: rowmajor::Mut<'_, f32>, max_reps)` 接收的是「数据视图、中心可变视图、轮数」。`lloyds_inner` 额外接收 ±预处理后的 `square_norms: &[f32]`、`transpose: BlockTransposedRef<'_, f32, 16>`，以及内部用到的 `center_square_norms: Vec<f32>`、`assignments: Vec<u32>`（长度 `num_data`）、`residual: f32`。`lloyds()` 在进入内层前做 `BlockTransposed::<f32, 16>::try_from_matrix_view(data)?`，打包失败（偏移或长度溢出）返回 `LloydsError`；`square_norms` 用 `common::square_norm` 对每行预计算（因为分配步反复用到，预先算省去每轮重复）。仓库注释里说明打包会把最后不足 16 行的尾块补零到 16 行，分配也按块粒度，所以在 `distances_in_place` 里对尾块只处理实际行数（`remainder.min(8)` 与余量）。

### `BlockTransposed<f32, GROUP>`：每 16 行一块、块内按维转置

这是 `multi_vector/block_transposed.rs` 里的通用矩阵表示，但 kmeans 这里用的是它的视图 `BlockTransposedRef<'_, f32, 16>`：`num_blocks` = ceil(n/16)，每块有 `16 × d` 个 `f32`，第 i 块的存储顺序是「对每一维 k 连续放 16 个样本的该维值」。这种排布让 `accum_full(block_ptr, this)` 从块里逐维加载两条 `f32x8`（前 8 个样本、后 8 个样本）并与广播的中心标量做 `mul_add_simd`，一次计算 16 个样本对同一维的分布。`accum_full` 返回 `(s0 * -2.0, s1 * -2.0)` 这一已经取负倍的中间量，`finish` 里再 `+ splat + norms` 完成平方距离。

### 初始中心的矩阵与 `picked` 集合

k-means++ 写到的是 `centers: rowmajor::Mut<'_, f32>`（形状 `ncenters × dim`），`picked: HashSet<usize>` 记录已选行下标，`min_distances: Vec<f32>`（初值全 `f32::INFINITY`，长度 `nrows`）。注意 `kmeans_plusplus_into` 每次会为 `norms` 重算一整个数组（`vec![0.0; nrows]` 再对每行 `square_norm`），并构造 `BlockTransposed::<f32, GROUPSIZE>::try_from_matrix_view(data)`——`GROUPSIZE` 是 16。打包溢出时 `FailureReason::PackingOverflow(err)` 被装进错误，`is_numerically_recoverable` 对它是 `false`（非数值问题、无法恢复）。

### 缓冲与形状约定

`assignments: Vec<u32>` 长度恰好 `num_data`，每个样本一个中心编号（合法范围 `0..centers.nrows()`）；`min_distances: Vec<f32>` 同样长 `num_data`，k-means++ 阶段每轮被 `update_distances` 覆写为「已选中心集合中的最近平方距离」；`center_square_norms: Vec<f32>` 长度 `centers.nrows()`，每轮 Lloyd 更新中心后逐行重算（末轮除外）。三点值得放在一起看：第一，`assignments` 与 `min_distances` 都是按样本排的稠密一维数组，不是按簇分组的倒排表，所以更新步才需要顺序遍历所有样本累加进 `sums[center]`。第二，`data` 与 `centers` 通过 `rowmajor::Ref` / `rowmajor::Mut` 视图访问，所有权仍在调用方，`lloyds` 只负责确保 `ncols` 相等与打包。第三，`BlockTransposed` 视图的行仍是逻辑顺序的 `num_data`，只有底层存储顺序变了，这保证了打包前后 `norms` 与 `assignments` 的下标一一对应。

### 错误类型的字段

`FailureReason` 四个变体（`DatasetTooSmall`、`InsufficientDiversity`、`SawInfinity`、`PackingOverflow(Overflow)`），每个有 `#[error]` 的中文可读文本与 `Display` 实现，测试 `test_error_display` 断言前三个文本与源码常量一致。`KMeansPlusPlusError` 用 `#[error("only populated {selected} of {expected} points")]` 把计数展示在顶层，`#[source]` 挂着具体原因，调用方可用 `std::error::Error::source()` 取原因。Lloyds 端只有 `LloydsError(#[from] Overflow)` 一个变体，因为 Lloyd 本身不返回数值错误，NaN 数据只会让结果变差，不会在这里报错。

<figure class="wiki-viz" data-viz="diskann-kmeans-pq-lanes" data-kind="timeline-gantt" data-title="PQ 训练的各分段并行车道：每段独立完成初始化与 Lloyd，最后顺序拼装"></figure>

## 怎么实现的

### 第一步：入口的参数检查与预处理溢出

`lloyds` 先 `assert_eq!(data.ncols(), centers.ncols())`：数据维度与中心维度不一致是调用方错误，直接 panic。随后 `BlockTransposed::<f32, 16>::try_from_matrix_view(data)?` 可能因「补齐到 16 的倍数」而溢出（注释 `LloydsError` 的说明：即使行主序视图本身合法，补齐后的扩展量或存储大小也可能溢出），这时返回错误而不是 panic。`kmeans_plusplus_into` 同样先检查列的相等，再按 `GROUPSIZE = 16` 打包，打包失败用 `KMeansPlusPlusError::new(0, centers.nrows(), FailureReason::PackingOverflow(err))` 返回——注意 `selected` 记 0，表示还没选任何一个点。

### 第二步：预计算平方范数

`common::square_norm` 对每一行求平方和。Lloyd 用它算 `<n>` 与 `<ncredits>`；kmeans++ 也用它算 `norms[i]` 与 `this_square_norm`。由于平方距离的展开式需要 ‖x‖² 与 ‖c‖²，预先计算一次在后续每轮里只需做减法与加法。

### 第三步：k-means++ 的第一个中心与空数据分支

`kmeans_plusplus_into_inner` 开头 `points.as_mut_slice().fill(0.0)` 清零输出矩阵。用 `Uniform::new(0, data.nrows())` 探测空数据集：`Err` 时如果 `expected == 0`（不需要中心）返回 `Ok(())`，否则报 `DatasetTooSmall` 带 `selected = 0`。否则抽第一行，`points.row_mut(0).copy_from_slice(data.row(i))`，插入 `picked`，`previous_square_norm = norms[i]`，`selected = 1`。

### 第四步：`update_distances` 的融合三件事

从 `current = 1` 到 `min(expected, nrows)` 的循环里，上一轮刚选出的中心 `last = points.row(current - 1)` 作为 `this`。`update_distances` 在它的 `for_each` 里逐块处理样本，每块先 `accum_full` 算内积的负二倍，再 `finish` 加上数据范数与中心范数广播值得到距离向量 `distances0`、`distances1`；把当前 `mins` 读进向量，用 `lt_simd` 比较并 `select` 选出较小值（`mask0.select(distances0, current_distances0)`），写回 `mins`；最后把更新后的最小值按通道转为 f64 累加到 `rolling_sum`。返回的 `f64` 是该候选覆盖之后所有样本最近平方距离之和 `s`。

### 第五步：按权重抽样与失败分支

`Uniform::<f64>::new(0.0, s)` 有三种结果，源码逐一处理：

- `Ok(distribution)`：抽 `threshold`，用 `rolling_sum: f64` 累加 `min_distances`（注意源码把 f32 转成 f64 再累加，避免 f32 在大数据上丢精度），在 `rolling_sum >= threshold && *d > 0.0 && !picked.contains(&i)` 时选中该点。
- `Err(EmptyRange)`：说明 `s == 0.0`，即所有剩余点都与已选中心重合（或全是零），没有可区分的新中心——`{}` 空分支表示这一轮什么也不做，然后检查 `selected != current + 1` → 返回 `InsufficientDiversity`（在循环末尾的统一检查里）。
- `Err(NonFinite)`：`s` 为无穷或 NaN → 返回 `SawInfinity`。

选中的点拷贝进 `points.row_mut(current)`，记入 `picked` 与 `previous_square_norm = norms[i]`，`selected = current + 1`，`break` 离开遍历。

### 第六步：循环末尾的完整性检查

每轮结束若 `selected != current + 1`（没选出），立即 `Err(KMeansPlusPlusError::new(selected, expected, FailureReason::InsufficientDiversity))`。循环结束后若 `selected != expected`（例如 `expected > data.nrows()`，循环只跑到 `data.nrows()`），报 `DatasetTooSmall`。`Ok(())` 只在正好选满 `expected` 个点时返回。这种「每次选完都验 + 循环末尾再验」的两道检查覆盖了空范围与数据不足两种情形。

### 第七步：Lloyd 的主循环与范数刷新

`lloyds_inner` 先算一遍 `center_square_norms`（最初的给定中心），分配缓冲 `assignments = vec![0; num_data]`。`for i in 0..max_reps` 内：`residual = distances_in_place(transpose, square_norms, centers.as_view(), &center_square_norms, &mut assignments)`；`update_centroids(centers.as_view_mut(), data, &assignments)`；若 `i != max_reps - 1`，重新对 `centers.rows()` 求 `square_norm` 写进 `center_square_norms`（下一轮分配要用）。注意这里中心范数刷新跳过最后一轮：最后一轮中心已经更新但不会再被用来分配，省一次开销。`max_reps == 0` 时循环一次也不执行，返回全 0 的 `assignments` 与 `residual = 0.0`。

### 第八步：`distances_in_place` 的两级循环

外层 `for i in 0..dataset.full_blocks()`，对每个满块取 `data_norms` 的两段 `f32x8`（`d0`、`d1`），把初始最优距离设为 `f32::INFINITY`、最优编号设为 `u32::MAX`（`t0`、`t1`）。内层 `for row_start in (0..last_pair).step_by(2)` 每次两行中心：调 `process_block_unroll_2`（对数据块每个维度广播两个中心并做四条 FMA）得到四组内积 `s00`、`s01`、`s10`、`s11`；用对应中心范数做两份 `n0 - s00 - s00 + d0` 与 `n1 - ...` 还原平方距离。如果中心数是奇数，单独用 `process_block_no_unroll` 处理最后一个中心。随后 `update(update(t0, (s00, r0)), (s10, r1))`：`update` 按逐通道的 `d1 < d0` 掩码在距离与编号上同时选择最小值。

### 第九步：尾块与残差

`dataset.remainder()` 非零时，第 `full_blocks()` 个块被处理：只把前 `lo = remainder.min(8)` 与 `hi = remainder - lo` 个通道载入（`load_simd_first`）与写回（`store_simd_first`），残差用 `keep_first(diskann_wide::ARCH, lo).select(residual + t0.0, residual)` 只加有效通道。最后 `residual.sum_tree()` 把各通道残差归约成一个 `f32` 返回。整个分配步没有显式分支选择「块内第几个样本」的循环，而是把 16 个样本并行算完、再用掩码处理尾部。

### 第十步：使用方的组合与并行

`LightPQTrainingParameters::train` 用 `schema:(ChunkOffsetsView)` 为每个分段 `i` 创建 `thunk(i)`：校验维度 `data.ncols() == schema.dim()`；从 `data` 切出该段列范围（`Strided::try_from_data(&data.as_slice()[range.start..], ...)` 得到长度为段宽度的跨步视图）；构造 `BlockTransposed::<f32, 16>::try_from_strided(view)`；算 `norms`；以 `rowmajor::Owned::try_from_element(ncenters, range.len(), 0.0)` 分配中心矩阵。以分段号做种子的随机数生成器（`rng_builder.build_boxed_rng(i)`）调 `kmeans_plusplus_into_inner` 初始化，按住 `is_numerically_recoverable` 决定是否报 `Initialization` 错误，再调 `lloyds_inner` 迭代 `trainer.lloyds_reps` 轮。返回该段的中心矩阵（`Owned`），所有段的结果随后**顺序**拼成一个 `ncenters × schema.dim()` 的大矩阵（对每个段 `offsets = schema.at(i)`，把每行中心写进对应列区间）并包成 `BasicTable`。

`Sequential` 与 `Rayon` 的区别只在外层 thunk 的集合是否 `into_par_iter()`：两个 `Collect` 到 `Vec` 时按 `i` 的顺序返回，因此拼装阶段与线程数无关。每个分段内部的 k-means++ 与 Lloyd 是纯单线程代码——不存在「多个线程分块计算同一个中心的部分和再合并」的机制。如果在 `rayon` 特性关闭下选择 `Parallelism::Rayon`，源码层会因 `#[cfg(feature = "rayon")]` 分支不成立而编译错误。另外 `train` 里在每个分段开始前以及 k-means++ 之后各检查一次 `cancelation.should_cancel()`，命中时返回 `PQTrainingError { kind: Canceled, chunk: i, ... }`，`was_canceled()` 为真。

## 一次操作里数据怎么变

以「某分段 d_in = 16 维、n = 10 000 条、ncenters = 256、lloyds_reps = 4」为例，看数据在几个结构之间的形态变化。

| 时刻 | 动作 | 数据变化 | 备注 |
|---|---|---|---|
| 0 | 调用 `train` | 输入 `data: rowmajor::Ref`（n × D）、分段偏移表 | `data` 只读，不拷贝整表 |
| 1 | 为分段 i 准备 | 从 `data` 切出列范围 `[range.start..]`，构造长度为段宽的 `Strided` 视图；`BlockTransposed::<f32, 16>::try_from_strided` 复制成块转置；`norms: Vec<f32>` 长度 n；`centers` ncenters × 段宽，初始全 0 | 打包是拷贝换 SIMD；`strided` 只是视图 |
| 2 | `kmeans_plusplus_into_inner` | `centers` 行 0 被第一条随机样本覆盖；`min_distances` 各点离中心 0 的平方距离；`picked` 含 1 个下标 | 每轮新增 1 行中心，`min_distances` 取更小的值 |
| 3 | 选满 256 个中心 | `centers` 每行是一条选中的数据行；`min_distances` 为各点到最近中心的距离；`picked` 大小 256 | 若 `InsufficientDiversity` 则未选满，调用方可容忍时 `centers` 未选行为 0 |
| 4 | `lloyds_inner` 第 1 轮 | `distances_in_place` 重写 `assignments`（每样本一个 u32 中心编号）与 `residual`；`update_centroids` 把 `centers` 原地改成各簇均值；刷新 `center_square_norms` | `assignments` 与 `residual` 是旧中心下的结果 |
| 5 | 第 2 … 4 轮 | 同上去更新 `assignments`、`residual`、`centers`；最后一轮不刷新 `center_square_norms` | 固定轮数，不看阈值也不看中心位移 |
| 6 | 返回该段结果 | `Ok(centers)`（`Owned`），各并行任务产出自己的中心矩阵 | 单个分段的初始化与迭代都在本任务内 |
| 7 | 拼装 | 顺序遍历 `pivots` 的每一段，把其每行中心写入 `packed` 的列区间；`BasicTable::new` 包成码本 | 拼装只按分段顺序一次遍历，与并发数无关 |

整个过程中「样本数据」没有任何时候被修改：`data` 与打包后的 `transpose` 都是只读；只有中心矩阵被反复原地更新，`assignments`、`min_distances`、`center_square_norms` 是每轮重写的可复用的工作缓冲。这正好也是「样本不动、中心动」在图里表达的：Lloyd 迭代改变的是对样本的分组标签与中心位置，不是样本自身的值。

再细看每轮内部两个数组的写入次序。`distances_in_place` 按块遍历样本时，写 `nearest` 的位置与数据行一一对应（满块写 16 个 u32，尾块只写 `remainder` 个），并返回「按本块最优中心算出的距离之和」作为新 `residual`。因此一轮结束后 `assignments[j]` 一定指向在该轮中心下使 `assignments[j]` 对应的中心最近的那一簇——不存在部分样本沿用上一轮标签的情况（若某样本对旧中心与新中心的距离相等，`update` 用的是严格小于 `lt_simd`，平局时保留先遇到的那个编号）。随后 `update_centroids` **只读** `assignments` 不修改它，把 `centers` 按簇重写；所以第 k 轮的 `assignments` 与第 k+1 轮的 `centers` 是配对出现的：第 k+1 轮开始时，中心的改变与上一轮标签一致，但尚未按新中心重新归类。把这一「标签总是滞后于中心」的关系想清楚，就不会误以为 `residual` 反映的是更新后中心的误差。

出错时的数据变化也值得记录。若 `kmeans_plusplus_into_inner` 在选到第 m 个中心时失败，已写入 `centers` 前 m 行的是真实样本副本，第 m 行之后保持零；`min_distances` 与 `picked` 是局部变量、随函数返回被丢弃。如果调用方吞掉这个错误继续 Lloyd，从零向量开始迭代的中心会把聚类「拉」到过原点的一簇，后续轮次可能把这些零点中心移到非零位置——所以在每个 PQ 分段的日志里记录一次可恢复初始化失败，对事后解释码本质量是有用的。

## 关键取舍

**取舍一：固定轮数 vs 阈值/位移收敛。** `lloyds` / `lloyds_inner` 只做 `max_reps` 轮，没有「两轮中心位移小于 ε 就停」或「残差变化小于阈值就停」。好处是行为可预测、运行时恒定、不需要调 ε；代价是可能多跑几轮收益递增很小的迭代，也可能在未收敛处硬停。调用方通过 `lloyds_reps`（如 `LightPQTrainingParameters::new(ncenters, lloyds_reps)`）控制预算。

**取舍二：k-means++ 初始化 vs 随机初始化。** D² 加权播种显著改善中心分布，但每次播种都要把所有点到全部已选中心的最近距离维护一遍——`update_distances` 把它与「选下一中心」融合进同一遍循环，所以每新增一个中心付一次 O(n·d)。代价是启动比纯随机贵，收益是后续 Lloyd 更少陷入局部最优。

**取舍三：16 行块转置 vs 行主序直接算。** 转置后 16 个样本同维相连、正好填充两条 8-lane SIMD，中心广播一次覆盖 16 个样本；代价是需额外构造并复用 `BlockTransposed`（内存量略高于原数组），且要处理不足 16 的尾块（`load_simd_first`/`store_simd_first` 与掩码）。

**取舍四：距离展开为范数加减 vs 直接算差。** `‖x-c‖² = ‖x‖² + ‖c‖² - 2x·c` 只需每块计算内积并加减预先求好的范数，利用了内积可用 FMA 批量算的优势；代价是浮点相消可能带来精度问题（`plusplus.rs` 注释也提到计算出的距离理论上可能为负，所以选了 `d > 0.0` 作为门槛），而且需要维护两份范数缓存。

**取舍五：f64 累加 vs f32。** `update_centroids` 的 `sums` 用 f64 累加样本坐标，避免数千到上万条累加时 f32 精度损失；代价是累加表内存翻倍、计算稍慢。中心范数更新却用 f32 的 `square_norm`，属于折中：范数只是用于比较的近似值。

**取舍六：单线程迭代 + 外层按分段并行 vs 分段内多线程。** 现有实现通过 PQ 的分段天然并行（每段一个任务），每个分段内 k-means++ 与 Lloyd 串行执行；这样每个分段的中心独立、不共享可变状态，也没有跨线程的部分和合并。环境未启用 `rayon` 特性时只能用 `Sequential`。

## 边界与常见误解

**误解一：以为 Lloyd 每轮检查中心位移或残差变化决定是否早停。** 源码 `lloyds_inner` 是 `for i in 0..max_reps` 无条件循环，没有收敛判断、也没有阈值参数。`max_reps` 到点就停。

**误解二：以为中心更新是多个线程分块求部分和再合并。** 没有这样的结构。每次 Lloyd 迭代的分配与更新在本任务内串行执行（SIMD 仅在 16 个样本的通道上并行）；跨线程并行发生在 `train.rs` 按 PQ 分段调度的层次，每个分段拿到完整结果后按顺序拼装。

**误解三：以为 `min_distances` 或 `residual` 是「当前中心的误差」。** `lloyds_inner` 返回的 `residual` 来自最后一轮 `distances_in_place`，用的是**更新前**的中心与刚算出的分配；`update_centroids` 之后没有重算。若要看更新后中心的误差，需要额外算一遍分配。

**误解四：以为空簇的中心保持原值或得到 NaN。** `update_centroids` 用 `count.max(1)` 避免除零，空簇的 `sum` 全 0，除以 1 得 0，所以该中心被置零（而不是保留旧值）；后续迭代簇可能重新被占用。

**误解五：以为 k-means++ 失败总要中止训练。** `DatasetTooSmall`、`InsufficientDiversity` 在 `selected > 0` 时 `is_numerically_recoverable` 为真，`train.rs` 会吞掉这类错误，用已选中心（未选满的行保持初始的 0）继续进入 Lloyd；只有 `SawInfinity` 与打包溢出不恢复，包装成 `PQTrainingErrorKind::Initialization`。

**误解六：以为 `centers` 与样本都不变。** k-means++ 把选中的样本行写入 `centers` 前先清零整个 `centers`（`points.as_mut_slice().fill(0.0)`），之后 `points` 不断被选中的样本覆盖；Lloyd 的 `update_centroids` 用 `centers.as_view_mut()` 原地改中心。样本 `data` 只读不修改。

**误解七：以为计算结果与线程数/调度顺序无关。** 各分段独立训练、结果按 `i` 顺序拼装，所以在不同线程数下分段的输入与顺序一致；但 k-means++ 的随机性由传入的 RNG 决定，若 RNG 种子依分段固定则结果确定，否则不保证可复现。

**误解八：以为距离计算结果精确相等。** 范数展开与 FMA 累加会引入浮点误差；`distances_in_place` 的测试给了带随机偏移的样本，用 `assert_eq!` 对比朴素 `SquaredL2` 的求和结果（在那些测试规模下成立），但一般情形下极小的误差可能导致某点被分到与朴素实现不同的中心（平局或接近边界处），算法本身不是精确算术。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `diskann-quantization/src/algorithms/kmeans/plusplus.rs` | `kmeans_plusplus_into` / `kmeans_plusplus_into_inner` / `update_distances` / `MicroKernel` | D² 加权初始化与融合的最近距离更新 |
| `diskann-quantization/src/algorithms/kmeans/plusplus.rs` | `FailureReason` / `KMeansPlusPlusError` | 失败分类与可恢复性判断 |
| `diskann-quantization/src/algorithms/kmeans/lloyds.rs` | `lloyds` / `lloyds_inner` / `distances_in_place` / `update_centroids` | 固定轮数 Lloyd、SIMD 分配与均值更新 |
| `diskann-quantization/src/algorithms/kmeans/common.rs` | `square_norm` | 样本/中心平方范数预计算 |
| `diskann-quantization/src/product/train.rs` | `LightPQTrainingParameters` / `TrainQuantizer::train` / `PQTrainingError` | 按 PQ 分段组合初始化与迭代、取消检查与拼装 |
| `diskann-quantization/src/multi_vector/block_transposed.rs` | `BlockTransposed` / `try_from_matrix_view` / `try_from_strided` | 16 行块转置预处理 |

## 参考

- [DiskANN 官方仓库](https://github.com/microsoft/DiskANN)：PQ 码本训练与 kmeans 模块出处。
- [Arthur, Vassilvitskii. k-means++: The Advantages of Careful Seeding. SODA 2007](https://theory.stanford.edu/~sergei/papers/kMeansPP-soda.pdf)：D² 加权初始化的原始论文。
- [Lloyd, S. Least squares quantization in PCM. IEEE Trans. Information Theory, 1982](https://ieeexplore.ieee.org/document/1056489)：Lloyd 迭代形成的均值更新方法。
- [Jégou, H. et al. Product Quantization for Nearest Neighbor Search. TPAMI 2011](https://ieeexplore.ieee.org/document/5432202)：PQ 每段独立做 k-means 的训练背景。

## 与主核 / AI 的关系

主核向量索引目前在 FAISS-like 的 IVF、HNSW 或自研索引上做训练与检索时，码本与聚类是所有近似最近邻结构共有的核心。DiskANN 的这份 k-means 实现给出五条工程启示：

1. **初始化与迭代是两个可分别替换的盒子。** k-means++ 只负责填好 `centers` 这个矩阵，Lloyd 只读它并反复改它；任何「找更好初始中心」的新算法可以接进来，不必动 SIMD 分配核。agent 检索里若要对文档簇、工具聚类或记忆桶做在线重聚类，也可沿用这种分工。

2. **计算能融合就融合。** `update_distances` 一遍循环同时算「新中心到各点距离 / 取每组最小值 / 求总权重」，比先存矩阵再归约省内存带宽。平台做任何「每次多一个候选就要更新全局统计」的任务，都可按同型的三合一循环组织。

3. **预算而非阈值。** 固定 `lloyds_reps` 让训练可预测、可取消（`train.rs` 有取消检查）。agent 的批量离线任务常需可控时间上界，固定轮数加显式取消比「跑到收敛」更易排程。

4. **失败分类决定是否继续。** `is_numerically_recoverable` 区分了「数据不够但还能用」与「出现 NaN 不能继续」；训练流程据此容忍或上报。平台对低质量输入也应能区分可降级问题与必停问题。

5. **数字算得准要分清场合。** 中心均值用 f64 累加，范数/距离却用 f32 近似以换吞吐。主核若自建聚类或量化器，应当在高频的相似度计算与低频的统计求和之间分别选择精度，而不是全程一个类型通吃。

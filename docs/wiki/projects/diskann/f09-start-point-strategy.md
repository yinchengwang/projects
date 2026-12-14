---
project: diskann
feature: start-point-strategy
title: 起点选择策略：五种入口向量如何被算出来并钉进图里
page_type: feature
schema_version: 2
refs:
  - path: diskann/src/graph/start_point.rs
    symbols: [StartPointStrategy, RandomVectors, RandomSamples, Medoid, LatinHyperCube, FirstVector, SampleableForStart, StartPointError, count, compute, Display]
  - path: diskann-utils/src/sampling/medoid.rs
    symbols: [ComputeMedoid, compute_medoid, SquaredL2]
  - path: diskann-utils/src/sampling/latin_hypercube.rs
    symbols: [SampleLatinHyperCube, sample_latin_hypercube]
  - path: diskann-utils/src/sampling/random.rs
    symbols: [WithApproximateNorm, with_approximate_norm, RoundFromf32, StandardNormal]
  - path: diskann-benchmark/src/index/build.rs
    symbols: [set_start_points, single_or_multi_insert]
  - path: diskann-benchmark/src/inputs/graph_index.rs
    symbols: [IndexBuild, StartPointStrategyRef, inmem_parameters, frozen_points]
  - path: diskann/src/graph/glue.rs
    symbols: [SearchAccessor, starting_points, start_point_distances, is_not_start_point]
---

# 起点选择策略：五种入口向量如何被算出来并钉进图里

## 先讲个场景

Vamana 图是一次插入一条向量长出来的，但第一条向量插进来时图是空的——它没有邻居可走。搜索也一样，给定任意查询向量，总得先有一个"入口点"把它放进图的某个顶点，之后才有边可以沿着贪心往下跳。这个入口就是**起点（start point）**：它是一小撮预先钉在图里的特殊顶点，搜索一开始先算查询到每个起点的距离，挑最近的几个当作初始 beam，然后才开始正常的图游走。

起点的位置直接决定搜索的起跑线。若起点恰好落在查询附近，几跳就能收敛；若起点在数据集的边缘、方向完全相反，就得先横穿整张图才能靠近目标，多付出好几跳。注意这里有个容易混淆的因果：**起点差只会拖慢搜索，不会让搜索漏掉答案**——只要 l_build 足够大、图本身连通，贪心搜索最终仍会走到目标邻域，只是路更远。真正会被起点坑到的是延迟，不是召回。

DiskANN3 把"怎么挑起点"做成一个独立的枚举 `StartPointStrategy`，五种选法各有各的参数与脾气：随机定模长向量、从数据里随机采样、质心、拉丁超立方采样、第一条向量。这一页讲清三件事：五种策略各自要填哪些参数、算出来的向量怎么变成 provider 里被冻结的起点顶点、以及为什么起点质量影响延迟而非召回。读完你应该能回答：为什么 `Medoid` 和 `FirstVector` 只给一个起点，而另外三种可以给多个；为什么 `RandomSamples` 会在构造期就报错；以及起点是怎么在搜索开始那一瞬间被塞进候选队列的。

## 一句话职责

`StartPointStrategy` 是一个按策略分支的起点发生器：`compute` 把一份训练数据矩阵变成 `rowmajor::Owned` 的起点向量矩阵，`count` 报告需要几个起点，构建期由 `set_start_points` 把向量写进 provider 的冻结槽位，搜索期由 `starting_points` / `start_point_distances` 把它们当作初始 beam 的入口。

## 机制是什么

### 起点是图里被"冻结"的顶点

起点不是普通数据点。provider 在构造时会为它们预留一段独立的槽空间——内存后端的 `DefaultProviderParameters` 里有个 `frozen_points` 字段，值正是 `start_point_strategy.count()`；BfTree 后端对应的是 `num_start_points`。这段空间与可插入的普通点隔开：起点 ID 从一开始就存在、不可被删除、也不参与常规插入的 ID 分配。源码里 `is_not_start_point` 返回的闭包就是干这个的——它把起点 ID 收进一个 `HashSet`，让邻接表与删除逻辑能一眼把起点排除在外。

这样设计的好处是起点永远可用。无论图被更新成什么样，搜索总能找到入口；而起点自己的邻接表在 `set_start_points` 时被初始化成空，之后随其他点插入反向边而逐渐长出来。

### 五种策略与它们各自的参数

`StartPointStrategy` 是个 `Copy` 枚举，五个变体：

- **`RandomVectors { norm, nsamples, seed }`**：不取自数据，直接按给定模长 `norm` 生成 `nsamples` 个随机向量。它用 `StdRng::seed_from_u64(seed)` 固定随机源，再对每个向量调 `WithApproximateNorm::with_approximate_norm`，后者用标准正态分布 `StandardNormal` 采样后缩放到位。源码注释点明这么做是为了让点均匀落在球面上，"making the graph easier to navigate"。
- **`RandomSamples { nsamples, seed }`**：从数据集里按 seed 随机抽 `nsamples` 行原样作为起点。用 `rand::seq::index::sample` 抽不重复下标，再逐行 `copy_from_slice`。
- **`Medoid`**：算全数据的质心（中位数点），只给一个起点。它调 `ComputeMedoid::compute_medoid`——先按 f64 累加求均值向量，再用 `SquaredL2` 找出离均值最近的那一行，返回的是真实存在的数据行而不是均值本身。
- **`LatinHyperCube { nsamples, seed }`**：拉丁超立方采样，前提是数据近似均匀分布。它把行按 `step = nrows / num_samples` 切成若干段，每个采样点在自己的段里随机取一个值，再把各维度在向量之间打乱，让样本分散到不同区域。
- **`FirstVector`**：直接取数据集第一行，只给一个起点。

`count` 方法把"一个还是多个"写成硬事实：`Medoid` 与 `FirstVector` 返回 1，其余三个返回 `nsamples.get()`。这不是任意决定——质心与首行在数据里唯一存在，算出来只有一个；随机与采样类天然可以要多个，多起点能从不同方向同时开展搜索，降低"起点偏了"的概率。

<figure class="wiki-viz" data-viz="diskann-startpoint-matrix" data-kind="matrix-grid" data-title="五种起点策略与所需参数、起点数量的对照矩阵"></figure>

### 参数校验分散在两处

起点策略的参数校验不是一处完成的，而是分在枚举内部与 benchmark 前端两层。`nsamples` 的类型是 `NonZeroUsize`，从类型层面挡住"零个起点"；`count()` 依赖它，`inmem_parameters` 里 `frozen_points: NonZero::new(...)` 也依赖它非零。

真正的数量校验在 `compute` 里按策略分支：`RandomSamples` 先检查 `nsamples.get() > train_data.nrows()`，超了就返回 `StartPointError::NotEnoughTrainingData`，把 requested 与 found 都带上；`FirstVector` 调 `train_data.get_row(0)`，空数据返回同样的错误（requested=1, found=0）。其余策略要么不读数据（`RandomVectors`），要么由底层采样函数兜底。`StartPointError` 另两个变体 `MatrixRowError` 与 `MatrixLayout` 分别对应取行失败和矩阵布局错误。这套"按策略分支校验"的写法，正是矩阵图要展示的重点：不同策略对参数的要求完全不同，不能用一套统一校验盖过去。

### 起点怎么进入图：构建期与搜索期两条链

构建期：benchmark 的 `IndexBuild` 把策略字段标成 `#[serde(with = "StartPointStrategyRef")]`，配置文件里写字符串（snake_case），反序列化时还原成枚举。真正落地在 `diskann-benchmark/src/index/build.rs` 的 `set_start_points`——一行 `start_strategy.compute(data)` 把矩阵算出来，紧接着 `provider.set_start_points(start_points.rows())` 把起点向量写进 provider 的冻结槽位。之后 `single_or_multi_insert` 才开始逐条插入普通数据。顺序很重要：**先有起点，才有插入时搜索的初始入口**。

搜索期：`Knn::search` 先调 `accessor.num_starting_points()` 得到起点数，用 `index.search_scratch(l, num_start_ids)` 分配 scratch 空间，再进 `search_internal`。`SearchAccessor` 契约要求 `starting_points` 与 `start_point_distances` 彼此一致（文档称 Start Point Coherence）——前者给 ID 列表，后者批量算查询到每个起点的距离，两者必须在数量与 ID 上吻合，否则 beam 初始化就会错位。

<figure class="wiki-viz" data-viz="diskann-startpoint-selection-flow" data-kind="flow-chart" data-title="构建期按策略挑选起点并写入 provider 冻结槽位的分叉"></figure>

### 为什么起点影响延迟而不是召回

把起点想成树搜索的根。从根节点到任意叶子都有路径，只要图连通、搜索窗口 l 够大，贪心总是能一路下降到达目标邻域——路径长一点，但最终到达的节点集合差别不大。所以起点的质量主要体现在**要走多少跳**：好起点几跳收敛，差起点要横穿图。

`trace-path` 图会用同一条查询、两个不同起点对比：从靠近目标的质心出发，路径短而直；从边缘的首行出发，先要爬过一串中转节点。两条路径最终都会抵达同一片近邻区——这正是"影响延迟不影响召回"的可视化证据。工程上的结论是：起点选择主要是一个延迟优化旋钮，质心通常是最稳的默认（benchmark 的 `IndexBuild::example` 与 inmem2 的建图代码都直接用 `Medoid`）；只有在数据分布特殊、质心恰好落在空旷区时，才考虑拉丁超立方或多起点方案把入口分散开。

## 数据结构长什么样

### StartPointStrategy 的五个变体

枚举定义在 `diskann/src/graph/start_point.rs`，`#[derive(Debug, Clone, Copy, PartialEq)]`。三个变体带命名字段，两个是无字段单元变体：

| 变体 | 字段 | 起点数 | 是否取自数据 |
|---|---|---|---|
| `RandomVectors` | `norm: f32` / `nsamples: NonZeroUsize` / `seed: u64` | nsamples | 否，按模长合成 |
| `RandomSamples` | `nsamples: NonZeroUsize` / `seed: u64` | nsamples | 是，整行复制 |
| `Medoid` | 无 | 1 | 是，质心行 |
| `LatinHyperCube` | `nsamples: NonZeroUsize` / `seed: u64` | nsamples | 是，分段抽样后打乱维度 |
| `FirstVector` | 无 | 1 | 是，第 0 行 |

`Display` 实现把每个变体格式化成可读性字符串，例如 `RandomVectors(norm: 1.2, nsamples: 10, seed: 42)`，benchmark 的 `summarize_fields` 直接拿它打印配置摘要，所以调试日志里能一眼看出用的是哪种策略与什么参数。

### SampleableForStart：能力约束而非具体类型

`compute` 要求元素类型 `T: Copy + SampleableForStart`。这个 trait 是个**空标记 trait**，通过 blanket impl 自动给所有同时满足四个能力的类型加上实现：`ComputeMedoid`、`SampleLatinHyperCube`、`RoundFromf32`、`WithApproximateNorm`。这四个 trait 分别来自 `diskann-utils` 的 medoid、latin_hypercube、random 三个模块。这样写的意义是：`compute` 不绑定 `f32` 或 `u8` 某一个具体类型，而是绑定"能算质心、能拉丁采样、能从 f32 取整、能生成定模长向量"这一组能力——`f32`/`f16`/`u8`/`i8` 四种向量表示都自动满足，起点策略因此对所有量化类型通用。

### rowmajor 矩阵：compute 的输入与输出

`compute` 的签名是 `fn compute<T>(&self, train_data: rowmajor::Ref<'_, T>) -> Result<rowmajor::Owned<T>, StartPointError>`。输入是行主序矩阵的借用视图 `rowmajor::Ref`，输出是拥有数据的 `rowmajor::Owned`。五个分支都保持一个不变式：**输出的列数等于输入的列数**（维度不能变），行数等于起点数。单起点分支用 `rowmajor::Owned::row_vector` 包成单行，多起点分支用 `rowmajor::Owned::try_from_element` 预分配再逐行填。`Matrix` / `MatrixMut` 这两个 trait 提供 `nrows`、`ncols`、`get_row`、`rows_mut`、`row` 等方法，是策略代码里唯一的数据访问方式。

### StartPointError：三类失败

`StartPointError` 用 `thiserror::Error` 派生，三个变体各有含义：`NotEnoughTrainingData { requested, found }` 覆盖采样数超过数据行数与首行缺失两种情形；`MatrixRowError { row_id }` 对应取行失败；`MatrixLayout(#[from] LayoutError)` 用透明转发包住 `rowmajor` 的布局错误。它们都是 `Debug + Clone + Copy`，能廉价地向上层传播。构建期 `set_start_points` 用 `map_err(ANNError::new)` 把它包装成库统一错误类型。

### 起点在 provider 里的位置

起点向量最终落在 provider 预留的冻结槽里。BfTree 后端 `BfTreeProvider` 的 `set_start_points` 实现会先调 `full_vectors.starting_points()` 拿到起点 ID 列表，校验传入矩阵行数与之相等，然后对每个 `(id, v)` 写全精度向量（量化后端还要写量化向量），并把它的邻接表初始化为空 `write_neighbors(id, &[])`。这套"行数必须与起点槽数一致"的检查，把 `count()` 的结果与 provider 的槽位数量焊死：`frozen_points = count()` 与 `start_points.nrows()` 必须相等，否则构造期就报错。换句话说，起点策略不只是"算出几个向量"，它还反向决定了 provider 要预留多少槽空间——策略、计算与存储布局在构造期就绑成了一个整体，任何一处改动都必须三处同步。

另外值得记一笔的是排序性：`StartPointStrategy` 派生了 `PartialEq` 与 `Copy`，配置摘要与测试都能直接比较或复制策略值，不必重新构造。这让"同一份配置两次 build 是否用了同一策略"变成一次等号判断，可复现性在类型层面就有了支撑。

## 怎么实现的

### 第一步：RandomSamples 的带种子抽样

这个分支最直观，代码也最能说明"按策略分支校验"的样子。先把 `nsamples.get()` 与 `train_data.nrows()` 比较，超了立即返回 `NotEnoughTrainingData`。然后用 `StdRng::seed_from_u64(*seed)` 建一个确定性随机源——同一个 seed 永远得到同一批起点，这是可复现基准的前提。接着 `rand::seq::index::sample(&mut rng, nrows, nsamples)` 抽出不重复下标，最后 `std::iter::zip(points.rows_mut(), indices)` 把每行从 `train_data.row(src)` 复制过来。整个过程只做内存复制，不做任何距离计算。

### 第二步：Medoid 的两遍扫描

`compute_medoid` 对 `f32` 的实现是两遍扫描。第一遍用 f64 累加器求每个维度的均值，避免 f32 累加误差；把均值收集成 `Vec<f32>`。第二遍遍历每一行，用 `SquaredL2::evaluate(m.as_slice(), r)` 算该行到均值的平方距离，维护 `min_dist` 与 `medoid`，最后返回离均值最近的那一行。注意两个边界处理：`ncols() == 0` 直接返回空向量；没有任何行被选中时回退成 `vec![0.0f32; ncols]`。返回的不是均值而是真实数据行——这点很关键，因为起点必须是图里真实存在的顶点，均值向量往往不在数据集中，无法对应到某个可导航的顶点。

### 第三步：RandomVectors 的定模长生成

这个分支完全不读数据内容，只用 `ncols()` 取维度。对每个起点调 `WithApproximateNorm::with_approximate_norm(dim, norm, &mut rng)`，底层 `generate_random_vector_with_norm_signed` 从 `StandardNormal` 采样 dim 个分量，算出当前模长，再按 `scale = norm / current_norm` 缩放。对有符号类型（f32/f16/i8）直接乘 scale，对无符号 u8 取绝对值后再缩放——注释称标准正态让点均匀分布在球面上，图更容易导航。最后经 `RoundFromf32` 把 f32 转成目标元素类型（u8/i8 会 round，f16 走 `from_f32`）。这条路径生成的起点**不在数据集里**，但因为 provider 为起点单独留了槽位，它们照样能成为合法顶点。

### 第四步：LatinHyperCube 的分段与打乱

`sample_latin_hypercube` 先把 `step = nrows / num_samples` 算出每段长度。对每个采样点 s、每个维度 idx，从 `rng.random_range(s * step..(s + 1) * step)` 取一个行下标，把那一行的该维度值拷进结果。这样每一维都保证从不同的行段取过值，样本在整个数据范围内铺开。之后还有一次打乱：对每个 `(start_idx, dim_idx)` 随机挑 `swap_idx`，把两个起点在该维度上的值交换。注释把前提写得很清楚——"assume the data is uniformly distributed"，数据若不近似均匀，分段抽样的覆盖 garantee 就不成立。边界情况 `nrows == 0 || ncols == 0` 直接返回全 `default()` 的矩阵。

### 第五步：FirstVector 的最小路径

`train_data.get_row(0)` 取第一行，`Some(row)` 时用 `rowmajor::Owned::row_vector(row.into())` 包成单行返回；`None` 时返回 `NotEnoughTrainingData { requested: 1, found: 0 }`。这是唯一没有随机性的策略——同一份数据永远得到同一个起点，适合需要完全确定性、又不关心起点质量的场景。

### 第六步：从向量到冻结槽位

构建期 `set_start_points` 把 `compute` 的结果交给 provider。以 BfTree 为例，`StartPoint<T>` trait 的 `set_start_points`（带 `Hidden` 参数，用户不能直接调，只能经构造器）先校验行数，再对每个起点写向量并清空邻接表。内存后端路径类似：`frozen_points` 参数决定槽空间大小，`SetStartPoints` 把向量写进去。至此起点成为图的一部分——有 ID、有向量、有（初始为空的）邻接表，但被 `is_not_start_point` 的闭包标记为"不可删除、不参与普通 ID 分配"。

### 第七步：搜索从起点起跳

`Knn::search` 的顺序是：建 accessor → `num_starting_points()` → `search_scratch(l, n)` → `search_internal`。在 `search_internal` 里，起点距离由 `start_point_distances` 批量算出，最近的几个进入 beam；随后每轮 `expand_beam` 沿邻接表展开。`RecordedKnn` 只是把 `NoopSearchRecord` 换成真实的 `SearchRecord`，能从记录里回溯起点到结果的实际路径——这正是 `trace-path` 图的数据来源形态：同一个查询、不同起点，记录两条游走链，对比跳数。

### 第八步：为什么起点不参与剪枝

起点是搜索入口，不是被插进图时被剪枝的普通点。`is_not_start_point` 返回的闭包在建图时被用作过滤谓词：候选池里若出现起点 ID，会被 `exclude` 掉，不会成为任何点的邻居候选。这避免了一个尴尬——起点如果反过来连向普通点，普通点被剪枝时可能把起点当作可淘汰的候选，破坏入口的稳定性。把起点从候选池里排除，等于把它钉在"只出不进"的位置：它可以把自己的邻接表长出来供搜索走出去，但不会被别人的剪枝改写掉。

<figure class="wiki-viz" data-viz="diskann-startpoint-trace" data-kind="trace-path" data-title="同一查询从不同起点出发的游走路径对比"></figure>

## 一次操作里数据怎么变

拿一个 4 行 3 维的小矩阵走一遍 `RandomSamples { nsamples: 2, seed: 42 }`：

| 步 | 动作 | train_data | 输出 points |
|---|---|---|---|
| 0 | 构造枚举，`count()` = 2 | 4×3 | 未分配 |
| 1 | `compute` 校验 `2 <= 4` 通过 | 4×3 | 未分配 |
| 2 | `seed_from_u64(42)` 建 rng | 4×3 | 未分配 |
| 3 | `index::sample` 抽到下标如 [1, 3] | 4×3 | 未分配 |
| 4 | `try_from_element(2, 3, default)` | 4×3 | 2×3 全 0 |
| 5 | 逐行 `copy_from_slice(row(1)), copy_from_slice(row(3))` | 4×3 | 2×3 填入第 1、3 行 |
| 6 | 返回 `Owned` | 4×3 | 2×3 起点矩阵 |
| 7 | `set_start_points` 写入冻结槽 | — | provider 里 2 个起点 ID，邻接表为空 |

换成 `Medoid`，第 1 步的 `count()` = 1，第 2 步走的是 `compute_medoid`：先对 4 行求均值 m，再逐行算 `SquaredL2(m, row)`，取最小的那一行——注意均值 m 本身不会成为输出，输出一定是 4 行中的某一行。换成 `RandomVectors { norm: 5.0, nsamples: 2, seed: 42 }`，第 2 步完全不碰数据内容，两行都是按模长 5.0 生成的球面随机点；换成 `LatinHyperCube { nsamples: 2, seed: 42 }`，`step = 4 / 2 = 2`，两个起点分别从行段 [0,2) 和 [2,4) 中各采一个值组成，再打乱维度。

把这条链再往后推一步看搜索侧：这 2 个起点向量写进 provider 后会得到 2 个起点 ID，搜索一开始 `num_starting_points()` 就返回 2，`search_scratch(l, 2)` 据此分配初始队列容量，`start_point_distances` 会逐一算出查询到这两个 ID 的距离并挑近的入 beam。所以 `nsamples` 不只是一个"生成几个向量"的数字——它一路决定槽位数、初始队列大小和首个搜索批的宽度，是从配置一直贯穿到运行期的那条线。反过来，`Medoid` 的 `count() = 1`，上面整条链都退化成单点版本：一个槽、一个起点距离、一个初始 beam 元素。这正是两种策略在运行期最本质的差别。

### 校验为什么按策略分支

五种策略的输入要求不同，硬塞进一套校验只会顾此失彼。`RandomSamples` 与 `FirstVector` 读数据行，必须检查行数够不够；`RandomVectors` 不读数据，只关心维度 `ncols`；`LatinHyperCube` 依赖 `step = nrows / nsamples`，若 `nsamples > nrows` 则 `step = 0`，`random_range(0..0)` 会在底层 panic——源码没有在这里显式防，因为调用方约定数据规模远大于采样数；`Medoid` 与 `FirstVector` 恒返回 1，无需 `nsamples`。把校验放进各分支的 `compute` 里，让每种策略自己守自己的门，是最自然的写法。

### 多个起点与单个起点的取舍

多起点（前三种采样类策略可配 `nsamples`）的好处是搜索能从多个方向同时进发，降低"起点恰好在坏位置"的概率，代价是槽位更多、每次搜索要算更多起点距离、provider 预留空间更大。单起点（`Medoid` / `FirstVector`）的好处是极简、确定性、开销最小，代价是完全依赖那一个点的位置。`Medoid` 之所以是最常用的默认，是因为它保证起点在数据密集区——质心周围一定有数据，搜索从这个"人群中心"出发很少会卡在空旷处。`FirstVector` 则几乎只在数据本身已按某种顺序排好、首行恰好有代表性时才合适。

## 关键取舍

### 取舍一：随机向量 vs 数据采样

`RandomVectors` 生成的点不在数据集里，好处是分布可控（固定模长、球面均匀），坏处是它可能落在数据流形之外的空旷区，导致搜索前几跳全在做无用功。`RandomSamples` 抽的是真实数据行，起点一定在流形上，但分布受数据本身影响——若数据有离群点，恰好抽到离群点就会拖慢搜索。两者的选择取决于对数据分布的信心：分布规整时合成向量可控性更好，分布复杂时真实采样更稳。

### 取舍二：质心 vs 拉丁超立方

两者都试图"代表整体"。`Medoid` 找一个真实中心点，单一起点、最省；`LatinHyperCube` 铺开多个样本、覆盖更广，但前提是数据近似均匀，且要多花 `nsamples` 倍起点距离计算与槽位。对高维不均匀数据，拉丁超立方的分段假设可能不成立，反而不如质心靠谱。

### 取舍三：确定性 seed vs 每次随机

所有随机类策略都接受 `seed: u64` 且用 `StdRng::seed_from_u64`，而非系统熵源。这让基准实验可复现——同一个 seed + 同一份数据 = 同一批起点，图与搜索结果可复现。代价是如果用户传了 poorly chosen seed，起点质量可能差且无从感知。源码用一个务实的选择换掉了这个风险：`IndexBuild::example` 与 inmem2 建图都用 `Medoid`，seed 只在用户显式选随机策略时才生效。

### 取舍四：起点槽位独立 vs 当作普通点

为起点预留独立槽空间，换来"永远可用的入口"与"不被剪枝改写"的稳定性，代价是 provider 要维护两套 ID 空间（冻结的起点 + 普通点）和 `is_not_start_point` 这类过滤逻辑。若把起点当普通点，实现更简单，但删除、剪枝、ID 分配都要额外小心不要动到入口——复杂度只是换了地方。DiskANN3 选择把复杂度集中在 provider 构造期，换来算法层的干净。

## 边界与常见误解

**误解一：以为起点差会让搜索漏结果。** 不会。起点只决定起跑线，只要图连通、l 够大，贪心最终仍收敛到目标邻域。起点差的表现是延迟上升，不是召回下降。

**误解二：以为 `Medoid` 返回的是均值向量。** 不是。`compute_medoid` 先算均值 m，再返回离 m 最近的那一行真实数据。返回均值会让起点无法对应到图里的顶点。

**误解三：以为 `RandomVectors` 从数据里抽点。** 完全不读数据内容，只用 `ncols()` 取维度，按 `norm` 在球面上合成随机点。它们不在数据集里，但 provider 为它们单独留了槽位，照样是合法顶点。

**误解四：以为 `RandomSamples` 的 `nsamples` 可以随意大。** 不行。`compute` 会检查 `nsamples.get() > train_data.nrows()`，超了返回 `NotEnoughTrainingData`。`FirstVector` 对空数据也返回同样的错误。

**误解五：以为 `Medoid` / `FirstVector` 能配多个起点。** 不能。`count()` 对这两个恒返回 1，数据里只有一个质心行/首行。要看起点数量与参数的关系，看 `count` 的分支即可。

**误解六：以为起点会作为邻居被剪进别人的邻接表。** 不会。`is_not_start_point` 的闭包把起点从候选池里排除，起点"只出不进"——它的邻接表会长出来供搜索走，但不会被别人的剪枝改写。

**误解七：以为 seed 只为随机向量服务。** 三种随机/采样策略都吃 seed：`RandomVectors`、`RandomSamples`、`LatinHyperCube`。同一个 seed 让起点完全可复现。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `diskann/src/graph/start_point.rs` | `StartPointStrategy` / `count` / `compute` | 五策略枚举、起点数判定、按策略分支的计算 |
| `diskann/src/graph/start_point.rs` | `SampleableForStart` / `StartPointError` | 能力约束 trait、三类失败 |
| `diskann-utils/src/sampling/medoid.rs` | `ComputeMedoid` / `compute_medoid` | 质心行计算，f64 均值 + `SquaredL2` 取最近行 |
| `diskann-utils/src/sampling/latin_hypercube.rs` | `SampleLatinHyperCube` / `sample_latin_hypercube` | 分段抽样 + 维度打乱 |
| `diskann-utils/src/sampling/random.rs` | `WithApproximateNorm` / `RoundFromf32` | 定模长球面随机向量、元素类型转换 |
| `diskann-benchmark/src/index/build.rs` | `set_start_points` / `single_or_multi_insert` | 构建期先算起点、写槽位，再插入普通点 |
| `diskann-benchmark/src/inputs/graph_index.rs` | `IndexBuild` / `StartPointStrategyRef` / `frozen_points` | 配置的字符串反序列化与冻结槽参数 |
| `diskann/src/graph/glue.rs` | `SearchAccessor` / `starting_points` / `start_point_distances` / `is_not_start_point` | 搜索期起点距离与起点排除谓词 |

## 参考

- [DiskANN 官方仓库](https://github.com/microsoft/DiskANN)：`graph/start_point.rs` 与 `diskann-utils/src/sampling/` 的源码与本页全部符号出处。
- [rand crate 文档：seq::index::sample](https://docs.rs/rand/latest/rand/seq/index/fn.sample.html)：`RandomSamples` 用的不重复下标抽样 API 语义来源。
- [Latin Hypercube Sampling 综述](https://en.wikipedia.org/wiki/Latin_hypercube_sampling)：`sample_latin_hypercube` 分段抽样的统计学背景与均匀性前提。

## 与主核 / AI 的关系

起点选择看着只是图搜索的一个入口细节，放到主核（多模态数据库内核）与 agent 检索链路里，却对应三个值得记住的工程原则。

其一，**入口点是可观测、可配置的，不该是隐式默认值**。`StartPointStrategy` 把入口选择做成显式枚举，配置里写字符串、日志里 `Display` 出来。主核的索引入口（比如 B-tree 的根节点、向量索引的质心）也应该如此——"从哪儿开始"要能查、能换，而不是藏死在代码里。agent 搭知识库时，检索入口策略同样该进配置与监控面，否则召回异常时连"起点是谁"都答不上来。

其二，**确定性的 seed 是可复现实验的地基**。DiskANN3 所有随机起点都走 `StdRng::seed_from_u64`。让 agent 跑基准或回归测试时，随机源必须是注入的、可固定的——否则同一份数据两次建图结果不同，问题无法复现。这与主核 `EXPLAIN ANALYZE` 追求"同一计划同一执行路径"是同一种纪律。

其三，**区分"影响延迟"与"影响正确性"是调优的钥匙**。起点差只拖慢搜索、不改召回，这一点若搞反，就会在召回出问题时去调起点、白白浪费时间。给 agent 做性能诊断时，同样要先分清瓶颈在"路径长"还是"结果错"——前者调入口与窗口，后者查数据与索引质量。把这两类问题混为一谈，是检索调优里最常见的弯路。

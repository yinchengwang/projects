---
project: diskann
feature: pipnn-overlap-leaves
title: PiPNN 无搜索建图：重叠叶子并行成图，只靠叶内近邻与统一剪枝
page_type: feature
schema_version: 2
refs:
  - path: diskann/src/graph/pipnn/mod.rs
    symbols: [build_graph, Config, Builder, ConfigError, DatasetError, cosine_distance, check_output_rows]
  - path: diskann/src/graph/pipnn/partitioning.rs
    symbols: [partition, split_cluster, Cluster, ClusterSplit, StripeBuffers, ASSIGNMENT_STRIPE_POINTS, cut_into_leaves]
  - path: diskann/src/graph/pipnn/leaf_build.rs
    symbols: [build_leaf_candidates, add_leaf_candidates, add_symmetric_neighbors, LeafBuffers]
  - path: diskann/src/graph/pipnn/finalization.rs
    symbols: [prune_overfull, PruneWorkspace]
  - path: diskann/src/graph/internal/prune.rs
    symbols: [robust_prune, State]
  - path: diskann/src/graph/adjacencylist.rs
    symbols: [AdjacencyList]
---

# PiPNN 无搜索建图：重叠叶子并行成图，只靠叶内近邻与统一剪枝

## 先讲个场景

你已经建过 Vamana 图，知道每一条边是怎么来的：把一个新向量当查询，从起点沿图跑一遍 best-first 搜索，把沿途访问到的点当候选，再用遮挡规则剪成目标度数，最后回填反向边。这条路径的每一步都依赖「图已经存在」——没有图就没法搜索，没法搜索就没有候选，没有候选就长不出图。所以第一批点必须靠 bootstrap 兜底，后续插入也只能一条一条来。现在问题来了：你要为上亿个点建一张初始图，且这批点一次性全在内存里。逐条插入意味着上亿次图搜索，每次搜索都要遍历正在生长的图——这个成本随数据量线性甚至超线性上涨，建一张大图可能要跑上好几天。

PiPNN 给出的是另一条完全不同的路：**它根本不搜索**。源码 `diskann/src/graph/pipnn/mod.rs` 的模块文档第一句就把这件事钉死——`PiPNN builds a graph without graph search, in three steps`。三步是：先把数据集切成一堆**互相重叠的小叶**（每叶最多 `c_max` 个点）；再让每个点在**它所在的每一个叶里**挑 `leaf_k` 个最近邻，把选中的配对在两个方向上都记成候选；最后对每个超过目标度的候选列表跑一次 Vamana 的 RobustPrune 剪枝。整个过程中没有任何一次「从起点出发沿图游走」的动作，候选完全来自「同一个小叶里的近邻」。因为叶与叶之间重叠，一个点会同时出现在多个叶里，从而拿到来自多个不同小簇的候选——这就是它敢不搜索的底气：**用重叠换覆盖**，而不是用游走换覆盖。

更关键的是这三步每一步都能整批并行：切叶时同一层的所有簇可以一起分裂，叶内取近邻时所有叶可以一起算，剪枝时所有点可以一起剪。段与段之间才需要一次全局合并。这一页就沿着 `build_graph` 一路走到 `prune_overfull`，把每一步的并行边界、参数旋钮、内存移交与配置校验讲清楚，并说明 `seed` 为什么是可复现构建的硬要求。特别提醒：本地是 Rust workspace v0.63.0，`PiPNN` 是 `diskann` crate 里 `#[cfg(feature = "pipnn")]` 才编译的模块，不是 C++ 版本里的同名实现。

<figure class="wiki-viz" data-viz="diskann-pipnn-leaf-space" data-kind="space-scale" data-title="数据集被切成重叠叶子的空间比例图：单点可属多叶"></figure>

## 一句话职责

`pipnn::build_graph` 接收一个 `Dataset`（或 `Rows`）与一份 `Config`，先用随机球 carving 把点切成最多 `c_max` 点、彼此重叠的叶，再在每个叶内取 `leaf_k` 近邻并把选中配对双向写成每点一条候选表，最后用共享的 `prune::robust_prune` 把超度数的候选表剪到 `degree`，返回每个点一张 `AdjacencyList<u32>`；全程不选起点、不量化、不序列化、不搜索，三步各自整批并行且独占上一步输出。

## 机制是什么

### 为什么「不搜索」仍然能找出好邻居

Vamana 插入建图的候选来自「新点沿图能走到哪」——这是可达性约束。PiPNN 换了一个约束：候选来自「和我在同一个小叶里、且距离最近的点」。小叶 by construction 是一小簇相近的点，因为切叶的每一次分裂都是按点到采样 leader 的距离分配的，点只加入最近的 `fanout` 个 leader 的子簇。所以叶内近邻天然是全局近邻的高质量近似。

但一个小叶只有最多 `c_max` 个点，单点叶内近邻的召回有限。PiPNN 的修补办法是**让叶重叠**：每个分裂层，一个点不是只进一个 leader 的子簇，而是进最近的 `fanout` 个（默认第一层 10、第二层 3）；每层都进多个子簇，递归下来一个点大约落进 `fanout` 的乘积（10 × 3 = 30）个叶。每个叶贡献 `leaf_k` 个近邻，30 个叶的候选并起来，点就拿了一个既分散又多样的候选池。源码注释写得很直白：`Larger fanout values make leaves overlap more, so each point gets candidates from more leaves`——**fanout 是"重叠度"旋钮，叶片数、叶构建时间与候选质量一起随它上涨**。

### 三步流水线与所有权移交

`build` 函数（`build_graph` 的函数体，编译一次）是三段连续的计时块：

1. `partitioning::partition(data, &*kernels, &config.partition)?` 产出 `leaves: Vec<Vec<u32>>`，即每叶一组全局点 ID；
2. `leaf_build::build_leaf_candidates(data, &*kernels, leaves, config.leaf_k.get())?` 吃进 `leaves` 的**所有权**，产出 `candidates: Vec<AdjacencyList<u32>>`，即每点一条候选表；
3. `finalization::prune_overfull(candidates, data, &config.prune)` 同样吃进所有权，产出最终 `graph`。

源码注释点明了这个设计的内存意义：`The leaf step takes the leaves by value, so their memory is free before final pruning starts`，以及 `Each step takes ownership of the previous output and frees it when it returns`。上一步的缓冲在下一步开始时就被释放，所以峰值内存是"三段中最大的一段"而不是"三段之和"。这点对上亿点的构建很实际——叶表本身可能很占内存，但它在剪枝开始前就消失了。

### 它不解决什么

模块文档列出四条边界，逐字对应代码事实：`The build links dataset points only. It does not select start points, quantize, serialize, or search the graph`。也就是说：

- **不选起点。** 图里只有点与边，没有 entry point；把图变得可查是上层的事（`diskann-disk` 的 builder 会另做起点选择与搜索期 PQ）。
- **不量化。** PiPNN 只连点；输入可以是原始向量，也可以是已经量化过的元素（磁盘侧 `PipnnBuildElement` 支持 MinMax 量化行），量化不在这三步里发生。
- **不序列化。** 返回的是内存里的 `AdjacencyList` 向量，写盘由上层负责。
- **不搜索。** 没有 `Knn`、没有 `search_internal`、没有起始点集合——这是它与 f01 的 Vamana 插入建图最本质的分界。

### 上下游是谁

- **上游**：`diskann-disk/src/build/builder/pipnn.rs` 的 `PipnnBuildElement` / `MinMaxDataset` 把数据准备好，调用 `pipnn::build_graph(&pipnn::Rows::new(data, metric), config)`；`build.rs` 在 `algorithm=PiPNN` 分支里把它接进磁盘索引流水线。
- **下游**：产出 `Vec<AdjacencyList<u32>>` 交给上层写盘、选起点、配置搜索期 PQ——PiPNN 自己什么都不做。
- **共用的内核**：最终剪枝直接复用 `diskann/src/graph/internal/prune.rs` 的 `robust_prune` 与 `prune::State`，与 Vamana 插入建图（f01/f02）共用同一套遮挡逻辑；候选池截断复用 `SortedNeighbors`，邻接表复用 `AdjacencyList` 的去重追加。PiPNN 新写的只有"候选从哪来"这一段，"候选怎么剪"完全共享。

<figure class="wiki-viz" data-viz="diskann-pipnn-three-steps" data-kind="step-machine" data-title="切叶到叶内取近邻再到统一剪枝的三段推进"></figure>

## 数据结构长什么样

### Config：分区、叶内、剪枝三组参数

`Config` 只有三个字段：`partition: PartitionConfig`、`leaf_k: NonZeroUsize`、`prune: PruneConfig`。`PartitionConfig` 装 `c_max`、`p_samp`、`max_leaders`、`fanout`、`max_depth`、`seed`；`PruneConfig` 装 `degree`、`alpha`、`max_occlusion_size`。所有字段都有 getter，构建只能通过 `Config::builder(degree)` 拿 `Builder` 再 `build()`，不存在直接构造的口子。

默认值写在 `mod.rs` 的 `defaults` 模块里，逐字是：`C_MAX = 512`、`P_SAMP = 0.005`、`MAX_LEADERS = 1000`、`FANOUT = [10, 3]`、`MAX_DEPTH = 30`、`LEAF_K = 2`；`alpha` 与 `max_occlusion_size` 从图配置默认值来（`config::defaults::ALPHA = 1.2`、`MAX_OCCLUSION_SIZE = 750`）。唯一必填的是 `degree`——`Builder::new(degree)` 要求调用方给出剪枝目标度。`Builder::from_graph(&config::Config)` 可以从 Vamana 图配置里取 `pruned_degree()`、`alpha()`、`max_occlusion_size_u16()`，源码明确 `PiPNN reads no other part of the graph configuration`：它只读这三项，其余图参数一概不看。

### ConfigError 与 DatasetError：构造期挡下非法配置

`ConfigError` 有四个变体：`SamplingFraction`（`p_samp` 不在 `(0,1]`）、`EmptyFanout`（fanout 为空）、`MaxDepth`（`max_depth` 小于 fanout 层数）、`MaxLeaders`（少于 2）。`DatasetError` 有三个变体：`NoPoints`、`NoDimensions`、`TooManyPoints`（超过 `u32::MAX`，因为图 ID 是 u32）。`check_output_rows(points, rows)` 检查内核输出行数是否与输入点数一致，源码注释说明：top-k 函数只在 debug 构建里查这个形状，但内核入口先查，所以坏形状在**每次构建**里都是错误而不是静默穿越。

### 分区数据结构：Cluster、ClusterSplit、StripeBuffers

`partitioning.rs` 里三个私有结构是切叶循环的状态。`Cluster` 装 `point_ids: Vec<u32>` 与 `seed: u64`——注释特别说明这个 seed 是"这个簇分裂的随机流种子，由父分裂抽取，所以每一次分裂都从自己的流里采样 leader"。`ClusterSplit` 是一次分裂的结果：`next_level: Vec<Cluster>`（还太大的簇）与 `leaves: Vec<Vec<u32>>`（已经够小的叶）。`StripeBuffers` 是一份分条 scratch：`points: rowmajor::Resizable<f32>` 与 `kernel_workspace: PartitionKernelWorkspace`；它实现 `AsPooled<()>`，`modify` 是空的——注释写 `Keep the largest allocation across leases`，即借出期间保留最大分配，跨租约不缩容，避免反复分配。`StripeBufferPool = ObjectPool<StripeBuffers>` 是全局共享的对象池，`ObjectPool` 只在借出/归还时加锁，数值计算期间持有租约、**不持锁**。

### 叶构建数据结构：LeafBuffers 与候选表

`leaf_build.rs` 的 `LeafBuffers` 有四个缓冲：`points`（gather 出的 f32 行）、`neighbors`（`Candidate` 的 `point_count × leaf_k` 矩阵）、`local_adjacency: Vec<Vec<u32>>`（每点的本地新增边）、`kernel_workspace: LeafKernelWorkspace`。`prepare` 把前两者 resize 到当前叶形状，把 `local_adjacency[..point_count]` 每个 Vec 清空——同样是"保留最大分配、只清不缩"的复用策略。

候选表本体是 `Vec<Mutex<AdjacencyList<u32>>>`：每个数据点一把锁、一条列表。为什么每点一把而不是全局一把？因为叶任务会并行跑，而叶与叶重叠，同一个点可能被多个叶任务同时追加候选；`leaf_k` 的选中配对在两个方向上都加边，所以一个叶任务会同时写多个点的列表。源码把并发策略写得很清楚：`Leaves overlap and their jobs can run in parallel, so each data point has a locked candidate list. A job groups its edges by point first and then locks each list once`——先把本叶要加的边按点分组，再对每点**只锁一次**，把锁竞争压到最低。列表保持无序且无重复，注释解释原因：最终剪枝会按距离排序候选，图搜索读一个点的全部邻居，顺序只在距离相等时决定先后，所以不需要在叶阶段排序。

### 剪枝数据结构：PruneWorkspace 与共享的 State

`finalization.rs` 的 `PruneWorkspace` 三字段：`candidates: Vec<Neighbor<u32>>`（带距离的候选）、`mapped_candidates: Vec<Neighbor<Option<u32>>>`、`states: Vec<prune::State>`。`prune::State` 是 f02 讲过的三字段结构：`occlude_factor`（候选观测到的最大遮挡因子）、`last_checked`（已比对到第几个已选邻居）、`neighbor`（第 n 个已选候选在候选池里的下标）。PiPNN 这里把 `None` 候选都映射成 `Some(candidate)`，源码注释说明为什么可以：`RobustPrune skips None candidates. PiPNN has none to skip: leaf build never pairs a point with itself, and every vector is in memory`——叶构建不会把点和自己配对，且所有向量都在内存里，没有需要跳过的缺失候选。

### 四种度量核与 trait object 边界

`mod.rs` 定义四个 `pub(super)` 标记类型：`L2`（平方欧氏）、`Cosine`（`1 - cos`，任意范数）、`CosineNormalized`（单位向量，只算点积）、`InnerProduct`（点积取负，点积越大越近）。`cosine_distance(dot, source_norm, target_norm)` 处理一个小数值陷阱：任一范数低于 `√f32::MIN_POSITIVE` 就当作零、直接返回距离 1（此时两范数相乘会下溢），相似度夹到 `[-1,1]` 去掉舍入误差；两范数都不低于阈值时 NaN 点积/范数会传播成 NaN。文档注释逐条对应 `rstest` 测试用例。这些标记类型通过 `Kernels` trait object 在运行时按"度量 × CPU"选定，元素类型、架构、度量都藏在 trait object 后面，所以三步只编译一次。

## 怎么实现的

### 第一步：build_graph 是一层薄封装，build 才是三段主干

对调用方暴露的 `build_graph<'a>(data: impl IntoBackend<'a>, config: &Config) -> ANNResult<Vec<AdjacencyList<u32>>>` 只有一行 `build(data.into_backend(), config)`。真正的主干是私有的 `fn build(backend: Backend<'_>, config: &Config)`。它先把 `backend.dataset()` 取出来，做三道数据集校验：`nrows() == 0` 返回 `DatasetError::NoPoints`，`dimensions() == 0` 返回 `DatasetError::NoDimensions`，`nrows() > u32::MAX as usize` 返回 `DatasetError::TooManyPoints`——因为图的节点 ID 是 `u32`，超过这个上限根本无法寻址。校验过后 `let kernels = data.kernels()` 拿到按"度量 × 当前 CPU"选好的核对象，随后进入三段各自计时的流水线，每段用 `tracked_debug!` 打一条日志（叶数、三段耗时），方便定位构建瓶颈落在切叶、叶内近邻还是最终剪枝。

### 第二步：partition 的随机球 carving 递归切叶

`partition` 从 `(0..data.nrows() as u32).collect()` 造出全量点 ID，先看一个短路：`if data.nrows() <= c_max { return Ok(vec![initial_point_ids]) }`——数据比一个叶还小，直接整个数据集当一个叶返回，不进递归。否则建一个 `StripeBufferPool::new((), 0, None)`，把全量点装进一个 `Cluster { point_ids, seed: config.seed }` 放进 `pending`。主循环 `for level in 0..config.max_depth.get()`：每层先取本层 fanout——`config.fanout.get(level).map_or(1, |fanout| fanout.get())`，即超过 fanout 表长度后默认 1（不再扩大重叠）；再用 `pending.into_par_iter().map(|cluster| split_cluster(...)).collect()` 一次把本层所有簇**并行**分裂；然后把结果里的 `leaves` 追加到总叶表、`next_level` 变成下一层的 `pending`。注意 `Indexed parallel collection keeps the parent order`：用 into_par_iter 的 collect 保留父序，让叶表的顺序稳定。

### 第三步：split_cluster 采样 leader 并按 fanout 分派

`split_cluster` 先 `StdRng::seed_from_u64(cluster.seed)` 造随机流，按点数、`p_samp`、`max_leaders` 算出 `leader_count`（`sampled_leader_count`），然后有一个重要的退路判断：`let children = if fanout > 1 && fanout >= leader_count { vec![cluster.point_ids] } else { ... }`。如果 fanout 已经不小于 leader 数，每个点都会加入所有 leader，每个子簇都等于原簇——分裂没有意义，于是整簇留到下一层再试。正常分支里 `sample_leaders` 从簇里采样 leader，`assign_to_leaders` 把每个点分给它最近的 `fanout` 个 leader，产出 `children`。随后对每个 child：`child.len() <= c_max` 就是叶，push 进 `split.leaves`；否则装进 `split.next_level` 等下一层继续切。空 child 直接跳过。源码注释交代了另一个边界：距离不可排序的点（比如 NaN 向量）不加入任何子簇。

### 第四步：ASSIGNMENT_STRIPE_POINTS 分条与缓存友好的缓冲复用

`assign_to_leaders` 不是一口气把整簇塞给核，而是切成条纹：`ASSIGNMENT_STRIPE_POINTS` 在非测试构建里是 256，测试构建里是 8。常量注释解释了为什么是 256 而不是更大或按 CPU 缓存大小自适应：条纹太短会重复付核调用的固定开销，太高则每个 worker 持有一份缓冲时会溢出末级缓存；不跟着检测到的缓存大小走，是因为虚拟机报告的末级缓存被其他租户共享，不可信。每条纹从 `StripeBufferPool` 借一份 `StripeBuffers`，把该条纹的点 gather 成 f32、对全部 leader 排名，用完归还。源码强调 `With Rayon, the splits of one level and the stripes of one split run as parallel jobs`：同层各分裂、同一分裂内各条纹都是并行 job，而 `ObjectPool` 只在借还时短暂加锁，数值计算全程不持锁——这是 PiPNN 并行度的第一层来源。

### 第五步：max_depth 截断与按点序切叶的兜底

递归在 `max_depth` 层封顶。循环结束后如果 `pending` 还有簇，先算 `cut_points`（剩余簇的点数总和），大于零就打一条 `tracked_warn!`：`PiPNN cut {cut_points} points into leaves in point order because their clusters were still larger than c_max at max_depth; these leaves group points arbitrarily and can lower recall`。然后 `for cluster in pending { leaves.extend(cut_into_leaves(&cluster.point_ids, c_max)) }`，把剩余大簇按点 ID 顺序机械切成等大叶。源码注释点明这种叶的两种成因：点是同一向量的副本（leader 距离全相等），或内积度量下某个大范数 leader 赢得所有点。这类叶是任意分组而非近邻分组，会拉低召回——所以 `max_depth` 不是"越大越好"的自由旋钮：`Builder::max_depth` 的文档要求它至少等于 fanout 层数，否则 `build()` 直接返回 `ConfigError::MaxDepth`，因为层数不够时 fanout 表根本用不完。

### 第六步：leaf_build 的叶内 top-k 与对称候选配对

`build_leaf_candidates` 先为每个点造一把 `Mutex<AdjacencyList<u32>>`，然后 `leaves.into_par_iter().try_for_each_init(LeafBuffers::default, |buffers, point_ids| add_leaf_candidates(...))`——用 `try_for_each_init` 让每个并行 job 自带一份 `LeafBuffers`。`add_leaf_candidates` 是单个叶的处理：`leaf_k = requested_k.min(point_count.saturating_sub(1))`（一个点最多有 `point_count - 1` 个同伴，再大只会留下空槽），若为 0 直接返回；`buffers.prepare` 定形、`data.gather` 把叶内点取成 f32、`kernels.select_leaf_neighbors` 选出每点的 `leaf_k` 近邻写进 `neighbors` 矩阵。随后 `add_symmetric_neighbors` 把选中配对的叶内下标换算成全局 ID，对每对 `(source, target)` 同时 `local_adjacency[source].push(point_ids[target])` 和 `local_adjacency[target].push(point_ids[source])`——**一条边两个方向都记**，这是 PiPNN 不需要单独回填反向边的原因：候选阶段就已经对称。最后按点一次性 `.lock().extend_from_slice(additions)` 把本叶对每点的贡献并入全局候选表。

### 第七步：NaN/无穷空槽被跳过，候选表保持无序无重复

`add_symmetric_neighbors` 里有个 `if !neighbor.is_assigned() { continue }`：top-k 核对 NaN/无穷距离留下空槽，这些槽不会被转成边。源码注释同时确认两点：`The kernel never selects a point for itself, and the IDs of a leaf are unique, so no list gets a self edge`——核不会把点选为自己，叶内 ID 唯一，所以候选表里没有自环。`AdjacencyList::extend_from_slice` 自带判重，重叠叶反复贡献同一对时不会插重复边。列表保持无序，源码明说 `The lists stay unsorted: final pruning ranks candidates by distance, and a graph search reads all neighbors of a point, so the order only breaks distance ties`——排序推迟到剪枝阶段，叶阶段只管把候选并起来。这个决定省掉了每个叶任务对候选表的排序开销。

### 第八步：prune_overfull 用共享 RobustPrune 统一剪枝

`prune_overfull(candidates, data, &config.prune)` 对候选表 `candidates.into_par_iter().enumerate().map_init(PruneWorkspace::default, ...)`——又是每 job 一份 scratch 的并行遍历。`PruneWorkspace::prune` 第一步是短路：`if source_candidates.len() <= degree { return source_candidates }`，没超度数原样通过。超了才做四件事：把候选映射成 `Neighbor::new(candidate, data.distance(source, candidate))`（距离由 `Dataset` 对象提供，所以这一步对所有元素类型只编译一次）；用 `SortedNeighbors::new(&mut self.candidates, usize::from(config.max_occlusion_size.get()))` 截断并排序到最多 750 个最近候选——和 Vamana 一样只剪最近的候选，`u16` 位置索引上限由 `max_occlusion_size` 的 `NonZeroU16` 类型保证；`map_in` 把候选投影成 `Neighbor<Option<u32>>` 并全部包成 `Some`；最后调 `prune::robust_prune(mapped, &mut states, degree, config.alpha, data.prune_kind(), |&l, &r| data.distance(l, r))`。源码特别警告排序要在 map 之前：`changing the element type can change the unstable sort's order for equal distances, and therefore RobustPrune's choices`——不同元素类型的不稳定排序对等距候选的顺序可能不同，会改变 RobustPrune 的选择，所以顺序固定在此。

### 第九步：剪枝结果原地回填，邻接表走固定长度

剪枝返回的 `selected` 是个数，`states[n].neighbor` 是"第 n 个已选候选在排序后池子里的下标"。`prune` 用 `source_candidates.resize(selected)` 拿一个定长写视图，逐个 `*destination = *sorted[state.neighbor as usize].id()` 把选中的全局 ID 写回去，再 `output.finish(selected)` 完成长度切换。`resize`/`finish` 是 `AdjacencyList` 的容量复用接口（f04 讲过）：不重新分配整张表，只把长度改到目标度数。这样最终 `graph[i]` 恰好是点 i 的 `degree` 个近邻（不足时是它实际拿到的候选数）。整个过程没有反向边回填这一步——因为第六步的对称候选已经让每个点的候选表都含双向边，剪枝虽然各点独立进行，但每条边在两端的候选表里都出现过。

### 第十步：Kernels trait object 抹平架构与度量差异

三步都不直接依赖具体 SIMD 实现：`Backend` 通过 `inner::Dataset` trait object 读行，`Kernels` 通过 trait object 按 metric 与 CPU 选分区/叶核。切叶的"点到 leader 距离 + top-k"、叶内的"叶内 top-k"都走 `kernels` 对象；剪枝的距离回调用 `data.distance(left, right)`、`data.prune_kind()` 也走 `Dataset` trait object。所以在 x86 和 aarch64 上、对不同元素类型、对不同度量，三步的代码都只有一份，差异被压在核实现层。源码实现注释：`The element type, architecture and metric stay behind these objects, so the steps compile once`。代价是这些调用是动态分派，不过对切叶/剪枝这种每点只调用一次的路径，开销相对距离计算可以忽略。

### 第十一步：seed 让构建可复现，计时日志定位瓶颈

`Builder::build()` 里 `seed: self.seed.unwrap_or_else(rand::random)`：不传 seed 就随机抽一个；传了就用它。文档写明 `The same seed gives the same leaves. Without a seed, Builder::build draws one at random, so each configuration samples new leaves`，而 getter 的注释进一步说 `A build with the same seed and data samples the same leaves, so a caller can log it to repeat a build`。这意味着 leader 采样完全由 seed 决定，同一份数据 + 同一个 seed 得到同一批叶、同一张图——把构建变成可审计、可重放的实验。代价是调用方必须自己记录 seed，库里没有系统级审计（这是 f01 反复对照主核时提到的差距）。三段各自的 `tracked_debug!` 日志与剩余簇的 `tracked_warn!` 则提供了构建期的可观测面：叶数、切叶/叶构建/剪枝耗时、被强制切叶的点数都能从日志里读到。

<figure class="wiki-viz" data-viz="diskann-pipnn-parallel-timeline" data-kind="timeline-gantt" data-title="多个叶子内核在时间轴上并行构建的重叠"></figure>

## 一次操作里数据怎么变

拿一个具体例子走一遍主干：1000 个点、维度 32、度量 L2，`degree = 16`，其余用默认值（`c_max = 512`、`fanout = [10, 3]`、`leaf_k = 2`、`max_depth = 30`、`alpha = 1.2`、`max_occlusion_size = 750`）。只看四个量：`pending` 簇数、叶数、每点候选长度、最终邻接表长度。

| 步 | 动作 | `pending` 簇数 | 叶数 | 点 0 候选长度 | `graph[0]` 长度 |
|---|---|---|---|---|---|
| 0 | `build` 校验通过，装初始 Cluster | 1 | 0 | 0 | 0 |
| 1 | level 0 分裂（fanout=10，并行） | 若干 | 0 | 0 | 0 |
| 2 | level 1 分裂（fanout=3，并行） | 0（都够小） | 约 30n | 0 | 0 |
| 3 | `build_leaf_candidates` 合并叶贡献 | 0 | 约 30n | 数十 | 0 |
| 4 | `prune_overfull` 逐点剪枝 | 0 | 0（叶已释放） | 0（候选被消费） | ≤ 16 |
| 5 | 返回 `graph` | 0 | 0 | 0 | 16 |

第 1、2 步之间要注意 fanout 的层间节奏：`fanout = [10, 3]` 意思是第一层每点进 10 个 leader 的子簇，第二层进 3 个；两层之后一个点大约落进 30 个叶。若某个 child 在 level 1 之后仍大于 512，它会继续进 level 2（fanout 回落到 1，不再扩大重叠），直到第 30 层被按点序切叶兜底。

第 3 步的"点 0 候选长度"之所以是"数十"而不是定值，是因为它等于点 0 所在叶数的 `leaf_k` 倍去重后的结果：约 30 个叶 × 每叶 2 个近邻 = 约 60 个候选，但重叠叶会贡献重复配对，`AdjacencyList` 的判重会去掉它们，所以实际长度在几十这个量级。这个数恰好卡在 `max_occlusion_size = 750` 之下很远，说明默认参数下最终剪枝的候选截断很少真正生效——750 这个上限主要是给 `c_max`/`fanout`/`leaf_k` 被调大时兜底的。

第 4 步有一个容易被忽略的内存事实：叶表 `leaves` 在 `build_leaf_candidates` 拿到所有权后就被消费掉了，等 `prune_overfull` 开始时，内存里只剩 `candidates`（每点一条候选表）和 `data`（原始向量）。源码把 `leaves` 按值传下去不是风格选择，而是为了让上一步的峰值内存在下一步开始前就释放——三段串行、段内并行，是这个流水线同时拿到"高并行度"和"可控峰值内存"的关键。

### 与 Vamana 插入建图的对照

把 f01 的 `insert` 与这里的 `build_graph` 并排看，差异一目了然：`insert` 的候选来自 `search_internal` 沿图游走，`build_graph` 的候选来自叶内 top-k；`insert` 需要显式 `add_edge_and_prune` 回填反向边，`build_graph` 的候选在叶阶段就双向对称；`insert` 一次只动一个点，`build_graph` 一次处理全量数据；`insert` 用 `l_build` 控制搜索窗口，`build_graph` 用 `c_max`/`fanout`/`leaf_k` 控制候选覆盖。但两者**共用同一套剪枝**：`prune::robust_prune` 与 `prune::State` 一模一样，`alpha`、`max_occlusion_size`、`prune_kind` 的语义也完全一致。所以 PiPNN 并不是"另一套算法"，而是"换掉候选来源的 Vamana"——把最贵的图搜索替换成可整批并行的叶内近邻，代价是候选质量从"可达性保证"降为"重叠近似"。

## 关键取舍

### 取舍一：用重叠叶换掉图搜索

图搜索给的是"沿图可达"的候选，质量有可达性背书；叶内近邻给的是"同簇相近"的候选，质量靠 fanout 重叠与 `c_max` 限制来近似。PiPNN 选择后者，换来的是三步都能整批并行、没有 bootstrap 冷启动、构建时间与数据量近似线性。代价是召回依赖参数调得对：fanout 太小、c_max 太大、leaf_k 太小都会让候选覆盖不足。源码把这三个旋钮都做成 `Builder` 的显式参数，并把"越大越慢但召回越高"写进文档——**它把取舍暴露给调用方，而不是藏在默认值里**。

### 取舍二：叶内候选双向对称，取消反向边回填

Vamana 插入必须把新点作为反向边回填给邻居，否则图会变成半条通路；回填又要用 `max_backedges` 与度数松弛控制写放大。PiPNN 在叶阶段就把每对选中边写进两端的候选表，因此不需要回填阶段。代价是候选表可能比最终度数大得多（约 60 vs 16），内存里要多存几倍的候选 ID；但这部分内存在剪枝开始前是必要的，且剪枝后就释放。这是**用一次性内存换掉整个并发回填阶段**。

### 取舍三：按值传输出，段间零拷贝

三步各自 `into_backend` / 按值吃进上一步输出，注释明说"每步返回时释放上一步输出"。好处是峰值内存可控、没有跨段的对象生命周期纠缠；代价是每步都要owned 一份新输出（虽然只是转移 Vec 的所有权，不是深拷贝）。对于上亿点构建，这个取舍几乎自动成立——叶表这种大缓冲必须在剪枝前消失。

### 取舍四：递归并行 + 全局对象池，而不是全局锁

切叶同时并行"同层各簇"与"簇内各条纹"，叶构建并行"各叶"，剪枝并行"各点"。共享缓冲通过 `ObjectPool` 借还，锁只在借还瞬间持有；候选表则每点一把 `Mutex`，每个叶任务先把边按点分组再每点锁一次。设计者没有用一把全局大锁，也没有用完全无锁的原子结构——**用细粒度锁 + 租约式缓冲池**在并行度与实现复杂度之间取平衡。`ASSIGNMENT_STRIPE_POINTS = 256` 这种不跟随缓存探测的常量，则体现了"虚拟环境下缓存不可信"的务实取向。

### 取舍五：seed 可记录 vs 默认随机

`Builder::build` 在无 seed 时 `rand::random`，每次构建都重新采样叶；传了 seed 就能完全复现。默认随机让"跑两次可能不一样"成为常态——这既是优势（多跑几次取最好）也是陷阱（无法复现坏结果）。源码把决定权交给调用方，并在 getter 文档里提醒"记录 seed 以复现构建"。对照主核，这正是 DiskANN 与其最大的可观测性差距：seed 只在调用方日志里，没有系统目录记录"这次构建用了什么参数、什么随机流"。

## 边界与常见误解

**误解一：以为 PiPNN 是"Vamana 的无搜索版本"，连剪枝也换了。** 剪枝完全没换——`finalization.rs` 直接调用 `prune::robust_prune`，与 f01/f02 的 Vamana 插入共用 `State`、`alpha` 遮挡循环、`SortedNeighbors` 截断。PiPNN 只换了"候选从哪来"。

**误解二：以为 leaf_k 是"每个点最终保留的邻居数"。** 不是。`leaf_k` 是"每个点在每个叶里选的近邻数"，最终邻居数是 `Config::degree`（`Builder` 唯一必填参数）。leaf_k 大只会让候选池变大、剪枝变慢。

**误解三：以为叶是不重叠的划分。** 恰恰相反，重叠是核心机制。每次分裂一个点加入最近的 `fanout` 个 leader 子簇，默认两层 fanout 相乘让每点进约 30 个叶。把叶当成互斥分区，就无法理解为什么叶内近邻能覆盖到全局近邻。

**误解四：以为 fanout 越大一定越好。** 文档说"把大的值放前面"是因为第一层大 fanout 让点散布到更多不同区域、贡献更分散的候选；但 fanout 乘积直接决定叶数和叶构建时间（`The number of leaves and the leaf build time grow with the product of the values`），而且 `max_depth` 必须至少等于 fanout 层数，否则 `build()` 报 `ConfigError::MaxDepth`。

**误解五：以为 `max_depth` 到了就一定切出好叶。** 不是。超过 `max_depth` 仍大于 `c_max` 的簇会被 `cut_into_leaves` 按点 ID 顺序机械切开，源码明确警告这类叶"任意分组、可能降低召回"，并打 `tracked_warn!`。重复向量或内积下大范数 leader 通吃都会触发这条路径。

**误解六：以为 PiPNN 会选起点、会量化、会写盘。** 模块文档逐字否定这四条：只连数据点，不选起点、不量化、不序列化、不搜索。这些都要上层（`diskann-disk` 的 builder）补上。

**误解七：以为 `build_graph` 失败一定是数据问题。** 它也可能在配置阶段就失败：`ConfigError` 四种、`DatasetError` 三种，都在进入三步之前或第一步开头返回。内核输出形状不对则由 `check_output_rows` 在每次构建里拦下。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `diskann/src/graph/pipnn/mod.rs` | `build_graph` / `build` | 三段主干、数据集校验、计时日志 |
| `diskann/src/graph/pipnn/mod.rs` | `Config` / `Builder` | 三组参数、默认值、构造期校验、seed |
| `diskann/src/graph/pipnn/mod.rs` | `cosine_distance` / `check_output_rows` | 余弦距离数值边界、内核输出形状校验 |
| `diskann/src/graph/pipnn/partitioning.rs` | `partition` / `split_cluster` | 随机球 carving 递归、fanout 分派、max_depth 兜底 |
| `diskann/src/graph/pipnn/partitioning.rs` | `Cluster` / `StripeBuffers` / `ASSIGNMENT_STRIPE_POINTS` | 分裂状态、分条 scratch、256 条纹常量 |
| `diskann/src/graph/pipnn/leaf_build.rs` | `build_leaf_candidates` / `add_symmetric_neighbors` | 叶内 top-k、双向候选、逐点加锁 |
| `diskann/src/graph/pipnn/finalization.rs` | `prune_overfull` / `PruneWorkspace` | 共享 RobustPrune 剪枝、定长回填 |
| `diskann/src/graph/internal/prune.rs` | `robust_prune` / `State` | 与 Vamana 共用的遮挡剪枝核 |
| `diskann/src/graph/adjacencylist.rs` | `AdjacencyList` | 候选表判重追加、resize/finish 定长切换 |

## 参考

- [PiPNN 论文原文（arXiv 2602.21247）](https://arxiv.org/html/2602.21247v1)：`mod.rs` 模块文档链接的无搜索建图方法，三步流水线与重叠叶的理论来源。
- [DiskANN 官方仓库](https://github.com/microsoft/DiskANN)：DiskANN3 Rust workspace 的上游项目，Vamana 与 PiPNN 两种建图路径的共同出处。
- [DiskANN 项目 Wiki（论文与机制总览）](https://github.com/microsoft/DiskANN/wiki/DiskANN-Project-and-Research-Overview-%282018%E2%80%90present%29)：ViPNN 与 Vamana 在论文谱系中的位置与磁盘索引流水线背景。
- [RobustPrune / Vamana 论文（NeurIPS 2019）](https://papers.nips.cc/paper/9527-rand-nsg-fast-accurate-billion-point-nearest-neighbor-search-on-a-single-node.pdf)：PiPNN 最终剪枝阶段复用的遮挡规则出处。

## 与主核 / AI 的关系

PiPNN 的"无搜索批量建图"与主核（多模态数据库内核 `engine/db/`）的批量装载后建索引在"离线大规模构建"这件事上同构，但可复现性与可观测性的落点差别很大。五条启示如下：

1. **批量构建要把并行边界画在段间，而不是段内。** PiPNN 的三步各自整批并行、段间用所有权移交衔接，峰值内存是最大的一段而非三段之和。给 agent 设计大批量流水线时，应先切出"可独立并行的段"，再让段间以值传递交接，而不是在整条流水线上挂一把锁。

2. **用结构性近似替代昂贵搜索要有显式旋钮。** PiPNN 用 fanout 重叠、c_max、leaf_k 三个参数把"叶内近邻近似全局近邻"的质量暴露给调用方，并写明"越大越慢但召回越高"。agent 系统里任何近似策略都应当把精度/成本刻度做成可配置量，而不是藏死在默认值里。

3. **随机性要能复现。** seed 相同则叶相同、图相同，这是把构建变成可审计实验的前提。agent 的采样、抽样、随机初始化都要记录种子；更进一步，对照主核的 WAL 与 `pg_stat_progress_create_index`，构建参数与随机流应当进系统级记录，而不是散落在调用方日志中。

4. **共享内核比复制算法更省心。** PiPNN 换了候选来源却完全复用 Vamana 的 RobustPrune，保证两种建图路径的剪枝语义一致。给 agent 写多套数据通路时，应把"算法不变的部分"抽成共享核，只让"数据来源"这一层可替换。

5. **可观测面要覆盖"构建过程"而不只是"构建结果"。** PiPNN 用 `tracked_debug!` 打三段耗时、`tracked_warn!` 报告被强制切叶的点数，这比只返回一张图要强。但对照主核的系统视图，它仍缺"这次构建用了什么配置、什么 seed、走到哪一步"的可查询记录——这是 agent 索引平台必须补上的一侧。

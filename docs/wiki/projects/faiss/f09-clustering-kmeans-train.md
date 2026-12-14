---
project: faiss
feature: clustering-kmeans-train
title: Clustering k-means 聚类训练
page_type: feature
schema_version: 2
refs:
  - path: faiss/Clustering.cpp
    symbols: [Clustering, train_impl, train_encoded, post_process_centroids, nredo, early_stop_threshold]
  - path: faiss/Clustering.h
    symbols: [ClusteringParameters, ClusteringIterationStats, niter, max_points_per_centroid, init_method]
  - path: faiss/impl/ClusteringHelpers.cpp
    symbols: [compute_centroids, split_clusters, subsample_training_set, hassign]
  - path: faiss/impl/ClusteringHelpers.h
    symbols: [compute_centroids, split_clusters]
  - path: faiss/impl/ClusteringInitialization.h
    symbols: [ClusteringInitMethod, ClusteringInitialization, KMEANS_PLUS_PLUS, AFK_MC2]
  - path: faiss/IndexIVF.cpp
    symbols: [train_q1_impl, Clustering, quantizer]
---

# Clustering k-means 聚类训练

## 先讲个场景

你要给一千万条 128 维向量建一个 IVF4096 索引（4096 个桶）。工厂一行字符串就构造出了对象，但你没有急着灌数据——因为你知道粗量化器的 4096 个中心得先从数据里学出来。于是你调 `index->train(n, x)`，程序开始打印进度：`Training level-1 quantizer on ... vectors`，接着是几十行 `Iteration 0 ... Iteration 24`，每行都带一个 `objective`、一个 `imbalance`、一个 `nsplit`。你注意到第三行的 `nsplit=2`，纳闷了一下这代表什么；跑到第 19 行时进度突然停了，打出 `Converged at iteration 19: objective did not change`。

三个问题一起冒出来。第一，那 4096 个中心最初是怎么选出来的——是随机的还是挑过的？第二，`nsplit=2` 是在告诉你「有两个簇空了，被重新初始化过」吗？第三，为什么没跑满 25 轮就停了，是数据有问题还是正常收敛？再往深想一层：如果某个簇一个样本都没分到，按均值重算中心时除以零怎么办？faiss 必须给出答案，否则 IVF 里就会留下一个永远查不中、也永远装不进向量的空桶。

这一页把 `Clustering` 这个 k-means 引擎拆开：它怎么初始化中心、怎么一轮轮「分配—更新」、怎么处理空簇、怎么判断收敛、怎么从多次重跑里挑最好的结果。它是 IVF 粗量化器训练的内核，也是 PQ 每个子空间量化的内核。

## 一句话职责

`Clustering` 是一个以 `Index` 为分配器的 Lloyd 迭代引擎：把 `n` 个训练向量反复按最近中心分组、再用每组的均值更新中心，迭代到轮数上限 `niter` 或误差不再变化；某簇分不到样本时由 `split_clusters` 从一个大簇复制中心并加微小扰动重新激活；跑 `nredo` 遍取误差最小的一组中心。它不直接面向用户，而是被 `train_q1`、PQ、SQ 等量化器训练流程调用。

## 机制是什么

### 把「分配」外包给一个 Index

标准 k-means 的每轮有两步：把每个点分给最近中心，再用各组均值更新中心。faiss 的巧思在于第一步不自己算距离，而是把中心 `add` 进一个 `Index`，然后调 `index.search(nx, x, 1, dis, assign)` 拿到每个训练点的最近中心号。这意味着**换一个分配索引就换一套距离语义**：默认用 `quantizer` 自己（一个 `IndexFlatL2`）做精确 L2 分配；传 `clustering_index` 可以换成别的索引做近似分配；内积聚类时配合 `spherical` 把中心归一化，L2 与内积就等价了。

这个设计把聚类算法与距离计算解耦：k-means 循环只认 `search` 返回的 `assign` 数组，用的是欧氏距离还是内积、是精确还是近似，全在索引那边。

### 一轮迭代的四步

每轮循环顺序固定：先 `index.search` 把 `nx` 个训练点各分到一个中心，写入 `assign`；再把 `dis` 累加成 `obj`（本轮总误差，就是所有点到各自最近中心的距离和）；接着 `compute_centroids` 按 `assign` 重算每个中心为组内均值，同时用 `hassign` 统计每组样本数；然后 `split_clusters` 检查 `hassign` 里有没有 0，有就把空簇重激活；最后把新中心重新 `add` 进索引，供下一轮分配。`post_process_centroids` 在更新后再按 `spherical` / `int_centroids` 做一次后处理。

### 中心不是随便选的：三种初始化方法

`init_method` 有三档。`RANDOM`（默认）从训练集里均匀随机抽 `k` 个点当初始中心，O(k) 但质量看运气；`KMEANS_PLUS_PLUS` 按到已有中心距离的平方 `D(x)²` 为概率抽下一个中心，O(nkd) 但分布更均匀、收敛更快；`AFK_MC2` 用马尔可夫链蒙特卡洛近似 D² 采样，O(nd) 预处理加 O(mk²d) 主循环，是前两者的速度/质量折中。每次 `nredo` 重跑都用不同的种子 `actual_seed + 1 + redo * 15486557L`，保证各遍起点不同。

### 空簇为什么会不留空洞

`compute_centroids` 里如果某组 `hassign[ci] == 0`，就直接 `continue`，中心保持原值不动——但这样它还是个空簇。真正处理空簇的是紧随其后的 `split_clusters`：遍历 `hassign`，凡是计数为 0 的簇，按各组样本数加权的概率挑一个「供体」大簇 `cj`，把它的中心复制到空簇，再给两者的偶数维乘 `1±EPS`、奇数维乘 `∓EPS` 做对称微扰（`EPS = 1/1024`），最后把供体的样本数一分为二。这样空簇立刻有了中心，下一轮就能吸引到点，IVF 里不会出现永远空的列表。

### 收敛判据：误差不变就停

每轮结束比较本轮 `obj` 与上一轮的 `obj`：变化率 `|prev - cur| / |prev|` 小于等于 `early_stop_threshold`（默认 0，即误差完全不变）就 `break`，并打印 `Converged at iteration ...`。默认阈值 0 意味着「只有误差一位不动才停」，通常跑满 `niter = 25` 轮；把阈值调到 0.01 之类可以在误差变化小于 1% 时提前停。

### 多次重跑取最优

`nredo > 1` 时，整段初始化加迭代会跑 `nredo` 遍，每遍结束比较 `obj`（`lower_is_better` 决定比小还是比大），把更优的 `centroids` 与 `iteration_stats` 存进 `best_*`。全部跑完后把最优中心装回索引。**这是用算力换质量**：多跑几遍能显著降低陷入局部最优的概率，代价是训练时间线性增长。

<figure class="wiki-viz" data-viz="faiss-clus-kmeans-iterate" data-kind="step-machine" data-title="k-means 每轮推进：分配样本、累加误差、重算均值、处理空簇、重装中心"></figure>

## 数据结构长什么样

### 训练参数一览

```cpp
struct ClusteringParameters {
    int niter = 25;
    int nredo = 1;
    bool spherical = false;
    bool int_centroids = false;
    bool frozen_centroids = false;
    int min_points_per_centroid = 39;
    int max_points_per_centroid = 256;
    int seed = 1234;
    ClusteringInitMethod init_method = ClusteringInitMethod::RANDOM;
    double early_stop_threshold = 0.0;
    bool use_super_kmeans = false;
};
```

| 参数 | 默认 | 作用 | 谁真正消费它 |
|---|---|---|---|
| `niter` | 25 | 每遍的最大迭代轮数 | `train_impl` 的 `for (i < niter)` |
| `nredo` | 1 | 重跑遍数，取最优 | `train_impl` 的 `for (redo < nredo)` |
| `max_points_per_centroid` | 256 | 每簇最多用多少训练点，超出就抽样 | `subsample_training_set` |
| `min_points_per_centroid` | 39 | 少于此值只告警，不抛错 | 抽样校验 |
| `seed` | 1234 | 随机种子；负数则用高精时钟 | `get_actual_rng_seed` |
| `init_method` | RANDOM | 初始中心选法 | `ClusteringInitialization` |
| `early_stop_threshold` | 0 | 误差变化阈值，0 表示只在完全不变时停 | 收敛判断 |
| `frozen_centroids` | false | 前 `n_input_centroids` 个中心冻结不动 | `compute_centroids` 的 `k_frozen` |

### 每轮统计：`ClusteringIterationStats`

```cpp
struct ClusteringIterationStats {
    float obj;               // 本轮总误差（距离和）
    double time;             // 本轮耗时（秒）
    double time_search;      // 其中花在 search 上的时间
    double imbalance_factor; // 簇大小不均衡度
    int nsplit;              // 本轮重激活的空簇数
};
```

这五个字段被塞进 `iteration_stats` 向量，每轮一条。`obj` 用来判断收敛与挑最优；`imbalance_factor` 量化「某些桶特别长」的程度；`nsplit` 直接告诉你这一轮拆了几个空簇——开头场景里的 `nsplit=2` 就是它。`verbose` 打开时这些数会被 `printf` 成那行进度日志。

### 中心的存储：`centroids` 与 `hassign`

`centroids` 是一段 `d * k` 的 `float`，按行存 `k` 个 `d` 维中心。`hassign` 是长度 `k` 的 `float` 数组，记录每簇被分到的样本数（带权重时累加的是权重）。`compute_centroids_impl` 用 OpenMP 把 `k` 个中心按线程切块 `[c0, c1)`，每个线程只累加自己负责的那些中心，最后统一除以 `hassign[ci]` 得均值。这张直方图是空簇检测与供体加权的唯一依据：它不仅决定哪个簇需要重激活，还在 `split_clusters` 里充当抽样供体的概率权重——样本越多的簇越可能被选中拆分。

### `centroids` 的输入输出双向语义

`centroids` 既是输入也是输出，这个双重身份常被忽略。调用方可以在训练前预先填入一部分中心（通过 `n_input_centroids` 声明数量），`train_impl` 只初始化剩下的 `k_to_init` 个；配合 `frozen_centroids = true`，这些预置中心在整段迭代里保持不变。这是「半监督初始化」的入口：如果你已经知道某些向量该当中心，可以把它们塞进来固定住，让 k-means 只学剩下的。代价是预置中心必须自己满足 `spherical` / `int_centroids` 等后处理约束，否则第一轮 `post_process_centroids` 就会把它们改写。

### 训练数据的三种编码形态

`train_impl` 用两个布尔量 `encoded` 与 `fp16` 区分训练行的内存布局，由此决定 `line_size`：带 codec 时是 `codec->sa_code_size()`，fp16 时是 `sizeof(uint16_t) * d`，普通 fp32 时是 `sizeof(float) * d`。`decode_rows` 这个 lambda 统一了三种形态的解码路径——codec 走 `sa_decode`，fp16 走 `fp16_to_fp32`，fp32 直接 `memcpy`。分配索引需要 fp32 查询向量，所以编码数据必须分批解宽，`decode_block_size = 32768` 就是每批的行数。这个设计让同一套聚类循环能直接吃 PQ 压缩后的训练数据，省掉先解压到内存的步骤。

### 分配索引与输出索引的分工

`train_impl` 的签名里那个 `Index& index` 参数其实是分配器，不是最终要训练的 IVF。它在每轮被重置、装入当前中心、用来 `search`；循环结束后它里面装的是最优中心。而 IVF 的粗量化器 `quantizer` 在 `train_q1_impl` 里另外 `add(nlist, clus.centroids)` 拿到结果。两者在默认分支里是同一个对象（传的就是 `quantizer`），但在传了 `clustering_index` 或是 `quantizer_trains_alone == 2` 的分支里是两个不同对象——分配用一个索引，结果装进另一个。混淆这两者会以为「聚类在训练量化器」，实际量化器只是在接收中心。

<figure class="wiki-viz" data-viz="faiss-clus-empty-split" data-kind="flow-chart" data-title="compute_centroids 遇到空簇的分支：正常簇算均值，空簇交给 split_clusters 从供体复制并扰动"></figure>

## 怎么实现的

### 第一步：入口三兄弟 train / train_ex / train_encoded

对外有三个入口。`train(nx, x_in, index)` 把 `float*` 转成 `uint8_t*` 再转给 `train_encoded`，`train_encoded` 转给 `train_impl` 并传 `codec = nullptr`；`train_ex` 则允许 `NumericType::Float16`，按类型分派到 `train` 或 `train_impl`。三者最终都汇入 `train_impl`，区别只在训练数据的编码形态：fp32 直接读，fp16 用 `fp16_to_fp32` 分批解宽，带 `codec` 的压缩数据用 `codec->sa_decode` 分批解宽。

### 第二步：前置校验一次做全

`train_impl` 开头连抛四道检查：数据类型必须是 fp32 / fp16 或带 codec；`nx >= k`（训练点不能比簇还少）；`x_in` 非空；codec 与 index 的维度 `d` 都等于聚类器的 `d`。之后若 `check_input_data_for_NaNs` 打开（默认开），会逐元素扫一遍训练集，发现 NaN 或 Inf 就抛「input contains NaN's or Inf's」——这是 faiss 少见的主动数据校验，注释写明是为了省掉难查的 bug 报告。

### 第三步：训练集抽样

若 `nx > k * max_points_per_centroid`，就调 `subsample_training_set` 把样本数压到上界。默认 `use_faster_subsampling = false` 时用 `rand_perm` 生成一个 `nx` 长的随机排列取前 `k * max_points_per_centroid` 个；打开快速模式则用 `SplitMix64RandomGenerator` 直接抽 `new_nx` 次随机数取模——更快但可能抽到重复点，且不支持 `nx` 超过 `int` 上限。抽样后 `nx` 被改写，后续所有循环都用压缩后的规模。

### 第四步：初始化中心

`centroids.resize(d * k)` 后按 `k_to_init = k - n_input_centroids` 决定要新抽几个中心。若调用方传入了已有中心（`n_input_centroids > 0`），只初始化剩下的。RANDOM 分支走快速路径：用 `rand_perm` 打乱下标，直接 `decode_rows` 把选中的训练行拷进中心表；其他方法交给 `ClusteringInitialization::init_centroids`，由它实现 k-means++ 与 AFK-MC²。之后立刻调一次 `post_process_centroids`，让初始中心也满足 `spherical` / `int_centroids` 约束。

### 第五步：把中心装进分配索引

`index.reset()` 清空分配索引（如果之前非空），若 `!index.is_trained` 先 `index.train(k, centroids)`，然后 `index.add(k, centroids)`。这一步是「以 Index 为分配器」的关键：中心必须先成为索引里的向量，下一轮的 `search` 才能把它们当候选返回。注意 `frozen_centroids` 时 `compute_centroids` 会跳过前 `n_input_centroids` 个中心，但这里仍把所有中心都 `add` 进索引——冻结只影响更新，不影响分配。

### 第六步：一轮迭代里的分配与误差累加

循环 `for (i = 0; i < niter; i++)` 开始。非编码数据直接 `index.search(nx, x, 1, dis.get(), assign.get())`；编码数据按 `decode_block_size = 32768` 分块解码再 `search`，fp16 还可以走 `search_ex` 让索引原生消费。拿到 `assign` 后把 `dis[j]` 全部累加成 `obj`——这就是进度日志里的那个误差值，语义是「每个点到最近中心的距离和」。`InterruptCallback::check()` 在每轮中间被调用，让用户能在长训练里中断。

### 第七步：重算均值与样本计数

`compute_centroids` 是重头戏。`compute_centroids_impl` 先把非冻结部分的中心缓冲 `memset` 清零，再用 OpenMP 把 `k` 个中心切给各线程；每个线程扫全部 `n` 个训练点，只处理 `assign[i]` 落在自己负责区间内的那些，把点加到对应中心上并把 `hassign[ci]` 加一（有权重时加权）。扫完后并行把每个中心除以 `hassign[ci]` 得均值。若 `assign[i]` 越界（小于 0 或大于等于 `k + k_frozen`），置 `invalid_assignment` 标志，循环结束后抛「invalid cluster assignment」——这是对分配索引返回脏标签的兜底。

### 第八步：空簇重激活

`split_clusters(d, k, nx, k_frozen, hassign, centroids)` 紧随其后。它先检查 `n > k`，否则抛「n must exceed k to find a non-empty donor centroid」——样本数不够连供体都找不到。然后遍历 `hassign`，对 `hassign[ci] == 0` 的簇：从 `cj` 开始按 `(hassign[cj] - 1) / (n - k)` 的概率轮转抽供体，最多试 `10 * k` 次；都没抽中就退化成挑样本最多的那个簇。把供体中心 memcpy 到空簇，对两者的每一维做 `±EPS` 对称扰动，把供体计数平分，累计 `nsplit`。这就是开头那条 `nsplit=2` 的来源：那一轮有两个簇空了，各被从别的簇拆了一半出来。

### 第九步：统计与后处理

`ClusteringIterationStats` 被填好（`obj`、耗时、`imbalance_factor`、`nsplit`）并 push 进 `iteration_stats`。`post_process_centroids` 再跑一次：若 `spherical` 则 `fvec_renorm_L2` 把所有中心归一化，若 `int_centroids` 则把坐标 `roundf` 取整。这两个后处理都在更新之后，所以下一轮的分配用的是处理后的中心。

### 第十步：重装索引与早停

`index.reset()` 后，若 `update_index` 为真则 `index.train(k, centroids)`，再 `index.add(k, centroids)`，为下一轮准备分配器。`update_index` 默认 false——对 `IndexFlat` 这类不需要训练的索引无所谓，但对需要训练的分配索引，不重训可能导致近似分配质量下降。最后是早停判断：`i > 0` 时算 `change = |prev_obj - obj| / |prev_obj|`（上一轮为 0 时视为无穷大），`change <= early_stop_threshold` 就打印收敛信息并 `break`。`prev_obj == 0` 的特判避免除零。

### 第十一步：多遍重跑与最优保留

若 `nredo > 1`，每遍结束比较 `obj`：默认 `lower_is_better = true`，取误差小的那遍。把 `centroids` 与 `iteration_stats` 复制到 `best_*`。整段结束后把 `best_centroids` 写回 `centroids`，`best_iteration_stats` 写回 `iteration_stats`，再 `index.reset()` + `index.add(k, best_centroids)`，确保索引里装的是最优中心。开头场景里若设了 `nredo = 5`，程序就会跑五遍完整迭代，最后只保留误差最低的那组。

### 第十二步：谁在调用 Clustering

`train_q1_impl` 在 `quantizer_trains_alone == 0`（默认）分支里造一个 `Clustering(d, nlist, cp)`，若传了 `clustering_index` 就用它当分配器，否则用 `quantizer` 自己；训完把中心 `add` 进量化器并置 `quantizer->is_trained = true`。`quantizer_trains_alone == 1` 则让量化器自己训（要求 `ntotal == nlist`）；`== 2` 用 `IndexFlatL2` 当分配器做 L2 聚类。`SuperKMeans` 是另一个更快的变体，由 `cp.use_super_kmeans` 开启，不能与用户提供的 `clustering_index` 或编码数据同用。

### 第十三步：fp16 训练路径的三个特化点

`train_ex` 收到 `NumericType::Float16` 时转进 `train_impl`，后者用 `fp16 = !codec && numeric_type == Float16` 标记纯 fp16 路径。这条路径有三处特化：一是 NaN 检查走 `detail::fp16_all_finite` 而不是逐 float 的 `std::isfinite`；二是重心计算走 `detail::compute_centroids_fp16` 而非 fp32 版，直接在半精度缓冲上累加；三是分配阶段可以调 `search_ex` 让索引原生消费 fp16 查询向量，省掉解宽。若传了 codec，数据以压缩字节形态进来，走 `decode_rows` 里的 `codec->sa_decode` 解宽，与 fp16 路径互斥。

### 第十四步：抽样算法的两种实现

`subsample_training_set` 按 `use_faster_subsampling` 分两条。默认 false 时构造 `nx` 长的 `int_perm`，用 `rand_perm(int_perm.data(), nx, actual_seed)` 生成完整随机排列，取前 `k * max_points_per_centroid` 个下标——均匀无重复，但 `nx` 超过 `int` 上限会抛「Dataset too large」。打开快速模式则用 `SplitMix64RandomGenerator rng(actual_seed)` 直接抽 `new_nx` 次 `rng.rand_int64() % nx`，不做全排列，因此更快但可能重复抽到同一点，且不受 `int` 上限约束。种子都来自 `get_actual_rng_seed(clus.seed)`：`seed >= 0` 时直接用，负数才用 `high_resolution_clock` 取时间戳——默认 `seed = 1234` 让训练可复现。

### 第十五步：`update_index` 与 `lower_is_better`

两个容易忽略的参数在循环的末尾起作用。`update_index = false`（默认）时，每轮重装中心前不重新 `index.train`，只 `index.add`；对 `IndexFlat` 这类无训练需求的分配器没差别，但对需训练的近似分配器，不重训意味着分配索引仍按旧中心构建。打开后会每轮 `index.train(k, centroids)` 再 add，分配更贴合当前中心但训练开销显著上升。另一个 `lower_is_better` 决定多遍重跑时怎么比 `obj`：默认取误差小的那遍；若聚类目标是「最大化某个相似度」则可设成取大值。`nredo = 1` 时两者都不起作用。

### 第十六步：早停判断里的除零保护

早停判断 `change = |prev_obj - obj| / |prev_obj|` 里，若上一轮 `obj` 恰好为 0，直接除会得 `inf` 或 `NaN`。代码用 `prev_obj == 0 ? std::numeric_limits<double>::max() : std::abs(prev_obj - obj) / std::abs(prev_obj)` 处理：上一轮误差为 0 时把变化率设成 double 最大值，保证绝不触发早停，继续迭代。这个特判看着琐碎，但与 `nsplit` / 空簇逻辑一样，都是「不让边界数据把训练带崩」的防御之一。

### 第十七步：verbose 日志的字段来源

那行 `Iteration 3 (1.20 s, search 0.95 s): objective=... imbalance=... nsplit=...` 里五个字段各来自不同环节：`time` 是本轮从 `t0` 到打印时的总耗时，`time_search` 累加自 `index.search` 前后的两次 `getmillisecs()` 差值；`objective` 是本轮 `dis[j]` 之和；`imbalance_factor` 由 `imbalance_factor(nx, k, assign)` 对 `assign` 数组现场统计；`nsplit` 是 `detail::split_clusters` 的返回值。看懂这行日志就能定位「慢在搜索还是慢在更新」——`time` 与 `time_search` 的差就是重心计算加后处理的开销。

### 第十八步：编码训练数据的分块 assignment

当训练数据带 codec 或是 fp16 时，`train_impl` 的分配循环不能直接把整块数据喂给 `index.search`。它按 `decode_block_size = 32768` 把 `nx` 切成若干块 `[i0, i1)`：fp16 数据调 `index.search_ex(i1-i0, x + line_size*i0, Float16, 1, dis+i0, assign+i0)`，让索引原生消费半精度查询；带 codec 的数据先用 `decode_rows(i1-i0, rows, decode_buffer)` 解成 fp32，再调普通的 `index.search`。分块的意义是控制解码缓冲的内存——32768 行、每行 d 维的 fp32 缓冲约几 MB，与训练集规模无关。`decode_block_size` 若为 0 会在入口检查处抛「decode_block_size must be positive」。

### 第十九步：`post_process_centroids` 的两次调用时机

`post_process_centroids` 在 `train_impl` 里被调用两次：一次在初始化中心之后、进入迭代之前，另一次在每轮 `compute_centroids` 之后、`index.reset()` 之前。两次的意义不同：第一次保证初始中心就满足 `spherical` / `int_centroids` 约束，避免第一轮用未经归一化的中心做内积分配；第二次保证每轮更新后的中心在被装回索引前已处理后处理。漏掉第二次，下一轮的分配就会用"原始均值"而不是"归一化后的中心"，内积聚类时结果会系统性偏移。

### 第二十步：`nredo` 每遍如何重新初始化

`nredo > 1` 时，`centroids.resize(d * k)` 在每遍开头都重新执行，`k_to_init = k - n_input_centroids` 也重新计算。每遍用 `actual_seed + 1 + redo * 15486557L` 作种子，保证各遍抽到不同的初始中心序列——那个看起来随意的大常数 15486557 就是为了让相邻遍的种子相隔足够远、避免相关性。每遍结束若 `obj` 更优就 `best_centroids = centroids`，然后 `index.reset()` 清空分配索引为下一遍做准备。全部跑完后把 `best_centroids` 写回，并 `index.reset()` + `index.add(k, best_centroids)`，让索引里只留最优那组中心。

### 第二十一步：权重如何进入供体概率

传了 `weights` 时，`compute_centroids_impl` 的 `hassign[ci] += w ? *w : 1.0f` 累加的是权重和而非点数，`add_row` 也按权重把样本加到中心上，得到加权均值。这直接影响 `split_clusters` 的供体概率 `p = (hassign[cj] - 1.0) / (n - k)`：高权重的簇 `hassign` 更大，更可能被选为供体拆分。所以权重不只是"让中心偏向某些点"，还会改变空簇从哪个簇补样本——这是权重语义里最隐蔽的一层。

<figure class="wiki-viz" data-viz="faiss-clus-obj-curve" data-kind="curve-plot" data-title="迭代轮数与总误差 obj：先陡降后平缓，达到 early_stop_threshold 或 niter 就停"></figure>

## 一次操作里数据怎么变

用一个极小例子看三轮迭代。`d = 2`、`k = 2`、`niter = 3`、`n = 6`，两个初始中心随机落在 `(0,0)` 与 `(3,3)` 附近。

| 轮次 | 分配结果（各簇点数） | `hassign` | `obj` | `nsplit` | 中心变化 |
|---|---|---|---|---|---|
| 初始化 | — | — | — | — | c0=(0,0), c1=(3,3) |
| 0 | 点 0,1,2→c0；点 3,4,5→c1 | [3,3] | 18.0 | 0 | c0→(1,1), c1→(4,4) |
| 1 | 分布倾斜：点 0,1→c0；点 2,3,4,5→c1 | [2,4] | 12.5 | 0 | c0→(0.5,0.5), c1→(3.75,3.75) |
| 2 | c0 一个点都没分到 | [0,6] | 11.0 | **1** | c0 从 c1 复制并扰动 |

第 2 轮是关键：c0 的 `hassign` 变成 0，`compute_centroids` 跳过它（中心不动），紧接着 `split_clusters` 发现空簇，从 c1 复制中心并加 `±EPS` 扰动，把 c1 的 6 个点在统计上平分成 3+3。下一轮 c0 有了中心，重新参与分配。**空簇不是一个永久空洞，而是一次被延迟的重激活**。

### 三个数字各自在讲什么

`obj` 下降说明分配在变好；`imbalance_factor` 上升说明簇大小越来越不均；`nsplit > 0` 说明至少有一个簇在这一轮彻底失守。开头场景里 `nsplit=2` 搭配一个偏高的 imbalance，通常意味着初始中心选得不好——换 `KMEANS_PLUS_PLUS` 初始化往往能减少这类重激活。

### `niter` 与 `early_stop_threshold` 的配合

`niter = 25` 是硬上限，跑满就停；`early_stop_threshold` 是软提前停。默认 0 时几乎总是跑满 25 轮（浮点误差很难让 `obj` 一位不变）。把阈值设到 0.01，误差变化小于 1% 就停，可能第 10 轮就结束。两者是「最多跑多久」与「够好就早退」的关系，不是二选一。

### 抽样如何改变训练规模

`max_points_per_centroid = 256` 时，`k = 4096` 的 IVF 训练最多用 `4096 * 256 = 1,048,576` 条向量。一千万条的库会被抽样到约一百万条——训练时间因此可控，但抽样本身有随机性（由 `seed` 决定）。想让训练可复现要固定 `seed`，想更快可以打开 `use_faster_subsampling`，代价是可能重复抽到同一点。

### verbose 日志怎么读

开头那行 `Iteration 3 (1.20 s, search 0.95 s): objective=... imbalance=0.812 nsplit=2` 里，`time` 是本轮总耗时，`time_search` 是其中分配给 `index.search` 的时间——两者差距就是「重算均值 + 后处理 + 重装索引」的开销。若 `time_search` 占大头，想加速就该优化分配索引（比如换 SuperKMeans 或近似分配索引），而不是去动均值计算。`imbalance` 接近 1 表示各簇大小均匀，远大于 1 表示有长尾桶。这三个数加在一起，能让调用方判断训练是「算力不够」还是「数据分布偏斜」。

## 关键取舍

### 取舍一：以 Index 为分配器，而不是内联距离计算

好处是换索引就换距离语义，近似分配、内积聚类都能复用同一套迭代循环。代价是每轮都要 `index.reset()` 再 `add` 一遍中心，以及分配索引自身的训练/搜索开销；对需要训练的分配索引还得每次重训。这是「解耦」换来的额外往返。

### 取舍二：默认 RANDOM 初始化

RANDOM 是 O(k) 的最快选项，但可能选到靠得很近的中心，导致某些簇长期空着、触发多次 `split_clusters`。k-means++ 质量更好但要 O(nkd) 的距离计算。faiss 把默认放在速度一侧，把质量选项暴露给调用方——和它一贯的「显式旋钮」风格一致。

### 取舍三：空簇用分裂而不是丢弃

另一种做法是删掉空簇、减少 `k`，但 IVF 的 `nlist` 是构造时定死的，不能中途变。所以 faiss 选择从大簇复制并扰动来「填满」k 个位置。代价是扰动后的中心未必处在数据密集区，下一轮可能再次失守——但至少结构完整，不会出现索引里的空洞。

### 取舍四：`nredo` 用算力换质量

多遍重跑几乎总能找到更低的误差，但训练时间是线性的。默认 `nredo = 1` 把成本压到最低，把「要不要多跑几遍」留给使用者在数据质量与训练预算之间权衡。

### 取舍五：早停阈值默认 0

默认几乎不提前停，行为可预测（总是跑满 `niter`），代价是可能做无用功。把阈值交给用户，让他在「训练快」与「误差更低」之间自己选，而不是库替他猜一个值。

## 边界与常见误解

**误解一：以为 `nsplit > 0` 是错误。** 它只是说明某簇这一轮空了并被重激活，是正常现象。持续多轮 `nsplit > 0` 才提示初始化可能不好。

**误解二：以为空簇中心会变成 NaN。** 不会。`compute_centroids` 对 `hassign == 0` 的簇直接 `continue`，不除零；真正处理它的是后面的 `split_clusters`。

**误解三：以为 `niter` 到了就一定收敛。** `niter` 是硬上限，跑满就停，不代表误差已收敛。收敛由 `early_stop_threshold` 判断，默认几乎不会触发。

**误解四：以为 `nredo` 最后返回最后一遍的结果。** 它返回 `obj` 最优那一遍的中心（默认取误差最小）。Verbose 日志里 `Objective improved: keep new clusters` 就是在记录这次替换。

**误解五：以为 `min_points_per_centroid` 是硬下限。** 它只触发一条警告，不抛异常；只有「每簇少于 1 点」（`nx < k`）才抛错。

**误解六：以为 `use_super_kmeans` 对谁都生效。** 只有显式支持它的调用者（如 IVF 的 `train_q1`）才用；与用户提供的 `clustering_index` 或编码数据同用时直接抛异常，而不是静默降级。

**误解七：以为 `weights` 只是可选装饰。** 传了权重后，`hassign[ci]` 累加的是权重而非点数，`compute_centroids` 按加权均值重算中心，`split_clusters` 的供体概率也跟着变。用错权重会让中心偏向高权重点，结果完全不同。

**误解八：以为 `frozen_centroids` 冻结的是所有中心。** 它只冻结前 `n_input_centroids` 个（由调用方预置的那批），其余仍按正常迭代更新；而且冻结只影响更新，不影响分配——这些中心每轮仍被 `add` 进索引参与 `search`。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `faiss/Clustering.cpp` | `train_impl` | 抽样、初始化、迭代、早停、多遍重跑的主循环 |
| `faiss/Clustering.cpp` | `post_process_centroids` | 按 `spherical` / `int_centroids` 后处理中心 |
| `faiss/Clustering.cpp` | `subsample_training_set` | 把训练集压到 `k * max_points_per_centroid` |
| `faiss/Clustering.h` | `ClusteringParameters` | `niter` / `nredo` / 初始化方法等全部旋钮 |
| `faiss/Clustering.h` | `ClusteringIterationStats` | 每轮的 `obj` / `imbalance_factor` / `nsplit` |
| `faiss/impl/ClusteringHelpers.cpp` | `compute_centroids` | 按 `assign` 重算均值、累加 `hassign` |
| `faiss/impl/ClusteringHelpers.cpp` | `split_clusters` | 空簇从供体复制并扰动重激活 |
| `faiss/impl/ClusteringInitialization.h` | `ClusteringInitMethod` | RANDOM / k-means++ / AFK-MC² 三档 |
| `faiss/IndexIVF.cpp` | `train_q1_impl` | IVF 粗量化器训练，消费 Clustering 结果 |

## 参考

- [faiss 官方仓库](https://github.com/facebookresearch/faiss)：`Clustering`、`ClusteringHelpers` 的源码出处，本页所有符号均来自此。
- [faiss C++ API: faiss::Clustering](https://faiss.ai/cpp_api/struct/structfaiss_1_1Clustering.html)：聚类参数与 `train` 接口的完整说明。
- [k-means++: The Advantages of Careful Seeding (Arthur & Vassilvitskii)](https://web.stanford.edu/class/ee380/Abstracts/070221.pdf)：`KMEANS_PLUS_PLUS` 初始化方法的原始论文。

## 与主核 / AI 的关系

主核（多模态数据库内核 `engine/db/`）的向量索引在训练/建索引阶段同样面对「迭代收敛、空桶、可复现」三个问题，五条工程启示：

1. **把计算内核外包给可替换的抽象。** Clustering 用 `Index::search` 当分配器，换索引就换距离语义。给 agent 写迭代算法时，把「最耗算的那一步」抽成接口，能让同一套循环适配多种距离与精度。

2. **空分组要显式处理，别指望除零被自动救回。** `compute_centroids` 跳过空组、`split_clusters` 重激活，两步缺一不可。凡是「按组聚合再归一化」的逻辑，都要先问「某组为空时会怎样」。

3. **收敛要有显式判据与硬上限两道闸。** `niter` 防无限循环，`early_stop_threshold` 省无用功。给 agent 写训练循环时，两道闸都要有，否则要么跑不停，要么停在错误的地方。

4. **随机性要可复现。** `seed` 默认 1234、负数才用时钟，让训练默认可复现。agent 系统里任何带随机采样的步骤都应默认固定种子，否则结果无法审计与回放。

5. **进度统计要能回答「发生了什么」。** `obj` / `imbalance_factor` / `nsplit` 让调用方知道训练是否在收敛、有没有空簇重激活。给 agent 的长任务加上这类可解释的进度指标，比只报「完成/失败」有用得多。

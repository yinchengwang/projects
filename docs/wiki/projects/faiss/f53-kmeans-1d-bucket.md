---
project: faiss
feature: kmeans-1d-bucket
title: k-means 1d 一维聚类：排序后 DP 与 SMAWK 加速
page_type: feature
schema_version: 2
refs:
  - path: faiss/impl/kmeans1d.h
    symbols: [kmeans1d, smawk]
  - path: faiss/impl/kmeans1d.cpp
    symbols: [kmeans1d, smawk, reduce, interpolate, CostCalculator, Matrix]
  - path: faiss/Clustering.h
    symbols: [Clustering, Clustering1D]
  - path: faiss/Clustering.cpp
    symbols: [Clustering1D, train_exact, max_points_per_centroid]
  - path: faiss/impl/AdditiveQuantizer.cpp
    symbols: [train_norm, Clustering1D]
---

# k-means 1d 一维聚类：排序后 DP 与 SMAWK 加速

## 先讲个场景

你训练一个加性量化器时，代码里需要对每条向量的模长做一维聚类：`impl/AdditiveQuantizer.cpp` 里写着 `Clustering1D clus(k); clus.train_exact(n, norms);`。如果直接调用通用的 k-means，一个 d 维、迭代式的 Lloyd 算法会被用在一维数据上——反复分配样本、重算中心、重复几十轮，复杂度是 O(轮数 × n × k)。但你只是一维，且要的是**精确最优**，不是迭代近似。

faiss 的做法完全不同：先把 n 个值排好序，再用动态规划在已排序序列上求全局最优分段，并用 SMAWK 算法把每层的行最小值搜索从 O(n) 压到均摊 O(1)，总复杂度从 O(k·n²) 降到 O(k·n)。最后回溯切分边界、每段取均值作为中心。没有「迭代到收敛」，没有随机初始化，结果确定且精确。

这一页按源码把这条链讲透：为什么一维聚类要先排序、DP 状态怎么定义、SMAWK 在哪个矩阵上求行最小值、回溯怎么得到中心、以及那个容易被忽略的「桶/分段」直觉——一维值域被切成连续区间，每段就是一桶，桶内样本在排序数组里连续存放，这正是它比通用 k-means 便宜的根本原因。

## 一句话职责

`Clustering1D` 是 faiss 对一维数据做精确 k-means 的入口：先把输入排序，再用一维 DP（`D[k][m]` = 前 m 个点分成 k 段的最小代价）配合 SMAWK 算法求全单调矩阵的行最小值，最后回溯切点、每段取均值得到 k 个中心；`kmeans1d` 返回的不平衡因子衡量各桶大小差异，调用方（如加性量化器的模长分段）直接用这些中心。

## 机制是什么

### 一维 k-means 等价于「把排序序列切成 k 个连续段」

在高维空间里，一个簇的样本点是散乱的；在一维里，若把值从小到大排序，最优聚类有一个关键性质：每个簇必然对应排序序列上的一段**连续区间**。不会出现「第 1、3、5 个点属于簇 A，第 2、4、6 个属于簇 B」这种交错最优解——交换后只会更差。这个性质把「给每个点分配标签」的指数级搜索空间，压缩成「在 n−1 个间隙里选 k−1 个切点」的组合问题。

源码注释引用了 Grønlund 等人 2017 年的论文《Fast Exact k-Means, k-Medians and Bregman Divergence Clustering in 1D》。算法 핵심是：排序后，定义 `CC(i, j)` 为把第 i 到 j 个点（闭区间）合成一段的代价，然后用 DP 求 `D[k][m] = min_i D[k−1][i−1] + CC(i, m)`。

### DP 的朴素解法是 O(k·n²)，SMAWK 降到 O(k·n)

`CostCalculator` 用两个前缀和数组 `cumsum`、`cumsum2` 在 O(1) 时间内算出任意区间的平方误差：`mu = (cumsum[j+1] − cumsum[i])/(j−i+1)`，`result = cumsum2[j+1] − cumsum2[i] + (j−i+1)·mu² − 2·mu·(cumsum[j+1] − cumsum[i])`。用 double 存前缀和，注释解释「用 float 会不准确」。

`D[k][m] = min_i (D[k−1][i−1] + CC(i, m))` 对每个 (k, m) 都要在 i 上取最小，朴素是 O(n) 每个状态、总共 O(k·n²)。注释指出 `C[m][i] = D[k−1][i−1] + CC(i, m)` 是一个 **n×n 全单调矩阵（totally monotone matrix）**，全单调矩阵的行最小值可以用 SMAWK 算法在 O(n) 时间内全部求出——于是每层的 argmin 计算从 O(n²) 降到 O(n)，k 层总共 O(k·n)。

### SMAWK 的三段式：reduce → 递归奇偶行 → interpolate

`smawk_impl(rows, input_cols, lookup, argmins)` 分三步。第一步 REDUCE：对候选列做栈式筛选，遍历每列时比较它与栈顶列在当前行的代价，若新列更优就弹出栈顶，最后留下的列是有希望的候选。第二步：对**奇数索引行**递归调用 `smawk_impl`，因为单调矩阵的行最小值列索引随行号单调不减。第三步 INTERPOLATE：对每个偶数行，利用相邻奇数行已知的最小值列作为搜索上下界，在这个区间内线性扫描找到自己的 argmin。

这三步合起来是 SMAWK 的经典实现：reduce 砍掉不可能成为行最小值的列，递归处理一半行，interpolate 用单调性把每一行的搜索范围夹在相邻已知行之间。`reduce`、`interpolate` 在源码里是独立函数，`CostCalculator` 作为查找函数传进去。

### 回溯切点：从 T[k][m] 倒推每段起止

DP 过程中 `T[k][m]` 记录 `D[k][m]` 取最小值时的 i（第 k 段的起点）。回溯从第 k=nclusters−1 行、m=n−1 列开始：`start = T.at(k, end − 1)`，把 `arr[start..end)` 这段的元素求和除以段长得到 `centroids[k]`，然后 `end = start` 进入前一段，直到 k=0。每段长度用 `FAISS_THROW_IF_NOT_FMT(size > 0, ...)` 检查，保证没有空桶。

这段逻辑正好对应「一维值域分桶」：排序数组上每个桶是一段连续区间，边界由 DP 决定（等价于相邻中心的中点语义——一维最优 k-means 的分界点就是相邻中心的中点，位于两侧的样本归各自中心）。桶内样本连续存放，访问是顺序的，这正是它便宜的物理原因。

### 不平衡因子衡量桶大小差异

回溯时累加 `tot += size` 与 `uf += size × size`，最后 `uf = uf × nclusters / (tot × tot)`。这是常用的不平衡度指标：所有桶等大时 `uf = 1`，某个桶特别大时趋近 nclusters。`Clustering1D::train_exact` 把它塞进 `ClusteringIterationStats` 的 `imbalance_factor` 字段。训练调用了 `train_exact` 而非迭代 `train`，所以只有一条统计记录——没有迭代轮次。

### 抽样：超过每中心上限时先降采样

`Clustering1D::train_exact` 在调用 `kmeans1d` 之前先看 `n > k * max_points_per_centroid`。若成立，调 `detail::subsample_training_set` 把训练集降到上限，用 `unique_ptr<uint8_t[]> del` 管理降采样缓冲，`xt` 指向新缓冲；否则直接用原始 `x`。这是 faiss 所有聚类训练共用的保护——避免训练集过大拖慢 k-means，只是这里降采样后仍走精确一维 DP。

<figure class="wiki-viz" data-viz="faiss-kmeans1d-bucket-layout" data-kind="array-segments" data-title="一维值域分桶后桶内样本在排序数组中的连续布局"></figure>

## 数据结构长什么样

### `Clustering1D` 继承关系与关键成员

`faiss/Clustering.h` 里 `struct Clustering1D : Clustering`，构造函数 `Clustering1D(int k)` 与 `Clustering1D(int k, const ClusteringParameters& cp)` 都把维度固定成 1：`Clustering(1, k_)`。头文件注释明说「因为它不用索引，所以不重载 train() 函数」——通用 `Clustering::train` 需要索引做最近邻分配，一维精确算法不需要，所以单独给一个 `train_exact`。

继承自 `Clustering` 的成员中，这里用到的是 `k`（簇数）、`max_points_per_centroid`（每中心最多训练点数）、`centroids`（输出中心，resize 到 k）、`iteration_stats`。`d` 固定为 1，输入 `x` 是一维浮点数组（布局 `x[i]`，不是 `x[i*d+j]`）。

### `kmeans1d` 的签名与输入约定

`faiss/impl/kmeans1d.h` 里 `double kmeans1d(const float* x, size_t n, size_t nclusters, float* centroids)`：输入是一维数组 `x` 长度 `n`、簇数 `nclusters`，输出 `centroids` 长度 `nclusters`，返回不平衡因子。函数开头 `FAISS_THROW_IF_NOT(n >= nclusters)`，边界情形 `n == nclusters` 时直接 `memcpy(centroids, x, n * sizeof(*x))` 返回 0——每个点自成一类，无需 DP。

### DP 的两张矩阵

`Matrix<float> D(nclusters, n)` 与 `Matrix<idx_t> T(nclusters, n)` 都用 `std::vector<T> data` 按行主序存 `nrows × ncols`。`D` 存最优代价：`D[0][m] = CC(0, m)`（一个簇装前 m+1 个点），然后逐层 `D[k][m] = C(m, argmins[m])`。`T` 存起点索引，回溯时用。两张矩阵都是 O(k·n) 空间，注释明确写「O(KN) space」。

### `CostCalculator` 的前缀和

两个 `std::vector<double> cumsum`、`cumsum2` 长度 n+1，`cumsum[i+1] = cumsum[i] + x[i]`，`cumsum2[i+1] = cumsum2[i] + x[i]²`。`operator()(i, j)` 处理 j<i 时返回 0，否则按方差公式算区间平方误差。用 double 是因为一维值可能很大或很接近，float 累加会丢精度。

### SMAWK 的辅助结构

`reduce` 用 `std::vector<idx_t> output_cols` 当栈，`lookup(row, col)` 是代价查询函数，`LookUpFunc = std::function<float(idx_t, idx_t)>`。`interpolate` 用 `std::unordered_map<idx_t, idx_t> idx_to_col` 把列值反查到列索引，便于用相邻奇数行的结果夹住搜索区间。`smawk(n, n, C, argmins.data())` 的重载接收矩阵式查找函数，另一个重载接收显式 `const float* x` 并构造 `lookup = [&x,&ncols](i,j){ return x[i*ncols+j]; }`——后者是为测试开放的接口。

### 继承来的参数与统计字段

`Clustering1D` 没有自己的数据成员，全部依赖 `Clustering` 基类。`ClusteringParameters` 里对这一页真正有用的是 `k`（目标簇数）、`max_points_per_centroid`（默认 256，超过就降采样）、`min_points_per_centroid`（默认 39，少于此值只写警告）、`seed`（随机种子，一维精确路径不消费它，只有降采样和通用 k-means 才用）。像 `spherical`、`int_centroids`、`update_index`、`frozen_centroids`、`init_method`（RANDOM / KMEANS_PLUS_PLUS / AFK_MC2）这些迭代期旋钮在一维精确路径上全都不参与——`train_exact` 不迭代、不建索引、不做初始化采样，这正是它与通用 `train` 的分界。

`ClusteringIterationStats` 定义五个字段：`obj`（目标值，归零）、`time`（耗时，归零）、`time_search`（搜索耗时，归零）、`imbalance_factor`（第四个字段，放 uf）、`nsplit`（分裂数，归零）。所以 `stats = {0.0, 0.0, 0.0, uf, 0}` 不是「统计没算」，而是「这一算法只有不平衡度一个可报告量」——误差藏在 DP 表 `D[k−1][n−1]` 里，函数没有把它写进统计。

### 前缀和为什么必须是 double

`CostCalculator` 的 `cumsum`、`cumsum2` 都是 `std::vector<double>`，长度 n+1，首元素显式压 0。区间代价公式 `cumsum2[j+1] − cumsum2[i] + (j−i+1)·mu² − 2·mu·(cumsum[j+1] − cumsum[i])` 里同时出现平方和与均值的平方，两项在大 x 上数值接近、相减会抵消；若用 float 累加，抵消后的残差会被舍入噪声淹没，最优切点会选错。注释直接写「用 float 会不准确」。这点内存代价（n 个 double）相对两张 O(k·n) 的 DP 表可以忽略。

### 排序数组与 DP 表的关系

排序后的 `arr` 是后续所有计算的唯一数据源：前缀和基于它，`CC(i,j)` 基于它，回溯段均值也基于它；原始输入 `x` 只在边界捷径 `n == nclusters` 时被 memcpy 到输出。两张 DP 表 `D`、`T` 都是 `nclusters × n` 的行主序矩阵，`Matrix::at(i,j)` 用 `data[i*ncols + j]` 定位——行号是簇数 k，列号是已处理点数 m。回溯恰好沿列号递减方向走：`end` 从 n 开始，每轮被上一个切点 `start` 取代，直到覆盖整个序列。

<figure class="wiki-viz" data-viz="faiss-kmeans1d-centroid-move" data-kind="step-machine" data-title="DP 回溯中分段边界与中心在排序值域上的推进"></figure>

## 怎么实现的

### 第一步：入口是 train_exact，先抽样再排序

`Clustering1D::train_exact(n, x)` 判断是否需要降采样，把有效训练集指针设为 `xt`、数量设为 `n`。然后 `centroids.resize(k)`，调用 `kmeans1d(xt, n, k, centroids.data())`。抽样是通用 k-means 的保护，不是一维算法特有——但一维 DP 是 O(k·n)，n 越大越贵，所以这一步同样重要。

### 第二步：kmeans1d 先排序，把「聚类」变成「切段」

`kmeans1d` 里 `std::vector<float> arr(x, x+n); std::sort(arr.begin(), arr.end());`。排序 O(n log n) 是整个算法的第一步，也是「桶排序优化」直觉的来源：排序后每个簇对应一段连续区间，一维聚类退化成在有序序列上选切点。后续所有 DP 操作都在 `arr` 上进行，原始输入顺序不再重要。

### 第三步：初始化 k=1 的 DP 行

`for (m=0..n−1) { D.at(0,m) = CC(0,m); T.at(0,m) = 0; }`。一个簇装前 m+1 个点，起点永远是 0，代价是这段的平方误差。这一步奠定 DP 基础：后续每个 k 层都从前一层转移。

### 第四步：对每层 k 构造全单调矩阵并调 SMAWK

`for (k=1..nclusters−1)` 定义 `C(m, i) = i==0 ? CC(i,m) : D.at(k−1, min(m,i−1)) + CC(i,m)`。`min(m, i−1)` 处理 i−1 > m 的越界——前一段最多只能包含到第 m 个点。调 `smawk(n, n, C, argmins.data())` 得到每行（每个 m）的最小值列（最佳起点 i），然后 `D.at(k,m) = C(m, argmins[m])`、`T.at(k,m) = argmins[m]`。

SMAWK 的代价是每层 O(n)，比朴素 O(n²) 快 n 倍。注释特意解释 C 的全单调性让 SMAWK 适用——这是算法正确的理论前提，不是碰巧能用。

### 第五步：回溯得到每段中心与不平衡因子

`end = n`，`for (k=nclusters−1 down to 0)`：`start = T.at(k, end−1)`，`sum = accumulate(arr[start..end))`，`size = end−start`，检查 size>0，`centroids[k] = sum/size`，`end = start`。同时累计 `uf += size²`。注意中心编号与排序方向一致：k 越大对应越靠右的段，回溯从右往左填，所以 centroids[k] 是升序的。

### 第六步：把结果包装成聚类统计

回到 `Clustering1D::train_exact`，`ClusteringIterationStats stats = {0.0, 0.0, 0.0, uf, 0}; iteration_stats.push_back(stats);`。四个字段分别是目标值、误差、中心位移、不平衡因子（第四个是 uf），最后是迭代号 0。因为只用 `train_exact` 而没有迭代循环，这一条记录就是全部训练历史。

### 第七步：调用方用模长分段

`AdditiveQuantizer.cpp` 里 `train_norm` 路径构造 `Clustering1D clus(k)` 并对 `norms`（每条向量的 L2 模长）调 `train_exact`。加性量化器把向量模长单独建模，用一维聚类把模长分成 k 段，中心作为每段的代表值。这是一维聚类在 faiss 内部的真实用途——不是给用户直接调 k-means 的通用替代，而是为「一维或近似单维分布」提供精确分段能力。

### 第八步：边界条件

`n == nclusters` 走 memcpy 捷径，`uf = 0`；`n < nclusters` 抛异常。`size > 0` 保证空桶不出现——DP 的最优解不会把某段分成空段，因为 CC(i,i−1)=0 且多一段只会让切点后退，但显式检查仍保留。降采样后 n 可能变小，`max_points_per_centroid` 保证 n/k 不会过大。

<figure class="wiki-viz" data-viz="faiss-kmeans1d-error-curve" data-kind="curve-plot" data-title="桶数 k 增加时一维聚类总平方误差下降曲线与边际收益"></figure>

## 一次操作里数据怎么变

拿 8 个一维值 `[1.0, 2.0, 3.0, 10.0, 11.0, 12.0, 20.0, 21.0]`、`k = 3`，看 kmeans1d 每一步的数据形态。

| 步 | 操作 | 数据形态 | 关键量 |
|---|---|---|---|
| 0 | 输入 | 原始顺序 8 个浮点 | n=8, k=3 |
| 1 | 排序 | 同样 8 个值升序排列 | arr 有序 |
| 2 | 前缀和 | cumsum、cumsum2 各 9 个元素 | O(1) 区间代价 |
| 3 | DP k=1 | D[0][m] = CC(0,m) | 一桶装全部 |
| 4 | DP k=2 | SMAWK 求每行最佳起点 | 切成两段 |
| 5 | DP k=3 | SMAWK 再求一次 | 切成三段 |
| 6 | 回溯 | 从 T[2][7] 倒推三段 | 边界 ≈ 3.5、11.5 之间 |
| 7 | 中心 | 各段均值 | 约 2.0、11.0、20.5 |
| 8 | 返回 | uf = (3²+3²+2²)×3/8² ≈ 0.66 | 接近 1 表示较均衡 |

第 1 步排序是关键转折：原始顺序下聚类是「分配标签」，排序后变成「选切点」。第 3–5 步的 DP 矩阵只在排序数组上算，原始索引完全丢弃。第 6 步回溯得到的三段对应值域上的三个区间：[1,3]、[10,12]、[20,21]——桶内连续、桶间由间隙分开。第 7 步的中心是各段均值，一维最优 k-means 的分界恰好在相邻中心中点，样本落在哪边由与中心的距离决定。

把第 3–5 步再摊开看：`D[0][m]` 从 m=0 到 7 依次是「一段装前 m+1 个点」的平方误差，单调上升；`D[1][m]` 是每个前缀切成两段的最小代价，由 SMAWK 在 n×n 矩阵 C 上求每行 argmin 得到，`T[1][m]` 记住第一段起点；`D[2][m]` 再切一段。因为 C 全单调，argmin 列随 m 单调右移，SMAWK 才能用 reduce 砍掉不可能的列、用奇数行递归结果夹住偶数行搜索区间——整个过程不扫描完整 n×n 矩阵。回溯时 `T[2][7]` 给出第三段的起点（约在第 5 个元素处），`end` 退回该点后 `T[1][start−1]` 给出第二段起点，三段就这样被逐层剥出来。

### uf 指标怎么读

8 个点分 3 段，最均衡是 3/3/2，此时 uf = (9+9+4)×3/64 = 66/64 ≈ 1.03。若分成 6/1/1，uf = (36+1+1)×3/64 = 114/64 ≈ 1.78。uf 越接近 1 越均衡；`ClusteringIterationStats` 把它记录下来，调用方可以据此判断一维分段是否均衡。注意 uf 不是误差：误差由 `D[2][7]` 给出（三段最优平方误差和），函数没把它作为返回值，只通过 `centroids` 传出中心、通过返回值传出 uf。若调用方同时关心两段质量，得自己在排序数组上按返回的中心重算 SSE。

## 关键取舍

### 取舍一：精确 DP vs 迭代 Lloyd

通用 k-means 迭代到收敛，结果依赖初始化，可能停在局部最优；一维 DP 给全局最优、结果确定，且没有「迭代轮数」参数。代价是必须先排序 O(n log n)，且只适用一维。**用维度限制换精确性与确定性**。

### 取舍二：SMAWK 加速 vs 朴素 DP

朴素 DP O(k·n²) 在小 n 上够用，但 n 到几万就不可接受。SMAWK 把每层降到 O(n)，总 O(k·n)。代价是实现复杂度高——reduce、递归、interpolate 三段都要正确，且依赖矩阵的全单调性证明。faiss 把 SMAWK 实现在 `kmeans1d.cpp` 里并对测试开放 `smawk` 重载，就是把复杂度锁在库内部。

### 取舍三：double 前缀和 vs float

平方误差涉及 x² 的累加，值大时 float 丢精度会导致最优切点选错。`CostCalculator` 用 double 存 cumsum，注释明说 float 会不准。代价是两倍内存，但 n 个 double 相比 O(k·n) 的 DP 矩阵微不足道。

### 取舍四：降采样 vs 全量训练

`max_points_per_centroid` 限制训练集大小，避免 k·n 过大。一维 DP 虽然比通用 k-means 快，但 O(k·n) 在 n 极大时仍贵。降采样牺牲一点精度换训练时间，这是 faiss 全库聚类共用的策略，不是一维特有。

### 取舍五：一维专用 vs 通用 k-means 包装

`Clustering1D` 不重载 `train()`，而是给 `train_exact()`。这个命名提醒调用方「这是精确一维算法，不是迭代近似」，避免误以为它能接收高维数据或支持 `niter` 参数。

## 边界与常见误解

**误解一：以为 `kmeans1d` 是通用 k-means 的一维特化调用。** 它完全独立：排序 + DP + SMAWK，没有迭代、没有最近邻分配、不用索引。

**误解二：以为「桶排序优化」指真的调用 `bucket_sort`。** `kmeans1d` 用的是 `std::sort` O(n log n)，不是计数/桶排序。所谓「桶」是概念上的连续分段——排序后每段是一桶，不是算法名。

**误解三：以为一维最优簇可以不连续。** 排序后最优簇必是连续区间，这是 DP 成立的前提。交错分配只会让平方误差更大。

**误解四：以为 SMAWK 可以用在任意代价矩阵。** 它要求矩阵全单调（行最小值列索引随行号单调不减）。`C[m][i]` 满足这点，注释明确写出，否则结果不可靠。

**误解五：以为 `uf` 是聚类误差。** 它是不平衡因子，衡量各桶大小差异，不是平方误差。误差在 `D[k−1][n−1]` 里，函数没有直接返回它。

**误解六：以为 `n == nclusters` 还要跑 DP。** 这是边界捷径，直接 memcpy 输入到输出、返回 0，因为每个点自成一类，误差为零。

**误解七：以为 `Clustering1D` 有迭代轮数参数。** 它复用 `ClusteringParameters` 但只走 `train_exact`，没有 iteration 循环，`iteration_stats` 只有一条记录。

**误解八：以为中心编号对应输入顺序。** 中心按排序后的段赋值，centroids[0] 是最小的一段、centroids[k−1] 是最大的一段，与原输入位置无关。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `faiss/impl/kmeans1d.h` | `kmeans1d` | 一维精确聚类入口声明，返回不平衡因子 |
| `faiss/impl/kmeans1d.h` | `smawk` | 对测试开放的全单调矩阵行最小值求解 |
| `faiss/impl/kmeans1d.cpp` | `CostCalculator` | 前缀和实现的 O(1) 区间平方误差 |
| `faiss/impl/kmeans1d.cpp` | `reduce`/`interpolate` | SMAWK 的砍列与奇数行夹逼步骤 |
| `faiss/impl/kmeans1d.cpp` | `Matrix` | DP 表 D/T 的行主序存储 |
| `faiss/Clustering.h` | `Clustering1D` | 固定 d=1 的聚类器声明 |
| `faiss/Clustering.cpp` | `train_exact` | 抽样 + 调 kmeans1d + 写统计 |
| `faiss/impl/AdditiveQuantizer.cpp` | `train_norm` | 对向量模长做一维聚类的真实调用点 |

## 参考

- [faiss 官方仓库](https://github.com/facebookresearch/faiss)：`kmeans1d.cpp`、`Clustering.cpp`、`AdditiveQuantizer.cpp` 的出处，本页所有符号的来源。
- [Fast Exact k-Means in 1D（arXiv:1701.07204）](https://arxiv.org/abs/1701.07204)：排序后 DP 与 SMAWK 加速的理论依据，`kmeans1d.cpp` 注释引用的论文。
- [SMAWK 算法说明（Monge 矩阵）](http://web.cs.unlv.edu/larmore/Courses/CSC477/monge.pdf)：全单调矩阵行最小值的 divide-and-conquer 求法，源码注释的参考之一。
- [faiss C++ API: faiss::Clustering](https://faiss.ai/cpp_api/struct/structfaiss_1_1Clustering.html)：聚类基类与 `Clustering1D` 的参数说明。

## 与主核 / AI 的关系

主核的聚类与分段逻辑同样会因维度特性选不同算法。对照这一页，五条工程启示：

1. **先看清问题维度再选算法。** 一维聚类有全局最优的 O(k·n) 解法，高维只能用迭代近似。给 agent 设计算法时，先问「数据有没有可利用的结构（一维、有序、单调）」，往往能换掉一整类近似算法。

2. **排序是把「分配」变「切段」的关键变换。** 一次 O(n log n) 排序把指数级标签搜索压缩成组合切点问题。遇到「分组 + 顺序」类任务，先排序再看能否转成区间 DP。

3. **复杂度优化要有理论前提。** SMAWK 依赖全单调性，不是任何代价矩阵都能套。引入加速算法时必须把前提写进注释或断言，否则某天代价函数一改，结果会悄悄错。

4. **数值精度在累加处守住。** 前缀和用 double 而非 float，一行注释挡住一类隐蔽错误。agent 写统计类代码时应默认用更高精度累加，再按需要降精度输出。

5. **专用入口要用命名区分语义。** `train_exact` 而不是重载 `train`，告诉调用方「这是精确一维算法」。给工具函数命名时把关键约束（维度、精确性、是否需要索引）编码进名字，比写在文档里更难被忽略。

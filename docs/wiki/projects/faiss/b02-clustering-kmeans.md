---
project: faiss
feature: clustering-kmeans
title: k-means 聚类与粗量化器训练
page_type: feature
schema_version: 1
refs:
  - path: faiss/Clustering.cpp
    symbols: [Clustering, train_impl, post_process_centroids, max_points_per_centroid]
  - path: faiss/IndexIVFFlat.cpp
    symbols: [IndexIVFFlat, by_residual, search_preassigned]
---
## 一句话职责

用「分配—更新」迭代把训练集聚成 k 个质心，既给 IVF 粗量化器切桶，也给 PQ 子空间生成码本。

## 机制是什么

**faiss 的 k-means 不是独立算法实现，而是「拿一个 Index 当分配器」的迭代框架。** `Clustering.h` 的 docstring 说得很清楚：「The clustering is based on an Index object that assigns training points to the centroids. Therefore, at each iteration the centroids are added to the index.」——**质心被塞进一个 Index，训练点通过 search 找最近质心**，于是「换分配器」就能换聚类行为（Flat 精确分配、HNSW 近似分配、PQ 码本训练）。

`ClusteringParameters` 集中了所有旋钮，注释极详细：`niter=25`、`nredo=1`（多次重跑取目标最优）、`spherical`（每轮归一化质心，用于内积聚类）、`int_centroids`（坐标取整）、`update_index`（每轮重训分配器）、`frozen_centroids`（输入质心冻结不更新）、`min_points_per_centroid=39`（少于则警告）、`max_points_per_centroid=256`（超过则下采样）、`seed=1234`、`decode_block_size=32768`、`check_input_data_for_NaNs=true`、`init_method`（RANDOM / KMEANS_PLUS_PLUS / AFK_MC2）、`afkmc2_chain_length=50`、`early_stop_threshold=0`、`use_super_kmeans=false`（SuperKMeans 变体）。**每个默认值都有工程理由**，例如 `use_faster_subsampling` 注释坦白「faster, but may pick duplicate points」。

`ClusteringIterationStats` 记录每轮的 `obj`（目标值）、`time`、`time_search`、`imbalance_factor`（桶不平衡度）、`nsplit`（分裂次数）——**聚类过程自带可观测性**。

`Clustering::train` 是薄包装，把 fp32 指针 cast 成 uint8 后转 `train_encoded` → `train_impl`；`train_ex` 支持 Float16（原生 fp16 聚类，不经过 codec）。`train_impl` 做所有校验：`nx >= k`（否则抛 `"Number of training points ... should be at least as large as number of clusters"`）、codec 维度匹配、index 维度匹配、`decode_block_size > 0`，以及输入 NaN/Inf 检查——**「NaN 检查默认是用户责任，但这里替你查」**，注释写「may spare us some hard-to-debug reports」。

## 怎么实现的

**`train_impl` 的 Centroid 初始化有两条路径。** RANDOM 快路径用 `rand_perm` 打乱索引后直接 `decode_rows` 取训练点当质心；否则 `ClusteringInitialization initializer` 按 `KMEANS_PLUS_PLUS` / `AFK_MC2` 初始化，种子是 `actual_seed + 1 + redo * 15486557L`——**每次 redo 用不同种子保证多样性**。若输入已提供部分质心，`k_to_init = k - n_input_centroids` 只初始化差额，`frozen_centroids` 决定它们是否参与迭代。初始化后调 `post_process_centroids()`：若 `spherical` 执行 `fvec_renorm_L2`，若 `int_centroids` 对每个坐标 `roundf`。

**主循环是标准的 Lloyd 迭代。** 每轮 `index.reset()` 后 `index.add(k, centroids)`，然后 `index.search(nx, x, 1, dis, assign)` 把每个训练点分配到最近质心；编码输入按 `decode_block_size` 分块解码再搜索。随后按 assign 累加坐标、统计每个质心的计数，除回去更新质心。每轮记 `ClusteringIterationStats`，`early_stop_threshold` 可提前停。`nredo > 1` 时保留目标值最优的那一组质心与统计——**「多次重启取最好」是 k-means 抗局部最优的标准做法**。

**边界情况处理得很细。** `nx == k` 时不迭代，直接把训练集当质心复制，塞一个 `{0,0,0,1,0}` 的假统计后返回；`nx > k * max_points_per_centroid` 时 `subsample_training_set` 下采样；`nx < k * min_points_per_centroid` 只打 warning（因为少于 1 点每质心才抛异常）。`check_input_data_for_NaNs` 对 fp16/fp32 分别用 `fp16_all_finite` 与 `std::isfinite`——**输入校验按数值类型分别实现**。

**`IndexIVFFlat` 展示聚类结果怎么被 IVF 消费。** 构造函数把 `code_size` 设为 `sizeof(float) * d`、`by_residual = false`（IVFFlat 存原始向量，不存残差）。`train_ex` / `train_encoded` 都转 `train_q1_ex` / `train_q1_encoded`，后者回到 `Level1Quantizer` 的聚类调用。`add_core` 的 `coarse_idx` 参数直接来自粗量化器的 search 结果，按 `list_no % nt == rank` 把桶分给 OpenMP 线程——**「聚类决定桶号，桶号决定线程归属」**。

## 关键取舍

**源码事实：** `faiss/Clustering.cpp`（648 行）的 `train_impl` 校验 `nx >= k`、调用 `post_process_centroids()`（`spherical` 归一化 / `int_centroids` 取整），RANDOM 初始化用 `rand_perm`，种子 `actual_seed + 1 + redo * 15486557L`，主循环 `index.add(k, centroids)` + `index.search(nx, x, 1, ...)`，`nx == k` 时直接复制训练集当质心并塞假统计 `{0,0,0,1,0}`；`faiss/IndexIVFFlat.cpp`（463 行）的 `by_residual = false`，`add_core` 按 `list_no % nt == rank` 分桶给线程。

**架构推论：** 「用 Index 当分配器」让聚类算法与距离计算解耦——HNSW 聚类、IVF 聚类复用同一个 Lloyd 框架。

**架构推论：** 「nredo 取最优」用计算换质量，默认 1 说明 faiss 把速度放在前面。

**架构推论：** 「输入 NaN 检查默认开」是防御性设计，但增加一次 O(nx·d) 扫——**健壮性与训练速度的折中**。

**架构推论：** 「每轮记 stats」让聚类过程可诊断，但 faiss 只在 verbose 时打印——**数据被采集，却未必被消费**。

**而有一处主核明显更强：「训练与执行的数据分布要能被观测」。** faiss 记录 `imbalance_factor` 但调用方通常不看；主核有 `pg_statistic` 存统计信息、`ANALYZE` 更新分布直方图，planner 据此选计划——**「统计信息是执行决策的输入」而非仅供打印**。

对 agent 工程最直接的价值有五条。其一，**聚类框架要可插拔分配器**：换 Index 就换聚类行为。其二，**多次重启取最优**：抗局部最优的标准手段。其三，**边界情况显式处理**：`nx == k` 直接退化，不硬跑迭代。其四，**输入校验默认开**：NaN 早发现省调试。其五，**统计要进入决策**：agent 的聚类统计应反馈给检索策略，而不是只打印。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `faiss/Clustering.cpp` | `Clustering` | k-means 迭代框架（648 行） |
| `faiss/Clustering.cpp` | `train_impl` | 校验/初始化/迭代主循环 |
| `faiss/Clustering.cpp` | `post_process_centroids` | 归一化/取整质心 |
| `faiss/Clustering.h` | `ClusteringIterationStats` | 每轮目标/耗时/不平衡度 |
| `faiss/IndexIVFFlat.cpp` | `IndexIVFFlat` | 消费聚类结果的 IVF（463 行） |
| `faiss/IndexIVFFlat.cpp` | `by_residual` | 是否存残差开关 |

## 参考

- [faiss 源码：Clustering.cpp](https://github.com/facebookresearch/faiss/blob/main/faiss/Clustering.cpp)
- [faiss 源码：Clustering.h](https://github.com/facebookresearch/faiss/blob/main/faiss/Clustering.h)
- [faiss 源码：IndexIVFFlat.cpp](https://github.com/facebookresearch/faiss/blob/main/faiss/IndexIVFFlat.cpp)
- [PostgreSQL ANALYZE 文档](https://www.postgresql.org/docs/current/sql-analyze.html)

## 与主核 / AI 的关系

faiss 的聚类训练与主核（多模态数据库内核 `engine/db/`）在「**用一份统计/结构把数据组织起来，让后续访问更快**」这个问题上同构——主核的 `ANALYZE` 与索引构建是同一类动作。

**「质心塞进 Index 当分配器」对应主核的 `index_am.h` 访问方法表**：算法框架不知道底层怎么算距离，主核的执行器也不知道索引内部怎么组织——**都是接口驱动的算法复用**。

**「nredo 取目标最优」对应主核的 `VACUUM FULL` / `REINDEX`**：都是「重建一次得到更紧致的结构」。faiss 保留目标值最优的质心，主核重建索引页并更新系统目录。

**「imbalance_factor 统计」对应主核的 `pg_statistic` / `ANALYZE`**：faiss 记录桶不平衡度，主核记录列分布直方图——**区别在于主核的统计直接进入 planner 决策，faiss 的统计多数时候只是日志**。

**「check_input_data_for_NaNs」对应主核的 `CHECK` 约束 / `NOT NULL`：写入前校验，避免脏数据污染结构**。

**「min/max_points_per_centroid」对应主核的 `fillfactor` 与页分裂阈值**：都是控制结构密度的经验参数。

对 agent 工程最直接的价值有五条。其一，**分配器可插拔**：换距离实现就换聚类行为。其二，**多次重启取最优**：提升聚类质量。其三，**边界显式处理**：小样本直接退化。其四，**输入校验默认开**：早发现 NaN。其五，**统计进入决策**：让聚类统计反馈检索策略，而非只打印。

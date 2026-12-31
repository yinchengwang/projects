---
project: faiss
feature: clustering-kmeans
title: k-means 聚类与粗量化器训练
page_type: feature
schema_version: 2
refs:
  - path: faiss/Clustering.cpp
    symbols: [Clustering, train_impl, post_process_centroids, max_points_per_centroid]
  - path: faiss/IndexIVFFlat.cpp
    symbols: [IndexIVFFlat, by_residual, search_preassigned]
---

<figure class="wiki-viz" data-viz="faiss-b02-clustering-kmeans" data-kind="flow-chart" data-title="Faiss k-means 聚类与粗量化器训练：niter、nredo 与 Lloyd 迭代"></figure>

## 一句话职责
用「分配—更新」迭代把训练集聚成 k 个质心，既给 IVF 粗量化器切桶，也给 PQ 子空间生成码本。

## 机制是什么
**faiss 的 k-means 不是独立算法实现，而是「拿一个 Index 当分配器」的迭代框架。** `Clustering.h` 的 docstring 说得很清楚：「The clustering is based on an Index object that assigns training points to the centroids. Therefore, at each iteration the centroids are added to the index.」——**质心被塞进一个 Index，训练点通过 search 找最近质心**，于是「换分配器」就能换聚类行为（Flat 精确分配、HNSW 近似分配、PQ 码本训练）。

`ClusteringParameters` 集中了所有旋钮，注释极详细：`niter=25`、`nredo=1`（多次重跑取目标最优）、`spherical`（每轮归一化质心，用于内积聚类）、`int_centroids`（坐标取整）、`update_index`（每轮重训分配器）、`frozen_centroids`（输入质心冻结不更新）、`min_points_per_centroid=39`（少于则警告）、`max_points_per_centroid=256`（超过则下采样）、`seed=1234`、`decode_block_size=32768`、`check_input_data_for_NaNs=true`、`init_method`（RANDOM / KMEANS_PLUS_PLUS / AFK_MC2）、`afkmc2_chain_length=50`、`early_stop_threshold=0`、`use_super_kmeans=false`（SuperKMeans 变体）。**每个默认值都有工程理由**，例如 `use_faster_subsampling` 注释坦白「faster, but may pick duplicate points」。

`ClusteringIterationStats` 记录每轮的 `obj`（目标值）、`time`、`time_search`、`imbalance_factor`（桶不平衡度）、`nsplit`（分裂次数）——**聚类过程自带可观测性**。

`Clustering::train` 是薄包装，把 fp32 指针 cast 成 uint8 后转 `train_encoded` → `train_impl`；`train_ex` 支持 Float16（原生 fp16 聚类，不经过 codec）。`train_impl` 做所有校验：`nx >= k`（否则抛 `"Number of training points ... should be at least as large as number of clusters"`）、codec 维度匹配、index 维度匹配、`decode_block_size > 0`，以及输入 NaN/Inf 检查——**「NaN 检查默认是用户责任，但这里替你查」**，注释写「may spare us some hard-to-debug reports」。

### 为什么用 Index 当分配器

聚类本身不关心距离怎么算：只要有一个能回答「最近质心是谁」的对象。把质心放进 Index，训练点的一次 search 就是一次分配 —— 换成 HNSW 或 PQ 只是换分配器。

## 怎么实现的
**`train_impl` 的 Centroid 初始化有两条路径。** RANDOM 快路径用 `rand_perm` 打乱索引后直接 `decode_rows` 取训练点当质心；否则 `ClusteringInitialization initializer` 按 `KMEANS_PLUS_PLUS` / `AFK_MC2` 初始化，种子是 `actual_seed + 1 + redo * 15486557L`——**每次 redo 用不同种子保证多样性**。若输入已提供部分质心，`k_to_init = k - n_input_centroids` 只初始化差额，`frozen_centroids` 决定它们是否参与迭代。初始化后调 `post_process_centroids()`：若 `spherical` 执行 `fvec_renorm_L2`，若 `int_centroids` 对每个坐标 `roundf`。

**主循环是标准的 Lloyd 迭代。** 每轮 `index.reset()` 后 `index.add(k, centroids)`，然后 `index.search(nx, x, 1, dis, assign)` 把每个训练点分配到最近质心；编码输入按 `decode_block_size` 分块解码再搜索。随后按 assign 累加坐标、统计每个质心的计数，除回去更新质心。每轮记 `ClusteringIterationStats`，`early_stop_threshold` 可提前停。`nredo > 1` 时保留目标值最优的那一组质心与统计——**「多次重启取最好」是 k-means 抗局部最优的标准做法**。

**边界情况处理得很细。** `nx == k` 时不迭代，直接把训练集当质心复制，塞一个 `{0,0,0,1,0}` 的假统计后返回；`nx > k * max_points_per_centroid` 时 `subsample_training_set` 下采样；`nx < k * min_points_per_centroid` 只打 warning（因为少于 1 点每质心才抛异常）。`check_input_data_for_NaNs` 对 fp16/fp32 分别用 `fp16_all_finite` 与 `std::isfinite`——**输入校验按数值类型分别实现**。

**`IndexIVFFlat` 展示聚类结果怎么被 IVF 消费。** 构造函数把 `code_size` 设为 `sizeof(float) * d`、`by_residual = false`（IVFFlat 存原始向量，不存残差）。`train_ex` / `train_encoded` 都转 `train_q1_ex` / `train_q1_encoded`，后者回到 `Level1Quantizer` 的聚类调用。`add_core` 的 `coarse_idx` 参数直接来自粗量化器的 search 结果，按 `list_no % nt == rank` 把桶分给 OpenMP 线程——**「聚类决定桶号，桶号决定线程归属」**。

### Lloyd 的三步

assign（按 assign 数列）、update（按分配重算质心）、check（目标值变化）—— 三步循环，直到 niter 次或 early_stop 触发。

### train_ex 的 fp16

train_ex 原生支持 Float16：不用经过 codec，直接以半精度输入训练 —— 省一半内存与带宽。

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

## 先讲个场景
### 场景一：给 IVF 训练质心

一百万条向量要切成 1024 个桶 —— 跑一次 k-means 得到 1024 个质心，塞进 Level1Quantizer 当粗量化器，add 时每个向量按最近质心落桶。

### 场景二：换一个分配器

不想每次训练都精确算距离：把质心放进 HNSW 索引当分配器 —— 训练点用近似最近邻分配，聚类跑得更快，代价是分配有误差。

### 场景三：重启几次取最好的

nredo 设成 4 → 同一批数据用不同种子跑四遍，保留目标值（obj）最优的那组质心 —— k-means 抗局部最优的标准做法。

### 场景四：样本太多先下采样

nx 超过 k 乘 max_points_per_centroid（256）时先 subsample_training_set 下采样 —— 训练代价不随数据量线性涨。

### 场景五：球面聚类

内积聚类的场合（语义向量）设 spherical=true：每轮把质心归一化到单位球面 —— 此时距离语义与角度一致。

### 场景六：Change 一批质心不动

frozen_centroids 为真时，输入的质心只当固定锚点不参与更新 —— 想让某些质心稳定住（比如预置的锚点簇）时用。

### 场景七：编码输入怎么分配

输入是编码的（如 PQ 码）：分配前按 decode_block_size 分块解码再搜索，块大小 32768 —— 内存换吞吐。

## 数据结构长什么样
### ClusteringParameters 的旋钮

niter=25（迭代轮数）、nredo=1（重跑次数）、spherical（质心归一化）、int_centroids（坐标取整）、update_index（每轮重训分配器）、frozen_centroids（输入质心冻结）。

### 点数与初始化

min_points_per_centroid=39（少于则警告）、max_points_per_centroid=256（超过则下采样）、seed=1234、init_method（RANDOM / KMEANS_PLUS_PLUS / AFK_MC2）、afkmc2_chain_length=50。

### 其它参数

decode_block_size=32768（编码输入分块解码的块大小）、check_input_data_for_NaNs=true、early_stop_threshold=0（早停阈值）、use_super_kmeans（SuperKMeans 变体）、use_faster_subsampling。

### ClusteringIterationStats

每轮五个字段：obj（目标值，即总平方距离）、time（本轮耗时）、time_search（其中搜索耗时）、imbalance_factor（桶不平衡度）、nsplit（分裂次数）—— 聚类过程自带可观测性。

### Clustering 的成员

ClusteringIterationStats 数组 iterations（每轮一条）、int niter / nredo、d（维度）、k、centroids（k 乘 d 的质心矩阵）、cp（参数）、use_faster_subsampling。

### 质心矩阵的形状

centroids 是 float 数组，形状 k 乘 d —— 第 i 个质心的第 j 维在 centroids[i*d + j]。训练结束时它就是最终结果，训练中间每轮被覆盖。

### assign 与 dis 两个输出

index.search 把每个训练点的最近质心编号写进 assign（长度 nx 的 idx_t 数组），距离写进 dis —— 累加坐标时要的是 assign，早停看的是目标值。

### InputCentroids 与 k_to_init

输入可带部分质心：k_to_init = k - n_input_centroids 只初始化差额；frozen_centroids 为真时这些输入质心不参与更新。

### IndexIVFFlat 消费聚类结果

构造函数把 code_size 设为 sizeof(float) 乘 d、by_residual 设为 false（IVFFlat 存原始向量不存残差）；add_core 的 coarse_idx 来自粗量化器的 search 结果。

### d 与 k 的定义域

d 是向量维度（必须与分配器索引的 d 一致），k 是质心个数（必须不小于 1、不大于 nx）。两者在 train_impl 开头校验。

### iterations 数组的用途

iterations 每轮一条 stats —— verbose 打开时逐轮打印；nredo 比较时也用它挑出最好的一组。

### 初始化枚举

Clustering::init_method：RANDOM（快，但可能重复）、KMEANS_PLUS_PLUS（分散取样）、AFK_MC2（近似快速 k-means++）—— 三种初始化质量与代价不同。

### centroid 的目标值

obj 是总平方距离（各训练点到其质心的距离平方和）—— nredo 的比较就是按它挑最小的那组。

### decode_block_size 的默认

32768 —— 编码输入在分配前按这个块大小解码，既省内存又保持吞吐。

### 质心编号的意义

质心编号（0 到 k-1）就是桶号：IVF 里向量被分到哪个桶，取决于它最近的质心编号。聚类产出质心，也产出了桶的编号体系。

### 分配器索引的约束

分配器必须已训练（is_trained 为真）且维度为 d、能返回 1 近邻 —— 训练前的索引 add 会抛异常；这一点在 train_impl 的校验里。

### 空桶与 nsplit

某个桶一个点都没分到时会记一次 nsplit（分裂），并在 EMA 里统计 —— 应对空桶是聚类难说的地方。

### obj 的计算

每轮统计 obj：每个训练点到其 assign 质心的距离平方累加 —— 与 search 得到的 dis 是同一件事，但由主循环重新累加。

## 一次操作里数据怎么变
### 一次 train 的入口链

Clustering::train 把 fp32 指针 cast 成 uint8 后转 train_encoded 再到 train_impl；train_ex 支持 Float16（原生 fp16 聚类，不经过 codec）。

### 一次校验

train_impl 做校验：nx >= k（否则抛 Number of training points should be at least as large as number of clusters）、codec 维度匹配、index 维度匹配、decode_block_size > 0，以及输入 NaN / Inf 检查。

### 一次初始化

RANDOM 快路径用 rand_perm 打乱索引后 decode_rows 取训练点当质心；否则用 initializer 按 KMEANS_PLUS_PLUS 或 AFK_MC2 初始化，种子是 actual_seed + 1 + redo 乘 15486557。

### 一次 post_process_centroids

spherical 用 fvec_renorm_L2 归一化，int_centroids 对每个坐标 roundf —— 初始化后调一次，每轮更新后也可能调。

### 一次主循环的迭代

① index.reset() 清掉旧质心；② index.add(k, centroids) 塞入新质心；③ index.search(nx, x, 1, dis, assign) 分配；④ 按 assign 累加坐标与计数；⑤ 除以计数更新质心；⑥ 记一条 stats。

### 一次早停

early_stop_threshold 大于 0 时，若目标值相对变化小于阈值就提前结束迭代 —— 默认 0 表示不早停。

### 一次 nredo 的比较

每个 redo 跑完整训练后比较 obj：更好的那组的质心与统计覆盖上一组的 —— 最终留下的是目标值最低的一次。

### 一次 redo 循环

for redo in nredo：初始化质心 → Lloyd 迭代 → 得到 obj；若 obj 比已记录的好就保存 centroids 与 stats —— 循环结束后留下最优。

### 一次 frozen_centroids 的处理

输入质心冻结：k_to_init 只初始化其余差额，迭代里更新时跳过被冻结的质心坐标 —— 它们始终是输入时的值。

### 一次 NaN 检查的开销

check_input_data_for_NaNs 对 fp16 与 fp32 各扫一遍（fp16_all_finite 与 std::isfinite）—— 一次 O(nx 乘 d) 的遍历。

### 一次 subsample_training_set

下采样时从 nx 个点里随机抽 k 乘 max_points_per_centroid 个，返回子集索引 —— 训练点数因此与 k 挂钩。

### 一次 centers 更新

每轮结束按 assign 把坐标累加进 x（一个 k 乘 d 的临时数组），用 counts 数组除以计数得到新质心 —— 拉普拉斯平滑式地处理空桶。

### 一次 spherical 归一化

spherical 为真时更新后的质心做 fvec_renorm_L2 —— 归一化后质心都在单位球面，聚类就成了角度聚类。

### 一次 int_centroids 取整

int_centroids 为真时每个质心坐标 roundf 成整数 —— 代码本可以存成整数紧凑格式。

### 一次 update_index

update_index 为真时每轮重新训练分配器（比如质心换位置后重建 HNSW）—— 训练质量与训练速度之间的另一个开关。

### 一次 search 的 dis

search 返回的距离就是每个训练点到其最近质心的距离平方 —— 它既用于 obj 统计，也用于早停比较。

## 边界与常见误解
- 「k-means 一定收敛到全局最优」：Lloyd 迭代只保证局部最优；faiss 的 nredo 与不同初始化正是为了缓解 —— 默认 nredo=1，省了计算但质量看运气。
- 「nx == k 也能训」：不会迭代，直接把训练集当质心，塞一个假统计 {0,0,0,1,0} 后返回。
- 「样本少于 k 也能跑」：train_impl 直接抛 Number of training points should be at least as large as number of clusters。
- 「甩给 k-means 就行，NaN 不用管」：check_input_data_for_NaNs 默认开着，NaN 会在训练前被发现；要速度可以关，但后果是「hard-to-debug」。
- 「fast subsampling 随便用」：use_faster_subsampling 更快，但注释坦白 may pick duplicate points —— 重复样本会让某些质心退化。
- 「imbalance_factor 只是一条指标」：桶极不均衡时某些桶没有点，训练时会出现空质心；faiss 让 nsplit 记下分裂次数。
- 「spherical 只影响距离」：它每轮归一化质心，会把聚类语义变成角度聚类 —— 不设它就别指望内积语义。

- assign 数组每个训练点一个质心编号 —— 调用方拿它做什么是另一回事；faiss 只把它当中间量，不返回。
- 种子只在 redo 之间变：同一次 redo 的初始化种子固定，所以重跑同样的参数结果一致（可复现）。

- 内存：centroids 是 k 乘 d 的 float，assign 是 nx 个 idx_t —— 数据量很大时，assign 与 dis 数组本身也要驻留内存。

- 分配器的 index 会累积：每轮 server 都先 reset 再 add，否则上一轮质心还留在里面。
- k 为 0 不合法：质心个数为 0 直接报错，训练前先检查。

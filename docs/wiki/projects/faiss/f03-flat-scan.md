---
project: faiss
feature: flat-scan
title: IndexFlat 全扫描：精确距离与线性代价
page_type: feature
schema_version: 2
refs:
  - path: faiss/IndexFlat.cpp
    symbols: [IndexFlat, search, search_ex, range_search, compute_distance_subset, get_FlatCodesDistanceComputer, reconstruct, FlatL2Dis, FlatIPDis, FlatL2WithNormsDis]
  - path: faiss/IndexFlat.h
    symbols: [IndexFlat, IndexFlatCodes, IndexFlatIP, IndexFlatL2, IndexFlat1D, get_xb, cached_l2norms]
  - path: faiss/IndexFlatCodes.cpp
    symbols: [IndexFlatCodes, add, reset, sa_encode, sa_decode]
  - path: faiss/utils/distances.cpp
    symbols: [knn_L2sqr, knn_inner_product, knn_db_parallel_impl, knn_L2sqr_by_idx, knn_inner_products_by_idx, should_use_db_parallel]
  - path: faiss/utils/Heap.h
    symbols: [heap_heapify, heap_replace_top, CMax, CMin, float_maxheap_array_t, float_minheap_array_t]
  - path: faiss/utils/ordered_key_value.h
    symbols: [CMax, CMin, is_max]
---

# IndexFlat 全扫描：精确距离与线性代价

## 先讲个场景

你写了一个小工具，要在三千条向量里找最相似的十条。你不想训练、不想调参、不想理解什么是 IVF 或 PQ，只想要一个「绝对正确」的答案。于是你构造 `IndexFlatL2(128)`，`add` 进三千条向量，然后 `search(1, q, 10, D, I)`——拿回来的 `I` 是真的前十个最近邻，`D` 是精确的平方欧氏距离，一条不多一条不少。

第二天数据量涨到三百万。同样的代码还在跑，但一次查询从毫秒级变成秒级。你换成 IVF 之后快了两百倍，可召回从 1.0 掉到 0.93。这时候你才意识到，昨天那份「绝对正确」的代价是什么：**每一次查询都把库里每一条向量从头到尾算一遍**，没有任何索引结构帮你跳过任何一条。三千条时这是免费的，三百万条时它成了瓶颈。

更微妙的是你后来发现的两件事。第一，同一个 `IndexFlat` 只要把构造时的 `metric` 换成 `METRIC_INNER_PRODUCT`，搜索就走另一条堆路径——L2 用最大堆守住「最远的那条」，内积用最小堆守住「最近的那条」，代码里因此要对同一批结果做两种方向的比较。第二，如果你用的是 `IndexFlatL2`，它内部还藏了一份 `cached_l2norms` 缓存；只要调用 `sync_l2norms()`，距离计算就从「逐维求差平方」变成「查范数 + 一次点积」，结果相同，但耗时结构完全不同。

这一页讲的就是这条「没有任何结构」的索引里到底有什么：原始向量怎么连续存放、一次查询怎么逐条算距离并维护 Top-K、为什么它既是所有近似索引的正确性基准，又注定无法支撑大库。

## 一句话职责

`IndexFlat` 是 faiss 里唯一不压缩、不分区、不建图的索引：它把每条向量原样（每个 float 四个字节）连续存进 `codes`，查询时把全库 `ntotal` 条逐一与查询向量算距离，用最大堆（L2）或最小堆（内积）维护 Top-K，因此召回恒为 1 而耗时正比于 `ntotal × d`；它同时是所有近似索引的正确性基准与调参对照的基线。

把这三件事拆开看更清楚：**存储**是一块 `ntotal * 4d` 字节的连续缓冲，向量逐行平铺、不做任何变换；**计算**是对每条库向量逐维求差平方或点积，没有任何结构帮你跳过任何一条；**选择**是一个大小为 k 的堆，堆顶始终保存「当前最差候选」，新向量更优时才替换。三条性质互相支撑：正因为存储无损，距离才算得精确；正因为没有结构可跳，遍历才覆盖全库；正因为遍历完整，堆里的 k 条才是全局最优。

一句话还漏了它的定位：Flat 不是「简陋的索引」，而是「故意不做优化的索引」。省略训练、省略压缩、省略分区，换来的是行为可预测——结果不依赖随机种子、不依赖 `nprobe` 或 `efSearch` 这类预算旋钮、不依赖训练集分布。任何近似索引上线前都应该先在同样数据上跑一遍 Flat，把它的输出当作 ground truth；否则你连召回损失有多少都说不清。这一页沿着「存储—计算—选择」这条链逐层展开。

<figure class="wiki-viz" data-viz="faiss-flat-layout" data-kind="struct-layout" data-title="IndexFlat 的 codes 连续数组布局：code_size = 4×d，第 i 条向量的起点就是 i×code_size"></figure>

## 机制是什么

### 「没有索引结构」本身就是一种结构

faiss 把 `IndexFlat` 定义为「stores the full vectors and performs exhaustive search」——存储完整向量并执行穷尽搜索。这句话的两个半句缺一不可：完整存储保证可以无损重建，穷尽搜索保证结果精确。它继承自 `IndexFlatCodes`，而 `IndexFlatCodes` 只有一个额外字段 `code_size` 和一个 `MaybeOwnedVector<uint8_t> codes`。没有质心表、没有倒排链、没有邻居表、没有量化码本——整个索引的状态就是「一块字节缓冲 + 一个计数」。

`IndexFlat` 的构造函数只有一句话：`IndexFlatCodes(sizeof(float) * d_, d_, metric)`。它把 `code_size` 定成 `sizeof(float) * d`，于是「码」恰好等于原始向量本身。这个等式是整页所有性质的源头：编码是恒等映射，所以不需要训练（`is_trained` 保持基类初值 `true`）；存储无损，所以 `reconstruct` 只是一次 `memcpy`；没有可跳过的数据结构，所以查询只能全扫。

### 精确的代价是线性的

一次 `search(n, x, k, D, I)` 的算术量是 `n × ntotal × d` 次乘加。对每条数据库向量，L2 路径算 `fvec_L2sqr`、内积路径算 `fvec_inner_product`，两者都是 d 维逐元素运算。没有剪枝、没有 early exit、没有近似上界——即使某条向量前 10 维已经明显不可能进 Top-K，循环也不会提前停。

这带来一条极其干净的取舍曲线：**召回率恒为 1，耗时随库大小线性增长**。三千条时线性项小到感觉不到；三百万条时它是纯负担。faiss 把 `IndexFlat` 保留下来不是因为它在大规模上可用，而是因为它定义了「正确答案」——调 IVF 的 `nprobe`、PQ 的 `M`、HNSW 的 `efSearch` 时，需要拿一个不会出错的基准去量召回损失。

### 两种度量、两个方向的堆

`IndexFlat::search` 的分支结构是全页最关键的一段。它先取 `IDSelector* sel = params ? params->sel : nullptr`，再 `FAISS_THROW_IF_NOT(k > 0)`，然后按 `metric_type` 分三路：

- `METRIC_INNER_PRODUCT`：构造 `float_minheap_array_t res`，调 `knn_inner_product`。
- `METRIC_L2`：构造 `float_maxheap_array_t res`，调 `knn_L2sqr`。
- 其余度量：调 `knn_extra_metrics`，由 `extra_distances` 模块处理 L1、Linf、Lp、Canberra 等。

为什么要两种堆？因为「最好」的方向相反。L2 距离越小越好，于是维护一个大小为 k 的最大堆：堆顶是当前 k 个候选里**最差（最远）**的那条；新向量只有比堆顶更近才替换它。内积越大越好，于是维护最小堆：堆顶是当前 k 个候选里最差（最小）的那条。两种情况下堆顶都是「当前最差」，判定逻辑统一成 `C::cmp(thresh, dis)`，只是比较器 `CMax` 与 `CMin` 的方向相反。`faiss/utils/ordered_key_value.h` 里 `CMin::is_max = false`、`CMax::is_max = true`，这个布尔后来在并行路径里决定用哪种公式算距离。

### 存储与 id：没有单独的 id 数组

这里必须纠正一个常见想象：`IndexFlat` 里**没有**一个独立的 ids 数组。它只有 `codes` 一块缓冲。查询结果 `labels` 里的值就是扫描时的行号 `j`——第 j 条入库向量对应 label j。所谓「id 默认就是行号」不是配置出来的，而是「压根没存 id，只能把下标当 id 返回」。

需要外部业务 id 时，faiss 的做法是在外面套一层 `IndexIDMap` / `IndexIDMap2`：内层照旧返回行号，外层把行号翻译成业务 id。这一分工解释了为什么 `IndexFlat` 的 `add_with_ids` 走的是基类默认实现（抛异常）——它根本没有地方存那些 id。

<figure class="wiki-viz" data-viz="faiss-flat-scan" data-kind="array-segments" data-title="一次查询逐行推进的扫描过程：每算完一条与堆顶比较，堆顶始终是当前最差的候选"></figure>

## 数据结构长什么样

### `IndexFlatCodes` 的两个字段

```cpp
struct IndexFlatCodes : Index {
    size_t code_size;
    MaybeOwnedVector<uint8_t> codes;
};
```

`code_size` 是每个码的字节数，对 `IndexFlat` 恒等于 `4 * d`。`codes` 的长度是 `ntotal * code_size`，第 i 条向量的起点是 `codes.data() + i * code_size`，可以强转成 `float*` 直接读——`get_xb()` 就是干这件事：`return (float*)codes.data()`。

`MaybeOwnedVector` 而不是裸指针，是为了支持 mmap：反序列化时可以让 `codes` 指向映射进内存的磁盘页而不复制。代价是 `reset()` 在 mmap 视图上不能直接 `clear()`——这也是 f01 讲过的生命周期约束在 Flat 家族的具体体现。

### 入库就是一次 memcpy

`IndexFlatCodes::add` 的三步：

```cpp
codes.resize((ntotal + n) * code_size);
sa_encode(n, x, codes.data() + (ntotal * code_size));
ntotal += n;
```

`IndexFlat::sa_encode` 的实现只有一行 `memcpy(bytes, x, sizeof(float) * d * n)`；`sa_decode` 是对称的 `memcpy`。`reconstruct(key, recons)` 先 `FAISS_THROW_IF_NOT(key >= 0 && key < ntotal)`，再 `memcpy(recons, &(codes[key * code_size]), code_size)`。整条路径没有任何算术变换——这就是「无损」的字面含义。

`reset()` 把 `codes` 清掉并把 `ntotal` 归零，**不触碰 `is_trained`**。对 Flat 来说这无所谓（本来就不需要训练），但它意味着 reset 后直接 add 是合法的。

### 堆与结果容器

`faiss/impl/ResultHandler.h` 定义了两个轻量结构：`float_maxheap_array_t { size_t nh, k; idx_t* ids; float* val; }` 与 `float_minheap_array_t`。它们本身不持有内存，只是把调用方传进来的 `distances`、`labels` 指针加上尺寸信息打包，交给 `knn_L2sqr` / `knn_inner_product`。

堆操作在 `faiss/utils/Heap.h`：`heap_heapify(k, val, ids)` 把初始 k 条结果整理成堆；`heap_replace_top(k, val, ids, dis, j)` 在 `C::cmp(thresh, dis)` 为真时把堆顶换掉并下沉。两者都用「1-based 索引」技巧（`bh_val--` 之后从 1 开始），让父子节点关系变成 `i << 1` 与 `(i << 1) + 1`。比较器带 id 次级排序：距离相同时按 id 比，保证结果确定性。

### `knn_*` 的四个分派层

`faiss/utils/distances.cpp` 里的 `knn_L2sqr` 与 `knn_inner_product` 不是直接双层循环，而是按选择器和规模分四层：

1. **IDSelectorRange**：把 `[imin, imax)` 区间切出来，`y += d * imin`、`ny = imax - imin`，然后把 `sel` 置空；算完后把结果 id 统一加回 `imin`。
2. **IDSelectorArray**：转到 `knn_L2sqr_by_idx` / `knn_inner_products_by_idx`，只遍历指定下标，`minheap_replace_top` / `maxheap_replace_top` 更新。
3. **数据库并行**：`should_use_db_parallel(nx, ny, k, sel)` 为真时走 `knn_db_parallel_impl<CMax>`（L2）或 `<CMin>`（内积）。
4. **默认路径**：`dispatch_knn_ResultHandler` 按度量与选择器选具体的 handler 逐条算。

第 3 条尤其值得注意：`knn_db_parallel_impl` 把数据库按线程切成 `nt` 段，每个线程维护自己的 `nt × nx × k` 份局部堆，用 BLAS 的 `sgemm_` 一次算一批内积，最后再归并。对 L2（`C::is_max` 为真）它先算好 `x_norms` 和 `y_norms`，再用 `x_norms[i] + y_norms[global_j] - 2 * ip` 得到平方距离，并把负值钳到 0；对内积直接用 `ip`。同一段循环，靠 `if constexpr (C::is_max)` 在编译期分化成两套公式。

### `IndexFlatL2` 的范数缓存

`IndexFlatL2` 比 `IndexFlat` 多一个 `std::vector<float> cached_l2norms`。`sync_l2norms()` 用 `fvec_norms_L2sqr` 一次性算出所有库向量的平方范数；`clear_l2norms()` 清空并 `shrink_to_fit()`。`get_FlatCodesDistanceComputer()` 在缓存非空时返回 `FlatL2WithNormsDis`，它的 `operator()` 用 `query_l2norm + l2norms[i] - 2 * dp0` 算距离，并用 `prefetch_L2` 预取范数。

这条路径把「d 次减法 + d 次乘法」换成「一次点积 + 三次标量运算」，数值上与直接 L2 等价（浮点舍入略有差异）。代价是缓存本身占 `ntotal` 个 float，且 `add` 之后缓存不会自动更新——必须重新 `sync_l2norms()`。这是一个显式优化开关，不是默认行为。

### `IndexFlatIP` 与两个特殊变体

`IndexFlatIP` 只是 `IndexFlat(d, METRIC_INNER_PRODUCT)` 的薄封装；`IndexFlatL2` 是 `IndexFlat(d, METRIC_L2)` 加范数缓存。真正特殊的是 `IndexFlat1D`：它维护 `perm`（按值排序的下标数组），`update_permutation()` 用 `fvec_argsort` 排序，查询走二分查找再向两侧扩展 k 个邻居——**这已经不是全扫描**，而是 1D 专属的有序结构。它的头文件明确警告：`search` 返回的 `distances` 是 L1 而不是 L2。这是 full-scan 家族里唯一一个不扫全库的例外。

<figure class="wiki-viz" data-viz="faiss-flat-cost" data-kind="curve-plot" data-title="库大小增长时全扫描耗时线性上升而召回恒定为一：小库用 Flat、大库换近似索引"></figure>

## 怎么实现的

### 第一步：构造期把维度写进码长

`IndexFlat::IndexFlat(idx_t d_, MetricType metric)` 的初始化列表是 `IndexFlatCodes(sizeof(float) * d_, d_, metric)`。这一行同时确定三件事：`code_size = 4d`、向量维度 `d`（由基类 `Index` 保存）、度量 `metric`。之后 `d` 不可变，`code_size` 也不可变——想换维度只能重建索引。

`is_trained` 保持基类构造的 `true`。这不需要任何声明：Flat 的编码是 memcpy，没有可学参数。f01 讲过「默认 true 表示默认不需要训练」，Flat 正是这条默认值的受益者。

### 第二步：add 追加到连续尾部

`IndexFlatCodes::add` 先 `codes.resize((ntotal + n) * code_size)`，再 `sa_encode` 写到 `codes.data() + ntotal * code_size`，最后 `ntotal += n`。连续缓冲扩容时已有码的位置不变，新码紧接尾部。`IndexFlat::sa_encode` 的 memcpy 不做任何转换，所以浮点位模式原样落盘——这也是 `get_xb()` 能把 `uint8_t*` 直接强转 `float*` 读的原因。

`add_sa_codes` 是一条旁路：它接收已编码的字节直接 memcpy 进缓冲，跳过 `sa_encode`。对 Flat 来说这条路径与普通 `add` 等价，因为码就是原始向量；对 PQ/SQ 那条路径才有意义。

### 第三步：search 入口只做两件事

`IndexFlat::search` 开头是 `IDSelector* sel = params ? params->sel : nullptr` 与 `FAISS_THROW_IF_NOT(k > 0)`。注意它**不检查维度**——传进来的 `x` 必须是 `n * d` 个 float，传错长度就是越界读，没有任何拦截。它也不检查 `k <= ntotal`；`k` 大于库大小时结果用 `-1` / `inf` 填满（由后续 handler 处理）。

`params` 的唯一用途是取 `sel`。`IndexFlat1D` 更进一步，直接 `FAISS_THROW_IF_MSG(params, "search params not supported for this index")` 拒绝任何参数对象。对普通 Flat，选择器的语义是「只在这批 id 里找最近邻」，由 `knn_*` 里的 `IDSelectorRange` / `IDSelectorArray` 分支实现。

### 第四步：L2 路径建最大堆，内积路径建最小堆

L2 分支构造 `float_maxheap_array_t res = {n, k, labels, distances}`，调 `knn_L2sqr(x, get_xb(), d, n, ntotal, &res, nullptr, sel)`。这里 `get_xb()` 给出完整库向量，`nullptr` 是 `y_norm2`（没传预计算范数），`sel` 是选择器。

内积分支持 `float_minheap_array_t res`，调 `knn_inner_product(x, get_xb(), d, n, ntotal, &res, sel)`。两个重载都只做一件事：校验 `res->nh == nx`，然后把堆结构拆成裸指针传给主函数。

`knn_L2sqr` 主函数在处理完选择器后进入默认路径 `dispatch_knn_ResultHandler(..., METRIC_L2, sel, r, x, y, d, nx, ny, y_norm2)`。`Run_search_L2sqr` 内部对每条 `(query, database)` 对算距离，并用 `C = CMax` 的堆比较器决定是否替换堆顶。内积路径的 `Run_search_inner_product` 同样但用 `CMin`。

### 第五步：堆顶是「当前最差」，替换条件统一

`heap_replace_top<C>(k, bh_val, bh_ids, dis, global_j)` 的核心判断是 `C::cmp(thresh, dis)`，其中 `thresh = heap_dis[0]` 是当前堆顶。对 `CMax`，`cmp(a, b)` 等价于 `a > b`——只有当新距离**大于**当前最差距离时才替换？这里要小心方向：`CMax` 的最大堆把最大值放在根，作为「最差候选」，所以 `cmp(thresh, dis)` 为真表示 `thresh > dis`，即新距离更小、更优，应当替换。对 `CMin`，最小堆根是最小值，`cmp(thresh, dis)` 为真表示 `thresh < dis`，新内积更大、更优。两种情况下条件都精确表达「新候选比当前最差更好」。

替换后调用下沉逻辑把新元素放到正确位置，并更新 `thresh = heap_dis[0]`。这就是为什么堆大小必须至少为 k：扫完 `ntotal` 条之后，堆里恰好是全局最优的 k 条——**全遍历 + 正确比较器 = 精确 Top-K**，没有任何近似空间。

### 第六步：并行路径把全扫描切成若干段

当 `should_use_db_parallel(nx, ny, k, sel)` 判定为真（要求无选择器、线程数大于 1、`ny` 足够大、`nx >= nt` 且估算内存不超 256MB），`knn_db_parallel_impl` 接手。它把 `ny` 按线程均分，每个线程负责一段连续数据库向量，各自维护 `nx × k` 个局部堆，用 `sgemm_` 按 `bs_y` 大小的块算内积矩阵。

L2 线程还要额外算本段的 `y_norms`，再用 `x_norms[i] + y_norms[j] - 2*ip` 还原平方距离并钳负。这里有个容易误读的细节：注释写 `C::is_max corresponds to L2 (CMax), not IP (CMin)`——比较器的「max」指的是堆的方向，不是距离越大越好。所有线程跑完后，再按查询并行把 `nt` 份局部堆归并进最终输出。

这条路径没有改变「每条向量都被算到」这个事实，只是把工作分给多线程。所以线性复杂度不变，常数变小。

### 第七步：其余两条搜索入口

`search_ex` 是 Float16 查询的快路径：只有 `numeric_type == NumericType::Float16` 且度量是 L2 或内积时才走 `knn_L2sqr_fp16` / `knn_inner_product_fp16`；其他情况回落到 `Index::search_ex` 的通用实现（把 fp16 展开成 fp32 再调 `search`）。

`range_search` 不维护 Top-K，而是把所有满足 `distance <= radius`（或内积 `>= radius`）的结果写进 `RangeSearchResult`。L2 与内积各走 `range_search_L2sqr` / `range_search_inner_product`，其余度量回落到 `IndexFlatCodes::range_search`（逐条解码后算距离）。这条路径同样是全扫，只是筛选条件从「前 k 条」变成「阈值内全部」。

`compute_distance_subset` 则是「只算指定下标」：`fvec_L2sqr_by_idx` 或 `fvec_inner_products_by_idx` 按 `labels` 数组逐条算，不做堆维护。IVF 的 refine 阶段会用类似模式。

### 第八步：距离计算机的抽象层

`get_FlatCodesDistanceComputer()` 返回一个 `FlatCodesDistanceComputer`，供 IVF 等上层索引复用 Flat 的距离核。L2 返回 `FlatL2Dis<SL>`，内积返回 `FlatIPDis<SL>`，其余度量返回 `get_extra_distance_computer(...)`。`SL` 是 SIMD 级别模板参数，由 `with_simd_level_with_sve` 在运行时分派到当前 CPU 支持的最宽实现。

`FlatL2Dis` 提供 `distance_to_code`、四路批量 `distances_batch_4`（内部调 `fvec_L2sqr_batch_4`）、`symmetric_dis`（库内两条向量之间的距离）以及 `partial_dot_product`（用于残差计算）。同一族里的 `FlatL2WithNormsDis` 覆写 `operator()` 用范数缓存加速。把距离计算抽成对象，是 faiss 让 IVF 复用 Flat 编码器的关键接口——但那是 f01 / 倒排页的话题，这里只需知道 Flat 本身也通过它工作。

### 第九步：一维特例证明「全扫描」不是教条

`IndexFlat1D` 用 `perm` 排序 + 二分查找把 O(n) 降到 O(log n)，然后向两侧扩展取 k 个邻居。它的存在说明 faiss 并不迷信全扫描：当数据结构明确（一维）且可以廉价排序时，它会用有序结构替代穷举。但代价也写在头文件里——返回的距离是 L1 不是 L2；并且 `perm` 必须在首次查询前通过 `update_permutation()` 建好，否则 `search` 抛 `Call update_permutation before search`。`continuous_update = true` 时每次 `add` 自动重建。

## 一次操作里数据怎么变

跟踪 `d = 4`、`IndexFlatL2`、`ntotal = 0` → 3 条向量入库 → 一次 `k = 2` 查询，只看 `codes`、`ntotal`、`D`、`I`。

| 步 | 动作 | `codes`（ floats ） | `ntotal` | 堆顶（最差候选） | 输出 |
|---|---|---|---|---|---|
| 0 | 构造 | 空 | 0 | — | — |
| 1 | `add(2, x)` | `[a0 a1 a2 a3] [b0..b3]` | 2 | — | — |
| 2 | `add(1, z)` | 追加 `[z0..z3]` | 3 | — | — |
| 3 | 查询，`heap_heapify` 取前两条 | 不变 | 3 | 两条中较远者 | `D=[da,db]` |
| 4 | 扫第 3 条，比堆顶更近 | 不变 | 3 | 换成第 3 条 | `D` 更新 |
| 5 | 扫描结束 | 不变 | 3 | 稳定的最差候选 | `I` 为最终前二 id |

第 0 步到第 2 步的 `codes` 是纯追加，没有任何重排。第 3 步的 `heap_heapify` 把「前 k 条」整理成堆——注意它假设 `ntotal >= k`；不足时由 handler 用 `-1` / `inf` 补齐。第 4 步是唯一会改写输出的地方：只有当新距离小于堆顶（`CMax::cmp(thresh, dis)` 为真）才替换。第 5 步之后堆内就是全局前二——**遍历完 + 每次都正确比较**，这是精确性的全部来源。

### 一次查询的算术账

`n = 1`、`ntotal = 3_000_000`、`d = 128`、`k = 10`：

| 项 | 值 | 说明 |
|---|---|---|
| 距离计算次数 | 3,000,000 | 每条库向量算一次，无法跳过 |
| 每距离乘加次数 | 128 | `fvec_L2sqr` 逐维 |
| 堆比较次数 | 3,000,000 | 每条算完都比较一次堆顶 |
| 实际堆替换次数 | ≤ 3,000,000 | 只有更优时才替换，通常远小于 |
| 输出大小 | 10 × 2 | 10 个距离 + 10 个 id |

这张账解释了为什么线性项无法被算法优化掉：唯一能减少的是常数（SIMD、BLAS 块、多线程），不能减少的是 `ntotal` 这个因子。要从 O(n) 降下来必须引入结构——那正是 IVF、HNSW 等近似索引的出发点。把所有并行与向量化手段叠加，最多把每条距离的几个纳秒压到更短，三百万条仍然要算三百万次；这条下限由问题本身决定，不由实现质量决定。

堆的替换次数则是另一幅图景：只有当前候选优于堆顶才触发写入，前若干条往往频繁替换，扫过足够多条目后绝大多数都被拒绝。所以堆操作的常数开销远小于距离计算——真正昂贵的始终是那 `ntotal × d` 次乘加。这也是为什么 faiss 把优化重点放在 `fvec_L2sqr` 的 SIMD 实现和 BLAS 批量上，而不是去优化堆结构。

### 换度量时哪些数会变

| 改动 | `codes` | 堆类型 | 比较方向 | 结果 |
|---|---|---|---|---|
| `METRIC_L2` → 内积 | 不变 | 最大堆 → 最小堆 | 小距离优 → 大内积优 | 近邻集合完全不同 |
| `sync_l2norms()` | 不变 | 不变 | 不变 | 距离数值等价，计算路径换成范数+点积 |
| `add(1e6, x)` 后忘调 `sync_l2norms()` | 追加 | 不变 | 不变 | 缓存长度仍是旧 `ntotal`，行为未定义 |
| `IndexFlat1D` 的 `perm` 未初始化 | 不变 | 不走堆 | 二分查找 | 抛 `Call update_permutation before search` |

第三行是范数缓存最容易踩的坑：`cached_l2norms` 不会随 `add` 自动增长，`sync_l2norms()` 必须在新数据入库后重新调用。这也是 faiss 把优化做成显式开关而非默认的原因——默认行为必须永远正确。

## 关键取舍

### 取舍一：无损存储换掉一切结构

Flat 选择把每个 float 原样存下，因此可 `reconstruct`、可 `sa_decode`、可做精确距离。代价是没有压缩、没有分区、没有跳读，内存占用是 `4 × d × ntotal` 字节。对 128 维、一百万条向量就是 512MB——这个数字在 2017 年是可接受的，在今天的十亿级库上不可接受。faiss 把 `IndexFlat` 定位成基准与小规模方案，而不是通用方案。

### 取舍二：精确性换掉速度

全扫描的召回恒为 1，但复杂度是 O(n)。IVF 用 `nprobe` 把 n 缩到 `nprobe/nlist × n`，PQ 用码本把距离计算变成查表，HNSW 用图把访问数降到对数级——三者都牺牲了精确性。Flat 的意义恰恰在于提供那个「不牺牲」的极端点，让其他索引的召回损失可以被度量。

### 取舍三：比较器模板化，而非两套循环

faiss 没有为 L2 和内积各写一份扫描循环，而是用 `CMax` / `CMin` 比较器模板化同一套堆算法。好处是替换、下沉、归并逻辑只写一次；代价是读者必须先理解「max 堆对应 L2」这个反直觉映射，否则会以为方向写反了。`is_max` 这个布尔进一步被并行路径复用，决定用哪种距离公式——一个字段服务两处语义。

### 取舍四：范数缓存默认关闭

`IndexFlatL2` 的 `cached_l2norms` 只有在调用 `sync_l2norms()` 后才生效。默认关闭保证「add 之后直接 search」永远正确；打开后性能更好但需要调用方自己维护缓存新鲜度。这是典型的「把正确性设为默认、把优化设为显式」的工程纪律。

## 边界与常见误解

**误解一：以为 `IndexFlat` 有一个 id 数组。** 它没有。返回的 label 是扫描行号，要业务 id 必须套 `IndexIDMap`。`add_with_ids` 在 Flat 上抛异常，正是因为无处存放外部 id。

**误解二：以为 `IndexFlat` 不需要 `train` 是因为它重写了 `train`。** 它没有重写。基类 `is_trained` 初值就是 `true`，Flat 直接继承这个默认值。

**误解三：以为内积和 L2 用同一个堆。** L2 用最大堆（根是最远候选），内积用最小堆（根是最小内积候选）。两者根都是「当前最差」，但比较器方向相反。

**误解四：以为 `IndexFlat1D` 也是全扫描。** 它维护排序后的 `perm` 走二分查找，是 O(log n)。而且它返回的 `distances` 是 L1 距离，头文件明确警告。

**误解五：以为 `sync_l2norms()` 是一次设置永久有效。** 它只对调用时已有的 `ntotal` 条向量算范数。`add` 之后必须重新调用，否则缓存与库大小不一致。

**误解六：以为 `k > ntotal` 会报错。** 不会。`search` 只检查 `k > 0`；不足部分由结果 handler 用 `-1` / `inf` 填满。

**误解七：以为维度错误会在入口被拦。** 不会。`search` 不检查输入向量长度，传错长度就是越界读。这是 faiss C++ 接口的一贯风格：热路径不做防御性校验。

**误解八：以为 `range_search` 和 `search` 用同一套 Top-K 逻辑。** `range_search` 不维护堆，而是把所有满足半径阈值的写进 `RangeSearchResult`。两者都全扫，但筛选机制不同。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `faiss/IndexFlat.h` | `IndexFlat` | 完整向量 + 穷尽搜索的声明 |
| `faiss/IndexFlat.cpp` | `IndexFlat::IndexFlat` | 构造时把 `code_size` 定为 `sizeof(float)*d` |
| `faiss/IndexFlat.cpp` | `search` | 按度量分派到内积最小堆 / L2 最大堆 / extra metrics |
| `faiss/IndexFlat.cpp` | `search_ex` | Float16 查询的快路径与回落 |
| `faiss/IndexFlat.cpp` | `range_search` | 半径筛选，写 `RangeSearchResult` |
| `faiss/IndexFlat.cpp` | `compute_distance_subset` | 按指定下标算距离，不做堆 |
| `faiss/IndexFlat.cpp` | `FlatL2Dis` / `FlatIPDis` | SIMD 距离计算机与四路批量接口 |
| `faiss/IndexFlat.cpp` | `FlatL2WithNormsDis` | 用 `cached_l2norms` 把 L2 改成范数+点积 |
| `faiss/IndexFlat.cpp` | `reconstruct` | 边界检查后一次 memcpy |
| `faiss/IndexFlatCodes.cpp` | `IndexFlatCodes::add` | 扩容、编码、累加 `ntotal` |
| `faiss/utils/distances.cpp` | `knn_L2sqr` / `knn_inner_product` | 选择器分派、并行判定、默认搜索 |
| `faiss/utils/distances.cpp` | `knn_db_parallel_impl` | 多线程分段 + BLAS 块 + 局部堆归并 |
| `faiss/utils/Heap.h` | `heap_replace_top` | 堆顶替换与下沉 |
| `faiss/utils/Heap.h` | `float_maxheap_array_t` | L2 结果容器 typedef（最小堆版为 `float_minheap_array_t`） |
| `faiss/utils/ordered_key_value.h` | `CMax` / `CMin` | 比较方向模板，`is_max` 标志 |
| `faiss/utils/Heap.h` | `float_maxheap_array_t` / `float_minheap_array_t` | 结果堆容器 typedef，分别给 L2 与内积使用 |

## 参考

- [faiss 官方仓库](https://github.com/facebookresearch/faiss)：`IndexFlat.cpp`、`IndexFlatCodes.cpp`、`utils/distances.cpp` 原文，本页所有符号与分支的出处。
- [faiss C++ API: faiss::IndexFlat](https://faiss.ai/cpp_api/struct/structfaiss_1_1IndexFlat.html)：完整成员列表与 `search` / `range_search` 的契约说明。
- [faiss wiki: Guidelines to choose an index](https://github.com/facebookresearch/faiss/wiki/Guidelines-to-choose-an-index)：官方对小库用 Flat、大库换 IVF/PQ/HNSW 的选型建议。
- [faiss wiki: Faiss indexes](https://github.com/facebookresearch/faiss/wiki/Faiss-indexes)：Flat 家族在索引谱系中的位置与精确/近似对照。

## 与主核 / AI 的关系

主核（`engine/db/`）的向量检索同样有「精确全扫 vs 近似索引」的取舍：底层顺序扫描对应 `IndexFlat`，`hnsw.c` / `vindex.c` 对应图索引。五条工程启示：

1. **基准必须先于优化。** 没有 Flat 的精确结果，就无法量化 IVF/PQ/HNSW 的召回损失。给 agent 做检索系统时，应先落一份可验证的暴力基线，再引入近似结构。

2. **「没有结构」也要写清楚结构。** Flat 的全部状态是 `code_size` 与 `codes`，连续布局让它可 mmap、可重建、可逐行扫。简单的表示本身就是一种设计决策，值得像复杂结构一样被文档化。

3. **方向相反的语义用比较器统一，而不是复制循环。** `CMax` / `CMin` 让同一套堆算法服务 L2 与内积。把「好坏方向」抽成策略，能显著减少分支代码，但必须把映射关系写进注释——否则读者会误判。

4. **优化做成显式开关，正确性做成默认。** 范数缓存是对的，但默认关闭；`add` 后忘同步就会出错。宁可让快路径需要显式启用，也不要让默认路径带上新鲜度义务。

5. **复杂度因子无法靠常数优化消除。** SIMD、BLAS、多线程都只改常数项，`ntotal` 仍在。当系统遇到规模瓶颈时，先判断是常数问题还是复杂度问题——后者必须换结构，调参救不了。

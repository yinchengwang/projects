---
project: faiss
feature: metric-selection
title: 距离度量选择：L2、内积与余弦等价
page_type: feature
schema_version: 2
refs:
  - path: faiss/MetricType.h
    symbols: [MetricType, METRIC_INNER_PRODUCT, METRIC_L2, METRIC_L1, METRIC_Linf, METRIC_Lp, METRIC_Jaccard, METRIC_GOWER, is_similarity_metric, metric_type_from_int, metric_type_count]
  - path: faiss/IndexFlat.cpp
    symbols: [search, range_search, get_FlatCodesDistanceComputer, FlatL2WithNormsDis, dispatch_metric_compare]
  - path: faiss/utils/extra_distances.h
    symbols: [knn_extra_metrics, with_metric_type, VectorDistance, is_similarity]
  - path: faiss/utils/extra_distances.cpp
    symbols: [knn_extra_metrics, pairwise_extra_distances, ExtraDistanceComputer]
  - path: faiss/utils/ordered_key_value.h
    symbols: [CMax, CMin, is_max]
  - path: faiss/VectorTransform.cpp
    symbols: [NormalizationTransform, apply_noalloc, fvec_renorm_L2]
  - path: faiss/Clustering.cpp
    symbols: [Clustering, lower_is_better, is_similarity_metric]
---

# 距离度量选择：L2、内积与余弦等价

## 先讲个场景

你手头是一批已经做过 L2 归一化的句向量，想找语义最相近的十条。文档告诉你「余弦相似度常用内积索引算」，于是你构造 `IndexFlatIP(d)`，把归一化后的向量灌进去，`search` 拿回来的结果看起来很合理。你好奇地把同一个索引改成 `IndexFlatL2(d)`，重新灌同一批数据再查一遍——返回的前十条**顺序完全倒过来了**，而且第一名变成了一个方向完全不同但范数很大的向量。

你以为是 bug，其实两个行为都正确。`IndexFlatIP` 按内积最大排序，归一化后内积就等于余弦相似度，方向越一致越靠前；`IndexFlatL2` 按平方距离最小排序，对归一化向量两者单调对应，但你的向量**并没有真的归一化到位**——有一批向量范数明显大于 1，它们在 L2 排序里被大范数拉远，在内积排序里却被大范数抬高。选错度量不是「差一点」，而是换了一个结果集。

另一个坑来自度量清单本身。你以为 faiss 只有 L2 和内积两种度量，直到某次把 `metric=METRIC_Lp` 传进 `IndexFlat` 却忘了设置 `metric_arg`（它默认是 0），得到的既不是 L2 也不是你想要的 p=3——底层 `powf(diff, metric_arg)` 在 p=0 时几乎处处返回 1，排序退化成一团。翻源码才看到 `MetricType` 枚举里其实有十一种：L2、内积、L1、Linf、Lp、Canberra、BrayCurtis、JensenShannon、Jaccard、NaNEuclidean、GOWER。只是「大部分算法只支持内积与 L2，flat 索引额外支持其他几种」——这句注释写在 `MetricType.h` 开头，决定了度量选择的实际边界。

这一页讲清楚三件事：faiss 如何用「相似度 / 距离」两种方向统一排序、归一化后余弦与内积及 L2 的等价关系究竟成立在哪一步、以及选错度量会在哪一层把结果改掉。

## 一句话职责

`MetricType` 是 faiss 索引与算法的度量空间枚举，`is_similarity_metric` 把内积与 Jaccard 判为「越大越好」的相似度、其余判为「越小越好」的距离，从而让同一套堆与比较器服务两种排序方向；余弦相似度没有独立枚举，而是靠 L2 归一化变换加 `METRIC_INNER_PRODUCT` 实现——归一化后内积等于余弦，且平方 L2 距离与内积单调对应，但这份等价严格依赖「向量确实归一化」这个前提。

<figure class="wiki-viz" data-viz="faiss-metric-matrix" data-kind="matrix-grid" data-title="MetricType 与排序方向的对应矩阵：内积/Jaccard 走最小堆，其余九种走最大堆"></figure>

## 机制是什么

### 十一种度量，不只有两种

`faiss/MetricType.h` 的枚举分两段：从 `METRIC_INNER_PRODUCT = 0` 到 `METRIC_Lp` 连续编号，然后跳到 `METRIC_Canberra = 20` 再连续到 `METRIC_GOWER`。这个跳跃是历史遗留，也解释了为什么 `metric_type_count()` 要分两段算：`(METRIC_Lp - METRIC_INNER_PRODUCT) + 1 + (METRIC_GOWER - METRIC_Canberra) + 1`。`metric_type_from_int(int x)` 做范围校验，拒绝落在两段空隙里的整数。`idx_t = int64_t` 也定义在这个头文件里。

枚举的注释写得非常明确：`Most algorithms support both inner product and L2, with the flat (brute-force) indices supporting additional metric types for vector comparison`。换句话说，**L2 与内积是全库通用度量，其余九种只在 Flat 家族有实现**。IVF、PQ、HNSW 等近似索引大多只支持前两种；往它们身上传 L1 会在构造或搜索时失败。

### 两种排序方向，一个布尔

度量选择真正影响算法的地方不是「怎么算一条距离」，而是「算完之后往哪个方向排序」。`is_similarity_metric(MetricType)` 是一个 `constexpr` 函数，只有内积与 Jaccard 返回 `true`：

```cpp
constexpr bool is_similarity_metric(MetricType metric_type) {
    return ((metric_type == METRIC_INNER_PRODUCT) ||
            (metric_type == METRIC_Jaccard));
}
```

这个布尔在全仓被反复使用：Flat 的搜索按它选 `CMin` 还是 `CMax`；`Clustering.cpp` 用它决定 `lower_is_better`；HNSW 把它写进 `hnsw.is_similarity`；IVF 的快速扫描分支用它设 `keep_max`；`ResultHandler.h` 的 `dispatch_knn_ResultHandler` 用它选堆类型。**一个布尔把「相似度高好」与「距离小好」两套语义统一进了同一套代码**。

### 余弦没有枚举，靠变换实现

faiss 里**没有** `METRIC_COSINE`。要做余弦检索，标准做法有两步：先用 `NormalizationTransform`（工厂字符串里的 `L2norm` / `L2Norm` 前缀）把查询与库向量都归一化到单位长度，再用 `METRIC_INNER_PRODUCT` 建索引。

`NormalizationTransform::apply_noalloc` 的实现是：`norm == 2.0` 时先 `memcpy` 一份，再 `fvec_renorm_L2(d_in, n, xt)`；其他 norm 值抛 `not implemented`。工厂的 `parse_VectorTransform` 把 `L2[nN]orm` 映射到 `new NormalizationTransform(d, 2.0)`，所以 `L2norm,IVF4096,Flat` 这条描述串会把归一化变换挂在索引前面，入库与查询都自动过一遍。

关键在这里：**归一化必须作用在查询和库向量两侧**。如果只对一侧归一化，或者数据里有零向量（范数为 0，除法未定义），等价关系就不成立，而 faiss 不会替你检查这些前提。

### L2、内积、余弦三者的代数关系

对任意向量 x、y：

```
||x - y||² = ||x||² + ||y||² - 2⟨x, y⟩
cos(x, y) = ⟨x, y⟩ / (||x|| · ||y||)
```

当 `||x|| = ||y|| = 1` 时：

- 内积 `⟨x, y⟩` **直接等于**余弦相似度；
- 平方 L2 距离 `= 2 - 2⟨x, y⟩`，是内积的严格单调递减线性函数；
- 因此「按内积最大排序」与「按 L2 距离最小排序」给出**完全相同**的近邻顺序。

`IndexFlatL2` 里的 `FlatL2WithNormsDis` 正是这条公式的代码化：`operator()` 返回 `query_l2norm + l2norms[i] - 2 * dp0`，其中 `dp0 = ⟨q, y_i⟩`。当两条范数都是 1，这就是 `2 - 2·dot`——同一套排序，只是用点积加两个标量算出来。

未归一化时三者分叉：内积会偏向大范数向量，L2 会惩罚大范数向量，余弦只管方向。同一批数据的三个「最近邻」可以完全不同。

### 度量在四个层次上分叉

一次带度量的查询里，`metric_type` 至少影响四处：

1. **入口分派**：`IndexFlat::search` 按度量选内积最小堆、L2 最大堆或 `knn_extra_metrics`。
2. **距离计算**：`FlatL2Dis::distance_to_code` 调 `fvec_L2sqr`，`FlatIPDis` 调 `fvec_inner_product`，其余走 `ExtraDistanceComputer`。
3. **比较方向**：`CMax::is_max = true`、`CMin::is_max = false`，决定 `C::cmp(thresh, dis)` 的方向。
4. **并行公式**：`knn_db_parallel_impl` 里 `if constexpr (C::is_max)` 决定用 `x_norms + y_norms - 2*ip` 还是直接用 `ip`。

这四处必须一致，否则「算得对但排错序」。faiss 的做法是把方向从度量一次性推导出来（`is_similarity_metric`），然后所有层次共用这个推导结果，而不是让每个层次各自判断。

<figure class="wiki-viz" data-viz="faiss-metric-curve" data-kind="curve-plot" data-title="归一化前后内积与欧氏距离的排序对应：归一化后两量单调对应，未归一化时分叉"></figure>

## 数据结构长什么样

### `MetricType` 枚举的两种排版

| 段 | 成员 | 数值范围 | 谁支持 |
|---|---|---|---|
| 主段 | `METRIC_INNER_PRODUCT`、`METRIC_L2`、`METRIC_L1`、`METRIC_Linf`、`METRIC_Lp` | 0–4 | 前两个全库通用，后三个仅 flat / extra |
| 扩展段 | `METRIC_Canberra`、`METRIC_BrayCurtis`、`METRIC_JensenShannon`、`METRIC_Jaccard`、`METRIC_NaNEuclidean`、`METRIC_GOWER` | 20–25 | 仅 flat / extra |
| 越界 | 5–19 | 无定义 | `metric_type_from_int` 抛异常 |

`METRIC_GOWER` 的注释特别指出：数值维度要在 `[0,1]`，类别维度是负整数——这是一种混合类型距离，通用性最弱。

### 比较器 `CMax` / `CMin`

`faiss/utils/ordered_key_value.h` 里两个比较器都带 `T`（距离值）与 `TI`（id）两级比较，且各有一个 `is_max` 静态布尔。`CMin::is_max = false`、`CMax::is_max = true`。堆算法用 `C::cmp2(a, b, ida, idb)` 处理距离相等时按 id 排序，保证结果确定性。

注意命名容易误读：`CMax` 对应的是 L2（距离越大越差，最大堆把最差的放根），`CMin` 对应内积（内积越小越差，最小堆把最差的放根）。knn 并行代码里专门写了一条注释提醒：`C::is_max corresponds to L2 (CMax), not IP (CMin)`。

### `VectorDistance` 模板

`faiss/utils/extra_distances.h` 用 `VectorDistance<mt, level>` 把度量作为编译期常量传进距离计算，成员有 `d`、`metric_arg`，以及从 `is_similarity_metric(mt)` 推导出的 `is_similarity` 与 `C`（`CMin` 或 `CMax`）。`with_metric_type(runtime_metric, lambda)` 把运行时枚举分派成编译期常量，覆盖全部十一种度量，未知值抛 `with_metric_type called with unknown metric %d`。

这是 faiss 处理「多度量但都要高效」的标准手法：运行时只有一次 switch，之后所有循环都在编译期常量下展开，SIMD 分派也能生效。

### 归一化变换的结构

`NormalizationTransform` 继承 `VectorTransform(d, d)`，输入与输出维度相同，只改数值不改形状。成员 `norm` 被 `L2norm` 固定为 `2.0`，`apply_noalloc` 先 memcpy 再 `fvec_renorm_L2`。`reverse_transform` 只是 memcpy——归一化不可逆，所以「反向」只能还原数值而不能还原范数。工厂前缀 `L2norm` 与 `L2Norm` 都匹配同一个模式 `L2[nN]orm`。

`_index.md` 里那句「同一堆代码要处理两种排序方向」其实只说对了一半：faiss 处理方向的方式不是写两套代码，而是把方向抽成一个从度量推导出来的布尔，再让堆、并行、聚类、图搜索四处共用。这一层统一发生在实际距离计算之前，读者若只看 `search` 的分派，会以为 L2 与内积是两条完全独立的路径；实际上它们共用同一个 `heap_replace_top`，只是模板参数 `C` 不同。

`MetricType` 的扩展段里还有两个值得注意的成员。`METRIC_NaNEuclidean` 在计算时跳过含 NaN 的维度，若所有维度都含 NaN 则返回 NaN——这是给稀疏缺失特征准备的。`METRIC_GOWER` 要求数值维度落在 `[0,1]`、类别维度用负整数表示，是唯一一个混合类型的距离。两者都只在 Flat 家族可用，且 `with_metric_type` 会为它们实例化专门的 `VectorDistance` 模板。把这些「少数派度量」列进枚举而不给近似索引支持，是 faiss 的一贯做法：接口完整、实现分族。

### `MetricType` 在索引对象里的位置

度量作为 `Index` 的字段 `metric_type` 存在，构造时写入，之后一般不改。它和 `metric_arg` 一起构成「度量配置」：前者选枚举，后者给 `METRIC_Lp` 的指数 p 等参数提供数值。`Index` 的构造函数把 `metric_arg` 初始化为 0，这意味着 `METRIC_Lp` 若只传枚举不设参数，底层会计算 `powf(diff, 0)`，结果几乎处处为 1——排序退化但不会报错。这是「参数合法性由调用方负责」的又一例证，与 f01 里维度不校验是同一种设计风格。

工厂 `index_factory(d, desc, metric)` 把这个度量透传给递归构造的每一层，所以 `L2norm,IVF4096,PQ16` 里的归一化变换、粗量化器、PQ 编码器都拿到同一个度量。`fix_ivf_fields` 还会把 `metric_type == METRIC_INNER_PRODUCT` 写进 `cp.spherical`，让聚类在内积下走球面模式。度量因此不只是 `search` 时的一个 switch，而是从构造期就渗进索引内部参数的一条主线。

### 度量与索引族的支持矩阵

| 索引族 | L2 | 内积 | L1 / Linf / Lp | 其余扩展度量 |
|---|---|---|---|---|
| `IndexFlat` / `IndexFlatL2` / `IndexFlatIP` | ✓ | ✓ | 通过 `knn_extra_metrics` | 通过 `knn_extra_metrics` |
| `IndexIVF*` | ✓ | 部分索引支持 | ✗ | ✗ |
| `IndexHNSW*` | ✓ | ✓（`hnsw.is_similarity`） | ✗ | ✗ |
| `IndexPQ` / `IndexSQ` | ✓ | 视实现而定 | ✗ | ✗ |
| `IndexRefine` | ✓ | ✓（`is_similarity_metric`） | ✗ | ✗ |

`IMI2x`、`Residual`、`IVFPQR` 等还在工厂解析期就显式要求 `METRIC_L2`，传内积会抛 `MultiIndex not implemented for inner prod search` / `IVFPQR not implemented for inner product search`。`LSH` 同样只接受 L2。

<figure class="wiki-viz" data-viz="faiss-metric-order" data-kind="state-diff" data-title="同一查询在 L2 与内积下返回顺序的差异：最近邻集合本身发生变化"></figure>

## 怎么实现的

### 第一步：构造期把度量写进基类

所有索引都通过 `Index(d, metric)` 构造，`metric_type` 存在基类字段里，默认 `METRIC_L2`。`IndexFlatIP(d)` 是 `IndexFlat(d, METRIC_INNER_PRODUCT)` 的薄封装；`IndexFlatL2(d)` 是 `IndexFlat(d, METRIC_L2)` 加范数缓存。工厂的 `index_factory(d, desc, metric)` 把度量透传给每一层子索引，所以 `L2norm,IVF4096,PQ16` 里的 IVF 与 PQ 都会拿到调用方指定的同一个度量。

度量不是可事后改的字段：改了 `metric_type` 而码本没重训，量化器与距离假设就对不上。f01 讲过「训练完再改度量 `is_trained` 不会变 false」，正是这条纪律的缺失。

### 第二步：`search` 入口一次分派

`IndexFlat::search` 的分派在前面已述：内积分支持 `float_minheap_array_t` + `knn_inner_product`，L2 用 `float_maxheap_array_t` + `knn_L2sqr`，其余走 `knn_extra_metrics(x, get_xb(), d, n, ntotal, metric_type, metric_arg, k, distances, labels, sel)`。注意 `metric_arg` 只在这种路径上真正参与计算——`METRIC_Lp` 的 p 就靠它传。

`range_search` 也是三路分派：内积 `range_search_inner_product`、L2 `range_search_L2sqr`、其余回落 `IndexFlatCodes::range_search`。`compute_distance_subset` 只支持内积与 L2，其余直接抛 `metric type not supported`。

### 第三步：比较器让替换条件统一

`heap_replace_top<C>` 的判断是 `C::cmp(thresh, dis)`。对 `CMax`（L2），根是最大距离，`thresh > dis` 表示新距离更小更优；对 `CMin`（内积），根是最小内积，`thresh < dis` 表示新内积更大更优。**替换条件在两边都表达「新候选比当前最差更好」**，所以堆的维护代码只有一份。

`dispatch_metric_compare(metric, fn)` 在 `IndexFlatPanorama` 的搜索里把这条逻辑再抽一层：`is_similarity_metric(metric)` 为真时用 `CMin`，否则 `CMax`，然后把比较器作为模板参数传给 `HeapBlockResultHandler<C>`。

### 第四步：归一化把余弦问题转成内积问题

`L2norm` 前缀生成的 `NormalizationTransform` 挂在 `IndexPreTransform` 链上，作用是入库前与查询前都把向量归一到单位长度。此后：

- 内积索引里的 `fvec_inner_product(q, y, d)` 就是余弦相似度；
- 距离数值范围从任意实数收敛到 `[-1, 1]`；
- L2 索引里的 `FlatL2WithNormsDis` 算出 `2 - 2·dot`，范围 `[0, 4]`。

两条排序严格一致，所以**归一化之后用内积还是 L2 只影响返回的距离数值，不影响 id 顺序**。这也是场景里「归一化向量改度量后顺序倒过来」的反例解释：如果数据真的归一化了，顺序不会变；变了就说明归一化没做或做错了。

### 第五步：范数缓存把 L2 写成点积

`IndexFlatL2::sync_l2norms()` 把所有库向量的平方范数存进 `cached_l2norms`。`FlatL2WithNormsDis::operator()` 用 `prefetch_L2(l2norms + i)` 预取，再返回 `query_l2norm + l2norms[i] - 2 * dp0`。`set_query` 时先算 `query_l2norm = fvec_norm_L2sqr(q, d)`。

这条路径展示了 L2 与内积在**算术层**的统一：两者都要算一次点积，L2 只多两个预计算范数与一次减法。对归一化数据，两个范数都是 1，公式塌缩成 `2 - 2·dot`。缓存未建立时 `get_FlatCodesDistanceComputer()` 回落到直接 `fvec_L2sqr`——结果相同，只是慢一些。

### 第六步：扩展度量走统一的模板分派

`knn_extra_metrics` 用 `with_VectorDistance(d, mt, metric_arg, ...)` 把运行时度量转成编译期的 `VectorDistance<mt, level>` 对象，再按 `C::cmp` 维护堆。`pairwise_extra_distances` 同样用 `with_VectorDistance`，对每一对 `(xq_i, xb_j)` 调 `vd(xqi, xbj)`。

`VectorDistance<mt, level>::is_similarity` 依旧由 `is_similarity_metric(mt)` 推导，所以十一种度量里只有内积与 Jaccard 走「越大越好」；其余九种，包括名字里带「相似度」味道的 BrayCurtis、JensenShannon、Jaccard 之外的 Canberra，都按「越小越好」排序。这一点在跨度量比较时非常关键：**不能因为某个度量名字像相似度就假设它用最大堆**。

### 第七步：聚类等上层算法的方向适配

`Clustering.cpp` 在训练时写 `bool lower_is_better = !is_similarity_metric(index.metric_type)`，据此决定 k-means 分配时取最小距离还是最大相似度。`IndexHNSW` 构造函数写 `hnsw.is_similarity = is_similarity_metric(metric)`，把方向传进图搜索。`IndexRefine`、`IndexShards`、`IndexShardsIVF`、`IndexIVFFastScan` 等也都用同一函数推导 `keep_max` / `is_similarity`。

这解释了一个常见困惑：为什么 IVF 的粗量化器在内积下要用球形聚类（`cp.spherical = metric_type == METRIC_INNER_PRODUCT`）？因为内积排序只看方向，聚类的「中心」应当是方向而非欧氏质心。工厂的 `fix_ivf_fields` 就是把这条度量语义 baked 进聚类参数——度量选择的影响远不止一次 `search` 调用。

## 一次操作里数据怎么变

跟踪同一个查询 `q = (1, 0)` 与三条库向量：`a = (1, 0)`、`b = (0.6, 0.8)`、`c = (3, 0)`（范数 1、1、3），分别用 L2 与内积排序。

| 库向量 | 范数 | 内积 ⟨q,y⟩ | 平方 L2 ‖q−y‖² | 余弦 |
|---|---|---|---|---|
| a | 1 | 1.0 | 0 | 1.0 |
| b | 1 | 0.6 | 0.8 | 0.6 |
| c | 3 | 3.0 | 4 | 1.0 |

内积排序：c(3.0) > a(1.0) > b(0.6)。L2 排序：a(0) < b(0.8) < c(4)。两个结果集的第一名不同——c 在内积里排第一只因为范数大，L2 里却排最后。余弦排序里 a 与 c 并列 1.0，谁排前取决于 id 次级比较。

把 c 归一化成 (1, 0) 后：内积 a=1.0、b=0.6、c=1.0；平方 L2 a=0、b=0.8、c=0。内积与 L2 的顺序完全一致（a/c 并列由 id 定），这就是归一化带来的等价。

等价关系可以写成一条恒等式：`平方L2 = ‖q‖² + ‖y‖² − 2·内积`。当两侧范数都是 1，它塌缩成 `2 − 2·内积`，对内积严格单调递减。因此任何「内积第 k 大」的向量必然也是「L2 第 k 小」——序关系被完整保留，只有数值从 `dot` 变成 `2−2·dot`。这也是 `FlatL2WithNormsDis` 敢用点积代替直接 L2 的理论依据：它算的本来就是同一条恒等式，只是把范数预先存了起来。

值得注意的是并列情况：a 与 c 归一化后都是 (1, 0)，内积与 L2 都完全相等。faiss 用 id 作次级比较键（`C::cmp2` 在值相等时比 id），所以并列时的顺序由 id 大小决定，与度量无关。上层若依赖「并列时按入库顺序」这种行为，应当显式管理 id，而不是假设度量会保序。

### 度量切换时哪些字段跟着变

| 切换 | `metric_type` | 堆类型 | `cp.spherical` | 距离数值含义 |
|---|---|---|---|---|
| L2 → 内积（未归一化） | 改变 | 最大堆 → 最小堆 | false → true | 距离 → 相似度，排序反转 |
| L2 → 内积（已归一化） | 改变 | 最大堆 → 最小堆 | false → true | `2−2d` → `d`，顺序不变 |
| `L1` 未设 `metric_arg` | 改变 | 最大堆 | 不变 | L1 距离（不需要 p） |
| `METRIC_Lp` 未设 `metric_arg` | 改变 | 最大堆 | 不变 | p 取基类初值 0，`powf(diff, 0) ≈ 1`，排序退化 |

第二行是这一页最重要的结论：**等价只保证顺序，不保证数值**。上层若对距离阈值有依赖（例如 `range_search(radius)`），换度量后阈值语义完全不同，必须重设。

### 选错度量的三种症状

| 症状 | 原因 | 定位方法 |
|---|---|---|
| 结果第一名范数异常大 | 用内积查未归一化数据 | 检查是否加了 `L2norm` 前缀 |
| 换度量后顺序完全反转 | 数据未归一化，两种排序本就不等价 | 计算几条样本的范数 |
| 构造期抛 `MultiIndex not implemented for inner prod search` | 该索引族不支持内积 | 检查索引族支持矩阵 |

## 关键取舍

### 取舍一：用布尔推导方向，不做度量专属代码

`is_similarity_metric` 把十一种度量压缩成「两种排序方向」。好处是所有堆、并行、聚类、图搜索代码共用一套，新增度量只需在枚举与 `with_metric_type` 里加一项。代价是语义粗糙：Jaccard 被归为相似度，而 Canberra、BrayCurtis 这类名字相似的仍按距离处理；调用方不能从度量名推断方向，必须查这个函数。

### 取舍二：余弦不进枚举，靠组合实现

faiss 不新增 `METRIC_COSINE`，而是 `L2norm` 变换 + 内积索引。好处是变换可复用（也能给其他度量用）、索引层不必认识余弦。代价是前提隐藏在使用方式里：忘加变换、只归一一侧、数据含零向量，都会静默得到错误结果，库不会报错。

### 取舍三：L2 用范数缓存换算术，代价是显式同步

把平方 L2 改写成 `‖q‖² + ‖y‖² − 2⟨q,y⟩` 能复用点积的 SIMD 实现，但缓存必须手动同步。faiss 选择默认关闭，把正确性设为默认、把优化设为显式。对归一化数据这份缓存几乎恒等于常数 1，收益有限，但没有它也能用。

### 取舍四：扩展度量只在 Flat 家族实现

L1/Linf/Lp/Canberra 等只在 `knn_extra_metrics` 与 `ExtraDistanceComputer` 里有实现。这让 MetricType 枚举显得「比实际可用范围大」，但保持了近似索引内核的简单——近似索引大多依赖内积或 L2 的代数性质（如 `‖x−y‖²` 的展开），扩展度量没有这些性质，硬支持只会引入近似误差无法控制。

## 边界与常见误解

**误解一：以为 faiss 有 `METRIC_COSINE`。** 枚举里没有。余弦靠 `L2norm` 变换 + `METRIC_INNER_PRODUCT` 实现。

**误解二：以为归一化后 L2 与内积返回的距离数值相同。** 只保证 id 顺序相同。平方 L2 是 `2 − 2·dot`，数值不同；`range_search` 的 radius 阈值不能照搬。

**误解三：以为所有「相似度风格」的度量都用最大堆。** 只有内积与 Jaccard 被 `is_similarity_metric` 判为相似度。BrayCurtis、JensenShannon、Canberra 都按「越小越好」。

**误解四：以为 `METRIC_Lp` 会自动用 p=2。** `metric_arg` 决定 p，基类初值是 0。它不等价于 `METRIC_L2`（后者有专门的 SIMD 实现与范数缓存）；p=0 时底层 `powf(diff, metric_arg)` 几乎处处为 1，结果基本失去排序意义。

**误解五：以为 `IMI2x` / `IVFPQR` / `LSH` 支持内积。** 它们在工厂解析期就显式要求 L2，传内积直接抛异常。

**误解六：以为改 `metric_type` 后重新 `search` 就行。** 码本与聚类参数是按原度量训出来的；改度量必须重训。基类 `is_trained` 不会因度量变化而失效。

**误解七：以为 `IndexFlatIP` 返回的是余弦值。** 它返回内积。只有输入已归一化时内积才等于余弦。

**误解八：以为零向量归一化后还能参与检索。** `fvec_renorm_L2` 对零向量的行为未定义，faiss 不检查。数据清洗是调用方责任。

**误解九：以为 `range_search` 的 radius 换度量后含义不变。** 内积下 radius 是「内积至少多少」，L2 下是「距离至多多少」，两个阈值方向相反且量纲不同。切换度量必须重设阈值。

**误解十：以为并列结果顺序是随机的。** 比较器在值相等时按 id 排序，`C::cmp2` 保证确定性。看到并列顺序「莫名固定」，那是 id 次级比较在起作用，不是运气。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `faiss/MetricType.h` | `MetricType` | 十一种度量的枚举定义与两段编号 |
| `faiss/MetricType.h` | `is_similarity_metric` | 内积/Jaccard 判为相似度，决定排序方向 |
| `faiss/MetricType.h` | `metric_type_from_int` | 反序列化时的度量范围校验 |
| `faiss/IndexFlat.cpp` | `search` | 按度量分派到内积最小堆、L2 最大堆或 extra metrics |
| `faiss/IndexFlat.cpp` | `range_search` | 三路半径筛选分派 |
| `faiss/IndexFlat.cpp` | `FlatL2WithNormsDis` | `query_norm + y_norm − 2·dot` 的范数缓存路径 |
| `faiss/IndexFlat.cpp` | `dispatch_metric_compare` | 用 `is_similarity_metric` 选比较器 |
| `faiss/utils/extra_distances.h` | `with_metric_type` | 运行时枚举到编译期常量的分派 |
| `faiss/utils/extra_distances.h` | `VectorDistance` | 按度量实例化的距离函数，`is_similarity` 字段 |
| `faiss/utils/extra_distances.cpp` | `knn_extra_metrics` | 扩展度量的 Top-K 搜索 |
| `faiss/utils/ordered_key_value.h` | `CMax` / `CMin` | 比较方向与 `is_max` 标志 |
| `faiss/VectorTransform.cpp` | `NormalizationTransform` | `apply_noalloc` 调 `fvec_renorm_L2` |
| `faiss/Clustering.cpp` | `lower_is_better` | 聚类方向由 `is_similarity_metric` 取反得到 |

## 参考

- [faiss 官方仓库](https://github.com/facebookresearch/faiss)：`MetricType.h`、`IndexFlat.cpp`、`utils/extra_distances.*` 原文，本页所有符号与分支的出处。
- [faiss C++ API: MetricType](https://faiss.ai/cpp_api/enum/faiss_1_1MetricType.html)：度量枚举的官方说明与每种距离的定义。
- [faiss wiki: Distances, similarities and metrics](https://github.com/facebookresearch/faiss/wiki/Distances,-similarities-and-metrics)：官方对 L2、内积、余弦归一化做法的说明。
- [faiss wiki: Guidelines to choose an index](https://github.com/facebookresearch/faiss/wiki/Guidelines-to-choose-an-index)：不同数据分布下选 L2 还是内积的经验规则。

## 与主核 / AI 的关系

主核（`engine/db/`）的向量检索同样要决定「距离越小越好还是相似度越大越好」，并用排序方向贯穿扫描、聚图和重排。五条工程启示：

1. **方向要从度量一次性推导，不要每处判断。** `is_similarity_metric` 被堆、聚类、图、并行公式共用。若每个模块各自判断，迟早出现「算对了排反了」的不一致。

2. **等价的前提必须显式。** 余弦与内积的等价依赖归一化，而 faiss 把它藏在变换链里。给 agent 写检索系统时，应把「已归一化」作为可校验的状态字段，而不是隐含假设。

3. **数值等价与顺序等价是两回事。** 归一化后 L2 与内积顺序相同但数值不同；阈值查询不能照搬。系统在暴露距离阈值时必须绑定度量。

4. **默认关闭优化，正确性优先。** 范数缓存要显式同步。任何会引入「状态新鲜度」义务的加速，都应当是 opt-in 而不是默认。

5. **能力矩阵要写清楚。** MetricType 有十一种，但近似索引只支持两种。文档若只列枚举不列支持范围，使用者会以为全库通用——能力边界比能力清单更重要。

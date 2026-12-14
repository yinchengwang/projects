---
project: faiss
feature: product-quantizer-adc
title: ProductQuantizer 乘积量化与 ADC 非对称距离搜索
page_type: feature
schema_version: 2
refs:
  - path: faiss/impl/ProductQuantizer.h
    symbols: [ProductQuantizer, M, nbits, dsub, ksub, centroids, transposed_centroids]
  - path: faiss/impl/ProductQuantizer.cpp
    symbols: [set_derived_values, train, compute_distance_table, search, pq_knn_search_with_tables]
  - path: faiss/impl/ProductQuantizer-inl.h
    symbols: [PQEncoderGeneric, PQEncoder8, PQDecoderGeneric, PQDecoder8]
  - path: faiss/impl/Quantizer.h
    symbols: [Quantizer, code_size]
  - path: faiss/IndexPQ.cpp
    symbols: [IndexPQ, search_core_polysemous, ST_PQ]
  - path: faiss/IndexPQ.h
    symbols: [IndexPQ, pq, search_type]
  - path: faiss/utils/Heap.h
    symbols: [heap_heapify, heap_reorder, float_maxheap_array_t]
---

# ProductQuantizer 乘积量化与 ADC 非对称距离搜索

## 先讲个场景

你有 1000 万条 128 维向量，每条是 512 字节的 fp32，光向量就占 5 GB。你想把它塞进一台内存有限的机器，还要在毫秒级返回最近邻。直接存原向量做不到，暴力扫也太慢。

乘积量化给出的答案是：把 128 维切成 8 段，每段 16 维；对每一段单独跑一次 k-means，学出 256 个子中心（因为每段索引只需 8 位）；然后每条向量被编码成 8 个字节——每段一个「最近子中心编号」。5 GB 变成 80 MB，压缩 64 倍。查询时更巧妙：你不把查询向量编码成码，而是先算「查询的每一段到该段 256 个子中心的距离」，得到一张 8×256 的距离表；扫描库里每条 8 字节的码时，只需按编号查表、把 8 个距离加起来。查询原向量保持精度，库向量用码近似——这就是非对称距离计算（ADC）。

这一页讲清楚三件事：码本为什么长成 `M × 2^nbits × dsub` 的形状、一字节码字是怎么挤出来的、以及 ADC 为什么比「两边都编码」的对称距离更准。

## 一句话职责

`ProductQuantizer` 把一个 d 维向量切成 M 段、每段用 `nbits` 位索引一个含 `ksub = 2^nbits` 个子中心的码本，把向量压成 `code_size = ceil(nbits*M/8)` 字节的码；查询时用 `compute_distance_table` 预计算查询到所有子中心的距离表，再用 `pq_knn_search_with_tables` 逐条查表累加近似距离并维护 TopK——查询不量化、库向量量化，即 ADC。

## 机制是什么

### 切段与独立码本：把一个大码本拆成 M 个小码本

朴素的向量量化要对整个 d 维空间建一个含 2^b 个中心的大码本，中心数随位数指数增长，根本学不出来。乘积量化的做法是换一个假设：向量可以拆成 M 个独立子向量，每个子向量在自己的子空间里单独量化。于是总中心数变成「每段 ksub 个中心的笛卡尔积」，`ksub^M` 个虚拟中心不用显式存，只需存 M 张 `ksub × dsub` 的小表。

这个假设是 PQ 压缩比与误差的共同来源：压缩比来自「每段只存一个编号」，误差来自「子空间之间被假设独立」——真实向量各段之间往往相关，独立量化丢掉了这部分结构。

### 三个派生量全部由一个函数算出

`M`（子段数）、`nbits`（每段位数）是用户给的两个参数，`d`（维度）来自构造函数。其余三个量全在 `set_derived_values` 里推导：

- `dsub = d / M`：每段维度，`d % M == 0` 是硬约束，否则抛异常。
- `ksub = 1 << nbits`：每段子中心数，`nbits > 24` 直接拒绝（「not practical」）。
- `code_size = (nbits * M + 7) / 8`：总码长字节数，按位向上取整。

`nbits = 8` 时 `code_size == M`，每段正好一字节——这是最常见也最快的配置。`nbits = 16` 时每段两字节。其他位数（如 4、6）用 `PQEncoderGeneric` 按位打包，跨字节边界拼接。

### ADC 与 SDC 的分界：查询端量不量化

距离计算分两种：

- **ADC（非对称）**：查询向量 `x` 不量化，用 `compute_distance_table` 算它到每段每个子中心的真实距离；库向量已是码，查表累加。误差只来自库向量的近似。
- **SDC（对称）**：查询也先量化成码，两边都用 `sdc_table`（`compute_sdc_table` 生成，大小 `M × ksub × ksub`）查表。误差来自两边，但查询端只需一个码即可复用表。

faiss 的 `search` 走 ADC，`search_sdc` 走 SDC。`PQ` 论文的核心结论就是 ADC 比 SDC 准——因为查询保留 full precision，只有库侧被压缩。

### 距离表先算一次，扫描只查表累加

`compute_distance_table` 的循环对每段 m 调一次 `fvec_L2sqr_ny`，把查询第 m 段到该段 ksub 个子中心的距离写进 `dis_table + m * ksub`。若 `transposed_centroids` 非空（`sync_transposed_centroids` 生成），改走转置版本配合 `centroids_sq_lengths` 预存的中心平方长度，便于向量化。内积版本 `compute_inner_prod_table` 用 `fvec_inner_products_ny`。

表的大小是 `nx × ksub × M`——每个查询一张、每段 ksub 个距离。表只算一次，之后扫过所有库向量都复用它。这是 PQ 全库扫描仍然很快的根本原因：每条码的距离估算是 M 次查表加 M 次加法，不做任何 d 维浮点运算。

### 它不解决什么

不保证重构向量接近原向量——PQ 优化的是「量化后距离近似」而非「重构误差」的全局最优。码本训练对 L2 有偏，虽然支持内积搜索，`ProductQuantizer.h` 的注释明说「quantization error is biased towards L2 distance」。不编码向量间关系：各段独立假设是最强也最弱的简化。不负责 TopK 之外的排序策略——`pq_knn_search_with_tables` 只维护堆，重排交给上层的 `IndexRefine`。

<figure class="wiki-viz" data-viz="faiss-pq-adc-struct-layout" data-kind="struct-layout" data-title="乘积量化器 M 段子量化器与码本布局：每段一个码本、码字是一段索引"></figure>

## 数据结构长什么样

### 核心字段

```cpp
struct ProductQuantizer : Quantizer {
    size_t M;      // 子量化器数
    size_t nbits;  // 每段位数
    size_t dsub;   // 每段维度 = d / M
    size_t ksub;   // 每段中心数 = 1 << nbits
    std::vector<float> centroids;            // (M, ksub, dsub)
    std::vector<float> transposed_centroids; // (dsub, M, ksub)
    std::vector<float> centroids_sq_lengths; // (M, ksub)
    std::vector<float> sdc_table;            // (M, ksub, ksub)
    train_type_t train_type;
    Index* assign_index;
};
```

| 字段 | 形状 | 作用 |
|---|---|---|
| `centroids` | `M × ksub × dsub` | 主码本，第 m 段第 i 个中心的 dsub 维向量 |
| `transposed_centroids` | `dsub × M × ksub` | 转置布局，配合向量化的距离计算 |
| `centroids_sq_lengths` | `M × ksub` | 中心平方长度，转置路径下算距离用 |
| `sdc_table` | `M × ksub × ksub` | 对称距离表，供 `search_sdc` 用 |
| `code_size` | 标量 | `ceil(nbits*M/8)` 字节，每条码的长度 |

`get_centroids(m, i)` 返回 `&centroids[(m * ksub + i) * dsub]`——布局是 `(M, ksub, dsub)`，段优先、中心次之、维度最后，这个顺序决定了距离表写入地址 `dis_table + m * ksub` 的跨步。

### 码字的位布局

`nbits = 8` 时 `PQEncoder8::encode` 只做 `*code++ = (uint8_t)x`，一段一字节；`PQDecoder8::decode` 反过来。这是最快路径，`pq_scan_8bit` 还专门对 `ksub == 256` 做了 SIMD 优化。

`nbits = 16` 时 `PQEncoder16` 用 `uint16_t*`，一段两字节。其他位数走 `PQEncoderGeneric`：它维护一个 `reg` 字节缓冲区和 `offset` 位偏移，`encode` 时把 x 左移 offset 或进 reg，跨过 8 位边界就写出一字节并继续；析构时把残余 reg 写出。`PQDecoderGeneric` 用 `(1ull << nbits) - 1` 的掩码反向取出。这说明码字是**位打包的连续流**，不是每段对齐到字节——只有 nbits 为 8 或 16 时才一字节一段。

### 训练参数的两级派生

`M × nbits` 的组合直接决定三件事：码长 `code_size`、每段中心数 `ksub`、每段训练样本维度 `dsub`。`M` 越大，每段越短、码越长、每段聚类越便宜；`nbits` 越大，每段码本越大、训练越贵。两个参数的代价来源不同——`M` 决定「切几段」，`nbits` 决定「每段多少中心」，混淆这两者是选参时最常见的错误。

### 四种训练类型初始化

`train_type_t` 枚举有五个取值：`Train_default` 从随机/空中心开始 k-means；`Train_hot_start` 用现有 `centroids` 当初始中心（适合增量训练）；`Train_shared` 所有段共享一个码本；`Train_hypercube` 与 `Train_hypercube_pca` 用 nbits 维超立方体顶点初始化中心。后两者要求 `dsub >= nbits`，否则 `train` 会打印提示并退回 `Train_default`——超立方体顶点只有 nbits 个坐标非均值，塞不进更短的段。

### 两种搜索模式

`IndexPQ` 的 `search_type` 决定用哪种距离：`ST_PQ` 就是本文的 ADC；`polysemous` 模式用哈希阈值筛候选；`ST_SDC` 走 `search_sdc` 的对称距离。此外 `hp` / `1p` 等变体把查询向量也部分编码。所有变体共用同一份 `pq` 码本，差别只在「查询端怎么处理」与「距离怎么估」——这再次印证 ADC 只是查询策略，不改变码本结构。

### 距离表的内存布局细节

表按 `dis_table[m * ksub + i]` 索引，第 m 段占连续的 ksub 个 float。这个布局与 `centroids` 的 `(M, ksub, dsub)` 顺序完全对齐：`get_centroids(m, i)` 给出第 m 段第 i 个中心，其距离就落在表的同一 `(m, i)` 位置。`compute_distance_table` 用 `fvec_L2sqr_ny(dis_table + m * ksub, x + m * dsub, get_centroids(m, 0), dsub, ksub)` 一次算出整段——源、目标、写入三者的跨步都是 ksub，所以段与段之间的表项不会串位。

<figure class="wiki-viz" data-viz="faiss-pq-adc-param-matrix" data-kind="matrix-grid" data-title="子段数 M 与每段位数 nbits 的组合矩阵：码长、码本大小与训练代价的来源"></figure>

## 怎么实现的

### 第一步：`set_derived_values` 一次算完所有派生量

构造函数 `ProductQuantizer(d, M, nbits)` 把三个参数记下后立刻调 `set_derived_values`。它先校验 `M > 0`、`d % M == 0`，算出 `dsub = d / M`；再校验 `nbits <= 24`，算出 `ksub = 1 << nbits` 和 `code_size = (nbits*M+7)/8`；最后按 `d * ksub` 分配 `centroids`（用 `mul_no_overflow` 防溢出），把 `train_type` 设成 `Train_default`。这一步之后所有派生量都只读，用户改 M 或 nbits 必须重新构造对象。

### 第二步：训练逐段 k-means，可并行

`train` 的主分支对每段 m 调 `train_slice(m)`：从原矩阵里 memcpy 出第 m 段的 `n × dsub` 切片，建一个 `Clustering(dsub, ksub, cp)`，可选四种初始化（hypercube、hypercube_pca、hot_start、default），然后 `clus.train(n, xslice, assign_index ? *assign_index : IndexFlatL2(dsub))`，最后 `set_params(clus.centroids, m)` 把结果写回主码本第 m 段。`Train_shared` 分支改为把所有段合在一起训一个共享码本，再复制到每段。

并行条件写在 `train` 里：`!assign_index && x != centroids.data() && M > 1 && M*8 >= omp_get_max_threads()` 时用 OpenMP 并行跑各段，并捕获异常到 `std::exception_ptr`、用 `failed` 原子标志阻止其他线程继续——这是为了「某段训练失败时整批一起停」，避免留下半训的码本。

### 第三步：编码——每段找最近中心，写进码字流

`compute_code`（经 `compute_1_code`）对每段算该段向量到 ksub 个中心的距离，取最小下标，交给 `PQEncoder` 写码。`nbits == 8` 走 `PQEncoder8` 直接写一字节；`nbits == 16` 走 `PQEncoder16` 写两字节；其余走通用的位打包编码器。`compute_codes` 按 `product_quantizer_compute_codes_bs`（默认 256×1024）分块处理多条向量。若配置了 `assign_index`，`compute_codes_with_assign_index` 会让一个外部索引当分配器：每段重置后 `add(ksub, get_centroids(m,0))`，再对切片批量 `assign`。

### 第四步：查询端预计算距离表

`compute_distance_table(x, dis_table)` 的循环对每段 m 用 `fvec_L2sqr_ny` 算 `x + m*dsub` 到该段 ksub 个中心的平方距离，写到 `dis_table + m*ksub`。若有转置中心表，改走 `fvec_L2sqr_ny_transposed`，把中心平方长度从 `centroids_sq_lengths` 读出来——这是把 `||x-c||² = ||x||² - 2x·c + ||c||²` 拆开算的向量化友好形式。`compute_distance_tables(nx, x, ...)` 只是对多条查询并行调用它。`search` 一开始分配 `nx * ksub * M` 个 float 的表，一次算完。

### 第五步：逐条码查表累加，维护 TopK

`pq_knn_search_with_tables` 是 ADC 的核心循环。它对每条查询取 `dis_table`（`dis_tables + i * ksub * M`），初始化堆 `heap_heapify`，然后按 nbits 分派：

- `nbits == 8 && ksub == 256`：`pq_scan_8bit` 用 SIMD 一次扫多条码。
- `nbits == 8` 但 ksub 不是 256：`pq_estimators_from_tables<uint8_t, C>`。
- `nbits == 16`：`pq_estimators_from_tables<uint16_t, C>`。
- 其余：`pq_estimators_from_tables_generic<C>`，内部用 `PQDecoderGeneric` 逐段解出编号再查表。

每个估计器做同一件事：对一条码解出 M 个编号，累加 `dis_table[m*ksub + idx_m]`，得到这条库向量到查询的近似距离，塞进最大堆。扫完 `heap_reorder` 排序输出。C 模板参数 `CMax` / `CMin` 决定 L2 与内积的堆方向。

### 第六步：为什么 ADC 比对称编码准

对称距离（SDC）把查询也编码成码，两边都近似，距离是「两个子中心之间的距离」查 `sdc_table`。ADC 只近似库侧，查询用原值与子中心算真实距离。**查询侧的误差被完全消除**，所以同样码本下 ADC 的排序更接近真实近邻。代价是 ADC 每条查询要算 `M × ksub × dsub` 次浮点运算来建表，而 SDC 只需对查询做一次编码——但表是一次性成本，扫 N 条库向量时两者都要查表累加 M 次，差距被摊薄。

### 第七步：子段数不是越大越好

`M` 增大时，每段 `dsub` 变小、每段 k-means 更容易学准，量化误差下降；但码长 `code_size = ceil(nbits*M/8)` 变长，每条码查表累加的次数从 M 变成更大的 M，扫描速度下降；同时 `d % M == 0` 限制了 M 的取值。反过来 `nbits` 增大时每段中心更细、误差下降，但 `ksub = 2^nbits` 让码本内存和建表成本指数上升。这两个参数的权衡曲线是选参的核心依据——`M` 换扫描速度与误差，`nbits` 换内存与误差。

<figure class="wiki-viz" data-viz="faiss-pq-adc-trace-path" data-kind="trace-path" data-title="查询预计算距离表再逐条累加子距离的轨迹：从建表到堆顶的一次真实执行"></figure>

## 一次操作里数据怎么变

拿 `d = 128, M = 8, nbits = 8` 看一次完整流程，盯住三个数组：`centroids`、`dis_table`、库里一条码。

| 步 | 动作 | `centroids` 形状 | `dis_table` 形状 | 一条码 |
|---|---|---|---|---|
| 0 | 构造 + 派生 | `8×256×16` 已分配 | — | — |
| 1 | `train` 逐段 k-means | `8×256×16` 填入中心 | — | — |
| 2 | 编码一条向量 | 不变 | — | 8 字节，每字节一个段内编号 |
| 3 | 查询预计算 | 不变 | `1×8×256` 填入距离 | 不变 |
| 4 | 扫第一条码 | 不变 | 不变 | 解出 8 个编号，查表累加 8 次 |
| 5 | 扫完所有码 | 不变 | 不变 | 堆里留下 TopK |

第 3 步是关键：表的形状 `8 × 256` 恰好等于「M 段 × 每段 ksub 个中心」，表的第 m 行对应第 m 段的 256 个距离。第 4 步查表时，第 m 个字节的编号 i 直接索引第 m 行的第 i 个距离——布局的对应关系是 `dis_table[m * ksub + i]`。

### 批量查询时表内存怎么增长

当一次传入 `nx` 条查询时，`compute_distance_tables` 分配 `nx * ksub * M` 个 float，每条查询一张独立的表。以 `nx = 32, ksub = 256, M = 8` 为例，表共 65536 个 float、约 256 KB——比主码本还大，但仍是单条查询的固定成本乘以批量大小。`pq_knn_search_with_tables` 用 `#pragma omp parallel for if (nx > 1)` 对查询并行，每条查询只读写自己那段表，互不干扰。

### 编码一条向量时的中间量

`compute_1_code` 为每段分配一个长度为 ksub 的 `distances` 临时缓冲，算完该段所有中心距离后取最小下标。这段缓冲是每段复用的——M 段依次算，不是一次分配 M×ksub。所以编码单条向量的额外内存是 ksub 个 float，与 M 无关；真正决定编码速度的是「每段算 ksub 次 dsub 维距离」的总量 `M × ksub × dsub`。

### 一次查表累加的具体数字

假设查询第 0 段到 256 个子中心的距离表里，编号 37 的距离是 0.12；第 1 段编号 200 的距离是 0.31；其余六段类似。库里一条码的 8 个字节分别是 `[37, 200, ...]`，那这条码到查询的近似平方距离就是这 8 个表值之和。整个过程没有一次 d 维浮点乘法——只有 8 次整数编号提取和 8 次浮点加法。

### 码本内存与表内存的量级

`d=128, M=8, nbits=8` 时主码本 `8×256×16 = 32768` 个 float，约 128 KB；转置码本再加一份，共约 256 KB；`sdc_table` 是 `8×256×256 = 524288` 个 float，约 2 MB。相对地，1000 万条 8 字节码是 80 MB。码本相比库数据很小，可以常驻缓存——这是查表快的物理基础。

## 关键取舍

### 取舍一：独立子空间假设换压缩比与速度

把 d 维拆成 M 段独立量化，让码本从「2^b 个 d 维中心」变成「M 个 2^nbits 个 dsub 维中心」，压缩比巨大、训练可行。代价是丢掉段间相关性，这是 PQ 误差的主要来源。**用结构化假设换取 tractability**，几乎所有近似量化都做同样的事。

### 取舍二：ADC 精度换建表成本

ADC 查询端不量化，精度比 SDC 高；代价是每条查询要算 `M × ksub × dsub` 次浮点运算建表。当查询批量很小时这笔成本占比高，当 N 很大时被摊薄。faiss 把选择权交给用户（`search` vs `search_sdc`），默认走 ADC。

### 取舍三：M 与 nbits 两个正交旋钮

`M` 控制切段粒度，`nbits` 控制每段码本大小。两者都降低误差，但代价不同：`M` 让码变长、扫描变慢，`nbits` 让码本变大、建表变贵。正交性让用户能独立调，但也意味着必须同时理解两个参数——只调一个往往到不了最优点。

### 取舍四：位打包省空间，牺牲快路径

`nbits = 8/16` 有专用的 `PQEncoder8/16` 和 SIMD 扫描，是最快路径；其他位数必须走通用位打包编码器，跨字节边界拼接，速度更慢。`code_size` 的向上取整也意味着非 8 倍数配置下码长有浪费。选 8 位不只是精度考虑，更是工程考虑。

## 边界与常见误解

**误解一：以为 PQ 码本是一张 `2^nbits` 行的大表。** 不是。是 M 张小表，每张 ksub 行、每行 dsub 维，总中心数是笛卡尔积的 `ksub^M`，但显式只存 M 张小表。这正是 PQ 能学出天文数字「有效中心数」的原因。

**误解二：以为 `nbits = 8` 时每段占一个字节是巧合。** 是刻意设计的。`code_size = (nbits*M+7)/8`，只有 nbits 为 8 或 16 才整除到每字节一段；其他位数用位打包，`PQEncoderGeneric` 跨字节拼接。

**误解三：以为查询也要先编码成码。** ADC 不做这件事。查询用原向量算距离表，只有库向量是码。误以为「两边都量化」会得出 PQ 误差很大的错误结论——那是 SDC 的行为。

**误解四：以为 `compute_distance_table` 每条库向量都重算。** 不是。表按查询算一次，尺寸 `nx × ksub × M`，扫 N 条库向量全程复用。这是 PQ 扫描快的核心。

**误解五：以为 PQ 保证重构向量接近原向量。** 不保证。PQ 训练最小化量化距离误差，子空间独立假设会丢掉段间结构；重构只是「M 个子中心拼起来」，误差取决于数据是否符合独立假设。

**误解六：以为 `M` 越大越好。** 不是。`M` 增大让误差下降、码变长、扫描累加次数变多；同时 `d % M == 0` 限制取值。到某个点后误差收益趋平而扫描成本继续涨，存在最优点。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `faiss/impl/ProductQuantizer.h` | `ProductQuantizer` | M / nbits / dsub / ksub / 码本字段声明 |
| `faiss/impl/ProductQuantizer.cpp` | `set_derived_values` | dsub、ksub、code_size 的推导与校验 |
| `faiss/impl/ProductQuantizer.cpp` | `train` | 逐段 k-means，OpenMP 并行与异常捕获 |
| `faiss/impl/ProductQuantizer.cpp` | `compute_distance_table` | 查询端预计算 M×ksub 距离表 |
| `faiss/impl/ProductQuantizer.cpp` | `search` / `pq_knn_search_with_tables` | ADC 查表累加与 TopK 堆 |
| `faiss/impl/ProductQuantizer-inl.h` | `PQEncoder8` / `PQDecoderGeneric` | 一字节快路径与通用位打包 |
| `faiss/impl/Quantizer.h` | `Quantizer` / `code_size` | 量化器基类与码长字段 |
| `faiss/IndexPQ.cpp` | `IndexPQ` / `ST_PQ` | 独立 PQ 索引的搜索模式 |
| `faiss/utils/Heap.h` | `heap_heapify` / `heap_reorder` | TopK 最大堆的初始化与排序 |

## 参考

- [faiss 官方仓库](https://github.com/facebookresearch/faiss)：`ProductQuantizer` 的定义与全部实现出处。
- [Product Quantization 原始论文（Jégou et al.）](https://hal.inria.fr/inria-00548536)：子空间量化、ADC 与 SDC 的理论基础。
- [faiss wiki: Lower memory footprint](https://github.com/facebookresearch/faiss/wiki/Lower-memory-footprint)：PQ 压缩比与参数选择的工程建议。

## 与主核 / AI 的关系

主核的列式 `vstore` 用定长记录换算术寻址，PQ 用定长码换近似距离——两者都是「用固定长度换可预测的访问模式」。五条工程启示：

1. **结构化假设要明确写出来。** PQ 的独立子空间假设既是压缩比的来源也是误差的来源。给 agent 设计近似算法时，把假设显式记录成元数据，才能解释「什么情况下会失准」。

2. **能用查表就别重复算。** 查询距离表算一次、扫 N 条复用，是 PQ 快的核心。agent 系统里凡是「一次准备、多次复用」的模式（预计算索引、缓存嵌入），都要算清准备成本与复用次数，确保摊薄成立。

3. **精度与成本的两个旋钮要正交。** `M` 换扫描速度、`nbits` 换内存，彼此独立。给系统暴露参数时，正交性比数量更重要——耦合的参数会让调参变成盲搜。

4. **快路径要在文档里点名。** `nbits = 8/16` 有 SIMD 专用路径，其他位数慢得多。若系统存在「特定配置才走快路径」的情况，必须在接口层标注，否则使用者会无意选到慢配置。

5. **非对称是常见的省算手段。** ADC 只近似一侧就拿到大部分收益：在召回系统里，「查询精确、候选近似」往往比「两边都近似」划算得多。识别哪一侧值得保留精度，是近似系统设计的关键判断。

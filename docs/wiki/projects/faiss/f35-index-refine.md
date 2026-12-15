---
project: faiss
feature: index-refine
title: IndexRefine 粗搜精排两段式：过搜候选再精确重排
page_type: feature
schema_version: 2
refs:
  - path: faiss/IndexRefine.h
    symbols: [IndexRefine, base_index, refine_index, own_fields, own_refine_index, k_factor, IndexRefineSearchParameters, IndexRefineFlat, IndexRefinePanorama]
  - path: faiss/IndexRefine.cpp
    symbols: [train, add, search, range_search, reconstruct, sa_code_size, sa_encode, sa_decode, reorder_2_heaps, compute_distance_subset, k_base, base_labels]
  - path: faiss/utils/Heap.h
    symbols: [reorder_2_heaps]
  - path: faiss/IndexFlat.h
    symbols: [compute_distance_subset]
  - path: faiss/index_factory.cpp
    symbols: [index_factory_sub]
---

# IndexRefine 粗搜精排两段式：过搜候选再精确重排

## 先讲个场景

你用 IVF-PQ 建了一个索引，内存省下来了，查询也快，但返回的前 10 个结果排序总是不太对——PQ 的近似距离把两个本该靠后的向量排到了前面。你想换回 IndexFlatL2 求精确距离，可全库几千万向量逐个算距离又太慢。

`IndexRefine` 给的是中间路线：先用便宜的近似索引（base_index）粗搜出比 k 多若干倍的候选，再用一份精确索引（refine_index）只对这批候选重算真实距离，最后重新排序截取前 k 个。粗搜快是因为它扫的量小，精排准是因为它算的是原始向量的精确距离，而精排只作用在 k 的几倍个候选上，不是全库。

你可以用工厂一行字符串拼出来：`IVF4096,PQ16,RFlat` 造一个 base 为 IVFPQ、refine 为 IndexFlat 的两段式索引；或者 `IVF4096,PQ16,Refine(IndexFlatL2)` 自己指定精排索引。旋钮 `k_factor` 决定过搜多少倍——这是这一页反复出现的参数：它既是召回的上限来源，也是精排成本的倍数。

问题是这段代码里藏着好几个容易踩的坑：候选数不足 k 时怎么办、为什么 `k_base >= k` 必须成立、精排器为什么得多存一份向量、以及 range_search 里半径为什么也要乘倍数。这一页逐个讲清。

## 一句话职责

`IndexRefine` 是把一个快速近似索引与一个精确索引串成两段的组合器：`search` 先让 `base_index` 搜出 `k_base = k * k_factor` 个候选，再从 `refine_index` 借距离计算器对候选逐个重算精确距离，最后用 `reorder_2_heaps` 按度量方向截出前 k 个；召回靠过搜倍数补，精排成本只作用在候选集上。

## 机制是什么

### 两个索引各司其职

`IndexRefine` 持有两个指针：`Index* base_index` 是「更快的、用来预选的索引」，`Index* refine_index` 是「用来精排的索引」。注释写得很直白——base 快速预选要过滤的向量，refine 负责精排。典型搭配是 base 用 IVFPQ 或 IVFFlat 这类近似索引，refine 用 IndexFlat 存原始向量算精确距离。

两个所有权开关彼此独立：`own_fields` 决定析构时是否 delete base_index，`own_refine_index` 决定是否 delete refine_index。工厂构造 `RFlat` 时把 `own_fields` 置 true，而 `IndexRefineFlat` 构造函数自己 `new IndexFlat` 并置 `own_refine_index = true`。两个开关分开，允许 base 借用外部索引而 refine 自己持有，反之亦然。

### 构造时的三项一致性校验

带参构造函数 `IndexRefine(Index*, Index*)` 从 base_index 抄 `d` 与 `metric_type`。若 refine_index 非空，它校验三件事：`base_index->d == refine_index->d`（维度一致）、`base_index->metric_type == refine_index->metric_type`（度量一致）、`base_index->ntotal == refine_index->ntotal`（条目数一致）。任一不满足就抛异常。`is_trained` 取两者的逻辑与，`ntotal` 抄自 base_index。

第三项校验说明一个重要前提：两个索引必须已经装了同样的向量集合，精排才有意义。若 refine 里少了几条向量，base 返回的候选标签在 refine 里就越界，精排会算到错误的向量。`IndexRefineFlat(base_index, xb)` 这个构造函数走的是另一条路——它先把 `xb` 里的向量 `add` 进新建的 IndexFlat，再交给基类，从而保证条目数对齐。

### k_factor 是过搜倍数的唯一来源

`k_factor` 字段默认是 1，`IndexRefineSearchParameters` 里也有一个默认 1 的 `k_factor`，可以搜索期临时覆盖。search 里算 `k_base` 的逻辑是：若 params 非空且有 `IndexRefineSearchParameters` 类型，取 `params->k_factor`；否则取成员的 `k_factor`。随后 `FAISS_THROW_IF_NOT(k_base >= k)`——倍数小于 1 意味着连用户要的 k 个候选都凑不齐，直接拒绝。`IndexRefineSearchParameters::base_index_params` 是非拥有的指针，可以透传给 base_index 调它的旋钮（比如 IVF 的 nprobe）。

### 精排靠借距离计算器，不直接读向量

精排阶段不假设 refine_index 是 IndexFlat。通用 `IndexRefine::search` 走的是 `refine_index->get_distance_computer()` 拿一个 `DistanceComputer`，对每个候选调 `(*dc)(idx)` 算查询到该候选的距离。这让 refine_index 可以是任意能提供距离计算器的索引——IVFPQ 的扫描器、SQ 的计算器都行。`IndexRefineFlat::search` 是特化版：它 `dynamic_cast` 到 `IndexFlat` 后调 `compute_distance_subset(n, x, k_base, base_distances, base_labels)`，一次性算完批量候选，少一圈虚函数调用。

### 精排只重算候选，不重排全库

这是两段式能同时快和准的根本。base_index 返回 k_base 个候选标签与近似距离，精排循环只遍历这 k_base 个标签、重算它们的精确距离。全局 Top-k 从这 k_base 个里产生——所以召回上限由 k_base 决定：真正的最近邻若没进粗搜的候选集，精排再准也找不到它。

<figure class="wiki-viz" data-viz="faiss-refine-step" data-kind="step-machine" data-title="粗搜多候选再精确重排的推进：候选数是 k 的 k_factor 倍，精排只算候选的精确距离"></figure>

## 数据结构长什么样

### 成员布局

| 成员 | 类型 | 作用 |
|---|---|---|
| `base_index` | `Index*` | 快速近似索引，粗搜产候选 |
| `refine_index` | `Index*` | 精排索引，重算候选精确距离 |
| `own_fields` / `own_refine_index` | `bool` | 两个索引各自的释放责任 |
| `k_factor` | `float` | 过搜倍数，默认 1 |
| 继承字段 | `d` / `metric_type` / `ntotal` | 抄自 base_index |

### 三类搜索参数

`IndexRefineSearchParameters` 带 `k_factor` 与 `base_index_params`。`IndexRefineFlat` 不定义自己的参数类，复用父类的。`IndexRefinePanorama` 也复用。search 入口统一 `dynamic_cast<const IndexRefineSearchParameters*>`，类型不符就抛「params have incorrect type」。`base_index_params` 的注释明确它是 non-owning——生命周期归调用方，组合索引只在本次搜索里透传它。

### 候选缓冲的两种形态

候选缓冲有两个去向，取决于是否真的过搜。当 `k == k_base`（k_factor=1 且没有搜索期覆盖）时，`base_labels` 与 `base_distances` 直接指向调用方的输出数组，零额外分配。当 `k != k_base` 时，代码 `new idx_t[n * k_base]` 与 `new float[n * k_base]` 各分配一块，用两个 `unique_ptr` 管理，搜索结束自动释放。也就是说，过搜倍数不只增加精排计算量，还增加两块 n×k_base 的临时内存——大批量查询时这笔开销不能忽略。

### 精排索引的三种实现方式

refine_index 不是一个固定类型，faiss 提供三种精排路径，各有各的数据结构要求：

| 实现 | 精排手段 | 对 refine_index 的要求 |
|---|---|---|
| `IndexRefine` | 借 `DistanceComputer` 逐个算 `(*dc)(idx)` | 任何能提供距离计算器的索引 |
| `IndexRefineFlat` | `compute_distance_subset` 批量算 | 必须能 `dynamic_cast` 到 `IndexFlat` |
| `IndexRefinePanorama` | `search_subset` 在候选集上搜 | 必须实现 `search_subset` 接口 |

第一种最通用，`IndexIVF` 的扫描器、`IndexScalarQuantizer` 的计算器都能充当精排器；第二种最快，省掉逐候选的虚函数分发；第三种支持在给定候选上做特殊重排。三者的 base 侧数据结构完全相同，区别只在第二段怎么算精确距离。

### 精排器为什么多占一份内存

`IndexRefine` 要求 refine_index 持有与 base 相同的原始向量（典型是 IndexFlat 的 fp32 codes）。base 存的是压缩码（PQ 每向量几十字节），refine 存的是原始向量（每维 4 字节）。所以两段式比单用 base 多出一整份原始向量的内存——这是「精度换内存」的反面：用额外内存换精度。索引越大，这份开销越显著。

### 独立编码接口的两段码布局

`sa_code_size()` 把两段码长相加，返回 `base_index->sa_code_size() + refine_index->sa_code_size()`。`sa_encode` 先分别把同一批向量编码进 `tmp1`（base 码）与 `tmp2`（refine 码），再按 `i * (cs1 + cs2)` 交错拷进输出缓冲：前 cs1 字节是 base 码，紧跟 cs2 字节是 refine 码。每条记录的布局固定，因此可以按偏移随机访问任意一条向量的两段码。这段结构是两段式索引能被序列化和跨索引搬运的基础——记录里同时带着粗码与精码，解码时任选其一。

<figure class="wiki-viz" data-viz="faiss-refine-relation" data-kind="graph-relate" data-title="基础索引加精排器的组合指向：IndexRefine 持有 base_index 与 refine_index 两个索引，refine 另存一份原始向量"></figure>

## 怎么实现的

### 构造把两个索引绑成一对

`IndexRefine(Index* base_index_in, Index* refine_index_in)` 的初始化列表写 `Index(base_index_in->d, base_index_in->metric_type)`，把 `base_index` 与 `refine_index` 两个指针存下来，随后把 `own_fields` 与 `own_refine_index` 都置 false。若 refine 非空，逐项校验 d、metric、ntotal，取 `is_trained = base->is_trained && refine->is_trained`。默认构造把两个指针都置空，留给反序列化填充。析构分别按两个布尔决定是否 delete。

### train 把两个索引都训一遍

`IndexRefine::train(n, x)` 依次 `base_index->train(n, x)` 与 `refine_index->train(n, x)`，最后 `is_trained = true`。两个索引吃的是同一批原始向量——base 学它的码本，refine 若无需训练（IndexFlat）则空操作。注意这里没有像 IndexPreTransform 那样的「逐段喂输出」：两段都吃原始 x，因为它们是并列关系而非串联关系。

### add 把同一批向量写进两个索引

`add(n, x)` 先断言 `is_trained`，然后 `base_index->add(n, x)` 与 `refine_index->add(n, x)`，`ntotal` 抄成 `refine_index->ntotal`。同一批向量进两份索引：base 存压缩码供快速粗搜，refine 存精确向量供重排。这就是为什么内存翻倍——不是存了两份一样的码，而是存了压缩码加原始向量两份表示。

### search 第一段：粗搜 k_base 个候选

`IndexRefine::search` 先做参数类型检查，再算 `k_base = (params ? k * params->k_factor : k * k_factor)`（取整），并检查 `k_base >= k`、两个索引非空、`k > 0`、`is_trained`，还有溢出检查 `n <= INT64_MAX / k_base`（防止 `n * k_base` 溢出 int64）。`base_index_params` 从 params 里取出透传给 base。

随后 `base_index->search(n, x, k_base, base_distances, base_labels, base_index_params)`。这一步产出的 `base_labels` 是候选标签、`base_distances` 是近似距离。若 k 与 k_base 不等，两者指向新分配的缓冲；否则直接写进调用方输出。粗搜阶段完全不知道 refine 的存在——这就是「两段解耦」。

### 候选标签的合法性校验

粗搜之后有一个循环：`for (i = 0; i < n * k_base; i++) FAISS_THROW_IF_NOT(base_labels[i] >= -1 && base_labels[i] < ntotal)`。faiss 约定搜不满时不足的槽位填 -1。这里允许 -1（表示「没有更多候选了」），但拒绝越界的正标签。这一步把 base_index 的坏输出挡在精排之前，避免拿非法标签去 refine 里算距离。

### search 第二段：并行重算候选精确距离

精排用一个 OpenMP 并行块：`#pragma omp parallel if (n > 1)`，每个线程先 `std::unique_ptr<DistanceComputer> dc(refine_index->get_distance_computer())` 借一个计算器，再 `#pragma omp for` 按查询分工。对每个查询 i：`dc->set_query(x + i * d)` 设查询向量，`ij = i * k_base`，内层对 j 从 0 到 k_base 遍历：`idx = base_labels[ij]`，若 `idx < 0` 就 `break`（候选不足，后面的都是填充），否则 `base_distances[ij] = (*dc)(idx)` 用精确距离覆盖近似距离，`ij++`。

这里有两个值得注意的细节。其一，计算器是每线程一份、在并行块外分配、块内复用——借计算器的次数等于线程数而不是查询数，省掉反复构造的开销。其二，`idx < 0` 时 break 而不是 continue：faiss 把 -1 放在候选末尾，遇到第一个 -1 就可以停，不必扫剩下的填充位。缺失的候选在这段之后会被重排逻辑自然处理。

### 重排截断按度量方向选堆

精排完成后调 `reorder_2_heaps` 把 k_base 个候选取前 k 个写回调用方的 `labels` / `distances`。度量是 `METRIC_L2` 时用 `CMax<float, idx_t>`（距离越小越好，堆顶是最大者），`METRIC_INNER_PRODUCT` 时用 `CMin<float, idx_t>`（相似度越大越好，堆顶是最小者），其他度量直接抛「Metric type not supported」。这个二选一与 IndexFlat 的 Top-K 方向一致——`is_similarity_metric` 的判定在这里被硬编码成两个分支。

`reorder_2_heaps` 位于 `faiss/utils/Heap.h`，它接收两组堆（一组来自 base 的候选、一组精排后的结果），按比较器把最优的 k 个挑出来。

### IndexRefineFlat 的特化：批量算候选距离

`IndexRefineFlat::search` 前半段与通用版几乎逐字相同——同样的 k_base 计算、同样的合法性校验、同样的缓冲分配。差别只在精排：它 `auto rf = dynamic_cast<const IndexFlat*>(refine_index)` 并断言成功，然后 `rf->compute_distance_subset(n, x, k_base, base_distances, base_labels)` 一次性把 n×k_base 个候选的精确距离算进 base_distances。`compute_distance_subset` 是 IndexFlat 的批量接口，按标签数组从 codes 里取向量算距离，比逐个 `(*dc)(idx)` 少一层虚函数分发。

这也是为什么 refine_index 必须是 IndexFlat 才能走这条路——dynamic_cast 失败就抛异常。工厂里的 `RFlat` 走的正是这个特化版。

### IndexRefinePanorama：用 search_subset 精排

`IndexRefinePanorama::search` 是第三种精排法。它总是分配 `n * k_base` 的候选缓冲（不复用调用方输出），粗搜后调 `refine_index->search_subset(n, x, k_base, base_labels, k, distances, labels)`——把候选标签交给精排索引自己搜出前 k 个。这支持 Panorama 风格的重排（精排索引可在给定候选集上做特殊处理），而不再由 IndexRefine 自己算距离。`search_subset` 是 Index 的一个可选接口，并非所有索引都实现。

### range_search 把半径也乘倍数

`IndexRefine::range_search` 不走 k_factor 的候选数路子，而是放大半径：`base_radius = radius * kf`（kf 是 params 里的或成员的 k_factor），然后 `base_index->range_search(n, x, base_radius, result, base_index_params)`。base 在放大后的半径里找所有候选，精排阶段重算它们的精确距离（`result->distances[j] = (*dc)(label)`），最后做一次精确过滤：保存旧的 `lims`，遍历每条查询的结果，按 `is_similarity` 选 `CMin::cmp` 或 `CMax::cmp` 判断精确距离是否仍在原半径内，只把命中的写入压缩后的输出并更新 `lims`。

注释解释了为什么放大半径只影响召回不影响正确性：最终结果还要按精确半径过滤一遍，所以 base 放宽搜到的「假阳性」会被剔除。放大半径只是让真正的近邻有机会进入候选集。用户要自己按度量选合适的 k_factor——这里代码不改符号，只是简单相乘。

### reconstruct 路由到精排器

`reconstruct(key, recons)` 直接 `refine_index->reconstruct(key, recons)`。原因很自然：refine 存的是原始向量，重建要还原原向量就该问它；base 存的是压缩码，重建出来是近似值。这个路由让 `IndexRefine` 对外表现得像一个能精确重建的索引。

### sa_code_size 与两段码交错存储

独立编码接口把两段码拼成一条记录。`sa_code_size()` 返回 `base_index->sa_code_size() + refine_index->sa_code_size()`。`sa_encode` 先分别把同一批向量编码进 `tmp1`（base 码）与 `tmp2`（refine 码），再按 `i * (cs1 + cs2)` 交错拷进输出：前 cs1 字节是 base 码，紧跟 cs2 字节是 refine 码。

`sa_decode` 只取后半段：从每条记录偏移 `cs1 + cs2` 处跳过 base 码，把 refine 码拷进 `tmp2`，再 `refine_index->sa_decode(n, tmp2.get(), x)`。注释明确「假设 refine_index 更准确」——解码选精排器那半段，因为它更接近原始向量。base 码那半段在解码时被跳过，但仍占存储空间。

### 工厂字符串怎么拼出来

`index_factory.cpp` 里有三个相关分支，都在括号处理之前。`(.+),RefinePanorama\\((.+)\\)` 匹配后 `new IndexRefinePanorama(...)`。`(.+),RFlat` 或 `(.+),Refine\\((.+)\\)` 匹配后：先 `index_factory_sub(d, sm[1].str(), metric)` 造 filter_index（base），若有第三段就 `index_factory_sub(d, sm[2].str(), metric)` 造 refine_index 并 `new IndexRefine(base, refine)`、`own_refine_index = true`；否则 `new IndexRefineFlat(base, nullptr)`。最后统一 `index_rf->own_fields = true`。

注意 refine 子索引的维度用的是同一个 `d`——因为 base 与 refine 必须同维，factory 不会替你降维。`IVF4096,PQ16,RFlat` 因此造出 16 字节 PQ 码的 base 加 fp32 原始向量的 refine，两者同维。

### 与 IndexPreTransform 的分工要分清

`IndexRefine` 与 `IndexPreTransform` 都是组合器，但方向不同。PreTransform 是串联的流水线：变换的输出喂给内层索引，二者维度可以不同。IndexRefine 是并联的双索引：base 与 refine 吃同一份原始向量、同维同度量，只是精度不同。前者解决「先变换再检索」，后者解决「先粗搜再精排」。两者还能叠加——把 `IndexPreTransform` 作为 base 塞进 `IndexRefine`，让查询先过变换链再粗搜，refine 仍用原始向量。

<figure class="wiki-viz" data-viz="faiss-refine-curve" data-kind="curve-plot" data-title="过搜倍数增加时召回上升而精排成本线性增长：k_factor 的拐点取舍"></figure>

## 一次操作里数据怎么变

`IVF4096,PQ16,RFlat` 索引，k=10、k_factor=5，k_base=50。

`add` 阶段：一批向量同时进 base（IVFPQ，切成 16 段各量化成字节）与 refine（IndexFlat，原样存 fp32）。ntotal 同步为条目数。内存里多出一整份原始向量。

一次 `search(q, 10)`：base 在探查桶里扫出 50 个候选标签与 PQ 近似距离。若只找到 30 个（桶里没那么多向量），后 20 个标签填 -1。合法性校验通过（标签都在 [-1, ntotal)）。精排阶段对前 30 个候选各算一次 `(*dc)(idx)` 精确距离，遇到第 31 个标签 -1 就 break。最后 `reorder_2_heaps` 从这 30 个里按 L2 距离取最小的 10 个写回输出。精排实际只算了 30 个距离，而不是 50 个——缺失的候选不会浪费计算。

一次 `range_search(q, radius)`：base_radius = radius × 5，base 在这个放大半径里返回一批候选，精排逐个重算精确距离，再按原 radius 过滤掉落入放大圈但不在精确圈里的假阳性，输出变长结果集。

### 构造期的三项校验如何生效

`IndexRefine(base, refine)` 构造时逐项比 `d`、`metric_type`、`ntotal`。若 refine 是 IndexFlat 且条目数与 base 不一致，直接抛异常——这挡住了「base 返回的候选标签在 refine 里越界」这类静默错误。`IndexRefineFlat(base, xb)` 这个特化构造走另一条路：先 `new IndexFlat(base->d, base->metric_type)`，再把传入的 `xb` 用 `refine_index->add(base->ntotal, xb)` 装进去，保证条目数天然对齐。工厂里的 `RFlat` 走的是 `IndexRefineFlat(base, nullptr)`——构造时 base 为空，add 阶段两边同步写入。

### 搜索期参数覆盖的优先级

若调用方传的是 `IndexRefineSearchParameters`，倍数取 `params->k_factor` 而不是成员 `k_factor`，同时 `params->base_index_params` 透传给 base（比如给 IVF 设 `nprobe`）。若传的是别的类型（例如直接传 `SearchParametersIVF`），`dynamic_cast` 返回空，代码走成员的 `k_factor` 且把整个指针原样透传给 base。这个优先级让「默认倍数写在索引里、单次查询临时覆盖」成为可能，也让误传参数类型时报错而不是静默忽略。

### 并行精排的线程分工

精排的 `#pragma omp parallel if (n > 1)` 块里，每个线程各自借一个 `DistanceComputer`——借的次数等于线程数而非查询数，因为计算器在并行块外分配、块内复用。`#pragma omp for` 按查询 i 分工，每个查询内层按 k_base 遍历候选。当 n=1 时不开并行，所有精排落在单线程；当 n 远大于线程数时，距离计算近似线性加速。这个分工决定了批量查询比单条查询更能摊薄精排的固定开销。

## 关键取舍

**用 k_factor 把召回与成本显式交给调用方。** 倍数越大，真正近邻进入候选集的概率越高，但精排要算的距离数按倍数线性增长。库不替你决定倍数——这是 faiss 一贯的「旋钮显式」哲学。

**多存一份原始向量换精确重排。** base 用压缩码省内存，refine 用原始向量换精度。这个取舍在内存敏感场景很痛：索引体积接近翻倍。若内存不够，只能放弃 refine 或选更省的精排器。

**两段解耦让任意索引可组合。** base 与 refine 只靠标签对接，base 可以是 IVF/HNSW/PQ 任意近似索引，refine 只要能提供 DistanceComputer 或 search_subset。代价是构造期三项一致性校验必须由库保证，否则标签会在两段之间失配。

**精排并行按查询分工。** DistanceComputer 每线程一份、候选按 k_base 内层循环，n 条查询并行、每条内串行。查询数少（n=1）时没有并行收益，精排成本全落在单线程上。

## 边界与常见误解

- **k_factor 不能小于 1。** `k_base >= k` 是硬断言，倍数小于 1 直接抛异常——连用户要的 k 个候选都凑不齐，精排无意义。
- **召回上限由 k_base 决定，不是由精排决定。** 真正的最近邻若没进 base 的 k_base 个候选，精排再准也找不到。调大 k_factor 是提召回的唯一手段；精排只修正候选内部的排序。
- **候选不足时按现有返回，不补齐。** 库小时 base 返回不足 k_base 个候选，不足位填 -1；精排遇到 -1 就 break，重排从有效候选里取前 k。若有效候选还不到 k，输出里会留 -1。
- **refine_index 必须同维同度量同条目数。** 构造期的三项校验拒绝不一致。维度不同无法算距离，度量不同排序方向会反，条目数不同标签会越界。
- **精排器多占一份内存。** refine 存原始向量，base 存压缩码；两段式比单用 base 多出一整份原始向量的空间。
- **度量只支持 L2 与内积。** 重排分支只有 `METRIC_L2` 与 `METRIC_INNER_PRODUCT`，其他度量抛「Metric type not supported」。range_search 的过滤方向也只按 `is_similarity` 二选一。
- **sa_decode 丢掉 base 码。** 两段码都存，但解码只用 refine 那半段，base 码在解码时被跳过——它仅供 sa_encode 的完整记录使用。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `faiss/IndexRefine.h` | `IndexRefine` | 两段式组合器主体、k_factor 与两个指针 |
| `faiss/IndexRefine.cpp` | `search` | 粗搜 k_base 候选、精排重算、重排截断 |
| `faiss/IndexRefine.cpp` | `range_search` | 半径乘倍数、精排后精确过滤 |
| `faiss/IndexRefine.cpp` | `sa_encode` / `sa_decode` | 两段码交错存储、只用 refine 段解码 |
| `faiss/utils/Heap.h` | `reorder_2_heaps` | 按度量方向从候选里取前 k |
| `faiss/index_factory.cpp` | `index_factory_sub` | RFlat / Refine / RefinePanorama 工厂分支 |

## 参考

- [faiss 源码仓库](https://github.com/facebookresearch/faiss)
- [faiss Wiki：Faiss indexes](https://github.com/facebookresearch/faiss/wiki/Faiss-indexes)
- [PQ 原始论文（Jégou et al.）](https://hal.inria.fr/inria-00548536)
- [faiss 粗搜精排讨论（GitHub Issues）](https://github.com/facebookresearch/faiss/issues)

## 与主核 / AI 的关系

**与主核的关系**：`IndexRefine` 对应主核里「两级检索 + 回表精排」的查询计划——先在便宜的索引上定位候选，再回堆取原始行做精确判定。区别是主核把执行计划与代价用 SQL 的 EXPLAIN ANALYZE 暴露出来，faiss 的 k_base 与精排成本藏在 C++ 循环里，调用方得自己算这笔账。两段式「多存一份原始数据换精度」也对应主核的回表：索引里存指针，精确判定要回堆页取 tuple。

**与 AI 工程的关系**：其一，粗搜精排是检索系统的通用范式，召回与精度用两个独立阶段分别优化。其二，过搜倍数这类旋钮要显式暴露并说明代价——召回上限由它决定，不是由精排决定。其三，候选不足时的退化行为要定义清楚（补 -1、遇 -1 停止、按现有返回），否则边界场景静默出错。其四，组合对象要求被组合的两段在数据口径上一致（同维、同度量、同条目数），构造期校验比运行期崩溃更可取。其五，「多存一份原始数据」是精度换内存的显式代价，agent 报告检索质量时必须一并报告这份开销。

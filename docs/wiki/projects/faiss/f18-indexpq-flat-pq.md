---
project: faiss
feature: indexpq-flat-pq
title: IndexPQ 独立乘积量化索引：平铺码、全表 ADC 与 TopK
page_type: feature
schema_version: 2
refs:
  - path: faiss/IndexPQ.h
    symbols: [IndexPQ, SearchParametersPQ, Search_type_t, ST_PQ, IndexPQStats]
  - path: faiss/IndexPQ.cpp
    symbols: [IndexPQ, train, search, sa_encode, sa_decode, search_core_polysemous]
  - path: faiss/IndexFlatCodes.cpp
    symbols: [IndexFlatCodes, add, reset, ntotal]
  - path: faiss/impl/ProductQuantizer.h
    symbols: [ProductQuantizer, M, nbits, dsub, ksub, code_size]
  - path: faiss/impl/ProductQuantizer.cpp
    symbols: [compute_code, compute_codes, compute_distance_table, pq_knn_search_with_tables, decode]
  - path: faiss/utils/Heap.h
    symbols: [float_maxheap_array_t, float_minheap_array_t, heap_heapify, heap_reorder]
---

# IndexPQ 独立乘积量化索引：平铺码、全表 ADC 与 TopK

## 先讲个场景

你手上有一百万条 128 维向量，想做近邻搜索，但机器内存只够放下一百万条 16 字节的码——原向量一条就要 512 字节，根本装不下。你不想引入 IVF 的粗聚类，也不想为了「训练粗量化器 + 分桶」多一层调参；你要的就是最简单的一件事：把每条向量压成一段定长码，平铺着全存下来，查询时把整张码表扫一遍，把最近的 k 条交出来。

`IndexPQ` 就是这个需求的最小答案。它是 `IndexFlatCodes` 的直接子类，底层挂一个 `ProductQuantizer`：训练时把 d 维切成 M 段、每段各自 k-means 学出 `ksub` 个子中心；入库时每条向量编码成 M 个字节（8 位情形）的定长码，按顺序塞进 `codes` 连续数组；查询时先把「查询向量到每个子中心的距离」算成一张 `M × ksub` 的 ADC 表，然后逐条码查表累加得到近似距离，用最大堆维护 TopK。

三个问题随之而来。第一，码在内存里到底怎么排——为什么它比 Flat 小一个数量级？第二，全表扫描要一百万条码，为什么没有因为「逐条算 d 维距离」而慢得不可接受？第三，这套方案牺牲了什么——`PQ16` 和 `PQ8` 的精度差多少、内存又差多少？这一页把 `IndexPQ` 从码布局到 ADC 扫描再到精度取舍的链路讲透。

## 一句话职责

`IndexPQ` 是一个不带倒排的乘积量化索引：它继承 `IndexFlatCodes`，用 `ProductQuantizer` 把每条向量压成 `code_size = ceil(M × nbits / 8)` 字节的码平铺存储，查询时对全库码表做 ADC（非对称距离计算）——先为查询算一张子中心距离表，再逐码查表累加近似距离，靠 `float_maxheap_array_t`/`float_minheap_array_t` 维护全局 TopK，默认搜索模式是 `ST_PQ`。

## 机制是什么

### 从 IndexFlatCodes 继承来的平铺存储

`IndexPQ` 的类声明只有一行关键继承：`struct IndexPQ : IndexFlatCodes`。`IndexFlatCodes` 提供两个核心成员：`size_t code_size` 和 `MaybeOwnedVector<uint8_t> codes`。`codes` 是一块连续缓冲，长度为 `ntotal * code_size`，第 i 条向量的码就在 `codes.data() + i * code_size`。`IndexPQ` 构造函数做两件事：`pq(d_in, M, nbits)` 初始化量化器，然后把 `code_size = pq.code_size`。

这条继承链决定了 `IndexPQ` 的入库路径完全复用 `IndexFlatCodes::add`：先 `FAISS_THROW_IF_NOT(is_trained)`，再把 `codes` 扩容到 `(ntotal + n) * code_size`，调 `sa_encode(n, x, codes.data() + ntotal * code_size)` 把新向量编码到尾部，最后 `ntotal += n`。`IndexPQ::sa_encode` 只有一行 `pq.compute_codes(x, bytes, n)`——把编码这件事整个委托给 `ProductQuantizer`。所以 `IndexPQ` 自己没有入库逻辑，它只是一个「码本 + 码数组 + 搜索算法」的组合。

### 码长从哪里来：M 段 × nbits 位

`ProductQuantizer` 在 `set_derived_values` 里推导三个数：`dsub = d / M`（每段维度，要求 d 能被 M 整除）、`ksub = 1 << nbits`（每段的子中心数）、`code_size = (M * nbits + 7) / 8`。nbits = 8 时每段正好一字节，一条码就是 M 字节——这就是索引描述串 IVF4096,PQ16 里「PQ16」的含义：每条向量 16 字节。

拿 d = 128、M = 16、nbits = 8 算：原向量 `128 × 4 = 512` 字节，PQ 码 `16` 字节，压缩 32 倍。一百万条从 512 MB 降到 16 MB——这正是场景里「内存只够放码」的由来。代价是有损：每条向量被 16 个子中心近似，每个子中心管 8 维（dsub = 128/16 = 8）里的 256 种取值之一。

### ADC：非对称距离怎么算

查询时 `IndexPQ::search` 在 `ST_PQ` 默认分支里按度量分两条：METRIC_L2 走 `pq.search(x, n, codes.data(), ntotal, &res, true)`，内积走 `pq.search_ip`。两者内部都是「先算表、后扫码」：

1. `compute_distance_tables(nx, x, dis_tables.get())` 为每条查询算一张 `nx × ksub × M` 的表，表项 t[m][c] 是查询第 m 段到第 m 段第 c 个子中心的平方距离。
2. `pq_knn_search_with_tables` 把表喂给逐码扫描循环：第 j 条码的第 m 个字节给出子中心编号 c，查 t[m][c] 累加 M 次得到近似距离。
3. 用 `float_maxheap_array_t`（L2）或 `float_minheap_array_t`（内积）维护 TopK，扫一条码更新一次堆顶。

之所以叫「非对称」（asymmetric），是因为查询端保留原始 float 向量、库端只有码——两边不在同一个空间里，不能直接算距离，只能通过「查询到子中心」的表来近似「查询到库向量」。对称版本 SDC 会把查询也编码成码，用 `pq.search_sdc` 算码到码的距离，那是 `ST_SDC` 分支的事。

### 距离表只算一次、扫全库只查表

ADC 的加速核心是「表复用」。算一张 `M × ksub` 表的成本是 `M × ksub × dsub` 次浮点运算——M=16、ksub=256、dsub=8 约 3.3 万次，对一条查询是一次性成本。之后扫一百万条码，每条只做 M=16 次表查找加 16 次加法，没有任何 128 维浮点距离运算。对比 Flat 索引每条要算 128 维 L2，PQ 全扫的常数小得多——这就是「PQ 全扫为什么还快」的答案：不是扫得少，是每条扫得便宜。

### 搜索模式的四张牌

`IndexPQ::Search_type_t` 枚举了六种模式，分三组。`ST_PQ` 是默认 ADC；`ST_SDC` 是对称距离；`ST_HE` / `ST_generalized_HE` 是纯汉明距离（要求 `encode_signs`）；`ST_polysemous` / `ST_polysemous_generalize` 是汉明粗筛 + PQ 精排的组合。`search_core_polysemous` 是组合模式的实现：先算 PQ 距离表，用 `compute_code_from_distance_table` 得到查询码，按 `polysemous_ht` 阈值做汉明预筛，命中后再累加 PQ 距离——用 `n_hamming_pass` 统计预筛通过的码数。

本页聚焦默认的 `ST_PQ` 全扫路径，其余模式在「边界」一节点到为止——它们共享同一份 `codes` 平铺数组，只是估距函数不同。

### 它不解决什么

不建倒排、不分桶：查询必须扫全部 `ntotal` 条码，`ncode += n * ntotal` 是实打实的全表代价。不保证精确：ADC 是有损近似，`reconstruct` 用子中心拼接近似原向量，误差来自每段子中心替换。不做线程安全：`IndexPQStats` 的注释写明内部多线程安全，但同一索引被多个线程同时 `search` 不安全。不支持 `IDSelector`：参数里带 `sel` 会抛 `selector not supported`（见 `search` 的 `FAISS_THROW_IF_MSG`）。

<figure class="wiki-viz" data-viz="faiss-indexpq-codes-layout" data-kind="struct-layout" data-title="PQ 码平铺存储：每条向量一行码、行长等于段数 M"></figure>

## 数据结构长什么样

### IndexPQ 的字段

```cpp
struct IndexPQ : IndexFlatCodes {
    ProductQuantizer pq;
    bool do_polysemous_training = false;
    PolysemousTraining polysemous_training;
    enum Search_type_t { ST_PQ, ST_HE, ST_generalized_HE,
                         ST_SDC, ST_polysemous, ST_polysemous_generalize };
    Search_type_t search_type = ST_PQ;
    bool encode_signs = false;
    int polysemous_ht;
};
```

| 字段 | 作用 |
|---|---|
| `pq` | 乘积量化器，持有子中心表与 `M`/`nbits`/`dsub`/`ksub`/`code_size` |
| `code_size`（继承自 `IndexFlatCodes`） | 每条码字节数，构造时从 `pq.code_size` 拷贝 |
| `codes`（继承自 `IndexFlatCodes`） | `ntotal * code_size` 的连续码缓冲 |
| `search_type` | 搜索模式，默认 `ST_PQ` |
| `polysemous_ht` | 多义搜索的汉明阈值，初值 `nbits * M + 1` |
| `encode_signs` | 只用于查询：把查询编码成符号位而非 PQ 码 |

### 码数组布局

设 `ntotal = 4`、`M = 16`、`nbits = 8`，`codes` 是 64 字节的连续缓冲：

| 字节区间 | 归属 | 内容 |
|---|---|---|
| `[0, 16)` | 第 0 条向量 | 16 个子中心编号，每字节一段 |
| `[16, 32)` | 第 1 条向量 | 同上 |
| `[32, 48)` | 第 2 条向量 | 同上 |
| `[48, 64)` | 第 3 条向量 | 同上 |

第 i 条向量的第 m 段子中心编号就是 `codes[i * code_size + m]`（nbits=8 时）。`sa_encode` 把一条 float 向量变成 M 个字节，`pq.compute_codes` 内部按 `M` 个 `dsub` 维子段各自调 `compute_code` 找最近子中心。这个布局与 `IndexFlat` 的 `codes`（每条 `4*d` 字节的原始 float）同构——都用 `ntotal * code_size` 的连续缓冲，只是 `code_size` 从 `4*d` 变成了 M。

### ProductQuantizer 的派生量

| 量 | 公式 | 例（d=128, M=16, nbits=8） |
|---|---|---|
| `dsub` | `d / M` | 8 |
| `ksub` | `1 << nbits` | 256 |
| `code_size` | `(M * nbits + 7) / 8` | 16 |
| `centroids` | `M × ksub × dsub` 个 float | 16×256×8 = 32768 个 |
| ADC 表 | `M × ksub` 个 float | 4096 个 |

子中心表本身占 32768 × 4 = 128 KB——与库大小无关，一百万条码和一万条码共享同一张表。这是 PQ 的另一个关键点：**码本成本固定，库越大摊得越薄**。

### codes 数组的三层不变量

平铺存储之所以能被 `IndexFlatCodes` 的通用方法直接复用，是因为它守住了三条不变量。第一，`codes.size() == ntotal * code_size` 恒成立——`add` 里先 resize 再写、写完才累加 `ntotal`，`reset` 里同时清零两者，任何时刻两者都对得上。第二，第 i 条码的起点是 `i * code_size`，没有额外头部、没有对齐填充——这使 `pq.search` 可以直接把 `codes.data()` 当扁平数组扫，把每条码的偏移交给循环算。第三，码长在构造期由 `pq.code_size` 一次定死，之后不随库内容变化——所以 `sa_encode` 与 `sa_decode` 能对称地按同一布局读写。

这三条不变量也解释了为什么 `IndexPQ` 不能支持逐条删除：没有像倒排表那样的「桶内偏移」可供 O(1) 摘除，删一条要么整体重排 `codes`、要么引入墓碑并在扫描时跳过。faiss 选择不做这件事——`IndexPQ` 的定位是批量建库、只读查询，与倒排家族的 `DirectMap` 删除能力是两回事。

### 从 codes 偏移到子中心编号

寻址链条只有三步：`codes[i * code_size + m]` 取出第 i 条第 m 段的编号 c（nbits=8 时是直接的一字节），再用 `c` 去索引第 m 段的子中心 `centroids[m * ksub * dsub + c * dsub ...]`，或去索引查询距离表 `dis_table[m * ksub + c]`。前一条路径用于 `sa_decode` 重构，后一条用于 ADC 估距。两条路径共用同一个编号 c——这正是「查表距离与重构向量自洽」的结构性保证：改了子中心表，两条路径同时变。

nbits 不是 8 的倍数时布局会绕一层：`PQEncoderGeneric` / `PQDecoderGeneric` 用位移把多个段编号挤进同一字节，`code_size = (M * nbits + 7) / 8` 向上取整。这时 `codes[i * code_size + m]` 不再是「第 m 字节」，而是要经过位偏移才能取出第 m 段编号。默认 8 位路径因为一字节一段，走的是 `PQEncoder8` 快路径，没有这层开销。

### 距离表与码数组的分工

| 数据块 | 大小（示例） | 谁写 | 谁读 | 生命周期 |
|---|---|---|---|---|
| `codes` | `ntotal * M` 字节 | `add` → `sa_encode` | `search` 扫码、`sa_decode` 重构 | 随入库增长 |
| `pq.centroids` | `M*ksub*dsub*4` 字节 | `pq.train` | 建 ADC 表、`sa_decode` | 训练后只读 |
| `dis_tables` | `nx*ksub*M` 个 float | 每次 `search` | `pq_knn_search_with_tables` | 单次查询 |
| TopK 堆 | `n*k` 个距离与标签 | 扫描循环 | 调用方读取 | 单次查询 |

这张表把「哪些数据随库长大、哪些是一次性成本」分得很清楚：`codes` 是唯一与 `ntotal` 成正比的块，子中心表固定，查询表与堆只和查询批量 `n`、TopK 的 `k` 有关。理解这个分工，就能解释 PQ 为什么适合「大库、小码本、多次查询」的场景——固定成本被摊薄，增长成本只有那一行行紧凑的码。

### SearchParametersPQ 与统计

`SearchParametersPQ` 只有两个字段：`search_type` 与 `polysemous_ht`，作为 `search` 的最后一个参数传入，不进索引存储；为 `nullptr` 时用 `this->search_type` 与 `this->polysemous_ht`。`IndexPQStats indexPQ_stats` 是全局统计：`nq` 累计查询数、`ncode` 累计扫描码数、`n_hamming_pass` 累计多义预筛通过数。它是进程级单例，不是每个索引一份——两个 `IndexPQ` 实例的统计会加在一起。

<figure class="wiki-viz" data-viz="faiss-indexpq-adc-reuse" data-kind="trace-path" data-title="全表 ADC 扫描中距离表的一次计算与逐码复用"></figure>

## 怎么实现的

### 第一步：构造——从量化器抄码长，并把训练状态置 false

`IndexPQ::IndexPQ(int d_in, size_t M, size_t nbits, MetricType metric)` 的初始化列表是 `IndexFlatCodes(0, d_in, metric), pq(d_in, M, nbits)`，函数体里 `is_trained = false`、`code_size = pq.code_size`、`search_type = ST_PQ`、`polysemous_ht = nbits * M + 1`、`do_polysemous_training = false`。默认构造函数走另一条路，先置 METRIC_L2 与 `is_trained = false`，`polysemous_ht` 从 `pq.nbits * pq.M + 1` 算——此时 M/nbits 都还是 0，但对象之后由反序列化填充。

### 第二步：训练——把 d 维切成 M 段各自 k-means

`IndexPQ::train` 默认分支只有一句 `pq.train(n, x)`，收尾 `is_trained = true`。`ProductQuantizer::train` 内部把训练数据按段切开，每段独立跑 `Clustering` k-means 学 `ksub` 个子中心，结果写进 `centroids`。`do_polysemous_training = true` 时走另一条：从 `n` 条里留 `min(ntrain_permutation, n/4)` 条做多义训练，其余给 `pq.train`，再调 `polysemous_training.optimize_pq_for_hamming` 调整子中心使码的汉明距离与欧氏距离更相关。

训练只影响 `pq` 的子中心表，`codes` 数组此时还是空的——`IndexPQ` 把「学码本」和「存码」彻底分成两个阶段。

### 第三步：入库——复用 IndexFlatCodes::add 的先验后写

`IndexPQ` 没有重写 `add`，走的是 `IndexFlatCodes::add`：守卫 `is_trained` → `n == 0` 短路 → `codes.resize((ntotal + n) * code_size)` → `sa_encode` 写到尾部 → `ntotal += n`。`sa_encode` 委托 `pq.compute_codes`，后者按 `product_quantizer_compute_codes_bs`（默认 256K）分块并行，每块内调 `compute_code` 逐段找最近子中心。写入位置是 `codes.data() + ntotal * code_size`，与 `ntotal` 严格对齐——这就是为什么 `codes` 必须是连续缓冲而不是链表：追加只需要一次 resize 和一次顺序写。

`reset` 同样继承：`codes.clear()`、`ntotal = 0`，但不动 `is_trained`——码本还在，清空的只是库内容。

### 第四步：查询入口——两层守卫与参数分派

`IndexPQ::search` 开头依次查 `k > 0`、`is_trained`（不带 MSG，报 `Error: 'is_trained' failed`），然后处理 `iparams`：`dynamic_cast<const SearchParametersPQ*>` 失败抛 `invalid search params`，带 `sel` 抛 `selector not supported`。之后按 `param_search_type` 分三组：ST_PQ 走 ADC，多义组走 `search_core_polysemous`，码到码组（ST_SDC/ST_HE/ST_generalized_HE）先编码查询码再调相应距离核。

### 第五步：ST_PQ 全扫——算表一次、逐码累加、堆里保 TopK

L2 分支构造 `float_maxheap_array_t res = {n, k, labels, distances}`，调 `pq.search(x, n, codes.data(), ntotal, &res, true)`。后者内部：

1. `compute_distance_tables(nx, x, dis_tables.get())` 填 `nx × ksub × M` 的表，`compute_distance_table` 对第 m 段的 ksub 个子中心各算一次 `dsub` 维平方距离。
2. `pq_knn_search_with_tables<CMax<float, int64_t>>` 扫描循环：对每条查询、每条库码，取第 m 个字节的子中心编号 c，累加 `dis_table[m * ksub + c]`，M 次后得到近似距离；`heap_replace_top` 比较堆顶，命中就替换。
3. 内积分支用 `CMin` 模板与 `float_minheap_array_t`，方向相反（相似度越大越近）。

扫完更新 `indexPQ_stats.nq += n`、`ncode += n * ntotal`——后者正好等于「查询数 × 全库码数」，说明这是全表扫描，没有任何剪枝。

### 第六步：解码——用子中心拼接近似原向量

`sa_decode` 委托 `pq.decode(bytes, x, n)`：第 j 段取码里的子中心编号 c，把 `centroids[j * ksub * dsub + c * dsub ...]` 拷到第 j 段 dsub 个维度。拼接起来的向量是原向量的有损近似——每段被该段的代表子中心替换。`IndexPQ` 没有 `reconstruct` 重写，走 `IndexFlatCodes::reconstruct` 的默认实现（调 `sa_decode`），所以重构就是这段拼接。

### 第七步：多义模式——汉明预筛 + PQ 精排

`search_core_polysemous` 要求 `pq.nbits == 8`（`FAISS_THROW_IF_NOT`），`polysemous_ht == 0` 时兜底为 `nbits*M+1`。它复用同一张 PQ 距离表，用 `compute_code_from_distance_table` 从表反推出查询码，然后按汉明阈值预筛：码的汉明距离 ≤ 阈值的才做 PQ 距离累加，命中数记进 `n_hamming_pass`。这是一种「粗筛降候选、精排保精度」的两级策略，但共享的还是那份平铺 `codes` 数组——模式切换不改存储，只改估距路径。

<figure class="wiki-viz" data-viz="faiss-indexpq-flat-vs-pq" data-kind="state-diff" data-title="Flat 与 PQ 同维度下的码长与误差对照：拿精度换空间"></figure>

## 一次操作里数据怎么变

拿 `d = 128`、`M = 16`、`nbits = 8`、`ntotal = 1000000`、一条查询看完整流程。

| 步 | 动作 | `codes` 字节数 | `pq` 子中心表 | ADC 表 | 堆内容 |
|---|---|---|---|---|---|
| 0 | 构造 | 0 | 空（未训练） | — | — |
| 1 | `train(100000, x)` | 0 | 16×256×8 float = 128 KB | — | — |
| 2 | `add(1000000, x)` | 16 MB | 不变 | — | — |
| 3 | `search(1, q, 10)` 建表 | 不变 | 只读 | 16×256 float = 16 KB | 空堆初始化 |
| 4 | 扫第 1 条码 | 不变 | 不变 | 复用 | 堆里 1 个候选 |
| 5 | 扫第 1000000 条码 | 不变 | 不变 | 复用 | 堆里 10 个最优候选 |

第 1 步后 `pq` 的 128 KB 子中心表固定下来，之后所有步骤只读它。第 2 步把一百万条向量变成 16 MB 的码——第 i 条占 `[i*16, (i+1)*16)`。第 3 步的 16 KB ADC 表算一次，第 4、5 步全程复用：每条码读 16 个字节、查 16 次表、累加 16 次，堆顶只保留当前最优 10 个。

### 内存账本：Flat 与 PQ 的数量级差

| 索引 | 单条码长 | 100 万条 | 码本 | 查询时每条成本 |
|---|---|---|---|---|
| `IndexFlatL2` | `4*d = 512` B | 512 MB | 无 | 128 维平方距离 |
| `PQ16`（索引描述串 M=16,nbits=8） | `M = 16` B | 16 MB | 128 KB 固定 | 16 次查表 + 16 次加 |
| `PQ8`（索引描述串 M=8,nbits=8） | `M = 8` B | 8 MB | 64 KB 固定 | 8 次查表 + 8 次加 |

M 从 16 降到 8，内存再减半，但每条向量只剩 8 个子中心（各管 16 维），近似更粗——这就是「码长与误差同时变化」的具体含义。

### 一次搜索里三个量的稳定性

扫全表时，`codes`（库）、`pq.centroids`（码本）、`dis_tables`（查询表）三块数据各司其职：库码只读、码本只读、查询表在扫描期间不变。唯一被写的是 TopK 堆——`heap_replace_top` 比较新距离与堆顶，命中才替换。这种「三读一写」的访问模式对缓存友好：查询表 16 KB 能装进 L1/L2，扫码时表一直在缓存里，只有顺序读的 16 MB 码流在动。

### 扫描代价与 ntotal 线性

`indexPQ_stats.ncode += n * ntotal` 把全表扫描的成本显式记下来。一条查询扫一百万条码，每条 16 次查表——1600 万次表查与加法。对比 Flat 的一百万条 × 128 维 = 1.28 亿次浮点运算，PQ 的算术量小一个数量级。但代价是近似：查表累加的是「查询到子中心」的距离，不是「查询到真实库向量」的距离，误差来自子中心替换。

### 批量查询时的表复用边界

`pq.compute_distance_tables(nx, x, ...)` 一次为 `nx` 条查询各算一张表，表大小是 `nx * ksub * M`。`nx` 增大时表按查询数线性增长——一百条查询就是 1.6 MB，仍远小于 16 MB 的库码，但不再能全部塞进 L1。扫描循环按查询逐块处理，一张表配一条查询扫完整库，扫完再换下一条。`pq_knn_search_with_tables` 的模板参数 `CMax` / `CMin` 只决定堆的排序方向，不改变表复用的结构——内积路径 `pq.search_ip` 与 L2 路径共享同一套「建表 + 扫码 + 累加」骨架。

### 统计量的累加时机

`nq += n`、`ncode += n * ntotal` 都在 `search` 的各分支末尾执行，无论走 ST_PQ、多义还是 SDC 都会累加——所以 `indexPQ_stats` 反映的是「这个进程一共扫了多少码」，而不是「用了多少内存」或「编码花了多久」。因为它是全局单例，两个不同配置的 `IndexPQ`（一个 PQ8、一个 PQ16）的扫描量会混在同一个计数器里；想按索引分别统计，调用方只能自己在 `search` 前后打点。

## 关键取舍

### 取舍一：用 ADC 换扫描速度，而不是用剪枝换

IVF 靠 `nprobe` 少扫桶来加速，`IndexPQ` 不剪枝——它扫全部码，但每条极便宜。好处是不用调 `nprobe`、不会有「漏掉近邻所在桶」的召回损失来自剪枝；坏处是 `ncode` 与 `ntotal` 线性，库越大总代价越高。这是「近似来自编码而非来自搜索」的路线：**误差在 add 时就固定了，search 只是忠实地扫完所有近似码**。

### 取舍二：平铺码换算术寻址，而不是换结构灵活

`codes` 是连续数组，第 i 条在固定偏移——O(1) 定位、顺序扫描缓存友好、序列化直接落盘。代价是追加只能 resize 尾部、删除需要标记或重建（没有像 IVF 那样的分桶结构可做局部删除）。`IndexPQ` 适合「 bulk 建库、只读查询」的场景，不适合频繁增删。

### 取舍三：M 与 nbits 的二维旋钮

M 决定段数（码长），nbits 决定每段档数（码本大小）。M 大、nbits 大 → 精度高、内存大、表大；M 小、nbits 小 → 反过来。faiss 把这两个旋钮完全交给调用方，库不替你选——这与整个 faiss「旋钮显式」的哲学一致。极端处 `M = d`、`nbits = 8` 变成每维一字节（接近 SQ 的 8 位），`M = 1` 变成整向量一个码本（等价于退化的矢量量化）。

### 取舍四：默认 ST_PQ，把多义当可选

`ST_PQ` 最简单也最稳，多义模式（`ST_polysemous`）用汉明预筛降候选，但需要 `nbits == 8` 且要做多义训练，复杂度上一层。faiss 让默认路径保持最小依赖，把高级模式做成 `search_type` 的一个枚举值——调用方按需切换，不改存储。

## 边界与常见误解

**误解一：以为 `IndexPQ` 用了 IVF 分桶。** 没有。它是 `IndexFlatCodes` 的子类，码全平铺在 `codes` 里，查询扫全部 `ntotal` 条。`IVFPQ` 才是带粗量化器分桶的版本（`IndexIVFPQ`），那是另一个类。

**误解二：以为 PQ 全扫慢，因为要逐条解码算距离。** 不是。ADC 路径不解码库向量——它查 `M × ksub` 的距离表累加。解码只发生在 `sa_decode`/`reconstruct`，不参与搜索距离计算。

**误解三：以为 `code_size` 等于 `M`。** 只在 `nbits = 8` 时成立。一般公式是 `(M * nbits + 7) / 8`，4 位时两段的编号挤一个字节。

**误解四：以为 `indexPQ_stats` 是每个索引独立的。** 它是 `extern IndexPQStats indexPQ_stats` 的全局单例，所有 `IndexPQ` 实例的查询都往里累加。注释明确「内部线程安全，但多线程同时 search 不安全」。

**误解五：以为 `search` 支持 `IDSelector` 掩码。** 不支持。传了带 `sel` 的 `SearchParametersPQ` 会抛 `selector not supported`——`IndexPQ::search` 在参数处理段就拒了。

**误解六：以为多义模式可以在任意 nbits 上跑。** `search_core_polysemous` 第一行 `FAISS_THROW_IF_NOT(pq.nbits == 8)`，汉明预筛要求码按字节对齐。`polysemous_ht == 0` 会被兜底成 `nbits*M+1`（等于不筛）。

**误解七：以为 `reset` 要把索引退回未训练。** 不会。`IndexFlatCodes::reset` 只清 `codes` 与 `ntotal`，`is_trained` 与 `pq` 的码本原封不动——清空后可以直接重新 `add`。

**误解八：以为 `d` 必须能被 `M` 整除。** `ProductQuantizer::set_derived_values` 要求 `d % M == 0`（`dsub = d / M` 是整除），否则段维度无法对齐。选型时 M 必须是 d 的因子。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `faiss/IndexPQ.h` | `IndexPQ` | 平铺 PQ 索引的类声明、搜索模式枚举与参数结构 |
| `faiss/IndexPQ.cpp` | `train` | 委托 `pq.train`，收尾置 `is_trained = true` |
| `faiss/IndexPQ.cpp` | `search` | 守卫、参数分派、ST_PQ / 多义 / SDC 三路 |
| `faiss/IndexPQ.cpp` | `sa_encode` / `sa_decode` | 编码/解码委托给 `ProductQuantizer` |
| `faiss/IndexFlatCodes.cpp` | `add` / `reset` | 平铺码数组的追加与清空 |
| `faiss/impl/ProductQuantizer.h` | `M` / `nbits` / `dsub` / `ksub` | 量化器派生量的定义 |
| `faiss/impl/ProductQuantizer.cpp` | `compute_distance_table` | 查询到子中心的 ADC 表构建 |
| `faiss/impl/ProductQuantizer.cpp` | `pq_knn_search_with_tables` | 逐码查表累加 + TopK 堆维护 |
| `faiss/utils/Heap.h` | `float_maxheap_array_t` | L2 最大堆 TopK 容器 |

## 参考

- [faiss 官方仓库](https://github.com/facebookresearch/faiss)：`IndexPQ` 与 `ProductQuantizer` 的定义与实现出处。
- [faiss wiki: Lower memory footprint](https://github.com/facebookresearch/faiss/wiki/Lower-memory-footprint)：PQ 码长选择与压缩比建议。
- [PQ 原始论文（Jégou et al.）](https://hal.inria.fr/inria-00548536)：乘积量化与 ADC 非对称距离的理论基础。

## 与主核 / AI 的关系

主核把浮点向量原样存在定长 `vstore` 里保留精度，`IndexPQ` 用定长码换空间——两者在「定长记录换算术寻址」上同构，但精度策略相反。五条工程启示：

1. **索引可以只是「码本 + 码数组 + 扫描循环」。** `IndexPQ` 自己几乎没有入库逻辑，全复用 `IndexFlatCodes`，搜索也只是算表 + 扫码。给 agent 设计索引组件时，先问能不能把存储与算法拆成两个正交层。

2. **预计算表是「一次付、多次省」的通用模式。** 16 KB 的 ADC 表算一次、扫一百万条码复用。agent 系统里凡是重复出现的算距离/相似度，都应先问「能不能预处理成表」。

3. **误差在编码时固定，不在搜索时产生。** PQ 的近似来自 add 阶段的子中心替换，search 只是忠实扫描。排查召回问题时先分清「编码误差」与「搜索剪枝」两类来源——`IndexPQ` 只有前者。

4. **全局统计不是实例状态。** `indexPQ_stats` 是进程级单例，多实例会互相污染。给 agent 写可观测性时，统计应当挂在实例上或显式带标签，避免把不同索引的指标混在一起。

5. **旋钮的边界要在入口处拒绝。** 多义模式要求 `nbits == 8`，`search_core_polysemous` 第一行就查——把不兼容配置挡在进入算法之前，而不是让它跑出错误结果。

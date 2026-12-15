---
project: faiss
feature: distance-computer-lazy-api
title: DistanceComputer 惰性求距接口：按需逐对算距、代理底层存储
page_type: feature
schema_version: 2
refs:
  - path: faiss/impl/DistanceComputer.h
    symbols: [DistanceComputer, set_query, distances_batch_4, symmetric_dis, FlatCodesDistanceComputer, distance_to_code, distance_to_code_batch_4]
  - path: faiss/Index.cpp
    symbols: [GenericDistanceComputer, get_distance_computer, reconstruct, fvec_L2sqr]
  - path: faiss/IndexFlatCodes.h
    symbols: [IndexFlatCodes, get_FlatCodesDistanceComputer, get_distance_computer]
  - path: faiss/impl/pq_code_distance/PQDistanceComputer_impl.h
    symbols: [PQDistanceComputer, set_query, distance_to_code, symmetric_dis, precomputed_table]
  - path: faiss/impl/HNSW.h
    symbols: [HNSW, make_distance_computer, search_level_0]
  - path: faiss/IndexHNSW.cpp
    symbols: [storage_distance_computer, get_distance_computer, unique_ptr]
  - path: faiss/impl/NSG.cpp
    symbols: [storage_distance_computer, NegativeDistanceComputer]
---

# DistanceComputer 惰性求距接口：按需逐对算距、代理底层存储

## 先讲个场景

你在读 HNSW 的建图代码时，看到 `search_neighbors_to_add_dispatch` 一路走到 `merge_reverse_links_impl`，函数签名里传进来一个 `DistanceComputer& dis`，循环里反复写 `dis.symmetric_dis(k.second, cand.second)` 这类调用你本能地去找「距离矩阵在哪」——按教科书写法，图算法先把所有点对距离算好存成一张大表，然后查表。但整个 `faiss/impl/HNSW.cpp` 里没有这样一张表。

同样奇怪的是搜索侧：`hnsw_search` 里查询向量用 `dis(v)` 这样带一个编号的调用，而节点之间用 `dis.symmetric_dis(i, j)` 带两个编号。同一个对象，两种语义。你再往上追一层，`dis` 来自 `storage_distance_computer(storage)`，实际是 `storage->get_distance_computer()` 返回的裸指针，每个线程自己持有一份 `std::unique_ptr<DistanceComputer>`。

这三点拼起来才是关键：faiss 把「距离」抽象成一个**带当前查询状态的 callable 对象**，而不是一张预先算好的矩阵。图算法只在走到某条边时才算那一对的距离，用完即弃；对象内部持有底层向量存储的引用，所以调用方根本不需要知道向量是原始浮点、PQ 码还是标量码。这一页按源码讲清这份接口承诺了什么、四种典型实现各自怎么落地，以及「对称/非对称」这条分叉为什么必须存在。

## 一句话职责

`DistanceComputer` 是 faiss 里「点到点距离」的惰性接口：先 `set_query(x)` 固定一侧，再用 `operator()(i)` 算当前查询到第 i 条库向量的距离，用 `symmetric_dis(i, j)` 算两条库向量之间的距离，可选的 `distances_batch_4` 让特定实现一次算四条。它不拥有数据，只持有底层存储的引用与查询状态；有的实现是 `FlatCodesDistanceComputer` 的字节码代理，有的是 `Index.cpp` 里靠 `reconstruct` 现解码的通用兜底，有的则是带预计算表的 PQ 计算机。

## 机制是什么

### 接口刻意做得很窄：四个纯虚加一个默认实现

`faiss/impl/DistanceComputer.h` 的结构体只有五个成员：`set_query(const float* x)`、`operator()(idx_t i)`、`distances_batch_4(...)`、`symmetric_dis(idx_t i, idx_t j)` 和虚析构。前三个里只有 `distances_batch_4` 有默认实现——它留空，具体类按需覆盖；`set_query`、`operator()`、`symmetric_dis` 都是纯虚。头文件注释写得直接：「DistanceComputer 不打算做成线程安全的（例如它维护计数器），因此距离函数不是 const，需要时每个线程实例化一个」。

这份窄接口有两个直接后果。第一，调用方只需要知道「设查询、算一条、算两条、算四条」，不需要知道底层是原始向量还是压缩码——这正是 HNSW、NSG、NNDescent、PiPNN 这些图算法能换存储的原因。第二，它带状态（`q`、`codes` 指针、计数器），不能跨线程共享，所以图搜索代码里每个工作线程都会 `std::unique_ptr<DistanceComputer> dis(make_distance_computer())` 拿一份自己的实例。

### IVF 的对应物是另一个接口，不要混

头文件注释专门点出：`DistanceComputer` 的 IVF 等价物是 `InvertedListScanner`，它多出处理倒排列表上下文的方法。也就是说，同一套「惰性算距」思想在浮点平铺存储上叫 `DistanceComputer`，在倒排列表上叫 `InvertedListScanner`——后者要知道当前桶号与粗距离，前者只需要一个编号。读 IVF 代码时看到 `scanner->distance_to_code` 和读 HNSW 代码时看到 `dc(i)`，是同一层抽象的两个变体，不是两套无关机制。

### 「非对称」是默认路径，「对称」是图算法路径

`operator()(i)` 算的是「当前查询」与「第 i 条库向量」的距离——两侧表示不同（查询是浮点数组，库向量可能是码），所以是非对称的。`symmetric_dis(i, j)` 算的是「第 i 条」与「第 j 条」库向量的距离——两侧同类，所以是对称的。HNSW 建图时需要在已有节点之间比较距离来决定是否保留某条边，走的是后者；查询时从入口逐跳走向查询点，走的是前者。同一个对象承载两种语义，是因为它们共享同一份底层表示与同一套解码逻辑。

### 惰性省下的是一整张 N×N 矩阵

图搜索一次插入要看的节点数是 `efConstruction` 量级（几十到几百），不是库大小 N。如果预先算 N×N 距离矩阵，内存是 O(N²) 且每次插入都要重算新增行；按需算距把这笔开销压到 O(访问节点数 × 码长)，代价是同一对节点可能被重复算距——这正是 `VisitedTable` 存在的原因之一：先用位标记挡住重复扩展，避免重复算距。两者是配套设计，不是独立优化。

### 代理模式：对象持有引用，不持有数据副本

`Index::get_distance_computer()` 的默认实现返回一个 `GenericDistanceComputer(*this)`，它内部只有一个 `const Index& storage` 与一块 `std::vector<float> buf`（大小 `d * 2`）。它不复制索引里的向量，`operator()(i)` 时才调 `storage.reconstruct(i, buf.data())` 把第 i 条解码到缓冲，再算距离。生命周期纪律由调用方保证——索引必须活着，`unique_ptr` 释放计算机时不能顺带删索引。

<figure class="wiki-viz" data-viz="faiss-dc-proxy-relations" data-kind="graph-relate" data-title="DistanceComputer 到具体向量存储的代理关系：四种实现各持什么、算什么"></figure>

## 数据结构长什么样

### 基类的四个入口

| 方法 | 签名要点 | 谁必须实现 | 语义 |
|---|---|---|---|
| `set_query` | `virtual void set_query(const float* x) = 0` | 所有实现 | 固定非对称距离的一侧；x 在调用期间必须有效 |
| `operator()` | `virtual float operator()(idx_t i) = 0` | 所有实现 | 当前查询到第 i 条库向量的距离 |
| `distances_batch_4` | 四个 idx 与四个 float 引用，默认空实现 | 可选覆盖 | 一次算四条；某些 SIMD 实现可跨四条复用查询状态 |
| `symmetric_dis` | `virtual float symmetric_dis(idx_t i, idx_t j) = 0` | 所有实现 | 两条库向量之间的距离 |

虚析构是必需的：`get_distance_computer()` 返回的是基类指针，调用方统一用 `std::unique_ptr<DistanceComputer>` 释放，没有虚析构会只析构基类部分，泄漏具体类里持有的表与缓冲。

### `NegativeDistanceComputer`：装饰器把内积当距离

`faiss/impl/DistanceComputer.h` 里的 `NegativeDistanceComputer` 持有一个 `DistanceComputer* basedis`（注释写「owned by this」），把四个方法全部转发并把结果取负：`operator()` 返回 `-(*basedis)(i)`，`distances_batch_4` 转发后把四个结果逐个取负，`symmetric_dis` 同样取负。析构时 `delete basedis`。它存在的理由是 faiss 的堆统一维护「越小越好」的距离，而内积越大越好——用一层负号装饰器就能让同一套图算法支持内积，不必重写排序方向。

### `FlatCodesDistanceComputer`：平铺码的通用代理

`struct FlatCodesDistanceComputer : DistanceComputer` 多出三个字段：`const uint8_t* codes`、`size_t code_size`、`const float* q`。`operator()(i)` 的函数体只有一行 `distance_to_code(codes + i * code_size)`——把库向量编号翻译成码指针，剩下的交给纯虚的 `distance_to_code`。`distance_to_code_batch_4` 默认循环四次 `distance_to_code`，注释说某些 SIMD 特化会跨四条展开内层维度循环、复用查询状态。

它还有一个特别的成员函数 `partial_dot_product(i, offset, num_components)`：默认实现抛异常，注释解释它是为「部分距离扫描」准备的，只有在 `FlatL2Dis` 等少数子类里实现；对 PQ 这类压缩表示，反复算部分点积不如一次算完整距离，所以不放在通用接口里。这个设计说明 faiss 把「通用能力」和「特定布局能力」分得很清——不强行让所有实现都支持。

### `GenericDistanceComputer`：靠 reconstruct 现解码的兜底

`Index.cpp` 匿名 namespace 里的这个类是「任何能 reconstruct 的索引」的通用解。字段只有 `d`、`const Index& storage`、`std::vector<float> buf`（resize 到 `d * 2`）、`q`。`operator()(i)` 先把第 i 条重建到 `buf.data()`，再 `fvec_L2sqr(q, buf.data(), d)`。`symmetric_dis(i, j)` 把第 i 条重建到 `buf.data()`、第 j 条重建到 `buf.data() + d`，然后算这两段的距离。它只支持 `METRIC_L2`：`Index::get_distance_computer()` 在其他度量上直接抛「get_distance_computer() not implemented」。

这块 `d * 2` 的缓冲是「现解码」策略的物理证据——它只够同时放两条向量，天然不支持一次算四条。这也解释了为什么 `distances_batch_4` 在这个类里没有覆盖：它走默认空实现，调用方若硬调会拿到未定义的结果。

### `PQDistanceComputer`：带预计算表的具体代理

`faiss/impl/pq_code_distance/PQDistanceComputer_impl.h` 里的 `PQDistanceComputer` 继承 `FlatCodesDistanceComputer`，多出 `MetricType metric`、`const ProductQuantizer& pq`、`const float* sdc`、`std::vector<float> precomputed_table`。构造函数把 `storage.codes.data()` 与 `storage.code_size` 传给基类，并按 `pq.sdc_table.size() == pq.ksub * pq.ksub * pq.M` 决定 `sdc` 是表指针还是 `nullptr`。

`set_query(x)` 按度量调 `pq.compute_distance_table(x, precomputed_table.data())` 或 `pq.compute_inner_prod_table(...)`，把「查询到每个子中心的距离」一次性算好。`distance_to_code` 只调 `PQCodeDist::distance_single_code(pq.M, pq.nbits, precomputed_table.data(), code)`——一条码的距离退化为 M 次查表累加。`symmetric_dis(i, j)` 则查另一张 `sdc` 表，先 `FAISS_THROW_IF_NOT(sdc)`，再逐段解码两条码并在 `ksub × ksub` 的表里取交叉项。两张表同时存在，分别服务查询路径与图构建路径。

### 谁负责 new / delete

`Index::get_distance_computer()` 返回裸指针，所有权完全交给调用方。HNSW 的代码里统一写成 `std::unique_ptr<DistanceComputer> dis(make_distance_computer())` 或 `dis.reset(storage_distance_computer(storage))`；`make_distance_computer` 是 `std::function<DistanceComputer*()>`，每次调用 new 一份新的。`NegativeDistanceComputer` 比较特殊，它连被包装对象一起 delete——所以看到 `new NegativeDistanceComputer(storage->get_distance_computer())` 时，释放一个指针就够了。

<figure class="wiki-viz" data-viz="faiss-dc-lazy-steps" data-kind="step-machine" data-title="一次惰性求距推进：set_query 固定一侧、operator() 逐条算距、结果随用随弃"></figure>

## 怎么实现的

### 第一步：调用方通过工厂拿到计算机，而不是自己 new 具体类

`Index` 基类在 `faiss/Index.h` 里声明 `virtual DistanceComputer* get_distance_computer() const;`，默认实现抛异常或返回兜底对象。各具体索引覆盖这个方法，返回一个与自身表示匹配的实现：`IndexFlatCodes` 的覆盖只有一句 `return get_FlatCodesDistanceComputer();`，把更具体的工厂转发上去；`IndexPQ`、`IndexScalarQuantizer`、`IndexHNSW`、`IndexPreTransform`、`Index2Layer` 等各自实现。调用方永远只看到基类指针，换索引不用换算法代码——这是这份接口最重要的解耦点。

### 第二步：每个线程一份实例，生命周期与一次搜索绑定

`faiss/impl/HNSW.h` 注释明说 `make_distance_computer()` 返回「每个线程一份新的 DistanceComputer」。`hnsw_search` 的签名接收 `const std::function<DistanceComputer*()>& make_distance_computer`，内部在需要时 `std::unique_ptr<DistanceComputer> dis(make_distance_computer())`。搜索结束后 `unique_ptr` 析构，计算机连同它持有的表与缓冲一起释放。这意味着「查询状态」是调用局部的，同一个索引可以被多线程同时查而互不干扰——前提是每个线程真的各自 new 了一份。

### 第三步：`set_query` 把昂贵的预处理提前做一次

对 `PQDistanceComputer`，`set_query(x)` 会生成整张 `M × ksub` 的距离表；对 `ScalarQuantizer` 的实现，它会预解码查询或生成逐维查询表；对 `GenericDistanceComputer`，它只把指针存进 `q`。这一步把「依赖查询的准备工作」和「依赖库向量的逐条计算」切开：前者每条查询做一次，后者每条库向量做一次。若把两者揉进 `operator(i)`，预处理会在每条库向量上重复执行——这是惰性接口里最容易写错的性能陷阱。

### 第四步：`operator()(i)` 用编号换距离

`FlatCodesDistanceComputer::operator()(idx_t i)` 的整段实现是 `return distance_to_code(codes + i * code_size)`。库向量以定长码平铺存储，编号 i 直接乘 `code_size` 得到偏移，不需要辅助索引。`GenericDistanceComputer::operator()` 则走 `reconstruct` 把码解回浮点再算 L2。两条路径对外完全一样，调用方只看 `dis(i)` 的返回值——这就是「代理」二字的含义：编号到内存的翻译被封装在对象内部。

### 第五步：`distances_batch_4` 是可选的速度插槽

基类给 `distances_batch_4` 留了空默认实现，注释说某些 DistanceComputer 会从中「获益很大」。`FlatCodesDistanceComputer` 覆盖了它：把四个编号各自翻译成码指针，再调虚的 `distance_to_code_batch_4`。后者默认循环四次 `distance_to_code`，但 SIMD 特化会跨四条展开内层循环、共享已经装进寄存器的查询状态。`ScalarQuantizer` 的实现有专门的 `query_to_codes_batch_4`，并有测试常量检查它与四次单独调用数值一致。调用方（如 `expanded_scanners.h` 里的 `distance_to_codes_batch_4`）按批调用，把虚调用次数从四次降到一次。

### 第六步：`symmetric_dis(i, j)` 为图构建服务

HNSW 的 `merge_reverse_links_impl` 在筛选候选邻居时，对每个候选 `cand` 遍历已经保留的 `kept`，用 `dis.symmetric_dis(k.second, cand.second)` 算两条库向量的距离，再按度量方向的比较器 `C::cmp` 决定这个候选是否被 domination 掉。这里没有查询向量参与，纯粹是「图上两点谁更近、谁应该被保留」。`PQDistanceComputer::symmetric_dis` 为此要求 `sdc` 表非空，否则直接抛异常——同一个计算机对象，查询路径能用而建图路径不能用，是这张表决定的，不是接口决定的。

### 第七步：`NegativeDistanceComputer` 用负号统一排序方向

`Index.cpp` 之外，`impl/NSG.cpp` 与 `impl/NNDescent.cpp` 的 `storage_distance_computer` 都写成：内积度量时 `return new NegativeDistanceComputer(storage->get_distance_computer())`，否则直接返回子索引的计算机。图搜索代码因此永远只处理「越小越好」的值，不需要在每个比较点判断度量类型。一层装饰器把度量差异收敛到一个构造点，这是比在每个调用点写 `if (metric == METRIC_INNER_PRODUCT)` 干净得多的做法。

### 第八步：组合索引把计算机转发给内层

`IndexPreTransform::get_distance_computer()` 直接返回 `index->get_distance_computer()`——外层只负责在写入和查询时把向量过一遍变换链，算距本身完全交给内层索引。`IndexHNSW::get_distance_computer()` 也是 `return storage->get_distance_computer()`：图结构只管导航，距离定义归存储。这两处转发说明 `DistanceComputer` 是「组合索引之间传递能力」的载体：外层不需要知道内层怎么算，只要把工厂传下去。

### 第九步：查询阶段与建图阶段用同一对象、不同方法

把 HNSW 一次搜索摊开看：入口点用 `dis.hnsw_search` 里的 `qdis(v)` 算查询到节点距离（非对称）；逐层下降时比较候选与当前最近点用 `qdis.symmetric_dis(v2.id, v1.id)`（对称）；到第零层用 `qdis(v)` 继续扩展；建图剪枝时只用 `dis.symmetric_dis`。同一个 `qdis` 对象在一条调用链里反复切换两种语义，靠的是「当前查询」这个状态：设过查询就能算非对称，没设也能算纯对称。把这两种能力分开做成两个类反而会重复持有底层表示。

### 第十步：与 `InvertedListScanner` 的职责边界

头文件注释把 IVF 的等价物叫 `InvertedListScanner`，它有额外的倒排列表上下文方法。两者的共同点是「按需逐条算距、持有底层存储引用」；区别是 `DistanceComputer` 只认全局编号 i，而 scanner 还要 `set_list(list_no, coarse_dis)` 才能在当前桶里遍历。读 IVF 搜索代码时看到的是 `scanner->scan_codes` 或 `iterate_codes_range`，不是 `dis(i)`——同一思想换了接口形态。把这个边界记清楚，就不会在 IVF 实现里硬找 `DistanceComputer`。

### 第十一步：搜索期计算机与建图期计算机的分工

`IndexHNSW::search` 内部把查询向量包成一个 `DistanceComputer`，从顶层 entry point 开始逐层下降。搜索期它主要用非对称路径：`dis(v)` 算查询到候选节点的距离，只有比较「候选与当前最近点谁更近」时才用 `dis.symmetric_dis(v2.id, v1.id)`。建图期（`add_links_starting_from`、`merge_reverse_links_impl`）则几乎只用对称路径，因为图上两点之间的相对远近与查询无关。两条路径共享同一个 storage 表示，所以可以在同一个对象上切换；HNSW.h 把 `make_distance_computer()` 设计成工厂而不是直接持有对象，正是为了让搜索和建图各自拿一份独立实例，互不污染查询状态。

### 第十二步：`use_sel` 与选择器在扫描里的位置

`expanded_scanners.h` 的 `run_scan_codes1` / `run_scan_codes4` 展示了 IVF scanner 侧如何把「选择器过滤」与「算距」编排起来：单码路径里，若 `use_sel` 为真，先判 `sel_dispatch.is_member(id, ...)`，不在集合内就 `codes += code_size; continue;`，**连距离都不算**。批量路径 `run_scan_codes4` 的注释更直接：「with use_sel, the selector is tested only on codes that beat the threshold」——先算四个距离、过阈值门槛，再对门槛内的候选判选择器。两种顺序不同但结果一致：前者省算距、后者省选择器调用，按各自场景选。这与 DistanceComputer 的「惰性」是同一思想在 scanner 侧的延伸——能不算就不算。

### 第十三步：为什么 `DistanceComputer` 不提供 `search` 本身

接口只有四个算距方法，没有任何「返回 TopK」的方法。查找、堆维护、访问标记这些属于算法层，由 HNSW、NSG 等自己实现；计算机只回答「这两点距离多少」。这条职责切分让同一个存储表示能被不同图算法复用，也让每个算法能自由选择堆结构、束宽与早停策略。若把 search 塞进计算机，图算法就被绑死在一种搜索策略上——这正是 faiss 极力避免的。

### 第十四步：组合索引的计算机更像装饰器而非简单转发

`IndexPreTransform::get_distance_computer()` 在 `IndexPreTransform.cpp` 里并不是一句裸转发：当变换链 `chain` 为空时才直接返回内层计算机；否则返回一个 `PreTransformDistanceComputer`。这个对象持有 `const IndexPreTransform* index`、一个 `std::unique_ptr<DistanceComputer> sub_dc`（构造时由内层 `get_distance_computer()` 生成）以及一个 `std::unique_ptr<const float[]> query`。`set_query(x)` 先 `index->apply_chain(1, x)` 把查询过一遍变换链，若返回的指针仍是 x（链是恒等变换）就直接转发，否则把变换结果存进 `query` 再 `sub_dc->set_query(xt)`——这里 `query` 成员的作用就是延长变换后临时数组的生命周期，让 `sub_dc` 在本次查询期间始终有有效指针。`operator()`、`symmetric_dis`、`distances_batch_4` 都只是转发给 `sub_dc`。这解释了一个关键事实：**变换只作用在查询侧、一次；库向量在 add 时已变换过并存在内层索引里**，所以建图期的对称距离不需要再过链。

`Index2Layer` 的实现又是另一种形态：`Distance2Level` 用 `storage.reconstruct(i, buf)` 现解码两条向量到 `2*d` 的缓冲，`symmetric_dis` 直接算两段 L2；子类 `DistanceXPQ4` 再针对粗量化器是 `IndexFlat` 的情形缓存 `pq_l1_tab`、`pq_l2_tab` 做两级查表。同一个基类接口，既能装「转发+查询变换」的装饰器，也能装「现解码+多级查表」的特化——这正是窄接口的价值。

### 第十五步：距离计算机与组合索引的生命周期链

把所有权串起来看一遍：`IndexHNSW::search` 拿到的 `storage` 是索引里长期存活的成员；`storage_distance_computer(storage)` 调用 `storage->get_distance_computer()` 返回一个新对象；调用方用 `std::unique_ptr` 接管，搜索结束一并释放。`IndexPreTransform` 的情况多一层：`PreTransformDistanceComputer` 自己又用 `unique_ptr` 持有一个 `sub_dc`，析构时先释放 `sub_dc`（成员按声明逆序析构）再释放自己的 `query` 缓冲。`NegativeDistanceComputer` 则相反，它持有裸指针并在自己析构时 `delete basedis`。三层包裹里，索引始终不被计算机持有所有权——计算机只是借用 `const Index&` 或裸指针读数据。理解这条链，就不会写出「把计算机返回给上层后索引已经析构」这类悬空引用 bug。

### 第十六步：与 IVF scanner 接口的继承关系

`InvertedListScanner` 和 `DistanceComputer` 在 `faiss/IndexIVF.h` 里是并列的两个接口，但若干具体 scanner 复用了 `FlatCodesDistanceComputer` 的实现。例如 `IndexIVFFlat.h` 的 scanner 把 `distance_to_code` 声明成 `final`，把查表逻辑固定下来，让 `expanded_scanners.h` 里的 `run_scan_codes1` 能内联它——注释写得很直白：「把 distance_to_code 设为 final 就能内联，对 SQ/Flat 这种极小距离计算速度差异很重要」。这就是惰性接口的另一面：虚调用本身是开销，若上层算法已经把 scanner 类型静态确定下来，就用 `final` + 模板 inline 把虚拟化抹掉。所以 faiss 同时提供「运行时多态」的 `DistanceComputer*`（跨存储复用）和「编译期内联」的 scanner 模板（热点扫描）——按调用频率选择层级，而不是一律虚拟化或一律模板化。

### 第十七步：精排路径是多路查询复用一个对象的样板

`IndexRefine::search` 把「惰性 + 局部状态」的优势体现得最直接：它先用 `base_index->search` 拿到 `k_base = k_factor * k` 个粗候选，然后在 `#pragma omp parallel` 块内为每个线程建一个 `std::unique_ptr<DistanceComputer> dc(refine_index->get_distance_computer())`。注意计算机建在并行区内部、循环外部——它跨该线程的所有查询复用，但不是全局共享。每个查询 `i` 只调一次 `dc->set_query(x + i * d)`，再对 `k_base` 个候选逐个 `(*dc)(idx)` 精确重算距离，结果写回 `base_distances`，最后按度量方向用 `reorder_2_heaps` 合并两个堆。

这段代码的三个细节值得记：一，`set_query` 的调用次数是 n（查询数），不是 n × k_base；二，`distances_batch_4` 在这里没用上，因为候选来自粗索引、编号不连续，批量四连要求码在内存里连续；三，`refine_index` 通常是存原始向量的 `IndexFlat`，其 `FlatCodesDistanceComputer` 的 `distance_to_code` 就是一次 `fvec_L2sqr`——精排之所以「精确」，正是因为它绕开了粗索引的量化距离、回到原始表示。这也是 `DistanceComputer` 接口设计的一个隐藏收益：粗搜与精排可以来自完全不同的索引族，但精排只需要「给我一个能算精确距离的对象」这一项能力。

<figure class="wiki-viz" data-viz="faiss-dc-symmetric-fork" data-kind="flow-chart" data-title="对称距离与非对称距离的分叉：查询路径查距离表、图构建路径查 SDC 表"></figure>

## 一次操作里数据怎么变

拿一个 `IndexPQ`（`d = 128`、`M = 8`、`nbits = 8`）作为 HNSW 的 storage，看一次查询与一次建图各经过哪些距离调用。

| 步 | 动作 | 对象状态 | 读取的表/数据 |
|---|---|---|---|
| 0 | `get_distance_computer()` | 返回 `PQDistanceComputer*` | `storage.codes`、`sdc_table` 是否存在 |
| 1 | 线程 `unique_ptr` 接管 | 持有指针，拥有所有权 | — |
| 2 | `set_query(q)` | `q = q`，`precomputed_table` 被填满 | `pq` 的 M 个子中心 |
| 3 | 图搜索 `dis(i)` | 查询状态有效 | `precomputed_table` + 第 i 条码 |
| 4 | 图剪枝 `dis.symmetric_dis(i, j)` | 查询状态无关 | `sdc_table` + 第 i/j 条码 |
| 5 | 内积度量包装 | `NegativeDistanceComputer` 持有上一个对象 | 转发后取负 |
| 6 | `unique_ptr` 析构 | 释放计算机与被包装对象 | — |

第 2 步和第 3 步是「一次预处理、多次复用」：距离表只在 `set_query` 时算一遍，之后扫过多少个节点都只查表。第 4 步用的是另一张表，如果你在 PQ 索引上建 HNSW 图却没训出 `sdc_table`，这一步会抛异常而不是静默走错路径——这是接口层面的显式失败，比算出错误距离再返回要好。

### 为什么不需要距离矩阵

若把 N 条库向量的所有点对距离存下来，内存是 O(N²)：一百万条就是一万亿个 float。惰性接口把这笔账改成「按访问次数付费」：一次 HNSW 搜索访问几百个点，每个点算一次查询距离，剪枝时再算几十次点到点距离，总量与 N 无关。`reconstruct` 兜底实现虽然每次都要解码，但省掉的矩阵内存远比多算几次距离值钱。

### 重复算距由另一层挡住

惰性本身不防重复：同一个节点从两条路径走到，`dis(i)` 会算两次。HNSW 用 `VisitedTable` 在扩展前写标记，重复到达直接跳过——两个机制配套：一个管「算不算」，一个管「算几次」。只读其中一个会以为设计有漏洞，其实分工很清楚。

再看表的生命周期：第 0 步构造时 `PQDistanceComputer` 只算出 `sdc` 是否非空这一个布尔结论，没有复制任何表；第 2 步 `set_query` 才把 `precomputed_table` 填满；第 6 步 `unique_ptr` 析构时这张表随对象一起释放。也就是说，查询相关的状态完全活在对象内部，索引本身不被修改，所以同一索引可以被多个查询各自持有一份计算机并发访问，只要每份都各自 `set_query`。这正是「对象带状态、数据不共享」这条纪律带来的并发好处。

## 关键取舍

### 取舍一：惰性算距 vs 预计算矩阵

预计算矩阵把距离变成 O(1) 查表，但内存 O(N²)、构建 O(N²)，且新增向量要重算整行。惰性接口把内存压到 O(1) 额外状态、把计算推迟到真正需要时，代价是同一对可能被重复算、每次要付一次虚调用。**用重复计算换内存与增量性**，对近似最近邻这种「只访问极小一部分节点」的场景非常划算。

### 取舍二：窄接口 vs 功能完备

`DistanceComputer` 只有四个入口，`partial_dot_product` 这类特定布局能力被排除在通用接口外并在默认实现里抛错。好处是任何存储都能低成本实现这四个方法；坏处是调用方想用部分扫描得先 `dynamic_cast` 到具体类。**用接口简洁换实现门槛低**，代价是高级功能要靠类型判断发现。

### 取舍三：带状态 vs 无状态函数

把查询状态放进对象，`operator()(i)` 只收一个编号，调用方代码很干净；代价是对象不可跨线程共享、生命周期要手动管。纯函数式的 `distance(q, y_i)` 没有这个问题，但每个调用点都要传 q。**用状态管理成本换调用点简洁**，faiss 用线程局部 `unique_ptr` 把风险兜住。

### 取舍四：负号装饰器 vs 双排序堆

`NegativeDistanceComputer` 让所有图算法只处理一种排序方向。另一种选择是给堆加一个方向参数，在每个比较点分支。装饰器把分支压缩到一次构造，代价是多一层虚转发与一次额外 delete。**用一层间接换调用路径统一**。

### 取舍五：对称与非对称共用一个对象

合并省掉了重复持有底层表示，代价是同一对象在不同方法里语义不同，`symmetric_dis` 还可能有额外的表前置条件（`sdc` 非空）。faiss 选择让调用方自己清楚「建图用哪个、查询用哪个」，而不是靠类型系统强制分开。

## 边界与常见误解

**误解一：以为 DistanceComputer 会预先算好所有距离。** 它只持有底层表示与查询状态，`operator()(i)` 每次现算。所谓惰性就是「调用时才算」。

**误解二：以为 `operator()(i)` 和 `symmetric_dis(i, j)` 可以互换。** 前者算查询到库向量、需要 `set_query`；后者算两条库向量、与查询无关。PQ 实现里前者查 `precomputed_table`、后者查 `sdc_table`，后者在表缺失时会抛异常。

**误解三：以为 `distances_batch_4` 一定有实现。** 基类给的是空默认实现，`GenericDistanceComputer` 没覆盖它。只有 `FlatCodesDistanceComputer` 及其子类把它接到 `distance_to_code_batch_4` 上。

**误解四：以为计算机可以跨线程共享。** 头文件注释明确说不线程安全、每个线程实例化一份。共享同一对象会让查询状态互相覆盖，计数器也会数据竞争。

**误解五：以为 `get_distance_computer()` 返回的指针由索引自己释放。** 不是。它返回裸指针，调用方用 `unique_ptr` 接管；`NegativeDistanceComputer` 连被包装对象一起 delete，所以只释放外层即可。

**误解六：以为 IVF 也用 `DistanceComputer` 逐条扫桶。** IVF 的等价接口是 `InvertedListScanner`，多出桶上下文方法。`DistanceComputer` 只认全局编号，不认桶号与粗距离。

**误解七：以为 `GenericDistanceComputer` 支持所有度量。** `Index::get_distance_computer()` 只在 `METRIC_L2` 下返回它，其他度量直接抛「not implemented」。

**误解八：以为 `symmetric_dis` 返回的也是查询距离。** 它完全不含查询向量。HNSW 建图剪枝时用它比较两条库向量，与当前 `set_query` 设了什么无关。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `faiss/impl/DistanceComputer.h` | `DistanceComputer` | 四个方法的惰性求距接口，声明非线程安全 |
| `faiss/impl/DistanceComputer.h` | `FlatCodesDistanceComputer` | 平铺码代理，`operator()` 把编号翻成码指针 |
| `faiss/impl/DistanceComputer.h` | `NegativeDistanceComputer` | 负号装饰器，统一内积与 L2 的排序方向 |
| `faiss/Index.cpp` | `GenericDistanceComputer` | 靠 `reconstruct` 现解码的 L2 兜底实现 |
| `faiss/IndexFlatCodes.h` | `get_FlatCodesDistanceComputer` | 把通用工厂转发到更具体的工厂 |
| `faiss/impl/pq_code_distance/PQDistanceComputer_impl.h` | `PQDistanceComputer` | 双表实现：查询用预计算表、建图用 SDC 表 |
| `faiss/impl/HNSW.h` | `make_distance_computer` | 每线程一份的计算机工厂 |
| `faiss/IndexHNSW.cpp` | `storage_distance_computer` | 图结构把算距委托给 storage |
| `faiss/impl/NSG.cpp` | `storage_distance_computer` | 内积度量时套一层负号装饰器 |

## 参考

- [faiss 官方仓库](https://github.com/facebookresearch/faiss)：`DistanceComputer.h`、`Index.cpp`、`HNSW.cpp`、`PQDistanceComputer_impl.h` 的出处，本页所有符号的来源。
- [faiss C++ API: faiss::DistanceComputer](https://faiss.ai/cpp_api/struct/structfaiss_1_1DistanceComputer.html)：基类中 `set_query`、`operator()`、`symmetric_dis` 的契约说明。
- [faiss HNSW 实现说明](https://github.com/facebookresearch/faiss/blob/main/faiss/impl/HNSW.cpp)：图搜索与建图如何用距离计算机按需算距。
- [faiss wiki: Guidelines to choose an index](https://github.com/facebookresearch/faiss/wiki/Guidelines-to-choose-an-index)：不同表示（原始向量、PQ、SQ）下距离计算的成本差异。

## 与主核 / AI 的关系

主核的图索引与向量检索层同样要面对「距离怎么算」与「谁持有数据」的解耦问题。对照这一页，五条工程启示：

1. **惰性接口适合「只访问一小部分」的算法。** 图搜索访问节点数是 ef 量级而非 N，预计算全矩阵是纯浪费。给 agent 设计检索算法时，先估算访问比例再决定预计算还是按需算。

2. **带状态对象要写清生命周期与线程约束。** faiss 用头文件注释加 `unique_ptr` 把「每线程一份」变成约定。接口文档里若只写方法不写所有权，调用方很容易共享同一个实例。

3. **同一能力的不同语义要有名字。** `operator()` 与 `symmetric_dis` 混在一个对象里是权衡后的结果，但两者查的表、前置条件都不同。设计工具接口时，给每种语义一个独立方法有助调用方选对路径。

4. **把方向差异收敛到一个装饰点。** 负号装饰器让下游算法不需要判断度量类型。凡是「同一算法要支持两种相反语义」，优先在入口包一层适配器，而不是在每个比较点分支。

5. **可选项是能力发现的一部分。** `distances_batch_4` 与 `partial_dot_product` 的「可选实现、默认抛错」让接口保持窄，但调用方需要类型判断才能用高级能力。若想让能力可查询，应在接口上显式暴露 capability 查询，而不是靠 `dynamic_cast` 猜。

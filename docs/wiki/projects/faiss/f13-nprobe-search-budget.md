---
project: faiss
feature: nprobe-search-budget
title: nprobe 探查预算与召回权衡：选桶、扫描量与全探查边界
page_type: feature
schema_version: 2
refs:
  - path: faiss/IndexIVF.h
    symbols: [Level1Quantizer, SearchParametersIVF, IVFSearchParameters, nprobe, max_codes, nlist, IndexIVFStats]
  - path: faiss/IndexIVF.cpp
    symbols: [search, search_preassigned, cur_nprobe, prefetch_lists, scan_one_list, add_search_stats]
  - path: faiss/IndexFlat.cpp
    symbols: [search, range_search]
  - path: faiss/AutoTune.cpp
    symbols: [AutoTuneCriterion, OperatingPoints]
  - path: faiss/impl/index_write.cpp
    symbols: [write_ivf_header, write_index]
  - path: faiss/impl/index_read.cpp
    symbols: [read_index, read_index_up]
---

# nprobe 探查预算与召回权衡：选桶、扫描量与全探查边界

## 先讲个场景

你用 `IVF4096,Flat` 建好库，跑出来的召回只有 0.63。同事告诉你「把 `nprobe` 调大」，你把它从默认的 1 改成 8，召回跳到 0.91，查询延迟涨了大约 6 倍；再调到 64，召回 0.98，延迟涨到不可接受。你开始怀疑：这个值到底控制了什么？为什么改一个整数，召回和延迟会同步跳？把它调到 4096 会怎样——是更快还是更慢？

另一个细节更让人困惑。你在某个示例里看到 `index.nprobe = index.nlist` 的写法，注释说这是「精确搜索」；但 faiss 的 `IndexIVF.h` 里 `nprobe` 的初值是 1，不是 `nlist`。到底哪个才是默认？还有，你在一次 `search` 里传了 `SearchParametersIVF`，把里面的 `nprobe` 设成 16，索引自身的 `nprobe` 仍是 8——这次查询听谁的？

这一页沿 `IndexIVF::search` → `search_preassigned` → `scan_one_list` 的真实路径回答这些问题：`nprobe` 怎样从参数变成探查列表集合，它怎样同时决定扫描量与召回，为什么钳制到 `nlist` 就是全探查，以及为什么「默认全探查」这句话在源码里并不成立。

## 一句话职责

`nprobe` 是 IVF 索引的查询期探查预算：它指定每条查询在粗量化器算出的中心距离里取最近的多少个桶去扫描。它由 `SearchParametersIVF` 按次覆盖或由索引成员 `nprobe`（默认 1）持续提供，进入 `search_preassigned` 后被 `std::min(nlist, ...)` 钳制，并校验必须大于 0；每多探一个桶，就多读一个桶的码，召回上升而延迟同步上升。设为 `nlist` 时探查全部桶，结果回到精确（对 IVFFlat 而言）。

## 机制是什么

### 两级检索的第二级入口

IVF 把检索拆成「粗量化选桶」与「桶内细扫」两级。`nprobe` 正好卡在两级之间：第一级 `quantizer->search(n, x, cur_nprobe, coarse_dis, idx, ...)` 算出每条查询到各中心的距离，取最近 `cur_nprobe` 个，输出 `n * cur_nprobe` 个桶号与粗距离；第二级只对这批桶调 `scan_one_list`。所以 `nprobe` 不是「返回多少个结果」，也不是「看多少条向量」，而是**「进第二级的桶有几个」**。

### 选桶规则：粗距离最近者

`quantizer->search` 用的是粗量化器自己的度量与排序：L2 距离最小的中心排前面，内积则是最大的排前面（`is_similarity_metric` 决定方向）。选中的桶号写进 `keys`（或 `idx`），对应粗距离写进 `coarse_dis`，两者都是 `n * cur_nprobe` 的扁平数组。注意这里是粗量化器的搜索——它自己可能也是近似索引——所以「最近的 nprobe 个中心」本身可能不精确。`nprobe` 的召回损失有两层来源：中心选错，以及真近邻所在桶没被选中。

### 扫描量由被探查桶的成员数决定

`nprobe` 相同，扫描量仍可能差很多：各桶长度不均匀。某个桶聚了 10 万条、另一个只有 100 条，探到前者要算 10 万次距离。`scan_one_list` 先 `invlists->is_empty(key, ...)` 跳过空桶，再取 `list_size = invlists->list_size(key)`，受 `list_size_max`（来自 `max_codes` 剩余预算）截断。所以精确的扫描量公式是「被探查桶中非空桶的 `list_size` 之和」，再受 `max_codes` 上限约束——`nprobe` 只是它的上界开关。

### 召回曲线为什么会趋平

真近邻落在哪个桶，由粗量化器决定。`nprobe = 1` 时只有查询中心所在的桶被扫；若真近邻恰好在相邻桶（边界向量），它就漏了。随着 `nprobe` 增大，越来越多「真近邻可能所在」的桶被覆盖，召回快速上升；当 `nprobe` 已经覆盖所有真近邻所在桶后，再增加只会扫到无关桶，召回趋平。**趋平点取决于数据分布与聚类质量，不是固定值**——这就是 faiss 把 `nprobe` 留给用户调、并提供 `AutoTune` 的原因。

### `nprobe = nlist` 才是全探查

`search_preassigned` 开头 `cur_nprobe = std::min((idx_t)nlist, cur_nprobe)`，把超过桶数的值钳回 `nlist`。粗量化器被要求返回 nlist 个最近中心，等于所有桶都被选中；`for (ik = 0; ik < cur_nprobe; ik++)` 遍历全部桶。对 IVFFlat，桶内存的是原向量、桶内精确比较，所以全探查等于精确搜索——这就是示例里 `nprobe = nlist` 被称作「精确」的由来。但源码默认值是 `nprobe = 1`（`Level1Quantizer` 与 `SearchParametersIVF` 都写死 1），并把设置全探查留给调用方；说「默认探查全部列表」与源码不符。

### 按次参数与成员参数的优先级

`IndexIVF::search` 把 `params_in` 用 `dynamic_cast<const IVFSearchParameters*>` 转成 IVF 参数，失败就抛「IndexIVF params have incorrect type」。随后：

```cpp
const size_t cur_nprobe =
        std::min(nlist, params ? params->nprobe : this->nprobe);
```

参数对象存在时用它的 `nprobe`，否则用索引成员的同名字段。参数对象不进索引存储、只在这次调用期间读——同一个索引可以被两个线程用不同 `nprobe` 并发查，只要各自的 `SearchParametersIVF` 在栈上。

<figure class="wiki-viz" data-viz="faiss-nprobe-selected-centroids" data-kind="collection-state" data-title="探查堆此刻保留的最近列表集合：先算到各中心的距离再取最近若干个"></figure>

## 数据结构长什么样

### `nprobe` 的声明位置与默认值

```cpp
struct SearchParametersIVF : SearchParameters {
    size_t nprobe = 1;
    size_t max_codes = 0;
    bool ensure_topk_full = false;
    // ...
};
using IVFSearchParameters = SearchParametersIVF;

struct IndexIVF : Index, IndexIVFInterface {
    size_t nprobe = 1;      // 在 IVF 参数结构里另有一份
    size_t max_codes = 0;
    // ...
};
```

两个结构体各有一份 `nprobe`，初值都是 1。`SearchParametersIVF` 那一份是「按次预算」，`IndexIVF` 那一份是「默认预算」。工厂字符串里 `IVF4096` 只定 `nlist`，不定 `nprobe`——所以建完索引不改字段就是 1 探查。

### 粗分配的两个扁平数组

`search` 分配 `std::unique_ptr<idx_t[]> idx(new idx_t[sub_n * cur_nprobe])` 与等长的 `float[] coarse_dis`。布局是 `[query0 的 nprobe 个桶][query1 的 nprobe 个桶]...`，第 i 条查询的第 k 个探查桶号在 `idx[i * cur_nprobe + k]`。后续 `prefetch_lists(idx.get(), sub_n * cur_nprobe)` 一次性预取所有待扫桶，`search_preassigned` 再按同样的下标公式取桶号。这个布局让「探查预算」在整条链路上都是 `cur_nprobe`，没有第二个隐藏变量。

### `cur_nprobe` 的钳制与校验

`search` 与 `search_preassigned` 各做一次 `std::min(nlist, ...)`，再 `FAISS_THROW_IF_NOT(cur_nprobe > 0)`。所以 `nprobe = 0` 会在入口抛异常，不是「不探查」；`nprobe = nlist * 10` 会被钳到 `nlist`，不会越界读中心表。`cur_nprobe` 的类型在两处不同：`search` 里是 `size_t`，`search_preassigned` 里先取 `idx_t` 再 `std::min((idx_t)nlist, ...)`——负数 `nprobe` 在 `idx_t` 版本里会被 `> 0` 检查拦下。

### `max_codes`：与 nprobe 正交的第二道预算

`max_codes`（默认 0，表示无限）限制一次查询实际计算距离的码数。`search_preassigned` 把它转成 `unlimited_list_size`，逐桶累加 `nscan`，每扫完一个桶检查 `if (nscan >= effective_max_codes) break`。所以即使 `nprobe` 很大，也可能因为 `max_codes` 很小而提前停。`ensure_topk_full` 为真时把预算抬到至少 `k`——给后过滤留足候选。这两个旋钮与 `nprobe` 正交：前者控「探几个桶」，后者控「算几个距离」。

### `IndexIVFStats`：可观测的探查结果

`IndexIVFStats` 的字段直接回答「这次到底扫了多少桶、算了几次距离」：`nq`（查询数）、`nlist`（扫过的倒排列表数）、`ndis`（计算的距离数）、`nheap_updates`（堆更新次数）、`quantization_time`、`search_time`。`scan_one_list` 每处理一个非空桶 `nlistv++`，`run_scan_codes1` 每算一次距离 `scan_cnt++`。`add_search_stats` 把它们原子累加到全局 `indexIVF_stats`——**调大 `nprobe` 后 `nlist` 与 `ndis` 是可以直接读出来的**，不必用延迟反推。

### 预取与并行模式的交互

`search` 在粗分配后调 `invlists->prefetch_lists(idx.get(), sub_n * cur_nprobe)`，把所有待扫桶提前预取，避免逐桶等待。`search_preassigned` 按 `parallel_mode` 分四条路：0/3 是每线程处理若干查询、顺序扫它的 nprobe 个桶；1 是按桶维度并行、线程局部堆再归并；2 是把 `(query, probe)` 展平并行。`nprobe` 越大，模式 1/2 的并行度越高——这也是它加速的一部分来源，不只是算术量变化。

需要留意 `max_codes` 与并行模式的互斥：`search_preassigned` 有一道 `FAISS_THROW_IF_NOT_MSG(cur_max_codes == 0 || pmode == 0 || pmode == 3, ...)`——若把 `max_codes` 设成非零又选了模式 1/2，会直接抛异常，因为按桶并行的两条路无法在线程间共享「已扫码数」这道全局预算。`ensure_topk_full` 同理只支持模式 0/3。所以「增大 nprobe 求更多召回」这件事，在并行模式上并非无条件成立：它可能与第二道预算旋钮互斥，配置时要一起看。

### nprobe 的两份字段为何重复

`SearchParametersIVF` 与 `IndexIVF` 各有一份 `nprobe`，这不是冗余而是两种使用形态：前者让每次查询独立，后者提供全局默认。反序列化路径只写索引成员那份（`write_ivf_header` 写 `ivf->nprobe`，`read_index` 读回），按次参数对象从不序列化——它是调用期的临时对象。所以「本次查询用了什么 nprobe」这件事，事后只能从日志或 `IndexIVFStats` 间接推断，索引文件本身只记录全局默认。这一点在服务化排障时很重要：磁盘上的索引说 nprobe=1，不代表线上每次查询都用 1。

<figure class="wiki-viz" data-viz="faiss-nprobe-recall-curve" data-kind="curve-plot" data-title="nprobe 增加时召回与扫描列表数的权衡曲线：覆盖真近邻所在桶后召回趋平"></figure>

## 怎么实现的

### 第一步：`search` 入口的守卫与参数转型

`IndexIVF::search` 依次校验 `k > 0`、`quantizer` 非空、`is_trained`、`invlists` 非空，然后把传入的 `const SearchParameters*` 用 `dynamic_cast` 转成 `IVFSearchParameters*`；类型不符抛「IndexIVF params have incorrect type」。这一步保证后续能安全读 `params->nprobe`。注意检查顺序：即使 `nprobe` 设得非法，也要先过这四道守卫。

### 第二步：算 cur_nprobe 并选择预算来源

`cur_nprobe = std::min(nlist, params ? params->nprobe : this->nprobe)`，随后 `FAISS_THROW_IF_NOT(cur_nprobe > 0)`。这是整条链路上唯一决定探查桶数的地方；`search_preassigned` 被直接调用时（例如 `search_preassigned` 的独立入口）再算一次，逻辑相同。两处重复钳制是为了让直接调 `search_preassigned` 的调用方也受保护——它常出现在 IVF 变体与测试里。

### 第三步：粗量化器返回 nprobe 个最近中心

`quantizer->search(sub_n, sub_x, cur_nprobe, coarse_dis.get(), idx.get(), params ? params->quantizer_params : nullptr)` 把粗搜索交给量化器本身。量化器可以是 `IndexFlatL2`（精确选中心），也可以是别的索引。返回的两个数组长度固定为 `sub_n * cur_nprobe`——即使某些中心重复或距离相同，也不去重。`coarse_dis` 在后续会传给 `scanner->set_list(key, coarse_dis_i)`；IVFFlat 忽略它，PQ 的某些模式会用它参与距离修正。

### 第四步：预取与计时

`double t0 = getmillisecs()` → 粗搜索 → `t1` → `prefetch_lists` → 进入 `search_preassigned`。`quantization_time` 记粗搜索耗时，`search_time` 记从 t0 到扫描结束的总耗时。`nprobe` 增大时主要涨的是后者中的扫桶部分，前者基本不变——因为粗量化器只需返回更多最近中心，搜索复杂度对 nprobe 的依赖远弱于逐桶扫描。

### 第五步：`search_preassigned` 的逐桶循环

核心循环在 `pmode == 0 || pmode == 3` 分支：

```cpp
idx_t nscan = 0;
for (idx_t ik = 0; ik < cur_nprobe; ik++) {
    const idx_t list_size_max = ensure_topk_full
            ? unlimited_list_size : effective_max_codes - nscan;
    nscan += scan_one_list(keys[i * cur_nprobe + ik],
                           coarse_dis[i * cur_nprobe + ik],
                           simi, idxi, list_size_max);
    if (nscan >= effective_max_codes) break;
}
```

每轮取一个桶号，扫完累加 `nscan`；`max_codes` 用完就提前退出——所以实际扫的桶数可能小于 `nprobe`。`ensure_topk_full` 为真时不受此限，保证后过滤仍有 `k` 个候选。这条提前退出让 `nprobe` 成为「上界」而非「必达值」。

### 第六步：`scan_one_list` 跳过空桶

`scan_one_list` 先校验 `key < nlist`（否则抛「Invalid key=... nlist=...」），再 `invlists->is_empty(key, context)` 直接返回 0。非空桶才取 `ScopedIds` 与 `ScopedCodes` 视图，造 `HeapResultHandler`，调 `scanner->scan_codes`。`nprobe` 探到空桶不会增加 `nlist` 统计——这意味着 `IndexIVFStats.nlist` 统计的是**实际扫过的非空桶**，不是 `nprobe` 本身。排障时若 `nlist` 远小于 `nprobe`，说明大量探查桶是空的。

### 第七步：堆归并得到 Top-k

每条查询的 `simi`/`idxi` 先由 `init_result` 用 `heap_heapify` 初始化成最差候选占位，扫桶过程中 `handler.add_result` 维护堆顶，`reorder_result` 在收尾排序。`parallel_mode = 1` 时用线程局部堆，跨线程 `heap_addn` 归并后再 `reorder_result`；`= 2` 同理。**结果数 `k` 与 `nprobe` 无关**：`nprobe` 小只影响候选来源，不影响最终返回多少个。

### 第八步：参数对象不进索引

`SearchParametersIVF` 由调用方持有，索引只在本次 `search` 里读它。`IndexIVF::search` 用 `dynamic_cast` 而非 `static_cast`，类型错就抛异常——这防止把 `SearchParametersHNSW` 误传给 IVF 索引。`params` 为 `nullptr` 时所有字段回落到索引成员（包括 `nprobe`、`max_codes`、`sel`）。这条纪律让同一索引能被不同预算并发查询。

### 第九步：全探查的边界行为

把 `nprobe` 设成 `nlist` 时，`cur_nprobe` 钳制后仍是 `nlist`，粗量化器返回所有中心，`for` 循环扫全部桶。对 IVFFlat，桶内是原向量、精确比较，所以召回回到 1；对 IVFPQ，桶内是 ADC 近似距离，**全探查只是消除漏检，量化误差仍在**，召回未必到 1。若粗量化器自身是近似索引，选桶本身可能出错，全探查也不能保证精确——这三个层次要分开看。

### 第十步：调参由 AutoTune 承担

`AutoTune` 用几何级数枚举 `nprobe = 1 << i` 等候选点（`AutoTuneCriterion` 评价召回/耗时），把结果放进 `OperatingPoints`。`GpuAutoTune` 同样按 `1 << i` 扫描并设置 `ix->nprobe`。faiss 不替用户选默认值，但提供了自动找拐点的工具——这正是「召回曲线趋平」这一观察的工程化产物。

<figure class="wiki-viz" data-viz="faiss-nprobe-one-vs-all" data-kind="state-diff" data-title="nprobe 取一与取全量时结果的差异：只探最近一列会漏边界邻居"></figure>

## 一次操作里数据怎么变

拿 `IVF4,Flat`（`d = 4`、`nlist = 4`）和一条查询 `q` 走三种 `nprobe`。四个中心到 q 的距离排序是：中心 0：0.10，中心 1：0.30，中心 2：0.45，中心 3：0.90。真近邻恰好在桶 1（边界向量）与桶 0。

| `nprobe` | `cur_nprobe` | 被探查桶 | 扫过条目 | 真近邻是否命中 |
|---|---|---|---|---|
| 1 | 1 | 桶 0 | 桶 0 的条目 | 漏掉桶 1 的边界近邻 |
| 2 | 2 | 桶 0、1 | 两桶条目之和 | 命中，召回上升 |
| 4 | 4 | 桶 0、1、2、3 | 全库条目 | 命中，且无漏检 |
| 40 | 4（钳制） | 桶 0、1、2、3 | 全库条目 | 与 nprobe=4 完全相同 |

### 为什么 nprobe 从 2 到 4 召回提升很小

桶 2、3 离 q 更远，真近邻落在里面的概率低。扫它们主要增加 `ndis`，对召回贡献趋近于零——这正是曲线趋平段。桶 1 是「关键的一跳」：它把边界近邻拉回来，所以 1→2 的召回跃升最大。

### nprobe 与 max_codes 谁先停

假设 `nprobe = 4` 但 `max_codes = 50`，桶 0 有 60 条。扫桶 0 时 `list_size_max = 50`，`nscan = 50`，循环末尾 `nscan >= effective_max_codes` 成立，**直接 break**，桶 1–3 完全不读。这时即使真近邻在桶 1 也找不到——`nprobe` 给的是「最多探几个桶」，`max_codes` 给的是「算完多少个距离就停」。排障时必须同时看这两个值。

### 统计字段怎么读

这次查询结束后 `IndexIVFStats.nq = 1`；`nlist` 等于实际扫过的非空桶数（不是 `nprobe`）；`ndis` 等于算过的距离总数；`nheap_updates` 是堆更新次数。`quantization_time` 记粗搜索耗时，`search_time` 记总耗时。把 `nprobe` 从 1 调到 2，若 `nlist` 从 1 变 2、`ndis` 翻倍，就证明多出来的成本确实落在扫桶上，而不是粗搜索。

### 粗量化器自身误差的另一层

上面的表格假设粗量化器是精确的 `IndexFlatL2`——它算出的「最近 4 个中心」确实就是距离最小的 4 个。但如果粗量化器本身是近似索引（例如用 HNSW 或 PQ 当 quantizer），`quantizer->search` 返回的中心集合就未必精确：真正最近的桶可能没进 `keys`，此时无论 `nprobe` 多大都可能漏检。这与「桶内精确/近似」是独立的两个误差层：一层决定「探哪些桶」，一层决定「桶内算得准不准」。faiss 允许任意 `Index` 当粗量化器，代价就是这两层误差需要分别评估。

### 空桶对统计的影响

假设桶 3 是空的，`nprobe = 4` 探到了它。`scan_one_list` 用 `invlists->is_empty(key, context)` 一次判断就返回 0，不调 `list_size`、不读码、不算距离。于是 `IndexIVFStats.nlist` 只记 3（实际扫过的非空桶），尽管 `nprobe` 是 4。看到统计里的 `nlist < nprobe` 不必怀疑实现出错——它恰恰说明有探查桶是空的。反过来，若 `nlist` 远小于 `nprobe` 而召回又低，就该怀疑粗量化器把查询分到了大片空桶区域，聚类质量可能有问题。

## 关键取舍

### 取舍一：召回与延迟的单调交换

`nprobe` 越大扫的桶越多，召回单调不降、延迟单调不降（空桶与 `max_codes` 会让曲线出现平台）。faiss 不替用户定这个值，把权衡暴露成公开字段。好处是灵活，代价是默认 `nprobe = 1` 在新手上往往偏低——开头 0.63 的召回就是这个默认值造成的。

### 取舍二：按次参数 vs 成员字段

`SearchParametersIVF::nprobe` 让每次查询独立预算，适合「热门查询多探、冷门查询少探」的服务；索引成员 `nprobe` 提供全局默认，改一次处处生效。两套并存的好处是灵活，代价是优先级需要记住「参数优先」。

### 取舍三：钳制而非报错

`nprobe > nlist` 被静默钳到 `nlist`，不抛异常。这让「设个大数求全探查」的写法可行，也让配置错误（例如把 `nlist` 改小后忘了改 `nprobe`）静默生效——用户看到的召回不变，却可能以为自己探了更多桶。

### 取舍四：全探查不是默认

源码默认 `nprobe = 1`，示例里 `nprobe = nlist` 是显式设置。把全探查留给调用方，避免默认就退化成全扫描；代价是「默认召回偏低」需要使用者理解两级检索才能发现。

## 边界与常见误解

**误解一：以为 `nprobe` 是返回结果的个数。** 返回个数是 `k`，与 `nprobe` 无关。`nprobe` 只决定扫几个桶。

**误解二：以为 `nprobe` 默认是全部列表。** `Level1Quantizer` 与 `SearchParametersIVF` 里都写死 `nprobe = 1`。全探查要显式设成 `nlist`，并由 `std::min(nlist, nprobe)` 钳制实现。

**误解三：以为 `nprobe = nlist` 在任何 IVF 索引上都等于精确搜索。** 只有桶内存原向量且桶内精确比较（IVFFlat）才成立；IVFPQ 的 ADC 仍有量化误差，粗量化器若本身近似也可能选错中心。

**误解四：以为 `nprobe` 大就一定扫到那么多桶。** 空桶被 `is_empty` 跳过，`max_codes` 用尽会提前 `break`。`IndexIVFStats.nlist` 统计的是实际扫过的非空桶。

**误解五：以为 `nprobe = 0` 是不探查、返回空。** 它在 `search` 与 `search_preassigned` 入口被 `FAISS_THROW_IF_NOT(cur_nprobe > 0)` 拦下并抛异常。

**误解六：以为参数对象的 `nprobe` 会写回索引。** 不会。`SearchParametersIVF` 只在本次调用期间读，索引成员的 `nprobe` 保持不变。

**误解七：以为 `nprobe` 同时影响粗搜索与细扫描的耗时。** 粗搜索耗时主要是「算 q 到各中心的距离后取前 nprobe」，对 nprobe 的依赖远小于逐桶扫 `list_size` 条码——延迟跳变主要来自后者。

**误解八：以为调到曲线平台后召回就是 1。** 平台只意味着「再探更多桶也找不到新的真近邻」，量化误差（PQ/SQ）仍会把精确最近邻排到后面。召回上限由编码方式与粗聚类质量共同决定。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `faiss/IndexIVF.h` | `nprobe` | 两处声明（参数结构与索引成员），初值都是 1 |
| `faiss/IndexIVF.h` | `SearchParametersIVF` | 按次探查预算，`dynamic_cast` 的目标类型 |
| `faiss/IndexIVF.h` | `IndexIVFStats` | `nlist`/`ndis`/`nheap_updates` 等探查统计字段 |
| `faiss/IndexIVF.cpp` | `search` | 算 `cur_nprobe`、`quantizer->search`、`prefetch_lists` |
| `faiss/IndexIVF.cpp` | `search_preassigned` | 逐桶循环、`max_codes` 提前退出、堆归并 |
| `faiss/IndexIVF.cpp` | `scan_one_list` | 跳过空桶、截断 `list_size`、调 scanner |
| `faiss/IndexIVF.cpp` | `add_search_stats` | 原子累加统计到全局 `indexIVF_stats` |
| `faiss/AutoTune.cpp` | `AutoTuneCriterion` | 几何级数枚举 `nprobe` 候选点 |

## 参考

- [faiss 官方仓库](https://github.com/facebookresearch/faiss)：`IndexIVF`、`SearchParametersIVF`、`IndexIVFStats` 的源码出处，本页所有符号均来自此。
- [faiss C++ API: faiss::IndexIVF](https://faiss.ai/cpp_api/struct/structfaiss_1_1IndexIVF.html)：`nprobe` 成员与 `search_preassigned` 的接口说明。
- [faiss wiki: Guidelines to choose an index](https://github.com/facebookresearch/faiss/wiki/Guidelines-to-choose-an-index)：`nprobe` 调参与召回/速度权衡的实践建议。
- [faiss AutoTune 文档](https://github.com/facebookresearch/faiss/wiki/AutoTune)：自动搜索 `nprobe` 工作点的机制说明。

## 与主核 / AI 的关系

主核（多模态数据库内核 `engine/db/`）同样面对「预算旋钮如何暴露」的问题，五条工程启示：

1. **把权衡交给调用方，但要把默认值选对。** faiss 的 `nprobe` 默认 1 偏保守，新手容易得到低召回。给 agent 设计检索接口时，默认值应该落在「大多数场景可用」的一侧，并把调参入口显式暴露。

2. **预算旋钮之间必须正交且可解释。** `nprobe` 控桶数、`max_codes` 控码数、`k` 控结果数——三个量互不混淆，排障时才能定位是哪一道预算先停。给 agent 的配置系统应避免一个字段隐含控制两件事。

3. **统计字段是可观测性的底座。** `nlist`、`ndis`、`nheap_updates` 让「这次探了几个桶、算了几次距离」可报告。agent 执行检索时应当把这类计数暴露出来，才能解释「为什么慢、为什么这条没召回」。

4. **钳制与拒绝要分清。** `nprobe > nlist` 钳制（可降级），`nprobe = 0` 抛异常（硬错误）。配置系统应区分这两类约束，让静默降级只发生在语义等价的场景。

5. **「精确」要分层定义。** 全探查消除的是漏检，不是量化误差，也不是粗量化器的选桶误差。给 agent 写检索文档时，应把每层误差分开陈述，避免「nprobe=nlist 就精确」这类以偏概全的结论。

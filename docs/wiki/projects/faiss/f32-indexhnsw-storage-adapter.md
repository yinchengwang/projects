---
project: faiss
feature: indexhnsw-storage-adapter
title: IndexHNSW 封装与图存储适配：适配层持有存储、图内核只管连边
page_type: feature
schema_version: 2
refs:
  - path: faiss/IndexHNSW.h
    symbols: [IndexHNSW, hnsw, storage, own_fields, init_level0, keep_max_size_level0, IndexHNSWFlat, IndexHNSWPQ, IndexHNSWSQ, IndexHNSWRaBitQ, IndexHNSW2Level, IndexHNSWCagra]
  - path: faiss/IndexHNSW.cpp
    symbols: [IndexHNSW, add, train, search, reset, reconstruct, hnsw_add_vertices_deterministic, storage_distance_computer, hnsw_search, IndexHNSWFlat]
  - path: faiss/impl/HNSW.h
    symbols: [HNSW, storage_idx_t, levels, offsets, neighbors, entry_point, max_level, efConstruction, efSearch, search_method, is_similarity, neighbor_range]
  - path: faiss/impl/HNSW.cpp
    symbols: [neighbor_range, random_level, set_default_probas, reset, prepare_level_tab, search, permute_entries]
---

# IndexHNSW 封装与图存储适配：适配层持有存储、图内核只管连边

## 先讲个场景

你从 `index_factory` 拿到一个字符串 `"HNSW64"` 造出的 `Index*`，按三步契约走完 `train`、`add`、`search`，一切正常。这时你想把向量压缩一下省内存，于是换成 `IndexHNSWPQ`；再后来你想试 RaBitQ 的 1 位码，于是换成 `IndexHNSWRaBitQ`。三张索引的查询代码一行没改，图搜索的调用路径也没变——变的只是向量存在哪里、距离怎么算。

同样一批数据，也可以走 `IndexHNSWFlat` 把原始 fp32 向量原样存进 `IndexFlatL2`，或者走 `IndexHNSW2Level` 把两级量化码藏进 `Index2Layer`。这些索引对外都表现为一个普通的 `Index*`，都支持 `add`、`search`、`reset` 三个动作。

问题来了：HNSW 图算法明明要反复算「这个点到那个点有多远」，它凭什么不知道向量存在哪？如果图内核直接读 fp32 数组，换 PQ 码就得改一遍算法。faiss 的答案是把这件事拆成两层：外面一层 `IndexHNSW` 持有一个 `Index* storage`，里面一层 `HNSW` 只持有 `int32_t` 的节点编号和邻接表。这一页讲的是这两层怎么接起来、彼此的边界划在哪、以及换存储时到底有哪些东西不需要动。

## 一句话职责

`IndexHNSW` 是一个把顺序存储索引包装成 HNSW 图索引的适配层：它持有 `HNSW hnsw` 与 `Index* storage` 两个成员，把 `train` 转发给存储、`add` 先存向量再让图建边、`search` 通过 `storage->get_distance_computer()` 借一个距离计算器给图内核；图内核 `HNSW` 只认 `int32_t` 的节点号，读写 `levels`、`offsets`、`neighbors` 三张扁平表。

## 机制是什么

### 图内核不存向量，只存节点编号

`HNSW` 结构体开头就定义了 `using storage_idx_t = int32_t`，并注明「internal storage of vectors (32 bits: this is expensive)」。它的全部持久状态是：`levels`（每个向量的随机层数）、`offsets`（每个向量在邻居表里的起始下标）、`neighbors`（所有层的邻接表拼在一起的扁平数组）、`entry_point` 与 `max_level`。没有一处出现 `float*` 向量数据。

这意味着图内核回答「节点 i 到节点 j 的距离」时，必须借外部的距离计算器。`HNSW::search` 与 `HNSW::search_level_0` 的第一个参数都是 `DistanceComputer& qdis`：调用方先设置查询向量 `qdis.set_query(...)`，图内核沿邻居表走时反复调 `operator()` 或 `symmetric_dis(i, j)`。距离怎么算、向量是 fp32 还是 PQ 码、有没有做量化误差修正，全由这个计算器决定，图内核一概不知。

### 适配层负责「借计算器」

`IndexHNSW.cpp` 的匿名命名空间里有一个小函数 `storage_distance_computer(const Index* storage)`，函数体只有一句 `return storage->get_distance_computer();`。它看起来多余，却是整条适配链的关键：所有需要距离计算的地方——`hnsw_search`、`hnsw_add_vertices_deterministic`、`search_level_0`、`init_level_0_from_knngraph`、`reorder_links`——都通过它拿计算器，没有一处直接读 `storage` 的内部字段。

`IndexHNSW::get_distance_computer()` 也直接转发给 `storage`。这样 `IndexHNSW` 自己作为一个 `Index*` 被别人（比如 `IndexRefine` 的 `refine_index`）包装时，别人拿到的仍然是底层存储的距离计算器，组合链能继续往下传。

<figure class="wiki-viz" data-viz="faiss-hnsw-adapter-layers" data-kind="arch-layers" data-title="适配层与图内核的分层依赖：IndexHNSW 持有存储与距离计算器，HNSW 只认节点编号与邻接表"></figure>

### 两个构造函数决定「谁来拥有存储」

`IndexHNSW` 有两个构造入口。`IndexHNSW(int d, int M, MetricType metric)` 只建图（`hnsw(M)`），`storage` 保持 `nullptr`、`own_fields` 保持 `false`——直接用它调 `train` 或 `add` 会抛异常，提示「Please use IndexHNSWFlat (or variants) instead of IndexHNSW directly」。它是给子类用的基座。

`IndexHNSW(Index* storage, int M)` 接收一个现成的索引指针，并把 `d`、`metric_type`、`metric_arg` 都从它抄过来，同时设置 `hnsw.is_similarity = is_similarity_metric(metric_type)`。这类构造函数一般不置 `own_fields=true`——那是子类的事：`IndexHNSWFlat` 构造时 `new IndexFlatL2(d_in)` 再置 `own_fields = true`，`IndexHNSWPQ` 传 `new IndexPQ(...)` 也置 `own_fields = true`，`IndexHNSWSQ` 与 `IndexHNSWRaBitQ` 同理。析构函数里只有一句 `if (own_fields) delete storage;`，所有权完全由这个布尔决定。

`is_similarity` 是另一个必须同步的字段：`HNSW.h` 的注释明确它「Not serialized: must be re-set by the owning Index after loading」，所以反序列化后也要由适配层重新写一遍，否则内积索引的排序方向会反。

### 同一套图、六种存储

`IndexHNSW.h` 里跟着一串子类，每一个都只是「换一个 storage」：

| 子类 | 存储索引 | 构造时对 `is_trained` 的处理 |
|---|---|---|
| `IndexHNSWFlat` | `IndexFlatL2` 或 `IndexFlat` | 显式置 `true`，原向量无需训练 |
| `IndexHNSWFlatPanorama` | 继承 `IndexHNSWFlat` | 另存 `cum_sums`，开启 `SM_PANORAMA` |
| `IndexHNSWPQ` | `IndexPQ` | 置 `false`，`train` 后再算 `compute_sdc_table()` |
| `IndexHNSWSQ` | `IndexScalarQuantizer` | 直接抄 `storage->is_trained` |
| `IndexHNSWRaBitQ` | `IndexRaBitQ` | 抄 `storage->is_trained`，按 `nb_bits` 选 `SM_RABITQ` 或 `SM_DEFAULT` |
| `IndexHNSW2Level` | `Index2Layer` | 置 `false` |
| `IndexHNSWCagra` | 继承 `IndexHNSWFlat` | 支持 `base_level_only`，从 GPU CAGRA 导入现成基础层图 |

这张表说明适配层的边界：子类只负责「选哪个存储、设什么初值」，不重写图算法。`IndexHNSWPQ::train` 唯一多做的一句是 `compute_sdc_table()`，为 PQ 的对称距离查表预计算——这是存储自身的需要，不是图算法的需要。

### 它不解决什么

适配层不检查 `d` 与存储维度是否一致（构造时直接从存储抄 `d`，所以其实没有不一致的机会），不负责向量内容的编码（那是 `sa_encode` 的事），也不负责图的连边规则（那是 `HNSW::shrink_neighbor_list` 的事）。它只解决一件事：让图的每一次距离查询都经过同一个可替换的计算器入口。

<figure class="wiki-viz" data-viz="faiss-hnsw-own-relation" data-kind="graph-relate" data-title="索引对象到图结构与向量存储的拥有关系：hnsw 与 storage 是两个独立成员，own_fields 决定谁负责释放"></figure>

## 数据结构长什么样

### `IndexHNSW` 的成员布局

```cpp
struct IndexHNSW : Index {
    using storage_idx_t = HNSW::storage_idx_t;
    HNSW hnsw;                       // 图结构，按值持有
    bool own_fields = false;         // 是否拥有 storage
    Index* storage = nullptr;        // 顺序存储，按指针持有
    bool init_level0 = true;
    bool keep_max_size_level0 = false;
    int level_0_link_samples_per_node = 3;
    std::optional<bool> use_visited_hashset;
};
```

`hnsw` 按值持有，`storage` 按指针持有——这个区别决定了释放语义：索引析构时 `hnsw` 自动析构，`storage` 只有在 `own_fields` 为真时才 `delete`。`reset()` 则两边都清：`hnsw.reset()` 把 `max_level` 与 `entry_point` 置回 -1、清空 `offsets`/`levels`/`neighbors` 并重新压入 `offsets.push_back(0)`；`storage->reset()` 清向量；最后 `this->ntotal = 0`。注意 `is_trained` 不在 `reset` 里改——码本来自训练集，不随库内容清空。

### `HNSW` 的三张扁平表

`levels[i]` 是第 i 个点的层数（基础层记为 1），`offsets[i]` 是它在 `neighbors` 里的起点，`offsets` 长度是 `ntotal + 1`。第 i 个点第 l 层的邻居区间由 `neighbor_range(i, l, &begin, &end)` 算出：`begin = offsets[i] + cum_nb_neighbors(l)`，`end = offsets[i] + cum_nb_neighbors(l + 1)`。

| 字段 | 类型 | 初值 | 谁改它 |
|---|---|---|---|
| `levels` | `vector<int>` | 空 | `prepare_level_tab` |
| `offsets` | `vector<size_t>` | `[0]` | `prepare_level_tab`、`reset` |
| `neighbors` | `MaybeOwnedVector<storage_idx_t>` | 空 | 建边阶段，`-1` 表示空位 |
| `entry_point` | `int32_t` | `-1` | 首个批次/更高层出现时 |
| `max_level` | `int` | `-1` | 同上 |
| `efConstruction` | `int` | `40` | 调用方 |
| `efSearch` | `int` | `16` | 调用方或 `SearchParametersHNSW` |
| `search_method` | `Search_method_t` | `SM_DEFAULT` | 子类构造/反序列化后 |

`neighbors` 的类型是 `MaybeOwnedVector<storage_idx_t>` 而不是 `vector`，意味着它可以是一段 mmap/共享视图——这与 `IndexFlatCodes::codes` 的处理是同一套所有权思路。三张表合起来的内存占用只跟向量数与 `M` 有关，跟向量的维度、是否压缩完全无关：一个 768 维的 fp32 索引与一个 768 维量化到 8 位码的索引，只要节点数相同，图这一侧占用的字节数就是相同的。

### 邻居槽位为什么在第一次 add 时就要定型

`set_default_probas(M, 1.0 / log(M))` 在 `HNSW` 构造时就按层概率把 `cum_nneighbor_per_level` 累加出来：第零层每点 `2 * M` 个槽，往上每层 `M` 个槽，一直累加到概率低于 `1e-9` 为止。`prepare_level_tab` 给新点分配层数后，`offsets` 按每个点分到的累计槽位数逐个后移，`neighbors` 一次性扩容到位。这就是为什么源码注释强调 `cum_nneighbor_per_level`「should not be changed after first add」——它已经编码进了每个点的偏移，事后改它会让所有点的区间错位。空缺的邻居槽写 `-1`，`neighbor_range` 只看区间边界，搜索与建图时遇到负数就提前停。

理解这一点也就理解了「换存储不动图」的另一半含义：图的内存在 `add` 的第一步就已按 `M` 定型，存储侧以后怎么增长、码长怎么变，都不会反过来改变邻居表的形状。真正能让图尺寸变化的只有两个开关：`keep_max_size_level0` 决定第零层是否补满，而 `M` 本身在构造后不再变。

### 搜索期参数的两个来源

`hnsw_search` 一开始取 `int efSearch = hnsw.efSearch`，如果传了 `params` 且能 `dynamic_cast<const SearchParametersHNSW*>` 成功，就用参数对象里的 `efSearch` 覆盖。参数对象仍归调用方所有，不进索引存储。同一份索引可以同时被两组不同 `efSearch` 并发查——这在 `IndexHNSW` 这一层是安全的，因为 `hnsw` 的搜索路径只读邻接表。

### `init_level0` 与 `keep_max_size_level0` 两个开关

这两个字段不是给普通用户调的。`init_level0 = false` 用于 `GpuIndexCagra::copyTo(IndexHNSWCagra*)`：基础层图从 CAGRA 索引整份拷过来，不需要重新初始化。`keep_max_size_level0 = true` 让第零层邻居填满到 `2 * M`，用于 `IndexHNSWCagra` 构造一个完整的基础层图再 `copyFrom`。`hnsw_add_vertices_deterministic` 把这两个布尔一路传到 `compute_forward_links_deterministic` 与 `merge_reverse_links_deterministic`，图算法内部据此决定剪枝后是否补满。

## 怎么实现的

### `train`：图不训练，存储才训练

`IndexHNSW::train` 先抛检查：`storage` 为空就报「请用 IndexHNSWFlat 等变体而不是直接用 IndexHNSW」。然后 `storage->train(n, x)`，最后 `is_trained = true`。源码注释写得很直白：`hnsw structure does not require training`。所以 `IndexHNSWFlat` 可以在构造时就把 `is_trained` 置 `true`——它的存储 `IndexFlatL2` 也不需要训练；而 `IndexHNSWPQ` 必须置 `false`，因为 `IndexPQ` 要训码本。

### `add`：先存向量，再让图对着新向量建边

`IndexHNSW::add` 的顺序是这一页最该记住的五步。第一步查 `storage` 非空，第二步 `FAISS_THROW_IF_NOT(is_trained)`。第三步 `size_t n0 = ntotal`（记下旧向量数），`storage->add(n, x)`，然后 `ntotal = storage->ntotal`——`ntotal` 直接从存储抄，不自己维护。

第四步算 `bool preset_levels = hnsw.levels.size() == ntotal`，判断层数表是否已经预置好（CAGRA 导入的场景会预置）。第五步调 `hnsw_add_vertices_deterministic`，把 `n0`、`n`、`d`、两个开关、`preset_levels`、`verbose`、一个造距离计算器的 lambda、一个设查询向量的 lambda 一起交出去。注意传入的 `x` 是调用方的 fp32 数组，而 `set_query` 的 lambda 用 `x + (pt_id - n0) * d` 定位——图建边时用原始查询，距离计算器内部才决定要不要编码。

<figure class="wiki-viz" data-viz="faiss-hnsw-add-fork" data-kind="flow-chart" data-title="一次 add 的写入分叉：先存向量、再由图按层分桶建正向边与反向边，两次代价分别落在存储与图"></figure>

### 图建边的两阶段与适配器的关系

`hnsw_add_vertices_deterministic` 先把新点按层数分桶（高层的先处理），桶内做前缀加倍的批，`theta` 取 `ntotal` 的 2%。每个批次分两阶段：阶段 A 对着快照算正向边，把反向边记进 `reverse_edges`；阶段 B 按 `dest` 的低 8 位分桶、原地循环排序分组，每个目的点只由一个线程做 `merge_reverse_links_deterministic`。这套确定性建图与 `IndexHNSW` 适配层无关，但它接收的两个 lambda 全由适配层提供——这就是边界的具体形状：适配器给「怎么算距离、怎么取查询点」，内核给「连谁、按什么顺序连」。

### `search`：三种入口共用一条 `hnsw_search`

`search`、`range_search`、`search1` 三个入口都只做一件事：按 `is_similarity_metric(metric_type)` 选比较器——真则 `HNSW::C_similarity`（`CMin`，大者更优），假则 `HNSW::C_distance`（`CMax`，小者更优）——构造对应的 `HeapBlockResultHandler` 或 `RangeSearchBlockResultHandler`，然后调同一个 `hnsw_search` 模板函数。`search` 入口还有一个 `k > 0` 的检查，但不查 `is_trained`：图只要建起来了就能走。

`hnsw_search` 内部按 `check_period` 分块并行，每块里每个线程拿一个 `VisitedTable::get_reusable`、一个 `storage_distance_computer(index->storage)` 与一个 result handler，然后对每个查询 `dis->set_query(...)` 并调 `hnsw.search(*dis, index, *res, *vt, params)`。这里 `index` 指针也被传进图内核，是为了 Panorama 这类专用搜索能读索引上的附加状态——注释明确说这是为了避免重写两套搜索逻辑。

### `reconstruct` 与 `permute_entries`：必须绕回存储

`IndexHNSW::reconstruct(key, recons)` 只有一句 `storage->reconstruct(key, recons)`。`permute_entries(perm)` 则先 `dynamic_cast<IndexFlatCodes*>(storage)`，转不动就抛「don't know how to permute this index」，转得动就先 `flat_storage->permute_entries(perm)` 再 `hnsw.permute_entries(perm)`。这条限制说明：向量的重排与图节点编号的重排必须同步，而只有平铺码存储支持前者，所以 RaBitQ 之外的压缩存储走不了这条路。

### `add_level_0_links_from_sample`：适配层独有的补丁

`IndexIVF` 用 HNSW 当粗量化器时，小 `efSearch` 会让搜索停在「sink 节点」——很多向量的最近点其实在别处，但图在第零层没有指向它的边。`IndexHNSW` 为此提供 `add_level_0_links_from_sample` 及其 `_ex`、_encoded 两个变体：从样本搜索结果里用 `find_sinks` 找「落点集中且明显有更近点」的汇点，再用 `link_sink` 给它补边——先填空格，不够就替换最远的边，但至少保留一半旧边。`level_0_link_samples_per_node` 默认 3，控制采样量；这个值不写进索引格式。`IndexIVF::train` 在加完中心后会自动调它。

## 一次操作里数据怎么变

拿一个 `IndexHNSWPQ`（`d = 128`、`pq_m = 16`、`M = 32`）走一次完整流程，只看五个量：`is_trained`、`storage->ntotal`、`ntotal`、`hnsw.levels.size()`、`hnsw.neighbors.size()`。

| 步 | 动作 | `is_trained` | storage 数 | ntotal | levels | neighbors |
|---|---|---|---|---|---|---|
| 0 | 构造完成 | `false` | 0 | 0 | 0 | 0 |
| 1 | `train(2048, x)` | `true` | 0（没 add 训练向量） | 0 | 0 | 0 |
| 2 | `add(1000, x)` 的 `storage->add` | `true` | 1000 | 1000 | 0 | 0 |
| 3 | `prepare_level_tab` | `true` | 1000 | 1000 | 1000 | 1000×`cum_nb_neighbors(top)` |
| 4 | 建边阶段 A/B 完成 | `true` | 1000 | 1000 | 1000 | 不变，内容从 -1 换成节点号 |
| 5 | `search(1, q, 10)` | `true` | 1000 | 1000 | 1000 | 只读 |

第 2、3 步之间的窗口是关键：`storage` 已经有 1000 条 PQ 码，`ntotal` 也已同步，但图的 `levels` 还是空的，此时 `search` 虽然入口只查 `k > 0`，图内核会因为 `entry_point == -1` 得不到任何结果——适配层没有额外状态位来表达「图尚未建好」，一致性靠 `add` 的执行顺序保证。

第 3 步的 `neighbors` 大小在创建时一次性定型：`cum_nneighbor_per_level` 在 `set_default_probas` 里按第零层 `2*M`、其余层 `M` 累加，每个向量分到的槽位数是 `cum_nb_neighbors(top_level)`。所以换存储不会影响图的内存占用——`IndexHNSWFlat` 与 `IndexHNSWPQ` 用同样 `M` 时，`hnsw.neighbors` 完全一样大，差的只是 `storage` 那一块。

现在把每一步的代价拆开看，就能回答「两次代价各花在哪」。第 2 步 `storage->add` 是一次**逐向量的编码开销**：`IndexHNSWFlat` memcpy 一个 `4*d` 字节的浮点数组，`IndexHNSWPQ` 要把 d 维切成 M 段、每段按码本找最近子中心写成一个字节，`IndexHNSWRaBitQ` 要做 1 位符号量化。这一步的耗时随存储类型差异巨大，但它的产出只是让 `storage` 里多了一条可按 id 取回的码。第 3 到第 4 步是**一次性图结构开销**：`prepare_level_tab` 给每个点掷一次随机层数，阶段 A 对每个新点从入口贪心搜出候选并算正向边，阶段 B 按目的点分组把反向边归并进来。这两步的耗时主要由 `M`、`efConstruction` 和图的连通性决定，与向量是 fp32 还是 1 位码关系很小——因为距离Calculator把编码差异藏在了虚调用后面。

搜索时的数据流则相反：`search` 不改任何字段，只读 `levels`、`neighbors`、`entry_point`，通过 `DistanceComputer` 现算查询点到邻居的距离。唯一变化的运行时状态是 `VisitedTable` 里的访问标记（版本号推进）与 `hnsw_stats` 的计数累加——前者是线程局部的临时去重结构，后者在开启统计时才写。所以 HNSW 这一侧是「写入贵、查询只读」，与 IVF 的倒排写入/探查模式类似，但代价落在图而非桶。

再看生命周期的两端。`reset()` 调用 `hnsw.reset()`（把 `max_level`、`entry_point` 归 -1，清空三张表并压回 `offsets = [0]`）与 `storage->reset()`（清向量码），最后 `ntotal = 0`；`is_trained` 不碰——码本仍在，重置后可直接 `add`。析构时 `hnsw` 随对象自动析构，`storage` 只有 `own_fields == true` 才 delete。一个常见的困惑是「reset 后第一次 add 会不会把 entry_point 当成老节点」：不会，因为 `reset` 已经把它清成 -1，`hnsw_add_vertices_deterministic` 在首个批次会重新选入口。

## 关键取舍

### 取舍一：`hnsw` 按值持有，`storage` 按指针持有

图结构小且固定（每个点几十个 int），按值持有让它随索引对象一起构造、析构、序列化，不需要单独管理生命周期。向量存储可能很大、可能是 mmap 视图、可能被多个索引共享，用指针加 `own_fields` 让所有权可配置。代价是 `own_fields` 这个布尔必须每个子类自己记得设——`IndexHNSW2Level` 与 `IndexHNSWCagra` 都设了，但裸 `IndexHNSW(storage, M)` 不设，调用方忘了 `delete` 就泄漏。

### 取舍二：距离计算器每次调用现借，不缓存进图

如果图内核缓存一个 `DistanceComputer*`，换存储就得通知图更新指针，还得处理计算器里线程局部状态的失效。现在每次搜索、每次建图都从 `storage->get_distance_computer()` 现造一个，代价是一次虚调用加一个小对象构造，换来的是图内核完全不认识存储类型。这是「用一点调用开销换类型解耦」的典型。

### 取舍三：`ntotal` 从存储抄，不自己累加

`IndexHNSW::add` 末尾 `ntotal = storage->ntotal`，`reset` 末尾 `ntotal = 0`。好处是存储侧 `add` 若因故少加了（虽然正常不会），索引计数不会漂移；坏处是 `IndexHNSW` 的 `ntotal` 不是独立信息，问「图里有多少点」其实是在问「存储里有多少向量」。`hnsw.levels.size()` 才是图自己的计数，两者在 `add` 的中途短暂不等。

### 取舍四：多种搜索模式用 `search_method` 枚举切换，而不是继承多套图算法

`SM_DEFAULT`、`SM_PANORAMA`、`SM_RABITQ` 三个值由子类构造或 `nb_bits` 决定，图内核在执行时按这个字段选专用路径。好处是 `HNSW` 类只有一个，子类不必复制搜索代码；坏处是这个字段不序列化，反序列化后必须重设，且 `IndexHNSWFlatPanorama` 的注释承认它的召回「不保证与 vanilla HNSW 相同」——同一张图、不同的距离精度，搜索语义并不等价。

## 边界与常见误解

**误解一：以为 `HNSW` 里面存着向量。** 它只存 `int32_t` 节点号与邻接表，向量在 `storage` 里。图内核算距离全靠外部传入的 `DistanceComputer`。

**误解二：以为 `IndexHNSW` 的析构一定会释放 `storage`。** 只有 `own_fields == true` 才 `delete`。裸构造 `IndexHNSW(storage, M)` 的调用方仍要自己管存储的生命期。

**误解三：以为 `train` 会训练图。** 图不需要训练，`IndexHNSW::train` 只是把 `train` 转发给 `storage` 再置 `is_trained = true`。图是在 `add` 时随向量到达逐步长出来的。

**误解四：以为 `add` 是「先建边再存向量」。** 顺序相反：`storage->add` 先落码，`ntotal` 同步，然后才 `hnsw_add_vertices_deterministic` 建边。中途失败的后果是存储有数据、图没建完。

**误解五：以为换存储要改图算法。** 不需要。`IndexHNSWPQ`、`IndexHNSWSQ`、`IndexHNSWRaBitQ` 都没有重写图搜索，只换了 `storage` 与几个初值。真正每个子类都要做的是设置 `hnsw.is_similarity` 与 `search_method` 这类派生状态。

**误解六：以为 `reset` 会把索引退回「未训练」。** 它只清 `hnsw` 与 `storage` 的内容、`ntotal` 归零，不动 `is_trained`。PQ 码本还在，重置后可以直接 `add`。

**误解七：以为 `IndexHNSW` 一定能 `permute_entries`。** 只有 `storage` 能 `dynamic_cast` 成 `IndexFlatCodes` 才行，否则抛异常。`IndexHNSWPQ` 这类用 `IndexPQ` 存储的索引走不通这条路。重排必须同时置换向量码与图节点号，缺任何一边都会让邻接表指向错误的向量。

**误解八：以为图在 `add` 之前就有入口。** 构造完成时 `entry_point == -1`、`max_level == -1`。它们是在第一次 `hnsw_add_vertices_deterministic` 的首个批次里被设成 `order[i0]` 与当前层号的；增量 `add` 时只有新点层数高于现有 `max_level` 才会 `raise_entry_point`。所以空图上调搜索即使不抛异常也拿不到任何邻居。

**误解九：以为 `IndexHNSWCagra` 的 `base_level_only` 只是性能优化。** 它把索引变成不可变：基础层图直接从 GPU CAGRA 拷进来，上层不建，`add` 路径被放弃。换来了零建图代价，也失去了增量写入能力——这是适配层开关里少数几个会真正改变可用动作的开关。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `faiss/IndexHNSW.h` | `IndexHNSW` | `hnsw` + `storage` 双成员，全部虚方法声明 |
| `faiss/IndexHNSW.h` | `own_fields` | 决定析构时是否 `delete storage` |
| `faiss/IndexHNSW.h` | `IndexHNSWFlat` / `IndexHNSWPQ` / `IndexHNSWSQ` | 换存储的三个典型子类 |
| `faiss/IndexHNSW.cpp` | `storage_distance_computer` | 从存储现借距离计算器的唯一点 |
| `faiss/IndexHNSW.cpp` | `IndexHNSW::add` | 先存向量再建边的五步顺序 |
| `faiss/IndexHNSW.cpp` | `hnsw_add_vertices_deterministic` | 两阶段确定性建图入口 |
| `faiss/IndexHNSW.cpp` | `hnsw_search` | 三个搜索入口共用的并行调度 |
| `faiss/impl/HNSW.h` | `storage_idx_t` / `levels` / `offsets` / `neighbors` | 图内核的三张扁平表与节点编号类型 |
| `faiss/impl/HNSW.h` | `search_method` / `is_similarity` | 不序列化、由适配层重设的派生状态 |
| `faiss/impl/HNSW.cpp` | `neighbor_range` | 从 offsets 与累计邻居数算出第 l 层区间 |

## 参考

- [faiss 官方仓库](https://github.com/facebookresearch/faiss)：`IndexHNSW.h` / `IndexHNSW.cpp` / `impl/HNSW.h` 是本页全部符号的出处。
- [HNSW 原始论文（Malkov & Yashunin）](https://arxiv.org/abs/1603.09320)：分层可导航小世界图的层数概率与贪心插入算法。
- [faiss wiki: Guidelines to choose an index](https://github.com/facebookresearch/faiss/wiki/Guidelines-to-choose-an-index)：Flat / PQ / SQ / RaBitQ 几种 HNSW 存储的选型依据。

## 与主核 / AI 的关系

主核的多模态索引层同样面对「图算法与向量存储分离」的问题，但把边界放在了不同的地方：faiss 用 C++ 的成员指针与 `get_distance_computer()` 虚调用做适配，边界在编译期的类型系统里；主核用定长记录与 `vindex` 把图节点号直接当行号，边界在数据布局里。五条工程启示：

1. **算法只认稳定的小 ID。** `HNSW` 全程用 `int32_t`，不碰向量指针，所以存储换成 PQ 码也不用改一行图代码。给 agent 设计可替换后端时，先约定一个窄的稳定句柄。

2. **借资源比缓存资源更容易换后端。** 每次现借 `DistanceComputer` 只多一次虚调用，却让整个图内核与存储类型解耦。这点开销通常远低于「换实现要改多少处」的代价。

3. **所有权布尔要显式且要逐个子类检查。** `own_fields` 漏设就泄漏，`is_similarity` 漏设就排序反向，两者都不参与编译期检查。让 agent 生成这类代码时，最好把「谁拥有、谁是派生状态」写进构造函数签名或工厂参数，而不是留一个默认 `false`。

4. **派生状态不持久化就必须在加载后重建。** `search_method` 与 `is_similarity` 都不写进索引格式，反序列化路径漏一句重设，搜索语义就悄悄变了。凡是不存盘的状态，都要有一条明确的重建清单。

5. **顺序即状态。** 图在 `add` 的第二阶段才建边，中途失败会留下「有向量、没图」的状态，而 `IndexHNSW` 没有第三个布尔表达它。凡是靠执行顺序保证一致性的地方，都要想清楚崩溃或异常后谁来兜底。

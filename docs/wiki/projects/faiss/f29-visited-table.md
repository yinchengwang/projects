---
project: faiss
feature: visited-table
title: VisitedTable 已访问标记表：版本号去重与图搜索防重复扩展
page_type: feature
schema_version: 2
refs:
  - path: faiss/impl/VisitedTable.h
    symbols: [VisitedTable, VisitedTableSet, VisitedTableVector, ensure_size, visno, visited, get_reusable, create, advance, prefetch]
  - path: faiss/impl/VisitedTable.cpp
    symbols: [visited_table_hashset_threshold, create, get_reusable, advance]
  - path: faiss/impl/HNSW.cpp
    symbols: [search_neighbors_to_add_fixVT, search_from_candidates_fixVT, vt, VTType, advance]
  - path: faiss/impl/NSG.cpp
    symbols: [search_on_graph, tree_grow, dfs, attach_unlinked, sync_prune, link]
  - path: faiss/IndexHNSW.cpp
    symbols: [get_reusable, create, vt]
---

# VisitedTable 已访问标记表：版本号去重与图搜索防重复扩展

## 先讲个场景

你在调一个 HNSW 或 NSG 索引的搜索延迟，发现同一批查询里距离计算次数比预期高出一大截。把图画出来自查，才看到问题不在图本身：图是有环的，节点 A 连着 B 和 C，B 与 C 又都连着 D，于是从 A 出发的两条路径都会走到 D。每走到 D 一次，搜索就对它算一次距离、检查一次邻居、再看一遍它已经看过的那几个点。如果搜索路径再绕回 A，这个过程可以无限重复——图搜索本来就没有「树」那种天然的父节点剪枝。

直觉解法是给每个查询配一张「我来过没有」的表，走到一个节点先查表，来过就跳过。但这张表本身有个性能陷阱：一个一千万点的索引，若每次查询都把一千万个标记清零，清零成本会盖过搜索本身。更糟的是图搜索通常一次请求里并发跑很多路，谁来负责这张表的生命周期、什么时候清、清了会不会影响另一路，都会变成新的问题。

faiss 把这些纠结收进 `faiss/impl/VisitedTable.h` 里一个只有几十行的抽象基类。它把「查、标、清、预取」四个动作做成虚函数，提供字节数组与哈希集合两种实现，并用版本号让「清零」变成几乎免费的加法。这一页讲清这张表怎么表示、怎么选、以及调用方那句 `if (!vt.set(id)) continue;` 为什么就是图搜索不绕圈的真正防线。

## 一句话职责

`VisitedTable` 是 faiss 图搜索共用的「已访问集合」抽象：`set(no)` 标记节点并返回是否首次标记、`get(no)` 查询标记、`advance()` 把整表逻辑清零、另有 `prefetch` 与 `reserve` 两个辅助动作；实现分字节数组版与哈希集合版，由 `create` 按规模选、`get_reusable` 按线程复用，让「同一次搜索里每个节点最多扩展一次」既能成立又不付每次全表清零的代价。

## 机制是什么

### 去重的目标是「一次搜索内每个节点只扩展一次」

图搜索的候选队列会反复遇到同一节点：它从两条不同路径进队列，或者邻居表里有反向边把它再次送回来。如果扩展前不检查，距离函数会重复算、邻居会重复遍历，环上甚至会打转。`VisitedTable` 的职责就是把「已经算过距离并扩展过的点」记下来，让后续到达直接跳过。

注意语义边界：这张表管的是**一次搜索内部**的去重，不是跨请求缓存。搜索开始时表必须是干净的，搜索结束时通过 `advance()` 把它归还成下一次能用的干净状态。基类注释把这件事写得很直接——`reset all flags to false`，但实现上「逻辑清零」与「物理清零」是两回事，后面会展开。

### `set` 的返回值才是调用方真正需要的

`virtual bool set(size_t no) = 0;` 不只是写标记，它还返回「这次调用是否改变了标记」：首次标记返回 `true`，已经标记过返回 `false`。这一个布尔值把「查表 + 写表」合并成一次操作，调用方因此能写出一行判断完成分流：

```cpp
if (!vt.set(nodeId)) {
    continue;
}
float dis = qdis(nodeId);
```

如果接口只提供 `get` 与 `set` 两个动作，调用方就得先查再写，在多线程或重入场景下还要自己保证两步之间没人插队。把返回值定义在 `set` 上，让「首次到达才扩展」成为原子语义，是这份接口最关键的设计决定。

### 字节数组版：每节点一个版本号字节

`VisitedTableVector` 的字段只有两个：`std::vector<uint8_t> visited` 与 `uint8_t visno`（注释写明版本号范围 1..254）。节点编号 `no` 直接当数组下标，`visited[no] == visno` 就表示「本轮已访问」。这里要说清一个常见误记：源码存的是**每个节点一个 `uint8_t` 字节**，不是一位；一个一千万点的表占约 10 MB，而不是 1.25 MB。

`ensure_size(size)` 只扩容不收缩，容量在复用中保留；`prefetch(no)` 走 `prefetch_L2(&visited[no])`，让即将访问的标记提前进缓存。这些都是为了同一个目标：让 `get`/`set` 变成一次下标访问加一次字节比较。

### 版本号怎样代替整表清零

`advance()` 的实现是这份机制的核心：若 `visno < 254` 就 `++visno`，否则对整个 `visited` 做一次 `memset` 归零并把 `visno` 设回 1。换句话说，绝大部分查询之间只改一个字节的计数器；只有每 250 次左右才真正扫一遍数组。注释解释了为什么上限是 254 而不是 255——「有时候会用 `visno` 和 `visno+1` 两个值」。

这个技巧的前提是标记值可以任意选：调用方从不读「标记里存的是几」，只关心「是否等于本轮版本号」。把绝对标记换成相对版本，就把 O(size) 的清零摊薄成了 O(1) 的加法。

### 哈希集合版：为超大表换掉内存

`VisitedTableSet` 用一个 `std::unordered_set<size_t> visited_set`，`set` 走 `insert(no).second`、`get` 走 `count(no)`、`advance` 走 `clear()`。构造是 O(1)，`advance` 是 O(已访问点数) 而不是 O(总节点数)——当表远大于一次搜索真正访问的点数时，哈希集合反而更省。代价是 `get`/`set` 的常数因子更高，`prefetch` 只能做空操作。

`create(size, use_hashset)` 用全局阈值在这两者之间切：`size >= visited_table_hashset_threshold` 时选集合版。阈值默认是 `10000000`，源码注释明确说它只是「当前估算的交叉点，不是被证明过的」，会随维度、工作集与缓存压力漂移。调用方可以传 `use_hashset` 显式覆盖这个选择。

### 工厂与复用是两个不同的入口

`create` 每次返回一个新的 `unique_ptr`，由调用方持有，适合搜索路径较长、表在多次调用间传递的场景。`get_reusable(size, use_hashset)` 返回线程局部静态对象的引用，先 `ensure_size` 再 `advance`，把「分配一次、跨搜索复用」做成默认路径；注释写明返回对象由 thread-local storage 拥有，不能 delete，也不能跨当前搜索在同一线程之外使用。图索引里这两种入口都在用：HNSW 的批量查询路径与 PiPNN 搜索走 `get_reusable`，NNDescent 与 NSG 的建图搜索走 `create`。

## 数据结构长什么样

### 抽象接口的五个动作

```cpp
struct VisitedTable {
    virtual ~VisitedTable() = default;
    virtual bool set(size_t no) = 0;
    virtual bool get(size_t no) const = 0;
    virtual void prefetch(size_t no) const = 0;
    virtual void reserve(size_t /*n*/) {}
    virtual void advance() = 0;
    static std::unique_ptr<VisitedTable> create(
            size_t size, std::optional<bool> use_hashset = std::nullopt);
    static VisitedTable& get_reusable(
            size_t size, std::optional<bool> use_hashset = std::nullopt);
};
```

| 动作 | 返回值 | 语义 | 字节表实现 | 集合实现 |
|---|---|---|---|---|
| `set(no)` | `bool` | 标记并返回是否首次 | 比较再写 `visited[no] = visno` | `insert(no).second` |
| `get(no)` | `bool` | 是否本轮访问过 | `visited[no] == visno` | `count(no) != 0` |
| `prefetch(no)` | void | 提前把标记载入缓存 | `prefetch_L2` | 空操作 |
| `reserve(n)` | void | 预留空间避免重哈希 | 默认空实现 | `visited_set.reserve(n)` |
| `advance()` | void | 逻辑清零进入下一轮 | 版本号自增或 memset | `clear()` |

`reserve` 在基类里有默认空实现，所以不是每个实现都必须重写——字节表不需要预留，因为它按节点编号直接下标访问。这是接口对「不同实现有不同成本模型」的让步。

<figure class="wiki-viz" data-viz="faiss-visited-table-layout" data-kind="struct-layout" data-title="VisitedTableVector 的逐节点字节表与版本号布局：为什么 advance 只是改一个计数器"></figure>

### 字节表里的两个字段

`VisitedTableVector` 的构造函数是 `explicit VisitedTableVector(size_t size) : visited(size, 0)`，即按节点数分配等长的字节数组，全部初始化为 0；`visno` 初值 1。`visited[no]` 的含义是「这个槽位上一次被标记时用的版本号」，只有等于当前 `visno` 才算已访问。

| 字段 | 类型 | 初值 | 作用 |
|---|---|---|---|
| `visited` | `std::vector<uint8_t>` | 长度 `size`，全 0 | 每节点一个字节，存标记时的版本号 |
| `visno` | `uint8_t` | 1 | 当前轮次版本号，取值 1..254 |
| `visited_table_hashset_threshold` | `size_t`（全局） | 10000000 | 超过这个规模默认改用哈希集合 |

数组只增不减：`ensure_size(size)` 在 `visited.size() < size` 时 `resize(size, 0)`，新增槽位天然读作未访问。这让同一个 thread-local 表可以服务不同大小的索引，而旧容量不会白白丢掉。

### 集合版的字段更少

`VisitedTableSet` 只有一个 `visited_set`。它不预分配与节点数成正比的空间，所以即使索引有一亿个点，一次只访问两百个点也只存两百个键。`reserve(n)` 是给调用方的提前量：NSG 的 `search_on_graph` 在初始化候选点前调用 `vt.reserve(pool_size)`，就是为了避免搜索过程中反复重哈希。

### 工厂的判定顺序

`create` 与 `get_reusable` 的第一步完全一样：`bool use_set = use_hashset.value_or(size >= visited_table_hashset_threshold);`。`std::optional<bool>` 有两个作用——不传时走阈值，传 `true`/`false` 时强制选集合或字节表。这让调用方可以按索引特性覆盖默认值：例如 HNSW 的 `IndexHNSW` 把 `hnsw.use_visited_hashset` 一路透传到 `create`，而 `IndexNNDescent` 直接 `create(ntotal)` 走默认阈值。

### 两种入口的生命周期

| 入口 | 返回 | 谁持有 | 典型场景 |
|---|---|---|---|
| `create` | `unique_ptr<VisitedTable>` | 调用方，随搜索栈/对象销毁 | NNDescent 搜索、NSG 建图、HNSW 批量插入 |
| `get_reusable` | `VisitedTable&` | thread-local storage，调用方不得 delete | HNSW 查询、PiPNN 搜索 |

两条路径的复用策略不同，但对调用方的动作契约相同：搜索前表是干净的，搜索结束时调一次 `advance()` 让表恢复干净。谁拿到引用谁负责归还，这一点在 `get_reusable` 的注释里写得很清楚——引用只在当前线程的当前搜索期间有效。

## 怎么实现的

### 第一步：先选实现，再把表交给搜索函数

调用方的第一件事是决定用哪种表。`IndexNNDescent::search` 按块处理查询时写 `std::unique_ptr<VisitedTable> vt; vt = VisitedTable::create(ntotal);`，然后每块用完由 `nndescent.search(..., *vt)` 内部 `vt.advance()` 归还。`IndexPiPNN::search` 走 `VisitedTable::get_reusable(ntotal, use_visited_hashset)`，因为它的查询路径短且频繁，复用比每次分配更重要。NSG 的 `link` 在 OpenMP 并行区里为每个线程 `create` 一张表，这样各线程各写各的，不需要加锁。

### 第二步：`set` 把「查」和「标」合成一次字节比较

字节表的 `set` 只有四行：若 `visited[no] == visno` 返回 `false`；否则写 `visited[no] = visno` 并返回 `true`。这个返回值就是图搜索的分流开关——首次到达的邻居进入候选队列并算距离，重复到达的直接 `continue`。集合版的 `set` 用 `insert(no).second` 得到同样的语义，只是成本从一次字节比较变成一次哈希插入。

### 第三步：HNSW 插入期搜索在扩展前先标记

`search_neighbors_to_add_fixVT` 在把入口点压入候选队列时先 `vt.set(entry_point)`，随后在邻居循环里用 `if (!vt.set(nodeId)) continue;` 挡掉重复节点。注意它位于算距离之前（`qdis(nodeId)` 或四个一批的 `distances_batch_4` 之前），所以省的不只是遍历，还有真实的距离计算。搜索函数结束时调 `vt.advance()`，把表还给下一次插入。HNSW 把这段代码按 VisitedTable 子类 × 比较器模板实例化，目的就是让 `vt.set`/`advance` 内联，虚调用只在入口付一次。

### 第四步：HNSW 查询期搜索重复同一套去重写法

查询侧 `search_from_candidates_fixVT` 在扩展候选时同样调 `vt.set(v1)`，有些分支直接忽略返回值（因为候选队列本身已有去重），有些分支用 `bool is_new = vt.set(v1)` 决定是否计入新发现。`search_impl` 在收尾时 `vt.advance()`。两段代码共用同一个 `VisitedTable` 抽象，因此把 `use_visited_hashset` 从建图参数透传到查询参数，不需要改搜索算法本身。

### 第五步：NNDescent 先 `get` 再 `set`，把标记写在算距之前

`NNDescent::search` 从 `final_graph[n * K + m]` 取出邻居编号后，先看 `vt.get(id)`，命中就 `continue`；否则 `vt.set(id)`，再算 `float dist = qdis(id)`。这里分成两步是为了在 `get` 命中时连 `set` 的写操作都省掉，但语义与 HNSW 的单步 `set` 完全一致。搜索结束同样有 `vt.advance()`。

### 第六步：NSG 用两张表管「搜索去重」与「补边去重」

NSG 的 `search_on_graph` 先用邻居表初始化 `init_ids`，每个入选项都 `vt.set(id)`；不够时随机补点，用 `vt.get(id)` 跳过已选。主循环里 `if (id >= ntotal || vt.get(id)) continue; vt.set(id);` 后才算距离。`link` 为每条点调用一次 `search_on_graph`，随后 `sync_prune`、清临时容器、`vt->advance()`——一张表在线程内被反复复用，每处理完一条点就推进一个版本。

`tree_grow` 更复杂：它同时创建 `vt` 与 `vt2` 两张表。`dfs(*vt, root, cnt)` 遍历当前连通分量，沿 `final_graph->at(node, i)` 找未标记的后继，`next == EMPTY_ID` 时弹栈；遇到不可达点则由 `attach_unlinked(storage, *vt, *vt2, degrees)` 挑一个点接进图，随后 `vt2->advance()`。两张表各管一段状态，避免「补边时用的标记」污染「遍历时用的标记」。

### 第七步：`advance` 的均摊成本

字节表的 `advance` 在 `visno < 254` 时只做一次自增，因此大部分搜索之间没有数组扫描；只有到达 254 才 `memset` 整表并回到 1。集合版的 `advance` 调 `clear()`，成本与「本次实际插入的键数」成正比。阈值 10000000 与这个 250 次摊销共同决定了两种实现的适用区间：中小索引用字节表，超大且稀疏访问的索引用集合。

<figure class="wiki-viz" data-viz="faiss-visited-table-fork" data-kind="flow-chart" data-title="邻居已访问直接跳过、未访问才标记并算距的扩展分叉"></figure>

### 第八步：为什么这道题不能靠「剪枝」解决

树搜索有父节点可剪，图搜索没有——同一节点可能属于任意多条路径，而且边是双向或近双向的。`VisitedTable` 用「一次搜索内的全局去重」补上这块缺失的结构信息：它不试图重建搜索树，只记录「这个点已经被处理过」。代价是额外的内存与一次字节访问，收益是距离计算次数有明确上界——每个节点最多被算一次。

## 一次操作里数据怎么变

以 HNSW 插入一条新向量、在某一层搜候选为例，看 `VisitedTableVector` 的表与搜索状态怎么同步变化（`visno` 初值设为 3，节点编号 A=1、B=2、C=3、D=4）：

| 步 | 动作 | `visno` | 表内相关槽 | 搜索状态 |
|---|---|---|---|---|
| 0 | 构造/复用表 | 3 | 全部为 0 或旧版本号 | 候选队列空 |
| 1 | 标记入口 A | 3 | `visited[1]=3` | A 进候选与结果 |
| 2 | 扩展 A 的邻居 B | 3 | `visited[2]=3` | B 算距后入队 |
| 3 | 扩展 A 的邻居 C | 3 | `visited[3]=3` | C 算距后入队 |
| 4 | 从 B 走到 D | 3 | `visited[4]=3` | D 第一次算距并入队 |
| 5 | 从 C 再走到 D | 3 | `visited[4]` 仍为 3 | `set(4)` 返回 false，直接跳过 |
| 6 | 搜索收尾 | 3 | 表原样保留 | 结果已定型 |
| 7 | `advance()` | **4** | 槽值仍是 3 | 全部槽读作未访问 |
| … | 重复到第 254 轮 | 254 | 槽值混入 1..254 | 版本号仍区分本轮 |
| … | 下一次 `advance()` | **1** | `memset` 全 0 | 进入新的 254 轮循环 |

第 5 步是整张表的价值所在：D 被第二条路径到达时，表里的旧版本号让它被直接跳过，距离函数没有第二次被调用。第 7 步说明清零并没有真的发生——只是当前版本号从 3 变成 4，所有存着 3 的槽自动变成「上轮的标记」。

<figure class="wiki-viz" data-viz="faiss-visited-table-diff" data-kind="state-diff" data-title="同一张有环小图上，有标记表与无标记表的扩展次数差异"></figure>

### 把省下的计算量化

上表里若没有标记表，D 会被算两次；把环再放大，A→B→D→A 这样的回路会反复回到 A。图越密、度数越高，重复到达的次数越接近「路径数 × 度数」，而不是节点数。标记表把上界压回节点数——这就是「省下的计算量在哪里」的准确回答：不是省了某一次比较，而是把重复路径上的所有距离计算一并消掉。

### 两次 `advance` 之间的窗口

`advance()` 只在搜索结束时调用，所以标记表在搜索进行中始终是「本轮视角」。如果在一次搜索中间有人对同一张表调 `advance()`，之前访问过的节点会被误判成未访问——这正是 `get_reusable` 强调「引用不能跨当前搜索使用」的原因。线程局部存储保证同一线程的两次搜索串行，但同一个引用被嵌套使用仍会破坏这个窗口。

## 关键取舍

### 取舍一：版本号换清零

字节表用 `visno` 表示当前轮次，把每次搜索的 O(size) 清零变成一次自增，代价是版本号只有 254 档，且必须处理溢出时的整表 `memset`。对于「查询多、每次只访问少量节点」的图索引，这个交换几乎总是划算的；注释里 254 而不是 255 的细节，正是为某些需要 `visno + 1` 的场景留的余量。

### 取舍二：字节表换哈希集合，阈值只是估算

10M 的分界来自注释中的经验判断，不是严格证明：维度、工作集与缓存压力都会移动交叉点。faiss 选择把默认值暴露成全局变量 `visited_table_hashset_threshold`，再让 `use_hashset` 可覆盖——把不确定性交给调用方，而不是假装存在一个普适最优值。

### 取舍三：`set` 返回布尔换接口精简

把「查」与「标」合成一个返回值，省掉调用方的两步操作与竞态窗口，代价是接口语义比单纯的 `void set` 难一眼看懂：读到 `if (!vt.set(id)) continue;` 时必须知道 `false` 表示「已经来过」。换来的是 HNSW、NNDescent、NSG、PiPNN 四个图实现共享同一段去重逻辑。

### 取舍四：thread-local 复用换生命周期约束

`get_reusable` 让静态索引的反复查询不再每次分配和清零，代价是返回一个不能被拥有、不能跨搜索持有的引用。faiss 用注释把契约写死，而不是用 RAII 包装——对性能敏感的搜索热路径，这是「把责任交给调用方、换来零分配」的典型选择。

## 边界与常见误解

**误解一：以为每个节点存的是一位。** 源码里 `VisitedTableVector::visited` 是 `std::vector<uint8_t>`，每节点一个字节，存的是版本号；一千万点的表约占 10 MB，不是 1.25 MB。

**误解二：以为每次搜索开始前会整表清零。** 字节表靠 `advance()` 自增 `visno` 做逻辑清零，物理 `memset` 只在版本号到 254 时发生；`get_reusable` 虽然每次都调 `advance()`，但大多数时候只是改一个字节。

**误解三：以为 `advance()` 总是 O(size)。** 字节表大部分调用是 O(1)，约每 250 次才有一次 O(size)；集合版是 O(已访问点数)，与总节点数无关。

**误解四：以为 `visno` 能取到 255。** 上限是 254，源码注释说「有时候会用 `visno` 和 `visno+1`」，所以留了一档余量；到达 254 后下一次 `advance()` 会清零并回到 1。

**误解五：以为 `set(no)` 只是写标记、没有返回值。** 它返回「这次是否改变了标记」，图搜索正是靠 `!vt.set(nodeId)` 决定是否 `continue`；把这个布尔丢掉，去重就不成立。

**误解六：以为 `get_reusable` 每次都新建表。** 它返回 thread-local 静态对象的引用，只做 `ensure_size` 与 `advance`；调用方不能 delete，也不能把这个引用带到另一线程或另一次搜索之后。

**误解七：以为 10M 阈值是被证明的最优交叉点。** 注释明说它只是当前估算，会随维度与缓存压力变化，调用方可以用 `use_hashset` 覆盖。

**误解八：以为哈希集合版也会预取标记。** `VisitedTableSet::prefetch` 是空操作；只有字节表走 `prefetch_L2(&visited[no])`。集合版还靠 `reserve(n)` 减少重哈希，这与字节表的成本模型完全不同。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `faiss/impl/VisitedTable.h` | `VisitedTable` | 抽象接口：`set`/`get`/`prefetch`/`reserve`/`advance` 与两个工厂 |
| `faiss/impl/VisitedTable.h` | `VisitedTableVector` | 版本号字节表；`ensure_size` 只增不减 |
| `faiss/impl/VisitedTable.h` | `VisitedTableSet` | 哈希集合实现；`prefetch` 空操作 |
| `faiss/impl/VisitedTable.cpp` | `visited_table_hashset_threshold` | 默认 10000000 的规模分界 |
| `faiss/impl/VisitedTable.cpp` | `advance` | 版本号自增，254 时 `memset` 归零 |
| `faiss/impl/VisitedTable.cpp` | `get_reusable` | thread-local 表复用入口 |
| `faiss/impl/HNSW.cpp` | `search_neighbors_to_add_fixVT` | 插入期搜索：`!vt.set(nodeId)` 跳过重复邻居 |
| `faiss/impl/HNSW.cpp` | `search_from_candidates_fixVT` | 查询期扩展的同一套去重写法 |
| `faiss/impl/NNDescent.cpp` | `search` | `vt.get` → `vt.set` → 算距的顺序 |
| `faiss/impl/NSG.cpp` | `tree_grow` | 两张表分别服务遍历与补边 |
| `faiss/impl/NSG.cpp` | `search_on_graph` | 初始化候选与主循环的标记写入 |
| `faiss/IndexHNSW.cpp` | `get_reusable` | 查询热路径的线程局部复用 |

## 参考

- [faiss 官方仓库](https://github.com/facebookresearch/faiss)：`VisitedTable.h`/`.cpp` 与各图索引搜索函数的出处。
- [HNSW 原始论文（Malkov & Yashunin）](https://arxiv.org/abs/1603.09320)：图搜索为何需要访问标记与候选集去重。
- [NNDescent 论文（Dong 等，WWW 2011）](https://doi.org/10.1145/1963405.1963487)：近邻图搜索中重复扩展问题的来源。
- [faiss C++ API 文档](https://faiss.ai/cpp_api/struct/structfaiss_1_1Index.html)：图索引在 faiss 索引抽象中的位置。

## 与主核 / AI 的关系

主核（多模态数据库内核 `engine/db/`）的图索引同样要在一次搜索里防重复扩展，faiss 的 `VisitedTable` 给出三条可直接借鉴的工程经验。

其一，**把去重语义做成一次原子操作**。`set(no)` 同时写标记并返回「是否首次」，让调用方一行判断完成分流；给 agent 设计状态接口时，查与标合成一个动作比让调用方自己拼两步更安全。

其二，**用版本号代替全量清零**。绝大多数状态机里，「重置」被默认实现成遍历清空；当状态空间远大于单次访问量时，一个单调递增的轮次号能把重置降到 O(1)，只在溢出时付一次全量代价。这种模式适用于任何「每轮只碰少量槽位」的标记表。

其三，**接口要暴露成本模型的分界**。`visited_table_hashset_threshold` 是个承认「我们不知道精确交叉点」的默认值，同时允许调用方覆盖。给 AI 生成的组件也应当把这类启发式参数显式命名、集中放置并允许注入，而不是散落在调用点里。

其四，**热路径上的复用要写清所有权**。`get_reusable` 返回不可拥有的 thread-local 引用，用注释而非类型系统约束生命周期；在性能敏感场景这是合理取舍，但把它接入 agent 生成代码时必须配一层更明确的生命周期封装，否则嵌套调用很容易踩到「中途 advance」的窗口。

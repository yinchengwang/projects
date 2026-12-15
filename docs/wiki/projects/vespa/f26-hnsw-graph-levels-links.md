---
project: vespa
feature: hnsw-graph-levels-links
title: HnswGraph：层数组与邻接链表的双存储
page_type: feature
schema_version: 2
refs:
  - path: searchlib/src/vespa/searchlib/tensor/hnsw_graph.h
    symbols: [HnswGraph, NodeVector, LevelArrayStore, LinkArrayStore, LevelArrayEntryRefType, LinkArrayEntryRefType, entry_nodeid_and_level, EntryNode, get_link_array, acquire_level_array, still_valid, make_guard, Histograms]
  - path: searchlib/src/vespa/searchlib/tensor/hnsw_graph.cpp
    symbols: [make_node, remove_node, trim_nodes_size, set_link_array, set_entry_node]
  - path: searchlib/src/vespa/searchlib/tensor/hnsw_index.cpp
    symbols: [make_default_level_array_store_config, make_default_link_array_store_config, max_links_for_level, internal_prepare_add_node]
  - path: searchlib/src/vespa/searchlib/tensor/hnsw_index.h
    symbols: [HnswIndex, GraphType, LevelArrayRef, LinkArrayRef]
  - path: searchlib/src/vespa/searchlib/tensor/hnsw_index_traits.h
    symbols: [HnswIndexTraits, NodeType]
---

# HnswGraph：层数组与邻接链表的双存储

## 先讲个场景

给一个稠密向量字段开 HNSW 索引，往里灌进几百万篇文档之后，图里就有几百万个节点。每个节点平均挂十几条边，但层数并不齐：有的节点只活在第 0 层，有的爬到第 2 层甚至更高。遍历时你要做的事情很机械——从一个 nodeid 出发，取出这个节点的层数组，再取某一层的邻居数组，然后按距离挑下一跳。问题是这些数组又短又多：层数组长度一般只有个位数，邻居数组十几到几十个元素。如果每个节点都持有一个独立的动态数组对象，几百万个数组控制块本身就足以把内存吃光；如果删除节点后立刻回收数组内存，正在读它的查询线程就可能踩到已经释放的地址。

Vespa 的 `HnswGraph<type>` 给出的答案是把「节点 → 层数组 → 邻居数组」拆成两级间接：节点里只放一个 `AtomicEntryRef`，它是到 `LevelArrayStore` 的引用；层数组的每一格又是一个 `AtomicEntryRef`，指向 `LinkArrayStore` 里的一段 `uint32_t` 邻居数组。两级 store 都是 vespalib 的 `ArrayStore`，但用了不同的 `EntryRefT` 位宽——层数组是 `EntryRefT<22>`（10 位缓冲号），邻居数组是 `EntryRefT<20>`（12 位缓冲号）——因为两者长度不同、碎片特性不同。此外，图的入口节点打包在一个 64 位原子量里，活跃节点数是另一个原子计数。这一页讲这套双 store 的两级布局、这三个状态量，以及建节点、改邻居、删节点三个动作怎么在两级 store 上落地。

## 一句话职责

`HnswGraph<type>` 把分层图存成「节点向量 + 层数组 store + 邻居数组 store」三级结构：节点持一个指向层数组的 `EntryRef`，层数组每格持一个指向邻居数组的 `EntryRef`，入口节点与层数打包在一个 `entry_nodeid_and_level` 原子量里，活跃节点数单独计数，读写靠 `_generation_handler` 的代际守卫保护。

## 机制是什么

### 三级引用链而非嵌套容器

图里的数据不是 `vector<vector<uint32_t>>` 这种嵌套容器，而是一条三级引用链。第一级是 `NodeVector nodes`，按 nodeid 索引的节点对象；节点里有一个 `levels_ref`，它是到层数组的引用。第二级是 `LevelArrayStore levels_store`：每个节点在它里面占一段 `AtomicEntryRef` 数组，数组第 0 格存第 0 层的邻居引用，第 1 格存第 1 层的，以此类推。第三级是 `LinkArrayStore links_store`：每段是一个 `uint32_t` 数组，元素是邻居的 nodeid。取「节点 7 第 2 层的邻居」要走三次寻址：`nodes[7]` → `levels_ref` → `levels_store` 里第 2 格 → `links_store` 里那段。这条链是全页的主线，所有读写方法都是它的变体。

### 两个 store 用不同位宽切缓冲

`LevelArrayEntryRefType = EntryRefT<22>`，注释写明用 10 位表示 buffer id，可以寻址 1024 个缓冲；`LinkArrayEntryRefType = EntryRefT<20>`，用 12 位表示 buffer id，可寻址 4096 个缓冲。剩下的位用于缓冲内偏移。位宽分配的差别来自数组长度：层数组「非常短」，所以作者刻意用更少的缓冲号位、更大的缓冲，减少碎片；邻居数组稍长也更多，于是划出更多缓冲号位。`make_default_level_array_store_config` 与 `make_default_link_array_store_config` 都调 `optimizedConfigForHugePage`，传入各自的最大数组长度、巨页/普通页大小、默认最大缓冲、新缓冲的最小数组数与增长因子，最后 `.enable_free_lists(true)` 打开空闲链表。位宽与配置一一对应：改了 store 的引用类型就要同步改配置，否则引用会解到错误的缓冲。

### 入口与计数是三个独立的原子状态

`entry_nodeid_and_level` 是一个 `std::atomic<uint64_t>`：低 32 位放 nodeid，高 32 位放层数，读写各一次原子操作就能拿到一致的一对值。`nodes_size` 与 `active_nodes` 是两个独立的 `std::atomic<uint32_t>`：前者是 nodeid 空间的上界（含尾部可能的空洞），后者是当前真正有效的节点个数。三者语义不同——入口回答「遍历从哪开始」，nodes_size 回答「数组要开多大」，active_nodes 回答「图里现在有多少节点」。把入口做成单个原子量而不是「入口 nodeid + 入口 level」两个字段，是为了让读线程一次快照就能拿到配对值，再随后校验引用是否仍有效。

### 它不解决什么

`HnswGraph` 只负责图的物理存储与引用生命周期，不负责选邻居、不算距离、不决定层数——这些在 `HnswIndex` 里。它也不替映射层做 nodeid 到 docid 的换算：MULTI 型的换算在 `HnswNodeidMapping`，图这里只认 nodeid。它更不保证读线程看到的一定是新值：`get_levels_ref` 的注释直说「Called from writer only」，读线程必须走 `acquire_levels_ref` 系列，用 acquire/release 语义配对。

<figure class="wiki-viz" data-viz="vespa-hnsw-graph-two-store-layout" data-kind="struct-layout" data-title="节点引用、层数组与邻居数组的两级布局"></figure>

## 数据结构长什么样

### HnswGraph 的字段表

类模板 `HnswGraph<type>` 的字段可以分三组。节点组：`NodeVector nodes`（按 nodeid 索引）、`nodes_size`、`active_nodes`。存储组：`LevelArrayStore levels_store` 与 `LinkArrayStore links_store`。状态组：`entry_nodeid_and_level`、`_generation_handler`、`_last_flush_duration`。`index_type` 是编译期常量，`NodeType` 来自 `HnswIndexTraits<type>::NodeType`——SINGLE 与 MULTI 的节点类不同，但两个 store 与三个状态量完全相同，所以这一页的机制两型共用。

### 引用的类型别名

`LevelsRef = vespalib::datastore::EntryRef` 是层数组引用；`LevelArrayRef = LevelArrayStore::ConstArrayRef` 是层数组内容；`LinkArrayRef = LinkArrayStore::ConstArrayRef` 是邻居数组内容。注意 `LevelArrayRef` 里的元素不是 nodeid，而是 `AtomicEntryRef`——层数组存的是「每层对应的邻居数组引用」。`HnswIndex` 通过 `using LevelArrayRef = typename GraphType::LevelArrayRef` 把这些别名透出来，上层算法只需知道「拿到一段可遍历的引用」，不必知道背后是 `EntryRefT<22>` 还是 `EntryRefT<20>`，也不必了解巨页配置。别名转发把物理布局的变化挡在图这一层：换 store 实现时，算法代码一行不改。

注意 `acquire_*` 与 `get_*` 两套命名：`acquire_levels_ref` 走 `load_acquire`，配写端 `store_release`，是读线程用的；`get_levels_ref` 走 relaxed，注释写明只给写线程。同名前缀还延伸到 `acquire_level_array`、`acquire_link_array` 与 `get_level_array`、`get_link_array`，成对出现在图的实现里。读代码时先确认自己在写线程还是读线程，再选对应的方法——混用会让内存序失效，这是理解两级 store 访问的第一条纪律。

### EntryNode 与打包的 64 位入口

`EntryNode` 是一个小结构：`nodeid`、`levels_ref`、`level` 三个字段，默认构造给出 `nodeid = 0`、`level = -1`、无效引用，注释明确「nodeid 0 is reserved and never used」。`set_entry_node` 把 level 左移 32 位再按位或上 nodeid，写进 `entry_nodeid_and_level`；有效入口要求 nodeid > 0 且 level ≥ 0 且 levels_ref 有效，无效入口要求三者恰好是空值组合，否则 `CHECK` 失败。这个打包把「入口是谁」和「入口在第几层」绑成不可分割的一次写入。

### 短数组 store 的分段策略

两个 store 都由 `ArrayStore` 管理：`levels_store` 存 `AtomicEntryRef` 短数组，`links_store` 存 `uint32_t` 邻居数组。`optimizedConfigForHugePage` 让短数组尽量挤进巨页里的大缓冲，减少每个缓冲的元数据开销；`enable_free_lists(true)` 让释放的短数组槽位能复用，不必每次都开新缓冲。源码注释把理由写得很清楚：层数组「非常短」，用更少更大的缓冲可以减少碎片。把「短数组多、长度分布集中」这个事实翻译成引用宽度与缓冲粒度，是这一层最值钱的设计决定。改了 store 的引用类型就要同步改配置，否则引用会解到错误的缓冲；这也是两处配置函数各写一份、不合并的原因。

两个配置函数只有最大数组长度等参数不同，其余（巨页大小、普通页大小、默认最大缓冲、新缓冲的最小数组数、增长因子）都取同一组常量。`max_level_array_size` 与 `max_link_array_size` 分别约束两类数组的最大长度，超出这个长度的引用类型就装不下——这不是性能参数，而是正确性的边界。理解这一点，就不会把「增大邻居上限」误当成改一个图参数就能无限放大：它受引用类型位宽的硬约束。

### 节点类型由 traits 决定

`NodeType` 来自 `HnswIndexTraits<type>`：SINGLE 用 `HnswSimpleNode`，只有一个 `levels_ref`；MULTI 用 `HnswNode`，额外带 `_docid` 与 `_subspace`。`make_node` 同时调 `node.levels_ref().store_release(levels_ref)`、`node.store_docid(docid)`、`node.store_subspace(subspace)`——后两个方法在 SINGLE 里是空实现，在 MULTI 里才真正写入。也就是说，双 store 的布局对两型完全一致，差异只藏在节点对象的那两个字段里。

<figure class="wiki-viz" data-viz="vespa-hnsw-graph-buffer-segments" data-kind="array-segments" data-title="LevelArrayStore 与 LinkArrayStore 的缓冲分段布局"></figure>

## 怎么实现的

### 构造期先占位再设无效入口

构造函数把 `nodes_size` 初始化为 1、`active_nodes` 初始化为 0，然后 `nodes.ensure_size(1, NodeType())` 占位 nodeid 0——这正是 `EntryNode` 注释里「保留且从不使用」的那个节点。两个 store 用各自的配置对象构造，`entry_nodeid_and_level` 默认初始化为 0，最后造一个默认 `EntryNode` 调 `set_entry_node`。于是空图的入口是「nodeid 0 / level -1 / 无效引用」，第一次插入时 `get_entry_node` 读到这个组合就知道图上还没有可下降的起点。把占位和无效入口放在构造期，后续所有遍历代码就不必到处判空图。

### make_node 一次把两层都建好

`make_node(nodeid, docid, subspace, num_levels)` 做四件事。第一，`nodes.ensure_size(nodeid + 1, NodeType())` 把节点向量扩到足够大。第二，`CHECK(!get_levels_ref(nodeid).valid())` 保证一个 nodeid 不会被加两次——注释写「A document cannot be added twice」。第三，造一个长度 `num_levels` 的 `std::vector<AtomicEntryRef>`，全部默认构造为无效引用，交给 `levels_store.add()`，把返回的 `levels_ref` 用 `store_release` 写进节点，再存 docid 与 subspace。第四，若 nodeid 超过当前 `nodes_size`，用 release 写更新上界；若 `levels_ref` 有效，把 `active_nodes` 加一。注意此刻层数组里的每一格还是空的——邻居是稍后由 `set_link_array` 一层层填进去的。

### 取邻居要走两次解引用

读路径有两套方法。写线程专用的 `get_levels_ref` 用 relaxed 读节点里的引用；读线程用 `acquire_levels_ref`，它调 `acquire_elem_ref(nodeid).levels_ref().load_acquire()`，与写端的 `store_release` 配对。`get_level_array(levels_ref)` 先判 `levels_ref.valid()`，有效才去 `levels_store.get()`，否则返回空。`get_link_array(levels, level)` 再判 `level < levels.size()`，然后用 `levels[level].load_acquire()` 取出邻居引用，有效才去 `links_store.get()`。于是「取第 k 层邻居」严格是三次判断加两次 store 查询：节点引用是否有效、k 是否越界、邻居引用是否有效。任何一个环节失效都返回空数组，遍历代码据此跳过。

### still_valid 用引用相等防ABA

`still_valid(nodeid, levels_ref)` 判两件事：传进来的 `levels_ref` 有效，且当前 `acquire_levels_ref(nodeid)` 与它相等。为什么要比引用相等而不只是判有效？因为 nodeid 会被复用——一个旧节点删掉后，同一个 nodeid 可能挂上全新的层数组，旧的 `levels_ref` 也可能仍然指向一段有效内存。这时只判有效会误把新节点当成旧节点。比引用相等就排除了这种情况：只有层数组引用完全没变，候选人仍是当初搜索时看到的那个节点。`HnswIndex` 在 `filter_valid_nodeids` 里用它过滤准备阶段的邻居列表，这是并发插入/删除下不连错边的关键。

### set_link_array 用写时复制替换一段

`set_link_array(nodeid, level, new_links)` 不在原数组上原地改，而是 `links_store.add(new_links)` 先加一段新数组，拿到 `new_links_ref`；再取节点的 `levels_ref`，`levels_store.get_writable(levels_ref)` 拿到可写层数组，校验 `level < levels.size()`，读出旧的 `old_links_ref`，用 `store_release` 把该格改成新引用，最后 `links_store.remove(old_links_ref)` 回收旧段。这个顺序很讲究：先加新段、再原子替换、最后删旧段。读线程要么看到旧引用，要么看到新引用，两段内存在切换瞬间都还活着。HnswIndex 的 `add_link_to` 与 `shrink_if_needed` 都走这个方法，所以连边和剪枝共用同一套安全替换。

### remove_node 先失效引用再回收

删除走 `remove_node(nodeid)`：取 `get_levels_ref` 并断言有效，把节点里的 `levels_ref` 用 `store_release` 写成无效引用，然后 `levels_store.remove(levels_ref)`；再遍历层数组的每一格，把对应的 `links_store.remove(old_links_ref)` 逐个调用；最后 `active_nodes` 减一。顺序同样是「先让新读者看不到，再回收旧内存」。因为旧引用在代际守卫的保护下仍可能被在途读者持有，`remove` 只是把内存交回 store 的回收流程，不会立刻给别的数组复用——这与 `HnswNodeidMapping` 里 nodeid 要等代际才能复用是同一个道理，只是一层在数组存储，一层在 id 映射。

### trim_nodes_size 收缩尾部空洞

`remove_node` 最后有一个条件：如果删掉的 nodeid 正好是 `nodes_size - 1`，就调 `trim_nodes_size()`。它从尾部往前扫，`while (check_nodeid > 0 && !get_levels_ref(check_nodeid).valid())` 一路递减，找到最后一个有效节点，再把 `nodes_size` 写成 `check_nodeid + 1`。这样只有尾部连续空洞会被裁掉，中间的空洞保留——因为 nodeid 空间不是稠密的，中间有洞是常态。只裁尾部是一个廉价的折中：不需要搬动节点，也不会把有效节点的编号改掉。

### 入口切换靠循环校验而非加锁

`get_entry_node()` 是一个 `while (true)` 循环：先 `get_entry_atomic()` 一次 acquire 读拿到 64 位值，拆出 nodeid 和 level，再 `acquire_levels_ref(entry.nodeid)` 拿层引用。若三者是「全空」组合就返回无效入口；若三者是「全有效」组合且再次 `get_entry_atomic() == value`，说明读到的快照自洽，返回；否则重来。写端 `set_entry_node` 用一次 release store 把打包值写进去。这里没有锁，也没有 compare-exchange——读端靠「读两次值相同 + 引用有效」来确认快照，写端只做一次原子写。代价是读端在最坏情况下可能多转几圈，收益是入口切换完全不阻塞遍历。

### 活跃节点数与两阶段门槛

`active_nodes` 用 relaxed 读写，因为它是启发式判据而非精确同步量。`HnswIndex::prepare_add_document` 读 `_graph.get_active_nodes()`，若小于 `_cfg.min_size_before_two_phase()` 就退回写线程内单阶段建图，否则走 prepare/complete 两阶段。这个计数在 `make_node` 里加一、在 `remove_node` 里减一，但删除后计数可能短暂偏高（代际尚未过去），对门槛判断没有实质影响。把活跃数放在图里而不是索引里，是因为只有图知道一个节点何时真正建好、何时真正拆掉。

### 代际守卫让读取无需持锁

`_generation_handler` 是 vespalib 的代际机制，`make_guard()` 返回 `GenerationGuard`，本质是对 `takeGuard()` 的包装。`HnswIndex::internal_prepare_add` 在准备阶段造一个图守卫，连同读守卫一起装进 `PreparedAddDoc`，让准备期间看到的引用在完成之后才被回收。存盘器 `HnswIndexSaver` 也调 `make_guard()`，保证保存过程中图结构不被回收掉。有了代际守卫，`acquire_levels_ref`/`acquire_link_array` 这一系列 acquire 读就不需要额外加锁——内存安全由「引用 + 代际」共同保证，而不是靠互斥。

### 直方图把两级 store 摊开看

`histograms()` 返回一个 `Histograms`，含 `level_histogram` 与 `links_histogram`。它按 `nodes_size` 遍历每个 nodeid，有效节点就取层数组长度，读第 0 格的邻居数组长度，分别给两个直方图对应下标加一。这个方法是理解「两级 store 里到底装了什么」最直接的可观测入口：层数分布告诉你每个节点平均几层，第 0 层邻居数分布告诉你图有多密。它不改任何状态，只读原子量与两个 store，因此可以在运行时安全地采样。`HnswIndexExplorer` 把这两个数组暴露到状态接口里。

### 两型共用但节点类不同

`HnswGraph` 的模板参数 `type` 决定 `NodeType`，但两个 store、三个状态量、所有读写方法在两型里完全一样。SINGLE 的节点只有一个 `levels_ref`，`store_docid`/`store_subspace` 是空实现；MULTI 的节点多带 docid 与 subspace，但图本身既不读也不写这两个字段，只是在 `make_node` 里代调一次。文件末尾有 `template struct HnswGraph<SINGLE>` 与 `template struct HnswGraph<MULTI>` 两个显式实例化，还有 `TypeStableVector` 与两个 `ArrayStore` 显式实例化。这说明双 store 的布局被两型共享，选型差异止步于节点对象。

<figure class="wiki-viz" data-viz="vespa-hnsw-graph-entry-state" data-kind="collection-state" data-title="图的入口原子量与活跃节点计数状态"></figure>

## 一次操作里数据怎么变

拿一条插入走完全程，看两个 store 与三个状态量怎么变。为了看得具体，假定当前图里有三个有效节点（nodeid 7、9、12），入口是「nodeid 7 / level 2 / 引用 0x2a」，现在要插入一篇新文档。这条链上的每一步都对应前文讲过的一个方法，读者可以据此把「算法意图」与「物理写入」对上号。

1. **起点**：空图构造完成，`nodes` 只有占位节点 0，`nodes_size = 1`、`active_nodes = 0`，`entry_nodeid_and_level` 是「0 / -1 / 无效」。两个 store 都是空的，但已经按各自位宽与配置建好；`levels_store` 引用类型是 `EntryRefT<22>`，`links_store` 是 `EntryRefT<20>`，这决定了它们之后怎么分段。
2. **准备**：`internal_prepare_add_node` 从入口开始逐层 `search_layer`，每层调 `select_neighbors` 剪到 `max_links_on_inserts`，得到 `PreparedAddNode::Links` 列表。此时图还没变——准备阶段只算出「应该连谁」，不动 store。
3. **建节点**：`internal_complete_add_node` 算 `num_levels`，调 `make_node` 建一个长度 `num_levels` 的层数组，`levels_store.add` 返回引用并 release 到节点里，`active_nodes` 加一，`nodes_size` 更新。此刻层数组每一格还是无效引用。
4. **填邻居**：逐层 `filter_valid_nodeids` 过滤掉旧引用（比对 `still_valid`），再 `connect_new_node` 调 `set_link_array`：新邻居数组进 `links_store.add`，层数组第 k 格 release 成新引用，旧引用回收。走完所有层后，一条三级引用链完整建立。
5. **换入口**：若新节点的 `num_levels - 1` 大于当前入口层，`set_entry_node` 一次性写入新的打包值。读线程下一次 `get_entry_node` 就会从新节点开始下降。
6. **删除**：`remove_node` 先把节点里的层引用写成无效，回收层数组与每层邻居数组，`active_nodes` 减一；若删的是尾部节点，`trim_nodes_size` 收缩上界。nodeid 本身要等代际过去才能由映射层复用。

整条链上，两个 store 负责「数组放哪」，三个原子量负责「从哪开始、有多大、有多少」，节点类负责「额外存什么」。三者解耦，所以改邻居不需要动节点，换入口不需要动图结构。

把这条链反过来看删除就更清楚：`remove_node` 并不去改邻居的邻居数组，它只让本节点的层引用失效、回收自己那两段数组。其他节点里可能还留着指向已删节点的边，这些"悬空边"由搜索路径兜底——遍历到邻居时 `still_valid` 比对引用相等、`get_link_array` 判有效性，失效的候选自然被跳过。删除的代价由读取时的一次额外校验承担，而不是写入时的一次全图改写。这正是两级引用加代际守卫换来的取舍：写操作只动局部，正确性由读路径的验证补上。

## 关键取舍

**两级 store 换内存效率。** 用 `ArrayStore` 把大量短数组挤进少量缓冲，避免几百万个小数组对象各自的元数据开销；代价是取邻居要走两次引用解引用与三次有效性判断，比直接索引慢一点。

**位宽分工换碎片可控。** 层数组用 `EntryRefT<22>`、邻居数组用 `EntryRefT<20>`，前者缓冲大而少、后者缓冲小而多，匹配两者不同的长度分布；代价是两套配置与两套模板实例必须同步维护。

**写时复制换无锁读。** `set_link_array` 先加新段再原子替换最后删旧段，读线程永不看到半更新状态；代价是每次连边都要分配一段新数组，旧段要等回收。

**打包原子入口换一致性快照。** nodeid 与层数塞进一个 64 位原子量，读线程一次 acquire 就拿到配对值；代价是层数被压到高 32 位，需要 `int32_t` 转换与无效组合校验。

**只裁尾部换廉价收缩。** `trim_nodes_size` 只缩尾部连续空洞，不搬动节点；代价是中间空洞会长期留在 `nodes_size` 范围内，遍历时要靠 `levels_ref.valid()` 跳过。

## 边界与常见误解

- **以为图里直接存邻居数组，其实存的是两级引用**：节点里是层数组引用，层数组每格才是邻居数组引用，取第 k 层邻居要走两次 store 查询。
- **以为两个 store 用同一种引用宽度，其实位宽不同**：层数组是 `EntryRefT<22>`、邻居数组是 `EntryRefT<20>`，源码注释明确是按短数组的碎片特性分的。
- **以为 `get_levels_ref` 读线程也能用，其实注释写明 "Called from writer only"**：读线程必须走 `acquire_levels_ref`，与写端 `store_release` 配对才有内存序保证。
- **以为 `still_valid` 只判引用有效就够了，其实要比对引用相等**：nodeid 会被复用，旧引用可能仍有效却指向新节点；引用相等才能排除这种情况。
- **以为入口 nodeid 与层数存在两个字段里，其实是一个原子量打包**：高 32 位放层数、低 32 位放 nodeid，`get_entry_node` 靠读两次值相同来确认快照。
- **以为删除节点后 `nodes_size` 立刻变小，其实只有尾部空洞才收缩**：`trim_nodes_size` 从尾往前扫到第一个有效节点就停，中间空洞保留。
- **以为 `active_nodes` 是精确的同步计数，其实它是 relaxed 读写的启发式值**：它服务于两阶段门槛判断，短暂的偏差不影响正确性。
- **以为 `HnswGraph` 会算距离或选邻居，其实它只管物理存储**：距离计算与邻居选择都在 `HnswIndex`，图这里只提供引用链和生命周期。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `searchlib/src/vespa/searchlib/tensor/hnsw_graph.h` | `HnswGraph`、`LevelArrayStore`、`LinkArrayStore` | 三级引用链与两个 store 的类型声明 |
| `searchlib/src/vespa/searchlib/tensor/hnsw_graph.h` | `entry_nodeid_and_level`、`EntryNode`、`get_entry_node` | 打包入口与循环校验的读法 |
| `searchlib/src/vespa/searchlib/tensor/hnsw_graph.cpp` | `make_node`、`set_link_array`、`remove_node` | 建节点、写时复制换邻居、删除回收 |
| `searchlib/src/vespa/searchlib/tensor/hnsw_graph.cpp` | `trim_nodes_size`、`set_entry_node` | 尾部收缩与入口原子写 |
| `searchlib/src/vespa/searchlib/tensor/hnsw_index.cpp` | `make_default_level_array_store_config`、`make_default_link_array_store_config` | 两套 store 的巨页配置与空闲链表 |
| `searchlib/src/vespa/searchlib/tensor/hnsw_index.cpp` | `internal_prepare_add_node`、`filter_valid_nodeids` | 邻居准备与 `still_valid` 过滤 |
| `searchlib/src/vespa/searchlib/tensor/hnsw_index.h` | `GraphType`、`LevelArrayRef`、`LinkArrayRef` | 上层算法看到的图类型与引用别名 |

## 参考

- [Vespa 源码：hnsw_graph.h](https://github.com/vespa-engine/vespa/blob/master/searchlib/src/vespa/searchlib/tensor/hnsw_graph.h)：图存储结构、引用类型与入口原子量的原始定义。
- [Vespa 源码：hnsw_graph.cpp](https://github.com/vespa-engine/vespa/blob/master/searchlib/src/vespa/searchlib/tensor/hnsw_graph.cpp)：建节点、换邻居、删除与入口切换的实现。
- [Vespa 文档：近邻搜索](https://docs.vespa.ai/en/nearest-neighbor-search.html)：HNSW 索引在 schema 里的开启方式与参数说明。
- [HNSW 原始论文（arXiv:1603.09320）](https://arxiv.org/abs/1603.09320)：分层小世界图与层数的概率分布基础。

## 与主核 / AI 的关系

主核里大多数索引是一片连续的数组或一个平衡树，Vespa 的 HNSW 图则把「节点—层—邻居」拆成两级 store，用短数组优化和引用间接换内存效率与无锁读。这一页给出三条对 AI 应用可迁移的判断：其一，图的内存占用不能只数节点数，还要算层数分布与每层邻居数——`histograms()` 正是用来量这两项的；其二，短数组密集的场景用分段的 `ArrayStore` 比每个节点一个动态数组省得多，但代价是每次访问多两次解引用，热路径优化要考虑这层间接；其三，并发读的正确性来自「引用 + 代际 + 写时复制」三件套，而不是加锁，agent 生成索引代码时不要试图给这些 `acquire_levels_ref` 读再加一把锁，也不要把 `store_release` 换成 relaxed 写——那会破坏这套无锁协议。

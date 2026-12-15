---
project: vespa
feature: hnsw-single-multi
title: HnswIndex：SINGLE 与 MULTI 双型分层图索引
page_type: feature
schema_version: 2
refs:
  - path: searchlib/src/vespa/searchlib/tensor/hnsw_index_type.h
    symbols: [HnswIndexType, SINGLE, MULTI]
  - path: searchlib/src/vespa/searchlib/tensor/hnsw_index_traits.h
    symbols: [HnswIndexTraits, NodeType, IdMapping, SearchBestNeighbors, HnswIdentityMapping, HnswNodeidMapping]
  - path: searchlib/src/vespa/searchlib/tensor/hnsw_index.h
    symbols: [HnswIndex, get_docid, get_vector, index_type, max_max_level, identity_mapping]
  - path: searchlib/src/vespa/searchlib/tensor/hnsw_simple_node.h
    symbols: [HnswSimpleNode, identity_mapping, acquire_docid, acquire_subspace]
  - path: searchlib/src/vespa/searchlib/tensor/hnsw_node.h
    symbols: [HnswNode, store_docid, store_subspace, acquire_docid, acquire_subspace]
  - path: searchlib/src/vespa/searchlib/tensor/hnsw_nodeid_mapping.h
    symbols: [HnswNodeidMapping, allocate_ids, get_ids, free_ids]
  - path: searchlib/src/vespa/searchlib/tensor/hnsw_index.cpp
    symbols: [add_document, internal_prepare_add, remove_document, get_subspaces, check_consistency]
---

# HnswIndex：SINGLE 与 MULTI 双型分层图索引

## 先讲个场景

你给一个稠密向量字段开 HNSW 近邻索引，每个文档只有一个向量；又给一个张量字段开 HNSW，每个文档沿某个维度切出多个子空间向量。两者都要建分层小世界图、都要做同样的贪心下降与束搜索，但它们的图节点与文档的关系完全不同：前者一个文档就是一个图节点，节点号恰好等于文档号；后者一个文档对应一串图节点，节点号与文档号之间没有简单等式。如果让这两类字段各写一套图算法，探索、连边、剪枝、删除修复的逻辑就要维护两份，任何一处改进都要改两遍。

Vespa 的做法是把图算法写成一份模板 `HnswIndex<HnswIndexType type>`，用一个编译期枚举 `HnswIndexType` 分出 `SINGLE` 与 `MULTI` 两型，把「节点怎么映射到文档」这件事抽成一组 traits，让两型各自选节点类型、id 映射与候选队列实现，而遍历与连边的主体共用。于是 `get_docid(nodeid)` 在 SINGLE 里直接返回 nodeid、在 MULTI 里从节点对象读出 docid，同一个函数体靠 `if constexpr` 编译期分叉——运行期没有类型判断开销。这一页讲的就是这套「共用图算法、分型映射」的结构：两型到底差在哪几个类、节点数为什么在 MULTI 里大于文档数、以及选错图型为什么必须重建整张图而不是改个配置就能切换。

## 一句话职责

`HnswIndex<type>` 用编译期枚举 `HnswIndexType`（`SINGLE` 一文档一节点、恒等映射；`MULTI` 一文档多节点、受管映射）配合 `HnswIndexTraits<type>` 选择节点类、id 映射类与候选队列类，共用同一套分层图遍历、邻居选择与连边算法，只在节点到文档的映射处分型实现。

## 机制是什么

### 一个枚举分出两型

`hnsw_index_type.h` 里只有一个枚举：`enum class HnswIndexType { SINGLE, MULTI };`，注释写得很直白——SINGLE 是「one node per document, identity mapping between nodeid and docid」，MULTI 是「multiple nodes per document, managed mapping between nodeid and docid」。整个双型体系从这一个枚举长出来：它是 `HnswIndex`、`HnswGraph`、`GlobalFilterWrapper` 等模板的编译期参数。因为参数是编译期的，两型在生成的代码里各自实例化，映射差异在编译期就固定下来，搜索热路径里没有分支判断。

### traits 把差异收敛到三个类型

`HnswIndexTraits<type>` 是两型差异的集中声明处。SINGLE 特化选 `NodeType = HnswSimpleNode`、`IdMapping = HnswIdentityMapping`、`SearchBestNeighbors = HnswSingleBestNeighbors`；MULTI 特化选 `NodeType = HnswNode`、`IdMapping = HnswNodeidMapping`、`SearchBestNeighbors = HnswMultiBestNeighbors`。三个类型分别对应三个关注点：节点里存什么、nodeid 怎么换成 docid、搜索候选队列怎么按文档去重。图算法主体只认这三个抽象，不关心背后是哪一型。

### 恒等映射让 SINGLE 零成本

`HnswIdentityMapping` 几乎是空类：`allocate_ids(docid, subspaces)` 先 `CHECK(subspaces == 1u)`，再把 `_nodeid = docid` 返回一段长度一的 span；`get_ids(docid)` 同理；`free_ids`、`assign_generation`、`reclaim_memory` 全是空操作。配合 `HnswSimpleNode` 只有 `levels_ref` 一个字段、`acquire_docid()` 与 `acquire_subspace()` 都返回常量 0、`identity_mapping = true`——SINGLE 型里根本不需要存 docid，因为节点号就是文档号。这是一条重要的经济事实：SINGLE 的映射层没有额外内存、没有 hold list、没有空闲链表。

### 受管映射让 MULTI 一文档对多节点

`HnswNodeidMapping` 是完整得多的结构：一个 `std::vector<EntryRef> _refs` 把 docid 映射到 `NodeidStore` 里的 nodeid 数组，配 `GrowStrategy`、`nodeid_limit`、`GenerationHoldList` 与 `NodeidFreeList`。它分配 nodeid、记录 docid→nodeid[] 关系，释放的 nodeid 在读者线程走过一个 hold 周期后复用。类注释明确「Only the writer thread should use this class」。对应节点类 `HnswNode` 除 `levels_ref` 外还存 `_docid` 与 `_subspace` 两个原子包装字段，用 `store_release`/`load_acquire` 读写——节点的文档归属与子空间号随节点一起存，图节点因此能反查到自己属于哪个文档的哪个子空间。

<figure class="wiki-viz" data-viz="vespa-hnsw-single-multi-nodes" data-kind="layer-graph" data-title="同一文档在单型图与多型图中的节点分层：MULTI 按向量数展开"></figure>

### 它不解决什么

双型不解决类型在线切换：`type` 是模板参数，编译期固定，一张已建好的图不能在 SINGLE 与 MULTI 间转换。它也不替你决定该用哪一型——这取决于字段是稠密单向量还是多子空间张量，由上层按字段类型选。它更不让映射层参与搜索算法：映射只负责 nodeid↔docid 的换算，遍历、距离计算、邻居选择两型完全共用。

## 数据结构长什么样

### 枚举与三个 traits 特化

`HnswIndexType` 只有两个值。`HnswIndexTraits<SINGLE>` 与 `HnswIndexTraits<MULTI>` 各选三个类型，构成一张小小的「类型配置表」。这张表是理解全页的钥匙：凡是看到 `NodeType`、`IdMapping`、`SearchBestNeighbors` 出现的地方，都要先确认当前是哪一型。`HnswIndex` 里 `static constexpr HnswIndexType index_type = type`，`HnswGraph` 也有同样的静态成员，两者在编译期携带型号。

### 两种节点类的字段差异

`HnswSimpleNode`（SINGLE）只有 `AtomicEntryRef _levels_ref`，`store_docid`/`store_subspace` 是空实现，`acquire_docid`/`acquire_subspace` 静态返回 0，`identity_mapping = true`。`HnswNode`（MULTI）有 `_levels_ref`、原子包装的 `_docid`、`_subspace` 三个字段，`store_docid`/`store_subspace` 用 `store_release` 写入，`acquire_docid`/`acquire_subspace` 用 `load_acquire` 读出，`identity_mapping = false`。节点大小从「一个引用」变成「一个引用 + 两个 uint32」，这就是 MULTI 每节点多付的存储。

### 两种 id 映射的行为差异

`HnswIdentityMapping` 的 `allocate_ids` 强制 `subspaces == 1`，`get_ids(docid)` 返回文档号本身，`free_ids` 不做事。`HnswNodeidMapping` 则维护 docid→nodeid[] 的完整映射：分配时按子空间数分配一串 nodeid，释放时把 nodeid 挂进 hold list，待没有读者访问后回到 free list 复用。它还有 `on_load` 供加载时从已有节点重建映射，以及 `address_space_usage`/`memory_usage` 供可观测性。SINGLE 的映射内存开销为零，MULTI 的映射随节点数增长。

### 图存储与候选队列

`HnswGraph<type>` 持有 `NodeVector nodes`（按 nodeid 索引的节点，`TypeStableVector<NodeType>`）、`nodes_size` 与 `active_nodes` 两个原子计数、`LevelArrayStore levels_store`（每个节点的层数组，层内元素是到 link 数组的引用，用 `EntryRefT<22>` 支持 1024 个缓冲）、`LinkArrayStore links_store`（各层的邻接表，用 `EntryRefT<20>` 支持 4096 个缓冲）与 `entry_nodeid_and_level`（打包的入口节点号与层数的原子量）。图存储两型共用，只有 `NodeType` 不同。`get_entry_node()` 从那个打包原子量解出节点号与层数；`still_valid(nodeid, levels_ref)` 用 `levels_ref.valid()` 加「再取一次仍相等」判断节点是否已被回收复用——这是读锁无锁遍历里防止读到陈旧节点的关键守卫。

候选队列方面，`HnswSingleBestNeighbors` 只有一个 `FurthestPriQ _candidates`，`push`/`pop`/`emplace` 都是对堆的直接操作。 `HnswMultiBestNeighbors` 除候选堆外还带 `hash_map<uint32_t, uint32_t> _docids` 记录每个 docid 出现几次：`push`/`emplace` 调 `add_docid` 计数加一，`pop` 调 `remove_docid` 计数减一（减到零才从映射里删），`size()` 返回的是 `_docids.size()` 即不同 docid 数而非节点数。因为 MULTI 里一个文档可能有多个节点同时进候选，Top-k 必须按文档去重——这个数据结构是 MULTI 搜索正确性的落点，也解释了为什么 candidate 结构里要带 docid 字段。

把两型的差异按「谁变、谁不变」列清楚，能避免最常见的误读。`HnswGraph` 的两个 store、`entry_nodeid_and_level`、入口节点选择逻辑两型完全一致，搜索与连边代码也完全共用；变化的只有三处：`NodeType`（SimpleNode vs Node）、`IdMapping`（IdentityMapping vs NodeidMapping）、`SearchBestNeighbors`（Single vs Multi）。这三处都由 `HnswIndexTraits<type>` 一处选定，上层通过类型别名消费。所以「双型」不是两套算法，而是一套算法配三组策略对象。

<figure class="wiki-viz" data-viz="vespa-hnsw-type-mapping-layers" data-kind="arch-layers" data-title="图算法内核、traits 分型与节点到文档映射的分层"></figure>

## 怎么实现的

### 编译期分型的总体结构

`HnswIndex<type>` 是一个类模板，`type` 是 `HnswIndexType` 枚举值。整个类里所有与型号相关的行为都通过三条通道表达：`NodeType`、`IdMapping`、`SearchBestNeighbors` 三个别名来自 `HnswIndexTraits<type>`；`if constexpr (NodeType::identity_mapping)` 或 `if constexpr (type == HnswIndexType::MULTI)` 做编译期分叉；以及各 traits 类自己的特化实现。读者若把 `if constexpr` 当成运行期 if，就会误以为每次搜索都在判断型号——实际上编译器为每个型号生成独立代码，被舍弃的分支根本不存在于目标码里。这是全页最重要的阅读前提。

### get_docid 的两条分支

`HnswIndex::get_docid(uint32_t nodeid)` 的实现是：`if constexpr (NodeType::identity_mapping) return nodeid; else return _graph.nodes.acquire_elem_ref(nodeid).acquire_docid();`。SINGLE 的节点带 `identity_mapping = true`，所以 nodeid 原样返回，零内存访问；MULTI 的节点带 `false`，于是从图节点里 `load_acquire` 出存进去的 docid。这个函数在搜索路径里被频繁调用——把命中节点换算成文档号返回给上层——因此两型的性能差异直接来自这条分支。同类分叉还出现在静态函数 `acquire_docid(node, nodeid)` 与 `get_vector(nodeid)`：后者在 SINGLE 里直接 `_vectors.get_vector(nodeid, 0)`，在 MULTI 里先从节点取 docid 与 subspace 再 `_vectors.get_vector(docid, subspace)`。

### prepare_add_document 的两阶段写入

写入走两条路。`prepare_add_document(docid, vectors, read_guard)` 先看 `_graph.get_active_nodes()`，若小于 `_cfg.min_size_before_two_phase()` 就返回 `PreparedFirstAddDoc`——注释写明「the first documents added will do all work in write thread to ensure they are linked together」，即图还很小时直接在写线程里把节点连起来，避免早期节点互不连通。否则走 `internal_prepare_add`：造 `PreparedAddDoc`，取入口节点，按 `input_vectors.subspaces()` 逐个向量做 `internal_prepare_add_node`，每个向量从入口贪心下降、逐层 `search_layer` 找邻居、`select_neighbors` 按 `max_links_on_inserts` 剪枝，把连边意图装进 `op.nodes`。`complete_add_document` 再调 `internal_complete_add` 落地。

### 一文档多节点如何分配

`internal_prepare_add` 用 `input_vectors.subspaces()` 决定要建几个节点—这是 MULTI 节点数大于文档数的直接来源。随后 `internal_complete_add(docid, op)` 调 `_id_mapping.allocate_ids(docid, op.nodes.size())` 为这段向量分配一串 nodeid，`CHECK(nodeids.size() == op.nodes.size())` 保证数量一致，再逐 nodeid 调 `internal_complete_add_node(nodeid, docid, subspace, prepared_node)`。`internal_complete_add_node` 用 `_graph.make_node(nodeid, docid, subspace, num_levels)` 造节点（两型节点类都接受 docid 与 subspace，SINGLE 的实现把它们丢弃），逐层过滤有效邻居后 `connect_new_node`，若新节点层数超过当前入口层就 `_graph.set_entry_node`。这条链两型完全共用，差异只在 `make_node` 内部按 NodeType 存或不存 docid/subspace。

### add_document 的单阶段路径

`add_document(docid)` 是另一条更简单的路：造一个不需要 guard 的 `PreparedAddDoc`，`get_vectors(docid)` 取出向量包，取 `subspaces()`，`op.nodes.reserve(subspaces)`，然后 `_id_mapping.allocate_ids(docid, subspaces)` 并逐子空间做 prepare 与 complete。注意这里 SINGLE 的 `allocate_ids` 会 `CHECK(subspaces == 1)`——如果一个只该有一个向量的字段喂进了多个子空间，映射层当场断言失败。这是型号与数据形态不匹配时最先暴露的地方。

### remove_document 的映射驱动删除

删除是 `remove_document(docid)` 取 `_id_mapping.get_ids(docid)` 拿到该文档的全部 nodeid，逐个 `remove_node(nodeid)`（内部先断边再 `_graph.remove_node`），最后 `_id_mapping.free_ids(docid)`。SINGLE 的 `get_ids` 返回单个 docid、`free_ids` 空操作；MULTI 的 `get_ids` 从映射里取出整串 nodeid、`free_ids` 把它们交回 hold list 等待复用。这条路径说明删除语义是「按文档」的：调用方给一个 docid，映射层负责展开成该文档的所有节点——这正是 MULTI 必须维护反向映射的原因之一。

### 候选队列按文档去重

搜索到第 0 层维护 `SearchBestNeighbors` 队列时，SINGLE 与 MULTI 的行为不同。SINGLE 的 `HnswSingleBestNeighbors` 直接把 `HnswCandidate` 压进 `FurthestPriQ`，一个节点一条候选。MULTI 的 `HnswMultiBestNeighbors` 在 `push`/`emplace` 时调 `add_docid(candidate.docid)` 给该文档计数加一，`pop` 时 `remove_docid`，`size()` 返回 `_docids.size()` 即不同文档数。这样即使同一文档的多个子空间向量同时进入候选，最终 Top-k 也不会被同一文档占满——`get_neighbors(k, threshold)` 按文档去重后返回。这是 MULTI 搜索正确性的关键一环，也解释了为什么 candidate 结构里要带 docid 字段。

### 过滤封装的两型差异

`GlobalFilterWrapper<type>` 也有两份特化。SINGLE 版持有过滤指针，`check(docid)` 直接透传，`clamp_nodeid_limit(nodeid_limit)` 在有过滤器时把节点号上界收紧到 `_filter->size()`——因为 SINGLE 的 nodeid 就是 docid，节点号空间与文档号空间重合，可以直接按过滤大小截断遍历范围。MULTI 版多存一个 `_docid_limit`，`check(docid)` 先判 `docid < _docid_limit` 再问过滤器，而 `clamp_nodeid_limit` 是空操作——因为 MULTI 的 nodeid 与 docid 不再重合，不能拿过滤大小去截 nodeid 上界。这个细节集中体现了两型的根本差别：SINGLE 里节点号=文档号，很多优化可以直接利用；MULTI 里两者脱钩，凡是假设「nodeid 与 docid 同尺度」的优化都必须放弃。

### 可观测性与一致性检查中的分型

`populate_address_space_usage` 在 MULTI 时额外记录 `hnsw_nodeid_mapping` 的地址空间用量，SINGLE 不记——因为 SINGLE 没有那份映射结构。`get_subspaces(docid)` 两型算法不同：SINGLE 判 `docid < _graph.nodes.get_size()` 且该节点的 levels_ref 有效就返回 1、否则 0；MULTI 直接返回 `_id_mapping.get_ids(docid).size()`。`check_consistency(docid_limit)` 逐文档比较 `get_subspaces(docid)` 与向量存储里的 `get_vectors(docid).subspaces()`，不一致数即为索引与向量存储脱节的程度——这是诊断「节点数与文档数对不上」的量化工具。`shrink_lid_space` 只在 `identity_mapping`（SINGLE）时裁剪 nodes 数组，MULTI 的 nodeid 是受管分配的，不走这条。这几处分型共同说明：映射层是两型差异的总源头，凡是触及 nodeid↔docid 换算的地方都要分型。

### 代为保存与加载

`make_saver`/`make_loader` 分别造 `HnswIndexSaver<type>` 与 `HnswIndexLoader<type>`，模板参数把型号带到持久化层——保存下来的图必须与型号匹配，加载时按型号还原节点与映射。SINGLE 加载后节点号与文档号的恒等关系自然成立；MULTI 加载时要 `_id_mapping.on_load(nodes)` 从节点里的 docid/subspace 重建映射。加载前 `CHECK(get_entry_nodeid() == 0)`，保证不会在图已有数据时重复加载。持久化这一层的分型再次印证：型号是编译期契约，贯穿图、映射、候选队列与存盘格式。

<figure class="wiki-viz" data-viz="vespa-hnsw-type-matrix" data-kind="matrix-grid" data-title="两种图型与属性形态的适用矩阵：选错型要重建整张图"></figure>

## 一次操作里数据怎么变

拿一个字段，向量存储里一篇文档有 3 个子空间向量，分别看它被建成 SINGLE 与 MULTI 时数据形态怎么变。

1. **入口**：调用方按字段类型选定型号。稠密单向量字段选 SINGLE，多子空间张量字段选 MULTI。这个选择编译期固定，之后不能在线改。
2. **prepare**：`internal_prepare_add` 取 `input_vectors.subspaces() = 3`，循环三次 `internal_prepare_add_node`，得到 `op.nodes` 三条连边意图。若图还很小，`prepare_add_document` 会直接走单阶段，把这三条都留在写线程里落地。
3. **分配 nodeid**：SINGLE 的 `allocate_ids(docid, 3)` 触发 `CHECK(subspaces == 1)` 失败——这就是「稠密单向量字段喂了 3 个子空间」的错配。换成 MULTI，`HnswNodeidMapping.allocate_ids(docid, 3)` 分配三个 nodeid（比如 41、42、43），记下 `docid → [41,42,43]`。
4. **建节点**：`internal_complete_add_node` 三次调 `make_node`：MULTI 在每个 `HnswNode` 里 `store_docid(docid)`、`store_subspace(0/1/2)`，节点号 41/42/43 各带自己的 docid 与子空间号；SINGLE 的 `HnswSimpleNode` 丢弃这两个值，只留 levels_ref，且只会有 1 个节点。节点数从此刻起：SINGLE 是「一文档一节点」，MULTI 是「一文档三节点」。
5. **查询命中**：搜索走到某命中节点 nodeid=42，`get_docid(42)` 在 SINGLE 直接返回 42（假定它等于 docid），在 MULTI 从节点 `load_acquire` 出 docid。Top-k 候选队列在 MULTI 里用 `_docids` 计数去重，避免 41/42/43 三条候选把同一文档重复算三次。
6. **删除**：`remove_document(docid)` 在 MULTI 取回 `[41,42,43]` 逐个断边删节点，再 `free_ids` 把三个 nodeid 挂进 hold list 等待复用；SINGLE 只有一个节点，删除即断边，`free_ids` 不做事。

整条链的差别集中在第 3、4、5、6 步，全部由映射层与节点类承载，图遍历与连边算法一步未改。

把这六步再压缩成一句不变式就更好记：**图算法始终操作 nodeid，只有「nodeid 从哪来、换成哪个 docid」两件事分型**。prepare 阶段按 subspaces 决定要几个 nodeid，complete 阶段把它们交给映射层分配并写进节点，查询阶段从命中 nodeid 换回 docid，删除阶段从 docid 反查 nodeid 列表——四次 crossing 都在映射层，中间没有任何一步需要知道当前型号。这也是为什么新增一种节点形态只要补一个 traits 特化：算法主体里没有型号相关的 if，改动范围天然收敛在映射侧。

还有一处容易漏看的细节：`check_consistency(docid_limit)` 会逐文档比较 `get_subspaces(docid)` 与向量存储 `get_vectors(docid).subspaces()`，不一致数就是索引与向量存储脱节的程度。对 MULTI 来说，如果一篇文档的节点在删除时被漏掉一个，`get_subspaces` 会比存储里的子空间数少一，这个函数就能把它数出来——这是「节点数大于文档数」这一事实带来的特殊正确性风险：文档级删除必须精确展开成全部分量，少删一个分量图里就留一个指向已不存在向量的悬挂节点。

## 关键取舍

**编译期模板而非运行期分支。** 用 `HnswIndexType` 模板参数换掉热路径里的型号判断，代价是两型代码各实例化一份、二进制更大；收益是 `get_docid`、`get_vector` 这些每跳都调的函数在 SINGLE 里退化成恒等返回，零开销。

**恒等映射换零内存，受管映射换表达力。** SINGLE 的映射类几乎为空、节点只存一个引用，代价是不能表达一文档多向量；MULTI 付出映射表、hold list、空闲链表与节点里两个额外字段，换来多子空间文档的图索引能力。选型的本质是在「省内存」与「能索引多向量」之间取舍。

**一文档多节点换候选去重复杂度。** MULTI 让一个文档在图里有多份表示，召回更充分，但候选队列必须按 docid 去重（`HnswMultiBestNeighbors._docids`），否则 Top-k 会被同一文档占满。这是多向量召回的隐性成本。

**两阶段写入换早期连通性。** `prepare_add_document` 在图很小时退回单阶段、写线程内连边，避免早期节点互不连通；图长大后走 prepare/complete 两阶段，让读线程在读守卫下安全并发。这是「写吞吐」与「图质量」的折中，两型共用。

**生成期回收换无锁删除。** 释放的 nodeid 进 hold list，等最老读者代际过去后回 free list 复用；`reclaim_memory(oldest_used_gen)` 按代际回收节点、层数组、链接数组与映射内存。无锁读的代价是内存回收滞后于逻辑删除。

## 边界与常见误解

- **以为 SINGLE 与 MULTI 可以在线上切换，其实型号是编译期模板参数**：`HnswIndex<type>` 的 `type` 决定节点类、映射类与候选队列，一张建好的图不能改型；换型要重建整张图，不是改个配置。
- **以为 MULTI 的节点数等于文档数，其实按子空间数展开**：`add_document` 用 `input_vectors.subspaces()` 决定节点数，一文档多向量就有多个节点，节点数大于文档数是常态。
- **以为 `get_docid` 两型都去节点里读 docid，其实 SINGLE 直接返回 nodeid**：`NodeType::identity_mapping` 为真时是恒等映射，根本不读节点；只有 MULTI 才 `acquire_docid()`。
- **以为 `HnswSimpleNode` 和 `HnswNode` 只是字段多少的差别，其实关键在 `identity_mapping` 常量**：这个编译期布尔决定 `get_docid`/`get_vector` 走哪条分支，是两型行为差异的开关。
- **以为 MULTI 的 Top-k 按节点计数，其实按文档去重**：`HnswMultiBestNeighbors.size()` 返回 `hash_map` 里不同 docid 数；同一文档多个节点进候选只算一次，否则会被同文档挤满。
- **以为 SINGLE 的过滤截断与 MULTI 一样，其实只有 SINGLE 有 `clamp_nodeid_limit`**：SINGLE 的 nodeid=docid 可按过滤大小截节点号上界；MULTI 的 nodeid 与 docid 脱钩，该方法是空操作。
- **以为删除节点后 nodeid 立刻复用，其实要等代际**：`HnswNodeidMapping` 把释放的 nodeid 挂进 hold list，无读者访问后才回 free list 复用。

- **以为 `get_subspaces` 两型都去数节点，其实 SINGLE 直接看 levels_ref**：SINGLE 判 `docid < nodes.get_size()` 且 levels_ref 有效就返回 1、否则 0；MULTI 才调 `_id_mapping.get_ids(docid).size()`。MULTI 的 `check_consistency` 逐文档比对这两个数，能发现删除时漏掉的分量。

- **以为两型图存储结构不同，其实 `HnswGraph` 完全共用**：两型都持 `LevelArrayStore`、`LinkArrayStore` 与 `entry_nodeid_and_level`，差异只在 `NodeType`；搜索、连边、剪枝代码两型共用一份。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `searchlib/src/vespa/searchlib/tensor/hnsw_index_type.h` | `HnswIndexType` | 编译期两型枚举 |
| `searchlib/src/vespa/searchlib/tensor/hnsw_index_traits.h` | `HnswIndexTraits` | 两型的节点类、映射类、候选队列配置表 |
| `searchlib/src/vespa/searchlib/tensor/hnsw_simple_node.h` | `HnswSimpleNode` | SINGLE 节点：只有一个 levels_ref，`identity_mapping=true` |
| `searchlib/src/vespa/searchlib/tensor/hnsw_node.h` | `HnswNode` | MULTI 节点：带 docid 与 subspace，`identity_mapping=false` |
| `searchlib/src/vespa/searchlib/tensor/hnsw_nodeid_mapping.h` | `HnswNodeidMapping` | MULTI 的 docid→nodeid[] 映射与代际空闲链表 |
| `searchlib/src/vespa/searchlib/tensor/hnsw_index.h` | `HnswIndex`、`get_docid` | 模板主体与编译期分叉的映射函数 |
| `searchlib/src/vespa/searchlib/tensor/hnsw_index.cpp` | `add_document`、`remove_document`、`get_subspaces` | 两型共用的增删与数量判定 |
| `searchlib/src/vespa/searchlib/tensor/hnsw_multi_best_neighbors.h` | `HnswMultiBestNeighbors` | MULTI 候选队列按 docid 去重 |

## 参考

- [Vespa 源码：hnsw_index_type.h](https://github.com/vespa-engine/vespa/blob/master/searchlib/src/vespa/searchlib/tensor/hnsw_index_type.h)：两型枚举的原始定义。
- [Vespa 文档：近邻搜索](https://docs.vespa.ai/en/nearest-neighbor-search.html)：稠密向量与多向量张量的 HNSW 索引用法。
- [HNSW 原始论文（arXiv:1603.09320）](https://arxiv.org/abs/1603.09320)：分层小世界图的算法基础。

## 与主核 / AI 的关系

主核的向量索引通常只有一种节点形态，Vespa 用编译期模板把「一文档一向量」与「一文档多向量」统一到一套图算法里，把差异收敛到 traits——这是「共用算法、分型映射」的典型工程手法。对 AI 应用而言，这一页给出三条可迁移的判断：其一，稠密单向量字段走 SINGLE，节点号即文档号，最省内存；多向量张量字段必须走 MULTI，代价是映射表与候选去重。其二，选型是编译期契约，不能在已有图上在线切换，删库重建是唯一换型路径。其三，给 agent 生成索引配置时，要先按字段形态确定型号，再估算节点数（MULTI 按子空间数放大）与内存，避免把「一个文档」当成图里「一个节点」而低估规模。

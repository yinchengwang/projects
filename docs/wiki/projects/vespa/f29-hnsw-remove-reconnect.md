---
project: vespa
feature: hnsw-remove-reconnect
title: 图移除与连通修复：删点后的邻居补边
page_type: feature
schema_version: 2
refs:
  - path: searchlib/src/vespa/searchlib/tensor/hnsw_index.cpp
    symbols: [remove_node, remove_document, mutual_reconnect, remove_link_to, add_link_to, max_links_for_level, has_link_to, PairDist]
  - path: searchlib/src/vespa/searchlib/tensor/hnsw_index.h
    symbols: [remove_node, remove_document, mutual_reconnect, remove_link_to]
  - path: searchlib/src/vespa/searchlib/tensor/hnsw_graph.cpp
    symbols: [remove_node, trim_nodes_size, set_link_array]
  - path: searchlib/src/vespa/searchlib/tensor/hnsw_graph.h
    symbols: [EntryNode, get_entry_node, set_entry_node, get_levels_ref, get_link_array]
---

# 图移除与连通修复：删点后的邻居补边

## 先讲个场景

你删除一条文档，图索引里的对应节点也要被抹掉。但 HNSW 图不是「把节点从数组里划掉」就完事——那个节点可能同时被十几个邻居指着，它的消失会在图里留下一个洞：原本通过它相连的两片区域，可能从此互不可达。更麻烦的是，如果这个被删的节点恰好是图的入口点，那么所有搜索的起点都失效了，整个图瞬间无法遍历。

Vespa 的处理分两步：先把节点逐层拆干净，必要时把入口点换成它的某个邻居；再把被删节点留下来的那批邻居聚成一个「簇」，让簇里还没连边的节点两两补上边。这一步叫 `mutual_reconnect`，它不是把邻居全连一遍，而是带着预算：候选按距离排序、每个节点最多加一条边、已达连边上界的节点直接跳过。为什么删一个点要补这么多边？因为图的连通性是搜索正确性的前提，而删除是唯一会破坏连通性的写操作。这一页就把 `remove_node` 的逐层拆边轨迹和 `mutual_reconnect` 的有预算修复拆开讲清楚。

## 一句话职责

`remove_node` 从最高层往下拆掉被删节点的所有边、若它是入口点就同层换成第一个邻居，每拆一层就对该层的邻居簇调一次 `mutual_reconnect` 按距离补边并跳过已达上界的节点，最后由 `HnswGraph::remove_node` 抹掉节点本身并回收其层数组与邻接表引用。

## 机制是什么

### 删除是唯一会破坏图连通性的写操作

插入只加边，图只会越连越密；删除却会同时抹掉一个节点和它的全部边，把这些边原本连接的邻居们留在原地，彼此之间可能再也没有路径。如果不管这个洞，之后从入口点搜索时，原本通过该节点可达的区域就会变成不可达——召回率悄悄下降，而且没有任何报错。Vespa 选择在删除时主动修复：拆边的同时把邻居簇重新连起来，尽量恢复被破坏的连通性。

### 入口点替换必须在同层完成

`remove_node` 开头先算 `need_new_entrypoint = (nodeid == get_entry_nodeid())`——被删节点是不是当前入口。若是，在逐层拆边时一旦发现该层有邻居，就把入口换成这个邻居：`_graph.set_entry_node({neighbor_id, entry_levels_ref, level})`。注意替换用的 `level` 是**当前拆的那一层**，不是入口原来的层数。这是因为入口点必须存在于它所在的层：用某个邻居的编号替换入口，就得同时给出那个邻居在该层的层数组引用与层数，三者必须自洽。若被删节点没有任何邻居（孤立的入口），循环结束后 `need_new_entrypoint` 仍为真，就用一个默认构造的 `EntryNode`（nodeid=0、level=-1）把入口清空——图变空了。

### 补边是有预算的，不是全连接

`mutual_reconnect` 接收一个邻居簇 `cluster` 和一个层号。它先把簇里两两之间「还没连边」的节点对枚举出来，算好距离，按距离升序排序；然后只加边到满足两个条件：两端节点的邻接表都还没达到 `max_links_for_level(level)` 上界，且（有一端邻接表为空，或两端都不在 `already_added` 集合里）。`already_added` 保证每个节点在这次修复里最多被加一条边。这套规则让修复轻量且可控：不把簇连成完全图，只补最近的、还缺边的、度数未满的少数几条。

### 它不解决什么

`mutual_reconnect` 不保证修复后整个簇恢复连通——预算有限，度数已满的节点被跳过，簇可能仍然分成几片。它也不重排任何已有边：只在空缺处追加新边，不动旧边。它不处理跨层连接：补边只在单层内进行，每层独立调用一次。它更不保证入口点最优——入口替换取的是被拆层里的第一个邻居，不是距离最近或层数最高的那个，选择标准是「方便」而非「最优」。

### 上下游是谁

- **上游**：`remove_document(docid)` 先通过 `_id_mapping.get_ids(docid)` 拿到文档的所有节点编号（多向量属性会有多个），逐个调 `remove_node`，最后 `_id_mapping.free_ids(docid)` 释放映射。
- **下游**：`HnswGraph::remove_node` 负责底层的引用回收——把节点的 `levels_ref` 置无效、移除层数组与各层邻接表引用、活跃节点数减一，若删的是最大编号还会 `trim_nodes_size()` 回缩 `nodes_size`。
- **邻居**：插入侧的 `connect_new_node` 是这次删除的镜像——插入时补反向边并收缩，删除时拆边并补连；两者共用 `add_link_to` / `remove_link_to` 这对邻接表改写原语。

<figure class="wiki-viz" data-viz="vespa-hnsw-remove-trace-path" data-kind="trace-path" data-title="remove_node 逐层拆边、替换入口点并回缩节点数组的轨迹"></figure>

## 数据结构长什么样

### EntryNode 的无效哨兵

`HnswGraph::EntryNode` 有三个字段：`nodeid`、`levels_ref`、`level`。默认构造函数把 nodeid 设为 0（注释写明「nodeid 0 保留且从不使用」）、level 设为 -1、levels_ref 默认无效——这是一个三字段都无效的哨兵值。`get_entry_node()` 用一个循环保证读到的三者自洽：先原子读 `entry_nodeid_and_level`（一个打包的 64 位值，低 32 位是 nodeid、高 32 位是 level），再取该 nodeid 的层数组引用，最后复查原子值没变；要么是「全无效」返回哨兵，要么是「全有效」返回，否则重试。删除入口点时正是用默认构造的 `EntryNode` 通过 `set_entry_node` 把入口重置成这个哨兵。

### 邻接表的持有形态

邻居链表仍是 `LinkArrayRef`——一段通过 `levels[level]` 里的 `EntryRef` 指向的邻接表。`get_link_array(nodeid, level)` 走 `get_level_array(nodeid)` 拿到层数组，再对指定 level 做 `load_acquire` 取引用。删除路径里的拆边靠 `remove_link_to` 完成：它读对端旧边、过滤掉被删编号、用 `set_link_array` 整段替换。`set_link_array` 的实现是「`links_store.add(new_links)` 得到 `new_links_ref` → 层里那格 `store_release(new_links_ref)` → `links_store.remove(old_links_ref)`」——写时复制，旧引用交给 generation 回收，读者不会看到半更新状态。

### PairDist：按距离排序的候选对

`mutual_reconnect` 在文件匿名命名空间里定义一个局部结构 `PairDist`，三个字段：`id_first`、`id_second`、`distance`，并重载 `<` 让比较按 distance 升序。`std::sort(pairs.begin(), pairs.end())` 就用这个比较器，于是最近的待补边对排在前面。这个结构只在删除修复路径里使用，作用域局限于该 `.cpp`，是「补最近的边」这一策略的数据结构载体。

### 图节点的物理回收

`HnswGraph::remove_node(nodeid)` 做四件事：取该节点的 `levels_ref` 并 `CHECK(levels_ref.valid())`；把 `nodes[nodeid].levels_ref()` 存成无效引用（这一步让该节点在搜索中立刻不可达）；`levels_store.remove(levels_ref)` 并把每一层的 `links_store.remove(old_links_ref)` 回收；`set_active_nodes(get_active_nodes() - 1)`。最后若删的是最大编号（`nodeid + 1 == nodes_size`），`trim_nodes_size()` 从尾部往前找最后一个仍有效的节点编号，回缩 `nodes_size`。注意 `levels_ref` 一置无效，`get_entry_node()` 里对入口 nodeid 的校验就会失败并重试——这也是入口必须在拆节点前换掉的原因。若拆节点时把入口还指向旧 nodeid，紧接着的 `set_entry_node` 之前就有一个窗口，读者调用 `get_entry_node` 会因 `levels_ref` 无效而一直重试，看到的是「全无效」的哨兵状态；先把入口换成有效邻居再置无效，正好避开了这个窗口。

### 删除路径与插入路径共用一套邻接表原语

把删除侧与上一页的插入侧对照着看，会发现两侧只用了同一对原语：`add_link_to` 复制旧数组后追加一个编号，`remove_link_to` 复制旧数组后过滤掉一个编号，二者都通过 `set_link_array` 原子换引用。差别只在调用序列——插入是「写自己 → 补反向 → 收缩」，删除是「逐邻居拆反向 → 每层补连 → 回收节点」。共用原语带来一个很实际的好处：邻接表的写时复制语义、读者看到的一致性版本、旧引用交给 generation 回收的时机，两侧完全一致，不存哪一侧漏改一套口径的问题。理解这套原语，就能同时读懂插入与删除两个方向。

<figure class="wiki-viz" data-viz="vespa-hnsw-remove-reconnect-diff" data-kind="state-diff" data-title="mutual_reconnect 前后邻居簇连通性对比：有预算的补边"></figure>

## 怎么实现的

### 第一步：删除文档先展开成节点列表

`remove_document(docid)` 是面向文档的入口：`_id_mapping.get_ids(docid)` 返回该文档占用的所有节点编号。SINGLE 型图一文档一节点，MULTI 型图一文档按子空间扩成多节点——这也解释了为什么删除要在文档层展开，而不是直接对 docid 调用图算法。拿到列表后逐个 `remove_node(nodeid)`，全部处理完再 `_id_mapping.free_ids(docid)` 一次性释放映射。这一步把「文档删除」翻译成「若干次图节点删除」，图算法本身完全不感知文档概念。

### 第二步：判断是否需要换入口

`remove_node` 第一行 `bool need_new_entrypoint = (nodeid == get_entry_nodeid())`。`get_entry_nodeid()` 只取 `get_entry_node().nodeid`，一次原子读即可。这个布尔贯穿整个逐层循环：只有被删节点确实是入口时才为 true，否则拆边过程中不会碰入口。这个判断放在循环外，是因为入口替换只需要在第一次遇到邻居时做一次，而不是每层都换——`need_new_entrypoint = false` 在替换后立即设置。

### 第三步：逐层下降拆边

主循环 `for (int level = node_levels.size(); level-- > 0;)` 从最高层往第 0 层走。每层先 `LinkArrayRef my_links = _graph.get_link_array(nodeid, level)` 取出被删节点在该层的全部邻居。然后遍历 `my_links`，对每个 `neighbor_id` 做两件事：若还需换入口，就取该邻居的 `get_levels_ref(neighbor_id)`，用 `{neighbor_id, entry_levels_ref, level}` 更新入口并清掉标志；随后无论是否换入口，都调 `remove_link_to(neighbor_id, nodeid, level)` 把邻居数组里指向被删节点的边删掉。注意循环变量是 int 且用 `level-- > 0` 的后减写法，保证 level 从 `size()-1` 递减到 0，不会漏掉第 0 层。

### 第四步：每层拆完立即补连

遍历完 `my_links` 之后，紧接着 `mutual_reconnect(my_links, level)`——在同一层里，把这些「刚失去公共邻居」的节点补连。调用位置很讲究：它在 `my_links` 的循环之后、进入下一层之前，此时被删节点在该层的出边已经全部拆除，但节点本身还没从图里抹掉。传进去的 `my_links` 是拆边前的快照，包含了该层所有邻居——即使其中某些邻居的边在拆边过程中被改过，快照仍然完整。每层独立补一次，跨层不会发生补边。

### 第五步：入口的兜底清空

循环结束后若 `need_new_entrypoint` 仍为真，说明被删节点是入口但整个拆边过程中一个邻居都没遇到——它是孤立节点。此时用默认构造的 `EntryNode entry; _graph.set_entry_node(entry);` 把入口清空为哨兵。这保证不会出现「入口指向已删节点」的悬空状态。替换入口的时机放在遇到第一个邻居时，而不是循环外统一处理，是因为只有邻居才能成为新入口的候选：必须有一个活着的、在某层存在的节点，入口才有意义。

### 第六步：mutual_reconnect 枚举待补边对

进入 `mutual_reconnect`，第一层循环 `for (uint32_t i = 0; i + 1 < cluster.size(); ++i)` 遍历每个节点。先取它的向量 `get_vector(n_id_1)`，若 `non_existing_attribute_value()` 为真就跳过（读线程里写线程可能已删张量，不能拿空向量算距离）。再取它在当前层的邻接表 `n_list_1` 并构造距离函数 `for_insertion_vector(n_cells_1)`。内层循环 `for (uint32_t j = i + 1; j < cluster.size(); ++j)` 对每个后续的簇成员：先用 `has_link_to(n_list_1, n_id_2)` 判断两端是否已有边，只有没连的才继续；再确认对端向量有效；最后 `pairs.emplace_back(n_id_1, n_id_2, df->calc(n_cells_2))` 把「距离 + 两端编号」记入候选。枚举是双向去重后的：只枚举 i<j，避免同一对被算两次。

### 第七步：按距离排序，预算内补边

`std::sort(pairs.begin(), pairs.end())` 按 `PairDist` 的 `<` 把最近的候选对排前面。然后 `vespalib::hash_set<uint32_t> already_added` 建一个集合，注释写明「Only add at most one edge per nodes」。遍历 `pairs`，对每对做三道检查：两端的 `old_links.size() >= max_links_for_level(level)` 就各自跳过（度数已满，不再加边）；只有满足「有一端邻接表为空，或两端都不在 `already_added` 里」才真正补边——前者是让孤立节点优先重新接入，后者是公平分配每节点一条边的预算。通过检查后把两端编号插入 `already_added`，再用 `add_link_to` 双向加边。这个结构让修复既优先近邻、又不会让某个热点节点独吞多条补边。

### 第八步：底层 remove_node 回收引用

索引层的 `remove_node` 收尾调用 `_graph.remove_node(nodeid)`。图层的实现先把 `levels_ref` 置无效——这是关键一步：从这一刻起，`get_level_array(nodeid)` 拿不到层数组，任何仍指向这个节点的搜索路径都会在这里止步。然后 `levels_store.remove(levels_ref)` 与各层的 `links_store.remove(old_links_ref)` 把引用交回存储层的 generation 机制；活跃节点数减一；若删的是数组尾部节点，`trim_nodes_size()` 从后往前回缩 `nodes_size`，让 `search_layer` 的 `nodeid_limit` 快照不再包含已删的尾部。整条删除路径到此结束，图回到一个一致的状态。

<figure class="wiki-viz" data-viz="vespa-hnsw-remove-skip-fork" data-kind="flow-chart" data-title="邻居簇为空与簇内已相连两种跳过分叉：补边只在真有断口时发生"></figure>

## 一次操作里数据怎么变

拿一次具体删除看状态演变。假设被删节点 X 是入口、层数 2（第 0、1、2 层），第 1 层邻居是 A、B、C，三者两两之间原本都没有边，A 的邻接表已满。

| 步 | 动作 | 入口 | 第 1 层邻居簇 | A 的边数 |
|---|---|---|---|---|
| 0 | 删除前 | X | A、B、C 通过 X 相连 | 已满（上界） |
| 1 | `need_new_entrypoint = true` | X | 不变 | 满 |
| 2 | 拆 X 在第 1 层的边 | 换成 A | A、B、C 各自失去 X | 满−1 |
| 3 | `mutual_reconnect({A,B,C}, 1)` | A | 枚举 A−B、A−C、B−C | 满−1 |
| 4 | 排序 + 预算补边 | A | B−C 最近先补 | 满−1（A 被跳过） |
| 5 | 拆完第 0 层、回收 X | A | 簇已部分重连 | 满−1 |

第 4 步是全表最值得停下来的地方：候选对按距离排序后，最近的 B−C 先被处理，两端度数都未满、都不在 `already_added` 里，于是补上双向边；接着 A−B 因为 A 的邻接表已达上界被跳过（`old_links_1.size() >= max_links_for_level(level)`），A−C 同样跳过。结果是 A 虽然失去 X，却没有通过补边重新接入——它已经满了，预算规则不允许再加。这说明修复是「尽力而为」：它优先保护度数约束，而不是保证每个邻居都恢复连通。

### 为什么补边只在真有断口时发生

如果簇里只有一个节点，`i + 1 < cluster.size()` 立刻不成立，`pairs` 为空，什么都不做——没有「断口」需要补。如果簇内两两已经连边，`has_link_to` 对每个候选对都返回 true，`pairs` 仍然为空。两种情况下 `mutual_reconnect` 都是空转。这个短路很重要：删除一个叶子节点（只有一条边）不需要任何修复，删除一个本就稠密的簇也不需要——补边只在「确实少了边、且两端还有度数余量」时发生。把这两条分叉画成图，就能看清修复动作的条件有多克制：簇太小 → 直接返回；两两已连 → 每对都被 `has_link_to` 挡掉；度数已满 → 被上界跳过。三种情况都不产生任何补边，只有「真有断口、两端未满」时才会有候选对进入 `pairs`。

### 为什么补边按距离排序而不是按编号

`PairDist` 重载的 `<` 比较的是 distance 而非节点编号，这意味着修复优先连接空间上最近的两个邻居。理由与插入时的启发式选边一致：近邻之间的边对维持局部连通最有效，远邻的边即使加上也帮助有限。排序之后配合 `already_added` 的每节点一边的预算，效果是把有限的补边额度用在刀刃上——先补最近的断口，远的若预算耗尽就自然放弃。这与插入侧「宁可少一条冗余边，不留一堆同向边」是同一种质量优先的取舍，只是作用在删除修复这条路径上。

## 关键取舍

**尽力修复换轻量删除。** `mutual_reconnect` 只补少数几条最近边、每节点最多一条、跳过满度节点，删除成本可控；代价是不保证簇完全恢复连通，A 那样已满度的节点可能仍然脱节。这是「删除要快」与「连通要全」之间的取舍，Vespa 选了前者。

**入口取第一个邻居换简单。** 替换入口不做距离或层数比较，直接用拆边时遇到的第一个邻居；代价是新入口未必最优，可能让后续搜索多走几跳。好处是替换逻辑不需要额外遍历，和拆边合在一处完成。

**同层局部修复换跨层复杂度。** 补边只在单层内做，每层独立调用；代价是跨层的连通性不被专门修复。好处是每层邻居簇的数据都在手边（`my_links` 快照），不需要跨层收集候选。

**写时复制换读者一致性。** `remove_link_to` 与 `set_link_array` 每次都整段重建邻接表、原子换引用，读者不会看到半删状态；代价是拆一条边要复制一段数组。这与插入侧共享同一套原语，读写两侧的不变量由同一处保证。

## 边界与常见误解

- **以为删除就是抹掉节点，其实还要逐层拆边、换入口、补连**：图结构的删除是一次多层修复，只删节点会留下不可达的孤岛。
- **以为入口替换会挑最优邻居，其实取的是拆边时遇到的第一个邻居**：替换条件只要求该邻居在当前层存在，不做距离或层数比较。
- **以为 `mutual_reconnect` 会把邻居簇连成完全图，其实每节点最多加一条边**：`already_added` 集合限制预算，满度节点直接跳过。
- **以为补边跨层进行，其实每层独立调用一次**：`mutual_reconnect(my_links, level)` 在每层拆边循环之后立即执行，不跨层。
- **以为簇里只有孤立节点也要补边，其实 `pairs` 为空就直接返回**：`i + 1 < cluster.size()` 的循环条件天然跳过了这种情况。
- **以为删了节点 `nodes_size` 立刻回缩，其实只有删的是尾部节点才 `trim_nodes_size()`**：删中间节点留下空洞，靠 `levels_ref` 无效来标记。
- **以为入口替换发生在循环外，其实在遇到第一个邻居时同层完成**：必须同时给出 nodeid、levels_ref 与 level 三者，三者自洽才算有效入口。
- **以为 `PairDist` 按节点编号排序，其实按距离排序**：`<` 比较的是 distance，修复优先补最近的断口，远邻在预算耗尽时自然放弃。
- **以为删除与插入用两套邻接表改写逻辑，其实共用 `add_link_to` / `remove_link_to`**：两侧都靠 `set_link_array` 原子换引用，写时复制与 generation 回收的时机完全一致。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `searchlib/src/vespa/searchlib/tensor/hnsw_index.cpp` | `remove_node` | 逐层拆边、换入口、每层补连的主流程 |
| `searchlib/src/vespa/searchlib/tensor/hnsw_index.cpp` | `remove_document` | 文档到节点列表的展开与映射释放 |
| `searchlib/src/vespa/searchlib/tensor/hnsw_index.cpp` | `mutual_reconnect` | 有预算的邻居簇补边 |
| `searchlib/src/vespa/searchlib/tensor/hnsw_index.cpp` | `remove_link_to` / `add_link_to` | 邻接表的拆边与补边原语 |
| `searchlib/src/vespa/searchlib/tensor/hnsw_index.cpp` | `has_link_to` / `PairDist` | 已有边判定与候选对距离排序 |
| `searchlib/src/vespa/searchlib/tensor/hnsw_graph.cpp` | `remove_node` / `trim_nodes_size` | 节点引用回收与尾部回缩 |
| `searchlib/src/vespa/searchlib/tensor/hnsw_graph.h` | `EntryNode` / `get_entry_node` / `set_entry_node` | 入口三字段的自洽读写 |

## 参考

- [Vespa 源码：hnsw_index.cpp](https://github.com/vespa-engine/vespa/blob/master/searchlib/src/vespa/searchlib/tensor/hnsw_index.cpp)：删点拆边与邻居补连的原始实现。
- [Vespa 源码：hnsw_graph.cpp](https://github.com/vespa-engine/vespa/blob/master/searchlib/src/vespa/searchlib/tensor/hnsw_graph.cpp)：节点引用回收与数组回缩的底层逻辑。
- [HNSW 原始论文（arXiv:1603.09320）](https://arxiv.org/abs/1603.09320)：删除后连通性修复的算法背景。
- [Vespa 文档：近邻搜索](https://docs.vespa.ai/en/nearest-neighbor-search.html)：HNSW 图在文档删除时的行为说明。

## 与主核 / AI 的关系

删除讲的是「破坏性写操作如何维持结构不变量」。主核删 B+树节点时靠父节点重新平衡来保持树高一致，Vespa 删图节点时靠 `mutual_reconnect` 在邻居间补边来保持可达性——两者都是「删一处、修一片」。三条可迁移的判断：其一，**入口或根节点这类全局指针，删除时必须同层替换且三字段自洽**，否则整个结构瞬间失效；其二，**修复要有预算**，`already_added` 与度数上限让删除成本可控，代价是连通性只能尽力而为；其三，**读写两侧共用同一套原语**，`add_link_to` / `remove_link_to` 既服务插入也服务删除，让不变量只有一个实现点，这是避免两侧语义漂移的关键。

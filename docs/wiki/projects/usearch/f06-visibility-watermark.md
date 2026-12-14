---
project: usearch
feature: visibility-watermark
title: 可见性水印：size 一次原子加载就是进度
page_type: feature
schema_version: 2
refs:
  - path: include/usearch/dense/ram_index.hpp
    symbols: [size, last_visible_id_, next_dispensed_id_, last_allocated_id_, ram_cursor, visible_count_, refresh, plan_save, save_plan_t, search_typed, stage_neighbors_]
  - path: include/usearch/utilities/ram_tables.hpp
    symbols: [find_each, any_of_, insert, probe_tag_of, chunked_multimap]
  - path: include/usearch/basic/ram_index.hpp
    symbols: [watermark_, snapshot_admission_t, fold_walk_]
---

# 可见性水印：size 一次原子加载就是进度

## 先讲个场景

一个线程正在往图索引里插入一批向量，另一个线程同时在查询。查询线程想知道「现在有多少条数据可以读」，最直觉的实现是维护一个“当前条数”变量，插入一条就加一。但在图索引里这行不通：节点的邻居表先写、键后填、最后才算真正完成，条数加一的那一刻，节点可能还没接好边，或者键还没填进可查的表。查询按这个条数去走图，就会从一个已完成的节点跳到一条还没写完的邻居边，或者按键查到一个图里还走不到的点。

usearch 不维护“条数”，而是维护一条**边界**：`last_visible_id_`。它的语义只有一句话——严格小于它的每个 ID 都已发布，可以放心读。查询线程调 `size()` 时只做一次原子加载，拿到的就是这条边界；从这个边界往下的所有节点、邻居表与键表都属于同一个一致切面。插入线程不逐条改边界，只在整批完成时把边界一次推过去。于是“当前可见多少条”这个问题被化简成一次加载，读者不需要知道有几批在途、谁先谁后、哪条正在接线。

这一页讲清这条边界存在哪里、为什么读侧不需要加锁、它在插入/清空/加载三种操作下怎么推进，以及读者拿到的快照到底保证什么、不保证什么。

<figure class="wiki-viz" data-viz="usearch-watermark-layout" data-kind="struct-layout" data-title="水印字、键表与节点记录三者的相对位置"></figure>

## 一句话职责

`last_visible_id_` 是一枚 `node_id_t` 原子字，语义是「严格小于它的 ID 全部已发布」；`size()` 对它做一次 acquire 加载就返回已发布向量数。插入在整批接完线后一次 release store 把它推到批次的 `bound`，清空把它归零，加载把它在任务全部完成后推到新行末端。读侧所有入口——`search` 的快照采样、键表的 `find_each`、`ram_cursor` 的可见边界——都带着这一次加载得到的水印，因此天然对齐到同一个切面。

## 机制是什么

### 它解决什么

**把“读到一致状态”变成一次整数加载。** 读者要做的事只有一件：读一次水印，之后所有访问都以这个值为上限。图游走只走 ID 小于水印的节点，键表查询只认节点 ID 小于水印的槽，`ram_cursor` 把水印存成 `visible_count_` 并在构造时快照下来。三者用同一个数作为边界，不需要跨结构的一致性协议，也不会出现「键表说有、图里没有」的错位。

**让发布成为一次写入而不是一堆写入。** 插入一批 `[first, bound)` 时，逐条接线阶段不碰水印，只有轮到本批时才 `store(bound, release)`。这条 release 存储把之前所有邻居与向量写入一起发布给读者；读者那次 acquire 加载与之配对。于是整批要么全可见、要么全不可见，没有中间态。

**给并发控制一个安静判据。** 水印与发放器 `next_dispensed_id_` 的差值表达「已发放但还没发布」的区间。`plan_save` 比较两者：若不相等（且发放器不是哨兵），说明有批次在途，直接返回 `contended_k`。`watermark_()` 这类判据也靠这两个值是否相等判断索引是否处于可认证状态。一个整数就把“有没有在途写入”这个问题回答了。

### 它不解决什么

它不保证读到的邻居表在这一刻不被写者修改。发布之后的 `refine` 或反连仍可能改一个已发布节点的邻居表——读侧靠的是首槽的锁与拷贝（并发档）或调用方的认证（不可变档），水印只保证节点存在、不保证邻居表静止。它也不做内存回收：水印前进不代表旧行被释放，删除与清空另有窗口纪律。它不跨进程持久化：这是进程内的内存计数器，掉电后靠检查点重建。最后，它不表达稀疏矩阵或多分片的全局进度——分片集另有自己的提交序列与逐片水印。

### 上下游是谁

- **写侧**：`insert` 的 `publish_` 推进水印；`load_plan_t::finish` 用同样的 release store 推进；`forget_` 与 `clear` 把它归零。
- **读侧**：`size()`、`search_typed` 的快照、`chunked_multimap::find_each`、`ram_cursor` 的 `visible_count_` 都从它取边界。
- **协调者**：发放器 `next_dispensed_id_` 与分配计数 `last_allocated_id_` 和水印共同定义索引的三个阶段：已发布、已发放未发布、未发放。
- **验证**：`verification/dense_ram_index_watermark/` 下的 Promela 模型把水印、发放、键表发布之间的关系单独建模验证。

## 数据结构长什么样

三枚计数器并排放在索引对象里，各自用 `alignas(default_alignment_k)` 独占缓存行：

| 成员 | 含义 | 谁推进 |
|---|---|---|
| `last_allocated_id_` | 已分配行的下界，可被 claim 借还 | `claim` / `release_capacity` |
| `next_dispensed_id_` | 下一批发放的起始 ID；哨兵表示关闭 | `dispense_` / `close_` / `reopen_` |
| `last_visible_id_` | 可见性水印：以下全部已发布 | `publish_` / `finish` / `forget_` |

三者满足不变式 `visible ≤ dispensed ≤ allocated`（发放器关闭时按哨兵单独解释）。这个顺序很重要：`plan_save` 先读末尾的分配计数，因为可见值在任何时刻都不超过发放值；再比较发放与水印，判断有没有在途批次。

```cpp
std::size_t size() const noexcept {
    return atomic_ref<node_id_t const>(last_visible_id_).load(std::memory_order_acquire);
}
```

这就是 `size()` 的全部：一次 acquire 加载，没有锁、没有循环、没有重试。调用方拿到的 `std::size_t` 是一个快照值，之后即使有线程把水印推得更远，这个返回值也不会变——这正是“一致切面”的含义。

<figure class="wiki-viz" data-viz="usearch-watermark-steps" data-kind="step-machine" data-title="水印在插入、清空与加载三种操作下的推进"></figure>

键表与水印的关系更微妙。`chunked_multimap` 的槽状态存在控制字节列里，一个槽的生命周期是：空 → 被某写者认领（`claimed`）→ 写入键与节点 → release 存成该键的探测标签。读者 `any_of_` 只探测「覆盖节点 ID 小于水印的那些块」，对每个槽做 acquire 加载，遇到空状态就停，并且只接受节点 ID 小于水印的槽。这意味着水印既是「哪些块该探测」的边界，也是「哪些槽算数」的过滤器——两次筛选用的是同一个值，天然一致。

`ram_cursor` 把水印固定成 `visible_count_`，构造时加载一次，`refresh()` 才重新加载。`seek` 拒绝任何大于等于 `visible_count_` 的节点，`operator++` 到末尾后把游标停在水印处。一个游标因此能稳定地扫过它打开时的那个切面，不会因为别人发布新批次而在扫描中途看到新的行。

### 为什么水印是一枚字而不是一张位图

若每个节点各有一个「已发布」位，读者判断边界就得扫描位图，既慢又难保证读到的是同一时刻的状态。压成一枚 `node_id_t` 后，一次加载就得到「0 到 watermark-1 全已发布」这个事实。代价是推进必须按序进行——这正是批次要等轮的原因。水印的单调性也让 `refresh()` 的语义很简单：它只会变大（或清空时归零），不会在两次加载之间来回跳。

### 水印与发放器的分工

水印回答“哪些已经可以读”，发放器回答“下一个 ID 给谁”。两者分开让「已发放未发布」这个区间可被观察：`close_()` 只在发放器等于水印时才能把它关成哨兵，也就是没有任何未发布批次时。`settled_()` 判断索引是否安静，条件是发放器是哨兵或已等于 `size()`。这些判据都只需要读两个整数，不需要遍历任何批次表。

### 内存序的角色

发布侧用 `memory_order_release`，读侧用 `memory_order_acquire`。这一对保证：读者一旦看到水印推进，就一定能看到该批次之前所有对邻居表、向量、范数列的写入。无变更认证的档位把读侧降成 `relaxed`，因为调用方自己保证了同步——那属于同步契约那一页的内容，但水印字段本身不变。

## 怎么实现的

### 第一步：读者取快照

`size()` 一次 acquire 加载返回水印。`search_typed` 把这条加载写成 `watermark_order_k`：并发档是 `acquire`，其他档是 `relaxed`；加载结果作为 `first_invisible_id` 传给 `search_below_`，整个游走都用这一个值，不重新读。`ram_cursor` 构造函数同样加载一次存进 `visible_count_`，`refresh()` 才更新。

### 第二步：游走只认水印以下的节点

`basic::snapshot_admission_t` 携带 `first_invisible_id`，`admits(node_id)` 判定 `node_id < first_invisible_id`；landmark 的采样范围 `[sampling_first, sampling_bound)` 也由它给出。于是游走无论从哪个种子出发、走多少跳，都不会跨过快照边界。查询期间别人发布的新节点不会中途冒进候选里——它们属于下一张切面。

### 第三步：键表查询用同一个边界

`chunked_multimap::any_of_` 用 `nodes_schedule_t::chunks_for(visible)` 决定探测多少个块，只探测覆盖水印以下节点的块。每个块内线性探测控制字节，按 acquire 加载状态；只有状态匹配探测标签、键相等且 `node < visible` 的槽才算命中。插入侧 `insert` 先 CAS 认领空槽、写键与节点、再 release 存标签。水印因此同时控制「探测范围」与「命中过滤」，读者不需要额外判断节点是否已发布。

### 第四步：写者在发布前完成一切

插入侧先 `wire_` 把向量、范数、邻居写好并解锁首槽，再在轮次到来时 `keyed_.publish(range)` 填键，最后 `publish_` 一次 release store 推水印。顺序不可颠倒：若先推水印再填键，读者会按水印走到一个节点却查不到它的键。发布是一次写入，所以读者永远看到整批或什么都不看到。

### 第五步：清空把水印整体归零

`forget_(visible)` 把水印存 0、清空键表、把发放器比较交换回 0、把邻居行填回哨兵、归还容量。水印一次归零而不是逐条删除，让清空对读者也是原子的：正在走的查询带着旧水印可能读到失效存储，靠调用方的 epoch 丢弃结果，而不是靠水印逐条通知。

### 第六步：加载复用同一个提交点

`load_plan_t::finish()` 在所有任务完成后先确认 `covered == rows`，再比较交换发放器到 `base + rows`，最后 `last_visible_id_.store(base + rows, release)`。加载与插入由此得到同一种可见性语义，读者不区分节点来自插入还是加载。

### 第七步：检查点靠水印判定一致性

`save_plan_t` 记录规划时的 `visible`、`allocated` 与契约。`finish()` 在并发档下复查：水印没变、发放器是哨兵或仍等于可见值、分配计数没变，三者都满足才接受快照；否则返回 `contended_k`。这里把水印当成“发布是否完成”的主要证据，配合另两个计数器判断有没有写入在途。

<figure class="wiki-viz" data-viz="usearch-watermark-sequence" data-kind="sequence-diagram" data-title="读者取快照与插入者推水印的交叉时序"></figure>

## 一次操作里数据怎么变

以初始水印 8、插入一批 `[8,11)` 为例：

| 步 | 写者 | 读者 | 水印 | 读者切面 |
|---|---|---|---|---|
| 0 | — | `size()` → 8 | 8 | 节点 0–7 |
| 1 | `claim(3)`、`dispense_` 拿 [8,11) | 游走按 8 采样，不碰 8–10 | 8 | 节点 0–7 |
| 2 | `wire_` 写 8、9、10 的向量与邻居 | 按键查 k8 → 未命中（键未填） | 8 | 节点 0–7 |
| 3 | `keyed_.publish([8,11))` 填键 | `size()` 仍 → 8 | 8 | 节点 0–7 |
| 4 | `publish_` store(11, release) | 旧的 `size()` 返回值仍是 8 | 11 | 读者自己的旧切面 |
| 5 | — | 新 `size()` → 11 | 11 | 节点 0–10，键可查、图可走 |

第 4 步之后读者若重新加载，才会看到新切面；已经拿到旧值的调用方继续用旧值，这正是“一次加载就是快照”的含义。

### 游走读到的一致切面

一个在第 0 步取到水印 8 的查询，即使第 4 步发布发生在它游走中途，也只会走 ID 小于 8 的节点。它不会看到 8–10，也不会因为键表里刚填了 k8 就把它纳入——键表查询也带着它自己的水印。`ram_cursor` 更严格：它把 8 存进 `visible_count_`，直到显式 `refresh()` 才更新。

进一步看，这种一致性来自「边界只前进」这一性质。水印在插入期只会从 8 涨到 11，不会先涨到 9 再涨到 10 再退回来；读者在第 0 步加载到的 8，是一个永远有效的旧切面——即使写者后来把水印推到 11，节点 0–7 在那之后仍然可读、仍然是那批数据。这与「读到一半被别人改动」的撕裂读有本质区别：后者需要读者加锁或重试，前者只需要读者珍惜自己那一次加载的结果。

### 键表探测区间的同步变化

在第 3 步 `keyed_.publish([8,11))` 之后、第 4 步水印推进之前，键表里其实已经填好了 k8、k9、k10 三个槽。但读者带着 `visible=8` 调 `any_of_` 时，`nodes_schedule_t::chunks_for(8)` 只覆盖节点 0–7 所在的块，11 号之前的槽即使存在也会被 `node < visible` 这道过滤挡掉。所以第 2 步的「按键查 k8 未命中」与第 3 步之后的「仍未命中」是同一个结果——键过早填好并不会造成可见性泄漏。水印推进后，下一次查询的 `chunks_for(11)` 才把这些块纳入探测范围，三键同时出现。

### 清空与加载的水印变化

清空把水印从 11 一次存 0：下一次 `size()` 返回 0，键表被清空，邻居行回到哨兵。加载 5 行则相反：`finish()` 把发放器从基址推到基址+5，再 store 水印到基址+5；下一次 `size()` 就包含这 5 行。两条路径都不逐条推进，读者看到的仍是整块变化。值得注意的是加载路径也先填键、再推水印，顺序与插入一致——这正是「所有发布共用同一个提交点」的具体含义，读者不需要知道数据来自哪条写路径。

## 关键取舍

**一次加载 vs 逐条可见。** 水印压成一枚原子字，读侧零锁、零重试；代价是发布必须按序，后到的批次要等前面的批次。若改成逐条可见，读侧就得处理“半批”这种状态，复杂度会扩散到每个入口。

**快照边界 vs 实时性。** 读者拿到的水印是某次加载时的值，不会自动更新。这让一次游走 sees 一个稳定切面，代价是查询期间新发布的节点对这次查询不可见。`ram_cursor` 用 `refresh()` 把“何时更新”交给调用方，而不是由库隐式决定。

**内存序强度 vs 认证责任。** 并发档用 acquire/release 保证配对，可靠但有原子开销；不可变/独占档降成 relaxed，把同步责任交给调用方。`watermark_order_k` 在源码里就是这一取舍的落点。

**水印推进 vs 内存回收。** 水印前进只表示“可读”，不表示“可释放”。删除与清空另走窗口纪律，否则正在用旧水印的读者会读到已回收内存。

## 边界与常见误解

**误解一：以为 `size()` 返回精确实时条数。** 它返回一次加载得到的水印快照。加载之后的新发布不会反映到已返回的值里——这不是误差，而是快照语义。

**误解二：以为水印以下的邻居表永不改变。** 不保证。`refine` 与反连仍可能改已发布节点的邻居表；水印保证节点存在，不保证邻居表静止。读侧靠首槽锁或调用方认证处理这一点。

**误解三：以为键表与水印各管各的。** 不是。键表的 `any_of_` 用同一个 `visible` 既决定探测多少个块，也过滤命中槽，所以按键可见与图可走天然对齐。

**误解四：以为 `refresh()` 会重置游标位置。** 只有游标原先停在上一个水印处（past-end）时才把它挪到新水印；否则 `current_` 不变，只是可见边界更新。

**误解五：以为水印前进等于内存可以回收。** 不是。旧水印的读者还在用它，`forget_` 明确要求调用方的 epoch 丢弃已读结果，不能就地释放。

**误解六：以为发放器与水印是同一个东西。** 发放器回答下一批 ID 从哪里开始，水印回答哪里以前已发布。两者的差就是「已发放未发布」区间，检查点据此判断是否 `contended_k`。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `include/usearch/dense/ram_index.hpp` | `size` / `last_visible_id_` | 一次 acquire 加载得到可见性边界 |
| `include/usearch/dense/ram_index.hpp` | `next_dispensed_id_` / `last_allocated_id_` | 三计数器不变式的另外两枚 |
| `include/usearch/dense/ram_index.hpp` | `ram_cursor` / `visible_count_` / `refresh` | 游标快照与显式刷新 |
| `include/usearch/dense/ram_index.hpp` | `plan_save` / `save_plan_t` | 用水印判定快照一致性 |
| `include/usearch/utilities/ram_tables.hpp` | `any_of_` / `insert` / `probe_tag_of` | 键表按水印探测与发布 |
| `include/usearch/basic/ram_index.hpp` | `snapshot_admission_t` | 游走的水印快照准入 |

## 参考

- [USearch 源码仓库](https://github.com/unum-cloud/usearch)：`dense/ram_index.hpp` 中 `size`、`last_visible_id_` 与 `ram_cursor` 的原始实现。
- [USearch 验证模型](https://github.com/unum-cloud/usearch/tree/main/verification)：`dense_ram_index_watermark/` 下的水印协议模型。
- [C++ 内存序参考](https://en.cppreference.com/w/cpp/atomic/memory_order)：release/acquire 配对的语义说明。
- [USearch README](https://github.com/unum-cloud/usearch/blob/main/README.md)：批量可见性与并发调用的官方描述。

## 与主核 / AI 的关系

主核用 MVCC 快照与事务状态表达「哪些行对当前读者可见」，对照这一页，五条工程启示：

1. **把可见性压成单一边界。** 一枚单调水印比一张逐行标志表更易读、更易验证。能用一个整数表达的一致性，就别用一张表。
2. **读侧一次加载即得切面。** 让所有读入口共用同一次加载的结果，避免跨结构的一致性协议。
3. **发布顺序即可见顺序。** 按序推进水印换来无洞前缀，代价是后来的批次要等；这个取舍要在设计阶段想清楚。
4. **可见不等于可回收。** 快照语义要求资源回收另走窗口，读侧持有的旧边界必须被尊重。
5. **一致性判据要可查询。** 水印与发放器的差值直接回答“有没有在途写入”，比维护一个额外的状态机更可靠。

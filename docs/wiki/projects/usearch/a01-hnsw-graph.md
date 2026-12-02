---
project: usearch
feature: hnsw-graph
title: 邻近图与批量事务插入
page_type: feature
schema_version: 1
refs:
  - path: include/usearch/dense/ram_index.hpp
    symbols: [ram_index, insert, dispense_, await_turn_, publish_, last_visible_id_, back_link_neighbors]
---
## 一句话职责

`ram_index` 用「先接线、后统一发布水印」的方式，把一批向量的图插入做成读者只能看到整批或看不到的原子事务。

## 机制是什么

源码注释把设计意图写得很直接：`dense_ram_index_concurrency` 一节说「Construction and traversal run simultaneously. Every node's neighbors hold that node's own lock in their leading slot, placing locks at the start of independent cache lines; the rest of the book-keeping is a handful of atomics.」——每个节点邻居表的第一个槽就是自己的锁，锁落在独立缓存行的起始处。

批处理的事务性来自同一节的下一段原话：「A batch publishes whole: one compare-exchange dispenses its rows' IDs as one range, and one watermark turn makes every row visible, so a reader sees all of a batch or none of it.」——一次 CAS 分配整段 ID，一次水印轮转让整批可见。插入与读遍历可以同时进行，但「读者看到整批或什么都看不到」。

这是经典的 HNSW 式可导航小世界图，但这里把它做成了**并发事务**：`size()` 返回的就是 `last_visible_id_` 这个原子加载的值（`std::memory_order_acquire`），它同时扮演已发布向量数与可见性水印两个角色。

## 怎么实现的

`insert(capacity_claim_t&& claim, keys_view_t keys, vectors_view_t new_vectors, node_ids_span_t assigned_ids, traversal_context_t& context, insert_config_t config = {})` 的函数体是整个机制的骨架：

```cpp
assert(claim.entries() == new_vectors.extent(0) && claim.entries() == keys.size() &&
       "A claim holds exactly its batch's rows and keys");
if (!claim) return status_code_t::success_k;
auto const [range, dispense_status] = dispense_(std::move(claim));
for (node_id_t const new_node_id : range) {
    std::size_t const row = new_node_id - range.first;
    if (report_assigned_ids) assigned_ids[row] = new_node_id;
    keyed_.assign(new_node_id, keys[row]);
    wire_(new_node_id, new_rows, row, context, config);
}
await_turn_(range);
keyed_.publish(range);
publish_(range);
```

五个关键点：

1. **批量断言**：claim、keys 与 vectors 三者数量必须相等，注释说「A claim holds exactly its batch's rows and keys」——这是「一个调用一个计数」的不变量。
2. **`dispense_` 一次分配整段 ID**：`range` 是一个连续区间，整批 ID 由一次比较交换发出，所以批内节点的 ID 是连续的。
3. **逐节点接线**：`wire_` 走一次 best-first 游走选邻居；`back_link_neighbors(new_node_id, selected, context)` 把新节点回填到被选中节点的邻居表里（第 5509 行、第 5718 行各调用一次）。
4. **`await_turn_(range)` 按序等待**：注释说「The turns run in dispensed order, so the publication gap is bounded by the batches in flight, and a small batch waits behind an earlier, larger batch's wiring before its turn.」——轮转按发放顺序，小批要等前面大批发完。
5. **键与节点一起发布**：注释说「every key its nodes ... the turn holder files the batch's keys right before moving the watermark, so the key map has one writer and no read-modify-write per key」——键表只有一个写者。`keyed_.publish(range)` 紧挨 `publish_(range)`，一个键在其节点可见时才能查到。

`dispense_` 若遇到被 `refine` 或 `load` 关闭的分配器会返回 `contended_k`——设计文档说「closing succeeds only once every dispensed ID is published」，从而不让加载/精修与接线并发。

## 关键取舍

**源码事实：** `include/usearch/dense/ram_index.hpp`（6849 行）在 `ram_index` 的类注释中写「A batch publishes whole: one compare-exchange dispenses its rows' IDs as one range, and one watermark turn makes every row visible」（第 62–63 行）；`size()` 用 `atomic_ref<node_id_t const>(last_visible_id_).load(std::memory_order_acquire)`（第 1225–1227 行）；`insert()`（第 1773–1793 行）依次 `dispense_` → `keyed_.assign` → `wire_` → `await_turn_` → `keyed_.publish` → `publish_`，并断言 claim/keys/vectors 数量一致（第 1775 行）。

**架构推论：** 「一次 CAS 发 ID + 一次水印发布」用**顺序一致性换取读者简单性**——读者只需一次 acquire 加载就得到整批可见性，不用逐行检查标志位。

**架构推论：** 「锁在邻居表首槽、独立缓存行」承认图更新是热点：把锁与数据放在同一条 cache line 的首槽，避免伪共享，但代价是邻居表固定少一列可用槽……源码明确说「the full fixed capacity, none lost to bookkeeping」（第 1233 行），锁复用哨兵值而不占槽。

**架构推论：** 「轮转按发放顺序」让发布延迟由在途批次数界定，代价是小批可能被前面大批阻塞——这是为了避免乱序发布造成空洞。

**架构推论：** 「关闭分配器挡住 refine/load」把并发控制从事后冲突检测前移到事前门禁，代价是精修/加载必须等所有在途批次发布完。

**而有一处主核明显更强：PostgreSQL 的批量导入有明确的事务边界与 WAL，`COPY` 失败可回滚整批；这里只保证「整批可见或不可见」，没有跨批次的撤销日志，接线中途失败并不会回滚已发出的 ID。**

对 agent 工程的启示：其一，**批量写入要有单一可见性水印**；其二，**读者快照用一次原子加载获取**；其三，**并发结构改写在事前设门禁**；其四，**键与值同批发布避免中间态**；其五，**失败路径的回滚要显式设计，别指望「原子发布」等于「原子提交」**。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `include/usearch/dense/ram_index.hpp` | `ram_index` | RAM 邻近图索引模板类 |
| `include/usearch/dense/ram_index.hpp` | `insert` | 批量图插入（dispense→wire→publish） |
| `include/usearch/dense/ram_index.hpp` | `dispense_` / `await_turn_` / `publish_` | 一次 CAS 发 ID、按序等轮、发布水印 |
| `include/usearch/dense/ram_index.hpp` | `last_visible_id_` | 已发布向量数与可见性水印 |
| `include/usearch/dense/ram_index.hpp` | `back_link_neighbors` | 新节点回填选中节点的邻居表 |

## 参考

- [USearch 源码仓库](https://github.com/unum-cloud/usearch)
- [USearch dense RAM 索引实现](https://github.com/unum-cloud/usearch/blob/main/include/usearch/dense/ram_index.hpp)
- [HNSW 论文：Efficient and robust approximate nearest neighbor search](https://arxiv.org/abs/1603.09320)
- [PostgreSQL COPY 命令文档](https://www.postgresql.org/docs/current/sql-copy.html)

## 与主核 / AI 的关系

`ram_index` 的批量事务插入，与主核（`engine/db/`，PostgreSQL 风格多模态数据库内核）在「**一批写入如何对并发读者呈现为不可分割**」这个问题上同构。

**「一次水印发布整批」在主核里有精确对应：MVCC 的 `xmin`/`xmax` 与提交快照。** 主核用事务提交把一行的多个字段变更一次性可见，`pg_stat_activity` 也能看到在途事务；`ram_index` 用 `last_visible_id_` 一个原子量实现同等级的「整批可见」。**差别在于主核有 `pg_locks` 可查询锁等待，而这里的轮转顺序对读者不透明。**

**「关闭分配器挡住 refine/load」对应主核的 `VACUUM FULL` 与 `ACCESS EXCLUSIVE` 锁**——重写期间拒绝并发写入；`ram_index` 用 dispenser 关闭实现同等排他。

**「锁在邻居表首槽」对应主核 buffer pool 的页级 latch**——都是把同步原语贴在数据旁的最小临界区设计。

**「键与节点同批发布」对应主核的索引与堆同步维护（`pg_index.indisvalid`）**——索引项只有在元组可见后才算有效。

对 agent 工程最直接的五条启示：其一，**批量写入用单一可见性水印**（避免读者看到半批）；其二，**读者快照用一次原子加载获取**（降低同步成本）；其三，**并发改写前设门禁**（refine/load 前关 dispenser）；其四，**键与值同批发布**（消除中间态）；其五，**区分「可见原子性」与「提交持久性」**——失败回滚要显式设计。

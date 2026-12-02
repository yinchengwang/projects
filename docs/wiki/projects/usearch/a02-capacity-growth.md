---
project: usearch
feature: capacity-growth
title: 容量增长与配置结构
page_type: feature
schema_version: 1
refs:
  - path: include/usearch/dense/ram_index.hpp
    symbols: [keyed_nodes, reserve, non_zero_expansion_factor]
  - path: include/usearch/dense/types.hpp
    symbols: [geometry_t, insert_config_t, search_config_t, refine_config_t, reshard_config_t]
---
## 一句话职责

把维度、连通度、扩展因子、内存上限等配置收敛成固定几何，并用 2^10~2^23 的幂次分块增长承载容量预留。

## 机制是什么

`geometry_t` 只有两个字段：`dimensions` 与 `connectivity`，注释说「Vector dimensions and neighbor slots per node, fixed when a dense index is constructed」——构造后不可变。所有调优旋钮都单独成结构：

- `insert_config_t` 只有一个 `expansion_factor`，注释「zeros mean 'derive from connectivity'」，默认「twice the connectivity」；
- `search_config_t` 含 `expansion_factor`、`synchronization`、`traversal`、`cache_bytes` 四个字段，注释说 `immutable_k`「or stronger - drops every atomic in the traversal when the caller certifies no concurrent mutators」；
- `refine_config_t` 增加 `memory_limit` 与 `cache_bytes`，`reshard_config_t` 再包一层 `refine` 并加 `shard_capacity`、`seed`。

增长策略写在 `ram_index` 类注释的 `dense_ram_index_malloc` 一节：「Chunks grow through power-of-two sizes up to 2^23-row slabs, amortizing allocations between insertions instead of re-padding one huge matrix.」类内 `using chunk_schedule_t = chunk_schedule<10, 23>;` 正是这条策略的编码：首块 2^10=1024 行，最大 2^23=8388608 行。

## 怎么实现的

`reserve(reserve_capacity_t config)` 的关键点：

```cpp
atomic_ref<std::size_t>(ceiling_nodes_).store_min(config.ceiling, std::memory_order_relaxed);
while (true) {
    std::size_t const total_nodes = capacity();
    if (total_nodes >= config.capacity) return {total_nodes, status_code_t::success_k};
    std::size_t const claimed_entries = atomic_ref<node_id_t>(last_allocated_id_).load(std::memory_order_acquire);
    std::size_t const claim_rows = config.capacity - claimed_entries;
    auto const [first_row, status] = claim_capacity(claim_rows);
    if (failed(status)) return {capacity(), status};
    release_capacity(claim_rows);
}
```

注释解释为什么从「已认领行数」而非「差额」算：`a deficit that fits in the free rows is granted without a growth and released, forever. Only a claim crossing the free rows elects a grower`。也就是说预留是一次「借还」——先占住未来 ID 区间触发一次增长，再归还，这样后续插入不再需要分配。并发预留用 `store_min` 取最低 ceiling。

`non_zero_expansion_factor(config)` 是统一默认值入口：`config.expansion_factor ? config.expansion_factor : default_expansion_factor(connectivity())`，让 insert/search/refine 的零值都归一到 2×connectivity。

`keyed_nodes<key_t, node_id_t, chunk_schedule_t, max_node_count_k, ...>` 把每个节点的键放在向量旁的列里，`max_node_count_k = (1<<32) - 2`——全 1 是哨兵，最后一块留两行永不认领，保证关闭的 dispenser 可表示。

## 关键取舍

**源码事实：** `include/usearch/dense/types.hpp`（756 行）第 177–182 行 `struct geometry_t { dimensions; connectivity; }`；第 188–192 行 `insert_config_t` 只有 `expansion_factor`；第 247–265 行 `search_config_t` 四字段并附「a reader contract ... drops every atomic」；`include/usearch/dense/ram_index.hpp` 第 1169 行 `using chunk_schedule_t = chunk_schedule<10, 23>;`，第 1177 行 `max_node_count_k = (u64_t(1) << 32) - 2u`；第 1453–1471 行 `reserve()` 用 `store_min` 与 claim/release 触发增长。

**架构推论：** 「几何构造时固定」让行跨度、邻居槽数成为编译期/构造期常量，热路径无需查配置；代价是不能原地改维度或连通度，必须新建索引。

**架构推论：** 「零值表示默认」让所有 `*_config_t` 可 `= {}` 直接传，但把默认值知识散落在 `non_zero_expansion_factor` 等辅助函数里，调用方看不出实际值。

**架构推论：** 「预留靠 claim/release 借还」用现有增长协议复用并发控制，避免单独实现预留锁；代价是预留语义只是 hint，不保证后续零分配。

**架构推论：** 「2^23 行上限 + 32 位 ID 哨兵」把索引规模上界写死在类型层，换取节点 ID 只需 32 位、邻居表紧凑。

**而有一处主核明显更强：PostgreSQL 的表空间与 `ALTER TABLE ... SET (fillfactor=...)` 允许在线调存储参数，`pg_settings.source` 还能追溯每个参数的来源；这里的配置一旦构造就冻结，无法查询「当前生效值来自默认还是显式传入」。**

对 agent 工程的启示：其一，**配置收敛成独立小结构，零值代表默认**；其二，**核心几何构造时冻结，热路径零查表**；其三，**规模上界写进类型，换取紧凑 ID**；其四，**预留复用既有增长协议**；其五，**要能追溯配置来源，别让默认值不可见**。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `include/usearch/dense/types.hpp` | `geometry_t` | 维度与邻居槽数，构造时固定 |
| `include/usearch/dense/types.hpp` | `insert_config_t` / `search_config_t` | 插入/搜索调优旋钮 |
| `include/usearch/dense/types.hpp` | `refine_config_t` / `reshard_config_t` | 精修/重分片配置 |
| `include/usearch/dense/ram_index.hpp` | `keyed_nodes` | 键-节点双列映射 |
| `include/usearch/dense/ram_index.hpp` | `reserve` | 通过 claim/release 触发增长 |
| `include/usearch/dense/ram_index.hpp` | `non_zero_expansion_factor` | 零值归一到 2×连通度 |

## 参考

- [USearch dense types.hpp](https://github.com/unum-cloud/usearch/blob/main/include/usearch/dense/types.hpp)
- [USearch dense ram_index.hpp](https://github.com/unum-cloud/usearch/blob/main/include/usearch/dense/ram_index.hpp)
- [PostgreSQL pg_settings 视图文档](https://www.postgresql.org/docs/current/view-pg-settings.html)

## 与主核 / AI 的关系

`geometry_t` 与配置结构，与主核（多模态数据库内核）在「**哪些参数构造时冻结、哪些运行时可调、来源能否追溯**」这个问题上形成对照。

**「构造时冻结的几何」对应主核的 `pg_attribute` / `pg_class` 目录定义**——列类型与表结构一旦建立，修改需要 DDL；`ram_index` 改维度/连通度则需要重建索引。两者都把不变的部分变成常量以优化热路径。

**「零值代表默认」对应主核 `pg_settings.boot_val` 与 `reset_val` 的关系**——未显式设置时用内置默认，但 PG 用 `pg_settings.source` 区分默认是 `default`、`config file` 还是 `command line`，`ram_index` 没有等价的可查询来源。

**「2^32 上界」对应主核 `pg_locks` 对锁对象的 OID 编号空间**——都是把标识宽度固定以换取元数据紧凑。

**「预留是 hint」对应主核 `ALTER TABLE ... SET (fillfactor=...)`**——设定目标而非硬保证，真正空间行为取决于后续写入。

对 agent 工程的五条启示：其一，**配置分组、零值默认**；其二，**几何冻结、热路径零查表**；其三，**把上界写进类型**；其四，**预留复用现有协议**；其五，**提供配置来源查询**（对应 `pg_settings.source`），不要让用户猜默认值。

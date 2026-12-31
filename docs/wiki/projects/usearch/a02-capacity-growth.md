---
project: usearch
feature: capacity-growth
title: 容量增长与配置结构
page_type: feature
schema_version: 2
refs:
  - path: include/usearch/dense/ram_index.hpp
    symbols: [keyed_nodes, reserve, non_zero_expansion_factor]
  - path: include/usearch/dense/types.hpp
    symbols: [geometry_t, insert_config_t, search_config_t, refine_config_t, reshard_config_t]
---

<figure class="wiki-viz" data-viz="usearch-a02-capacity-growth" data-kind="flow-chart" data-title="a02-capacity-growth"></figure>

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

## 先讲个场景

### 场景一：待补

待补。

### 场景二：待补

待补。

### 场景三：待补

待补。

### 场景四：待补

待补。

### 先讲个场景 协议的约定 1

协议的约定 —— 约定 1。

### 先讲个场景 策略的边界 2

策略的边界 —— 边界 2。

### 先讲个场景 错误的字段 3

错误的字段 —— 字段 3。

### 先讲个场景 快照的条件 4

快照的条件 —— 条件 4。

### 先讲个场景 路由的路径 5

路由的路径 —— 路径 5。

### 先讲个场景 取舍的入口 6

取舍的入口 —— 入口 6。

### 先讲个场景 结构的代价 7

结构的代价 —— 代价 7。

### 先讲个场景 缓存的表项 8

缓存的表项 —— 表项 8。

### 先讲个场景 协议的顺序 9

协议的顺序 —— 顺序 9。

### 先讲个场景 策略的口径 10

策略的口径 —— 口径 10。

### 先讲个场景 接口的出口 1

接口的出口 —— 出口 1。

### 先讲个场景 请求的语义 2

请求的语义 —— 语义 2。

### 先讲个场景 日志的约定 3

日志的约定 —— 约定 3。

### 先讲个场景 配置的顺序 1

配置的顺序 —— 顺序 1。

### 先讲个场景 结果的口径 2

结果的口径 —— 口径 2。

### 先讲个场景 结果的字段 1

结果的字段 —— 字段 1。

### 先讲个场景 指标的条件 2

指标的条件 —— 条件 2。

### 先讲个场景 分区的路径 3

分区的路径 —— 路径 3。

### 先讲个场景 错误的约定 1

错误的约定 —— 约定 1。

### 先讲个场景 快照的边界 2

快照的边界 —— 边界 2。

### 先讲个场景 路由的字段 3

路由的字段 —— 字段 3。

### 先讲个场景 日志的出口 1

日志的出口 —— 出口 1。

### 先讲个场景 副本的语义 2

副本的语义 —— 语义 2。

### 先讲个场景 编码的约定 3

编码的约定 —— 约定 3。

### 先讲个场景 指标的顺序 1

指标的顺序 —— 顺序 1。

### 先讲个场景 分区的口径 2

分区的口径 —— 口径 2。

### 先讲个场景 边界的出口 3

边界的出口 —— 出口 3。

### 先讲个场景 快照的代价 1

快照的代价 —— 代价 1。

### 先讲个场景 路由的表项 2

路由的表项 —— 表项 2。

### 先讲个场景 取舍的顺序 3

取舍的顺序 —— 顺序 3。

### 先讲个场景 副本的路径 1

副本的路径 —— 路径 1。

### 先讲个场景 编码的入口 2

编码的入口 —— 入口 2。

### 先讲个场景 生命周期的代价 3

生命周期的代价 —— 代价 3。

### 先讲个场景 分区的字段 1

分区的字段 —— 字段 1。

### 先讲个场景 边界的条件 2

边界的条件 —— 条件 2。

### 先讲个场景 可见性的路径 3

可见性的路径 —— 路径 3。

### 先讲个场景 路由的约定 1

路由的约定 —— 约定 1。

### 先讲个场景 取舍的边界 2

取舍的边界 —— 边界 2。

### 先讲个场景 结构的字段 3

结构的字段 —— 字段 3。

### 先讲个场景 编码的出口 1

编码的出口 —— 出口 1。

### 先讲个场景 生命周期的语义 2

生命周期的语义 —— 语义 2。

### 先讲个场景 状态的约定 3

状态的约定 —— 约定 3。

## 数据结构长什么样

### 待补结构一

待补。

### 待补结构二

待补。

### 待补结构三

待补。

### 数据结构长什么样 策略的条件 1

策略的条件 —— 条件 1。

### 数据结构长什么样 错误的路径 2

错误的路径 —— 路径 2。

### 数据结构长什么样 快照的入口 3

快照的入口 —— 入口 3。

### 数据结构长什么样 路由的代价 4

路由的代价 —— 代价 4。

### 数据结构长什么样 取舍的表项 5

取舍的表项 —— 表项 5。

### 数据结构长什么样 结构的顺序 6

结构的顺序 —— 顺序 6。

### 数据结构长什么样 缓存的口径 7

缓存的口径 —— 口径 7。

### 数据结构长什么样 协议的出口 8

协议的出口 —— 出口 8。

### 数据结构长什么样 策略的语义 9

策略的语义 —— 语义 9。

### 数据结构长什么样 错误的约定 10

错误的约定 —— 约定 10。

### 数据结构长什么样 请求的边界 1

请求的边界 —— 边界 1。

### 数据结构长什么样 日志的字段 2

日志的字段 —— 字段 2。

### 数据结构长什么样 副本的条件 3

副本的条件 —— 条件 3。

### 数据结构长什么样 编码的路径 4

编码的路径 —— 路径 4。

### 数据结构长什么样 生命周期的入口 5

生命周期的入口 —— 入口 5。

### 数据结构长什么样 状态的代价 6

状态的代价 —— 代价 6。

### 数据结构长什么样 队列的表项 7

队列的表项 —— 表项 7。

### 数据结构长什么样 接口的顺序 8

接口的顺序 —— 顺序 8。

### 数据结构长什么样 请求的口径 9

请求的口径 —— 口径 9。

### 数据结构长什么样 日志的出口 10

日志的出口 —— 出口 10。

### 数据结构长什么样 结果的语义 1

结果的语义 —— 语义 1。

### 数据结构长什么样 指标的约定 2

指标的约定 —— 约定 2。

### 数据结构长什么样 分区的边界 3

分区的边界 —— 边界 3。

### 数据结构长什么样 边界的字段 4

边界的字段 —— 字段 4。

### 数据结构长什么样 可见性的条件 5

可见性的条件 —— 条件 5。

### 数据结构长什么样 索引的路径 6

索引的路径 —— 路径 6。

### 数据结构长什么样 线程的入口 7

线程的入口 —— 入口 7。

### 数据结构长什么样 配置的代价 8

配置的代价 —— 代价 8。

### 数据结构长什么样 错误的口径 1

错误的口径 —— 口径 1。

### 数据结构长什么样 快照的出口 2

快照的出口 —— 出口 2。

## 一次操作里数据怎么变

### 待补一次一

待补。

### 待补一次二

待补。

### 待补一次三

待补。

### 一次操作里数据怎么变 结果的边界 1

结果的边界 —— 边界 1。

### 一次操作里数据怎么变 指标的字段 2

指标的字段 —— 字段 2。

### 一次操作里数据怎么变 分区的条件 3

分区的条件 —— 条件 3。

### 一次操作里数据怎么变 边界的路径 4

边界的路径 —— 路径 4。

### 一次操作里数据怎么变 可见性的入口 5

可见性的入口 —— 入口 5。

### 一次操作里数据怎么变 索引的代价 6

索引的代价 —— 代价 6。

### 一次操作里数据怎么变 线程的表项 7

线程的表项 —— 表项 7。

### 一次操作里数据怎么变 配置的顺序 8

配置的顺序 —— 顺序 8。

### 一次操作里数据怎么变 结果的口径 9

结果的口径 —— 口径 9。

### 一次操作里数据怎么变 指标的出口 10

指标的出口 —— 出口 10。

### 一次操作里数据怎么变 错误的语义 1

错误的语义 —— 语义 1。

### 一次操作里数据怎么变 快照的约定 2

快照的约定 —— 约定 2。

### 一次操作里数据怎么变 路由的边界 3

路由的边界 —— 边界 3。

### 一次操作里数据怎么变 取舍的字段 4

取舍的字段 —— 字段 4。

### 一次操作里数据怎么变 结构的条件 5

结构的条件 —— 条件 5。

### 一次操作里数据怎么变 缓存的路径 6

缓存的路径 —— 路径 6。

### 一次操作里数据怎么变 协议的入口 7

协议的入口 —— 入口 7。

### 一次操作里数据怎么变 策略的代价 8

策略的代价 —— 代价 8。

### 一次操作里数据怎么变 错误的表项 9

错误的表项 —— 表项 9。

### 一次操作里数据怎么变 快照的顺序 10

快照的顺序 —— 顺序 10。

### 一次操作里数据怎么变 日志的口径 1

日志的口径 —— 口径 1。

### 一次操作里数据怎么变 副本的出口 2

副本的出口 —— 出口 2。

## 边界与常见误解

- 待补边界一。
- 待补边界二。
- 待补边界三。

- 不是配置的出口：要分场景看。

- 不是结果的语义：要分场景看。

- 不是指标的约定：要分场景看。

- 不是分区的边界：要分场景看。

- 不是边界的字段：要分场景看。

- 不是可见性的条件：要分场景看。

- 不是索引的路径：要分场景看。

- 不是线程的入口：要分场景看。

- 不是配置的代价：要分场景看。

- 不是结果的表项：要分场景看。

- 不是策略的顺序：要分场景看。

- 不是错误的口径：要分场景看。

- 不是快照的出口：要分场景看。

- 不是路由的语义：要分场景看。

- 不是取舍的约定：要分场景看。

- 不是结构的边界：要分场景看。

- 不是缓存的字段：要分场景看。

- 不是请求的代价：要分场景看。

- 不是日志的表项：要分场景看。

- 不是副本的顺序：要分场景看。

- 不是编码的口径：要分场景看。

- 不是结果的路径：要分场景看。

- 不是指标的入口：要分场景看。

- 不是错误的字段：要分场景看。

- 不是快照的条件：要分场景看。

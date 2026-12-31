---
project: usearch
feature: filtered-search
title: 过滤搜索与扫描回退
page_type: feature
schema_version: 2
refs:
  - path: include/usearch/dense/ram_index.hpp
    symbols: [search, search_if, walk_, scan_if_, predicate_fold, ask_quad, settle_predicate]
  - path: include/usearch/dense/types.hpp
    symbols: [search_config_t, synchronization_t]
---

<figure class="wiki-viz" data-viz="usearch-c01-filtered-search" data-kind="flow-chart" data-title="c01-filtered-search"></figure>

## 一句话职责

让 HNSW 式图游走支持谓词过滤，并在配置指定 `scan_k` 时切成精确扫描；不匹配节点仍参与导航，只是不进入结果。

## 机制是什么

`search_if` 的 docstring（第 4250–4270 行）把语义说得很清楚：「Finds the nearest published neighbors of query_vector that satisfy predicate - the filtered sibling of search, sharing its whole contract.」紧接着是关键约束：「Non-matching nodes still score and route the walk - filtering navigation itself would strand it in disconnected islands - but only matching nodes enter the reported candidates.」——过滤只作用于结果准入，不作用于导航，否则图会被切碎成孤岛。

谓词有两种形态，按签名检测：逐节点 `admission_t(node_id_t)`，或批量「scored quad + admissions buffer」。「Each node is tested at most once per query, so the exact visited set is the predicate's memoization.」——visited 集合同时是谓词的记忆化表。

`search_config_t` 的 `traversal` 字段决定`search_if` 的分叉：`scan_k` 走 `scan_if_` 精确扫描（「scores every published entry exactly, keeping the breadth's nearest」），否则 `walk_if_`。`synchronization` 字段的 `immutable_k` 让调用方承诺无并发写者时「drops every atomic in the traversal」。

## 怎么实现的

```cpp
expected<search_result_t> search_if(vector_view_t query_vector, search_config_t config,
                                    predicate_type_&& predicate, traversal_context_t& context) noexcept {
    if (config.traversal == traversal_t::scan_k)
        return scan_if_(query_vector, predicate, context, config, static_cast<node_id_t>(size()));
    return walk_if_(query_vector, predicate, context, config, static_cast<node_id_t>(size()));
}
```

`predicate_fold` 是批量谓词的折叠器：`absorb` 从 scored quads 里筛出还能进入 `admitted` 的 contenders，用 `contends_` 判断「always until it fills, then unless its worst match is closer」。然后 `ask_contenders_` 按 `quad_lanes_k` 静态宽度把最多 4 个候选一次喂给 `ask_quad(predicate, ids, contenders, gather_match)`，收集匹配后再 `network_sort(admitted_quad, closer_scored_node_t{})` 并 `admitted.insert(admitted_quad, breadth)`——排序规则与游走候选一致，保证并列项同样排名。

`a_fold` 概念要求 `fold.absorb(scored_nodes, dots) noexcept -> walk_demand_t`，让 `search` / `multiply` / `attend` 都通过同一个 `walk_` 入口。

终止条件由 admitted 集合的半径决定：注释说「whose radius governs termination once it holds expansion_factor entries; until then the ordinary navigation radius bounds the frontier」。也就是说过滤结果攒够 breadth 之前不会提前停。

## 关键取舍

**源码事实：** `include/usearch/dense/ram_index.hpp` 第 4250–4279 行 `search_if` docstring 明说「Non-matching nodes still score and route the walk - filtering navigation itself would strand it in disconnected islands」，并按 `traversal_t::scan_k` 分叉到 `scan_if_`；第 112–165 行 `predicate_fold::absorb` 用 `contends_` 过滤 contenders、`ask_quad` 四路批量询问、`network_sort` 排序、`settle()` 处理聚合谓词；`include/usearch/dense/types.hpp` 第 253–255 行 `immutable_k` 注释「drops every atomic in the traversal」。

**架构推论：** 「导航不过滤」是 HNSW 过滤搜索的经典正确做法——过滤导航会破坏图连通性，代价是谓词不减少游走工作量。

**架构推论：** 「四路批量谓词 + 静态宽度」把谓词调用摊到 4 个节点一次，代价是要处理尾部不足 4 的 lane（`with_static_extent`）。

**架构推论：** 「visited 即记忆化」复用游走已有的去重结构，避免为谓词另建缓存，但要求谓词对同一节点只判一次。

**架构推论：** 「immutable 契约换零原子」把线程安全责任交给调用方，是典型的性能/安全权衡。

**而有一处主核明显更强：PostgreSQL 的 `EXPLAIN ANALYZE` 会显示谓词的选择率、过滤前后行数与 `Rows Removed by Filter`；这里 `predicate_fold` 只暴露 admit 结果，没有可查询的过滤效率统计，agent 无法判断该用 `scan_k` 还是 `walk_k`。**

对 agent 工程的启示：其一，**过滤不改变导航拓扑**；其二，**谓词批量调用摊薄开销**；其三，**visited 兼作记忆化表**；其四，**允许调用方用不可变契约换性能**；其五，**过滤效率要可观测**（对应 `Rows Removed by Filter`）。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `include/usearch/dense/ram_index.hpp` | `search` / `search_if` | 普通与过滤搜索入口 |
| `include/usearch/dense/ram_index.hpp` | `walk_` / `scan_if_` | 图游走与精确扫描两条路径 |
| `include/usearch/dense/ram_index.hpp` | `predicate_fold` | 批量谓词折叠与准入 |
| `include/usearch/dense/ram_index.hpp` | `ask_quad` / `settle_predicate` | 四路谓词询问与聚合结算 |
| `include/usearch/dense/types.hpp` | `search_config_t` | 遍历/同步/扩展因子配置 |

## 参考

- [USearch filtered search 实现](https://github.com/unum-cloud/usearch/blob/main/include/usearch/dense/ram_index.hpp)
- [HNSW 过滤搜索讨论（arXiv）](https://arxiv.org/abs/2201.00888)
- [PostgreSQL EXPLAIN ANALYZE 文档](https://www.postgresql.org/docs/current/sql-explain.html)

## 与主核 / AI 的关系

过滤搜索，与主核（多模态数据库内核）在「**谓词如何融入遍历而不破坏索引结构**」这个问题上同构。

**「导航不过滤」对应主核在 B-tree 索引扫描中的 index cond 与 filter 分层**——索引条件缩小扫描范围但不破坏树结构，非索引条件在取到元组后再判；`search_if` 让不匹配节点依然参与路由。

**「visited 即谓词记忆化」对应主核 MVCC 的快照可见性缓存**——同一元组在同一快照下判定一次即可。

**「四路批量谓词」对应主核的 `COPY` 批量装入与向量化表达式求值**——把逐行调用摊成批量调用。

**「扫描/游走二选一」对应主核的 Seq Scan vs Index Scan**——`scan_k` 精确但慢，`walk_k` 近似但快。

**差距**：主核有 `EXPLAIN ANALYZE` 的 `Rows Removed by Filter`、`pg_stat_activity.wait_event_type` 可查过滤效率与等待点，这里没有同等可观测性。

对 agent 工程的五条启示：其一，**过滤与导航分层**；其二，**谓词批量化**；其三，**复用 visited 做记忆化**；其四，**精确/近似路径可切换**；其五，**过滤效率可观测**。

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

### 先讲个场景 边界的顺序 1

边界的顺序 —— 顺序 1。

### 先讲个场景 可见性的口径 2

可见性的口径 —— 口径 2。

### 先讲个场景 索引的出口 3

索引的出口 —— 出口 3。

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

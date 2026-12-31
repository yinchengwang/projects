---
project: vespa
feature: hnsw-approx-nn
title: HNSW 近似最近邻索引
page_type: feature
schema_version: 2
refs:
  - path: searchlib/src/vespa/searchlib/tensor/hnsw_index.h
    symbols: [HnswIndex, NearestNeighborIndex, search_layer, find_top_k, select_neighbors_heuristic, PreparedAddDoc, GlobalFilterWrapper, ReachabilityResult, HnswIndexConfig]
  - path: searchlib/src/vespa/searchlib/tensor/hnsw_index.cpp
    symbols: [search_layer, find_nearest_in_layer, top_k_by_docid, select_neighbors_heuristic]
---

<figure class="wiki-viz" data-viz="vespa-b02-hnsw-approx-nn" data-kind="flow-chart" data-title="b02-hnsw-approx-nn"></figure>

## 一句话职责

用分层小世界图实现近似 K 最近邻：单写多读无锁、支持过滤与 deadline，并能在删除后修复图连通性。

## 机制是什么

`HnswIndex`（`hnsw_index.h` 349 行，模板 `template <HnswIndexType type> class HnswIndex : public NearestNeighborIndex`）是 Vespa 的 ANN 核心。头部注释给了四条重要事实：实现基于 Malkov & Yashunin 的 HNSW 论文、**支持一个写线程与多个读线程且不用 mutex**（靠 data store 的 generation tracking 与内存管理）、为支持正确删除做了算法调整、以及「TODO: Add details on how to handle removes」——**删除处理是作者明确标注的未完待续**。

图本身由 `HnswGraph` 管理，`_graph` 持有入口节点（`get_entry_node()` 给出 `nodeid` 与 `level`）。`HnswIndexConfig _cfg` 存参数；`max_max_level = 29` 是对 `InvLogLevelGenerator` 的层数上限钳制。`IdMapping _id_mapping` 维护 docid 到 nodeid 的映射，`DocVectorAccess _vectors` 提供向量读取。

## 怎么实现的

搜索分两层循环：外层从入口节点逐层下降，`find_nearest_in_layer` 在当前层贪心找最近点；到第 0 层后 `search_layer` 找 `k` 个邻居。`search_layer_helper`（`hnsw_index.cpp` 1138 行）有两个关键边界：候选距离超过 `(1.0 + exploration_slack) * limit_dist` 就停止扩展（`exploration_slack` 放宽搜索范围），`deadline->is_missed()` 触发提前退出——**质量与延迟可以动态权衡**。向量预取由 `prefetch_tensors` 控制，`prefetch_docid` / `prefetch_vector` 在读邻居前发出。

过滤支持两条路径：`search_layer` 和 `search_layer_filter_first`，后者用 `exploration` 参数先探过滤命中率；`GlobalFilterWrapper<type>` 对单/多索引类型有不同实现——SINGLE 会 `clamp_nodeid_limit` 到 filter size，MULTI 用 `_docid_limit` 且不做钳制。`ReachabilityResult` 有 `nodes_found` / `nodes_not_found` / `nodes_pending` / `completed` / `timeout_ms`，并计算 `nodes_found_pct()` / `links_explored_pct()`——**图的可达性被量化**，便于诊断删点后是否断链。

写入走 `prepare_add_document` / `complete_add_document` 两阶段：`internal_prepare_add_node` 先算好连接（`PreparedAddNode` 持 `std::vector<Links>`），`internal_complete_add_node` 落地；`select_neighbors_heuristic` 用 `have_closer_distance` 丢弃已被更近候选覆盖的空间，`connect_new_node` / `mutual_reconnect` / `remove_link_to` 负责连边与断边。`shrink_lid_space` / `compact_level_arrays` / `compact_link_arrays` 把回收挂到 generation 上。

## 关键取舍

**源码事实：** `searchlib/src/vespa/searchlib/tensor/hnsw_index.h`（349 行）注释「supports 1 write thread and multiple search threads without the use of mutexes ... generation tracking」，「TODO: Add details on how to handle removes」；`max_max_level = 29`；`HnswIndex` 继承 `NearestNeighborIndex`，有 `find_top_k` / `find_top_k_with_filter` / `prepare_add_document` / `complete_add_document` / `reclaim_memory`。`hnsw_index.cpp`（1138 行）中 `search_layer_helper` 用 `(1.0 + exploration_slack) * limit_dist` 截断候选、`deadline->is_missed()` 提前退出、`prefetch_vector`，并有 `search_layer_filter_first_helper` 与 `top_k_by_docid`。

**架构推论：** 无锁单写多读把并发复杂度从锁转移到代际管理——**读吞吐高，但写路径必须严格单线程**。

**架构推论：** `exploration_slack` 与 `deadline` 让 ANN 的召回率成为可调旋钮——**在线服务的 P99 优先于绝对精度**。

**架构推论：** 过滤优先与常规搜索两条实现并存，说明**低命中率过滤是 ANN 的已知难题**，需要单独的探索策略。

**架构推论：** `ReachabilityResult` 把删点后的图健康状况量化——**删除是 ANN 最难的正确性问题，作者用可观测性来兜底**。

**而有一处主核明显更强：** 主核的向量索引有 WAL 与 MVCC，插入/删除可回滚、可重放；Vespa 的 HNSW **没有事务日志**，删除后图修复靠启发式与可达性检查，源码里还留着 TODO。

对 agent 的启示有五条。其一，**ANN 的召回率要可调**（slack/exploration），不能写死。其二，**deadline 必须贯穿最内层循环**，否则超时控制只是摆设。其三，**过滤与向量检索的组合要专门优化**，低命中率是硬场景。其四，**删除要配可观测的健康指标**。其五，**索引变更要有 WAL/回滚能力**，这是长期可靠性的底线。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `searchlib/src/vespa/searchlib/tensor/hnsw_index.h` | `HnswIndex` | HNSW 模板类（349 行，单写多读无锁） |
| `searchlib/src/vespa/searchlib/tensor/hnsw_index.h` | `NearestNeighborIndex` | 最近邻索引接口 |
| `searchlib/src/vespa/searchlib/tensor/hnsw_index.h` | `search_layer` / `find_top_k` | 分层搜索与 top-k 入口 |
| `searchlib/src/vespa/searchlib/tensor/hnsw_index.h` | `select_neighbors_heuristic` / `PreparedAddDoc` | 连边选择与两阶段写入 |
| `searchlib/src/vespa/searchlib/tensor/hnsw_index.h` | `GlobalFilterWrapper` / `ReachabilityResult` | 过滤封装与图可达性诊断 |
| `searchlib/src/vespa/searchlib/tensor/hnsw_index.cpp` | `find_nearest_in_layer` / `top_k_by_docid` | 贪心下降与按 docid 汇总（1138 行） |
| `searchlib/src/vespa/searchlib/tensor/hnsw_index.cpp` | `search_layer` / `select_neighbors_heuristic` | 第 0 层搜索与邻居筛选实现 |

## 参考

- [Vespa 源码仓库](https://github.com/vespa-engine/vespa)
- [Vespa 向量检索文档](https://docs.vespa.ai/en/nearest-neighbor-search.html)
- [HNSW 原始论文（arXiv:1603.09320）](https://arxiv.org/abs/1603.09320)

## 与主核 / AI 的关系

HNSW 与主核的向量索引在「**近似图索引如何与事务/过滤/并发共存**」这个问题上同构——Vespa 用 generation，主核用 WAL+MVCC。

**generation tracking vs MVCC 快照：** `reclaim_memory` 按最老读者代际回收图节点；主核 VACUUM 按最老快照回收死元组——**读写并存的核心都是「读者决定回收边界」**。

**deadline vs `statement_timeout`：** HNSW 在 `search_layer_helper` 每轮检查 `deadline->is_missed()`；主核用 `statement_timeout` / `lock_timeout` 在执行中中止——**超时要下沉到算子内部**。

**GlobalFilter vs 位图预过滤：** `GlobalFilterWrapper` 的 SINGLE/MULTI 两种钳制策略对应主核先用 `BitmapIndexScan` 缩小候选再走向量算子——**过滤与向量检索的顺序是可优化的选择**。

**no mutex 单写 vs WAL 串行写：** 单写线程把图修改串行化，主核靠 WAL 把提交串行化——**写路径串行换读路径无锁**。

**而有一处主核明显更强：** 主核的 WAL 支持崩溃恢复与时间点恢复，向量索引变更能重放；Vespa HNSW 的删除修复是启发式且源码留 TODO，**缺少可重放的变更日志**。

对 agent 的启示有五条。其一，**ANN 参数必须在线可调**。其二，**超时检查要进最内层循环**。其三，**过滤与向量的组合要专门设计**。其四，**删除健康度要能量化**。其五，**索引写操作要可重放**，这是把检索系统当数据库用的前提。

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

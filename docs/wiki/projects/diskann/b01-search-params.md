---
project: diskann
feature: search-params
title: KNN 搜索的 L 与 beam width
page_type: feature
schema_version: 2
refs:
  - path: diskann/src/graph/search/knn_search.rs
    symbols: [Knn, BeamWidthZero, LZero, l_value, beam_width, SearchStats]
  - path: diskann/src/graph/search/scratch.rs
    symbols: [SearchScratch, PriorityQueueConfiguration, Fixed, Resizable, beam_nodes]
---

<figure class="wiki-viz" data-viz="diskann-b01-search-params" data-kind="flow-chart" data-title="b01-search-params"></figure>

## 一句话职责

用固定容量优先队列与 beam 宽度控制图搜索的精度/延迟权衡，L 越大召回越高，`beam_width` 让每跳并行展开多个候选。

## 机制是什么

`diskann/src/graph/search/knn_search.rs` 定义了 `Knn` 参数：`l_value: NonZeroUsize`（搜索列表大小）与 `beam_width: NonZeroUsize`（并行展开宽度）。`Knn::new(l_value, beam_width)` 对 0 值分别返回 `KnnSearchError::LZero`（"l_value cannot be zero"）与 `BeamWidthZero`（"beam width cannot be zero"）；`beam_width = None` 时默认为 1（`new_default` 转发）。**两个非零约束是类型层的`NonZeroUsize` + 构造期检查双保险**。

文档把算法写成六步：起点初始化 → 计算查询到起点距离 → 贪心展开最有希望的无visited 候选 → 把候选邻居加入 frontier → 重复直到搜索列表内没有未展开候选 → 返回 top-k。参数注释直白：`l_value`「larger values improve recall at cost of latency」，`beam_width`「Optional parallel exploration width」。这是 DiskANN 搜索最核心的两个旋钮——**L 决定搜索窗口，beam width 决定并行度**。

`Search` trait（`search/mod.rs`）把「参数」与「执行」绑在一起：每个搜索类型（`Knn` / `Range` / `FilteredRange` / `Diverse` / `MultihopFilterSearch` / `InlineFilterSearch` / `RecordedKnn`）都是实现 `Search` 的参数结构体，`search()` 方法自己执行完整逻辑。这样新增搜索模式不需要改 `DiskANNIndex`。

## 怎么实现的

`Knn::search` 先调 `strategy.search_accessor(&index.data_provider, context, query)` 拿到 accessor，再用 `accessor.num_starting_points().await?` 查询起点个数，`index.search_scratch(self.l_value.get(), num_start_ids)` 预分配 scratch，最后 `index.search_internal(Some(self.beam_width.get()), &mut accessor, &mut scratch, &mut NoopSearchRecord::new())`。返回值 `SearchStats` 含 `cmps`（距离计算次数）、`hops`（图遍历跳数）、`result_count`——**搜索代价是可观测的**。

`SearchScratch`（`search/scratch.rs`）保存四个搜索期结构：`best`（`NeighborPriorityQueue`，既是「最优候选」也是「下一个未访问候选」的来源）、`visited`（`HashSet<I>`，防止同一 id 被重复请求）、`id_scratch`（同步索引把邻接表拷出来以缩短锁持有时间）、`beam_nodes`（beam 搜索每跳临时保存的 beam 节点），外加 `hops` / `cmps` 计数。`PriorityQueueConfiguration` 有两种模式：`Fixed(search_l)` 固定容量、丢弃最差成员，用于标准 NN；`Resizable(search_l)` 可无界增长，用于分页搜索的多轮扩展。注释明确「When used in a paged search context, this queue is unbounded」。

`DiskANNIndex` 用 `scratch_pool: ObjectPool<SearchScratch<...>>` 复用 scratch——**高频查询避免每次重建大 HashSet 与优先队列**。起点策略由 `StartPointStrategy` / `SampleableForStart` 决定；`search_internal` 把 beam width 传下去做并行展开。

## 关键取舍

**源码事实：** `diskann/src/graph/search/knn_search.rs`（291 行）的 `Knn` 用 `NonZeroUsize` 字段，`Knn::new` 对 0 值返回 `BeamWidthZero` / `LZero`，`beam_width=None` 默认为 1。`knn_search.rs` 的 `search()` 依次调用 `search_accessor` → `num_starting_points` → `search_scratch(l_value, num_start_ids)` → `search_internal(Some(beam_width), ...)`。`scratch.rs`（304 行）的 `SearchScratch` 含 `best` / `visited` / `id_scratch` / `beam_nodes` / `hops` / `cmps`，`PriorityQueueConfiguration::Fixed` 用于「standard nearest-neighbor search methods」、`Resizable` 用于分页搜索。`SearchStats` 报告 `cmps` / `hops` / `result_count`。

**架构推论：** 「参数即搜索算法」——每种搜索模式是独立的 `Search` 实现，新增模式不动索引核心，这是策略模式的极端化。

**架构推论：** 「L 与 beam width 分离」把召回（搜索窗口）和并行度（每跳宽度）变成两条独立轴，可以按延迟预算分别调。

**架构推论：** 「scratch 池化」把分配成本从查询热路径移走——对高 QPS 场景是必要的，但引入了对象池的状态边界。

**架构推论：** 「hops/cmps 计数」让搜索代价可度量，却只存在于返回值中，没有系统级采样。

**而有一处主核明显更强：** PG 的 `EXPLAIN ANALYZE` 展示实际行数与耗时，`pg_stat_statements` 聚合所有查询的调用次数/总耗时；DiskANN 的 `SearchStats` 只在单次调用返回，不跨查询聚合，也没有 plan 概念——「这条查询为什么慢」只能靠调用方自己记录。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `diskann/src/graph/search/knn_search.rs` | `Knn` | 详见正文分析 |
| `diskann/src/graph/search/knn_search.rs` | `BeamWidthZero` | 详见正文分析 |
| `diskann/src/graph/search/knn_search.rs` | `LZero` | 详见正文分析 |
| `diskann/src/graph/search/knn_search.rs` | `l_value` | 详见正文分析 |
| `diskann/src/graph/search/knn_search.rs` | `beam_width` | 详见正文分析 |
| `diskann/src/graph/search/knn_search.rs` | `SearchStats` | 详见正文分析 |
| `diskann/src/graph/search/scratch.rs` | `SearchScratch` | 详见正文分析 |
| `diskann/src/graph/search/scratch.rs` | `PriorityQueueConfiguration` | 详见正文分析 |
| `diskann/src/graph/search/scratch.rs` | `Fixed` | 详见正文分析 |
| `diskann/src/graph/search/scratch.rs` | `Resizable` | 详见正文分析 |
| `diskann/src/graph/search/scratch.rs` | `beam_nodes` | 详见正文分析 |

## 参考

- [DiskANN 官方仓库](https://github.com/microsoft/DiskANN)
- [DiskANN 项目 Wiki（论文与机制总览）](https://github.com/microsoft/DiskANN/wiki/DiskANN-Project-and-Research-Overview-%282018%E2%80%90present%29)
- [DiskANN 论文（NeurIPS 2019）](https://papers.nips.cc/paper/9527-rand-nsg-fast-accurate-billion-point-nearest-neighbor-search-on-a-single-node.pdf)

## 与主核 / AI 的关系

KNN 的 L / beam width 双旋钮与主核（多模态数据库内核 `engine/db/`）的执行参数体系在「用户如何控制查询的精度与成本」上同构，但「执行计划可解释性」差距明显。

**其一，L vs work_mem。** `l_value` 放大搜索窗口提升召回但增延迟，对应 PG 的 `work_mem` / `effective_cache_size`——**「资源预算换精度」**。PG 的 `pg_settings.source` 能追溯这些值来自 config / ALTER SYSTEM / SET，DiskANN 的 L 每次调用传入、无来源记录。

**其二，beam width vs 并行度。** `beam_width` 控制每跳并行展开数，对应 PG 的 `max_parallel_workers_per_gather` 与并行 Hash Join 的 worker 数——**「并行度是独立旋钮」**。`pg_stat_activity` 能看到并行 worker，DiskANN 的 beam 只在函数参数里。

**其三，SearchStats vs EXPLAIN ANALYZE。** `cmps` / `hops` / `result_count` 对应 EXPLAIN ANALYZE 的 rows / loops / actual time——**「执行代价要可测」**。但 PG 的 plan 会展示走的是 Index Scan 还是 Seq Scan，DiskANN 没有「为什么走这条路径」的解释。

**其四，scratch 池化 vs BufferPool。** `ObjectPool<SearchScratch>` 复用大缓冲，对应 PG 的 BufferPool 复用页框——**「热路径避免分配」**。PG 有 `pg_buffercache` 可查命中率，DiskANN 的对象池无统计。

**其五，优先级队列模式 vs 索引扫描模式。** `Fixed` / `Resizable` 对应 PG 的普通索引扫描 vs 游标分页——**「结果集有界与无界是两种执行模式」**。

**而有一处主核明显更强：**「执行路径可解释、代价可聚合」。PG 用 `EXPLAIN ANALYZE` + `pg_stat_statements` + `pg_settings.source` 回答「走了什么路径、实际多贵、参数从哪来」；DiskANN 的 `SearchStats` 只在单次返回值里，没有 plan 概念与跨查询聚合。

对 agent 的启示有五条。其一，**「精度与并行度分离」**：检索质量与吞吐分别调。其二，**「代价可测」**：agent 检索要记录 cmps/hops 等价指标。其三，**「热路径零分配」**：高 QPS 服务池化 scratch。其四，**「有界与无界结果分开」**：分页检索用不同队列模式。其五，**「执行要能解释」**：agent 的检索决策必须能给出理由与来源。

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

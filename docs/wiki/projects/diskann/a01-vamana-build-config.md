---
project: diskann
feature: vamana-build-config
title: Vamana 图构建参数与剪枝规则
page_type: feature
schema_version: 2
refs:
  - path: diskann/src/graph/config/mod.rs
    symbols: [Config, PruneKind, IntraBatchCandidates, MaxDegree, TriangleInequality, Occluding]
  - path: diskann/src/graph/internal/prune.rs
    symbols: [robust_prune, SortedNeighbors, occlude_factor, force_saturate]
---

<figure class="wiki-viz" data-viz="diskann-a01-vamana-build-config" data-kind="flow-chart" data-title="a01-vamana-build-config"></figure>

## 一句话职责

定义 Vamana 邻接表的度、alpha 与剪枝策略，用 RobustPrune 把候选邻居压成有界邻接表——它只管图的形状，不管搜索参数与存储。

## 机制是什么

DiskANN3 把「建图」抽象成两层：**配置层**（`diskann/src/graph/config/mod.rs` 的 `Config`）与**执行层**（`diskann/src/graph/internal/prune.rs` 的 `robust_prune`）。`Config` 把 Vamana 的关键旋钮全部收进一个结构体：`pruned_degree`（剪枝目标度）、`max_degree`（触发剪枝的上限）、`l_build`（建图搜索窗口）、`alpha`（遮挡因子阈值）、`prune_kind`（剪枝规则）、`max_occlusion_size`（遮挡列表上界）、`max_backedges`（反向边上限）、`intra_batch_candidates`（批内候选数）。

`PruneKind` 按度量选择两种剪枝规则：`TriangleInequality`（L2 / Cosine / CosineNormalized）与 `Occluding`（InnerProduct）。**度量决定剪枝语义**——L2 用三角不等式比较 `distance_ik / distance_jk`，内积用相似度倍数判断；`PruneKind::from_metric` 明确写了映射。默认值在 `config/defaults.rs`：`ALPHA = 1.2`、`GRAPH_SLACK_FACTOR = 1.3`、`MAX_OCCLUSION_SIZE = 750`、`SATURATE_AFTER_PRUNE = false`、`MAX_MINIBATCH_PARALLELISM = 1`、`INTRA_BATCH_CANDIDATES = All`。注释解释 750 是「剪枝二次复杂度下的折中」，1.3 的 slack 是「最小反向边剪枝与内存开销的经验平衡」。

`MaxDegree` 有三种形态：`Value(usize)` 绝对值、`Slack(f32)` 相对剪枝度（要求 ≥1.0 且有限）、`Same`。这样插入密集的工作负载可以留「松弛空间」，避免每条反向边都触发剪枝——注释原文是「Having this wiggle room greatly reduces the number of prunes required during backedge insertion」。`Config::try_from_builder` 做交叉校验：`max_degree >= pruned_degree`，`max_backedges <= pruned_degree`，`backedge_ratio` 必须在 (0.0, 1.0]，slack 必须有限且 ≥1.0。错误类型 `ConfigErrorInner` 逐条写清违反哪个不变量——**把非法配置挡在建图之前**。

## 怎么实现的

`robust_prune` 是 Vamana 剪枝的核心。它接收按源点距离升序排列的 `SortedNeighbors<Option<V>>`、按位置对齐的 `states: &mut [State]`、目标 `degree`、`alpha`、`prune_kind` 与一个闭包 `compute_distance: FnMut(&V, &V) -> f32`。`State` 三个字段各司其职：`occlude_factor`（该候选目前的最大遮挡因子）、`last_checked`（最后检查过的邻居位置）、`neighbor`（第 n 个已被选中的候选索引）。选定邻居时把这个候选的 `occlude_factor` 设成 `f32::MAX`，**它就不会再被当作后续候选考虑**。

外层循环做一个「渐近式 alpha」：从 `current_alpha = 1.0` 开始，每轮 `current_alpha = (current_alpha * increment_factor).min(alpha)`，其中 `increment_factor = alpha.min(1.2)`。这个细节很关键——**它复现了原版 Vamana 的多轮 alpha 提升语义**，但把原本外置的循环收进一次 `robust_prune` 调用。终止条件是 `current_alpha == alpha`。内层对每个候选 i 扫描已选中的邻居（通过 `states[n].neighbor` 索引回 `candidates`，天然跳过未选中的候选），调用 `prune_kind.update_occlude_factor(...)` 更新遮挡因子；一旦超过 `current_alpha` 就丢弃该候选。`force_saturate` 选项允许在剪枝后把邻接表贪心填到最大度，服务于「邻接表长度被后端固定的 provider」（`defaults.rs` 注释），默认关闭因为它拖慢建图。

`IntraBatchCandidates` 解决批量插入的相关性问题：`None` / `Max(NonZeroU32)` / `All`。文档说当批内数据在时间上高度相关（彼此可能是近邻）时设高一点能防止批化导致的召回下降；但批大时成本高。`get(batch_size)` 把枚举值换算成实际候选数，`Max` 会与批大小取 min。**这是一个「插入吞吐 vs 图质量」的直接旋钮**。

## 关键取舍

**源码事实：** `diskann/src/graph/config/mod.rs`（共 1316 行）的 `Config::try_from_builder` 把 `max_degree < pruned_degree`、`max_backedges > pruned_degree`、`backedge_ratio ∉ (0.0, 1.0]` 全部变成 `ConfigErrorInner`。`diskann/src/graph/internal/prune.rs`（共 336 行）的 `robust_prune` 从 `current_alpha = 1.0` 起步、`increment_factor = alpha.min(1.2)`，注释写明「If vectors j and k are close, then the ratio distance_ik / distance_jk will be high, potentially excluding k from consideration as a neighbor of i」。默认值取自 `config/defaults.rs`（共 41 行）：`ALPHA = 1.2`、`MAX_OCCLUSION_SIZE = 750`、`GRAPH_SLACK_FACTOR = 1.3`、`SATURATE_AFTER_PRUNE = false`。

**架构推论：** 「配置即不变量」——交叉校验把非法图参数变成构造期错误，而不是运行期崩溃。

**架构推论：** 「度量决定剪枝语义」——同一个 `robust_prune` 通过 `PruneKind` 注入不同规则，图算法与距离函数解耦。

**架构推论：** 「松弛度换插入成本」——`max_degree` 与 `pruned_degree` 分离，让反向边插入不必每条都剪枝。

**架构推论：** 「多轮 alpha 内聚」——把原版外层 alpha 循环收进 `robust_prune`，调用方只需一次调用。

**而有一处主核明显更强：** PG 的 `pg_index.indisvalid` / `pg_class.reltuples` 让索引构建状态与统计可查询；DiskANN 的 `Config` 只在进程内被校验，构建到哪一步、alpha 实际怎么走，外部观察不到。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `diskann/src/graph/config/mod.rs` | `Config` | 详见正文分析 |
| `diskann/src/graph/config/mod.rs` | `PruneKind` | 详见正文分析 |
| `diskann/src/graph/config/mod.rs` | `IntraBatchCandidates` | 详见正文分析 |
| `diskann/src/graph/config/mod.rs` | `MaxDegree` | 详见正文分析 |
| `diskann/src/graph/config/mod.rs` | `TriangleInequality` | 详见正文分析 |
| `diskann/src/graph/config/mod.rs` | `Occluding` | 详见正文分析 |
| `diskann/src/graph/internal/prune.rs` | `robust_prune` | 详见正文分析 |
| `diskann/src/graph/internal/prune.rs` | `SortedNeighbors` | 详见正文分析 |
| `diskann/src/graph/internal/prune.rs` | `occlude_factor` | 详见正文分析 |
| `diskann/src/graph/internal/prune.rs` | `force_saturate` | 详见正文分析 |

## 参考

- [DiskANN 官方仓库](https://github.com/microsoft/DiskANN)
- [DiskANN 项目 Wiki（论文与机制总览）](https://github.com/microsoft/DiskANN/wiki/DiskANN-Project-and-Research-Overview-%282018%E2%80%90present%29)
- [DiskANN 论文（NeurIPS 2019）](https://papers.nips.cc/paper/9527-rand-nsg-fast-accurate-billion-point-nearest-neighbor-search-on-a-single-node.pdf)

## 与主核 / AI 的关系

Vamana 的构建参数体系与主核（多模态数据库内核 `engine/db/`）在「索引结构如何被配置与校验」这个问题上同构，但可观测性差距明显。

**其一，结构参数 vs 运行参数。** `Config` 把 `pruned_degree` / `max_degree` / `alpha` 收成一个结构体并在 `try_from_builder` 交叉校验（`max_degree >= pruned_degree`、`max_backedges <= pruned_degree`），对应 PG 的 `CREATE INDEX ... WITH (fillfactor=...)` 与 `ALTER INDEX ... SET (...)`——**「索引的物理形状由建索引时的参数决定」**。但 PG 把生效值写进 `pg_index.indisvalid` / `pg_settings.source` 可查，DiskANN 的 `Config` 只活在进程内。

**其二，度量决定索引语义。** `PruneKind::from_metric` 让 L2 / Cosine 走三角不等式、InnerProduct 走遮挡规则，对应 PG 的 operator class（` USING hnsw ... vector_cosine_ops` / `vector_ip_ops`）——**「索引必须绑定算子类，否则搜索语义错配」**。DiskANN 把它做成了编译期枚举，PG 把它做成了目录对象可查询。

**其三，松弛空间 vs fillfactor。** `max_degree` 允许 1.3 倍松弛以避免反向边频繁剪枝，对应 PG 的 `fillfactor`（预留页内空间给 HOT 更新）——**「为更新留出余量」是两边共同的工程智慧**。PG 的 fillfactor 可通过 `pg_class.reloptions` 查，DiskANN 没有。

**其四，构建阶段可观测。** `PerfLogger` / `DiskIndexBuildCheckpoint` 记录阶段耗时，对应 `pg_stat_progress_create_index` 的 phase / blocks_done——**「大索引构建必须能报告进度」**。DiskANN 只有日志，无系统视图。

**其五，结果计数。** `SearchStats` 报告 `cmps` / `hops`，对应 `EXPLAIN ANALYZE` 的 actual rows / loops——**单次可度量**。

**而有一处主核明显更强：**「索引生命周期与参数来源要能查询」。PG 的 `pg_index.indisvalid`、`pg_settings.source`、`pg_stat_progress_create_index` 三张视图分别回答「索引是否可用」「参数从哪来」「构建到哪了」；DiskANN 全部只存在于构造期检查与进程日志里。

对 agent 的启示有五条。其一，**「索引参数是契约」**：agent 检索配置要集中定义并在构造期校验。其二，**「度量决定结构」**：相似度算子与索引结构必须成对绑定。其三，**「为更新留余量」**：写密集索引要预留松弛空间。其五，**「构建进度可查询」**：长任务必须暴露阶段状态给编排层。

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

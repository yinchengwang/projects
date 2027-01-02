---
project: duckdb
feature: join-order
title: DPHyp 连接顺序与过滤下推
page_type: feature
schema_version: 2
refs:
  - path: src/include/duckdb/optimizer/join_order/join_order_optimizer.hpp
    symbols: [JoinOrderOptimizer, Optimize]
  - path: src/optimizer/join_order/join_order_optimizer.cpp
    symbols: [JoinOrderOptimizer, Optimize, MAX_RECURSION_DEPTH]
  - path: src/optimizer/join_order/dphyp_enumerator.cpp
    symbols: [DPHypEnumerator, ResetAfterGraphChange, pairs]
  - path: src/include/duckdb/optimizer/filter_pushdown.hpp
    symbols: [FilterPushdown, Rewrite, PushdownFilter]
---
<figure class="wiki-viz" data-viz="duckdb-c02-join-order" data-kind="flow-chart" data-title="DPHyp 连接顺序与过滤下推：QueryGraphManager 与 JoinOrderOptimizer"></figure>

## 一句话职责


`JoinOrderOptimizer` 把可重排的连接建模成超图，在预算内用 DPHyp 搜索低成本连接顺序，并把过滤条件下推到扫描端。

DuckDB 的连接顺序优化：JoinOrderOptimizer::Optimize 用 QueryGraphManager 把逻辑计划中的可重排内连接区域提取为关系节点与连接谓词边，DPHypEnumerator 在连通关系子集上做动态规划，CardinalityEstimator 与 CostModel 估计代价，PlanEnumerator 保存每个子集的最优计划，最后 Reconstruct 回逻辑算子树；过滤下推等规则先运行以让基数估计更准。

## 先讲个场景

一条五表内连接的查询：`orders` 与 `lineitem`、`customer`、`nation`、`region` 各有一个等值连接条件。这五张表按什么顺序两两连接，结果完全一样，但执行代价可能差几个数量级：如果先把两张各有一千万行的大表连接起来得到中间结果，再与一张只有五行的 `region` 表连接，中间结果会被放得极大；反过来先做能把结果缩到几百行的小表连接，再逐级接入大表，每步的中间结果都保持很小。连接顺序优化的任务就是在所有可能的内连接树里找一个代价最低的。

DuckDB 的做法是：先把逻辑计划里所有可以自由重排的内连接关系提取成一张**查询图**（关系是节点，连接谓词是边），再用 **DPHyp** 算法在图上做动态规划，对每个连通的关系子集保存代价最低的连接树；基数估计与代价模型给每个候选打分；最后把选出的最优树重建回逻辑计划。单表过滤在这之前已经被下推，所以每个关系的选择率估得更准，连接顺序也就选得更好。

## 数据结构长什么样


### `JoinOrderOptimizer` 的成员

`JoinOrderOptimizer`（`join_order_optimizer.hpp`）持有 `ClientContext &context`、`QueryGraphManager query_graph_manager`、`shared_ptr<const JoinOrderSourceStats> source_stats`、`idx_t depth`（当前递归深度，与静态常量 `MAX_RECURSION_DEPTH` 比较）。`JoinOrderSourceStats`（构造时传入 `context` 与根算子）从目录与统计存储中取各基表的行数与列统计，供基数估计器使用。`CreateChildOptimizer()` 为递归优化的孩子创建一个子优化器（深度加一），保证每个可重排区域用自己的一套图与枚举器。

### `QueryGraphManager` 里的东西

`query_graph_manager.Build(*this, op)` 遍历计划树，识别可重排的内连接区域，向 `relation_manager` 加入 `Relation`（每个关系有 `RelationStats` 与它输出的列来源），向边集合加入 `JoinPredicate`（连接谓词）。它提供 `GetQueryGraphEdges()`、`GetJoinOperators()`、`GetPredicateModel()`、`Reconstruct(plan, cardinality_estimator)`、`ProjectRetainedStats(...)`。`relation_manager.NumRelations()`、`HasCompleteStats()` 用于判断能否估计。

### 枚举器的状态

`PlanEnumerator`（`plan_enumerator.hpp`）持有 `QueryGraphManager &query_graph_manager`、`CostModel &cost_model`、`const QueryEdgeSet &edges`、`DPHypEnumerator dphyp`、以及计划表 `plans`（子集 → 最优计划 `PlanNode`）。`DPHypEnumerator` 自己保存 `pairs`（枚举出的 (S, 新关系) 对）与递归求解所需的状态；`ResetAfterGraphChange()` 在图（关系/谓词集合）发生变化后重置它的枚举。

### 一个关系在查询图里带了哪些信息

被提取进查询图的每个关系除了它对应的计划节点（扫描、物化结果或值列表）之外，还必须带三类信息：它输出的每一列来自哪个基表、哪一列（列来源映射），它估计有多少行以及各列有多少个不同取值（关系统计），以及作用在它上面的单表谓词的选择率如何影响行数。没带全这些信息，基数估计就无从谈起——这就是为什么优化器会在进入连接顺序之前尽力先做过滤下推与统计传播：下推把单表谓词挂到关系上，统计传播把行数估计沿计划树一路带到关系节点。查询图还维护一个集合管理器，把关系的任意子集按掩码登记成可复用的「集合」对象，DP 表就是建立在这些集合对象上的；每个集合对象可以记住自己这个子集的基数估计与最优计划。

### 谓词在连接树上的落点

每条多表谓词在查询图里是一条边，规范里它只能被「放在某次连接上」：这次连接把边两端的关系分别放在左右两侧，谓词作为这次连接的连接条件。重建连接树时必须记录这个对应关系，否则会遗漏谓词或把它挂到不连接两端的位置。对于涉及三个及以上关系的谓词（超边），只要它们出现在同一次连接的两侧即可放置。单表谓词不进入边集，它们被直接下推到对应关系的扫描或过滤上。重建完成后，原先位于内连接区域上方的过滤（如果还有残留）与投影会按原来的相对位置重新挂回新的连接树顶部。

## 机制是什么


连接顺序优化分三层：`QueryGraphManager.Build` 从逻辑计划里提取「关系节点 + 连接谓词边」，把不可重排的子树单独递归；`CostModel` + `CardinalityEstimator` 给候选连接打分；`PlanEnumerator` 枚举子集并保存最优计划，最后 `Reconstruct` 回逻辑算子树。

`JoinOrderOptimizer::Optimize` 开头有 `if (depth > MAX_RECURSION_DEPTH)`，注释说「Very deep plans will eventually consume quite some stack space / Returning the current plan is always a valid choice」——超过递归深度就放弃优化，返回原计划，保证不会栈溢出。接着 `source_stats` 缺失时创建 `JoinOrderSourceStats`，`query_graph_manager.Build(*this, op)` 返回 `reorderable`。只有 `reorderable` 或「多关系且统计完整」时才进入代价枚举；否则仅初始化 `CardinalityEstimator` 供其它规则使用。

### 为什么是 DPHyp 而不是贪心或穷举

连接顺序的候选数随关系数呈组合爆炸：对 n 个关系，可能的二元连接树数量超指数增长，穷举不可行；贪心算法（每次挑代价最低的一对先连）快但可能错失全局更优的树。DPHyp 在「只枚举连通子集」这个约束下做动态规划：对每个连通子集保存最优计划，子问题最优解能组合成更大问题的最优解（代价可加）。对常见的十来个关系的查询，连通子集的数量远小于 2^n，因此能在可接受时间内给出较优解。它对超边的支持也让「一个谓词涉及三个关系」这样的情形可以表达。

## 怎么实现的



`Optimize`（`:33`）在全是 `INNER`/`CROSS_PRODUCT` 时调用 `cost_model.InitializeRecursiveMemory(context, relation_manager)`，构造 `CardinalityEstimator(query_graph_manager.set_manager, ...predicate_model)` 与 `CostModel(cardinality_estimator)`，再创建 `PlanEnumerator(query_graph_manager, cost_model, query_graph_manager.GetQueryGraphEdges())`。`plan_enumerator.InitLeafPlans()` 建立单关系叶子计划；`SolveJoinOrder()` 成功才把 `GetPlans()` 写回 `query_graph_manager.plans` 并 `Reconstruct(...)`。

`SolveJoinOrder`（`plan_enumerator.cpp`）先读 `ApproximateJoinOrderThresholdSetting`：关系数大于等于阈值就直接走 `SolveJoinOrderApproximately()`（线性化枚举）；否则先试精确 DPHyp（`DPHypEnumerator`）。精确枚举结束后检查 `HasCompletePlan(plans)`；若没找到覆盖全部关系的计划，会激活必要交叉乘积（`ActivateRequiredCrossProducts`）后再解一轮。

预算控制写得很直白（`dphyp_enumerator.cpp`）：`if (pairs >= 10000)` 时注释「when the amount of pairs gets too large we exit the dynamic programming and resort to a greedy algorithm / FIXME: simple heuristic currently」，直接返回 false 让上层切到近似。`ResetAfterGraphChange()` 把 `pairs = 0` 并清空 `neighbor_set_cache`，让激活交叉乘积后的第二轮重新计数。

`FilterPushdown`（`filter_pushdown.hpp`）是另一半：`Rewrite` 遍历计划，`PushdownFilter`、`PushdownJoin`、`PushdownAggregate`、`PushdownProjection` 等按节点类型拆开；`BarrierCanPassThrough`、`ComparesWindowPartitions`、`IsMarkFilter` 等静态判定决定谓词能否越过算子。连接顺序优化把交叉乘积+过滤改写成连接后，过滤下推保证每个谓词尽早作用到 `LogicalGet`。

### `Optimize` 的分支逻辑

`Optimize(plan, stats)`：开头检查深度，超过上限直接返回 `plan`；确保 `source_stats` 已创建；调用 `query_graph_manager.Build(*this, op)` 得到 `reorderable`。接着从 `query_graph_manager.relation_manager` 取关系管理器：若 `reorderable` 为真，构造 `CardinalityEstimator` 与 `CostModel`，若该区域所有连接都是 `INNER` 或 `CROSS_PRODUCT` 则 `cost_model.InitializeRecursiveMemory(context, relation_manager)`；然后构造 `PlanEnumerator(query_graph_manager, cost_model, query_graph_manager.GetQueryGraphEdges())`，`InitLeafPlans()`，若 `SolveJoinOrder()` 成功，把 `GetPlans()` 写回 `query_graph_manager.plans`，调 `Reconstruct(std::move(plan), cardinality_estimator)` 得到新的逻辑计划与输出统计。若 `reorderable` 为假但关系多于一个且有完整统计，则只构造基数估计器并 `Initialize`（用于 `ProjectRetainedStats` 更新估计基数）。最后若没有新计划，就把原计划原样返回（同时若有单关系统计则写回估计基数）；`stats` 非空时把输出统计传出。

### Build 怎样把计划切成区域

查询图管理器的构建过程自顶向下遍历计划：凡是可以自由重排的内连接与笛卡尔积，就继续深入它的孩子并把看到的关系加入当前图；凡是遇到不可重排的算子（外连接、半/反连接、标记连接、聚合、窗口、排序、limit、物化等），就停止在当前区域继续，转而对这类算子的每个孩子递归调用同一个优化流程（子优化器深度加一，拿到自己的一套查询图）。一个区域的边界大致就是最近的那些不可重排算子之间的内连接骨架。构建完成后，管理器手里有该区域的全部关系与谓词；如果该区域没有两个以上的关系，重新排序没有意义，优化器就跳过枚举。

### Reconstruct 怎样把最优计划变成算子

枚举出的每个计划节点记录的是「这个子集最后一步由哪两个子计划通过什么谓词连接而成」。重建时按这棵树后序生成算子：叶子生成对原关系的引用（带它的列来源与估计基数），内部节点生成一个逻辑连接算子，类型由这两个子计划之间有没有连接谓词决定（有则是内连接，没有则是笛卡尔积），并把对应的谓词挂上去；每个节点的输出基数用基数估计器重新估算，一路返回到区域根。重建后的连接树替代原区域被接回原计划，同时它的输出统计通过引用参数传回给外层。

## 一次操作里数据怎么变


### 一个五表连接在 DP 表里怎样被求解

把五张表记为 O、L、C、N、R，谓词边为 O–L、O–C、C–N、N–R。DP 表以「连通关系子集」为键：单表 {O}、{L} 等是叶子；随后按集合大小递增求解。对 {O, L}：它的划分只有 {O} 与 {L}，两者之间有边，代价 = cost(O) + cost(L) + 连接代价（由基数估计给出，O–L 的连接结果大小决定了这一项）；存入表。对 {O, L, C}：可能的划分有 {O, L} + {C}（O–C 有边，可连）、{O, C} + {L}（O–L 有边）、{L, C} + {O}（L 与 C 无边，不可行）。三者代价取最小者成为 {O, L, C} 的最优计划。继续扩大，直到全集的划分，得到最终的连接顺序。如果一个候选的连接结果基数被估计得很大，它的代价就高，被舍弃。

重建时，从最优计划树自底向上生成 `LogicalOperator`：每个叶子是一个对原始关系的引用（扫描或其它来源），每个内部节点是一个 `LOGICAL_JOIN`（INNER 或 CROSS_PRODUCT，由两个子计划间是否有谓词决定），谓词按它连接的关系对挂到对应的连接节点上。重建后，`output_stats` 被返回给上层，作为这个区域的估计基数。

### 统计信息一路传上来时每一步加了什么

计划里每个算子都有一个「估计输出基数」的字段，它在优化过程中被静止时逐步填充。扫描节点根据表的行数和下推到它的过滤条件的选择率得出估算行数；过滤节点在孩子的行数上再乘过滤条件的选择率；连接节点先由基数估计器按两侧行数与连接谓词的选择率算出连接结果的行数，再把该数写回自己的估计基数。连接顺序优化做完后，区域顶端的估计基数就是这个区域结果的估计行数，被传出给更上层；上层再做自己的估计。在调试输出里，看优化后的逻辑计划时每个节点旁边显示的那个数字就是这套估计的结果。若某个关系没有完整统计（例如对新加载的表还没做分析），估计会退化为默认选择率，对应的连接顺序也可能不是最优，但仍然是合法的计划。

## 边界与常见误解


1. **「连接顺序优化会重新排列外连接」——不会。** 外连接、SEMI/ANTI、MARK 连接不可交换，它们把计划切成多个可重排区域；优化器只优化每个区域内部，并递归处理外连接的孩子。
2. **「DPHyp 枚举所有子集」——只枚举连通子集。** 不连通的子集无法形成有效的内连接（除非笛卡尔积），算法只考虑由边相连的集合，这也是它比穷举快得多的原因。
3. **「递归再深也不会出问题」——有深度上限。** `depth > MAX_RECURSION_DEPTH` 时直接返回原计划，注释说明「返回当前计划总是合法选择」，防止深计划耗尽栈。
4. **「基数估计是精确值」——是估计。** 它来自关系统计（行数、不同值数、直方图）与谓词选择率的默认值；代价模型只需要相对排序正确。
5. **「连接顺序优化会改变连接类型」——不会。** 它只重建 INNER / CROSS_PRODUCT 连接；把内连接改写成半连接是更早的 `JOIN_TO_SEMI_JOIN` 规则的职责。
6. **「过滤下推和连接顺序各管各的」——互相影响。** 单表过滤先下推到扫描，关系选择率估得更准，连接顺序枚举的输入基数才对。

7. **「没有统计信息时优化器会报错」——不会。** 缺少完整统计时枚举要么用默认选择率继续，要么被跳过而保留原计划；注释明确说明返回当前计划始终是合法选择。
8. **「重建后的连接树会保留原有的投影与过滤位置」——区域内的会被重排。** 区域内部原来是连接上方或下方的单表过滤、投影，会在优化前或优化后由其它规则处理；重建只保证连接树本身与原来语义等价，列引用会按新的子树结构重新对应。

## 关键取舍


**源码事实：** `src/optimizer/join_order/join_order_optimizer.cpp` 有 `if (depth > MAX_RECURSION_DEPTH)`，注释「Returning the current plan is always a valid choice」；`:72` 创建 `PlanEnumerator(query_graph_manager, cost_model, query_graph_manager.GetQueryGraphEdges())`；`:76` 调 `SolveJoinOrder()`。`src/optimizer/join_order/plan_enumerator.cpp` 在 `NumRelations() >= swap_to_approximate_threshold` 时改走近似；`src/optimizer/join_order/dphyp_enumerator.cpp` 的 `if (pairs >= 10000)` 注释写着「exit the dynamic programming and resort to a greedy algorithm / FIXME: simple heuristic currently」。

**架构推论：** DPHyp 在中小连接图上给出高质量顺序，10,000 pair 的硬预算保证大图不会把优化时间拖爆；关系数阈值则更早切到线性化枚举。**两道保险（深度预算、pair 预算）** 是嵌入式数据库必须做到的可预测性。

**架构推论：** 统计缺失时保留原顺序，宁可不优化也不基于猜测重排；这与主核 `CBO_SMALL_TABLE=64` 的启发式阈值形成对比——主核是小表走索引、大表走顺序扫，DuckDB 是完整代价模型。

**而有一处主核明显更强：决策可解释。** 主核 `exec_explain.c` 会打印 `Decision: seq scan (cost_idx >= cost_seq)` 与两个代价，agent 能直接看到「为什么」；DuckDB 的 `JoinOrderOptimizer` 虽然内部有 `CostModel`，但没有把「为什么选这条连接顺序」暴露成结构化诊断。

### 基数估计质量决定连接顺序质量

DPHyp 的 DP 递推里每个候选的代价都由基数估计给出：如果估计某两个关系连接后有十行，而实际是一千万行，优化器就会偏向那个错误的顺序。因此连接顺序优化器的效果上限由统计信息决定。DuckDB 的取舍是：在规则管线里先用 `FILTER_PUSHDOWN` 把单表过滤压下去、用 `STATISTICS_PROPAGATION` 把统计沿树传播，再进入 `JOIN_ORDER`；在估计不准时靠「枚举失败就返回原计划」与「深度上限」保证不会更糟或崩溃。

## 源码落点


| 路径 | 符号 | 作用 |
|---|---|---|
| `src/include/duckdb/optimizer/join_order/join_order_optimizer.hpp` | `JoinOrderOptimizer` | 连接顺序优化入口 |
| `src/optimizer/join_order/join_order_optimizer.cpp` | `Optimize` | 图构建与计划重建 |
| `src/optimizer/join_order/dphyp_enumerator.cpp` | `DPHypEnumerator` | 精确枚举与 pair 预算 |
| `src/include/duckdb/optimizer/filter_pushdown.hpp` | `FilterPushdown` | 谓词下推 |

### 符号与文件对应

- `src/include/duckdb/optimizer/join_order/join_order_optimizer.hpp`、`src/optimizer/join_order/join_order_optimizer.cpp`：`JoinOrderOptimizer`、`Optimize`、`MAX_RECURSION_DEPTH`、`CreateChildOptimizer`、`JoinOrderSourceStats`。
- `src/optimizer/join_order/query_graph_manager.cpp`：`QueryGraphManager::Build`、`Reconstruct`、`GetQueryGraphEdges`。
- `src/optimizer/join_order/dphyp_enumerator.cpp`：`DPHypEnumerator`、`ResetAfterGraphChange`、`pairs`。
- `src/optimizer/join_order/plan_enumerator.cpp`：`PlanEnumerator::InitLeafPlans`、`SolveJoinOrder`、`GetPlans`。
- `src/optimizer/join_order/cost_model.cpp`、`cardinality_estimator.cpp`：代价模型与基数估计。
- `src/include/duckdb/optimizer/filter_pushdown.hpp`：`FilterPushdown::Rewrite`、`PushdownFilter`。

## 参考



- [DuckDB 源码：join_order_optimizer.cpp](https://github.com/duckdb/duckdb/blob/main/src/optimizer/join_order/join_order_optimizer.cpp)
- [DuckDB 源码：dphyp_enumerator.cpp](https://github.com/duckdb/duckdb/blob/main/src/optimizer/join_order/dphyp_enumerator.cpp)
- [DuckDB 文档：查询优化](https://duckdb.org/docs/internals/optimizer)
- [DPhyp 论文（arXiv:1606.02817）](https://arxiv.org/abs/1606.02817)

- [论文：Dynamic Programming Strikes Back（DPHyp 算法出处）](https://doi.org/10.1145/1376616.1376686)
- [DuckDB 源码：join_order 目录](https://github.com/duckdb/duckdb/tree/main/src/optimizer/join_order)
- [DuckDB 博客：查询优化器与连接顺序](https://duckdb.org/2021/06/25/query-execution.html)

- [论文：Dynamic Programming Strikes Back（DPHyp 的出处）](https://doi.org/10.1145/1376616.1376686)
- [DuckDB 源码：join_order 目录](https://github.com/duckdb/duckdb/tree/main/src/optimizer/join_order)
- [DuckDB 源码仓库](https://github.com/duckdb/duckdb)

## 与主核 / AI 的关系

主核 `engine/db/` 的连接与访问路径选择是 PG 风格的简化版：`src/index/btree.c` 提供 `btree_search`/`btree_scan`，`src/query/exec_cost.c` 用 `CBO_SMALL_TABLE 64` 与 `CBO_REL_FETCH 1.2` 做「小表走索引、大表走顺序扫」的启发式，`EXPLAIN` 打印两个代价与决策行。DuckDB 的 `JoinOrderOptimizer` 则把整个 FROM 子句转成超图，用 `CardinalityEstimator` + `CostModel` + DPHyp 搜索多表顺序，并在 `pairs >= 10000` 或关系数超阈值时切到贪心。**两者都承认「搜索必须有边界」，但 DuckDB 的边界是显式预算，主核的边界是硬编码阈值。**

PG 的 `pg_statistic` / `pg_stats` 让优化器统计可查；主核的统计主要挂在 `catalog` 元数据上，DuckDB 有 `JoinOrderSourceStats` 与 distinct-count 候选取样。DuckDB 在主核明显更强的一点之外也有短板：它没有把「为什么选这条连接顺序」暴露成 `EXPLAIN` 里的结构化理由，而主核至少打印 `Decision: seq scan (cost_idx >= cost_seq)` 让用户能追问。

对 agent 工程最直接的价值有五条。其一，**任何搜索都要有预算**：DPHyp 的 10,000 pair 与 `MAX_RECURSION_DEPTH` 是双重保险。其二，**超预算要有明确降级路径**：精确枚举失败就切贪心，agent 的 tool 规划也应从全局搜索退到局部贪心。其三，**统计缺失时保留原计划**：DuckDB 宁可不优化也不基于猜测重排。其四，**决策要留可查询理由**：主核 `EXPLAIN` 的 `Decision:` 行值得 agent 借鉴。其五，**多表规划别退化成贪心而不自知**：要有日志说明「这次是近似」，让 agent 能解释质量差异。

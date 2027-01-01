---
project: postgres
feature: planner-orchestration
page_type: feature
schema_version: 2
refs:
  - path: src/backend/optimizer/plan/planner.c
    symbols: [standard_planner, subquery_planner, planner]
  - path: src/backend/optimizer/plan/planmain.c
    symbols: [query_planner]
---

# 查询规划编排

<figure class="wiki-viz" data-viz="postgres-e01-planner-orchestration" data-kind="flow-chart" data-title="查询规划编排：planner、PlannerGlobal 与分层规划"></figure>

## 一句话职责


规划器把分析和重写后的查询树分层整理为候选路径，并最终交付可执行的 `PlannedStmt`。

查询优化的顶层编排在 `planner` 与 `standard_planner`：前者是带 `planner_hook` 的公开入口、后者初始化 `PlannerGlobal`（子计划、参数、关系、分区目录）与取数比例/并行/路径开关，再通过 `subquery_planner` 为每层 Query 建 `PlannerInfo`、做预处理并进入 `grouping_planner`；`query_planner` 只负责基础关系的连接路径，上层需求由 `grouping_planner` 逐 upper rel 叠加，最后 `create_plan` 把选出的 `Path` 变成 `Plan`、`finalize_plan` 补齐参数与子计划，组装成 `PlannedStmt`。

## 先讲个场景


一条 SQL 交到数据库，先经过解析（parser）变语法树，再经过分析（analyze）检查语义、改写规则，最后变成一个 `Query` 结构。接下来就轮到优化器：它要把这个「要算什么」的描述，变成一棵可执行的 `Plan` 树（每种节点有确定的执行方式、每步的代价与行数估计）。
优化器的规划过程不是一个大函数，而是**分层的编排**。每一层 Query（最外层、FROM 里的子查询、CTE、子链接、UNION 的分支……）都需要规划：决定它用哪些表、按什么顺序连接、用什么索引、要不要排序。每一层都有自己的局部状态（`PlannerInfo`），而整条语句共享一些全局的东西（`PlannerGlobal`：子计划、参数类型、依赖的表等）。删掉这层结构、只用一个扁平的全局状态，是写不出嵌套查询的规划的。
规划还分成两个大阶段：先是 `query_planner` 管的基础关系（FROM 子句里的基表和它们的连接），然后是 `grouping_planner` 根据本层的需求（GROUP BY、窗口、DISTINCT、ORDER BY、LIMIT…）在基础关系之上逐层加「上层关系」。每加一层，都产生一批候选路径，由代价比较选出较好的；最终选一个路径，交给 `create_plan` 翻译成实际的执行计划。
这一页讲的就是这个「编排」：入口与全局/每层状态、`standard_planner` 的初始化、`subquery_planner` 的预处理次序、`grouping_planner` 的上层关系、`query_planner` 的范围，以及最后的收尾。它不深入连接枚举、索引选择或代价估算 —— 那些各有专页。

## 数据结构长什么样


### 两套状态：全局与每层

**`PlannerGlobal`**（`standard_planner` 建立，整条查询共享）：`subplans`（已规划好的子计划数组，供后续 `SubPlan` 引用）、`subplanParams` 与 `paramExecTypes`（PARAM_EXEC 参数的类型和编号）、`rels`（所有 `RangeTblEntry` 与 `RelOptInfo` 的对照）、`depInfo`（记录计划依赖的对象，供执行时权限与对象失效检查）、`partitionDirectory`（分区裁剪/展开的目录）、`cursorOptions`、`parallelModeOK` 与 `parallelModeNeeded`、`glob->lastPHId` 等。它还有一个父子层都能用的 `planner_rt_fetch` 的缓存。

**`PlannerInfo`**（`subquery_planner` 为一层查询建立）：`parse`（该层的 `Query`）、`glob`（指回全局）、`parent_root`（外层）、`query_level`（嵌套深度；外层为 1）、`simple_rel_array`/`simple_rte_array`（按 RTE 下标访问的基表 `RelOptInfo` 与 `RangeTblEntry`）、`join_rel_list`/`join_rel_hash`（连接关系集合）、`processed_tlist`（本层处理后的目标列表）、`group_pathkeys`/`window_pathkeys`/`distinct_pathkeys`/`sort_pathkeys`（各种排序需求的路径键）、`upper_targets[UPPERREL_*]`（各上层关系的最终路径存放处）、`upper_rels`/`upper_rel_counts`、`query_pathkeys`、`limit_tuples`、`tuple_fraction`、`parallelModeOK` 等。这些字段多由 `pathnodes.h` 中的 `PlannerInfo` 结构定义。

### 上层关系与路径

优化器的路径构建有一个统一概念：`RelOptInfo` 表示一个「关系」（基表、连接结果、或经过某上层操作的结果），它有一组候选路径 `pathlist`。`grouping_planner` 从基础关系的 `RelOptInfo` 出发，按需求依次建「上层关系」：`UPPERREL_SETOP`、`UPPERREL_GROUP_AGG`、`UPPERREL_WINDOW`、`UPPERREL_DISTINCT`、`UPPERREL_ORDERED`、`UPPERREL_FINAL` 等（在 `pathnodes.h` 的枚举里）。每个上层关系通过 `create_upper_paths_hook` 或内置的 `add_path` 得到候选路径，最终在 `upper_targets[kind]` 里留下这一层采用的那条路径。`final` 层的路径最后成为整个本层查询的路径（`root->upper_targets[UPPERREL_FINAL]`）。

### 路径键（pathkeys）与取数比例

排序需求用一个「排序键」链表（`PathKey`，由 `EquivalenceClass` 与方向/空值顺序组成）来表达：`root->group_pathkeys` 是满足 GROUP BY 所需的顺序，`sort_pathkeys` 是最终输出所需的顺序，`distinct_pathkeys` 是 DISTINCT 去重所需的顺序。路径会标注它满足哪些 `pathkeys`，从而让上层能判断「这个路径的输出已经是我需要的顺序了」。取数比例 `tuple_fraction` 是一个「大概需要读多少行才够」的估计：0 表示只要第一行（如 `LIMIT 1` 或游标只取一行），1.0 表示要全部；`standard_planner` 根据 cursor 选项（`CURSOR_OPT_FAST_PLAN`）或 LIMIT 计算它，并传给路径选择。它偏好「启动快」的路径（例如小 `LIMIT` 时更倾向于索引扫描的嵌套循环而不是全表的哈希连接）。

### 从 Query 到 Plan 的类型链条

整条链上有四类主要结构，它们一个比一个更「物理」：`Query`（分析/改写后的查询树：targetList、rtable、jointree、groupClause、havingQual、sortClause、limitCount 等，仍未决定任何执行方式）；`Path`（候选访问方案：SeqScan、IndexScan、NestLoop、HashJoin、Aggregate 等，每种带代价、行数、启动代价等估计，还有「输出的排序」「并行度」等信息）；`Plan`（选定的执行计划节点，与 Path 类型对应，但只保留选定的细节：例如一个 IndexScan 计划节点带着索引 OID、扫描键列表、扫描方向）；`PlannedStmt`（一次执行请求：plan 树 + 范围表 + 参数表 + 子计划 + 查询类型）。规划器的工作就是把第一种一步步变成最后一种。

### 几个贯穿各阶段的辅助结构

`RelOptInfo` 是路径生成的载体：它记录一个关系的行数估计（`rows`）、页面数、目标列表、候选路径 `pathlist`，以及「已经由哪里提供了哪些排序」之类。`PathTarget`（本层要输出的列与表达式）从 `processed_tlist` 派生，并随每层向上传递。`EquivalenceClass` / `PathKey` 表达「哪些列相等」「按什么规则排序」—— 这些决定了上层能否复用已经排好序的路径。`Param` 是规划时对「运行期才知道的值」的占位：来自外层的相关变量、来自 PREPARE 的参数、来自子计划的结果（`PARAM_EXEC`）；它们由 `PlannerGlobal` 的 `paramExecTypes` 记录类型。至此，规划里的「数据」主要就是这些树与表。

## 机制是什么



`planner` 是公开分派入口，可由 `planner_hook` 接管，否则调用标准流程；`standard_planner` 建立一次规划共享的 `PlannerGlobal`，配置并行安全、候选路径策略和目标取数比例，再递归规划查询层。每层由 `PlannerInfo` 保存本层 Query、关系与路径状态，`PlannerGlobal` 聚合跨层子计划、参数、权限与关系信息。

本页聚焦编排边界：`subquery_planner` 做每个 Query 层的一次性预处理并进入上层规划，`query_planner` 负责基本扫描/连接关系路径，调用者继续处理聚合、排序等上层需求。不讨论索引匹配、连接枚举算法或具体执行器节点语义；这些由对应机制负责。

优化的本质是「把一条声明式的查询，翻译成执行器可执行的物理操作序列」，而这个翻译必须面对两个自由度：查询的嵌套（每个子查询要单独规划）与连接/访问方式的选择（每层都有多个候选）。核心里因此有两套状态在流转：一种沿「层」保持——每层 Query 有自己的 PlannerInfo；一种沿「整条语句」保持——共享的 PlannerGlobal。然后规划被分成「先生成基础关系（FROM）的路径」与「再按需求加 GROUP/ORDER 等上层路径」两段。

优化的本质是「把一条声明式的查询，翻译成执行器可执行的物理操作序列」，而这个翻译必须面对两个自由度：查询的嵌套（每个子查询要单独规划）与连接/访问方式的选择（每层都有多个候选）。核心里因此有两套状态在流转：一种沿「层」保持——每层 Query 有自己的 PlannerInfo；一种沿「整条语句」保持——共享的 PlannerGlobal。然后规划被分成「先生成基础关系（FROM）的路径」与「再按需求加 GROUP/ORDER 等上层路径」两段。

这一层的「机制」也可以看成一条流水线：每一道工序只做一件事——把某种查询结构翻译成另一种，或者给某个关系补上一批候选路径。流水线两端的约束不同：前端是怎么理解 SQL（由解析与重写决定），后端是怎么执行（由执行器的节点类型决定）。优化器就处在中间，它对每个阶段说「这一步该做什么」，并把结果交给下一步。

## 怎么实现的



1. `planner` 调用 hook 或 `standard_planner`，并在返回后报告 plan id；hook 需遵守输入树可能被原地改写的约定。
2. `standard_planner` 初始化 `PlannerGlobal`（子计划、关系表、参数类型、分区目录等），由 cursor 选项计算 `tuple_fraction`，并基于命令类型、并行 hazard 和 GUC 初始化并行状态及路径策略掩码。
3. 调用 `subquery_planner` 创建 `PlannerInfo`，设置 `parent_root`、层级、当前内存上下文与本层集合；CTE、RTE、子链接、表达式等按次序预处理，随后进入 `grouping_planner`。
4. `grouping_planner` 经 `query_planner` 获取基础连接的 `RelOptInfo`，再构造上层关系与路径；子查询递归使用共享 `PlannerGlobal`，父子 `PlannerInfo` 以参数项传递相关引用。
5. 顶层从 `UPPERREL_FINAL` 取最优分数路径，用 `create_plan` 变为 Plan；滚动游标必要时加 Materialize，再完成参数、引用与全局表收集，封装为 `PlannedStmt`。
6. 若创建过程报错，当前规划内存上下文负责回收；正常完成时关闭分区目录并调用 shutdown hook。规划本身在后端单次语句上下文中执行，不以锁来保护这些 PlannerInfo 局部结构。

实现上的一个要点是「规划过程是对树的多次重写」：预处理几步把 Query 树从 SQL 的表达形态改写成更容易规划的形式（上拉子查询消除嵌套、展开继承、折叠常量、把 HAVING 下推等等）；上层路径则是不断创建新的 RelOptInfo，每个都带着一个候选路径列表，加入路径时通过 `add_path` 比较代价并淘汰被支配的路径。

另一个要点是「内存上下文即生命周期」：规划的临时状态（PlannerInfo、RelOptInfo、Path、表达式树）大部分分配在语句的内存上下文里；规划结束时这些都被丢给执行阶段去用（Path 是临时的，Plan 与它的支持结构——targetlist、参数表、子计划——才是要留给执行器的）。跑起来后被引用的结构会被复制到持久/更长命的内存里，这部分由后续的、与执行计划准备有关的代码负责。

实现上的一个要点是「规划过程是对树的多次重写」：预处理几步把 Query 树从 SQL 的表达形态改写成更容易规划的形式（上拉子查询消除嵌套、展开继承、折叠常量、把 HAVING 下推等等）；上层路径则是不断创建新的 RelOptInfo，每个都带着一个候选路径列表，加入路径时通过 `add_path` 比较代价并淘汰被支配的路径。

另一个要点是「内存上下文即生命周期」：规划的临时状态（PlannerInfo、RelOptInfo、Path、表达式树）大部分分配在语句的内存上下文里；规划结束时这些都被丢给执行阶段去用（Path 是临时的，Plan 与它的支持结构——targetlist、参数表、子计划——才是要留给执行器的）。跑起来后被引用的结构会被复制到持久/更长命的内存里，这部分由后续的、与执行计划准备有关的代码负责。

实现上还有一个贯穿全程的要点：**一切都在内存里、在一个查询级别的内存上下文里**。规划的产物（Path 树、RelOptInfo 等）用起来之后大部分被释放，真正留下的只有最终的 Plan 与支持它的结构。因此即使规划用了大量临时结构，也不会在会话的内存里不断累积。

再有就是「每一层的输入是 Query 树，输出是一个路径」。`subquery_planner` 在处理一个子查询时会递归地调用自己（通过 `SS_process_sublinks` 等），并把子查询产生的参数与外层联系起来（`root->parse->hasSubLinks` 标志、`PlannerGlobal` 里的子计划）。

## 一次操作里数据怎么变


### 进入 `subquery_planner`

`standard_planner` 准备好全局状态后，调 `subquery_planner(glob, parse, NULL, false, tuple_fraction)`。它执行本层 Query 的预处理，大致按以下次序（每一步都是对 `Query` 的一次改写，把它变得更「可规划」）：
1. **上拉子查询**：`pull_up_subqueries` 把 FROM 中的简单子查询（如 `FROM (SELECT ... FROM t) s`）提升到外层，让连接能在外层规划（否则子查询只能当作一块黑盒关系）。不是所有子查询都能上拉：含聚合、DISTINCT、LIMIT、集合运算或有 volatile 函数的要保留。
2. **展开继承与分区**：`expand_inherited_rtentry` / 分区裁剪相关的步骤把继承表/分区表展开成可规划的关系（可能由裁剪器去掉一些分区）。
3. **处理 CTE 与子链接**：CTE 可能被物化（`SS_process_ctes`），子链接则交给 `SS_process_sublinks` 处理成子计划（交给 `SubLink` → `SubPlan`，并在之后变成 `PARAM_EXEC` 的初始化子计划）。
4. **常量折叠与表达式化简**：`eval_const_expressions`、`simplify_boolean_expression` 等，把能算的算掉、把恒真恒假的条件删掉。
5. **其它变换**：HAVING 条件下推为 WHERE（`preprocess_expression` + `reduce_outer_joins`）、窗口/集合运算的处理、`LIMIT/OFFSET` 的处理等。
预处理完成后，若有上层的需求（聚合、分组、窗口、排序等），走 `grouping_planner`；没有则直接得到基础关系的路径。

### `grouping_planner` 的各层

`grouping_planner(root, tuple_fraction)` 先对基础关系调 `query_planner`，得到「FROM 子句的结果」（基表与它们的连接）的最终路径（`RelOptInfo *final_rel`）。然后它按需求逐层：
- **分组／聚合**：若 Query 有 GROUP BY 或聚合函数，调 `create_grouping_paths(root, current_rel, grouped_rel, target, havingQual, &agg_costs, ...)`。它生成三种聚合路径（排序、哈希、混合）、并行聚合、分组聚合，并把结果放到 `grouped_rel` 的 `pathlist`；`current_rel = grouped_rel`。
- **窗口函数**：调用 `create_window_paths` 为 `windowFuncs` 建窗口路径。
- **DISTINCT**（非 DISTINCT ON）：`create_distinct_paths`。
- **ORDER BY**：`create_ordered_paths`，若无排序需求可直接跳过。
- **LIMIT／OFFSET**：`create_limit_paths` 做 final 层的处理。
- **FOR UPDATE** 等也存在相应处理。
每层产出的是一个新的 `RelOptInfo`（上层关系），它的 `pathlist` 是当前层候选路径；最后对本层查询取 `upper_targets[UPPERREL_FINAL]`。

### 选初始路径与收尾

`standard_planner` 拿到本层的最终路径（`root->upper_targets[UPPERREL_FINAL]` 选中或者 `cheapest_total_path`），调 `create_plan(root, best_path)`：递归遍历该 Path，每个节点类型用一个 `create_*_plan` 把它变成 `Plan`（例如 `create_seqscan_plan`、`create_indexscan_plan`、`create_nestloop_plan`、`create_agg_plan`…）。在转换过程中：

- 每个 `Plan` 的 `targetlist` 从路径的目标列表处理（`build_path_tlist`）；
- 并行相关的信息（`parallel_aware`、动态共享内存参数）被记录；
- 相关变量（`PARAM_EXEC` 的 Vars）按需要注册为 `Param`；
- 子计划（子链接的初始化计划）通过 `pushdown` 或 `PARAM_SUBLINK` 接入。

随后 `finalize_plan(glob, plan)`：遍历计划树收集执行器需要的参数引用、给每个节点填 `plan->extParam`/`allParam`、把子计划（`glob->subplans`）与参数列表（`glob->paramExecTypes`）整理进 `PlannedStmt`。最后 `standard_planner` 把 `PlannedStmt` 的字段填满（`commandType`、`canSetTag`、`rtable`、`numParams`、`planId` 等），关闭打开的 `partition_directory`，清理本层 `PlannerInfo`、返回结果。若中途 `ereport(ERROR)` 抛出，规划所在的内存上下文被销毁，所有临时结构一起回收 —— 规划状态不需要也不能跨错误保留。

## 边界与常见误解


- 以为优化器是「一次遍历决定所有事」：它是多阶段、多层（每层 Query 一个 PlannerInfo）的变换与路径比较；每一步改写 Query 树、生成候选路径、剪枝。
- 以为只有一层 PlannerInfo：嵌套查询（子查询、CTE、子链接）每层各有一个 PlannerInfo，parent_root 把它们串起来。
- 以为 PlannerGlobal 与 PlannerInfo 是同一件事：前者是整条查询共享的（子计划、参数、依赖、分区目录），后者是每层局部的。
- 以为 query_planner 会处理 GROUP BY / ORDER BY：不，它只规划 FROM 子句（基表 + 连接）；排序、分组、去重等上层需求由 grouping_planner 的 upper rel 处理。
- 以为 tuple_fraction 只影响 LIMIT：它也受游标选项影响（FAST_PLAN 时按首若干行）；它确实是通过偏好启动快的路径来影响选择的。
- 以为 planner 一定会走 standard_planner：扩展可以设置 planner_hook 接管（先做自己的变换，再调或不调 standard_planner）。
- 以为规划中改写的 Query 是原样的：不，hook 的约定就说输入树可能被原地改；仿写 hook 时要留意这一约定。
- 以为规划会加锁保护表结构：规划拿的是 catalog 的快照/系统缓存，不拿表或页的锁；表结构在规划期间可能被别的会话 DDL 改动（由失效机制处理）。
- 以为 PG 一定有遗传算法（GEQO）用于连接顺序：只有连接数多于阈值（geqo_threshold）或用 GEQO_ON、GEQO_FORCE_ON 时才用；普通连接是动态规划。
- 以为规划失败会留下半成品：不会，规划在语句级内存上下文里，错误时整个上下文被销毁。

## 关键取舍


- **源码事实：**全局状态拆在 `PlannerGlobal`，每个查询层另建 `PlannerInfo` 并保留父指针。**架构推论：**这种划分避免把嵌套查询的局部关系建模混入一份状态，同时让参数和子计划在最终计划中汇总；若每层各自独立全局状态，跨层 PARAM_EXEC 和子计划编号需额外合并。
- **源码事实：**`tuple_fraction` 对快速启动游标采用配置比例，普通查询按取全量处理，并传入最终路径选择。**架构推论：**同一候选集可按“先出若干行”或总成本作不同偏好；完全忽略消费模式会损失游标首行响应，始终按首行优化则可能牺牲全量吞吐。

- **PlannerGlobal + PlannerInfo 两级状态**：既共享跨层信息（参数、子计划、依赖）又不混淆各层局部关系；代价是代码必须在两个层次之间来回取字段。
- **查询树重写式预处理**：上拉子查询、下推条件、展开继承，这能发现更多等价计划；代价是这些变换本身有复杂度与出错风险。
- **路径与计划分离**：Path 是「候选」，Plan 是「决定」，中间有 `create_plan` 的转换；这样候选路径能用较窄的结构比较性价比，而不是先生成完整 Plan。
- **按需求逐层加 upper rel**：GROUP/WINDOW/DISTINCT/ORDER 各有自己的一层路径；代价是层与层之间要传播各种「已经满足的排序」「下界」性质。
- **CURSOR_FAST_PLAN 与 tuple_fraction**：为交互游标偏好低启动代价；代价是可能选出对全量吞吐更差的计划。
- **规划内存由语句上下文回收**：失败即整体回收、无需补偿；代价是任何需要跨到执行器的结构必须显式拷贝。

## 源码落点



| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `src/backend/optimizer/plan/planner.c` | `planner` | hook/标准实现分发及规划结果 plan id 上报 |
| `src/backend/optimizer/plan/planner.c` | `standard_planner` | 初始化全局状态，选择最终路径并组装 `PlannedStmt` |
| `src/backend/optimizer/plan/planner.c` | `subquery_planner` | 为一个 Query 层建立 `PlannerInfo`、完成预处理并调度 grouping planner |
| `src/backend/optimizer/plan/planmain.c` | `query_planner` | 建立基本关系与连接信息，产出顶层连接 `RelOptInfo` |

- `src/backend/optimizer/plan/planner.c`：`planner`、`standard_planner`、`subquery_planner`、`grouping_planner`、`create_grouping_paths`、`create_ordered_paths`。
- `src/backend/optimizer/plan/planmain.c`：`query_planner`、`make_one_rel` 的调用。
- `src/backend/optimizer/plan/createplan.c`：`create_plan` 与各类 `create_*_plan`。
- `src/backend/optimizer/plan/subselect.c` 等：子链接子计划的处理。
- `src/include/nodes/pathnodes.h`：`PlannerGlobal`、`PlannerInfo`、`RelOptInfo`、`Path` 等结构；`src/include/nodes/plannodes.h`：`PlannedStmt`、`Plan` 与各节点类型。
- `src/include/nodes/parsenodes.h`：`Query` 与 `RangeTblEntry`。

- `src/backend/optimizer/plan/planner.c`：`planner`、`standard_planner`、`subquery_planner`、`grouping_planner`、`create_grouping_paths`、`create_ordered_paths`。
- `src/backend/optimizer/plan/planmain.c`：`query_planner` 与 `make_one_rel` 的调用。
- `src/backend/optimizer/plan/createplan.c`：`create_plan` 与各类 `create_*_plan`。
- `src/backend/optimizer/plan/subselect.c` 等：子链接子计划的处理。
- `src/include/nodes/pathnodes.h`：`PlannerGlobal`、`PlannerInfo`、`RelOptInfo`、`Path` 等结构；`src/include/nodes/plannodes.h`：`PlannedStmt`、`Plan` 与各节点类型。
- `src/include/nodes/parsenodes.h`：`Query` 与 `RangeTblEntry`。

## 参考



- [PostgreSQL 文档：查询规划器](https://www.postgresql.org/docs/current/planner-optimizer.html) —— 规划器在执行前选择查询计划
- [PostgreSQL 源码：planner.c](https://github.com/postgres/postgres/blob/master/src/backend/optimizer/plan/planner.c) —— 全局/逐层规划流程

- [PostgreSQL 源码：planner.c](https://github.com/postgres/postgres/blob/master/src/backend/optimizer/plan/planner.c)
- [PostgreSQL 源码：planmain.c](https://github.com/postgres/postgres/blob/master/src/backend/optimizer/plan/planmain.c)
- [PostgreSQL 文档：使用 EXPLAIN](https://www.postgresql.org/docs/current/using-explain.html)
- [PostgreSQL 文档：规划器的工作原理](https://www.postgresql.org/docs/current/planner-optimizer.html)

- [PostgreSQL 源码：planner.c](https://github.com/postgres/postgres/blob/master/src/backend/optimizer/plan/planner.c)
- [PostgreSQL 源码：planmain.c](https://github.com/postgres/postgres/blob/master/src/backend/optimizer/plan/planmain.c)
- [PostgreSQL 文档：使用 EXPLAIN](https://www.postgresql.org/docs/current/using-explain.html)
- [PostgreSQL 文档：规划器的工作原理](https://www.postgresql.org/docs/current/planner-optimizer.html)

## 与主核 / AI 的关系


这是 PostgreSQL 查询优化器的协调层。与主核查询优化能力只有概念层面的“查询树到候选执行方案”对应关系，不等同于主核的 SQL 执行规划实现；暂无直接 AI 对应。

查询规划器是一座状态机工厂：它把「声明式描述」翻译成「可执行树」，过程中反复用代价比较来决定保留哪些路径。它的核心经验 — 分层状态（全局 vs 局部）、逐层改写、候选与决定分离、选中后才生成执行结构 — 对任何「编译式」的 AI 系统同样适用（例如把用户意图编译成工具调用计划时，常需要这样的多级表示与剪枝）。


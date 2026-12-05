---
project: timescaledb
feature: planner-hook-chain
title: Planner 钩子链与 hypertable 展开
page_type: feature
schema_version: 1
refs:
  - path: src/init.c
    symbols: [_PG_init, _planner_init, cleanup_on_pg_proc_exit]
  - path: src/planner/planner.c
    symbols: [timescaledb_planner, timescaledb_set_rel_pathlist, timescaledb_get_relation_info_hook, ts_classify_relation, expand_all_hypertables, rte_should_expand, _planner_init]
  - path: src/planner/expand_hypertable.c
    symbols: [ts_plan_expand_hypertable_chunks, should_order_append, get_chunks, timebucket_annotate, ts_plan_expand_timebucket_annotate]
  - path: src/hypertable_restrict_info.c
    symbols: [ts_hypertable_restrict_info_create, ts_hypertable_restrict_info_add, ts_hypertable_restrict_info_get_chunks, dimension_restrict_info_open_create]
  - path: src/planner/constify_now.c
    symbols: [ts_constify_now, constify_now_expr, make_now_const]
---
## 一句话职责

在 `_PG_init` 里接管 PostgreSQL 的四个 planner 钩子，把一张超表在规划期展开成若干个 chunk 的 `Append` 关系，并在展开前用 WHERE 条件把不可能命中的 chunk 排除掉。

## 机制是什么

TimescaleDB 作为扩展，**没有自己的 planner**。它能做的一切规划优化，都必须挂在 PostgreSQL 已经预留的钩子上。`src/init.c` 的 `_PG_init` 就是这套挂载的总闸：它按固定顺序调用一串 `_xxx_init()`，其中 `_planner_init()` 一次性接管四个钩子。

这四个钩子的分工是理解全篇的骨架（`planner.c` 的 `_planner_init` 逐行对上）：

- `planner_hook` → `timescaledb_planner`：整个 `planner()` 的替代品，可以改 `Query` 树、可以调原 planner，是唯一「能改变查询本身」的入口。
- `set_rel_pathlist_hook` → `timescaledb_set_rel_pathlist`：每处理一个 `RelOptInfo` 调一次，超表在这里被展开成 chunk 的继承关系。
- `build_simple_rel_hook` → `timescaledb_get_relation_info_hook`：构造 `RelOptInfo` 时可插入自定义 `reloptinfo` 私有数据。
- `create_upper_paths_hook` → `timescaledb_create_upper_paths_hook`：在 `GROUP BY` / `DISTINCT` / `ORDER BY` 这些「上层」算子处加路径——SkipScan 与 vector agg 都挂在这。

挂载方式一律是「保存前驱 + 自己接管」，`_planner_fini` 则逐行还原。这套 prev 链是 PG 扩展的基本礼仪：不还原就会在 `DROP EXTENSION` 之后留下悬空指针。

`_PG_init` 本身还有两处值得抄的细节。第一，它调 `ts_extension_check_version(TIMESCALEDB_VERSION_MOD)` 与 `ts_extension_check_server_version()`，再 `ts_bgw_check_loader_api_version()`——**在任何初始化之前先校验版本**，因为「函数被错误的扩展版本调用」是 PG 扩展最常见的崩溃来源。第二，它用 `static bool init_done` 做幂等，注释说「We can call _PG_init() several times if we do an eager load」。最后它调 `on_proc_exit(cleanup_on_pg_proc_exit, 0)` 注册清理，而 `cleanup_on_pg_proc_exit` 里的注释明确要求「Order of items should be strict reverse order of _PG_init」——初始化顺序与清理顺序必须严格互反。

展开的实际工作分两步。第一步在 `timescaledb_set_rel_pathlist` 里：`ts_classify_relation` 把一个 `RelOptInfo` 分类成超表 / chunk / 普通表 / 连续聚合视图等，如果 `rte_should_expand(rte)` 为真就调 `expand_all_hypertables`——注意它展开的是**查询里所有**超表，而不只是当前这个。代码注释解释了为何选这个点：

> We're going to expand all hypertables in the query when this hook is called for one of them. This control flow is somewhat unexpected, but unfortunately this is the best point available for some calculations, given the Postgres hook call sequence. Namely, we need a point where all hypertables are already expanded, but no paths are created yet, to update the PlannerInfo.total_table_pages which influences the index path cost.

这段话把扩展开发的核心约束说透了：**钩子给你的是「时机」，不是「语义」**，选哪个钩子取决于你需要信息在什么状态。

第二步是 `ts_plan_expand_hypertable_chunks`，注释写「Inspired by expand_inherited_rtentry but expands a hypertable chunks into an append relation」——它是 PG 继承展开的仿写版。流程是：

1. 用 `collect_quals_walker` 走整棵 `jointree` 收集 WHERE 条件（`CollectQualCtx` 里同时存 `restrictions`、`all_quals`、`propagate_conditions` 与 `join_level`）；
2. 若 `join_level` 不归零就 `Assert` 挂掉（注释「check join_level bookkeeping is balanced」）；
3. 有 `propagate_conditions` 就 `propagate_join_quals` 把上层条件下推；
4. 调 `get_chunks` 拿到最终 chunk 数组；
5. 按 `find_inheritance_children` 的顺序（`chunk_cmp_chunk_reloid` 按 oid 升序）排序，注释明说「This is mostly needed to avoid test reference changes」；
6. 为每个 chunk 建 `RelOptInfo` 并挂进 `Append`。

第 4 步里真正的裁剪是 `ts_hypertable_restrict_info_get_chunks`。它的第一段逻辑就很有意思：遍历所有维，把 `dimension_restrict_info_is_trivial(dri)` 为真的维**从数组里挤出去**，剩下的维才算「有约束」。如果挤完一个不剩，说明查询对分区空间没有任何限制，直接 `ts_chunk_get_chunk_ids_by_hypertable_id` 全量枚举；否则 `gather_restriction_dimension_vectors` 按维查切片，再求交。

`should_order_append` 是另一条独立的优化路径：只有当 `ts_guc_enable_optimizations`、`ts_guc_enable_ordered_append`、`ts_guc_enable_chunk_append` 三个开关都开、查询带 `sortClause`、且超表只有一个维时，才尝试把 `ORDER BY` 下推到每个 chunk 的 `IndexScan` 上，再用 `MergeAppend` 合并——注释写「only do this optimization for hypertables with 1 dimension and queries with an ORDER BY clause」。

## 怎么实现的

`timescaledb_planner` 是入口，它的结构是一个 `PG_TRY` 包着整段逻辑，说明这里预期会抛错（`ereport` 是长跳转）。它先处理两件事：

- `IsAbortedTransactionBlockState()` 时直接 `ERROR`，错误信息照抄 PG 的「current transaction is aborted, commands ignored until end of transaction block」——因为 plpgsql 过程里确实可能走到这条路径。
- `planner_hcache_push()` 压一层 planner 级缓存，并为顶层调用创建 `ts_baserel_info`（`BaserelInfo_create`）。注释解释了用 `reset_baserel_info` 标志的原因：「The calls to timescaledb_planner can be recursive (e.g. when evaluating an immutable SQL function at planning time). We want to create and destroy the per-query baserel info table only at the top-level call」。

然后它在不调用 PG planner 的「影子 PlannerInfo」里跑 `preprocess_query`——这是一种常见技巧：拿一个只填了必要字段的 `PlannerInfo`（`glob.boundParams` 有，`parse` 有）来跑自己的预处理，不干扰真正的规划状态。

`ts_hypertable_restrict_info_create` / `ts_hypertable_restrict_info_add` 负责把 WHERE 条件转成「每维一个区间」。开维用 `dimension_restrict_info_open_create`，它只初始化 `lower_strategy` / `upper_strategy` 为 `InvalidStrategy`——也就是说「没有约束」是一个显式状态，而不是「NULL 表示没有」。`ts_hypertable_restrict_info_add` 对每个 `OpExpr` 判断操作符类型（`<` / `>` / `=` / `!=` 等）和常量落在哪侧，累积成 `[lowest, highest]` 区间。

`timebucket_annotate` 与 `ts_plan_expand_timebucket_annotate` 处理一种特殊情况：`WHERE time > time_bucket(...)` 这类条件对 chunk 排除没用（因为 `time_bucket` 的输出不是可比较的时间点），但可以推导出一个更松的时间比较。`expand_hypertable.c` 里的 `get_simplified_restrictions` 就干这件事——注释写「Some time conditions are not directly applicable for the chunk exclusion, but imply a simpler time comparison condition which can be used for hypertable expansion. Return a list of any simplified restrictions we could build」。这套「宽松上界」既保证了不误杀 chunk，又让排除生效。

`ts_constify_now` 是另一个小而关键的优化：把 `now()` 在规划期折成常量。`constify_now_expr` 判断表达式是否是可折的 `now()` 调用，`make_now_const` 造常量节点。它的价值在于「让 chunk 排除在规划期完成」——如果 `now()` 是 `STABLE` 不折，运行时才知道时间点，排除就只能靠 `runtime_exclusion` 兜底。

## 关键取舍

**源码事实：** `src/init.c` 的 `cleanup_on_pg_proc_exit` 里有注释「Order of items should be strict reverse order of _PG_init. Please document any exceptions.」；`_PG_init` 先调三个版本校验函数再初始化，并用 `static bool init_done` 防重入；`src/planner/planner.c` 的 `_planner_init` 依次接管 `planner_hook`、`set_rel_pathlist_hook`、`build_simple_rel_hook`、`create_upper_paths_hook` 四个钩子并把前驱存进 `prev_*` 变量，`_planner_fini` 逐行还原；`timescaledb_set_rel_pathlist` 里有一段「This control flow is somewhat unexpected, but unfortunately this is the best point available」的自白；`ts_hypertable_restrict_info_get_chunks` 用 `dimension_restrict_info_is_trivial` 把无约束维挤出数组。

**架构推论：** 扩展能做的优化上限由「钩子暴露的信息」决定，不由扩展本身的聪明程度决定。TimescaleDB 之所以要在 `set_rel_pathlist` 里展开**所有**超表，是因为它需要一个「全部展开完毕、尚未生成路径」的时刻去改 `total_table_pages`——PG 没给这个时刻专门的钩子，只能借这个最接近的。

**架构推论：** 「挂载 + 还原前驱」这套 prev 链让多个扩展可以叠加，但也意味着**任意扩展的顺序都可能改变行为**。TimescaleDB 的防御是 `valid_hook_call()`：`ts_extension_is_loaded_and_not_upgrading() && planner_hcache_exists()` 两个条件都满足才干活，否则直接透传给前驱。这比假设「我一定被正确加载」安全得多。

**架构推论：** 在规划期把 `now()` 折成常量，是拿「同一查询在跨 `now()` 边界时计划不可复用」换「chunk 排除能在规划期完成」。这是典型的**正确性代价极低、收益极高**的折中——`now()` 本来就在一条语句内固定（PG 的 `now()` 是事务起始时间），折成常量不改变语义。

**架构推论：** `restrict_info` 把「无约束」显式建模为一个 `trivial` 状态，而不是靠「区间是 `[-inf, +inf]`」隐式表达。显式状态的好处是可以直接跳过该维的所有计算——在一次规划里这一点开销乘以维数、乘以嵌套查询层数是相当可观的。

**而有一处主核明显更强：** 规划决策的可解释性。。 主核 `engine/db/` 的 `exec_cost_decide` 与 `exec_explain` 把「为什么选这条路径、代价怎么算」通过 `EXPLAIN` 输出，`catalog_stats.c` 保存了统计来源，agent 可以直接追问。TimescaleDB 的 chunk 排除结果只能从 `EXPLAIN` 的计划树形状（多少个 chunk 的 `Append`）反推，`ts_guc_debug_skip_scan_info` 这类调试 GUC 是零散的补丁而非统一的可观测面——`ts_hypertable_restrict_info_get_chunks` 到底排除了多少个 chunk、因为哪条条件排除的，没有结构化输出。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `src/init.c` | `_PG_init` | 扩展总初始化，先校验版本再挂钩子 |
| `src/init.c` | `_planner_init` | 一次性接管四个 planner 钩子 |
| `src/init.c` | `cleanup_on_pg_proc_exit` | 后端退出时按反向顺序还原 |
| `src/planner/planner.c` | `timescaledb_planner` | `planner_hook` 替代品，planner 级缓存与预处理 |
| `src/planner/planner.c` | `timescaledb_set_rel_pathlist` | `set_rel_pathlist_hook`，展开全部超表 |
| `src/planner/planner.c` | `timescaledb_get_relation_info_hook` | `build_simple_rel_hook`，注入 relopt 私有数据 |
| `src/planner/planner.c` | `ts_classify_relation` | 把一个 RelOptInfo 分类为超表/chunk/普通表 |
| `src/planner/planner.c` | `expand_all_hypertables` | 展开查询里所有超表 |
| `src/planner/planner.c` | `rte_should_expand` | 判断某个 RTE 是否还需要展开 |
| `src/planner/expand_hypertable.c` | `ts_plan_expand_hypertable_chunks` | 把超表展开成 chunk 的 Append |
| `src/planner/expand_hypertable.c` | `get_chunks` | 走 restrict info 拿最终 chunk 数组 |
| `src/planner/expand_hypertable.c` | `should_order_append` | 单维 + ORDER BY 时的有序 Append 判断 |
| `src/planner/expand_hypertable.c` | `timebucket_annotate` | 给 time_bucket 比较打标注 |
| `src/hypertable_restrict_info.c` | `ts_hypertable_restrict_info_create` | 按维建立约束收集器 |
| `src/hypertable_restrict_info.c` | `ts_hypertable_restrict_info_add` | 把 WHERE 条件累积成每维区间 |
| `src/hypertable_restrict_info.c` | `ts_hypertable_restrict_info_get_chunks` | 用区间求交出最终 chunk 集 |
| `src/hypertable_restrict_info.c` | `dimension_restrict_info_open_create` | 开维约束的初始状态（InvalidStrategy） |
| `src/planner/constify_now.c` | `ts_constify_now` | 规划期把 now() 折成常量 |
| `src/planner/constify_now.c` | `constify_now_expr` / `make_now_const` | 可折性判断与常量构造 |

## 参考

- [TimescaleDB 源码：planner.c](https://github.com/timescale/timescaledb/blob/main/src/planner/planner.c)
- [TimescaleDB 源码：expand_hypertable.c](https://github.com/timescale/timescaledb/blob/main/src/planner/expand_hypertable.c)
- [TimescaleDB 源码：hypertable_restrict_info.c](https://github.com/timescale/timescaledb/blob/main/src/hypertable_restrict_info.c)
- [TimescaleDB 官方文档：关于超表与 chunk 排除](https://docs.timescale.com/use-timescale/latest/query-data/advanced-analytic-queries/)
- [PostgreSQL 文档：Planner Hooks](https://www.postgresql.org/docs/current/planner-optimizer.html)

## 与主核 / AI 的关系

**扩展式时序 vs 自研内核，最大的结构性差别在「谁拥有 planner」。**

TimescaleDB 的规划能力**完全寄生**在 PostgreSQL 的钩子上。它能拿到的是 `PlannerInfo`、`RelOptInfo`、`Path`、`RestrictInfo` 这些 PG 内部结构，它的所有优化都必须表达成「PG 能理解的路径」——`Append`、`MergeAppend`、`CustomScan`、`Sort`。这带来一个隐性上限：**它不能改变 PG 的代价模型**。`should_order_append` 只能在「已经有序」的前提下把 Sort 拆到 chunk 层，它无法让 PG 相信「这个 Append 天然有序」而不加额外节点。同样的限制出现在 SkipScan 上：因为不能改 btree 搜索代码（那要打 PG 补丁），只能在外层套一层 CustomScan 反复 rescan。

主核 `engine/db/` 的 planner 是**自己的**。`query/exec_cost.c` 的 `exec_cost_decide` 与 `exec_scan.c` 的路径选择都在自己手里，想加「时序感知的扫描代价」直接改函数即可，不需要迁就别人的路径类型。代价是：主核没有 PG 那套成熟的 `Path`/`PathKeys`/`EquivalenceClass` 体系，等价的优化要自己造。

**第二处差别是「时机」的可得性。** TimescaleDB 必须在 `set_rel_pathlist` 这个特定时刻展开全部超表，因为只有那里「已展开、未生成路径」。主核在自己的 `exec_scan` 里可以任意安排阶段，不存在「借别人的时机」这回事。

**第三处差别是「可观测性」。** TimescaleDB 的排除结果只能通过 `EXPLAIN` 的计划形状间接观察；主核的 `exec_explain` 是自己写的，能把「排除了几个分区、命中哪个窗口、估算行数从哪来」直接打印成结构化文本。

对 agent 工程的启示有五条。其一，**钩子是可复用性的边界**：如果一个能力必须改宿主的内部实现才能做，那它注定只能做到八成。其二，**挂载必须配还原**，并且顺序严格互反——`_PG_init` 与 `cleanup_on_pg_proc_exit` 的注释应当照抄进任何长生命周期进程的初始化代码。其三，**校验前置**：版本不匹配就在第一行报错，比在深处崩溃便宜一百倍。其四，**幂等初始化**：`init_done` 标志是最廉价的防御。其五，**给「无约束」一个显式状态**（`trivial`），它比用哨兵值表达省下的是每一次判断的成本。

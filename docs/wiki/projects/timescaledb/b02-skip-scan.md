---
project: timescaledb
feature: skip-scan
title: SkipScan 跳跃扫描
page_type: feature
schema_version: 1
refs:
  - path: tsl/src/nodes/skip_scan/planner.c
    symbols: [tsl_skip_scan_paths_add, skip_scan_path_create, build_skip_qual, get_distinct_var, setup_index_plan, check_notnull_skipkey]
  - path: tsl/src/nodes/skip_scan/exec.c
    symbols: [skip_scan_begin, skip_scan_exec, skip_scan_update_key, skip_scan_rescan_index, skip_scan_switch_stage, tsl_skip_scan_state_create]
  - path: tsl/src/nodes/skip_scan/skip_scan.h
    symbols: [tsl_skip_scan_paths_add, tsl_skip_scan_state_create]
---
## 一句话职责

在 `SELECT DISTINCT` 类查询上，把一个「全表扫再排序去重」的计划改写成「每次取下一个更大的值、重扫索引」的跳跃扫描，把复杂度从 `k` 降到 `u × log k`。

## 机制是什么

`tsl/src/nodes/skip_scan/README.md` 把动机写得很清楚：`SELECT DISTINCT ON` 在 PG 里通常被规划成「排序 + `Unique`」或某种聚合，两种都要扫全表，哪怕不同值只有几个。如果有按去重列排好序的索引，就能改写成一个循环：

```sql
Custom Scan (SkipScan) on table
   ->  Index Scan using table_key_idx on table
       Index Cond: (key > NULL)
```

每轮把 `key > NULL` 换成 `key > 上一轮返回的值`，再重新开始底层 `IndexScan`。表有 `k` 行、`u` 个不同值、每个值重复 `r = k/u` 次时，跳跃扫描是 `u × log k`，全扫是 `k`；README 给出的判据是 `r > log k` 时跳跃扫描更快。

这套设计有三处非显然的地方。

**第一，它不改 PG 的 btree 代码，只在外层套 CustomScan。** README 专门留了一节讲「Postgres-Native Skip Scan」，提到上游也在做（当时未合并，最早 PG15），做法是「integrating this functionality into the btree searching code」，并断言「The two implementations should not interfere with each other」。这是扩展开发者的自觉：能做的事就在钩子里做完，不去假设宿主会改。

**第二，它保留了顶层的 `Unique` 节点。** README 承认「we could remove the top-level Unique node for the single chunk/normal table case we keep it so we don't need to support projection as postgres won't modify the SkipScan targetlist that way」。这是一个用少量冗余换掉一整类兼容性负担的决定——如果删掉 `Unique`，SkipScan 节点就要自己处理投影，而 PG 对 CustomScan 的 targetlist 改写规则并不友好。

**第三，多 chunk 时靠 `Merge Append` 合并每个 chunk 各自的 SkipScan。** README 里给了两个计划形态：单 chunk / 普通表是 `Unique → CustomScan(SkipScan) → IndexScan`；超表是 `Unique → Merge Append（Sort Key: chunk.dev_name）→ 多个 CustomScan(SkipScan) → 各自的 IndexScan`。也就是说 **dedup 被下推到每个 chunk 里**，chunk 之间靠 `Merge Append` 的有序归并再去重一次。这个结构让跳跃扫描天然适配 TimescaleDB 的存储模型。

执行期有一台状态机，`SkipScanStage` 枚举配 `skip_scan_switch_stage` 驱动。三个（加两个 NULL 处理分支）阶段是 `SS_NOT_NULL`、`SS_PREV_KEY`、`SS_VALUES`、`SS_NULLS_FIRST`、`SS_NULLS_LAST`，核心逻辑是**反复改写同一个 `ScanKey` 的 `sk_flags`、`sk_func`、`sk_strategy`**：

- `SS_NOT_NULL`：把所有 skip key 设成 `SK_ISNULL | SK_SEARCHNOTNULL`（只跳过 NULL，等于「从最小值开始」），`current_key` 归零；
- `SS_VALUES`：把 key 的 flags 清空（变成用 `sk_argument` 的等值/比较搜索），并把 `current_key` 之后那些 key 的 `sk_func` 从 `>` 换回 `=`（`BTEqualStrategyNumber`）——这一步为了 multikey 场景复位；
- `SS_PREV_KEY`：当前 key 搜完，把它设回 `NOT NULL`，`current_key--`，把上一个 key 的 `sk_func` 换成 `comp_funcs`（`>`）和 `comp_strategies`。

`skip_scan_switch_stage` 里每改一次 key 都置 `state->needs_rescan = true`，由 `skip_scan_rescan_index` 在取下一行前真正 `ExecReScan`。

## 怎么实现的

**规划侧**入口是 `tsl_skip_scan_paths_add`，它被挂在 `create_upper_paths_hook` 上（`SkipScanStage` 之外另有一个 `UpperRelationKind stage` 参数）。它做的第一件事是一个防御：

```c
/* Issue #10758: bail on skipscan when there is gating qual on top of it:
 * skipscan executor currently cannot apply gating qual/projection to its results */
if (root->hasPseudoConstantQuals)
{
    return;
}
```

这条注释值得单独记：SkipScan 执行器**不做投影、不做 gating qual**，所以任何「上层还有过滤条件」的场景必须整体放弃。这是「用 CustomScan 表达优化」的直接代价——PG 不会替你补投影。

接下来 `obtain_upper_distinct_path` 找到上层已有的 `UniquePath` 或 `AggPath`（代码里用 `UniquePathCompat` 兼容不同 PG 版本的路径类型），拿不到就直接返回（说明这个查询不是 DISTINCT 形态）。拿到之后遍历 `input_rel->pathlist`，对每条子路径做两项资格判断：

- 若是 `UniquePathCompat`，要求 `pathkeys_contained_in(dpinfo.unique_path->pathkeys, subpath->pathkeys)`——子路径必须已按去重键有序；
- 若是 `AggPath`（`DISTINCT` 聚合形态），注释写「AggPath with distinct aggs may not be sorted, but the input into distinct aggs needs to be sorted」，判断对象换成聚合的输入。

通过后 `skip_scan_path_create` 造一条新路径，`build_subpath` 把底层路径包进 SkipScan 子计划，`setup_index_plan` 找到可用的 `IndexScan` / `IndexOnlyScan`。`get_distinct_var` 从 `Unique` 的 targetlist 反查去重列。`build_skip_qual` 造出那个「初始为 `key > NULL`」的 `ScanKey`。`check_notnull_skipkey` 是 NULL 语义的守门：如果索引是 `NULLS FIRST`，第一次「从最小开始」的搜索会先撞到一堆 NULL，语义就得特殊处理——这也是执行期需要 `SS_NULLS_FIRST` / `SS_NULLS_LAST` 两个阶段的来源。压缩 chunk 上还有 `get_compressed_index_path` 一条支路，对应 `ts_guc_enable_compressed_skip_scan`。

**执行侧**入口是 `skip_scan_begin`，它要在一片不确定里定位自己的 `ScanKey`。`SkipScanState` 里存的是**指向**子节点 `ScanKey` 数组的指针（`scan_keys` / `num_scan_keys` / `scan_desc`），因为 `IndexScanState` 和 `IndexOnlyScanState` 的字段名不同（`iss_ScanKeys` vs `ioss_ScanKeys`），所以 `begin` 里分两支把地址取出来。这之后才能改写 key。它还要处理「压缩 chunk 之上」的形态：`child_plan` 可能是 `columnar_scan`，此时 `state->idx` 要往下钻一层 `custom_ps`：

```c
else if (IsA(child_state, CustomScanState))
{
    Assert(ts_is_columnar_scan_plan(state->child_plan));
    state->idx = linitial(castNode(CustomScanState, child_state)->custom_ps);
}
```

`skip_scan_exec` 是一个「取一行 → 返回 → 记住上一行」的循环：取到行后调 `skip_scan_update_key` 把该行去重列的 datum 拷进 `skip_keys[i].prev_datum`（`datumCopy` 按 `distinct_by_val` / `distinct_typ_len` 决定深拷还是浅拷），写上 `sk_argument`，置 `needs_rescan`；下一轮 `skip_scan_fetch` 前先 `skip_scan_rescan_index`。`skip_scan_update_key` 里那个 `pfree(DatumGetPointer(...))` 之前有 `if (!prev_is_null && !distinct_by_val)` 的守卫——只有需要深拷的类型才需要释放，值类型直接覆盖。

`skip_scan_rescan_index` 里有一处很细节的优化：

```c
/* if the scan in the child scan has not been
 * setup yet which is true before the first tuple
 * has been retrieved from child scan we cannot
 * trigger rescan but since the child scan
 * has not been initialized it will pick up
 * any ScanKey changes we did */
if (*state->scan_desc)
{
    ExecReScan(&child->ps);
}
```

也就是说，**第一次 rescan 是免费的**：子扫描还没建 `ScanDesc`，它初始化时自然读到改写后的 key，不需要 `ExecReScan`。这省掉每个 SkipScan 的一次索引重新定位。

## 关键取舍

**源码事实：** `tsl/src/nodes/skip_scan/README.md` 把代价写成 `u × log k` vs `k`，判据 `r > log k`；`planner.c` 的 `tsl_skip_scan_paths_add` 开头有 `Issue #10758` 注释，明确「skipscan executor currently cannot apply gating qual/projection to its results」，命中 `root->hasPseudoConstantQuals` 就 return；`exec.c` 里 `skip_scan_update_key` 结尾无条件 `state->needs_rescan = true;` 并有注释「we need to do a rescan whenever we modify the ScanKey」；`skip_scan_switch_stage` 的 `SS_PREV_KEY` 分支用 `fmgr_info_copy(... &state->comp_funcs[i] ...)` 把等值函数换回比较函数；`skip_scan_rescan_index` 用 `if (*state->scan_desc)` 跳过首次 rescan。

**架构推论：** 「用 CustomScan 表达优化」的代价是**必须自己承担全部执行期语义**：投影、gating qual、NULL 排序、多 key 交互、rescan 生命周期，PG 一个都不帮你。`hasPseudoConstantQuals` 早退是这个代价最直白的体现——宁可放弃优化，也不做半对的事。

**架构推论：** 保留外层 `Unique` 是「用冗余节点换实现简单」的经典权衡。多一个节点意味着多一次元组传递，但它把「投影」这个和 SkipScan 正交的问题彻底隔离出去。

**架构推论：** 每个 chunk 各自 SkipScan + `Merge Append` 的结构，让「去重」这个操作在存储层（每 chunk）与规划层（归并）各做一次。这比「先全部扫出来再全局去重」在数学上更优，但依赖一个前提：`Merge Append` 的 sort key 必须与 SkipScan 的去重列一致，否则有序归并就白做了。

**架构推论：** 改写 `ScanKey` 而非重建 `ScanDesc` 是性能关键。`ExecReScan` 相对便宜（复用 `IndexScanState`），`index_beginscan` 贵得多。整个设计就是围绕「只动 key，不动 scan 骨架」展开的。

**而有一处主核明显更强：** 索引层的「跳跃」能力是原生的。。 主核 `engine/db/` 的 B-tree（`index/btree.c`）是自己实现的，去重扫描可以直接在索引遍历逻辑里做 `skip-to-next-distinct`，不需要在外层套一层 CustomScan、也不需要反复 `ExecReScan`。TimescaleDB 之所以只能套壳，是因为它不能改 PostgreSQL 的 `nbtsearch.c`——这正是「扩展式」与「自研内核」在算法可及性上的分水岭：**同一个优化，自研内核可以做到 O(u × log k) 且常数极小，扩展只能做到 O(u × log k) 但每步都要重建扫描状态。**

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `tsl/src/nodes/skip_scan/planner.c` | `tsl_skip_scan_paths_add` | 挂在 `create_upper_paths` 上的入口，含 gating qual 早退 |
| `tsl/src/nodes/skip_scan/planner.c` | `skip_scan_path_create` | 造一条 SkipScan 路径 |
| `tsl/src/nodes/skip_scan/planner.c` | `build_skip_qual` | 构造初始 `key > NULL` 的 ScanKey |
| `tsl/src/nodes/skip_scan/planner.c` | `get_distinct_var` | 从 Unique targetlist 反查去重列 |
| `tsl/src/nodes/skip_scan/planner.c` | `setup_index_plan` | 定位底层 IndexScan / IndexOnlyScan |
| `tsl/src/nodes/skip_scan/planner.c` | `check_notnull_skipkey` | NULLS FIRST 语义的资格检查 |
| `tsl/src/nodes/skip_scan/exec.c` | `skip_scan_begin` | 取出指向子节点 ScanKey 的指针 |
| `tsl/src/nodes/skip_scan/exec.c` | `skip_scan_exec` | 取行 → 更新 key → 置 rescan |
| `tsl/src/nodes/skip_scan/exec.c` | `skip_scan_update_key` | 把上一行去重列写进 sk_argument |
| `tsl/src/nodes/skip_scan/exec.c` | `skip_scan_switch_stage` | 阶段状态机，改写 sk_flags/sk_func/sk_strategy |
| `tsl/src/nodes/skip_scan/exec.c` | `skip_scan_rescan_index` | 首次免 rescan 的索引重启 |
| `tsl/src/nodes/skip_scan/exec.c` | `tsl_skip_scan_state_create` | CustomScanState 构造与 methods 绑定 |
| `tsl/src/nodes/skip_scan/skip_scan.h` | `tsl_skip_scan_paths_add` / `tsl_skip_scan_state_create` | 跨文件声明 |

## 参考

- [TimescaleDB 源码：skip_scan planner.c](https://github.com/timescale/timescaledb/blob/main/tsl/src/nodes/skip_scan/planner.c)
- [TimescaleDB 源码：skip_scan exec.c](https://github.com/timescale/timescaledb/blob/main/tsl/src/nodes/skip_scan/exec.c)
- [TimescaleDB 源码：skip_scan README](https://github.com/timescale/timescaledb/blob/main/tsl/src/nodes/skip_scan/README.md)
- [PostgreSQL CommitFest：Skip Scan 提案](https://commitfest.postgresql.org/32/1741/)
- [TimescaleDB 官方文档：DISTINCT 查询优化](https://docs.timescale.com/use-timescale/latest/query-data/advanced-analytic-queries/)

## 与主核 / AI 的关系

**扩展式时序 vs 自研内核，SkipScan 是「算法同样、代价不同」的最好例证。**

数学上两边是同一个优化：用有序索引的「下一个更大值」跳过重复。差别全在**每跳一步要付多少常数开销**。TimescaleDB 的每一步是：改写 `ScanKey` 结构体的四个字段 → 置 `needs_rescan` → 下一轮 `ExecReScan` → 底层 `IndexScan` 重新 `_bt_first` 定位。Rescan 会释放并重建 tuple 缓冲区、重置扫描方向、重跑 scankey 预处理。主核的 B-tree 是自持的（`engine/db/src/index/btree.c`），它可以在一次扫描循环里就完成「跳过了多少个相同 key、落到下一个不同 key」，不需要任何状态重建——因为「重新定位」这件事在它自己的页遍历代码里只是一次 `btree_search` 递归。

**第二处差别是「表达能力」。** TimescaleDB 的 SkipScan 因为不能做投影和 gating qual，遇到 `root->hasPseudoConstantQuals` 就必须整体放弃；主核是自己写执行器，投影与过滤可以在同一个节点内完成，资格条件宽松得多。

**第三处差别是「多列去重」。** TimescaleDB 用 `SkipScanStage` 状态机在单 key 与多 key 之间来回切换 `sk_func` / `sk_strategy`（`SS_VALUES` → `SS_PREV_KEY` 的 `current_key--` 是嵌套进位），实现复杂但通用。主核的 B-tree 支持多列 key，但去重跳跃只有单列实现——这里主核反而弱，说明「自研」不等于「处处更强」。

**第四处差别在「代价模型接入」。** TimescaleDB 给了 `ts_guc_skip_scan_run_cost_multiplier` 这个 GUC 来手动调 SkipScan 的 run cost（注释写「Multiplier for SkipScan run cost as an option to make the cost smaller so that SkipScan can be chosen」，还补充「0.0 will make SkipScan to have run cost = 0」）——这是在承认「PG 的代价模型不理解跳跃扫描的稀疏性」，只能靠人工旋钮。主核的 `exec_cost_decide` 是自持的，可以把分区数、去重基数直接编进代价公式。

对 agent 工程的启示有五条。其一，**优化的可行集由「你能改到哪一层」决定**，评估一个优化时先问「需要改宿主内部吗」。其二，**数学最优 ≠ 工程最优**：`u × log k` 在实际常数下可能不如线性扫，所以必须有 `r > log k` 这样的判据而不是无条件启用。其三，**放弃要有明确信号**：`hasPseudoConstantQuals` 早退比「尝试并出半对结果」好得多。其四，**状态机改写共享结构**（`ScanKey`）比重建结构便宜，但必须自己管好生命周期（`needs_rescan`、`fmgr_info_copy`）。其五，**给不了解你优化的代价模型留旋钮**（`skip_scan_run_cost_multiplier`），比让它永远不被选中更诚实。

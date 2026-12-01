---
project: tigerbeetle
feature: k-way-merge
title: 败者树 K 路归并迭代器
page_type: feature
schema_version: 1
refs:
  - path: src/lsm/k_way_merge.zig
    symbols: [KWayMergeIteratorType, TournamentTreeType, Node, sentinel_key]
---
## 一句话职责

`KWayMergeIteratorType` 用败者树（loser tree）把 k 条有序流归并成一条，支持升/降序、按 id 稳定排序与可选去重。

## 机制是什么

文件头注释给出算法出处与数据结构：「K-way merge via a loser tree algorithm (Knuth Volume 3 p. 253)」，`Merges k sorted streams using a tournament (loser) tree`。当前全局赢家放在 `win_key` / `win_id`，内部节点存放最后一次比较的败者，采用 **struct-of-arrays 布局**（`loser_keys` / `loser_ids`）和 **Eytzinger 扁平布局**（树 `[1][2][3][4][5][6][7]` 存在连续数组里）。空流用「永远输的哨兵节点」表示。

`TournamentTreeType(Key, contestants_max)`（第 31 行）字段包括 `loser_keys: [node_count_max]Key align(64)`、`loser_ids: [node_count_max]u32 align(64)`、`win_key`、`win_id`、`contestants_left`、`height`、`direction`。`node_count_max = ceilPowerOfTwoAssert(contestants_max)`，`sentinel_key = maxInt(Key)`，`Node.sentinel = { .key = sentinel_key, .id = id_sentinel }`，`id_sentinel = maxInt(u32)`。**按 64 字节对齐**说明这是为缓存行优化过的热路径结构。

`KWayMergeIteratorType(Context, Key, Value, options, key_from_value, stream_peek, stream_pop)`（第 209 行）是泛型迭代器，`KWayMergeOptions` 有 `streams_max: comptime_int` 与 `deduplicate: bool = false`，comptime 断言 `streams_max >= 1 and <= 1024`。

## 怎么实现的

**初始化 `TournamentTree.init`。** 先把 contestants 里非哨兵的计数到 `contestants_left`，并断言 id 递增、尾部都是哨兵。若 `contestants_left == 0` 直接返回。树大小取 `ceilPowerOfTwo(contestant_count)`（不是 contestants_max），`height = log2(node_count)`——**有效树高按实际流数算，避免小流数时做多余比较**。然后逐层向上：`a` 与 `b` 比较，`beats()` 决定赢家写入 `contestants[parent]`，**败者写入 `tree.loser_keys[loser_index]`**，全部用 `stdx.branchless_select` 做无分支选择。

**弹出 `pop_winner(entrant)`。** `entrant` 是该流 peek 出的下一个 key（可能为 null 表示流耗尽）。`pop_winner_impl` 里 `if (entrant == null) contestants_left -= 1`，新 key 用 `entrant orelse sentinel_key`，新 id 用 `winner_id` 或 `Node.id_sentinel`。然后从叶子 `idx = (node_count-1) + winner_id` 沿根路径向上，每步用 loser 数组里的对手比较：`new_wins = beats(new_key, new_id, opp_key, opp_id, direction)`，更新 loser 为败者、new_* 为赢家——**只沿一条根到叶路径更新，复杂度 O(log k)**。最后若 `win_id == id_sentinel` 断言 `contestants_left == 0`。

**排序稳定性与哨兵处理。** `beats(a_key, a_id, b_key, b_id, direction)` 用位运算写成一个表达式：`id_lt`、`keys_eq`、`eq_and_id_wins = keys_eq & id_lt`，升序返回 `key_lt | eq_and_id_wins`，降序则额外处理哨兵——注释解释「In ascending mode, sentinel_key (maxInt) naturally loses on `<`; in descending mode, maxInt would incorrectly win on `>`, so explicit sentinel checks are required」。**同 key 用 id 打破平局保证稳定**，这是 compaction 中「同 key 取 level A」规则能落地的底层支撑。

**迭代器 `pop()`。** 首次调用 `load()`：把每条流 `stream_peek` 的 key 装进 contestants（空流跳过）并 `Tree.init`。然后 while `tree.contestants_left > 0`：取 `win_id`，`stream_peek` 拿到 key，`tree.pop_winner(key)`，若还有流则 `stream_pop(win_id)` 取值；当 `deduplicate = true` 时用 `key_popped` 记录上一个 key，相同就 `continue` 跳过——**去重发生在弹出之后，保留第一条（id 最小者）**。

## 关键取舍

**源码事实：** `src/lsm/k_way_merge.zig`（739 行）模块注释引用 "Knuth Volume 3 p. 253" 与 Eytzinger 布局；`TournamentTreeType` 在 31 行，`loser_keys`/`loser_ids` 都 `align(64)`；`beats()` 在 185 行，注释说明降序要显式检查哨兵；`pop_winner_impl` 在 145 行，`if (entrant == null) tree.contestants_left -= 1`；`KWayMergeIteratorType` 在 209 行，`streams_max <= 1024`；`pop()` 在 272 行，`deduplicate` 分支用 `key_popped` 跳过重复 key。

**架构推论：** 「败者树 + 扁平数组」用 O(log k) 更新和缓存友好布局支撑高流数归并。

**架构推论：** 「按实际流数而非上限定树高」让小流数场景不做无用比较。

**架构推论：** 「同 key 按 id 打破平局」保证归并稳定，直接支撑 compaction 的 level 优先级语义。

**架构推论：** 「哨兵在降序要显式处理」提醒读者：maxInt 哨兵只在升序自然失效，方向改变要重新审查。

而有一处主核明显更强：**`engine/db/` 的并行 Hash Join 有 `EXPLAIN ANALYZE` 可看实际行数与耗时**；TigerBeetle 的 K-way merge 只有代码里的 `beats`/`pop_winner` 逻辑，缺少「归并了多少流、跳过多少重复 key」的可查询指标——性能诊断靠 benchmark 与 trace。

对 agent 工程最直接的价值有五条。其一，**「多源结果归并」**：agent 聚合多个检索器结果时用败者树而非反复全扫描。其二，**「稳定性用 id 兜底」**：同分结果按固定 id 排序避免不确定性。其三，**「哨兵随方向语义反转」**：边界值要按比较方向重新验证。其四，**「去重在弹出后做」**：保留第一条天然实现优先级。其五，**「有效规模决定结构大小」**：按实际输入数分配，不按上限浪费。
## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `src/lsm/k_way_merge.zig` | `KWayMergeIteratorType` | 泛型 k 路归并迭代器（739 行文件） |
| `src/lsm/k_way_merge.zig` | `TournamentTreeType` | 败者树：win_key/loser_keys 布局 |
| `src/lsm/k_way_merge.zig` | `Node` / `sentinel_key` | 参赛节点与永远输的哨兵 |

## 参考

- [TigerBeetle 源码仓库](https://github.com/tigerbeetle/tigerbeetle)
- [Knuth, The Art of Computer Programming Vol.3（败者树）](https://en.wikipedia.org/wiki/Tournament_tree)
- [PostgreSQL EXPLAIN 文档](https://www.postgresql.org/docs/current/sql-explain.html)

## 与主核 / AI 的关系

**与 PostgreSQL 的对照：** PG 的 Hash Join / Merge Join 由执行器按 `EXPLAIN ANALYZE` 暴露实际行数，是**运行时可观测的算子**；TigerBeetle 的 K-way merge 是编译期泛型、为 LSM compaction 与扫描服务的内部迭代器，无 SQL 级暴露。两者都处理「多路有序输入合并」，但 PG 面向查询计划，TigerBeetle 面向存储层确定性归并。

**对 agent 工程的启示：** 其一，多检索器结果聚合用败者树保持 O(log k)；其二，同分结果按固定 id 打破平局保证确定性；其三，哨兵边界随排序方向重新验证；其四，去重放在弹出后以保留第一条优先级；其五，结构大小按实际输入数而非上限分配。

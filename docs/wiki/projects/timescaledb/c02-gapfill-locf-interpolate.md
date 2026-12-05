---
project: timescaledb
feature: gapfill-locf-interpolate
title: GapFill 补洞与 LOCF 插值
page_type: feature
schema_version: 1
refs:
  - path: tsl/src/nodes/gapfill/gapfill_plan.c
    symbols: [plan_add_gapfill, gapfill_path_create, is_gapfill_function_call, is_marker_function_call, gapfill_correct_order, check_args_and_estimate_gapfill_rows]
  - path: tsl/src/nodes/gapfill/gapfill_exec.c
    symbols: [gapfill_begin, gapfill_exec, gapfill_advance_timestamp, gapfill_state_create, gapfill_fetch_next_tuple, gapfill_state_is_new_group]
  - path: tsl/src/nodes/gapfill/gapfill_internal.h
    symbols: [GapFillState, GapFillColumnType, GapFillFetchState, FETCHED_NEXT_GROUP, LOCF_COLUMN, INTERPOLATE_COLUMN]
  - path: tsl/src/nodes/gapfill/locf.c
    symbols: [gapfill_locf_initialize, gapfill_locf_tuple_returned, gapfill_locf_calculate]
  - path: tsl/src/nodes/gapfill/interpolate.c
    symbols: [gapfill_interpolate_initialize, gapfill_interpolate_calculate, interpolate_numeric]
---
## 一句话职责

在聚合节点之上插一层 CustomScan，为没有数据的时间桶补出空行，并按列语义用 LOCF（前值填充）或线性插值把空行的值填上。

## 机制是什么

不同采样频率的时序做 join 时，缺桶会毁掉对齐。传统解法是 `LEFT JOIN generate_series(...)`，代价是 `generate_series` 要对齐到每个桶、每次 join 都要重算，且无法表达「空桶用前值填」这类语义。

`tsl/src/nodes/gapfill/README.md` 把设计讲得很直接：

> This introduces a new gapfill customscan node that is inserted above the aggregation node of a query. The node will inject tuples for time intervals without data. The node requires data to be sorted by time, but it will inject sort nodes in the plan to ensure data is sorted correctly if the query order does not match the required order.

> The time_bucket_gapfill functions only serves to trigger injecting the gapfill customscan node in the planner all the tuple injecting happens in the gapfill node and time_bucket_gapfill just calls plain time_bucket.

这句话是全篇的钥匙：**`time_bucket_gapfill()` 在运行时不特殊**，它就是普通 `time_bucket`；它的唯一作用是在规划期被识别为一个「标记」，从而触发插节点。同理 `locf()` 和 `interpolate()` 也是标记函数：

> The locf and interpolate function calls serve as markers in the plan to trigger locf or interpolate behaviour. In the targetlist of the gapfill node those functions will be toplevel function calls.

所以整个机制是**「规划期标记 + 执行期节点」**两段式。这个设计的好处是：SQL 层写法自然（用户就写 `locf(min(value))`），而所有脏活集中在 C 节点里。

状态机在 `gapfill_internal.h` 里用图注详细画了。`GapFillFetchState` 有五个状态（`PREFETCH` 是一个内部初始态，注释里只画了四个）：

- `FETCHED_NONE`：子计划槽位没有有效元组；
- `FETCHED_ONE`：槽位有有效元组；
- `FETCHED_NEXT_GROUP`：槽位的元组属于下一个聚合组；
- `FETCHED_LAST`：子计划耗尽。

注释里给了两条转移图：单组时是 `FETCHED_NONE → FETCHED_ONE → FETCHED_NONE`（无元组时直奔 `FETCHED_LAST`）；多组时多一个分支——`check_group_changed` 判断「换组了」，走 `FETCHED_NEXT_GROUP` 再由外部把它拉回 `FETCHED_ONE`。

列语义用 `GapFillColumnType` 六值枚举编码：`NULL_COLUMN`（无特殊动作，如 `min(value)`）、`TIME_COLUMN`（`time_bucket_gapfill` 所在列）、`GROUP_COLUMN`（出现在 `GROUP BY` 里的列）、`DERIVED_COLUMN`（不在 `GROUP BY` 但依赖它的列）、`LOCF_COLUMN`、`INTERPOLATE_COLUMN`。这六类决定了补出来的行在每一列上取什么值——这是「按列分派语义」而非「按行统一处理」的关键。

## 怎么实现的

**规划侧。** `plan_add_gapfill(root, group_rel)` 的入口守卫很严：

- `CMD_SELECT != parse->commandType || parse->groupClause == NIL` 直接返回（非 SELECT 或没有 GROUP BY 就不补）；
- 用 `gapfill_function_walker` 走 `targetList` 数 `time_bucket_gapfill` 出现次数，`count == 0` 返回，`count > 1` 报错 `"multiple time_bucket_gapfill calls not allowed"`；
- 带时区变体（5 个参数，因为 PG 会填默认值）要求第三个参数是常量，`contains_nonconstant_expr` 命中就报 `"time_bucket_gapfill does not support non-constant timezone"`，提示 `"Use a constant timezone value."`——注释解释了原因：「Gapfill needs a consistent timezone to generate gap timestamps, so column references and subqueries are not supported」。

然后它做一件看起来危险的事：

```c
List *copy = group_rel->pathlist;
group_rel->pathlist = NIL;
```

先把原有路径列表摘空，再对每条路径 `gapfill_path_create` 造一条包裹路径追加回去。注释里有一句重要提醒：「The implementation assumes that TimescaleDB planning hook is called only once per grouping.」——**这个 hook 必须幂等**，否则会重复插节点。

`gapfill_path_create` 里包含一个**排序修正**：`gapfill_correct_order` 判断子路径的 pathkeys 是否已经是「所有 group by 键 + 最后一个元素是 `time_bucket_gapfill` 且 `COMPARE_LT`（升序）」。不满足时它用 `create_sort_path` 补一个 `Sort`，注释写「all groups need to be part of order / pathkeys must consist of group elements only / last element of pathkeys needs to be time_bucket_gapfill ASC」。找不到 `time_bucket_gapfill` 在 group by 里的位置时报 `"no top level time_bucket_gapfill in group by clause"`。

`check_args_and_estimate_gapfill_rows` / `estimate_and_check_gapfill_bucket_width` 负责估算行数（用 `estimate_expression_value` 把参数折成常量，`gapfill_estimate_arg` 折不出来就当 NULL）——没有行数估算，上层节点（尤其是 `Sort`）会选错策略。

**执行侧。** `gapfill_exec` 是唯一的状态推进点，注释写「This is the main loop of the node it is called whenever the upper node wants to consume a new tuple. Returning NULL signals that the tuples are exhausted. All gapfill state transitions happen in this function.」它的主循环是一个 `while (true)`，每轮做四件判断：

1. `PREFETCH == state->state` 时调 `gapfill_initialize_arguments`（此时才能求值参数），转到 `FETCHED_NONE`；
2. `FETCHED_NONE` 时 `gapfill_fetch_next_tuple` 取一行；取到就按 `multigroup && gapfill_state_is_new_group` 决定 `FETCHED_NEXT_GROUP` 还是 `FETCHED_ONE`，并 `gapfill_state_set_next` 算下一个桶时间；取不到时若 `multigroup && !groups_initialized` 直接返回 `NULL`（注释：「if GROUP BY has non time_bucket_gapfill columns but the query has not initialized the groups there is nothing we can do here」），否则进 `FETCHED_LAST`；
3. 若槽位时间 `< gapfill_start`，原样返回（边界之前的数据不补）；
4. 若槽位时间 **恰好等于** 下一个应生成的桶时间 `next_timestamp`，先 `gapfill_advance_timestamp` 再返回该行——顺序很重要，否则下一轮会重复生成同一桶；
5. 若 `next_timestamp < gapfill_end`，就 `gapfill_state_gaptuple_create(state, next_timestamp)` 造一个补洞行并推进时间戳；
6. 最后返回 `gapfill_end` 之后剩余的子计划元组。

`gapfill_advance_timestamp` 处理三种时间类型的推进：`DATEOID` 走 `date_pl_interval` 再 `timestamp_date`；`TIMESTAMPOID` 走 `timestamp_pl_interval`；`TIMESTAMPTZOID` 最复杂——注释写「To be consistent with time_bucket we do UTC bucketing unless a different timezone got explicitly passed to the function」，有明确时区且 `next_offset` 带 `day`/`month` 分量时（变长区间），要「转本地 → 加区间 → 转回」，否则直接在 UTC 上加。这跟 `time_bucket` 的 DST 处理是一套思路。

补洞行的构造 `gapfill_state_gaptuple_create` 逐列按 `GapFillColumnType` 填值：`TIME_COLUMN` 填 `next_timestamp`；`GROUP_COLUMN` 复用上一行的组值；`LOCF_COLUMN` 调 `gapfill_locf_calculate`；`INTERPOLATE_COLUMN` 调 `gapfill_interpolate_calculate`；其它列填 NULL。`gapfill_begin` 里为补洞行单独建了一个 `ProjectionInfo`（注释「Build ProjectionInfo that will be used for gap filled tuples only」），因为补洞行的表达式求值上下文与真实行不同。

`locf.c` 的实现极简，三个回调：`gapfill_locf_initialize` 解析可选参数（`lookup_last` 越界查找表达式、`treat_null_as_missing` 布尔字面量，后者不是 `BOOLOID` 常量就报 `"invalid locf argument: treat_null_as_missing must be a BOOL literal"`）；`gapfill_locf_tuple_returned` 在真实行返回时更新缓存值（`datumCopy` 深拷，null 时置 `isnull`）；`gapfill_locf_group_change` 在换组时把 `isnull` 重置为 `true`——**换组就清空前值**，这是 LOCF 在多组场景下的正确语义。

`interpolate.c` 需要「下一个非空值」才能插值，所以它多了 `gapfill_interpolate_tuple_fetched` 与 `gapfill_fetch_sample`：它会在子计划流里向后窥探，拿到后一个样本点，再按 `(目标时间 - 前点时间) / (后点时间 - 前点时间)` 线性插值。`interpolate_numeric` 是数值分支的具体实现。

## 关键取舍

**源码事实：** `tsl/src/nodes/gapfill/README.md` 明确写「time_bucket_gapfill functions only serves to trigger injecting the gapfill customscan node in the planner all the tuple injecting happens in the gapfill node and time_bucket_gapfill just calls plain time_bucket」以及「The locf and interpolate function calls serve as markers in the plan to trigger locf or interpolate behaviour」；`gapfill_internal.h` 用 ASCII 图画出 `GapFillFetchState` 的转移，并注明「The start state is FETCHED_NONE and the end state is FETCHED_LAST」；`gapfill_plan.c` 的 `plan_add_gapfill` 注释写「The implementation assumes that TimescaleDB planning hook is called only once per grouping」；`gapfill_exec` 上方的注释写「All gapfill state transitions happen in this function」。

**架构推论：** 「标记函数 + 执行期节点」两段式把复杂度放对了地方。如果 `time_bucket_gapfill` 在运行时特殊，它就得知道自己有没有父聚合、有没有排序——那是规划信息，标量函数拿不到。反过来把它做成纯标记，`locf`/`interpolate` 也同理，SQL 层语义就变成「声明意图」，执行期节点按声明分派。

**架构推论：** 强制排序（必要时插 `Sort`）是**用一次排序换流式补洞**的取舍。补洞必须按时间单调推进才能「填满中间的空」，所以有序是硬前提；如果输入本来有序（走索引扫），`Sort` 会被优化掉，成本为零。

**架构推论：** 多组场景比单组复杂一个数量级，原因全在状态机的 `FETCHED_NEXT_GROUP` 分支与「换组要重置 LOCF 缓存」。这也解释了为什么代码里到处是 `multigroup` 判断——**单组是特例优化，不是独立路径**。

**架构推论：** 插值需要向后窥探，LOCF 不需要。这个不对称是有意的：LOCF 只依赖过去（流式友好），插值依赖未来（需要缓冲）。所以 `interpolate` 的成本远高于 `locf`，README 的示例里也把两者分开演示。

**而有一处主核明显更强：** 补洞可以在存储层做。。 主核 `engine/db/` 的时序模态有 `ts_seal`（封窗）与 `ts_ttl`，窗口边界是存储层的一等公民，`ts_prune` 知道「哪个窗口有数据、哪个没有」。在这种模型里，「补出空窗口」是扫描时按窗口序列补齐即可，不需要额外套一层 CustomScan、也不需要强制排序（窗口天然有序）。TimescaleDB 只能把补洞做成执行期节点，是因为它的 chunk 是有序的、但**桶序不等于 chunk 序**（一个 chunk 里多个桶），必须靠 Sort + 流式推进。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `tsl/src/nodes/gapfill/gapfill_plan.c` | `plan_add_gapfill` | 在 group_rel 的每条路径前插 GapFill 节点 |
| `tsl/src/nodes/gapfill/gapfill_plan.c` | `gapfill_path_create` | 造路径，必要时插 Sort 修正顺序 |
| `tsl/src/nodes/gapfill/gapfill_plan.c` | `is_gapfill_function_call` | 识别 `time_bucket_gapfill` 标记 |
| `tsl/src/nodes/gapfill/gapfill_plan.c` | `is_marker_function_call` | 识别 `locf` / `interpolate` 标记 |
| `tsl/src/nodes/gapfill/gapfill_plan.c` | `gapfill_correct_order` | 判断 pathkeys 是否「组键 + gapfill 升序」 |
| `tsl/src/nodes/gapfill/gapfill_plan.c` | `check_args_and_estimate_gapfill_rows` | 参数校验与行数估算 |
| `tsl/src/nodes/gapfill/gapfill_exec.c` | `gapfill_begin` | 初始化列状态与补洞行专用投影 |
| `tsl/src/nodes/gapfill/gapfill_exec.c` | `gapfill_exec` | 主循环与全部状态转移 |
| `tsl/src/nodes/gapfill/gapfill_exec.c` | `gapfill_advance_timestamp` | 按类型推进桶时间戳（含时区变长区间） |
| `tsl/src/nodes/gapfill/gapfill_exec.c` | `gapfill_state_create` | GapFillState 构造与方法绑定 |
| `tsl/src/nodes/gapfill/gapfill_exec.c` | `gapfill_fetch_next_tuple` | 从子计划取下一行 |
| `tsl/src/nodes/gapfill/gapfill_exec.c` | `gapfill_state_is_new_group` | 换组判定 |
| `tsl/src/nodes/gapfill/gapfill_internal.h` | `GapFillState` / `GapFillColumnType` / `GapFillFetchState` | 状态、列语义、取数状态三套枚举与结构体 |
| `tsl/src/nodes/gapfill/locf.c` | `gapfill_locf_initialize` / `gapfill_locf_tuple_returned` / `gapfill_locf_calculate` | 前值填充的三个回调 |
| `tsl/src/nodes/gapfill/interpolate.c` | `gapfill_interpolate_initialize` / `gapfill_interpolate_calculate` / `interpolate_numeric` | 线性插值的回调与数值实现 |

## 参考

- [TimescaleDB 源码：gapfill README](https://github.com/timescale/timescaledb/blob/main/tsl/src/nodes/gapfill/README.md)
- [TimescaleDB 源码：gapfill_exec.c](https://github.com/timescale/timescaledb/blob/main/tsl/src/nodes/gapfill/gapfill_exec.c)
- [TimescaleDB 源码：gapfill_plan.c](https://github.com/timescale/timescaledb/blob/main/tsl/src/nodes/gapfill/gapfill_plan.c)
- [TimescaleDB 官方文档：time_bucket_gapfill](https://docs.timescale.com/api/latest/hyperfunctions/gapfilling-interpolation/time_bucket_gapfill/)
- [TimescaleDB 官方文档：locf 与 interpolate](https://docs.timescale.com/api/latest/hyperfunctions/gapfilling-interpolation/locf/)

## 与主核 / AI 的关系

**扩展式时序 vs 自研内核：补洞这件事，两边的时间模型决定了完全不同的实现位置。**

TimescaleDB 的补洞必须是**执行期节点**，因为它的时间语义是「用户给的 bucket_width」，而 bucket 与 chunk 边界没有强制关系（`chunk_time_interval` 可以是一周，`bucket_width` 可以是一小时）。一个 chunk 里有 168 个桶，桶序不等于 chunk 序，所以补洞必须在拿到**已排序的桶流**之后做——这就是 `gapfill_correct_order` 与 `plan_add_gapfill` 强制排序的全部理由。

主核 `engine/db/` 的时序模态的时间语义是**分区窗口**。`ts_seal` 按写入节奏封窗，`ts_prune` 按窗口裁剪，窗口天然单调有序且互不重叠。在这种模型里，补洞退化成「扫描时按窗口序列命中或跳过」——不需要排序、不需要状态机、不需要 CustomScan。代价是主核的时序模态只有一种时间粒度（分区窗口），**表达不了「窗口内再按小时分桶」**，所以它实际上放弃了这个功能。

**第二处差别在「标记函数」这套设计上。** TimescaleDB 用 `time_bucket_gapfill` / `locf` / `interpolate` 三个「运行时无特殊行为、只作规划期标记」的函数来表达意图。这是扩展开发的通用技巧：**当你不能新增语法（那是 PG parser 的事），就用函数调用承载元信息**。主核自己写 parser（`query/parser.c`），可以新增语法，但也意味着每个新语法都要自己写解析、校验、执行——标记函数那条路反而更省。

**第三处差别在「前值填充的成本」。** TimescaleDB 的 LOCF 修改变长 datum 时要 `datumCopy` 深拷并自己管生命周期（`gapfill_locf_tuple_returned`）。主核的存储层是自持的 record 格式（`storage/record.c`），前值填充可以直接复用上一个 record 的偏移，不需要在 executor 里做 datum 拷贝。

**第四处差别在「多组」。** TimescaleDB 的 `multigroup` 逻辑让状态机复杂了一倍（`FETCHED_NEXT_GROUP`、`groups_initialized`、换组重置 LOCF）。这是「按 GROUP BY 全组合补洞」这个语义本身的复杂度，不是实现缺陷——任何做这件事的系统都会遇到。

对 agent 工程的启示有五条。其一，**用函数调用当标记**：当宿主语言不能扩展语法时，把元信息塞进函数调用是成本最低的表达方式。其二，**状态机要画成图写在头文件里**：`gapfill_internal.h` 那两张 ASCII 转移图让 1540 行的执行器变得可读，这比任何注释都有效。其三，**有序是流式的门票**：任何「按序补齐」的算法都必须在入口显式要求有序，并在不满足时主动插排序节点，而不是在循环里检测乱序。其四，**「一个主循环 + 全部转移」**比「分散在多处修改状态」好维护得多，`gapfill_exec` 的注释把这条纪律写死了。其五，**换组必须重置增量状态**：LOCF 的 `group_change` 回调是这类跨组污染 bug 的标准解药。

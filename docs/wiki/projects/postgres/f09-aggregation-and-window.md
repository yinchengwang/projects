---
project: postgres
feature: aggregation-and-window
page_type: feature
schema_version: 2
refs:
  - path: src/backend/executor/nodeAgg.c
    symbols: [ExecAgg, build_hash_table, hash_agg_enter_spill_mode]
  - path: src/backend/executor/nodeWindowAgg.c
    symbols: [ExecWindowAgg, update_frameheadpos]
---

# 聚合与窗口

<figure class="wiki-viz" data-viz="postgres-f09-aggregation-and-window" data-kind="flow-chart" data-title="聚合与窗口：Agg 策略、哈希溢写与 WindowAgg 帧"></figure>

## 一句话职责


Agg 把输入行折叠为分组结果，WindowAgg 则保留逐行输出并按分区、排序和帧边界计算窗口值。

`Agg` 按 `aggstrategy` 分派：`AGG_PLAIN`/`AGG_SORTED` 走 `agg_retrieve_direct`（比较相邻分组键，换组时 finalize 并初始化下一组 pergroup，逐行用转移函数推进状态）；`AGG_HASHED` 先 `build_hash_table` 建每个分组集的 `TupleHashTable`，`agg_fill_hash_table` 用 `lookup_hash_entries` 找组/建组并 `advance_aggregates` 更新，超内存/组数时 `hash_agg_enter_spill_mode` 把会新建组的行按哈希位写入分区磁带、之后 `agg_refill_hash_table` 逐批重放；`WindowAgg` 用 `tuplestore` 缓存当前分区、以多个读指针承担当前行/帧头/帧尾，`spool_tuples`、`update_frameheadpos` 推进行并增量计算窗口聚合，`tuplestore_trim` 释放旧行。

## 先讲个场景


`GROUP BY` 的语义是「把行归组，每组产出一行」；`OVER (...)`（窗口函数）的语义是「每一行都算出它在一个窗口范围内的结果」，不折叠行。这两类操作在 PostgreSQL 里分别由 **Agg 节点**与 **WindowAgg 节点**执行，而它们的实现是执行器里比较有代表性的两套状态机。
**聚合**（`Agg`）有四种策略：
- `AGG_PLAIN`：整表聚合，没有分组键 —— 只有一个组，读完所有输入输出一行。
- `AGG_SORTED`：输入已经按分组键排序；逐行比较相邻键判断组的边界 —— 遇到新组就 finalize 前一组并输出、初始化新组。
- `AGG_HASHED`：不排序，用哈希表（`TupleHashTable`）按分组键找组：输入行先填进哈希表（每条行更新其所在组的转移状态），填完后逐组输出。
- `AGG_MIXED`：`GROUPING SETS` 用，同时涉及有排序的与哈希的分组。
聚合函数的状态是「**转移状态**」：每条输入行调用一次转移函数（如 `sum` 的累加，`count` 的计数）来推进；一组的输入结束后调用最终函数（`final`）得到结果。所以「每组每个转移状态」都有一份存储（`pergroup`）。
哈希分组有个现实问题：组的数量可能大到哈希表装不进 `work_mem`。PostgreSQL 的应对是 **spill（溢写）**：当内存或组数超过限制时，把「会创建新组」的输入元组按哈希位写到逻辑磁带（分区）里，而已有的组继续在内存表里累积；等内存表里的组都输出完，再取一个分区重放、重建、输出 —— 分批处理，不让整张表驻留内存。
**窗口函数**（`WindowAgg`）：要求输入已经按 `PARTITION BY ... ORDER BY ...` 排好序（`WindowAgg` 自己不排序，上游计划必须给出这个顺序）。它把当前分区的行 spool 进一个 `tuplestore`（因为窗口函数要「回头看」前面的行、有时要「向前看」后面的行），然后逐行输出：定位当前行，按帧（`ROWS`/`RANGE`/`GROUPS`）的规则推进帧头与帧尾的指针，计算每个窗口函数（普通窗口函数如 `rank()`、以及窗口聚合如 `sum(x) OVER (...)` —— 后者对帧内的行增量地「加进来 / 减出去」），再输出。每个输入行对应一个输出行（与聚合的「折叠」不同）。
这一页讲：`Agg` 的四种策略与状态（`AggState`、`pergroup`、`transstates`）、`agg_retrieve_direct`（排序分组）的流程、`agg_fill_hash_table`（哈希分组）与哈希表的构建、哈希聚合的溢写（`hash_agg_enter_spill_mode`、`agg_refill_hash_table`）、`WindowAgg` 的 tuplestore/分区/帧指针与 `ExecWindowAgg`/`update_frameheadpos` 的流程、`runCondition` 与 `tuplestore_trim`。

## 数据结构长什么样


### 聚合：`AggState` 与状态数组

`AggState`（`nodeAgg.h`）的字段：`aggstrategy`（四种策略枚举）、`aggsplit`（`AGGSPLIT_SIMPLE`/`AGGSPLIT_INITIAL_SERIAL`/`AGGSPLIT_FINAL_DESERIAL`/`AGGSPLIT_COMBINE` 等 —— 聚合的拆分，用于并行/部分聚合）、`numaggs`（聚合函数调用的个数）与 `aggs`（`AggStatePerAgg`：每个聚合的转移函数 `FmgrInfo`、最终函数、输入的类型/排序规则、`aggemptyvalue`（初值）、是否 DISTINCT/ORDER BY、过滤条件等）、`numtrans`/`transstates`（`AggStatePerTrans`：每个「转移状态」的转移函数、状态类型、初值、是否共享）、`pergroup`（`AggStatePerGroup`：每组、每个转移的状态—— 例如对 `sum`，是一组 `Datum` 的累加值；对 `count` 是计数）及其 `pergroup_allaggs`（所有组连成的一块内存，按 `numtrans * ngroups` 布局）。还有 `grpColIdx`/`grpOperators`/`grpCollations`（分组键的列与比较器）、`aggdirect` 用的 `agg_retrieved_group`、`cur_group`、`grp_first_tuple`、`sortstates` 等；哈希相关的 `hash_table`（`TupleHashTable`）、`hash_mem_limit`、`hash_ngroups_limit`、`hash_spill_mode`、`hashagg_spill`、`hashagg_tapeinfo`、`spill_tape_set`；以及 `groupset_info`（分组集）、`input_tuples` 等计数。
`AggStatePerAgg` 与 `AggStatePerTrans` 的区别：多个聚合调用可能共享同一个转移状态（如 `sum` 与 `avg` 用同一个 sum 转移，只是最终函数不同）；`aggs[i].transno` 指出它用哪个转移状态（由 `preprocess_aggrefs` 在规划期定 —— 见 e02）。

### 哈希聚合的哈希表与磁带

`TupleHashTable`（`executor/tuptable.h`/`execTuples.c` 的 simplehash）：分组键作为一个「投影后的元组」用作哈希键；哈希表项存储这个键与对应的 pergroup 状态（`hash_pergroup`）。内部是 `simplehash`（开放寻址/链式哈希，支持增长）。`HashAggSpill`：`num_partitions`（分区数）、每个分区的 `partitionMemory`/`currentPartition` 等 —— 指到逻辑磁带的各分区。`LogicalTapeSet`（`utils/logtape.c`）：一组逻辑磁带（每个磁带有多个块、可以有多个分区）用于临时存储元组；它由 `LogicalTapeSetCreate` 创建（可带磁带数量）。

### 窗口：`WindowAggState` 的 tuplestore 与指针

`WindowAggState` 有 `current_partition`（当前分区号）、`partNum`、`wfuncs`（`WindowStatePerFunc`：窗口函数的实际类型）、`winagg`（窗口聚合）与 `aggstate`；`frameOptions`（`FRAMEOPTION_ROWS`/`RANGE`/`GROUPS` 等位）、`startOffset`/`endOffset`、`startInRangeFuncs`/`endInRangeFuncs`、`inRangeColl`；`runCondition`；`tuplestorestate`（`tuplestorestate`：当前分区的行副本，用来支持「向前看」）、`current_ptr`（tuplestore 读指针：当前行）、`framehead_ptr`/`frametail_ptr`/`grouptail_ptr`/`markptr`/`readptr` 等（每帧/组边界各自的读指针）、`spooled_rows`（已经 spool 进 tuplestore 的行数）、`current_row`、`frameheadpos`/`frametailpos`（帧边界的位置计数）、`peer_state`（peer group 状态）。窗口函数求值时，`econtext->ecxt_scantuple` 被设成「当前行」（从 current_ptr 读回），而聚合类的窗口函数用 `aggstate` 的转移状态（对帧内行推进）。

### 转移函数的「状态类型」与三值语义

每个聚合的转移状态是一个类型的值（由 `pg_aggregate.aggtranstype` 指定）。初值来自 `agginitval`（文本形式，解析成该类型的 Datum）。`AggStatePerTrans` 里存着 `transtype`、`transfn`（转移函数）、`finalfn`、`initValue`（初值，Datum）、`initValueIsNull`、`numTransInputs`（转移函数的参数个数：通常 2 —— 状态 + 新值；有的聚合 1 个（只看新值）、或有 4 个（有序集聚合：状态、新值、直接参数、排序参数））、`inputTypes`/`inputCollations` 等。**聚合的状态可能为 NULL**：初值是 NULL 时，第一次调用转移函数要传 NULL（由 `combine` 或 `transfn` 自己处理）；`count` 的初值是 0、`sum` 的初值是 NULL；这些由 `agginitval` 决定。

### 每个分组一份状态的内存布局

`AggState.pergroup` 指向一块「每组每个转移」的状态内存：`pergroup_allaggs` 是一块连续内存，大小为 `numtrans * numgroups_per_group` 的 `AggStatePerGroupData`。哈希分组时，`numgroups` 是哈希表的容量（组由哈希表管理），`pergroup` 是一块与「哈希表项」关联的数组：`hash_pergroup` 指向它，每个表项里存一个指向该 pergroup 的指针（`TupleHashTable` 的 `additionalData` 区域存 pergroup）。排序分组时，一次只有一个组（`numgroups = 1`），`pergroup` 就是那一份；换组时重置它。

### 窗口的「帧」与指针的层次

`WindowAggState` 的 `tuplestore` 里存着当前分区的所有已 spool 行。对其中每一行，窗口节点定义一组读指针：`current_ptr`（当前要输出的行）、`framehead_ptr`（窗口帧的头部位置）、`frametail_ptr`（帧尾）、`grouptail_ptr`（当前 peer 组的结束）、`markptr` 等。帧边界的位置由 `frameheadpos`/`frametailpos` 记录（「第几行」或「值在排序中的位置」—— 对 ROWS 是行号，对 RANGE 是一个「in_range 比较」的结果位置，对 GROUPS 是 peer 组的序号）。`frameOptions` 里有 `FRAMEOPTION_START_CURRENT_ROW`、`FRAMEOPTION_START_UNBOUNDED_PRECEDING`、`FRAMEOPTION_START_OFFSET_PRECEDING`、`FRAMEOPTION_END_CURRENT_ROW`、`FRAMEOPTION_END_FOLLOWING`、`FRAMEOPTION_ROWS`/`RANGE`/`GROUPS` 等位；`startOffset`/`endOffset` 是数值偏移（`ROWS` 或 `RANGE` 时的量值），`startInRangeFuncs`/`endInRangeFuncs` 是 `RANGE` 比较函数。

## 机制是什么



聚合节点按 `Agg` 策略执行 plain、sorted、hashed 或 mixed 分组；每个聚合函数的 transition state 在输入行到达时推进，组结束后再 finalize 与投影。Hash Agg 以分组键查 `TupleHashTable`，内存预算逼近限制时停止新建组，将后续新组输入分区写入逻辑磁带，逐批重建 hash table 并发出结果。

窗口节点要求输入已按分区键和 order key 排列，内部以 tuplestore 缓存当前分区，使函数可读取当前行之前/之后的行并访问 frame/group 边界。不同于 Agg，它不折叠行；每个输入行仍对应一个输出行。两者都不负责规划期的算子选择或排序保证生成，WindowAgg 也不负责根据 SQL 重新排序输入；上游计划必须兑现所需顺序。

这两种节点可以看成「**分组状态的累积与输出**」的两种形态。聚合是「折叠」：状态从一组输入累积（转移函数），最终产出一行（最终函数）；窗口是「逐行看上下文」：状态是当前分区缓冲 + 帧边界，每一行都要算一次（可能依赖前面/后面的行）。它们都依赖「状态」（pergroup 的转移状态 / tuplestore 与帧指针），都要求输入已经有序（排序分组或窗口），并且都要处理「内存不够时怎么办」（哈希聚合的 spill / 窗口的 tuplestore_trim 与分区分批）。

这两种节点可以看成「**分组状态的累积与输出**」的两种形态。聚合是「折叠」：状态从一组输入累积（转移函数），最终产出一行（最终函数）；窗口是「逐行看上下文」：状态是当前分区缓冲 + 帧边界，每一行都要算一次（可能依赖前面/后面的行）。它们都依赖「状态」（pergroup 的转移状态 / tuplestore 与帧指针），都要求输入已经有序（排序分组或窗口），并且都要处理「内存不够时怎么办」（哈希聚合的 spill / 窗口的 tuplestore_trim 与分区分批）。

从另一个角度说，聚合与窗口的复杂度主要来自「状态的规模与生命周期」：聚合为每个组保存转移状态（组数可能很大 → 哈希表 + 溢写）；窗口保存当前分区的所有行（分区可能很大 → tuplestore + 按需 spool + trim）。两者都把「按需读取」与「上游已排序」作为前提 —— 这也是规划器要产出的东西：聚合前是否需要 Sort、窗口前是否需要 Sort。执行节点自己在运行期依赖的只是「我读到的输入是有序的」。

## 怎么实现的



1. `ExecAgg` 按 `aggstrategy` 分派：`AGG_PLAIN/AGG_SORTED` 走 `agg_retrieve_direct`，`AGG_HASHED` 首先调用 `agg_fill_hash_table` 后走 hash table 输出，`AGG_MIXED` 同时按 phase 处理排序与哈希 grouping sets。
2. direct 路径按排序键比较相邻输入，遇到新组时 finalize 前一组并初始化下一组的 `AggStatePerGroupData`；plain 聚合只维护单组。每条输入按聚合 transition function 更新状态，组完成时调用 final/serialize 相关逻辑并由 projection 产出一行。
3. Hash Agg 的 `build_hash_table` 为每个 grouping set 创建 `TupleHashTable`，另配 metacxt、tuple context 和 per-tuple 临时 context。`agg_fill_hash_table` 对每条 child tuple 调 `lookup_hash_entries` 找组/建组，再 `advance_aggregates` 更新 transition state。
4. `hash_agg_check_limits` 只有在当前已至少有一个 hash group 后，且总内存超过 `hash_mem_limit` 或组数超过 `hash_ngroups_limit`，才进入 spill mode，确保极端情况仍能在内存中推进一个组。`hash_agg_enter_spill_mode` 设置 `hash_spill_mode`、重编表达式并创建 `LogicalTapeSet` 与每个 hash set 的 `HashAggSpill`。
5. spill mode 里已有 hash group 仍留在表中并继续累计；会新建组的 tuple 按 hash bits 写入 partition tape。内存表发完所有组后，`agg_refill_hash_table` 取一个 spilled batch，清空/重置表并重放其 tape，再逐组 finalize；这把同一分组的行聚到同一批次，而不要求整个输入表驻留内存。
6. `ExecWindowAgg` 首次调用时计算并固定 frame offsets，然后 `begin_partition` 初始化 partition 状态；`spool_tuples` 持续从 child 读入当前分区至当前行或边界所需位置，将行复制进 tuplestore，避免 child slot 被后续读取覆盖。
7. 对当前窗口行，节点从 `current_ptr` 读回 scan slot，更新 peer group 状态，执行普通 window function 与 window aggregate；前者按函数 API 读取 partition/frame，后者按 frame 中行推进 transition state。`update_frameheadpos` 按 ROWS 的位置偏移、RANGE 的排序键 in_range 比较或 GROUPS 的 peer group 边界推进独立 read pointer。
8. 每行处理后更新 frame/group auxiliary pointers 并 `tuplestore_trim` 释放不再需要的旧行；当分区到 EOF 就 `release_partition`，接着启动下一分区。runCondition 失败时可结束顶层窗口，也可在分区/上层节点仍需这些行时进入 pass-through 状态。

实现上，聚合的状态管理有两个要点。一是**转移状态的复用**：规划期（`preprocess_aggrefs`）已经把可以共享转移函数的聚合（如 sum/avg）合到同一个 `aggtransno`；执行时 `AggStatePerTrans` 只在每组一份状态，多个最终函数分别读取它。二是**内存上下文的层次**：pergroup 状态放在一个长寿命的上下文（跨行）、每行的表达式求值与临时分配放在 per-tuple 上下文（每行重置）、哈希表及其元数据有各自的上下文（表的增长与 spill 的重置）。这保证了大量输入行下不会积累内存。

窗口的实现重点是**指针**：tuplestore 里每一行可以被多个「读指针」定位（当前行、帧头、帧尾、组尾、mark）；推进这些指针就是「移动窗口」。帧的 `ROWS`/`RANGE`/`GROUPS` 各自对应不同的推进函数（按行数偏移、按排序值比较、按 peer 组）。

实现上，聚合的状态管理有两个要点。一是**转移状态的复用**：规划期（`preprocess_aggrefs`）已经把可以共享转移函数的聚合（如 sum/avg）合到同一个 `aggtransno`；执行时 `AggStatePerTrans` 只在每组一份状态，多个最终函数分别读取它。二是**内存上下文的层次**：pergroup 状态放在一个长寿命的上下文（跨行）、每行的表达式求值与临时分配放在 per-tuple 上下文（每行重置）、哈希表及其元数据有各自的上下文（表的增长与 spill 的重置）。这保证了大量输入行下不会积累内存。

窗口的实现重点是**指针**：tuplestore 里每一行可以被多个「读指针」定位（当前行、帧头、帧尾、组尾、mark）；推进这些指针就是「移动窗口」。帧的 `ROWS`/`RANGE`/`GROUPS` 各自对应不同的推进函数（按行数偏移、按排序值比较、按 peer 组）。

实现里有一个共同的「内存上下文分层」思路：状态（转移状态、tuplestore）放在长寿命上下文；每行的计算（表达式求值、比较函数、哈希计算）放在 `econtext->ecxt_per_tuple_memory`（每行重置）；可能增长的表结构（哈希表、tuplestore）有自己的上下文（并配合 `work_mem` 的限制）。这一分层决定了：「大量输入行」不会导致内存累积，而「大量组」/「大分区」的内存压力由限额与 spill/trim 处理。

还有一点是「聚合的计算是成批的」：`advance_aggregates` 一起推进所有聚合（每个组的所有 agg 状态），避免每行每 agg 的多次调用开销；`finalize_aggregates` 一起做最终函数与 `ser` 序列化（并行拆分时）。窗口的 `eval_windowaggregates` 也类似地在帧移动时成批计算。

## 一次操作里数据怎么变


### 排序聚合：`agg_retrieve_direct`

`agg_retrieve_direct(AggState *aggstate)` 用于 `AGG_PLAIN` 与 `AGG_SORTED`。它（大意）：
1. 取第一条输入：`slot = ExecProcNode(outerPlan)`；若空 → 若已有一组（`aggstate->hasgroups`）冲最终结果，否则返回 NULL（空集：对 `count` 等可能仍有「空聚合」的初值结果 —— 由 `aggstate->agg_done` 与空组处理决定）。
2. `InitPerGroup`：把当前组的 `pergroup` 状态重置为初值（`agginitval` 或 `agginitval` 的复制）。
3. 循环：对当前输入行做「更新」：`advance_aggregates(aggstate, ...)` —— 对每个聚合：检查 FILTER（`aggfilter`），通过后调用转移函数 `transfn`，把结果写入 `pergroup` 的相应位置（若状态是传引用类型的，需要 `datumCopy` 到对应内存）。对 DISTINCT/ORDER BY 的聚合还要先走「先收集到 tuplestore / 排序」的路径。
4. 取下一行：`slot = ExecProcNode(outerPlan)`。若空 → 当前组结束：`finalize_aggregates`（对每个聚合调最终函数 `finalfn`，或对 `aggsplit` 做 serialize） → `project_aggregates`（把结果投影成输出行，`ExecProject`） → `return resultSlot`；并设 `agg_done`（下一次输出返回 NULL）。
5. 若下一行的分组键与当前组相同（`ExecQual` 比较 `grpColIdx` 这些列，或在 AGG_SORTED 下比较 `cur_group`）→ 继续更新；不同的分组键 → 结束当前组（调用 final、输出）并重置 pergroup 给新组（`cur_group` 设为新行），然后把新行加入（goto 循环）。
对 `AGG_PLAIN`：`numgroups = 1`，始终是一组，不比较键（读完所有输入才输出）。
注意 `agg_retrieve_direct` 的输出是「每次产出一组的最终结果」—— 这是拉取式：节点每次 `ExecProcNode` 被调用时，输出一组（其间可能读很多输入行）。

### 哈希聚合：`agg_fill_hash_table` 与输出

`AGG_HASHED` 的 `ExecAgg` 在第一次被调用时先调 `agg_fill_hash_table`：它读取全部输入行，每行：
- `lookup_hash_entries(aggstate, ...)`：对每个正在处理的分组集（hash set）把分组键组成元组（`ExecEvalExpr` 的投影式求值），在 `TupleHashTable` 里查找：找到 → 返回该表项的 `pergroup` 地址；找不到 → 插入新表项、初始化 pergroup 并登记组数（`aggstate->hash_ngroups`）。
- `advance_aggregates`：更新每个聚合的转移状态（对每个 hash set 的每个组）。
- 如果 `hash_agg_check_limits` 发现内存/组数超限 → 进入 spill 模式（见下）；此后「新组」的行写到分区磁带而不是哈希表。
读完全部输入（`aggstate->agg_done` 之类的标志），再开始输出：每次 `ExecProcNode` 从哈希表的迭代器（`hash_iterator`）中取下一个表项（一组）→ `finalize_aggregates` → 输出一行。若处于 spill 模式，内存表的所有组输出完后 → `agg_refill_hash_table` 取下一批（分区）重放。

### 哈希聚合的溢写

`hash_agg_check_limits`：在 `hash_ngroups >= 1` 时检查 `hash_mem_used > hash_mem_limit` 或 `hash_ngroups > hash_ngroups_limit` → 调 `hash_agg_enter_spill_mode`。`hash_agg_enter_spill_mode`：设 `hash_spill_mode = true`；重新编译（`recompile_express` 之类，使表达式支持新的分区方式）；`hashagg_spill_init` 建立 `LogicalTapeSet`（`hashagg_tapeinfo` 里的磁带集合）与每个 hash set 的 `HashAggSpill`（每个分区一段磁带）。
之后在 `agg_fill_hash_table` 的每行：`lookup_hash_entries` 失败（找不到已有组、会新建组）→ 不再插入哈希表，而是把这一行（投影后的）**按哈希值的高位决定分区号**、写到该分区的逻辑磁带（`hashagg_spill_tuple`）。已有的组（找到的）则照常更新。等 `agg_fill_hash_table` 读完输入并输出完内存表的组后：`agg_refill_hash_table`：取一个还没处理的分区（`hashagg_spill_select`），`ExecHashTableReset` 清空哈希表，rewind 该分区磁带、逐条读回（`ExecHashTableInsert` 等）重建哈希表并更新，输出这些组；可能再次 spill（因为可能又超限）。
注意：分批时「同一分组的行」被哈希到同一分区 → 它们会被一起重放，组不会被拆到两批（这是按 hash 分区的意义）。

### 窗口：`ExecWindowAgg`

`ExecWindowAgg(WindowAggState *node)` 的循环：
1. 若没有开始分区（`node->status` 等）：`begin_partition` —— 重置窗口状态，清空 tuplestore、把指针复位、`spooled_rows = 0`。
2. 对「当前行」：
   - 需要时 `spool_tuples(node, ...)`：从 child 读入元组，复制进 tuplestore（`tuplestore_puttupleslot`），直到有足够的行（当前行、帧尾的边界）。对 `RANGE`/`GROUPS` 帧，还要继续读到 peer group 的结束、以确定帧尾。
   - `current_ptr` 指向 tuplestore 里当前行的位置；把它读回 scan slot（`tuplestore_gettupleslot`）；`econtext->ecxt_scantuple = slot`。
   - 更新 peer 状态（`update_peer_state`、`peer group` 的边界）；
   - 对每个窗口函数（`wfuncs`）：
     - 普通窗口函数（`rank`、`row_number` 等）：调用其 `windowap`（通过 `WindowObjectData` 接口访问 partition/frame 的只读信息）；
     - 聚合窗口函数：用 `aggstate` 的转移状态，按帧内行推进（`advance_aggregates` 对帧内的行）；帧移动时 `eval_windowaggregates` 根据帧头/帧尾的变化「加进/减出」。
   - 输出当前行（投影）。
3. 准备下一行：`update_frameheadpos`/`update_frametailpos` 移动帧边界指针；`tuplestore_trim` 丢掉帧头之前的旧行（不再被任何指针引用）；`current_ptr` 移到下一行；若下一行还是同一分区 → 继续；若是新分区 → `release_partition`（结束）→ `begin_partition`。
4. 到输入耗尽：结束（输出完所有）。
`runCondition`：若存在一个「运行条件」（如 `rank() <= 10` 的 STOP 条件），在行满足/不满足时，节点可提前结束输出（`runCondition` 为真则窗口查询可以停止）；如果上层还需要读这些行，进入「pass-through」状态继续把它当成普通行返回（不再计算窗口函数）。

## 边界与常见误解


- 以为 `AGG_SORTED` 会自己排序：不 —— 它要求输入已按分组键排序（由上游的 Sort 或索引提供）；它只比较相邻键来识别组边界。
- 以为哈希聚合不需要内存：不 —— 哈希表受 `hash_mem_limit`/`hash_ngroups_limit` 限制，超限进入 spill 模式把会建新组的行写到分区磁带，之后再分批重放。
- 以为溢写时会把所有行都写出去：不 —— 已有组的行继续在内存表里累积；只把「会新建组」的行写到分区磁带。
- 以为「分组集」与 `AGG_MIXED` 是同一件事：不 —— `AGG_MIXED` 是一种策略（同时使用排序与哈希）；分组集（GROUPING SETS）是一组分组方式的集合，需要它。
- 以为聚合的状态只有一份：不 —— 每组每个转移状态各一份（`pergroup`）；`sum` 与 `avg` 等可共享同一个转移状态（规划期的 `aggtransno`），但每组一份。
- 以为窗口函数是对每行重新计算整个窗口：不 —— 窗口聚合（`sum(x) OVER ...`）在帧移动时增量地「加/减」；普通窗口函数按 API 读取分区/帧信息。
- 以为 `WindowAgg` 会自己排序：不 —— 输入必须已经按 `PARTITION BY + ORDER BY` 有序（上游保证）。
- 以为 `WindowAgg` 与 `Agg` 一样折叠行：不 —— 窗口每个输入行对应一个输出行（除非 runCondition 提前结束）。
- 以为窗口只需要看「当前行」：不 —— 它用 `tuplestore` 缓存当前分区的行，因为函数可能要看前面的行、帧可能延伸到后面；帧的推进是独立的读指针。
- 以为 `tuplestore` 会无限增长：不 —— 用 `tuplestore_trim` 丢掉帧头之前的、不再被引用的行；分区结束时 `release_partition` 清空。

## 关键取舍


- 源码事实：Hash Agg 触发溢写后仍保留已存在的组，仅把会创建新组的 tuple 写到 spill partitions。若把全部输入都立刻写出，会重复写入已经有 transition state 的组；继续无界增加内存表则会突破 `hash_mem_limit`。代价是查询必须在内存阶段完成后重读分区，并可能递归产生后续批次。
- 源码事实：Hash Agg 只有在 hash table 已有至少一个 group 时才进入 spill mode，避免首个超大 group 无法被容纳时不断产生“零内存进展”。因此极端单组状态可能超过估算预算；这是以可终止性换取严格内存上限的退让。
- 源码事实：WindowAgg 需要 tuplestore 和多个读指针，让不同函数/边界各自前进；若只保留当前行会无法满足 FOLLOWING、GROUPS/RANGE peer 边界或窗口函数前瞻访问。代价是要缓存分区数据；`tuplestore_trim` 只在所有相关读指针都越过后才能回收。
- 源码事实：`update_frameheadpos` 对 ROWS 偏移可直接算位置，对 RANGE/GROUPS 则逐行比较 peer 或 order 值并可调用 `spool_tuples` 继续取数。保守地让复杂边界使用读指针推进，避免假设帧头只依赖行号；代价是某些窗口可能必须先物化较长前缀甚至整分区。

- **四种聚合策略并存**：有排序输入用 `AGG_SORTED`（无需哈希表内存）、没排序可群众多时用 `AGG_HASHED`；代价是代码路径多、状态管理复杂。
- **哈希聚合的 spill 只写「会新建组」的行**：内存表不被无谓地重复写入；代价是逻辑变复杂（已有组与落盘新组的区别、分批重放、可能递归）。
- **窗口用 tuplestore 缓存分区**：能支持向前/向后看、多种帧；代价是分区必须完整（或按需）缓存，内存随分区大小；用 `tuplestore_trim` 缓解。
- **窗口的增量计算**：聚合类窗口函数在帧移动时加/减，而不是重算；代价是转移状态需要有「逆」（如 sum 可以减、但有些聚合函数不可逆 → 不能用于带移动帧的窗口聚合，规划时已限制）。
- **`runCondition` 提前结束**：可在满足条件时停止输出（如 `rank() <= K`）；代价是要正确区分「停止输出」与「上层的 pass-through 需求」。
- **窗口不排序**：省掉一层可能不必要的排序；代价是要求上游计划保证顺序（规划器负责插入 Sort）。

## 源码落点



| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `src/backend/executor/nodeAgg.c` | `ExecAgg` | 按 direct/hash/mixed 策略分派输入聚合与分组结果读取 |
| `src/backend/executor/nodeAgg.c` | `build_hash_table` | 为某个 grouping set 建立带聚合附加状态的 tuple hash table |
| `src/backend/executor/nodeAgg.c` | `hash_agg_enter_spill_mode` | 初始化 tape partitions 并切换到不再创建新 hash group 的模式 |
| `src/backend/executor/nodeWindowAgg.c` | `ExecWindowAgg` | 逐行推进分区 spool、窗口函数、聚合和输出流程 |
| `src/backend/executor/nodeWindowAgg.c` | `update_frameheadpos` | 根据 frame mode 和当前行位置更新 frame head 读指针 |

- `src/backend/executor/nodeAgg.c`：`ExecInitAgg`、`ExecAgg`、`agg_retrieve_direct`、`agg_fill_hash_table`、`build_hash_table`、`lookup_hash_entries`、`advance_aggregates`、`finalize_aggregates`、`hash_agg_check_limits`、`hash_agg_enter_spill_mode`、`agg_refill_hash_table`。
- `src/backend/executor/nodeWindowAgg.c`：`ExecInitWindowAgg`、`ExecWindowAgg`、`begin_partition`、`spool_tuples`、`update_frameheadpos`、`update_frametailpos`、`eval_windowaggregates`、`release_partition`。
- `src/backend/utils/sort/tuplestore.c`：`tuplestore_puttupleslot`、`tuplestore_gettupleslot`、`tuplestore_trim`。
- `src/backend/utils/sort/logtape.c`：`LogicalTapeSetCreate`、逻辑磁带（哈希聚合溢写用）。
- `src/backend/executor/execTuples.c`/`src/include/utils/tuplestore.h`：`TupleHashTable`、`simplehash`。
- `src/include/executor/nodeAgg.h`、`nodeWindowAgg.h`：`AggState`、`WindowAggState` 与状态枚举。

- `src/backend/executor/nodeAgg.c`：`ExecInitAgg`、`ExecAgg`、`agg_retrieve_direct`、`agg_fill_hash_table`、`build_hash_table`、`lookup_hash_entries`、`advance_aggregates`、`finalize_aggregates`、`hash_agg_check_limits`、`hash_agg_enter_spill_mode`、`agg_refill_hash_table`。
- `src/backend/executor/nodeWindowAgg.c`：`ExecInitWindowAgg`、`ExecWindowAgg`、`begin_partition`、`spool_tuples`、`update_frameheadpos`、`update_frametailpos`、`eval_windowaggregates`、`release_partition`。
- `src/backend/utils/sort/tuplestore.c`：`tuplestore_puttupleslot`、`tuplestore_gettupleslot`、`tuplestore_trim`。
- `src/backend/utils/sort/logtape.c`：`LogicalTapeSetCreate`、逻辑磁带（哈希聚合溢写用）。
- `src/include/executor/nodeAgg.h`、`nodeWindowAgg.h`：`AggState`、`WindowAggState` 与状态枚举。

## 参考


- [PostgreSQL 文档：聚合函数](https://www.postgresql.org/docs/current/functions-aggregate.html) —— 说明聚合函数的分组结果语义。
- [PostgreSQL 文档：窗口函数教程](https://www.postgresql.org/docs/current/tutorial-window.html) —— 说明窗口函数对当前行、分区和排序的语义。
- [PostgreSQL 官方源码：Agg 执行节点](https://github.com/postgres/postgres/blob/master/src/backend/executor/nodeAgg.c) —— 支撑 Agg 状态推进、哈希分组和 spill mode 的流程。
- [PostgreSQL 官方源码：WindowAgg 执行节点](https://github.com/postgres/postgres/blob/master/src/backend/executor/nodeWindowAgg.c) —— 支撑 partition spool 与 frame pointer 推进细节。

- [PostgreSQL 源码：nodeAgg.c](https://github.com/postgres/postgres/blob/master/src/backend/executor/nodeAgg.c)
- [PostgreSQL 源码：nodeWindowAgg.c](https://github.com/postgres/postgres/blob/master/src/backend/executor/nodeWindowAgg.c)
- [PostgreSQL 源码：logtape.c](https://github.com/postgres/postgres/blob/master/src/backend/utils/sort/logtape.c)
- [PostgreSQL 文档：聚合函数](https://www.postgresql.org/docs/current/functions-aggregate.html)
- [PostgreSQL 文档：窗口函数](https://www.postgresql.org/docs/current/functions-window.html)

## 与主核 / AI 的关系


暂无直接对应。主核若实现聚合/窗口，可借鉴“transition state + group lifecycle”与“分区 spool + 多读指针”的组合；哈希溢写和窗口缓存策略需按主核资源预算与函数调用接口单独实现。

聚合与窗口是「分组/上下文状态 + 内存受限时的分批」的极好样本：聚合的哈希溢出把「按哈希分区后逐批处理」这一经典外部聚合算法用在执行器里；窗口的 tuplestore + 多读指针则给出「可前后看的滑动窗口」的高效实现。这两者对任何「大输入下的分组统计 / 滑动窗口特征计算」系统都有直接借鉴：状态要小（转移函数/增量），内存要有上限（spill 或 trim），依赖的输入顺序要由上游保证。


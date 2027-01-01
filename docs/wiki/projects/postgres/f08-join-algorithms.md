---
project: postgres
feature: join-algorithms
page_type: feature
schema_version: 2
refs:
  - path: src/backend/executor/nodeNestloop.c
    symbols: [ExecNestLoop, ExecReScanNestLoop]
  - path: src/backend/executor/nodeMergejoin.c
    symbols: [ExecMergeJoin, MJCompare]
  - path: src/backend/executor/nodeHashjoin.c
    symbols: [ExecHashJoin, ExecHashJoinNewBatch]
---

# 连接执行算法

<figure class="wiki-viz" data-viz="postgres-f08-join-algorithms" data-kind="flow-chart" data-title="连接执行算法：嵌套循环、合并与哈希"></figure>

## 一句话职责


三个连接节点按各自算法把已选定的 outer/inner 子计划组合成连接结果，并维护重扫、标记与批次边界状态。

三种连接节点的执行：`ExecNestLoop` 用 `nl_NeedNewOuter`/`nl_MatchedOuter` 两段循环，换 outer 时求值 `nestParams` 写 `ParamExecData` 并设 `innerPlan->chgParam`、`ExecReScanNestLoop` 不主动重扫 inner；`ExecMergeJoin` 是 `EXEC_MJ_*` 状态机，`MJCompare` 比较键、`ExecMarkPos`/`ExecRestrPos` 对齐重复键组、`MJFillOuter`/`MJFillInner` 补 NULL；`ExecHashJoin` 以 `HJ_*` 状态机做 `ExecScanHashBucket` 的探测，内存不足时 `ExecHashJoinNewBatch` 逐批重建哈希表、重读该批内表文件并处理只有一侧非空的批等例外。

## 先讲个场景


优化器决定了「用哪种连接算法、谁在左谁在右、怎么排序、是否参数化」之后，执行器的**连接节点**按这个形状把它执行出来。三种算法的执行方式很不一样：
- **嵌套循环**（`Nested Loop`）：取外表的一行，然后用它去扫一遍内表（内表可能是一个索引扫描 —— 于是外表的这一行可以变成内表的「参数」，让内表按值走索引）。外表每换一行，内表就重新开始一次。
- **合并连接**（`Merge Join`）：要求两路输入都已经按连接键排好序。然后像归并排序的合并一样同时推进两侧：比较当前的两个键，小的那一侧前进；相等就配对。由于连接键可能有重复，配对时需要记住内表走到哪了（标记），并在下一个外表元组「仍等于同一组键」时**回退**到标记处，把内表这组重复元组再扫一遍。
- **哈希连接**（`Hash Join`）：先用内表的所有行建一张哈希表（按连接键的哈希值分桶），然后让外表逐行探测：算出哈希、找到桶、在桶内比较连接键。哈希表受 `work_mem` 限制，装不下时会「分批」（按哈希值把两侧元组分到若干批，每批写到临时文件，逐批处理）。
这三种节点都**只是执行**，不决定用哪种算法，也不枚举连接顺序（那都是规划器的事）。但它们共享一些语义上的分支：**连接类型**（inner、left、right、full、semi、anti）会改变「未匹配的行怎么处理（是否补 NULL）」「何时提前结束」；`joinqual`（连接条件）决定「这两个元组算不算匹配」，而 `qual`（其它过滤）决定「这个结果行是否真的返回」。还有一个执行期的细节：**参数化连接**。嵌套循环的内侧可能是参数化的索引扫描；节点每换一行外表，就把 `nestParams` 里列出的参数（通常是外表的某一列）求值，写进执行器的参数槽（`ParamExecData`），并把参数号加入内表的 `chgParam` 位图 —— 于是内表下次被取数时自动重扫，按新参数重新走索引。
这一页讲：`ExecNestLoop` 的两段循环与参数协议、`ExecMergeJoin` 的状态机与标记/回退、`ExecHashJoin` 的建表/探测与 `ExecHashJoinNewBatch` 的溢写换批、以及连接类型与 `joinqual`/`qual` 的区分。

## 数据结构长什么样



### `NestLoopState`

继承 `JoinState`（`ps` 公共头 + `js` 的 `jointype`/`joinqual`/`otherqual` 等），专有字段：`nl_NeedNewOuter`（布尔：当前是否需要取下一个外表行）、`nl_MatchedOuter`（当前外表行是否已经匹配过内表）、`nl_NullInnerTupleSlot`（一个「内表全 NULL」的槽位，供外连接补空用）、`nl_NestLoopParams`（`NestLoopParam` 列表：`paramno` + `paramval` 表达式）、`nlj_InnerTupleSlot`（内表的当前行槽位）等。`NestLoopParam` 就是「参数号 + 一个表达式（通常是对外层元组 `OUTER_VAR` 的 Var）」。`JoinState` 里还有 `js_JoinQual`（`ExprState`，连接条件）与 `js_OtherQual`（其它过滤条件）

### `MergeJoinState`

`mj_JoinState`（枚举状态机当前的状态，见下）、`mj_NumClauses`、`mj_Clauses`（`MergeJoinClauseData` 数组：每个连接条件的左/右表达式 `ExprState`、比较函数 `FmgrInfo`、排序的 `SortSupportData` 等）、`mj_CompareNulls`（NULL 比较的处理方式）、`mj_MatchedOuter`/`mj_MatchedInner`（当前元组是否匹配过）、`mj_OuterTupleSlot`/`mj_InnerTupleSlot`、`mj_MarkedTupleSlot`（内表标记位置 — 存一个内表元组的副本供比较）、`mj_OuterSkipQual`/`mj_InnerSkipQual`、`mj_ConstFalseJoin`、`mj_SkipMarkRestore`、`mj_NullOuterTupleSlot`/`mj_NullInnerTupleSlot`（补 NULL 用的槽位）等。状态枚举：`EXEC_MJ_INITIALIZE_OUTER`、`EXEC_MJ_INITIALIZE_INNER`、`EXEC_MJ_SKIP_TEST`、`EXEC_MJ_JOINTUPLES`、`EXEC_MJ_NEXTINNER`、`EXEC_MJ_NEXTOUTER`、`EXEC_MJ_TESTOUTER`、`EXEC_MJ_SKIPOUTER`、`EXEC_MJ_SKIPINNER`、`EXEC_MJ_ENDOUTER`、`EXEC_MJ_ENDINNER` 等。

### `HashJoinState` 与哈希表

`HashJoinState` 有 `hj_JoinState`（状态枚举 `HJ_NEED_NEW_OUTER`、`HJ_SCAN_BUCKET`、`HJ_FILL_OUTER_TUPLE`、`HJ_FILL_INNER_TUPLES`、`HJ_NEED_NEW_BATCH` 等）、`hj_HashTable`（`HashJoinTable`，由 `nodeHash.c` 的 Hash 节点建）、`hj_CurHashValue`、`hj_CurBucketNo`、`hj_CurTuple`（当前桶里的元组指针）、`hj_MatchedOuter`、`hj_NullInnerTupleSlot`/`hj_NullOuterTupleSlot`、`hj_OuterTupleSlot`、`hj_InnerHashKey` 等。哈希表内部：`nbuckets`（桶数）、`buckets`（每桶的元组链 `HashJoinTuple`）、`nbatch`（分几批）、`hashtable`（每批的元组文件）、`innerBatchFile`/`outerBatchFile`（临时文件）、`hashfunctions`、`skewEnabled`/`skewTable`（数据倾斜优化）等。`HashJoinTuple` 头部（`HashJoinTupleData`/`HJTUPLE_MINTUPLE`）包含连接键的哈希值与哈希元数据（`HJ_TUPLE_MATCH` 位等），后接元组的 `MinimalTuple` 数据。

### 三种连接的公共部分：`JoinState`

三个节点结构（`NestLoopState`、`MergeJoinState`、`HashJoinState`）都以 `JoinState` 作为公共头：它包含 `ps`（`PlanState` 公共部分）、`js.jointype`（连接类型 `JoinType`：`JOIN_INNER`、`JOIN_LEFT`、`JOIN_RIGHT`、`JOIN_FULL`、`JOIN_SEMI`、`JOIN_ANTI` 等）、`js.joinqual`（连接条件的 `ExprState`）、`js.otherqual`（追加过滤条件）、`js_joinqual` 与 `js_otherqual` 的草稿列表、以及 `ps_OuterTupleSlot` / `ps_InnerTupleSlot` 等（由 `PlanState` 放到 `ps` 里）。每行执行时，节点把当前外表/内表元组放进 `econtext->ecxt_outertuple` 与 `econtext->ecxt_innertuple`，`joinqual` 与 `otherqual` 就在这些槽位上求值。

### 哈希表侧的结构层次

哈希连接的 `HashJoinTable`（`nodeHash.h`）是「一批批」的：`nbatch`（总批数）、`curbatch`（当前批）、`nbuckets`（当前批的桶数）、`buckets[]`（每个桶指向一条 `HashJoinTuple` 链）、`spillContents`/`innerBatchFile[]`/`outerBatchFile[]`（各批的临时文件）、`hashtable`（本批的元组内存上下文）、`skewTable`/`skewEnabled`（数据倾斜优化：对高频哈希键单独建子表）、`spaceUsed`/`spaceAllowed`（内存用量与上限，来自 `work_mem`）、`growEnabled`（是否允许扩大桶数）、`hashfunctions` 等。每个 `HashJoinTuple` 是一条「最小元组（MinimalTuple）+ 头部」：头部有 `hashvalue`（键的哈希）、`next`（同桶链的下一个）、`matches`（对 FULL/RIGHT 等「这个内表元组是否已匹配」的标记）。`HashState`（Hash 节点）持有 `hashtable`，它在 `MultiExecProcNode` 时把内表全部元组建入它。

### 用 `EXEC_MJ_*` 与 `HJ_*` 枚举看「状态」存在哪里

合并连接的状态机把「当前进行到哪一步」存在 `MergeJoinState.mj_JoinState`（一个枚举）：从初始化外表、初始化内表，到比较测试、配对、推进内表、推进外表、测试外表（与标记比较），再到结束（`EXEC_MJ_ENDOUTER`/`EXEC_MJ_ENDINNER`）。它做的每一步都是「读当前状态 → 执行对应动作 → 设下一个状态 → 可能返回一行」。哈希连接同样：`HashJoinState.hj_JoinState` 取 `HJ_NEED_NEW_OUTER`、`HJ_SCAN_BUCKET`、`HJ_NEED_NEW_BATCH`、`HJ_FILL_OUTER_TUPLE`、`HJ_FILL_INNER_TUPLES` 等值。这些枚举值就是「节点暂停点」的编号 —— 执行器在任意时刻被上层停下时，节点只要记住这个状态与几个槽位，就能在下次调用时继续。

### 哈希连接的几个「位」

`HashJoinTuple` 头部的 `matches` 字段里有一个 `HJ_TUPLE_MATCH` 位：当某个内表元组与外表元组匹配时把它置位。它用于 FULL/RIGHT（以及 RIGHT ANTI）连接：等外表全部探测完后，`ExecScanHashTableForUnmatched` 扫描哈希表，把 `matches` 没被置位的内表元组找出来，补空外表后输出。此外哈希桶链上每个元组还带 `hashvalue`（用于比较前先比哈希值）与 `next`（同桶链指针）。`HashJoinState` 里还有 `hj_CurHashValue`、`hj_CurBucketNo`、`hj_CurTuple`（当前桶内位置）等「游标」字段，以及 `hj_NullOuterTupleSlot`/`hj_NullInnerTupleSlot` 两个补空用的槽位；嵌套循环与合并连接同样各自有它们的空值槽位与游标字段。三者的状态与字段名不同，但职责是一一对应的：当前走到哪、当前元组、是否匹配、空值槽位。

## 机制是什么



执行侧的连接节点只消费优化器给定的计划形状：Nested Loop 逐条 outer 驱动内表重扫；Merge Join 依赖两路已按连接键有序，用标记与回退对齐重复键组；Hash Join 先用内表建哈希表再逐条探测外表，内存不足时按批溢写。三者的接手范围是元组流、状态机、参数传递与溢写，不包含连接顺序枚举、连接算法选择或代价估算。

本机制明确不负责连接类型合法性判定、行可见性与最终投影语义。连接类型（inner、semi、anti、left、right、full）只改变节点内的空值补齐与提前终止分支；`joinqual` 决定是否算作匹配，`qual` 决定是否真的返回该结果。参数化路径里的参数值由 `nestParams` 按 `PARAM_EXEC` 槽写入，再通过 `chgParam` 通知子树失效，这属于执行期参数协议而非计划搜索。

连接节点的实现模式是「**状态机 + 元组流**」：每个节点保存少量状态（是否需要新 outer、是否匹配过、当前比较位置、当前批次），每次 `ExecProcNode` 被调用时推进这个状态机一步，产出一条结果行（或继续到能产出一行为止）。之所以必须是状态机而不能写成简单的双重循环，是因为执行器是「一次要一行」（pull）的：外部可能随时停下来、参数可能变化触发重扫、连接的两侧也可能是另一些状态机。状态机让节点能在任意两次调用之间暂停与恢复。

连接节点的实现模式是「**状态机 + 元组流**」：每个节点保存少量状态（是否需要新 outer、是否匹配过、当前比较位置、当前批次），每次 `ExecProcNode` 被调用时推进这个状态机一步，产出一条结果行（或继续到能产出一行为止）。之所以必须是状态机而不能写成简单的双重循环，是因为执行器是「一次要一行」（pull）的：外部可能随时停下来、参数可能变化触发重扫、连接的两侧也可能是另一些状态机。状态机让节点能在任意两次调用之间暂停与恢复。

还可以从「谁扫描谁」的角度对比：嵌套循环是「每取一行外表就从头扫一遍内表」（所以内表适合有索引、能按参数定位）；合并连接是「两侧各自按顺序前进一次、遇到相等的键就配对」（所以要求两侧有序）；哈希连接是「先一次读完全部内表（建表）、再逐行读外表」（所以只要等值条件、并且内表能放进内存最好）。三者的效率假设完全不同，这也是为什么规划器要根据表大小、排序、可用索引、内存来选择。

## 怎么实现的



1. `ExecNestLoop` 是两段循环：`nl_NeedNewOuter` 为真时先从 outer 取一条元组，往 `econtext->ecxt_outertuple` 落位，清 `nl_MatchedOuter`，逐个把 `nestParams` 里 `OUTER_VAR` 变量求值写入 `ParamExecData`，把这些 paramno 加进 `innerPlan->chgParam`，再 `ExecReScan(innerPlan)`。
2. Nested Loop 的内层循环每次 `ExecProcNode(innerPlan)` 取一条内表元组。内表耗尽时置 `nl_NeedNewOuter`；如果此前没有匹配且连接类型是 left 或 anti，就用预先创建的 `nl_NullInnerTupleSlot` 组成空值补齐行并检查 `otherqual`。匹配分支里 `joinqual` 通过即置 `nl_MatchedOuter`，anti 连接直接跳过返回，`single_match`（semi 或 inner_unique）则在返回后强制换 outer。
3. `ExecReScanNestLoop` 只重扫 outer（且 `chgParam` 非空时留给首次 `ExecProcNode` 触发），代码注释明确要求它不得重扫 inner，因为内表通常是指索引扫描，运行期键值必须随新的 outer 元组重新绑定。
4. `ExecMergeJoin` 是显式状态机：`EXEC_MJ_INITIALIZE_OUTER/INITIALIZE_INNER` 取首个元组，`EXEC_MJ_SKIP_TEST` 在两侧不相等时按大小推进一侧，相等时 `ExecMarkPos(innerPlan)` 标记，随后 `JOINTUPLES` 逐条配对、`NEXTINNER` 推进内表，`NEXTOUTER` 取新外表后到 `TESTOUTER` 与已标记元组比较。
5. `MJCompare` 按 `mj_NumClauses` 逐个用 `ApplySortComparator` 比较已预求值的左右键，遇第一个非零即返回。若出现 NULL 对 NULL，或计划侧置了 `mj_ConstFalseJoin`，则把相等结果强制改成 +1，从而推进 inner 而不是判为匹配；内存分配切换到 `ecxt_per_tuple_memory`，避免比较函数泄漏留在长期上下文。
6. `ExecMergeJoin` 在 `TESTOUTER` 判定新 outer 仍等于标记元组时用 `ExecRestrPos(innerPlan)` 回到标记位置重扫这批内表重复键；`mj_SkipMarkRestore` 为真则跳过该动作，直接用当前内表位置。右/全连接时右路未匹配元组需要补空，`MJFillOuter`/`MJFillInner` 生成含空值槽的候选行并只做 `otherqual` 过滤。
7. `ExecHashJoin` 实为 `ExecHashJoinImpl(pstate, false)` 的并行无关外壳，内部状态机围绕 `hj_JoinState` 推进：`HJ_NEED_NEW_OUTER` 取外表并求哈希，`HJ_SCAN_BUCKET` 用 `ExecScanHashBucket` 在桶内游走，命中后检查 `joinqual`、置 `hj_MatchedOuter`、把 `HJTUPLE_MINTUPLE` 的头部匹配位标记上，再看 `single_match` 与 anti/right-anti 语义决定是否返回，`HJ_FILL_OUTER_TUPLE`、`HJ_FILL_INNER_TUPLES`、批次末端的 NULL 键元组补发都在同一循环内完成。
8. `ExecHashJoinNewBatch` 换批：先关掉上一批的外表临时文件；首批结束时关闭 skew 优化状态（`skewEnabled = false` 等）。随后从 `curbatch + 1` 起跳过内外两侧都为空的批次，但保留三类例外：外表连接必须处理只有外表的批、右/右反/全连接必须处理只有内表的批、以及在建表或开始外表扫描之后 `nbatch` 曾增长过时必须重扫该侧，因为其中元组可能要被重分配到更后面的批。真正选中的批会 `ExecHashTableReset`、回绕并重读该批内表文件边读边 `ExecHashTableInsert`、回绕外表文件，返回 true；扫到末尾返回 false。

实现上的共同套路：每个节点都有一个 `ExecInitXxx`（建状态、编译 `joinqual`/`otherqual`、建空值槽位、取哈希表等）、一个 `ExecXxx`（主循环/状态机）、一个 `ExecReScanXxx`（重置状态）、`ExecEndXxx`（释放）、以及状态枚举与辅助函数（`MJCompare`、`MJNextOuter`、`ExecHashJoinNewBatch`…）。三者都用 `econtext->ecxt_outertuple`/`ecxt_innertuple` 把当前元组放进表达式上下文，让 `joinqual` 在这些元组上求值。

另一个实现细节是「空值槽位」：为了输出「外连接补 NULL」的行，节点在初始化时建一个 `nl_NullInnerTupleSlot`（每列 NULL 的槽位）、`mj_NullOuterTupleSlot` 等；输出时优先用这些槽位拼出结果行 —— 这样表达式的求值代码不必区分「这是真的内表行还是补的空行」（两者都是槽位）。

实现上的共同套路：每个节点都有一个 `ExecInitXxx`（建状态、编译 `joinqual`/`otherqual`、建空值槽位、取哈希表等）、一个 `ExecXxx`（主循环/状态机）、一个 `ExecReScanXxx`（重置状态）、`ExecEndXxx`（释放）、以及状态枚举与辅助函数（`MJCompare`、`MJNextOuter`、`ExecHashJoinNewBatch`…）。三者都用 `econtext->ecxt_outertuple`/`ecxt_innertuple` 把当前元组放进表达式上下文，让 `joinqual` 在这些元组上求值。

另一个实现细节是「空值槽位」：为了输出「外连接补 NULL」的行，节点在初始化时建一个 `nl_NullInnerTupleSlot`（每列 NULL 的槽位）、`mj_NullOuterTupleSlot` 等；输出时优先用这些槽位拼出结果行 —— 这样表达式的求值代码不必区分「这是真的内表行还是补的空行」（两者都是槽位）。

实现上的另一共同点：**补 NULL 的槽位**。为了让外连接输出「未匹配行补空」的结果，节点在初始化时就建一个全 NULL 的槽位（`nl_NullInnerTupleSlot` 等）：输出时把「外层行 + 空内层行」拼成结果行（或把空外层行 + 内层行）。这样表达式的求值看到的是普通槽位，无需区分「是实际元组还是补的空」。

另外，**比较与哈希都在 per-tuple 内存里进行**：`MJCompare` 里会临时切到 `ecxt_per_tuple_memory` 再调排序比较函数；哈希计算也用该上下文。目的是这些调用可能分配临时数据，在每行重置的上下文里分配就不会累积。而哈希表本身、临时文件、标记的元组副本等是**节点跨行保留**的状态（有各自的生命周期：建表、换批、结束）。

## 一次操作里数据怎么变


### `ExecNestLoop` 的循环

`ExecNestLoop(NestLoopState *node)`：
1. `if (node->nl_NeedNewOuter)`（需要取新外表）：
   - `outerTupleSlot = ExecProcNode(outerPlan)`；若为空 → 结束（没有更多外表行 → 返回 NULL）；把它放进 `econtext->ecxt_outertuple`；
   - `node->nl_MatchedOuter = false`；
   - 对 `nl_NestLoopParams` 中每个 `NestLoopParam`：`value = ExecEvalExpr(param->paramval, econtext, &isNull)` —— 这里 `paramval` 是引用 `OUTER_VAR` 的表达式；把 `value`/`isNull` 写入 `ParamExecData[paramno]`（`prm_value`/`prm_isnull`）；并把 `paramno` 加进 `innerPlan->chgParam` 的 `Bitmapset`；
   - `ExecReScan(innerPlan)`（让内表从头扫描；但参数化内表的键值是否已通过 `chgParam` 的自动重扫来重新求值？实际上：若内表有 `chgParam`，它在下次 `ExecProcNode` 时会被 `ExecReScan`，而内表的运行时键会在其 `ExecReScan` 中根据参数值重算）…
2. 内层循环：`innerTupleSlot = ExecProcNode(innerPlan)`；
   - 若为空（内表耗尽）：`node->nl_NeedNewOuter = true`；若 `!node->nl_MatchedOuter` 且连接类型是 LEFT 或 ANTI → 用 `nl_NullInnerTupleSlot`（内表各列全 NULL 的槽位）构造结果行（外表行 + 空内表行），放入 `econtext->ecxt_innertuple`，然后只检查 `js_OtherQual`（`ExecQual(otherqual)`）；通过就返回结果（投影后）；否则回到步骤 1 取下一个外表行；
   - 若内表有元组：放入 `econtext->ecxt_innertuple`；如果 `js_JoinQual` 非空且不通过 → 继续取下一个内表行（循环）；
   - 匹配成功：`node->nl_MatchedOuter = true`；若是 `JOIN_ANTI` → 跳过（不返回；继续？不 —— anti 在匹配后整个外行就不该输出，应换下一个外行）；若是 `JOIN_SEMI`（或 `inner_unique` 的 single_match）→ 返回这一行（投影后）并设置 `nl_NeedNewOuter = true`（强制换下一个外行，不再取内表）；否则（普通 inner/left）检查 `js_OtherQual`，通过的话返回结果行（投影后），然后继续内层循环取下一个内表行。

（实际代码中这些分支交错在一个大循环与 `goto` 里，但逻辑就是「外层取一行 → 内层按 joinqual 逐行匹配 → 未匹配时补 NULL → 换下一个 outer」。）

### `ExecMergeJoin` 的状态机

`ExecMergeJoin(MergeJoinState *node)` 运行一个状态机（`mj_JoinState`），每步拿着 `outerTupleSlot`/`innerTupleSlot`：
- `EXEC_MJ_INITIALIZE_OUTER`：`outerTupleSlot = ExecProcNode(outerPlan)`（若空且是 RIGHT/FULL 外连接，仍有内表补 NULL 的路径；否则结束）；`mj_JoinState = EXEC_MJ_INITIALIZE_INNER`。
- `EXEC_MJ_INITIALIZE_INNER`：`innerTupleSlot = ExecProcNode(innerPlan)`；为空 → 进入相应的结束/补 NULL 状态；然后状态转 `EXEC_MJ_SKIP_TEST`。
- `EXEC_MJ_SKIP_TEST`：先判空（NULL 不匹配：某侧为 NULL 时按连接类型可能需要跳过该侧元组（`mj_OuterSkipQual`/`mj_InnerSkipQual` 判断哪些可跳过））；比较 `compare = MJCompare(node)`（比较已预求值的左右连接键）：
  - `compare > 0`（outer 键大）→ 推进 inner（取下一个 inner）：`MJ_NextInner`；
  - `compare < 0` → 推进 outer；
  - `compare == 0` → 进入 `EXEC_MJ_JOINTUPLES`。
- `EXEC_MJ_JOINTUPLES`：把 `innerTupleSlot` 标记（`ExecMarkPos(innerPlan)`），然后按 `joinqual` 检查这一对；若通过 → 设 `mj_MatchedOuter`/`mj_MatchedInner`、处理连接类型（SEMI → 直接返回并换 outer；ANTI → 匹配则结束这一 outer 等）；返回匹配行。
- `EXEC_MJ_NEXTINNER`：取下一个 inner，若它仍等于当前 outer（`MJCompare`==0）→ 继续 `JOINTUPLES`；否则进入 `EXEC_MJ_NEXTOUTER`。
- `EXEC_MJ_NEXTOUTER`：取下一个 outer；到 `EXEC_MJ_TESTOUTER`：与标记的 inner 元组比较：若相等 → `ExecRestrPos(innerPlan)`（回退到标记处，重新扫这组 inner 重复元组）；否则继续 `SKIP_TEST`。
- 结束路径：`EXEC_MJ_ENDOUTER`/`EXEC_MJ_ENDINNER`：一侧耗尽后，若连接类型需要（RIGHT/FULL 等）则用 `MJFillOuter`/`MJFillInner` 补 NULL 输出剩余元组（只检查 `otherqual`），直到没有更多。
- `mj_SkipMarkRestore` 为真时不调用 mark/restore（有些连接类型或场景不需要）。

### `ExecHashJoin` 的状态机与溢写

`ExecHashJoinImpl(pstate, parallel)`：状态机 `hj_JoinState`：
- `HJ_NEED_NEW_OUTER`：取外表一条元组（`ExecProcNode(outerPlan)`），若为空 → 结束（或进入内表未匹配行的补 NULL 阶段）；计算它的哈希（`ExecHashGetHashValue`）、确定桶号与批次；
- `HJ_SCAN_BUCKET`：`ExecScanHashBucket(node, econtext)` 在桶内遍历、按 `hashclauses` 比较；命中 → 检查 `joinqual`（hashclauses 是等值条件，joinqual 还包含其它连接条件）；通过 → 设置 `hj_MatchedOuter`、在哈希元组上设 `HJTUPLE_MATCH` 位（供 FULL/RIGHT 补内表未匹配行），按连接类型（SEMI/ANTI/single_match）决定是否返回；通常返回投影后的行；
  桶内没有更多 → 换下一个外表元组（或若 `hj_MatchedOuter` 为假且是 LEFT/FULL → 用 `hj_NullInnerTupleSlot` 补空输出）；
- `HJ_NEED_NEW_BATCH`：当前批处理完 → `ExecHashJoinNewBatch(node)`；若返回假（没有更多批）→ 结束。
  `ExecHashJoinNewBatch` 的步骤（见视图 7）：关闭上一批的外表临时文件；首批结束时关闭 skew 优化；从 `curbatch+1` 开始找下一批（至少一侧非空），但保留例外（左外连接须处理只有外表的批、右/全连接须处理只有内表的批、若 `nbatch` 建表后增长则重扫该侧）；选中后 `ExecHashTableReset`、回绕并重读该批内表文件（边读边 `ExecHashTableInsert`）、回绕外表文件、返回 true；到末尾返回 false。
- `HJ_FILL_OUTER_TUPLE`/`HJ_FILL_INNER_TUPLES`：未匹配的外表元组/内表元组补 NULL 后输出（只检查 `otherqual`）；内表未匹配用哈希元组上的 match 位判断（`ExecScanHashTableForUnmatched`）。
- 并行哈希连接：由并行 worker 各自处理（共享哈希表、协调）；`ExecHashJoinImpl` 的 `parallel` 分支不同。

## 边界与常见误解


- 以为连接节点会重新选择连接算法或连接顺序：不 —— 优化器已经选好 `NestPath`/`MergePath`/`HashPath`，执行节点只按这个形状执行。
- 以为嵌套循环的 inner 总可以「缓存后回绕」：不 —— 参数化内表（键值来自外层）不能靠 rewind 重放，必须按新参数重新扫描；`ExecReScanNestLoop` 不主动重扫 inner，由 `chgParam` 触发。
- 以为嵌套循环的 `ExecReScanNestLoop` 会重扫内表：不 —— 它只重扫 outer（如果需要）；内表的重扫是 inner 自己在 `ExecProcNode` 看到 `chgParam` 时做（`ExecReScan`）。
- 以为合并连接的「回退」是重新读文件：它是 `ExecMarkPos`/`ExecRestrPos`（内表的标记与恢复）—— 常见于 Materialize/排序等支持标记的节点。
- 以为合并连接的 NULL 键会匹配：不 —— NULL 不匹配（`MJCompare` 里 NULL 的特殊处理、`mj_ConstFalseJoin` 的强制 +1），会推进而不是配对。
- 以为哈希连接的哈希表会无限大：不 —— 受 `work_mem` 限制，会分批（`nbatch`）溢写到临时文件，逐批处理（`ExecHashJoinNewBatch`）。
- 以为哈希连接换批只是「读下一批」：还要 `ExecHashTableReset`、重建这一批的哈希表（重读该批内表文件边读边插）；且要处理「只有一侧非空」的批、`nbatch` 在运行中增长的例外（否则漏行）。
- 以为 `joinqual` 与 `qual` 是一回事：不 —— `joinqual` 决定「这两个元组是否匹配」，`qual`（其它过滤）决定「匹配之后这一行是否输出」；外连接补 NULL 的行只检查后者。
- 以为连接类型只影响「输出哪些行」：它还影响节点的提前终止（SEMI 找到一条就停、ANTI 匹配了就不输出）以及补 NULL 的路径。
- 以为哈希连接「用哈希值相等就匹配」：不 —— 哈希值相等只是进同一个桶，桶内仍要按 `hashclauses`（等值条件）比较；且 `hashclauses` 之外可能还有 `joinqual`。

## 关键取舍


- 源码事实：`ExecInitNestLoop` 在 `nestParams` 非空时把 `EXEC_FLAG_REWIND` 从 inner 子树的 eflags 中剔除，并在 `ExecNestLoop` 每次换 outer 时调用 `ExecReScan(innerPlan)`。放弃“内表缓存后回绕重放”换来按新参数重新走索引；若强行让内表支持 rewind，参数化索引扫描会拿到过期键值，或者需要额外缓存整表而失去参数化路径的意义。
- 源码事实：`MJCompare` 把 NULL 对 NULL 判成 +1 而不是 0，`ExecMergeJoin` 的标记/回退逻辑依赖这一点才能正确地推进内表。放弃“NULL 即相等”的直觉写法，是因为那会让重复键组边界判断出错，进而使 `TESTOUTER` 的回退分支把不匹配元组当成匹配重扫。
- 源码事实：hash join 的批数按 2 的幂增长，但 `nodeHashjoin.c` 头注释说明一旦某次加倍后出现“保留了全部或全部不保留元组”的批，就全局禁用继续增长，此后这些批只能超预算溢写。放弃继续加倍换取避免加倍后仍然切不开的批反复重写临时文件，代价是内存约束被突破，退化路径落到磁盘 I/O。
- 源码事实：`ExecHashJoinNewBatch` 在 `curbatch > 0` 时立即关闭上一批外表文件，并在跳过空批时顺手关闭其临时文件。放弃“保留所有批文件到最后统一清理”是为了尽早释放磁盘空间，代价是同一批不可能二次回放，只能依赖 `nbatch` 变化标记来决定哪些批必须重扫。

- **嵌套循环：每次换 outer 重扫 inner（参数化）**：让内表可以按外层值走索引（对高选择性连接极有效）；代价是内表被反复扫描（非参数化时由 Materialize 缓存减少代价）且参数变化导致不能 rewind。
- **合并连接依赖排序**：无需哈希内存、适合已有排序的输入（或能便宜排序的）；代价是若没有现成的排序需要 Sort 代价；重复键要「标记/回退」重扫（复杂度上升）。
- **哈希连接用哈希表**：等值、较大输入时高效（线性）；代价是要内存（`work_mem`），不足时溢写到临时文件分批处理、实现复杂（批次、skew、例外）。
- **把「连接类型」做成分支而非不同节点**：同一节点支持 INNER/LEFT/RIGHT/FULL/SEMI/ANTI；代价是状态机分支繁多（尤其补 NULL 与提前终止）。
- **`joinqual` 与 `qual` 分开**：正确性（外连接补 NULL 只检查后者）；代价是初始化时要分清哪些条件属于 join、哪些属于 other（规划时已标注）。
- **并行哈希连接共享哈希表**：多个 worker 合作建表/探测；代价是复杂的共享内存与协调（skew、批次、屏障）。

## 源码落点



| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `src/backend/executor/nodeNestloop.c` | `ExecNestLoop` | 双循环读外表、写 PARAM_EXEC、重扫内表并处理空值补齐与提前终止 |
| `src/backend/executor/nodeNestloop.c` | `ExecReScanNestLoop` | 只重扫 outer 并把状态重置为“需要新外表”，刻意不动 inner |
| `src/backend/executor/nodeMergejoin.c` | `ExecMergeJoin` | 推进 merge join 状态机、执行标记/回退与补空分支 |
| `src/backend/executor/nodeMergejoin.c` | `MJCompare` | 逐连接子句比较已预求值的排序键并处理 NULL 与常量假子句 |
| `src/backend/executor/nodeHashjoin.c` | `ExecHashJoin` | 并行无关的 hash join 状态机入口，按桶探测并维护补空与批次切换 |
| `src/backend/executor/nodeHashjoin.c` | `ExecHashJoinNewBatch` | 选择下一批、关闭旧批文件、重建哈希表并回绕外表文件 |

- `src/backend/executor/nodeNestloop.c`：`ExecInitNestLoop`、`ExecNestLoop`、`ExecReScanNestLoop`、`ExecEndNestLoop`。
- `src/backend/executor/nodeMergejoin.c`：`ExecInitMergeJoin`、`ExecMergeJoin`、`MJCompare`、`MJFillOuter`、`MJFillInner`、`ExecMarkPos`/`ExecRestrPos`（通用）。
- `src/backend/executor/nodeHashjoin.c`：`ExecInitHashJoin`、`ExecHashJoinImpl`、`ExecHashJoin`、`ExecHashJoinNewBatch`、`ExecScanHashBucket`（在 `nodeHash.c`）。
- `src/backend/executor/nodeHash.c`：`ExecInitHash`、`ExecHash`（MultiExec，建哈希表）、`ExecHashTableInsert`、`ExecHashTableReset`。
- `src/include/executor/nodeNestloop.h`、`nodeMergejoin.h`、`nodeHashjoin.h`：各 `State` 结构与状态枚举。
- `src/backend/executor/execExpr.c`：`ExecInitJoinExpr`/`ExecInitQual` 等用于 joinqual/otherqual 的编译。

- `src/backend/executor/nodeNestloop.c`：`ExecInitNestLoop`、`ExecNestLoop`、`ExecReScanNestLoop`、`ExecEndNestLoop`。
- `src/backend/executor/nodeMergejoin.c`：`ExecInitMergeJoin`、`ExecMergeJoin`、`MJCompare`、`MJFillOuter`、`MJFillInner`。
- `src/backend/executor/nodeHashjoin.c`：`ExecInitHashJoin`、`ExecHashJoinImpl`、`ExecHashJoin`、`ExecHashJoinNewBatch`。
- `src/backend/executor/nodeHash.c`：`ExecInitHash`、`ExecHash`（`MultiExec`，建哈希表）、`ExecHashTableInsert`、`ExecHashTableReset`、`ExecScanHashBucket`。
- `src/include/executor/nodeNestloop.h`、`nodeMergejoin.h`、`nodeHashjoin.h`：各 `State` 结构与状态枚举。
- `src/backend/executor/execExpr.c`：`ExecInitJoinExpr`、`ExecInitQual`（joinqual/otherqual 的编译）。

## 参考


- [PostgreSQL 文档：连接类型与连接计划](https://www.postgresql.org/docs/current/queries-table-expressions.html) —— 说明 inner/semi/anti/outer 连接语义，对应节点里的空值补齐与提前终止分支。
- [PostgreSQL 官方源码：Hash Join 实现](https://github.com/postgres/postgres/blob/master/src/backend/executor/nodeHashjoin.c) —— 支撑混合哈希连接、批次加倍与溢写退化路径的描述。
- [PostgreSQL 官方源码：Merge Join 状态机](https://github.com/postgres/postgres/blob/master/src/backend/executor/nodeMergejoin.c) —— 支撑标记/回退与多子句键比较流程。

- [PostgreSQL 源码：nodeNestloop.c](https://github.com/postgres/postgres/blob/master/src/backend/executor/nodeNestloop.c)
- [PostgreSQL 源码：nodeMergejoin.c](https://github.com/postgres/postgres/blob/master/src/backend/executor/nodeMergejoin.c)
- [PostgreSQL 源码：nodeHashjoin.c](https://github.com/postgres/postgres/blob/master/src/backend/executor/nodeHashjoin.c)
- [PostgreSQL 文档：EXPLAIN 中的连接](https://www.postgresql.org/docs/current/using-explain.html)

## 与主核 / AI 的关系


暂无直接对应。主核若要实现连接算子，可复用“outer 驱动重扫 + 有序双路标记 + 哈希分批溢写”的骨架；但参数化键绑定、批次增长禁用条件和标记回退语义需要按主核的执行模型与内存预算重新设计。

三种连接的执行是「按数据形态选择算法」的教科书案例：嵌套循环 = 两次扫描 + 参数化索引（适合小外大内且可索引）；合并连接 = 归并（适合已排序）；哈希连接 = 哈希表（适合等值）。它们共同的工程要点值得迁移到其他流式系统：**状态机 + 拉取**（能暂停/恢复）、**参数化与重扫**（按上层值重走索引）、**内存上限下的溢写/分批**、以及**在同一节点内用分支表达语义变体（连接类型）**。哈希连接的分批机制尤其与大数据/spill-to-disk 的思路相通。


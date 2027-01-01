---
project: postgres
feature: append-and-subplans
page_type: feature
schema_version: 2
refs:
  - path: src/backend/executor/nodeAppend.c
    symbols: [ExecAppend, choose_next_subplan_for_leader]
  - path: src/backend/executor/nodeMergeAppend.c
    symbols: [ExecMergeAppend]
  - path: src/backend/executor/nodeSubplan.c
    symbols: [ExecSubPlan, ExecSetParamPlan]
---

# Append 族与子计划

<figure class="wiki-viz" data-viz="postgres-f11-append-and-subplans" data-kind="flow-chart" data-title="Append 族与子计划：多路拼接、归并与子查询执行"></figure>

## 一句话职责


Append 族汇合多个子计划的行流，SubPlan 与 initplan 则在表达式求值点执行子查询并传回标量、布尔或参数结果。

`Append` 族与子计划的执行：`ExecAppend` 先按 `as_valid_subplans`（运行期分区裁剪）选有效子计划、逐个拉取并直接传递 child slot（`choose_next_subplan_for_leader` 用 `pa_lock` 与 `pa_finished` 做并行 Append 的分配）；`ExecMergeAppend` 初始化拉取每路首行入 `binaryheap`，每次输出堆顶并推进该 child（`binaryheap_replace_first`/`remove_first`）；`ExecSubPlan` 强制正向并经 `useHashTable` 分派到 `ExecScanSubPlan`（注入 `parParam`→`ParamExecData`、设 `chgParam`、ReScan、按子链接类型累积）或 `ExecHashSubPlan`（`buildSubPlanHash` 建主表与 NULL 辅助表），`ExecSetParamPlan` 处理一次性的 InitPlan。

## 先讲个场景


执行器里还有两类「把多个（子）计划组织起来」的节点：
**Append 族**：
- `Append`：把多个子计划的结果按顺序拼成一条流 —— 先耗尽第一个 child，再切到下一个。它有几个变体：普通的顺序拼接；带**运行期分区裁剪**（执行时才根据参数值排除掉不可能匹配的分区子计划）；**异步 child**（让多个「可能很慢」的子计划并发地推进，重叠 I/O 与计算）；以及**并行感知**的 Append（在并行查询里把子计划（partial）分配给 leader/worker）。
- `MergeAppend`：不是拼接，而是**多路归并**。它假定每个 child 的结果已经按排序键有序（例如每个分区上的索引扫描），然后像归并排序的合并那样，从各路当前的头部取最小（或最大）的那个输出 —— 用一个二叉堆（`binaryheap`）维护「每路当前元组」的排序，取一个就替换堆顶。这样得到的结果是全局有序的，可用于分区表上的 `ORDER BY …` 或给 `Merge Join` 当有序输入。
**SubPlan（子计划）**：出现在**表达式**里的计划。`WHERE x IN (SELECT y ...)`、`EXISTS (...)`、标量子查询 `(SELECT max(x) ...)` 这些，在规划阶段被变成了表达式中的一个 `SubPlan` 节点（或 `InitPlan`，若它不相关、只需要算一次）。执行时，当求值的表达式遇到 `SubPlan`，执行器就运行那个子计划，按其类型（EXISTS、ANY/ALL、标量、ARRAY 等）读取结果。如果子计划是**相关**的（引用了外层的值），每次求值都要按当前外层行重新传参（`parParam`）并重扫；如果**不相关**且比较是等值的，可以先把子查询的结果建成哈希表（`ExecHashSubPlan`）供快速查找；`InitPlan` 则只在需要时执行一次，把结果写进执行器参数（`PARAM_EXEC`）供后续引用。
这一页讲：`ExecAppend` 的顺序拼接与运行期裁剪、`ExecMergeAppend` 的堆归并、并行 Append 的 leader/worker 分配；以及 `ExecSubPlan`/`ExecScanSubPlan` 的参数注入与重扫、`ExecHashSubPlan` 的三值逻辑、`ExecSetParamPlan`（InitPlan）以及 CTE 子计划的独立路径。

## 数据结构长什么样



### `AppendState` 与 `MergeAppendState`

`AppendState`（`nodeAppend.c`）继承 `PlanState`，字段：`appendplans`（子 `PlanState *` 的数组）、`as_nplans`（子计划数）、`as_whichplan`（当前子计划下标）、`as_valid_subplans`（有效子计划的 `Bitmapset`，运行期裁剪后）、`as_pruned`、`as_valid_subplans_identified`、`as_asyncplans`/`as_nasyncplans`（异步子计划的下标数组）、`as_asyncresults`/`as_nasyncresults`、`as_pstate`（`ParallelAppendState *`，并行时）、`as_finished`（每个子计划是否完成的布尔数组，并行用）。

`MergeAppendState`：`mergeplans`、`ms_nplans`、`ms_whichplan`、`ms_slots`（每个 child 当前元组的 `TupleTableSlot **` 数组）、`ms_heap`（`binaryheap *`：按排序键比较 child 下标）、`ms_heap_size`、`ms_initialized`、`ms_valid_subplans`、`ms_pruned` 等。排序的「键」来自计划的 `sortColIdx`/`sortOperators`/`sortCollations`/`sortNullsFirst`（`ExecInitMergeAppend` 建 `SortSupport` 数组），比较由堆的比较回调完成（取较小者放堆顶）。

### `SubPlanState`

`SubPlanState`（`nodeSubplan.h`）有：`subplan`（对应的 `SubPlan` 节点）、`planstate`（子计划的根 `PlanState`）、`args`（外层参数表达式列表：每个相关参数的求值表达式）、`parParam`（对应参数号列表）、`setParam`（InitPlan 的参数号数组，结果写到这里）、`paramExec`（用于 `ExecSetParamPlan` 中获取参数值的上下文）、`useHashTable`（是否使用哈希子计划）、`hashTbl`/`hashNullTbl`（主哈希表与含 NULL 的辅助表）、`hashDesc`、`hash_keys`、`lhs_hash`/`lhs_hash_nulls`、`hashSubplanStale`、`subLinkType`（`EXISTS_SUBLINK`/`ALL_SUBLINK`/`ANY_SUBLINK`/`EXPR_SUBLINK`/`ARRAY_SUBLINK`/`ROWCOMPARE_SUBLINK`/`MULTIEXPR_SUBLINK`）等。`SubPlan` 节点（`plannodes.h`）里存着 `subLinkType`、`testexpr`、`paramIds`、`parParam`、`args`、`setParam`、`plan_id`（子计划在 `PlannedStmt.subplans` 里的编号）等。

### `binaryheap`：多路归并用的堆

`MergeAppend` 的堆是一个通用的 `binaryheap`（`lib/binaryheap.c`）：它是一个数组（下标从 1 开始）加一个元素比较函数。调用者把「元素」放进去（这里是「某个 child 的下标」），堆按排序键比较两个 child 当前的头部元组（`MergeAppendState.ms_slots[i]`）。注意这里有个巧妙之处：比较不是直接比较两个 `Datum`，而是通过 `SortSupport` 的 comparator 比较「每个 child 当前行的排序键列」—— 建堆时把每路首行填进 `ms_slots`，之后比较的就是这些槽位。每次取出（`binaryheap_first`）后，取该 child 的下一行：成功 → `binaryheap_replace_first`（替换根并调整）；失败 → `binaryheap_remove_first`（删除根再重排）。所以堆的大小就是「还有数据的 child 数」，最多 `ms_nplans`。

### `ParallelAppendState`：共享的分配状态

`ParallelAppendState` 位于共享内存（`dsa` 或 shm），字段：`pa_lock`（`LWLock`，保护对下面数组的访问）、`pa_finished`（每个子计划一个 `bool`：它是否已完成 —— 对「非 partial」的计划，一选中即置真；对 partial，等执行它的 worker 完成才置真）、`pa_valid`、`pa_nplans` 等。`ExecInitParallelPlan`（在 `execParallel.c`）把 `ParallelAppendState` 建在共享区并把它的地址放进 `as_pstate`；worker 初始化时也从共享区取出它。leader 与 worker 的「挑哪个子计划」都要先拿 `pa_lock`（`choose_next_subplan_for_leader` 用 `LW_EXCLUSIVE`；worker 类似）。这个「锁 + 共享完成数组」就是 Append 的并行调度器。

### 子计划里的「参数」与「结果」放在哪里

`SubPlan`（计划节点）与 `SubPlanState`（执行状态）里，和参数相关的字段有好几组，容易混：`parParam` 是一组「参数号」（`PARAM_EXEC` 的编号，子计划在求值时需要这些参数的值）；`args` 是与之等长的一组「外层表达式」（每个参数的值要在这个外层 `econtext` 上求出来）；`paramIds` 是 `SubPlan` 里记录它依赖的参数号集合（供计划生成/优化用）；`setParam` 则是 `InitPlan` 专用的「输出参数号」—— `ExecSetParamPlan` 把结果写进那里。相关子计划求值时，`ExecScanSubPlan` 对每个 `parParam[i]` 用 `args[i]` 在 `econtext` 上求值（`ExecEvalExpr`），写进 `ParamExecData` 的对应项（`prm_value`/`prm_isnull`），并把参数号加入子计划的 `chgParam`，随后 `ExecReScan` 让子计划按新参数重新执行。

哈希子计划的结果放在 `SubPlanState.hashTbl`（主哈希表：键是子查询「测试列」的值，值可以是任意状态量）与 `hashNullTbl`（专门记录「这一列是 NULL」的行）：`buildSubPlanHash` 执行子计划一次、逐行把测试列插入两张表，并记下 `hashtable` 的 `hashFuncs`/`hashCollations`/`hashKeys`（比较函数与类型）；`lhs_hash`/`lhs_hash_nulls` 用来保存「左值」的哈希与空值标志。一旦子计划的结果过期（`hashSubplanStale`），下次求值会重建。`InitPlan` 的结果放在 `ParamExecData.setParam[i]` 指向的「执行器参数槽」里，类型在 `paramExecTypes` 中，值可能是 `Datum` 或一个堆元组/数组的指针 —— 所以 `ExecSetParamPlan` 对传引用类型的值要 `datumCopy` 或 `heap_copytuple` 到长寿命内存中。

## 机制是什么



普通 Append 按顺序耗尽一个 child 后切到下一个；运行期分区裁剪可先过滤无效 child，异步 child 可与同步 child 重叠推进。MergeAppend 不拼接而是按排序键从各 child 的当前头部取最小/最大项，保持合并结果有序。并行感知 Append 通过共享 finished 标志和锁把 partial subplan 分配给 worker/leader。

SubPlan 是表达式内嵌的计划执行入口：相关子计划在每次表达式求值时按 `parParam` 设置参数并重扫，未相关且可哈希的子计划则预建结果哈希表。initplan 不经 `ExecSubPlan` 逐次调用，而由 `ExecSetParamPlan` 在需要其输出参数时执行一次并写入 `PARAM_EXEC`；CTE 子计划由 CTE scan/tuplestore 协议消费，不能冒充普通 SubPlan。这些节点不负责规划期把子查询拉平、改写成 join、生成计划或判断分区裁剪表达式的语义。

`Append` 族是「多个子计划输出流」的调度器：决定「从哪一路取下一个元组」。Append 的顺序拼接是最简单的（一个耗尽换下一个）；MergeAppend 则要维护「各路头部的顺序」（堆）来保证全局有序；并行 Append 进一步把「哪一路由谁取」变成共享状态的分配问题（锁 + 完成标志）。

`SubPlan` 是「子查询作为表达式值」的执行形态：它的求值可能触发一个子计划的**执行**。关键变量是「相关性」与「语义类型」：相关（依赖外层当前行的值）→ 每次重扫；不相关 → 可能一次算好（InitPlan）或预建哈希表（`ExecHashSubPlan`）；语义类型（EXISTS/ANY/ALL/EXPR/ARRAY）决定怎么累积结果与何时可以提前结束（EXISTS 找到一行即可）。

`Append` 族是「多个子计划输出流」的调度器：决定「从哪一路取下一个元组」。Append 的顺序拼接是最简单的（一个耗尽换下一个）；MergeAppend 则要维护「各路头部的顺序」（堆）来保证全局有序；并行 Append 进一步把「哪一路由谁取」变成共享状态的分配问题（锁 + 完成标志）。

`SubPlan` 是「子查询作为表达式值」的执行形态：它的求值可能触发一个子计划的**执行**。关键变量是「相关性」与「语义类型」：相关（依赖外层当前行的值）→ 每次重扫；不相关 → 可能一次算好（InitPlan）或预建哈希表（`ExecHashSubPlan`）；语义类型（EXISTS/ANY/ALL/EXPR/ARRAY）决定怎么累积结果与何时可以提前结束（EXISTS 找到一行即可）。

另一个角度：`Append` 族与 `SubPlan` 都是「在计划树里藏了另一层计划」的结构。Append 的每个 child 是一个完整的“子计划”（甚至可能是复杂的树）；`SubPlan` 本身就是一个计划（`Plan *`）在表达式的某个位置。执行器对这类“嵌套”处理的共同方式就是「递一次调用到另一边」—— `ExecProcNode(child)` 或 `ExecProcNode(subplan.planstate)` —— 这就回到了最根本的 `PlanState` 接口上。理解这一点后，嵌套的计划（Append 的分区、SubPlan 的子查询、InitPlan 的一次性）都只是「在这个统一的接口上递归」而已。

## 怎么实现的



1. `ExecAppend` 首次调用时根据 `as_valid_subplans` 选同步子计划，并启动 async child 请求；同步计划逐个 `ExecProcNode` 拉取，child 返回 tuple 即原 slot 直接向上传递，child EOF 后选下一个。若异步请求尚未完成，就等待/轮询事件后再归并结果。
2. 并行感知 Append 的 leader 通过 `choose_next_subplan_for_leader` 获取 `ParallelAppendState.pa_lock` 排他锁，按分配顺序寻找未完成子计划；选择非 partial 计划即把它标为 finished，partial 计划则只在某 worker 执行完时标记完成，允许多 worker 合作跑同一 partial child。
3. `ExecMergeAppend` 首次从每个有效 child 各取一个 tuple，child 编号加入 `binaryheap`；之后只推进堆顶对应 child 并替换/移除该项。异步 child 在首次阶段可并发发请求，但合并期间最多对当前堆顶有一个未完成请求，因为必须知道其下一项才能决定全局最小输出。
4. `ExecSubPlan` 先强制正向扫描，然后按 `useHashTable` 分到 `ExecHashSubPlan` 或 `ExecScanSubPlan`。扫描式路径把 `parParam` 加到 child `chgParam` 后调用 `ExecReScan`，逐行按 EXISTS、ANY/ALL、EXPR、ARRAY 等 SubLink 类型累积结果；EXPR/MULTIEXPR/ROWCOMPARE 多行会触发 cardinality violation。
5. 哈希式 SubPlan 不允许直接相关参数；首次或 stale 时执行 `buildSubPlanHash` 建主表及含 NULL 的辅助表。LHS 无 NULL 时先精确 probe，若未匹配且右侧有 NULL 行，再用 partial match 判定 SQL 三值逻辑的 UNKNOWN；空子计划立即返回 false。
6. `ExecSetParamPlan` 校验 initplan 未相关且非 CTE/ANY/ALL，切换到 per-query memory context 正向执行。EXISTS/ARRAY/EXPR 等结果转存到 `ParamExecData` 的 `setParam`；by-reference 值先复制 heap tuple 或数组，避免 child slot 生命周期结束后悬空。
7. 子计划结束与重扫通过 `ExecReScanSubPlan` 等清理/失效路径重置哈希表或标记 stale；CTE 不可从 `ExecSubPlan`/`ExecSetParamPlan` 进入，executor 对这种误用显式报错。

实现上，`Append` 的重点在「状态 + 选择下一个」：`as_whichplan` 记录当前子计划；每次 `ExecProcNode` 返回空就换下一个。分区裁剪把「哪些子计划有效」提前算成 `as_valid_subplans`（一个位图），执行时只在这些里选（并且 `ExecReScanAppend` 在参数变化后可能重算）。`MergeAppend` 的重点在「堆 + 每路的槽位」：`ms_slots` 为每个 child 保存当前元组（不能直接引 child 的 slot 因为下一次取会覆盖），`ms_heap` 以排序键比较其下标。

`SubPlan` 的实现围绕「参数」与「内存」：相关参数从外层的 `econtext` 求值后写进 `ParamExecData`，并把参数号加进子计划的 `chgParam`（使它在 `ExecProcNode` 前被 `ExecReScan`）；结果的 `Datum` 常分配在 `ecxt_per_tuple_memory`（随每行重置），而 InitPlan 的结果必须复制到 `per-query` 内存（或堆元组）以防悬空。哈希子计划为三值逻辑留了「含 NULL」的辅助表。

实现上，`Append` 的重点在「状态 + 选择下一个」：`as_whichplan` 记录当前子计划；每次 `ExecProcNode` 返回空就换下一个。分区裁剪把「哪些子计划有效」提前算成 `as_valid_subplans`（一个位图），执行时只在这些里选（并且 `ExecReScanAppend` 在参数变化后可能重算）。`MergeAppend` 的重点在「堆 + 每路的槽位」：`ms_slots` 为每个 child 保存当前元组（不能直接引 child 的 slot 因为下一次取会覆盖），`ms_heap` 以排序键比较其下标。

`SubPlan` 的实现围绕「参数」与「内存」：相关参数从外层的 `econtext` 求值后写进 `ParamExecData`，并把参数号加进子计划的 `chgParam`（使它在 `ExecProcNode` 前被 `ExecReScan`）；结果的 `Datum` 常分配在 `ecxt_per_tuple_memory`（随每行重置），而 InitPlan 的结果必须复制到 `per-query` 内存（或堆元组）以防悬空。哈希子计划为三值逻辑留了「含 NULL」的辅助表。

实现上的几个细节：其一，`SubPlan` 的「强制正向」：`ExecSubPlan` 会临时把 `estate->es_direction` 置为 `ForwardScanDirection`（因为子查询的结果不能依赖外层游标的扫描方向，必须能读到完整结果）；其二，子查询结果的 `Datum` 常需要在 `econtext->ecxt_per_tuple_memory` 中分配，但 `InitPlan` 的结果必须复制到更长寿命的地方（`per-query` 内存）—— 因为它的值会被后续多次引用；其三，哈希子计划里的 NULL 处理：SQL 的 `x IN (S)` 在 `S` 含 NULL 时可能返回 UNKNOWN，所以实现里另有一张「含 NULL」的辅助表，用来在未命中主表时判断是否应当返回 NULL。

## 一次操作里数据怎么变


### `ExecAppend` 与运行期裁剪

`ExecAppend(AppendState *node)`：
1. 首次（`!node->as_pruned`）：如果节点带有运行期分区裁剪信息（`as_valid_subplans_identified` 未定，或需要重新裁剪），调用 `ExecSetRuntimePartitionPruningInfo`（或由 `ExecInitAppend`/`ExecReScanAppend` 预先做的裁剪）—— 根据当前参数值与分区键的值算出 `as_valid_subplans`（一个 `Bitmapset`；只留下可能匹配的子计划）。`ExecAppend` 之后还可能需要（在 Rescan 时）重新裁剪。
2. 若 `as_whichplan` 还没指向有效子计划 → 找下一个有效子计划（`choose_next_subplan`；并行时用 leader/worker 的分配函数）。
3. `slot = ExecProcNode(appendplans[whichplan])`；若返回非空 → 直接返回该 slot（**不复制**，就是把 child 的槽位传上去）。若为空 → 当前 child 耗尽 → 找下一个有效子计划；若无更多 → 返回 NULL。
`ExecReScanAppend`：重置状态，可能需要重新裁剪（参数变了）；`ExecEndAppend` 释放。

### `ExecMergeAppend`

`ExecMergeAppend(MergeAppendState *node)`：
1. 首次（`!node->ms_initialized`）：对每个有效 child 调 `ExecProcNode(mergeplans[i])`；取到元组的 child，把它的下标放进 `ms_heap`（二叉树堆，按排序键比较）。为空（该 child 没有行）的 child 不入堆。若使用异步 child，可在此时把各路的异步请求都发出（`ExecAppendAsyncRequest` 一类）。
2. 循环：若堆为空 → 返回 NULL。`i = ms_heap` 的根（最小元组的 child 下标）。把它 `ms_slots[i]` 的内容**复制**到结果槽位（`ExecCopySlot`/`ExecStoreTuple`，因为下一步该 child 的槽位会被覆盖）；或者若可以直接引用（由 slot ops 与生命周期支持）则用引用。
3. 推进该 child：`slot = ExecProcNode(mergeplans[i])`；若新元组存在 → 更新 `ms_slots[i]` 并 `binaryheap_replace_first`（重新按排序键下沉）；若为空 → `binaryheap_remove_first`（移除该项）。返回刚才的结果槽位。
（细节：`ms_heap` 的比较函数用 `SortSupport` 与 `sortColIdx` 等；异步 child 的等待/取数在需要时完成。）

### 并行 Append 的分配

`choose_next_subplan_for_leader(AppendState *node, ...)`：
- `LWLockAcquire(&pstate->pa_lock, LW_EXCLUSIVE)`；
- 若 `node->as_whichplan` 是最后等 → 没有更多；否则从当前位置按顺序找下一个 `!pstate->pa_finished[i]` 且「未分配」的子计划；
- 选中后：若是「非 partial」子计划 → 置 `pa_finished[i] = true`（它只应由 leader 执行，执行完则完成）；若是 partial → 不立即 finish（等 worker 完成时标记）；
- 释放锁，返回 true（还设置 `node->as_whichplan`）。
`choose_next_subplan_for_worker`：worker 从共享的 `pa_finished` 数组里认领未完成的子计划（同样持锁）；`ExecParallelFinishAppend`/`ExecEndAppend` 里清理共享状态。这样多个 worker 可以各自执行不同的 Append 子计划，而 leader 负责协调。

### `ExecSubPlan` 与 `ExecScanSubPlan`

`ExecSubPlan(SubPlanState *node, ExprContext *econtext, bool *isNull)`：
- 先 `if (!node->planstate) ...`；把 `estate->es_direction` 强制设为正向（`Guard`）：子查询的求值不关心游标的扫描方向（必须能得到完整的结果）。
- 若 `node->useHashTable` → `return ExecHashSubPlan(node, econtext, isNull)`；否则 `return ExecScanSubPlan(node, econtext, isNull)`。
`ExecScanSubPlan`：
1. `ResetExprContext(econtext)`（或依调用）；把 `node->parParam` 里的参数号加入子计划的 `chgParam`；对 `node->parParam[i]`（相关参数）用 `args[i]` 在当前 `econtext` 求值（`ExecEvalExpr`）得到值，写进 `ParamExecData[paramno]`（`prm_value`/`prm_isnull`）。然后 `ExecReScan(node->planstate)`（有参数变化时；只要 `node->parParam` 非空就重新扫）。
2. `switch (node->subplan->subLinkType)`：
   - `EXISTS_SUBLINK`：`slot = ExecProcNode(subplan)`；若有元组 → 结果 true（短路，不再读）；若空 → false（isNull 依情况）。
   - `ALL_SUBLINK` / `ANY_SUBLINK`：循环读子计划的元组，把它的「测试列」取出与左值（`testexpr` 的求值结果，存在 `econtext->ecxt_param_exec_vals` 或类似）按比较操作符比较（`ExecEvalExpr` 求 `testexpr`，其中 `PARAM_SUBLINK` 被替换成子计划的输出值）；累积结论（ANY：有一条比较为真 → true，否则 false 或 NULL；ALL：有一条为假 → false）。NULL 语义：比较结果为 NULL 时按三值逻辑。
   - `EXPR_SUBLINK`：取子计划的第一行、第一列；若还有第二行 → `ereport(ERROR, "more than one row returned by a subquery used as an expression")`（cardinality violation）。
   - `ARRAY_SUBLINK`：把一列的值收集进数组（`construct_md_array`）；空 → 空数组。
   - `ROWCOMPARE_SUBLINK`/`MULTIEXPR_SUBLINK`：行比较/多列比较。
3. 返回值（或 isNull）；`per tuple` 的内存（数组/值）放在 `ecxt_per_tuple_memory`。

### `ExecHashSubPlan` 与 InitPlan

`ExecHashSubPlan(SubPlanState *node, ExprContext *econtext, bool *isNull)`（用于不相关且可哈希的 ANY/ALL）：
- 若 `node->hashTbl == NULL` 或 `hashSubplanStale` → `buildSubPlanHash(node, econtext)`：执行子计划，把每一行的「测试列」值插进 `hashTbl`（主表）与 `hashNullTbl`（含 NULL 值的行）；同时记录是否有 NULL 行。
- 左值（`testexpr` 的左侧）求值：若为 NULL → 对 `x IN (...)`（= ANY）结果是 NULL（`isNull = true`）；否则在其哈希值下查 `hashTbl`：找到了 → 结果取决于 IN/EXISTS 等类型；没找到 → 若 `hashNullTbl` 非空（子查询有 NULL 行）→ 结果可能是 NULL（三值逻辑：x 与 NULL 比较为 UNKNOWN）→ `*isNull = true`；否则 false。
- 空子计划（没有行）→ 直接返回 false（IN 空集为 false）。
`ExecSetParamPlan(SubPlanState *node, ExprContext *econtext, ...)`（InitPlan）：
- 断言 `subLinkType` 是 `EXISTS`/`ANY`/`ALL`/`EXPR`/`ARRAY` 之一，且不是 CTE；校验它不相关（`node->parParam == NIL`）。
- 切到 per-query 内存上下文（结果要活得比一次表达式求值更久），设正向扫描；
- 执行子计划（逐行）：对 EXISTS → 有一行即 true；EXPR → 取一行一列并检查只有一行；ARRAY → 收进数组；EXISTS/ANY/ALL → 布尔。
- 把结果写到 `ParamExecData[param->setParam[i]]` 的 `prm_value`；by-reference 类型要复制（`datumCopy` 到当前内存；`tuplestore` 的堆元组要 `heap_copytuple`）—— 因为子计划结束后其槽位/元组可能失效。
- 设 `prm_isnull`；对子计划执行后可能清除对应参数（防止复用旧值）。
CTE 子计划不通过 `ExecSubPlan`/`ExecSetParamPlan` 执行 —— 它有独立的 `CTEScan`/tuplestore 路径（若误用会报错）。`ExecReScanSubPlan`：重置 `hashTbl`（或设 `hashSubplanStale`）以便下次重建。

## 边界与常见误解


- 以为 Append 会排序：不 —— 普通的 Append 只是顺序拼接（子计划的结果各自独立）；`MergeAppend` 才按排序键多路归并（要求每个 child 已有序）。
- 以为 Append 会复制每个 child 的元组：不 —— 它直接传递 child 的槽位（不复制）；父节点要遵守「槽位属于当前 child」的生命周期约定。
- 以为运行期分区裁剪会影响语义：不 —— 它只根据运行时参数值排除掉「不可能匹配」的分区子计划（一种优化），结果应等价。
- 以为 MergeAppend 每次线性扫描所有 child 的头部：不 —— 它用二叉堆（`binaryheap`）维护，每次只替换/移除堆顶（O(log N)）。
- 以为合并期间可以同时有多个异步请求在飞：不 —— 必须知道「堆顶 child 的下一项」才能决定全局最小，所以最多对当前堆顶有一个未完成请求。
- 以为并行 Append 的每个 worker 都随机拿子计划：不 —— leader 持 `pa_lock` 按顺序分配；非 partial 子计划只由 leader 执行（选到即标 finished），partial 可被多个 worker 合作。
- 以为 `SubPlan` 都是「每次求值重扫」：不 —— 不相关的存在量词/标量/ARRAY 可以变成 InitPlan（算一次）；不相关且可哈希的 ANY/ALL 可以预建哈希表（`ExecHashSubPlan`）。
- 以为相关的 SubPlan 可以缓存结果：不 —— 相关意味着结果依赖外层当前行的值，每次求值都要按新参数（`parParam`）重扫。
- 以为 `x IN (子查询)` 的 NULL 语义简单：不 —— 子查询有 NULL 值时，`x IN (...)` 可能返回 NULL（三值逻辑）；哈希子计划因此有「主表 + 含 NULL 的辅助表」，并处理 partial match 为 UNKNOWN 的情形。
- 以为 `InitPlan` 是 `ExecSubPlan` 的另一种调用方式：不 —— 它由 `ExecSetParamPlan` 在（第一次）需要其输出参数时执行一次，把结果写进 `PARAM_EXEC`；且要求相关参数为空、不是 CTE/ANY/ALL。
- 以为 CTE 子计划也是普通 SubPlan：不 —— CTE 有自己的 tuplestore/CTEScan 协议（CTE 可能被引用多次，需要物化）；executor 在 `ExecSubPlan`/`ExecSetParamPlan` 里遇到 CTE 会报错。

## 关键取舍


- 源码事实：Append 直接向上传递 child slot，不额外复制成统一 tuple；初始化时仅为 end-of-stream 建结果 slot。这样避免每条行都做投影/拷贝，代价是父节点必须遵守 slot 由当前 child 所有的生命周期约定。
- 源码事实：MergeAppend 用 binary heap 而不是每次线性扫描所有 child 头部；每次只需替换堆顶，适合多路归并，但需要为每个 child 保存当前 slot 和堆状态，初始化也必须先拉到每路首行。
- 源码事实：`choose_next_subplan_for_leader` 持 `pa_lock` 串行领取子计划，并以 `pa_finished` 区分普通计划和 partial 计划完成时机。相较每个 worker 各自从头跑全套子计划，这避免非 partial 输入重复扫描；代价是领取时需竞争共享锁，且某些非 partial 计划只由一个 worker 执行。
- 源码事实：SubPlan 哈希只允许无直接相关参数的子计划；相关子计划走 scan/rescan 以便每轮使用新参数。把相关结果强行哈希缓存需键化全部参数并处理失效/NULL 部分匹配，复杂度高于按需重扫；扫描法的代价是相关外层行多时会重复执行 child。
- 源码事实：initplan 以 `execPlan` 延迟标记和 `PARAM_EXEC` 保存结果，第一次取参数时才执行；若每次表达式读取都重跑 initplan 会重复工作，但惰性执行意味着异常或副作用也推迟到参数实际消费时发生。CTE 被明确排除在这两条接口外，避免其共享结果生命周期被误当作 scalar subquery。

- **Append 直接传递 child slot**：避免复制；代价是父节点依赖槽位的生命周期（child 的下一行会覆盖它）。
- **运行期分区裁剪**：只执行可能匹配的分区；代价是裁剪要在执行时（参数已知时）再算一次（`ExecReScanAppend` 可能重裁剪）。
- **MergeAppend 用堆**：多路归并 O(log N)；代价是要为每路保存当前槽位与堆状态，且初始化必须先拉到每路的首行（阻塞）。
- **并行 Append 用锁+完成标志**：让多个 worker 分配/协作子计划；代价是同步开销与「非 partial 子计划只由 leader 做」的约束。
- **相关的 SubPlan 每次重扫**：语义正确（依赖外层行的值）；代价是 O(外层行数 × 子计划)；这就是相关子查询慢的根源。
- **不相关可哈希的 SubPlan 预建哈希表**：查一次 O(1)（相对于每行重扫）；代价是内存、NULL 辅助表与拼写/清理的复杂度。
- **InitPlan 一次执行**：避免重复算；代价是它必须「不相关」，且结果要复制到更长寿命的内存。

## 源码落点



| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `src/backend/executor/nodeAppend.c` | `ExecAppend` | 按有效子计划顺序取行，并协调同步/异步结果 |
| `src/backend/executor/nodeAppend.c` | `choose_next_subplan_for_leader` | 持共享锁分配并标记并行 Append 的 leader 子计划 |
| `src/backend/executor/nodeMergeAppend.c` | `ExecMergeAppend` | 初始化各路首行并通过堆顶推进有序多路归并 |
| `src/backend/executor/nodeSubplan.c` | `ExecSubPlan` | 根据相关性与 useHashTable 选择扫描或哈希子计划执行 |
| `src/backend/executor/nodeSubplan.c` | `ExecSetParamPlan` | 执行延迟 initplan 并将结果写入 PARAM_EXEC 参数槽 |

- `src/backend/executor/nodeAppend.c`：`ExecInitAppend`、`ExecAppend`、`ExecReScanAppend`、`ExecEndAppend`、`choose_next_subplan_for_leader`、`choose_next_subplan_for_worker`。
- `src/backend/executor/nodeMergeAppend.c`：`ExecInitMergeAppend`、`ExecMergeAppend`、`ExecReScanMergeAppend`。
- `src/backend/executor/nodeSubplan.c`：`ExecInitSubPlan`、`ExecSubPlan`、`ExecScanSubPlan`、`ExecHashSubPlan`、`buildSubPlanHash`、`ExecSetParamPlan`、`ExecReScanSubPlan`。
- `src/backend/executor/nodeCTEscan.c` 与 `nodeCteScan`：CTE 的 tuplestore 与 CTE scan 协议。
- `src/backend/optimizer/plan/subselect.c`：`make_subplan`、`convert_ANY_sublink_to_join`（规划期的子计划/子链接处理，见 e03）。
- `src/include/executor/nodeAppend.h`、`nodeMergeAppend.h`、`nodeSubplan.h`：各 `State` 结构。

- `src/backend/executor/nodeAppend.c`：`ExecInitAppend`、`ExecAppend`、`ExecReScanAppend`、`ExecEndAppend`、`choose_next_subplan_for_leader`、`choose_next_subplan_for_worker`。
- `src/backend/executor/nodeMergeAppend.c`：`ExecInitMergeAppend`、`ExecMergeAppend`、`ExecReScanMergeAppend`。
- `src/backend/executor/nodeSubplan.c`：`ExecInitSubPlan`、`ExecSubPlan`、`ExecScanSubPlan`、`ExecHashSubPlan`、`buildSubPlanHash`、`ExecSetParamPlan`、`ExecReScanSubPlan`。
- `src/backend/executor/nodeCTEscan.c`：CTE 的 tuplestore 与 CTE scan 协议。
- `src/backend/lib/binaryheap.c`：`binaryheap_add_unordered`、`binaryheap_build`、`binaryheap_first`、`binaryheap_replace_first`、`binaryheap_remove_first`。
- `src/include/executor/nodeAppend.h`、`nodeMergeAppend.h`、`nodeSubplan.h`：各 `State` 结构与 `ParallelAppendState`。

## 参考


- [PostgreSQL 文档：UNION 与集合运算](https://www.postgresql.org/docs/current/queries-union.html) —— 说明多输入行流合并及排序相关语义。
- [PostgreSQL 文档：子查询表达式](https://www.postgresql.org/docs/current/functions-subquery.html) —— 说明 EXISTS/ANY/ALL 等子查询结果语义。
- [PostgreSQL 文档：WITH 查询](https://www.postgresql.org/docs/current/queries-with.html) —— 说明 CTE 的查询语义及与普通子计划的边界。
- [PostgreSQL 官方源码：Append 节点](https://github.com/postgres/postgres/blob/master/src/backend/executor/nodeAppend.c) —— 支撑同步、异步和并行子计划推进。
- [PostgreSQL 官方源码：SubPlan 节点](https://github.com/postgres/postgres/blob/master/src/backend/executor/nodeSubplan.c) —— 支撑哈希/扫描 SubPlan 与 initplan 参数填充。

- [PostgreSQL 源码：nodeAppend.c](https://github.com/postgres/postgres/blob/master/src/backend/executor/nodeAppend.c)
- [PostgreSQL 源码：nodeMergeAppend.c](https://github.com/postgres/postgres/blob/master/src/backend/executor/nodeMergeAppend.c)
- [PostgreSQL 源码：nodeSubplan.c](https://github.com/postgres/postgres/blob/master/src/backend/executor/nodeSubplan.c)
- [PostgreSQL 文档：EXPLAIN 中的 Append](https://www.postgresql.org/docs/current/using-explain.html)

## 与主核 / AI 的关系


暂无直接对应。主核可分别采用串接、优先堆归并、参数化子查询执行与延迟参数填充等执行形态；共享子计划分配和 SQL 三值逻辑必须由自身执行器协议承接。

Append 族体现了「多路结果流的多路复用」：顺序拼接、按序归并（堆）、并行分配（锁+完成标志）—— 对任何「把多个来源的结果合并/分派」的系统（分片检索结果的拼接/归并、多 worker 任务分配）都有参考价值。SubPlan 则展示「嵌套执行」的代价控制：相关 ⇒ 每次重算；不相关 ⇒ 一次算好（InitPlan）或预建索引（哈希表）；NULL 语义让「哈希」要多一张表。这些「何时算、算几次、内存寿命」的判断，是任何带子查询/嵌套计算的查询引擎的共性难点。


---
project: postgres
feature: node-dispatch
page_type: feature
schema_version: 2
refs:
  - path: src/backend/executor/execProcnode.c
    symbols: [ExecInitNode, ExecProcNodeFirst, MultiExecProcNode]
---

# 节点初始化与驱动

<figure class="wiki-viz" data-viz="postgres-f03-node-dispatch" data-kind="flow-chart" data-title="节点初始化与驱动：ExecInitNode、ExecProcNode 与 MultiExec"></figure>

## 一句话职责


执行器分派器把计划节点类型映射到运行期 PlanState，并以按需拉取 tuple slot 的方式递归驱动计划树。

执行期的节点树由 `ExecInitNode` 按 `Plan` 的 `nodeTag` 分派到各 `ExecInitXxx` 构造器（分配对应的 `PlanState`、绑定 `EState`、建表达式与槽位并递归初始化子树），再经 `ExecSetExecProcNode` 把执行回调设为「首调包装」`ExecProcNodeFirst`；首次调用时它做一次栈深/instrumentation 检查并把 `ExecProcNode` 换成真实方法（`ExecProcNodeReal` 或 `ExecProcNodeInstr`）。公共 `ExecProcNode` 先看 `chgParam` 是否非空（有则 `ExecReScan`）再调回调；`MultiExecProcNode` 另给 Hash/Bitmap 等「整体对象」节点用；`ExecEndNode`/`ExecShutdownNode` 分别做彻底释放与可恢复的资源关闭。

## 先讲个场景


前面把 Plan 树构造出来了（`create_plan` 的输出）。执行时，执行器并不是直接解释 `Plan` 节点，而是先为每一个 `Plan` 节点建立一个 `PlanState` 对象 —— 与 `Plan` 树结构相同的「运行实例树」。`PlanState` 上挂着：它对 `Plan` 的引用、它对共享 `EState` 的引用、它的子节点（`PlanState`）、它自己的结果元组槽位、表达式上下文、执行回调、参数变化标记、计时信息等。
建这棵树的过程是 `ExecInitNode(plan, estate, eflags)`：它**按节点的 `nodeTag` 分派**到对应的初始化函数（`ExecInitSeqScan`、`ExecInitHashJoin`、`ExecInitAgg`、`ExecInitSort`……）。每个初始化函数分配对应 `PlanState` 子类的结构、填公共字段（`plan`、`state`、`eflags`）、创建自己的表达式状态（`ExprState`）、结果槽位、表达式上下文，然后递归 `ExecInitNode` 初始化它的子节点，最后设置这个节点的「执行回调」`ExecProcNode`（取下一行的方法）。
之后数据的驱动就是**拉取（pull）**：`ExecutorRun` 反复调根节点的 `ExecProcNode`（一个函数指针）向它要下一个元组，根节点再向它的子节点要 —— 一层层递归到底层扫描节点。当某个节点没有更多元组时，它返回一个空槽（`TupIsNull`），上层的拉取循环就结束了。这正是「流水线」语义：上层只需它需要的元组（比如 `Limit` 达到上限就不再多要），下层不必全部算完。
执行器里的节点还分两类接口：
- 大多数节点是「一次一行」的（`ExecProcNode` 返回一个 `TupleTableSlot`）；
- 少数「一次要构造整体结构」的节点（`Hash` 建哈希表、`BitmapIndexScan`/`BitmapAnd`/`BitmapOr` 生成位图）用 `MultiExecProcNode`，返回一个结构（`Node *`），由调用者（如 `HashJoin` 或 `BitmapHeapScan`）使用。
这一页讲节点的初始化与驱动：`ExecInitNode` 的分派、`ExecProcNode` 的「首调包装」（一次性把回调换成真实方法）、`ExecProcNode` 前面的 `chgParam` 重扫检查、`MultiExecProcNode` 协议、各节点的子树组织，以及 `ExecEndNode`/`ExecShutdownNode` 的释放。

## 数据结构长什么样


### `PlanState`：公共头

`PlanState`（`executor.h`）的字段：`plan`（它对应的 `Plan *`）、`state`（`EState *`）、`ExecProcNode`（函数指针：`TupleTableSlot *(*)(PlanState *)`）、`ExecProcNodeReal`（真实方法的指针，由首调包装解锁）、`ps_ExprContext`（节点的表达式上下文）、`ps_ProjInfo`（投影信息，如果节点需要做投影）、`ps_ResultTupleSlot` / `ps_ResultTupleDesc`（结果的槽位与类型）、`qual`（`ExprState *`，节点的限定条件，若有）、`instrument`（计时/计数结构）、`worker_instrument`（并行 worker 的计时）、`plan_node_id`、`chgParam`（参数变化集合，`Bitmapset`）、`initPlan`（`InitPlan *` 列表：初始化子计划）、`subPlan`（`SubPlanState`）、`lefttree`/`righttree` 等。

各节点类型有自己的 `PlanState` 子类：`SeqScanState`、`IndexScanState`、`HashJoinState`、`HashState`、`SortState`、`AggState`、`WindowAggState`、`LimitState`、`AppendState`、`GatherState`、`ModifyTableState`……它们在公共头之后加上自己的状态（例如 `HashJoinState` 有 `hj_HashTable`/`hj_OuterTupleSlot` 等；`SortState` 有 `tuplesortstate`/`sort_Done` 等）。`PlanState` 首字段是 `PlanState` 本身，所以各类指针可以转回公共部分（PostgreSQL 用 C 结构体的「手动继承」）。

### 函数指针：`ExecProcNode` 与 `ExecProcNodeReal`

`PlanState` 有两个函数指针：`ExecProcNode`（对外可见的、可能被包了一层）与 `ExecProcNodeReal`（节点自己实现的「取下一行」）。`ExecSetExecProcNode(node, fn)` 在初始化时被调用：它设 `ExecProcNodeReal = fn`，并把 `ExecProcNode` 设为 `ExecProcNodeFirst`（首调包装）。当 `ExecProcNodeFirst` 第一次被调用时，它做一次性的检查（stack depth、instrumentation 等），然后把 `ExecProcNode` 改成真实方法 `fn`（或包上 `ExecProcNodeInstr`），这样后续调用就直接走到真实逻辑。如果 instrumentation 未启用，它就把 `ExecProcNode` 直接设成 `ExecProcNodeReal`。

### `MultiExecProcNode`：另一套协议

`MultiExecProcNode(PlanState *node)` 返回 `Node *`（不是 slot）。它同样检查 `chgParam`（有则 `ExecReScan`，因为参数变了整体结构要重建），然后按 PlanState 的 type 分派到节点自己的 `MultiExec` 实现（`ExecHash`、`ExecBitmapIndexScan`、`ExecBitmapAnd`、`ExecBitmapOr` 等）；调用者要根据节点的类型来 `castAndCheckNode` 拿对应的结构（如 `HashJoinTable` 或 `TIDBitmap`）。`HashState` 与 `BitmapIndexScanState` 这类节点不实现 `ExecProcNode`（`ExecProcNode = ExecProcNodeDefault` 会直接报错「不能逐行取」）。

### 表达式状态 `ExprState` 与限定条件 `ExecQual`

节点在初始化时把 `Plan.qual`（一批布尔条件）编译成 `ExprState`：`ExecInitQual(qual, planstate)` 是 `ExecInitExpr` 的变体，它把条件列表变成执行步骤，供运行时 `ExecQual(state, econtext)` 用。`ExecQual` 的语义是「对当前 `econtext` 中的元组求值这些条件，全部为真（非空）则通过」：它在 `ecxt_scantuple`（或对应元组）上求值，任一条件为假或为 NULL 就返回假。`ExecProject(projection, econtext)` 则是「算出结果列」：把一个 `ProjectionInfo`（由 `ExecBuildProjectionInfo` 根据目标列表建立）与一个 `ExprContext` 一起用，把结果写进结果槽位。节点的 `ExecProcNode` 通常做：向子节点要一个 slot → `ExecQual` 检查条件 → `ExecProject` 投影 → 返回（这正是 `ExecScan` 这个公共函数对扫描型节点做的事）。

### `ExprState` 的「步骤」与执行上下文

`ExprState` 里是一组 `ExprEvalStep`（`steps[]`，以及 `steps_len`）：每一步是一个「指令」（`EEOP_...` 操作码），比如 `EEOP_VAR`（取一个列值）、`EEOP_CONST`、`EEOP_FUNCEXPR`、`EEOP_BOOL_AND`、`EEOP_JUMP_IF_NULL` 等。`ExecInitExpr` 把表达式树编译为这些步骤；`ExecEvalExpr` 用 `ExprContext` 与当前槽位依次执行。每个节点在执行时只做「调 `ExecProcNode` → 拿 slot」；表达式求值由这些步骤执行器完成（详见 f04）。

## 机制是什么



计划树保存优化后的逻辑操作；执行期的 `PlanState` 树与其结构对应，但加入每个节点的 callback、输入子树、结果 slot、表达式上下文、参数变化和 instrumentation 状态。`ExecInitNode` 按 `Plan` 的 node tag 选择特定 `ExecInit...` 构造器，节点构造器再初始化自身子计划；初始化完成后分派器记录节点的真实 `ExecProcNode` 实现。

普通 tuple-producing 节点通过 `ExecProcNode` 一次产生一个 `TupleTableSlot`，父节点决定何时再向子节点请求下一行；到达 end-of-stream 时返回空 slot。Hash、bitmap index/AND/OR 等需要一次生成整体结构而非逐行返回的节点走 `MultiExecProcNode`，返回 `Node *` 且由 caller 校验类型。这里负责通用分派/树驱动，不负责各节点的连接、扫描或聚合算法，也不负责 SQL 计划的选择。

这一套的精髓是**把「分派」从热路径移走**：初始化时做一次按节点类型的大 switch（`ExecInitNode`），之后执行时每个节点通过自己的函数指针 `ExecProcNode` 直接取数 —— 就像「初始化的时候把节点编译成专门的方法，运行时只有一次间接调用」。同类思想还有 `ExecProcNodeFirst` 的「首调自修改」：首调时做完一次性检查后把函数指针改成最快的形式，后续不再回头。

另一条主线是**参数驱动重扫**：节点不一定在「下一个」位置继续，而是先看「我依赖的参数变了吗」——变了就 `ExecReScan`；这被放在公共的入口（`ExecProcNode` 宏/内联）里，从而每个父节点不必自己枚举「该重扫哪些子节点」。

这一套的精髓是**把「分派」从热路径移走**：初始化时做一次按节点类型的大 switch（`ExecInitNode`），之后执行时每个节点通过自己的函数指针 `ExecProcNode` 直接取数 —— 就像「初始化的时候把节点编译成专门的方法，运行时只有一次间接调用」。同类思想还有 `ExecProcNodeFirst` 的「首调自修改」：首调时做完一次性检查后把函数指针改成最快的形式，后续不再回头。

另一条主线是**参数驱动重扫**：节点不一定在「下一个」位置继续，而是先看「我依赖的参数变了吗」——变了就 `ExecReScan`；这被放在公共的入口（`ExecProcNode` 宏/内联）里，从而每个父节点不必自己枚举「该重扫哪些子节点」。

所以执行器的驱动模型可以概括成三层：**初始化**一次（`ExecInitNode` 建树并设回调）、**每行调用**一次间接函数（`ExecProcNode` 指向的自定义方法）、**遇参数变化**先 `ExecReScan`（由公共入口检查 `chgParam` 完成）。节点本身只管「给我下一个元组」，不知道谁在调用它；父节点也只需调用子节点的方法，不关心哪怕它内部是索引扫描还是排序。

## 怎么实现的



1. `ExecInitNode(NULL, ...)` 直接返回 NULL，作为叶节点/可选子树的终止条件；非空节点先做 stack-depth 检查，再按 `nodeTag` 分派到对应初始化函数。未知 tag 报 ERROR，避免错误的运行期类型被误当成合法节点。
2. 节点初始化器为自身分配具体 `PlanState` 子类、绑定共享 `EState`，并按需创建表达式上下文、slot、relation、qual 和 projection。父节点初始化器递归调用 `ExecInitNode` 构建子树，因此 PlanState 的 left/right/专属 child links 对应计划树的输入关系。
3. 返回后，分派器通过 `ExecSetExecProcNode` 保存真实 callback 到 `ExecProcNodeReal`，先将公开 callback 指向 `ExecProcNodeFirst`；initPlan 与 instrumentation 也在这里挂到结果 PlanState。
4. 节点第一次由 `ExecProcNode` 调用时，`ExecProcNodeFirst` 执行一次 stack-depth 检查，然后根据是否有 instrumentation 将 callback 改为 `ExecProcNodeInstr` 或直接改为真实方法。后续逐 tuple 调用免去 first-call 包装；如果 callback 运行期改变，通过 setter 重新安装 wrapper。
5. 头文件中的 `ExecProcNode` inline wrapper 先检查 `chgParam`。有参数变化就调用 `ExecReScan` 让节点重置自身状态，再调用节点 callback 取 slot；上层通常由 ExecutePlan 重复拉取，直到 slot empty 或用户/portal fetch 限制到达。
6. `MultiExecProcNode` 另做 stack-depth 与 interrupt 检查，同样处理 `chgParam` 后按 state tag 分派到支持 MultiExec 的 hash/bitmap 实现。它不做通用 per-node instrumentation 计数，因为返回整体对象而非逐 tuple；相应实现自行处理统计。

实现上的形态很规整：`ExecInitNode`/`ExecEndNode`/`ExecShutdownNode`/`ExecReScan` 都是「按节点类型 switch」，对应每个节点一个 `ExecInitXxx`/`ExecEndXxx`/`ExecReScanXxx` 函数；这些函数往往先递归处理子节点，再处理自己（初始化时反之：先建自己再初始化子树）。`ExecProcNode` 则是函数指针，每个节点在初始化时用 `ExecSetExecProcNode` 设置自己的取数函数（通过 `outerPlanState(node)`/`innerPlanState(node)` 等宏访问子节点的 PlanState）。

另一面的细节是 `PlanState` 存储的子节点指针形制：对于二元连接用 `planstate->lefttree/righttree`，对于多子节点用 `planstate->lefttree` 指向一个 `AppendState` 的数组（`appendplans`）或专门的字段。`ExecEndNode` 的递归也是按这些指针来。

实现上的形态很规整：`ExecInitNode`/`ExecEndNode`/`ExecShutdownNode`/`ExecReScan` 都是「按节点类型 switch」，对应每个节点一个 `ExecInitXxx`/`ExecEndXxx`/`ExecReScanXxx` 函数；这些函数往往先递归处理子节点，再处理自己（初始化时反之：先建自己再初始化子树）。`ExecProcNode` 则是函数指针，每个节点在初始化时用 `ExecSetExecProcNode` 设置自己的取数函数（通过 `outerPlanState(node)`/`innerPlanState(node)` 等宏访问子节点的 PlanState）。

另一面的细节是 `PlanState` 存储的子节点指针形制：对于二元连接用 `planstate->lefttree/righttree`，对于多子节点用 `planstate->lefttree` 指向一个 `AppendState` 的数组（`appendplans`）或专门的字段。`ExecEndNode` 的递归也是按这些指针来。

实现还有一个容易忽略的点：**初始化与结束是对称的递归**。`ExecInitNode` 每建一个节点，该节点的 `ExecInitXxx` 就会递归初始化它的子节点；`ExecEndNode`/`ExecEndXxx` 则有对应的递归释放。这种对称使得「树」不需要统一的析构函数 —— 每个节点知道自己有哪些子节点、怎样递归。代价是新增节点类型时必须在 `switch` 里登记，且要实现 `ExecInit`/`ExecEnd`/`ExecReScan`/`ExecProcNode`（或 `MultiExec`）这几个入口。

## 一次操作里数据怎么变


### `ExecInitNode` 的递归

`ExecInitNode(Plan *node, EState *estate, int eflags)`：
1. 若 `node == NULL` 返回 `NULL`（可选子节点为空）。
2. `check_stack_depth()`（防止极深的计划递归导致栈溢出）。
3. `switch (nodeTag(node))` 直接跳到对应初始化函数，例如 `case T_SeqScan: result = ExecInitSeqScan(node, estate, eflags); break;`。每个 `ExecInitXxx` 函数：
   - `planstate = makeNode(XxxState)`（为具体的 PlanState 子类分配）；
   - `planstate->plan = plan`、`planstate->state = estate`、`planstate->eflags = eflags`；
   - 调用公共初始化：`ExecInitResultSlot` 建结果槽位、`ExecInitExpr` 编译 `plan->targetlist`/`plan->qual`（得到 `ExprState`；对 Qual 还要 `ExecInitQual`）；
   - 按节点类型创建自己需要的资源（例如 SeqScan 不创建额外资源，IndexScan 初始化索引扫描键（`ExecIndexBuildScanKeys`）与索引关系，HashJoin 初始化哈希表状态、子节点的哈希节点，Agg 初始化聚合状态，Sort 初始化排序状态）；
   - 递归 `ExecInitNode` 初始化子节点（`outerPlan`/`innerPlan`/`innerPlan` 数组等，取决于节点）；
   - 调 `ExecSetExecProcNode(planstate, ExecXxx)` 设置执行方法；
   - 返回该 `PlanState *`。
4. 回到 `ExecInitNode`，把 `result` 返回。对根节点，`InitPlan` 收到它并把它填进 `queryDesc->planstate`。

### 首调：`ExecProcNodeFirst`

初始化时 `ExecProcNode` 被设为 `ExecProcNodeFirst`。它的第一次调用（`ExecProcNodeFirst(PlanState *node)`）：
- `check_stack_depth()`；
- 若 `node->instrument` 存在 → 把 `node->ExecProcNode` 设为 `ExecProcNodeInstr` 并转去调用真实方法（instrumentation 版本会在真实方法前后计时/计数）；
- 否则把 `node->ExecProcNode` 设为 `node->ExecProcNodeReal`；
- 然后调用真实方法返回结果。
这样以后每次调用就是直接的函数指针调用，没有额外检查。它还把 `node->ExecProcNode` 的替换这件事当作节点的一个「状态转换」—— 所以如果某节点在运行中需要改变自己的执行方法（例如 `ExecProcNode` 设为新的函数），会通过 `ExecSetExecProcNode`（同时也会把 `ExecProcNodeReal` 更新）。

### 每次取数前的 `chgParam` 检查

在头文件里，`ExecProcNode(PlanState *node)` 是一个内联函数：
```
if (node->chgParam != NULL) ExecReScan(node);
return node->ExecProcNode(node);
```
`chgParam` 是一个 `Bitmapset`，记录这个节点依赖的、发生变化的 `PARAM_EXEC` 编号。父节点在算出新参数值（例如嵌套循环外侧换了一行，参数化的内侧需要新的值）后会调用 `ExecSetParam`、或把 `chgParam` 往子节点传播（`ExecReScan` 会递归地对子节点设置 chgParam）；当被参数化的节点下次被 `ExecProcNode` 访问时，它看到 `chgParam` 非空，就先 `ExecReScan`（重置扫描状态、按新参数重新建立），再取数。这保证了参数化路径（IndexScan 用外层变量作扫描键）的正确性。

### `MultiExecProcNode`

`MultiExecProcNode(PlanState *node)`：
- `check_stack_depth()`、`CHECK_FOR_INTERRUPTS()`；
- 若 `node->chgParam` 非空 → `ExecReScan(node)`；
- `switch (nodeTag(node->plan))`：`T_Hash` → `result = (Node *) ExecHash((HashState *) node)`；`T_BitmapIndexScan` → `ExecBitmapIndexScan`；`T_BitmapAnd` → `ExecBitmapAnd`；`T_BitmapOr` → `ExecBitmapOr`；其它 → `elog(ERROR, "unrecognized node type")`。
- 返回 result（调用者 cast 回预期类型）。这些节点在执行时，内部会调用自己的子节点（用 `ExecProcNode` 逐行或再 MultiExec），比如 Hash 节点调其子节点的 ExecProcNode 作为一个元组流，把它一条条插进哈希表。

### 释放

`ExecEndNode(PlanState *node)`：若 `node == NULL` 返回；`check_stack_depth()`；调用该节点的结束函数（如 `ExecEndSeqScan`）——那些函数一般先递归 `ExecEndNode(outerPlanState(node))` 等，释放自己持有的槽位/上下文/关系/临时结构，最后释放自己（pfree）；`ExecEndNode` 本身也会对公共资源做部分清理。`ExecShutdownNode(PlanState *node)`：递归地对每一层调用节点的 `ExecShutdown`（如 `ExecShutdownGather` 关闭 worker 线程，`ExecShutdownSort` 关闭临时文件，`ExecShutdownHash` 清理并行哈希等），用于「结束这个执行计划但可能还会再执行」的场合（例如部分取数后停止、或并行执行无法继续时）。

## 边界与常见误解


- 以为执行器直接解释 `Plan` 节点：不 —— `Plan` 是「要做什么」，执行时另建与它对应的 `PlanState` 树（带有运行状态与函数指针）来执行。
- 以为 `ExecInitNode` 只是分配内存：它要递归地初始化整个子树、编译所有表达式（`ExecInitExpr`）、设置执行回调（`ExecSetExecProcNode`）、创建槽位与上下文，并可能检查节点配置（如 `ExecInitIndexScan` 会构建扫描键）。
- 以为每个节点都通过 `ExecProcNode` 逐行返回：不 —— `Hash`、`BitmapIndexScan`/`BitmapAnd`/`BitmapOr` 等是 `MultiExecProcNode` 协议（返回整体结构）。
- 以为 `ExecProcNode` 是一个普通函数：它是 `PlanState` 的函数指针，初始化时设为 `ExecProcNodeFirst`，首次调用后「自修改」为真实方法（或 instrumentation 版本）；之后每次调用只是间接调用。
- 以为参数变化由父节点逐个判断要不要重扫子节点：不 —— 公共的 `ExecProcNode` 包装会在 `chgParam != NULL` 时先 `ExecReScan`；参数变化被记在 `chgParam` 里（一个 Bitmapset），由重扫传播到需要的子树。
- 以为 `ExecReScan` 是重新初始化：不 —— 它重置节点的扫描状态（释放已读的元组、重新建立索引扫描键等）以便从头再来；它保留 `PlanState` 对象本身。
- 以为 `ExecEndNode` 与 `ExecShutdownNode` 是一回事：不 —— 前者结束生命周期、释放节点；后者是「暂停/关闭执行资源」但保留节点可再用（如关闭 worker、临时文件）。
- 以为所有 `PlanState` 都一定有自己的表达式上下文：不 —— 很多节点按需创建（`ExecAssignExprContext`）；`PlanState.ps_ExprContext` 可能为 NULL。
- 以为子节点的数量固定为一左一右：不 —— `Append` 有一个数组、`SubPlan` 有多个、`ModifyTable` 有子计划和子节点数组；子树结构随节点类型而定。
- 以为执行器能认识任何节点：不能 —— `ExecInitNode`/`MultiExecProcNode` 的 switch 里没有的 tag 会报错；`PlanState` 与 `Plan` 的类型必须配套。

## 关键取舍


- **首调做一次安全检查并随后直接换成真实 callback，而非每次都经过通用 switch。** 源码事实：`ExecProcNodeFirst` 第一次运行后会改写 `ExecProcNode`，没有 instrumentation 时直接指向 `ExecProcNodeReal`。放弃每行都做 node-tag 分派与堆栈检查，换取热路径开销更低；约束是 callback 生命周期内必须遵守通过 `ExecSetExecProcNode` 更新的约定，不能私自覆盖字段并期望 instrumentation wrapper 自动修复。
- **分开逐行拉取与 MultiExec 整体返回，而非强迫所有节点用 slot 协议。** Hash build 或 bitmap 生成的结果是表/集合，不是一个 tuple 序列；若逐行编码，会增加中间对象与往返协议。代价是 MultiExec 调用方需要知道返回 Node 的具体类型，分派器无法统一计数结果行数。
- **参数变化由 wrapper 统一触发 ReScan，而非每个父节点单独追踪 child 是否过期。** `ExecProcNode` 和 `MultiExecProcNode` 均在 dispatch 前检查 `chgParam`；放弃父节点对全部依赖参数的重复判断，换取节点自有 rescan 逻辑处理状态更新。若错误漏传 `chgParam`，callback 仍会沿用过期执行状态，因此参数传播仍是计划节点协议的一部分。

- **初始化时分派（大 switch）+ 运行时函数指针**：热路径只有一次间接调用；代价是初始化时函数多、节点类型多时要维护分发表。
- **`ExecProcNodeFirst` 首调自修改**：省掉每行重复的检查（如 instrumentation 是否启用、栈深）；代价是函数指针在运行时被替换，调试时要理解这一「状态转换」。
- **`chgParam` 在公共入口检查**：参数化节点能自动重扫，父节点不需要自己跟踪；代价是每次取数都有一个 Bitmapset 空判断，以及 `ExecReScan` 的实现要为每个节点写好。
- **逐行协议 + `MultiExec` 协议分开**：Hash/位图等「一次性结构」不被强制套成逐行；代价是调用方要区分节点类型并 cast 返回值，无统一的行计数。
- **`ExecEndNode` 与 `ExecShutdownNode` 分开**：前者销毁、后者可再执行（如部分执行后停止）；代价是节点要实现两种收尾、资源释放要靠对它的理解。
- **`EState` 共享、`PlanState` 各自持有运行状态**：节点间的运行数据通过 `EState` 的共享区（参数、元组表）交换，而各自的 remain 在 `PlanState` 里；代价是状态的所有权不那么集中。

## 源码落点



| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `src/backend/executor/execProcnode.c` | `ExecInitNode` | 按 Plan node tag 选择具体初始化器并递归形成 PlanState 树 |
| `src/backend/executor/execProcnode.c` | `ExecProcNodeFirst` | 首次拉取时检查调用栈并将 callback 变为 instrumentation 或直接执行方法 |
| `src/backend/executor/execProcnode.c` | `MultiExecProcNode` | 分派只返回整体结构的 hash/bitmap 节点并处理参数重扫 |
| `src/include/executor/executor.h` | `ExecProcNode` | 每次拉取前检查 changed Params，再调用 PlanState 上的节点方法 |
| `src/include/nodes/execnodes.h` | `PlanState` | 保存 Plan/EState、真实/包装 callback、子树与结果 slot 等执行期状态 |

- `src/backend/executor/execProcnode.c`：`ExecInitNode`、`ExecEndNode`、`ExecShutdownNode`、`ExecProcNodeFirst`、`ExecProcNodeInstr`、`ExecSetExecProcNode`、`MultiExecProcNode`、`ExecReScan`。
- `src/include/executor/executor.h`：`PlanState`、`ExecProcNode` 内联（含 `chgParam` 检查）、`outerPlanState` 等宏。
- `src/backend/executor/nodeSeqscan.c`、`nodeIndexscan.c`、`nodeHash.c`、`nodeHashjoin.c`、`nodeSort.c`、`nodeAgg.c`、`nodeBitmapindexscan.c`、`nodeBitmapAnd.c`、`nodeBitmapOr.c`、`nodeGather.c` 等：各节点的 `ExecInitXxx`/`ExecXxx`/`ExecEndXxx`/`ExecReScanXxx`。
- `src/backend/executor/execExpr.c`：`ExecInitExpr`、`ExecInitQual`（节点初始化表达式状态的调用）。

- `src/backend/executor/execProcnode.c`：`ExecInitNode`、`ExecEndNode`、`ExecShutdownNode`、`ExecProcNodeFirst`、`ExecProcNodeInstr`、`ExecSetExecProcNode`、`MultiExecProcNode`、`ExecReScan`。
- `src/include/executor/executor.h`：`PlanState`、`ExecProcNode` 内联（含 `chgParam` 检查）、`outerPlanState` 等宏。
- `src/backend/executor/nodeSeqscan.c`、`nodeIndexscan.c`、`nodeHash.c`、`nodeHashjoin.c`、`nodeSort.c`、`nodeAgg.c`、`nodeBitmapindexscan.c`、`nodeBitmapAnd.c`、`nodeBitmapOr.c`、`nodeGather.c` 等：各节点的 `ExecInitXxx`/`ExecXxx`/`ExecEndXxx`/`ExecReScanXxx`。
- `src/backend/executor/execExpr.c`：`ExecInitExpr`、`ExecInitQual`、`ExecEvalExpr`。

## 与主核 / AI 的关系


暂无直接对应。实现 plan executor 时可复用按节点状态对象分派的拉取模型；应将逐行 slot 与整体构建结果分开建模，并明确参数变化后的 rescan 责任。

节点分派与驱动是「解释器 → 编译后执行」这类系统里常见的「先构造执行结构、再按函数指针跑」的设计。几个可以迁移的经验：一是把「决定做什么」放在初始化时一次算好（按节点的 switch），把「怎么做」变成每行只走一次的间接调用；二是用「首调自修改」把一次性检查从热路径挪走；三是「参数变化 → 标记 → 自动重扫」这套惰性传播，让程序能在参数驱动的执行图里保持正确。这与现代推理引擎把模型图「编译」成算子调度、并按参数变化重算某个子图的做法是相通的。

## 参考


- [PostgreSQL 官方源码：执行节点分派](https://github.com/postgres/postgres/blob/master/src/backend/executor/execProcnode.c) —— 支撑初始化、首调 callback 安装及 MultiExec 分派
- [PostgreSQL 官方源码：PlanState 与 ExecProcNode 接口](https://github.com/postgres/postgres/blob/master/src/include/executor/executor.h) —— 支撑 pull 调用与参数变化重扫协议
- [PostgreSQL 官方源码：PlanState 结构](https://github.com/postgres/postgres/blob/master/src/include/nodes/execnodes.h) —— 支撑运行态树与 callback/slot 字段

- [PostgreSQL 源码：execProcnode.c](https://github.com/postgres/postgres/blob/master/src/backend/executor/execProcnode.c)
- [PostgreSQL 源码：executor.h](https://github.com/postgres/postgres/blob/master/src/include/executor/executor.h)
- [PostgreSQL 源码：execExpr.c](https://github.com/postgres/postgres/blob/master/src/backend/executor/execExpr.c)
- [PostgreSQL 文档：EXPLAIN](https://www.postgresql.org/docs/current/using-explain.html)


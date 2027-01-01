---
project: postgres
feature: expression-evaluation
page_type: feature
schema_version: 2
refs:
  - path: src/backend/executor/execExpr.c
    symbols: [ExecInitExpr, ExecInitExprRec]
  - path: src/backend/executor/execExprInterp.c
    symbols: [ExecInterpExpr, ExecReadyInterpretedExpr]
---

# 表达式求值

<figure class="wiki-viz" data-viz="postgres-f04-expression-evaluation" data-kind="flow-chart" data-title="表达式求值：ExprState、步骤数组与解释器"></figure>

## 一句话职责


表达式求值把表达式语法树编译成线性求值步骤序列，并在运行期按 step 逐条执行得到 Datum/NULL 结果。

表达式求值把表达式树编译成 `ExprState` 的线性 `ExprEvalStep` 数组：`ExecInitExpr` 先以 `ExecCreateExprSetupSteps` 插入取列的 `FETCHSOME` 步骤，再以 `ExecInitExprRec` 递归把 Var/Const/Param/函数/布尔短路/CASE 等编译为带 opcode 与内联参数、用跳转表达控制流的步骤（以 `DONE` 结束）；`ExecReadyExpr` 选择 JIT 或解释器（`ExecReadyInterpretedExpr` 设 `ExecInterpExprStillValid` 并启用 threaded code/快速路径），首次求值的 `ExecInterpExprStillValid` 校验 schema 后把 `evalfunc` 换成 `ExecInterpExpr`（或快速函数）；`ExecQual`/`ExecProject`/`ExprContext` 用它在当前元组与参数上算条件与输出列。

## 先讲个场景

执行器里到处都要算表达式：扫描节点的过滤条件（`WHERE` 的 quals）、投影（输出哪些列）、连接条件、聚合函数的参数、`ORDER BY` 的键……这些在规划阶段都是**表达式树**（`OpExpr`、`Var`、`Const`、`FuncExpr`、`BoolExpr` 等节点组成的树）。如果每读一行都去「递归遍历这棵树、每个节点 switch 一下」，代价会很高 —— 因为一秒钟可能要点几十万行、每行几十个节点。
PostgreSQL 的做法是：**在初始化时把表达式树编译成一个扁平的步骤数组**。这个数组的每个元素是 `ExprEvalStep`：一条指令，带一个操作码（`opcode`）和该操作的内联参数（比如「取第 3 个列」「调用某个函数」「把常量 5 放进来」）。求值时，由一个解释器（`ExecInterpExpr`）逐条执行这个步骤数组，就像一个小型虚拟机。编译是一次性的，之后每行只运行这些步骤，不再去走表达式树。
编译过程不只是「按顺序放几条指令」：短路逻辑（`AND`、`OR`）要变成条件跳转（「第一个为假就跳到结束」），`CASE` 要变成测试与跳转，`NOT` 要取反。所以这个步骤数组实际上是一个带跳转的小控制流图。为了性能，还有两个层次：
- 编译后可以选择后端：默认用解释器；如果启用了 JIT，会编译成 LLVM 机器码（这部分是独立机制，这里不展开）。
- 解释器本身也做了优化：如果编译时支持「computed goto」（把每个 opcode 换成下一步的标签地址），步骤就变成 threaded code（直接跳转，没有 switch）；还针对「非常短」的表达式挑了专用的快速执行函数。
还有一层防御：步骤里缓存的列号/槽位类型可能与「计划生成后 schema 变了」不符，所以首次求值时（`ExecInterpExprStillValid`）先校验一次，校验通过后把 `evalfunc` 换成真正的执行函数 —— 之后不再重复检查。
这一页讲「表达式树 → 步骤序列 → 解释执行」：`ExprState`/`ExprEvalStep`、`ExecInitExpr` 的预扫描与递归编译、`ExecReadyExpr` 的后端选择、`ExecInterpExpr` 的步骤循环，以及它与 `ExecQual`/`ExecProject`/`ExprContext` 的配合。

## 数据结构长什么样


### `ExprState` 与 `ExprEvalStep`

`ExprState`：`expr`（它由哪个 `Expr` 编译而来）、`steps`（`ExprEvalStep *` 数组）、`steps_len`、`steps_alloc`（数组容量）、`evalfunc`（求值函数指针，如 `ExecInterpExpr` / `ExecInterpExprStillValid`）、`resultslot`（结果槽位，给返回多列的表达式用）、`resvalue`/`resnull`（结果的位置？实际上每个 `ExprEvalStep` 有自己的 `resvalue`/`resnull`，`ExprState` 还有整体的 flags 与 `innermost_caseval`/`innermost_casenull` 等为 `CASE` 保留的临时位置）、`parent`（编译时所属的 `PlanState`，用于 `StillValid` 检查与错误定位）。`flags`（`EEOP_...` 与 `ExprStateFlags`：`EEOP_MAYBE_...`？）。

`ExprEvalStep`：`ExprEvalStep` 的第一个字段是 `opcode`（`ExprEvalOp` 枚举 / 实际在 threaded code 下是「指向代码的地址」），然后 `resvalue`（`Datum *`，结果写到这里）、`resnull`（`bool *`）、以及一个 `union { ... } d`：该操作码专用的参数（例如取列时的 `varno`/`attnum`/槽位类型、函数调用的 `FmgrInfo`/`nargs`/`arg*`、常量 `Datum`、跳转的 `jumpdone`（下标）等）。这个联合体被刻意压到很小（约 40 字节），好让整个 `ExprEvalStep` 放进一个 cacheline。`ExprEvalOp` 的 `EEOP_*` 有很多种（`EEOP_CONST`、`EEOP_SCAN_VAR`、`EEOP_INNER_VAR`、`EEOP_OUTER_VAR`、`EEOP_PARAM_EXEC`、`EEOP_PARAM_EXTERN`、`EEOP_FUNCEXPR`、`EEOP_FUNCEXPR_STRICT`、`EEOP_BOOL_AND`、`EEOP_BOOL_OR_J2`、`EEOP_JUMP`、`EEOP_JUMP_IF_NULL`、`EEOP_QUAL`、`EEOP_DONE` 等）。

### 表达式编译后的两种「对象」

一是 `ExprState`：它是「编译后的程序」。里面有原表达式（用于调试和参考）、一个 `ExprEvalStep` 数组（程序体）、执行入口 `evalfunc`（解释器函数或首次校验包装），以及少数供特殊语义使用的临时位置（比如 `CASE` 求值需要一个存放「这个 CASE 当前的值」的地方，就是 `innermost_caseval` 与 `innermost_casenull`；再如返回多列时的结果槽位 `resultslot`）。它还有个 `parent` 指向所属的 `PlanState`，用于错误定位与 schema 校验。

二是 `ExprEvalStep`：它是指令。每条指令里存三样东西：**做什么**（操作码）、**结果放哪**（`resvalue` 指向一个 Datum 位置，`resnull` 指向一个 bool —— 子表达式的结果就是写到这里供父步骤读取）、**参数是什么**（一个内联的联合体，按操作码解释：要取第几列、调用哪个函数、常量值是多少、短路时跳到第几步）。把参数内联在结构里（而不是每步再分配一个独立对象）是为了让求值时的读取尽可能连续、紧凑。

### 栈式的「结果位置」

编译表达式树时，每个子表达式都要有一个结果存起来，父表达式才能拿到。这些临时的结果位置由编译过程安排：一个表达式的参数子步骤先把各自的值写到中间位置，再有一条「调用函数」的步骤读这些位置、以它们为参数执行函数、把函数结果写到自己（这个表达式）的 `resvalue`。于是「表达式树」被展平成「按计算顺序排列的一串指令」—— 中间值通过 `resvalue`/`resnull` 的指针连接起来。这也解释了为什么步骤数组可以看成一种「不带显式栈、而靠固定位置连线」的字节码：位置在编译期就固定下来，运行时只是写这些位置、读这些位置。

### 控制流：跳转的下标

短路（`AND`/`OR`）、`CASE` 分支、条件判断（`NullTest`、`BooleanTest`）等都靠跳转实现：一条跳转指令携带一个目标位置（数组下标，如 `jumpdone`），运行时把「下一条要执行的步骤」改到这个位置。因此步骤数组不是简单的直线，而是带条件跳转的图。编译时这些目标位置往往要「回填」：先占位记录这里是「以后要跳到结束时的那条」，等整个布尔表达式的结尾步骤确定，再把目标改成它。这就是为什么编译布尔表达式比编译一个算术表达式更复杂。

### 两种执行器形态

同一个 `ExprState` 有两种执行形态。普通的「解释」形态：`evalfunc` 指向一个解释器函数，它循环读步骤的操作码、调用对应的处理代码（或者用 computed goto 直接跳到该操作码对应的标签地址，即 threaded code）。以及可选的 JIT 形态：为这个表达式生成机器码，`evalfunc` 或一个 JIT 入口直接调用它（这里不展开）。两种形态对外的调用约定相同：给一个表达式上下文与「是否有空值」的输出参数，返回一个 Datum。

## 机制是什么


`ExprState` 是表达式的执行形态：它保存步骤数组、结果 Datum 与 isnull 指针、可选的 resultslot、求值函数指针 `evalfunc` 及编译期残留信息。`ExprEvalStep` 是单条指令：`opcode` 指明操作，`resvalue`/`resnull` 指明结果写到哪，联合体 `d` 携带该操作的内联参数（slot 类型、attnum、函数 FmgrInfo、跳转目标等）。

编译阶段完全只读表达式树，一个 `ExprState` 可被多次执行，但不能被并发复用，因为执行会改写步骤内的运行期缓存。本页讲“树 → 步骤序列 → 解释执行”这一路径；JIT 生成代码的独立机制不在此展开，`ExecReadyExpr` 只在其编译失败/未启用时才落到解释器。表达式求值本身不决定 SQL 语义（如短路规则由编译器选择的操作码与跳转结构表达），也不负责扫描或连接。

表达式求值是「把解释执行变成编译执行」的典型：表达式树是一种「语法树」，每行都去遍历它（递归 + switch）太慢；改为**先编译**成扁平的指令序列，之后每行只执行指令。好处是热路径变成对一个步骤数组的顺序（或跳转）访问，数据局部性好；代价是要在初始化时做一遍编译、并管理控制流（跳转回填）。

与「真正编译成机器码」（JIT）相比，这仍是解释执行：每个 opcode 都要经过解释器的一步处理。但它有两个优化：一是「步骤的参数内联在结构里」（避免间接寻址）；二是可选的「threaded code」（把 opcode 换成跳转标签地址，省去每个步骤的 switch）。

## 怎么实现的


1. `ExecInitExpr` 对 NULL 表达式直接返回 NULL `ExprState`；否则新建 `ExprState`，挂上原表达式与所属 `PlanState`，先调用 `ExecCreateExprSetupSteps` 预扫描整棵树，为所有 Var 引用生成所需的 `EEOP_*_FETCHSOME` 步骤。这一步把 slot 的按需解构提到求值之前。
2. 随后 `ExecInitExprRec` 递归遍历表达式，把 `resv`/`resnull` 作为本节点的结果落点，按节点类型选择 opcode 并填充参数后 `ExprEvalPushStep`。`ExprEvalPushStep` 以倍增方式扩容步骤数组，因此构建期间不能持有指向该数组的指针。
3. 递归处理典型节点：Var 依 `varno` 区分 inner/outer/scan/old/new，依 attnum 区分普通列、系统列、整行；Const 直接存值；Param 区分钟 PARAM_EXEC 与 PARAM_EXTERN；函数调用统一走 `ExecInitFunc` 生成参数子步骤加 `EEOP_FUNCEXPR*`。布尔 AND/OR 拆成一到多条分步 opcode，用 `jumpdone` 表达短路目标。
4. 编译末尾追加 `EEOP_DONE_RETURN`（或 qual 场景的 `EEOP_DONE_NO_RETURN`），然后 `ExecReadyExpr` 选择执行后端：若 JIT 编译成功即返回，否则 `ExecReadyInterpretedExpr`。
5. `ExecReadyInterpretedExpr` 做一次性初始化：断言最后一步是 DONE，把 `evalfunc` 先设为 `ExecInterpExprStillValid`，对极短且形状固定的常见表达式直接选专用快路径函数；启用 computed goto 时把每个 step 的 opcode 就地改写成跳转地址并置 `EEOP_DIRECT_THREADED` 标志；否则 `evalfunc` 设为通用 `ExecInterpExpr`。
6. 首次求值经 `ExecInterpExprStillValid`：它调用 `CheckExprStillValid` 校验步骤中缓存的 attnum/slot 类型与当前 slot 描述符仍匹配（防止计划生成后 schema 变更），然后把 `evalfunc` 换成真正的执行函数，后续调用不再重复校验。
7. `ExecInterpExpr` 逐个执行步骤：依据 opcode 从 `econtext` 的对应 slot 取 Var/系统列，调用函数体，写回 `resvalue`/`resnull`，按 `EEOP_JUMP*`/`EEOP_QUAL` 跳转，最终由 DONE 步骤返回结果。`EEOP_QUAL` 是给 `ExecQual` 用的简化短路：false 或 NULL 都视为不通过。

实现上有一个「编译期 vs 运行期」的清晰分工：`ExecInitExpr`/`ExecInitExprRec` 只读表达式树、只写步骤数组（编译结果）与一些静态信息；运行期 `ExecInterpExpr` 只读步骤数组、读 `ExprContext`、写结果 `resvalue`/`resnull`。这也是为什么一个 `ExprState` 唯属于一个 `PlanState`（它内部有可变运行状态）。

实现上的难点是「结果写到哪里」：编译时每个子表达式要有一个「结果的位置」（`resv`/`resnull` 指向某个 `Datum`/`bool` 存储），这些存储放在哪里由编译器安排（局部 `states` 里的临时槽位、或目标列的数组）。`ExecInitExprRec` 的签名里就带着 `Datum **resv, bool **resnull`，子表达式的结果写到这里、父步骤从中读 —— 这是把树形求值「展平为步骤」的关键机制。

## 一次操作里数据怎么变

### 编译：`ExecInitExpr(expr, parent)`

1. 若 `expr == NULL` 返回 NULL。否则 `palloc0` 一个 `ExprState`，设 `expr`、`parent`、两三个字段。
2. `ExecCreateExprSetupSteps(state, expr)`：先扫一遍表达式，找出需要「取哪些列」（对 `Var` 引用，按 `varno` 分到 scan/outer/inner 的 `FETCHSOME` 所需列号；按节点所属的槽位与 attnum），并统计这些列的最大列号（`last`）；然后为每种槽位类型（`scan`/`outer`/`inner`）生成一个 `EEOP_*_FETCHSOME` 步骤（参数是「要取到的最大列号 + 是否已固定」），放在步骤数组的开头。这一步的目的：让槽位在求值前把所需的列都物化（`tts_values[]` 填好），后面的取列步骤只需读数组。
3. `ExecInitExprRec(expr, state, &state->resvalue, &state->resnull)`（`resv`/`resnull` 指向最终结果的位置）把表达式树递归编译进步骤数组：
   - 对 `Var`：根据 `varno` 和 `varattno` 决定用哪个取列 opcode：`EEOP_SCAN_VAR` / `EEOP_INNER_VAR` / `EEOP_OUTER_VAR` / `EEOP_INDEX_VAR`（带槽位类型与列号），若引用系统列用对应的 opcode；
   - `Const`：`EEOP_CONST`，参数里存 `Datum` 与 `isnull`；
   - `Param`：`EEOP_PARAM_EXEC` 或 `EEOP_PARAM_EXTERN`，参数里存参数号与类型；
   - `FuncExpr`/`OpExpr`：调 `ExecInitFunc` 把返回类型/输入参数/`FmgrInfo`/函数 OID 等填好，生成 `EEOP_FUNCEXPR`（或 `_STRICT` 变体），并为每个参数递归编译子步骤（结果写到某个中间 `resv`）；
   - `BoolExpr`：
     - `AND`：用一个 `EEOP_BOOL_AND_STEP` 的「短路」序列：每一步之后「若结果为假（或 NULL 且不要求 NULL 语义）就跳转到 `jumpdone`（整个 AND 的结尾）」；最后一个子表达式求值之后不再跳；
     - `OR`：类似地，若结果为真就跳到结尾；
     - `NOT`：取反（一个 opcode 或布尔步骤的变体）；
   - `CaseExpr`：测试条件 + 分支 + 结果位置的跳转，带 `ecxt_caseval`/`casenull` 的临时存储；
   - `SubLink`（`SubPlan`）：`EEOP_SUBPLAN`，把结果从 `SubPlanState` 取；
   - `NullTest`、`BooleanTest`、`ArrayExpr`、`RowCompareExpr`、`CoerceToDomain`、`CurrentOfExpr` 等各自有分支；
   - 每次「完成一个子表达式」就 `ExprEvalPushStep`（扩容按倍增）。
4. 结束加 `EEOP_DONE_RETURN`（一般表达式）或 `EEOP_DONE_NO_RETURN`（`ExecInitQual` 用：通过就不返回，不通过则把结果设为假/终止）。
5. `ExecReadyExpr(state)`：若 `jit_compile_expr`（JIT 加上 per-expression 判定）成功 → 用 JIT 的；否则 `ExecReadyInterpretedExpr(state)`。

### 一次性准备：`ExecReadyInterpretedExpr`

它把 `state->evalfunc` 设为 `ExecInterpExprStillValid`（首次调用用的包装），然后判断：
- 能否使用 `computed goto`（`#ifdef HAVE_COMPUTED_GOTO`）→ 对步骤数组里每条 step，把其 `opcode` 字段替换成该 opcode 对应执行标签的地址（`step->opcode = (ExprEvalOp) &op_x;` 或类似），并设 `EEOP_DIRECT_THREADED` 标志；解释器执行时是间接跳转到该标签。
- 对少数「极短」的常见表达式形状，可以选更快的专用执行函数（如 `ExecJustVar` 这类）以保证最小的开销。
- 否则 `evalfunc` 最终设为 `ExecInterpExpr`（一个大的 `while` + `switch (opcode)` 的循环解释器）。
（顺序上：先设为 `ExecInterpExprStillValid`，首次调用时它做完检查后把 `evalfunc` 换成上面选定的函数。）

### 首次求值：`ExecInterpExprStillValid`

第一次某个 ExprState 被求值时，会走到 `ExecInterpExprStillValid(state, econtext, isnull)`：
1. `CheckExprStillValid(state, econtext)`：校验步骤里的 `Var` 所缓存的列号与槽位类型是否与当前的 `tts_tupleDescriptor` 一致（针对「计划生成之后 schema 被改，如加了列/改了类型」的情形）。若不一致，会 `ereport(ERROR, ...)`（或者要求重新规划）。
2. 如果 `state->jit` 已有，走 JIT 的求值；否则把 `state->evalfunc` 设为真正的执行函数（可能是 `ExecInterpExpr`、或某专用快速函数），然后调用它。
以后对同一个 `ExprState` 的调用就直接走真正的 `evalfunc`，不再做 schema 检查 —— 与 `ExecProcNodeFirst` 一样是「首次做一次性工作，然后换成快路径」。

### 解释执行：`ExecInterpExpr`

`ExecInterpExpr(ExprState *state, ExprContext *econtext, bool *isnull)`：
- 用 `ExprEvalStep *op = state->steps;` 指当前步骤；
- 循环：
  - 读 `op->opcode`（threaded code 模式下它是指向标签的地址，`goto *op->opcode` 直接跳过去）；
  - 每种 opcode 的处理器（例如 `EEOP_SCAN_VAR`：`*op->resvalue = econtext->ecxt_scantuple->tts_values[op->d.var.attnum]` 之类的取值；`EEOP_FUNCEXPR`：调 `FunctionCallInvoke` 一类的函数调用；`EEOP_JUMP_IF_NULL`：若 `*op->resnull` 则 `op = state->steps + op->d.jump.jumpdone`），大多把结果写入 `*op->resvalue` 与 `*op->resnull`；
  - 处理完当前步骤，通常 `op++` 到下一步（或按跳转设定）；
  - 遇到 `EEOP_DONE_RETURN`：返回 `*op->resvalue` 作为结果（`*isnull = *op->resnull`）；`EEOP_DONE_NO_RETURN` 等其它终止步骤也在此处理。
- `ExecQual` 用 `ExecInitQual` 编译的条件状态，它在遇到「假」或「NULL」时会用 `EEOP_QUAL` 步骤跳转到失败返回（返回 false），只有全部通过才 true（语义上 `AND` 短路）。`ExecProject` 则把「各输出列的表达式」编译为步骤，结果写到 `resultslot->tts_values[i]`/`tts_isnull[i]`。

## 边界与常见误解

- 以为表达式求值是「每行遍历表达式树」：不 —— 初始化时已编译成扁平的步骤数组（`ExprState.steps`），每行执行的是这些步骤（解释器或 JIT 机器码）。
- 以为一个 `ExprState` 可被多个线程/并发执行复用：不 —— 求值会改写步骤中的运行期缓存（如 `resvalue`/结果位置、`innermost_caseval` 等），不能并发复用；它只属于一个 `PlanState` 的初始化语境。
- 以为步骤数组只是「按顺序的线性指令」：不 —— `AND`/`OR` 的短路、`CASE` 的分支都通过跳转步骤实现，它带控制流。
- 以为「输入表达式树上的 NULL/布尔语义」在执行阶段由每个 opcode 重新判断：不 —— 短路与 NULL 语义由编译器选择的操作码与跳转结构表达（如 `FUNCEXPR_STRICT`、`QUAL` 的「NULL 不通过」）。
- 以为「首次求值会校验 schema」是每次都做：不 —— 只有第一次（`ExecInterpExprStillValid`）做 `CheckExprStillValid`，之后 `evalfunc` 换成真正函数，不再检查。
- 以为 JIT 是默认路径：不 —— JIT 需启用（`jit=on`）且表达式够复杂；否则走解释器（`ExecReadyInterpretedExpr`）。
- 以为 `ExecQual` 与 `ExecProject` 是两种完全不同的表达式：不 —— 它们都是把表达式（或条件列表）编译成 `ExprState` 并求值，只是「qual」模式用 `NO_RETURN` 与「不通过即短路的假」语义；`project` 是写入结果槽位各列。
- 以为「取列」（Var）直接可以拿到值：不 —— 槽位可能懒物化，所以编译时插入了 `FETCHSOME` 步骤先物化所需列；之后取列只需读 `tts_values[]`。
- 以为 `ExprEvalStep` 的参数可以任意大：不 —— 联合体被限制在约 40 字节（为了让一步放进 cacheline），每个 opcode 的参数布局要在该空间内）。

## 关键取舍


- **编译成线性步骤而非在树上递归解释。** 源码事实：`ExprState.steps` 是扁平的 `ExprEvalStep` 数组，跳转用下标表示。放弃保留树形结构带来的直观性，换取求值热路径去掉指针追逐与 switch-per-node；代价是编译期要显式管理跳转回填（如 `ExecInitQual` 里先记录待修正下标再统一改写）。
- **`ExprEvalStep` 把参数内联进联合体，而非指向独立小结构。** 头文件注释写明联合体应控制在约 40 字节，使整个 step 不超过一条 cacheline。放弃通用指针方案的灵活性，换取单步访问的缓存局部性；代价是每种 opcode 的参数布局都必须谨慎复用同一空间，且新增 opcode 受大小预算约束。
- **首次求值做一次 schema 有效性检查后自我替换。** `ExecReadyInterpretedExpr` 安装 `ExecInterpExprStillValid` 而不是直接装执行函数；它校验成功后把 `evalfunc` 换成 `evalfunc_private`。放弃每次求值都检查的安全性，换取热路径零检查；若计划被缓存而表结构在期间被改，检查能把不匹配提前暴露为错误而非静默错值。
- **极短固定形状表达式绕过通用解释器。** 源码对 4 步/5 步的特定 opcode 组合直接选 `ExecJustConst`、`ExecJustScanVarVirt` 等专用函数。放弃“所有表达式走同一路径”的可维护性，换取 hash join 探测键、简单投影这类高频场景免去 dispatch 开销。

- **编译成扁平步骤数组**：热路径访问局部、没有每层的递归与 switch；代价是编译期要处理跳转/回填，调试也不如树直观。
- **`ExprEvalStep` 的参数内联在联合体里（约 40 字节）**：步骤数组紧凑、缓存友好；代价是各 opcode 的参数布局要挤在同一块里。
- **短路用跳转步骤表达**：保留 `AND`/`OR` 的短路语义与效率；代价是控制流图化的编译逻辑（回填目标）。
- **threaded code（computed goto）**：省掉解释器每步的 switch；代价的是移植性与可读性（依赖 GNU C 的 computed goto）。
- **首调 `ExecInterpExprStillValid` 校验**：防止 schema 变化导致的错误；代价是首次求值多一次检查（之后不再）。
- **JIT 可选**：把表达式编译成机器码能更快；代价是编译开销、依赖 LLVM，且只对复杂/重复求值的表达式值得。
- **快速路径函数**：对少数极短表达式直接生成专用函数短路解释器；代价是代码路径更多、维护要覆盖「哪些形状」。

## 源码落点


| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `src/backend/executor/execExpr.c` | `ExecInitExpr` | 建立 ExprState、插入 slot 解构前置步骤、编译主体并追加 DONE 步骤 |
| `src/backend/executor/execExpr.c` | `ExecInitExprRec` | 递归把每种表达式节点翻译成 opcode 与内联参数，并决定结果落点 |
| `src/backend/executor/execExpr.c` | `ExprEvalPushStep` | 按倍增策略追加步骤数组元素，构建期禁止持有数组内指针 |
| `src/backend/executor/execExprInterp.c` | `ExecReadyInterpretedExpr` | 选择解释执行后端、安装首调校验函数并做 opcode 直接线程化 |
| `src/backend/executor/execExprInterp.c` | `ExecInterpExpr` | 逐 step 执行并处理跳转/短路，最终返回 Datum 与 isnull |
| `src/backend/executor/execExprInterp.c` | `ExecInterpExprStillValid` | 首次求值校验 attnum/slot 兼容性后替换为正式执行函数 |
| `src/include/executor/execExpr.h` | `ExprEvalStep`、`ExprEvalOp` | 定义单条指令布局与全部操作码，约束 dispatch 表顺序 |

- `src/backend/executor/execExpr.c`：`ExecInitExpr`、`ExecInitExprRec`、`ExecCreateExprSetupSteps`、`ExecInitExprList`、`ExecInitQual`、`ExecBuildProjectionInfo`、`ExecInitFunc`。
- `src/backend/executor/execExprInterp.c`：`ExecInterpExpr`、`ExecInterpExprStillValid`、`ExecReadyInterpretedExpr`、`ExecReadyExpr`、`CheckExprStillValid`、各 `EEOP_*` 处理标签。
- `src/include/executor/execExpr.h`：`ExprState`、`ExprEvalStep`、`ExprEvalOp` 枚举与 `ExprContext`。
- `src/backend/executor/execExecutor.c`（实际是 `execExpr.c` 里）：`ExecQual`、`ExecProject`、`ExecEvalExpr`。
- `src/backend/jit/`：JIT 表达式编译（另一条路径，本文不展开）。

## 与主核 / AI 的关系


暂无直接对应。若在主核实现表达式执行，可借鉴“编译成扁平指令流 + 首调校验后自我替换”的分层；但指令参数布局与槽位协议需要与自身 slot 抽象一起设计，不能直接照搬 PostgreSQL 的 `varno` 约定。

表达式求值展示了「语法树 → 字节码 → 解释器」这一路线的全过程：先编译成步骤数组（带 opcode、操作数、跳转），再循环执行；并用 threaded code、首调校验、快速路径等工程手段把解释成本压到最低。它与「把模型/图编译成一个算子序列后由运行时循环执行」的架构同构 —— 如果也追求进一步性能，就会走向 JIT（把序列编译成机器码）。从解释器到 JIT 的取舍（编译成本 vs 执行效率）同样适用于任何「编译式执行」系统。

## 参考


- [PostgreSQL 官方源码：表达式编译](https://github.com/postgres/postgres/blob/master/src/backend/executor/execExpr.c) —— 支撑步骤生成、slot 解构前置与布尔短路结构
- [PostgreSQL 官方源码：解释执行器](https://github.com/postgres/postgres/blob/master/src/backend/executor/execExprInterp.c) —— 支撑快路径选择、首调校验与 dispatch 循环
- [PostgreSQL 官方源码：ExprEvalStep 定义](https://github.com/postgres/postgres/blob/master/src/include/executor/execExpr.h) —— 支撑操作码集合与单步参数布局

- [PostgreSQL 源码：execExpr.c](https://github.com/postgres/postgres/blob/master/src/backend/executor/execExpr.c)
- [PostgreSQL 源码：execExprInterp.c](https://github.com/postgres/postgres/blob/master/src/backend/executor/execExprInterp.c)
- [PostgreSQL 源码：execExpr.h](https://github.com/postgres/postgres/blob/master/src/include/executor/execExpr.h)
- [PostgreSQL 文档：EXPLAIN](https://www.postgresql.org/docs/current/using-explain.html)


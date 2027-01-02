---
project: duckdb
feature: expression-executor
title: 表达式批量求值与选择向量
page_type: feature
schema_version: 2
refs:
  - path: src/include/duckdb/execution/expression_executor.hpp
    symbols: [ExpressionExecutor, Execute, ExecuteExpression, SelectExpression, InitializeState]
  - path: src/execution/expression_executor.cpp
    symbols: [ExpressionExecutor, Execute, ExecuteExpression, SelectExpression, EvaluateScalar]
---
<figure class="wiki-viz" data-viz="duckdb-a02-expression-executor" data-kind="flow-chart" data-title="表达式批量求值与选择向量：ExpressionExecutor 的表达式树与状态树"></figure>

## 一句话职责


`ExpressionExecutor` 把一棵绑定后的表达式树按整个 `DataChunk` 求值到 `Vector`，并把布尔表达式转成选择向量。

DuckDB 向量化执行模型的计算侧：ExpressionExecutor 持有一个输入 DataChunk 与待求值的表达式列表，为每个表达式建立与表达式树同形的状态树，Execute 逐列批量求值、带 sel 的重载只算选中行、SelectExpression 把布尔结果转成 true_sel/false_sel 两个行号集合、EvaluateScalar 把无输入的常量表达式折叠为 CONSTANT_VECTOR。

## 先讲个场景

一条查询 `WHERE a > 10 AND b LIKE '%x%'`。一张 2048 行的 chunk 进来了，`a`、`b` 各是一个向量，而且形态可能不同——一个是平整的整数向量，一个是字典编码的字符串向量。过滤器算子不搬运数据，也不真的生成一列 2048 个布尔值：它把 `a > 10` 交给表达式执行器，执行器对 2048 行做一次紧循环比较，把为真的行号写进一个选择向量；然后只对「`a > 10` 为真的那些行」计算 `b LIKE '%x%'`：右边的表达式拿到的是已经被左半部分选出的行号集合。最后得到的仍然是一组行号。

表达式执行器是 DuckDB 向量化模型里负责「算值」的那一半：输入一个 chunk（或为空），输出若干结果向量；同一个执行器也负责把布尔结果转成选择向量，还负责把一个没有输入的常量表达式算成一个值——优化器的常量折叠就是复用它。它的设计要点在于：每个表达式在执行前先建立一棵与表达式树同形的状态树（提前分配好中间缓冲），执行时只按节点类型分派、对整批数据做循环。

## 数据结构长什么样


### `ExpressionExecutor` 的成员

`ExpressionExecutor`（`src/include/duckdb/execution/expression_executor.hpp`）持有：

- `ExpressionExecutorContext &executor_context`：用于分配中间缓冲的上下文（可以从表达式执行器状态里拿到）。
- `vector<const Expression *> expressions`：本执行器要算的表达式列表。
- `DataChunk *chunk`：当前输入块，用于解析 `BOUND_REFERENCE`（列引用）并决定结果基数。
- `vector<unique_ptr<ExpressionExecutorState>> states`：每个表达式一棵状态树。
- `bool has_parameters` 等标志。

### `ExpressionState` 与 `ExpressionExecutorState`

`ExpressionExecutorState` 只含一个 `unique_ptr<ExpressionState> root_state` 和一个可选的 profiling 对象。`ExpressionState` 对应表达式树中的一个节点：它记着 `const Expression *expr`、`ExpressionState *parent`、`DataChunk *input_chunk`（子树的结果写在这里）、`vector<unique_ptr<ExpressionState>> child_states`、自己的 `result`（一个 `Vector`）与中间缓冲。状态的形状与表达式树的形状一一对应，因此求值时的递归只按 `child_states` 往下走，不需要再为中间结果做堆分配。

### `SelectionVector` 作为输出

`SelectExpression` 的输出是一对 `SelectionVector`：`true_sel` 与 `false_sel`。它们的底层是一个 `sel_t*` 数组，长度等于输入行数；`true_sel` 里依次放了所有使表达式结果为真的原始行号，`false_sel` 里放其余。`current_sel` 参数允许调用方传入一个已有的选择向量，此时只在其中选中的行上做判断（二次过滤），返回新的通过行数。

### 每个表达式节点有哪几种状态

一个表达式的执行状态按节点类型不同而略有差别，但共享同一个基类形态：记录自己对应的表达式节点、指向父节点的指针、指向输入块的指针，以及一个存放本节点结果向量的位置。叶子节点（常量、列引用）不需要子状态，它们的「结果」几乎就是零计算：常量节点往结果里写一个值，列引用节点直接引用输入列的那个向量。函数节点则需要若干子状态来保存各参数的求值结果，以及在存在参数类型转换时额外的转换缓冲。逻辑运算节点（合取、析取）同样有左右两个子状态，并且会保存左子的选择结果，供右子做选择性求值时使用。正是这种「按节点类型决定状态形状」的安排，让求值循环不必在每一步检查节点种类之外的东西。

### 布尔结果与选择向量的形状

选择向量的底层是一个行号数组，元素类型是一个较小的无符号整数（可表示到六万多行），因此 2048 行以内的选择集合只需几千字节。它的三种状态分别是：未设置（空指针，表示恒等，第 i 项就是第 i 行）、指向一个外部分配数组、以及自带共享所有权的数组。过滤表达式产出的真选择向量和假选择向量在行数上有序地填满，调用方只用真选择向量的元素个数作为「通过的行数」。当对已过滤的结果再做一次过滤时，新的选择向量里的行号仍然是相对于原始块的绝对行号，直接就能用于后续投影对这个块取值。

## 机制是什么


表达式执行器是向量化模型的「计算侧」。它持有三个关键字段：`vector<const Expression *> expressions`（待求值表达式）、`DataChunk *chunk`（当前物理算子的输入块，用来解析列引用并决定输出基数）和 `vector<unique_ptr<ExpressionExecutorState>> states`（每个表达式的中间状态）。类注释直接说明它的职责是「executing a set of expressions and storing the result in a data chunk」。

`ExpressionExecutor` 提供两类输出：一是 `Execute`/`ExecuteExpression` 写入 `Vector` 或整张 `DataChunk`；二是 `SelectExpression` 把布尔结果转成 `SelectionVector`，并且区分 `true_sel` 与 `false_sel` 两路。后者是过滤算子（`PhysicalFilter`）的基础——它只产生行索引，不物化布尔列。

`EvaluateScalar` 是同一执行器的特例：构造一个只含单个表达式的执行器，执行到 `Vector result`，断言结果是 `CONSTANT_VECTOR`，再 `result.GetValue(0)` 折叠成常量。这让常量折叠与批量求值共用一条代码路径，而不是两套实现。

### 为什么要把「状态树」和「表达式树」分开

表达式是查询计划里不可变的对象（优化器写的），它描述要算什么；而执行一次向量化查询需要对每个节点保存中间结果、并且在不同批之间复用这些缓冲。于是执行器为每个表达式建立一棵与它同形的**状态**树：每个节点对应一个子表达式，持有这个子表达式的输出向量与中间缓冲。树结构建一次，之后每批数据进来只是沿状态树重新填值。这样分配次数被压到初始化一次，热循环里没有 `new`。

## 怎么实现的



`ExpressionExecutor::Execute`（`:115`）先 `SetChunk(input)`，断言 `expressions.size() == result.ColumnCount()`，逐列 `ExecuteExpression(i, result.data[i])`，最后 `result.SetChildCardinality(input ? input->size() : 1)` 并 `result.Verify(...)`。注意没有输入时基数取 1——这是常量表达式路径。

`ExecuteExpression(idx_t expr_idx, Vector &result)`（`:166`）断言结果类型 id 与表达式返回类型一致，然后调用私有重载 `Execute(*expressions[expr_idx], states[expr_idx]->root_state.get(), nullptr, chunk ? chunk->size() : 1, result)`。这里 `sel == nullptr` 表示「处理全部行」，`count` 来自输入 chunk 的 size。带 `sel`/`count` 的重载（`:172`）则把计算限制在选定行上——过滤后的投影因此不必重算未选中的行。

`SelectExpression`（`:150`）断言只有一个表达式、`current_count <= input.size()`，然后调用 `Select(*expressions[0], states[0]->root_state.get(), current_sel.get(), current_count, true_sel.get(), false_sel.get())`。返回的是选中的元组数；`current_sel` 允许在一个已有选择集上二次过滤。

状态初始化走 `InitializeState` 的重载族：`BoundReferenceExpression`、`BoundCaseExpression`、`BoundConjunctionExpression`、`BoundConstantExpression`、`BoundFunctionExpression` 等各有专用 `ExpressionState`。`Execute(...)` 也有对应重载，因此短路求值（`AND`/`OR`）、CASE 分支、函数调用都能复用同一批输入而不重复分配。

`EvaluateScalar`（`:181`）里有 `D_ASSERT(allow_unfoldable || expr.IsFoldable())` 与 `D_ASSERT(allow_unfoldable || result.GetVectorType() == VectorType::CONSTANT_VECTOR)`；`TryEvaluateScalar` 捕获除 `InternalException` 外的所有异常并返回 false。这把「优化期常量折叠失败」变成可恢复的探测，而不是查询失败。

### `ExecuteFunction` 里对函数类型的分派

`ExecuteFunction(const BoundFunctionExpression &expr, ExpressionState *state, const SelectionVector *sel, idx_t count, Vector &result)` 首先拿到 `ScalarFunction &function = expr.function`，再依据参数个数与类型选择模板执行器：一元函数走 `UnaryExecutor::Execute`（按输入与输出的物理类型实例化，如 `int64_t → int64_t`），二元走 `BinaryExecutor`，三元走 `TernaryExecutor`，参数含字符串/嵌套类型时有 `VectorizedUnaryExecutor` 这样的泛化版本。所有执行器做同一件事：把每个输入参数的 `Vector` 转成 `UnifiedVectorFormat`（`Vector::ToUnifiedFormat`），按 `count`（可能带着 `sel`）循环，从 `format.data[format.sel->get_index(i)]` 读值，写进结果 `Vector` 的扁平数组。结果的有效性掩码由函数自己或执行器按 `null_handling` 填：默认 `DEFAULT_NULL_HANDLING` 时，任一参数为空则结果为空。

### `Select` 与选择向量

`Select(const Expression &expr, ExpressionState *state, const SelectionVector *sel, idx_t count, SelectionVector *true_sel, SelectionVector *false_sel)` 对布尔表达式求值并在循环中把为真的行号追加进 `true_sel`，为假的进 `false_sel`。若表达式返回的是 `CONSTANT_VECTOR`，它可以直接按真值把 `true_sel` 或 `false_sel` 设为全选 / 全不选，不必循环。合取表达式 `ExecuteConjunction` 的原理与这相同：先算左子，把左子为真（或不确定）的行作为选择向量交给右子。

### 选择性求值：sel 参数怎样一路传下去

`ExecuteExpression(expr, result, sel, count)` 的 `sel` 参数沿着递归求值一路向下传递：每个节点先用统一访问格式把输入向量读出来，循环里取第 i 行的值时是取原向量里由 `sel` 指向的位置 `sel->get_index(i)`。对于常量节点与列引用节点，这一步往往退化成一次向量引用或常量设置，若调用方带的选择是全选，它们还可以直接把结果设为对应形态。函数节点则在结果里只写入从 0 到 `count - 1` 的这些位置，即结果向量的有效行数是 `count` 而不是输入块的总行数；因此后续算子看到的并不是一个带洞的向量，而是一个只有 `count` 行、与选择集一一对应的紧凑结果。这就解释了为什么过滤后的投影能省掉未选中行的计算：它不是算完再丢，而是根本没算。

## 一次操作里数据怎么变


### 一个简单表达式的求值

设 `a` 是 `FLAT_VECTOR` 整数列，chunk 有 2048 行，要算 `a > 10`：

1. `ExecuteExpression(&expr, &result)` 调用私有重载，传 `sel = nullptr`、`count = 2048`。
2. `expr` 是 `BoundComparisonExpression`，执行器先递归求左子 `a`（`BOUND_REFERENCE` → `result.Reference(input.data[a_idx])`）和右子 `10`（`BOUND_CONSTANT` → `ConstantVector::Set`）。
3. 比较节点根据左右子类型选执行器（整数比较用 `BinaryExecutor` 的特化），对 2048 行循环比较，结果写进 `result`。
4. `Execute` 收尾 `SetChildCardinality` 把结果向量大小设为 2048。

若调用的是 `SelectExpression`，第 3 步变成 `Select`：执行器在循环里把为真的行号追加到 `true_sel`，其余追加到 `false_sel`，返回 `true_sel` 的计数。

### AND 短路的中间变化

对 `a > 10 AND b LIKE '%x%'`：先求 `a > 10` 得到一个选择集（通过的 300 行）；接着 `ExecuteConjunction` 对 AND 的分支处理是：左子为真（或不确定）的行才送进右子。它会把左子结果的选择向量作为 `sel`、把通过行数作为 `count` 传给右子的求值；右子的结果再与左子的选择按三值逻辑合并成最终的 `true_sel`/`false_sel`。于是 `b LIKE '%x%'` 这个较贵的字符串运算只在 300 行上做。如果左子结果恰好是 `CONSTANT_VECTOR`（全真或全假），执行器还能跳过整个右子：全假时结果为假，全真时结果就是右子本身。

### 求值过程中状态树的复用

同一个执行器会被反复调用（每个数据块调用一次）。两次调用之间发生变化的是输入块里的数据与行数，不变的是状态树的形状与它分配的中间缓冲：第一次调用时在初始化阶段建好的各节点结果向量，会在下一次调用时把大小改回本次的行数再重新填入新值。「行数可能不同」这一点由每次调用传入的 `count`（或 `input->size()`）决定，因此批大小是随数据而变的（最后一批可能很小），而缓冲容量仍是建树时按块容量分配好的，不需要重新分配。如果中间某个表达式恰好返回常量（例如某列在一批里全是一）结果就是用常量形态表示，下一次调用时这个常量节点可能被重新求值也可能保留原样，取决于节点状态记录的「是否已初始化」信息。

## 边界与常见误解


1. **「表达式执行器会逐行解释表达式树」——不是。** 它按表达式树的节点类型分派到专门的求值函数，并且一次处理整批行（或选择向量选中的行），是向量化循环而非逐行递归解释。
2. **「AND/OR 会对所有行计算两边」——不会。** 合取/析取用选择向量做短路：AND 只对左子为真或不确定的行算右子，OR 只对左子为假或不确定的行算右子。
3. **「SelectExpression 会返回一个布尔列」——不返回。** 它返回一对选择向量（真行号、假行号）和通过的行数；布尔列不会物化。
4. **「没有输入 chunk 时执行会失败」——不会。** 无输入时行数按 1 处理，这就是常量表达式与 `EvaluateScalar` 的路径，结果必须是 `CONSTANT_VECTOR`。
5. **「结果向量的类型可以随意」——有断言。** `ExecuteExpression` 断言结果向量的类型与表达式的返回类型一致；不一致是内部错误。
6. **「执行器负责错误处理策略」——不负责。** 函数抛出的异常（除零、溢出、非法转换）由上层（算术与选项）决定中止还是返回空值；执行器只转发。

7. **「每一次求值都会重新建状态」——不会。** 状态树只在初始化（第一次为这个表达式建执行器）时建立，之后的每一批只复用其中的结果向量与中间缓冲，只改其大小与内容。
8. **「选择向量里的行号是相对于当前已选子集的」——不是。** 选择向量里保存的是相对于原始输入块的绝对行号；当在一个已有选择结果上再过滤时，新的真选择向量依然由那些原始行号组成，因此可以继续直接作用于同一个原始块。

## 关键取舍


**源码事实：** `src/include/duckdb/execution/expression_executor.hpp` 的类注释是「ExpressionExecutor is responsible for executing a set of expressions and storing the result in a data chunk」；头文件里 `Execute(DataChunk *input, DataChunk &result)` 有多个重载，`SelectExpression` 接受 `true_sel`/`false_sel` 与 `current_sel`；`src/execution/expression_executor.cpp` 的 `Execute` 在末尾调用 `result.SetChildCardinality(input ? input->size() : 1)` 与 `result.Verify(context.GetDatabase())`；`:200` 的 `TryEvaluateScalar` 捕获除 `InternalException` 外的所有异常。

**架构推论：** 一个执行器同时服务「批量求值」与「常量折叠」，避免了两种路径的行为分叉——`EvaluateScalar` 断言结果为 `CONSTANT_VECTOR` 就把二者统一。**双选择向量（true/false）**让分区/CASE 类算子一次求值分流，不必跑两遍表达式。

**架构推论：** 每表达式一个 `ExpressionExecutorState` 增加内存开销，但换来短路求值与 lambda 捕获所需的持久状态；`ClearExpressions` 一次清空所有状态，生命周期简单。

**架构推论：** `ExecuteErrorCapture` 把 TRY/HAS_ERROR 的逐行失败语义纳入同一框架，说明错误也是向量化数据（validity + error_flags），而不是控制流异常。

**而有一处主核明显更强：执行可观测面。** 主核 `exec_explain.c` 虽只输出 cost_seq/cost_idx，但至少让「为什么选这条路径」可查；DuckDB 的执行器本身没有把每表达式的耗时/行数写进可查询视图，agent 要做细粒度 trace 只能靠外部插桩。

### 批量求值 vs 逐行求值，以及为什么不把布尔列物化

向量化求值把「一行一个虚调用」变成「一批一次循环」，同时对同一列的类型分派只需选一次执行器，循环内的操作是可被编译器 SIMD 化的简单算术或比较。代价是每批要分配结果向量、且当结果被后续算子的选择向量稀疏消耗时，批量算出的值可能有部分永远不被用——所以过滤后要用带 `sel` 的重载只计算被选中的行。至于不物化布尔列：一个 2048 行的布尔列只需 256 字节位图，看似不贵，但过滤算子产出的行号已经被下游的投影、聚合直接当作间接索引使用，物化再转回来只会多一次拷贝。

## 源码落点


| 路径 | 符号 | 作用 |
|---|---|---|
| `src/include/duckdb/execution/expression_executor.hpp` | `ExpressionExecutor` | 批量表达式求值器 |
| `src/include/duckdb/execution/expression_executor.hpp` | `states` / `chunk` | 每表达式状态与输入块 |
| `src/execution/expression_executor.cpp` | `Execute` | 整批逐列求值 |
| `src/execution/expression_executor.cpp` | `ExecuteExpression` | 带 selection 的子集求值 |
| `src/execution/expression_executor.cpp` | `SelectExpression` | 布尔结果转选择向量 |
| `src/execution/expression_executor.cpp` | `EvaluateScalar` | 常量折叠特例 |

### 符号与文件对应

- `src/include/duckdb/execution/expression_executor.hpp`：`ExpressionExecutor` 类定义，`Execute`、`ExecuteExpression`、`SelectExpression`、`EvaluateScalar`、`InitializeState` 的声明。
- `src/execution/expression_executor.cpp`：上述函数的实现，以及 `ExecuteFunction`、`ExecuteConjunction`、`Select` 等私有求值例程。
- `src/include/duckdb/execution/expression_executor_state.hpp`：`ExpressionExecutorState` 与 `ExpressionState`。
- `src/include/duckdb/common/types/selection_vector.hpp`：`SelectionVector`。
- `src/include/duckdb/planner/expression.hpp`：各类 `BoundExpression`（`BoundConstantExpression`、`BoundReferenceExpression`、`BoundFunctionExpression`、`BoundConjunctionExpression` 等）。

## 参考



- [DuckDB 源码：expression_executor.hpp](https://github.com/duckdb/duckdb/blob/main/src/include/duckdb/execution/expression_executor.hpp)
- [DuckDB 源码：expression_executor.cpp](https://github.com/duckdb/duckdb/blob/main/src/execution/expression_executor.cpp)
- [DuckDB 文档：SQL 执行](https://duckdb.org/docs/sql/introduction)

- [DuckDB 博客：查询执行引擎与向量化表达式求值](https://duckdb.org/2021/06/25/query-execution.html)
- [DuckDB 源码：expression_executor.cpp](https://github.com/duckdb/duckdb/blob/main/src/execution/expression_executor.cpp)
- [DuckDB 源码仓库](https://github.com/duckdb/duckdb)

- [DuckDB 博客：查询执行引擎内部（向量化与表达式求值）](https://duckdb.org/2021/06/25/query-execution.html)
- [DuckDB 源码：expression_executor.cpp](https://github.com/duckdb/duckdb/blob/main/src/execution/expression_executor.cpp)
- [DuckDB 源码仓库](https://github.com/duckdb/duckdb)

## 与主核 / AI 的关系

主核 `engine/db/` 的 `src/query/exec_eval.c` 提供 `eval_where(e, bc, cols, ncols, ...)`，在 `BatchCtx` 上按列求 WHERE，并用 `bc->marks + depth * VEC_BATCH` 的多层标记栈处理嵌套布尔表达式。这与 `ExpressionExecutor::SelectExpression` 的 `true_sel`/`false_sel` 双路选择向量在语义上同构：**都是把谓词求值结果压缩成行索引，而不是物化布尔列**。主核的 SPI（`src/spi/pushdown.h`）还允许访问方法声明 `AM_CAP_BATCH_SCAN`/`AM_CAP_BATCH_DECODE`，把过滤下推到模态层——DuckDB 的 `compression_filter_t` 回调是同一角色。

差距也很清楚。DuckDB 的 `ExpressionExecutor` 用 `InitializeState` 重载族为 `BoundCaseExpression`、`BoundConjunctionExpression`、`BoundFunctionExpression` 等分别建状态，短路求值与 lambda 捕获都有专门入口；主核 `exec_eval.c` 是 C 语言的手写递归，没有「每节点一个状态对象」的模型。DuckDB 的 `ExecuteErrorCapture` 支持 TRY/HAS_ERROR 逐行捕获错误；主核没有等价的容错求值。可观测性方面，PostgreSQL 有 `EXPLAIN ANALYZE` 的 per-node rows/loops，主核 `exec_explain.c` 只打印路径与两个代价（`Cost: seq = ... idx = ...`），DuckDB 则通过 `StartProfiler(OptimizerType)` 与 `Pipeline::GetProgress` 把优化和执行的耗时/进度分开记录。

对 agent 工程的启示有五条。其一，**谓词求值输出稀疏集**：agent 过滤文档/工具结果时用 ID 列表而非布尔副本。其二，**为每个表达式节点建可复用状态**：agent 的多步 plan 节点应持有自己的游标与缓存。其三，**短路与错误捕获同路**：agent 的 fallback 链要能在不中断整体的情况下跳过错眠节点。其四，**常量折叠复用批量路径**：避免「单条走一套、批量走另一套」的分叉。其五，**把优化与执行的耗时分开记**：agent 的 trace 里应能区分「规划花了多久」和「执行花了多久」。

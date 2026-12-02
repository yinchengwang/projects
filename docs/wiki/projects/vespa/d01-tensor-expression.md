---
project: vespa
feature: tensor-expression
title: 张量表达式的编译与求值
page_type: feature
schema_version: 1
refs:
  - path: eval/src/vespa/eval/eval/tensor_function.h
    symbols: [TensorFunction, reduce, join, compile_self, ValueBuilderFactory, push_children]
  - path: eval/src/vespa/eval/eval/function.h
    symbols: [Function, parse, dump, num_params, unwrap]
  - path: eval/src/vespa/eval/eval/value_type.h
    symbols: [ValueType, reduce, cell_type, dimensions]
---
## 一句话职责

把表达式 AST 解析成 `Function`，转成 `TensorFunction` 中间表示，再编译成可在解释器中执行的密集/稀疏张量指令。

## 机制是什么

`function.h`（81 行）docstring 说：「When you parse an expression you get a Function. It contains the AST root and the names of all parameters.」`Function::parse` 有多个重载（可带 `SymbolExtractor` 自定义符号、可预置参数名），`dump()` 输出 AST，`unwrap()` 能把 `max(x+y)` 拆成 wrapper=`max`、body=`x+y`——**表达式框架把 wrapper 语法做成可解析的通用能力**。`SymbolExtractor` 接口专门给排名框架扩展「什么字符串算参数名」。

`tensor_function.h`（467 行）docstring 把 `TensorFunction` 定义成「a tree of nodes with information about operation sequencing and intermediate results ... the intermediate representation of a tensor function」。它的生命周期分三步：先从 `Function` AST 与类型推导建树；再自底向上原地优化，多个节点可被一个专用节点替代；最后 `compile_self` 把每个节点编译成一条解释器指令。注释明说这是**混合模式树**：部分通用节点、部分专用节点。

## 怎么实现的

`TensorFunction` 用 `Child` 类做可替换子树引用：`Child` 持 `mutable const TensorFunction* ptr`，`set()` 能原地替换——**自底向上优化不需要重建整棵树**。`push_children` 把所有子引用推入向量，`copy_children` 做快照。节点实现 `result_type()` / `result_is_mutable()` / `compile_self(factory, stash)` / `visit_self` / `visit_children`。`reduce(...)` / `join(...)`（`tensor_function.h` 536 行附近）是具体算子构造器。

`ValueType`（`value_type.h`）描述张量的类型：`cell_type()`、`dimensions()`、`reduce(dimensions_in)` 返回降维后的类型——**类型推导与值计算分离**。`ValueBuilderFactory` 负责在具体后端上创建 Values。编译产物是 `InterpretedFunction::Instruction`，在执行期由值栈求值。这个设计让同一份 AST 可以走解释路径，也可以走 LLVM 编译路径（`eval/src/vespa/eval/eval/llvm/`）——**后端可替换**。

## 关键取舍

**源码事实：** `eval/src/vespa/eval/eval/function.h`（81 行）docstring「When you parse an expression you get a Function. It contains the AST root and the names of all parameters」；`SymbolExtractor` 接口用于「custom symbol extraction ... typically used by the ranking framework」；`Function::parse` 多重载、`dump()` / `unwrap()`。`tensor_function.h`（467 行）docstring 说树「will then be optimized (in-place, bottom-up) ... multiple nodes in the original representation can be replaced with a single specialized node」，最后「compiled into a sequence of instructions ... evaluated in the context of an interpreted function」；`Child::set()` 可原地替换，`compile_self(factory, stash)` 返回 `InterpretedFunction::Instruction`。`value_type.h` 有 `reduce` / `cell_type` / `dimensions`。

**架构推论：** 三级 IR（AST → TensorFunction 树 → 指令序列）让优化、类型推导、执行各司其职——**编译器的经典分层**。

**架构推论：** `Child::set()` 支持原地替换，优化器不需要重建树——**优化成本与树大小线性相关**。

**架构推论：** `SymbolExtractor` 把「参数名语法」做成扩展点，排名框架可以注入 `feature:...` 等自定义符号——**语法可扩展而不改解析器**。

**架构推论：** 编译产物是解释指令而非机器码，说明**部署速度与执行速度取舍偏向部署**（另有 LLVM 可选路径）。

**而有一处主核明显更强：** 主核有 `EXPLAIN VERBOSE` 能展示表达式如何被重写；Vespa 虽然 `TensorFunction::as_string()` 可 dump，**但没有把优化前后对比做成可查询的执行计划**。

对 agent 的启示有五条。其一，**表达式求值要分 AST/IR/指令三层**。其二，**IR 节点要可原地替换**以支持优化。其三，**类型推导与值计算分离**。其四，**语法扩展点要显式暴露**。其五，**优化前后要能对照 dump**，这是调试复杂表达式的唯一可靠手段。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `eval/src/vespa/eval/eval/function.h` | `Function` | 表达式 AST 容器（81 行） |
| `eval/src/vespa/eval/eval/function.h` | `parse` / `dump` / `unwrap` | 解析、打印与 wrapper 拆包 |
| `eval/src/vespa/eval/eval/function.h` | `SymbolExtractor` | 自定义参数名语法扩展点 |
| `eval/src/vespa/eval/eval/tensor_function.h` | `TensorFunction` | 张量函数中间表示（467 行） |
| `eval/src/vespa/eval/eval/tensor_function.h` | `Child` / `push_children` / `compile_self` | 可替换子树与指令编译 |
| `eval/src/vespa/eval/eval/tensor_function.h` | `reduce` / `join` | 降维与逐元素组合算子 |
| `eval/src/vespa/eval/eval/value_type.h` | `ValueType` / `cell_type` / `dimensions` | 张量类型推导 |

## 参考

- [Vespa 源码仓库](https://github.com/vespa-engine/vespa)
- [Vespa 表达式语言文档](https://docs.vespa.ai/en/expression-language.html)
- [PostgreSQL 表达式解析与计划](https://www.postgresql.org/docs/current/parser-stage.html)

## 与主核 / AI 的关系

张量表达式与主核的表达式求值在「**声明式表达式如何变成高效执行**」这个问题上同构——前者是 `Function → TensorFunction → Instruction`，后者是 parse tree → expression tree → executor。

**三级 IR vs parse tree → plan：** `Function` 是语法树，`TensorFunction` 是带优化的逻辑 IR，指令序列是物理执行——**与主核的解析/规划/执行三段式对齐**。

**原地优化 vs planner 重写：** `Child::set()` 让自底向上替换节点，主核 planner 用 `make_op` 系列重写表达式树——**不可变语法树 + 可变计划树**。

**类型推导 vs 类型检查：** `ValueType::reduce()` 先算结果类型，执行再算值；主核对表达式做类型检查后生成执行器——**类型先行**。

**SymbolExtractor vs 自定义类型/操作符：** 注入符号语法对应主核可扩展类型与操作符——**语法扩展点要明确**。

**而有一处主核明显更强：** 主核的 `EXPLAIN VERBOSE` 展示表达式重写与最终执行形式；Vespa 的 `as_string()` 只是开发调试 dump，**没有产品化的计划解释接口**。

对 agent 的启示有五条。其一，**表达式求值分层**。其二，**IR 可原地替换**。其三，**类型推导先行**。其四，**语法扩展点显式化**。其五，**计划解释要产品化**，复杂表达式没有 dump 就无法调试。

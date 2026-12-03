---
project: memgraph
feature: egraph-rewrite
title: e-graph 等价类与规则重写
page_type: feature
schema_version: 1
refs:
  - path: src/query/plan_v2/egraph/egraph.hpp
    symbols: [egraph, eclass, MakeBind, MakeNamedOutput, MakeSubquery]
  - path: src/query/plan_v2/rewrite/rewrites.hpp
    symbols: [ApplyInlineRewrite, ApplyAllRewrites, RewriteConfig, RewriteResult]
---
## 一句话职责

把 Cypher 表达式与算子构造成等价图（e-graph）：语义等价的节点被合并进同一个等价类，再由重写规则跑到不动点或达到配置上限，为后续代价抽取提供候选空间。

## 机制是什么

`src/query/plan_v2/egraph/egraph.hpp` 定义了 `eclass = strong::type<std::uint32_t, struct eclass_>`——用强类型区分「等价类编号」和普通整数。核心对象 `struct egraph` 提供一组 `Make*` 工厂：`MakeOnce`、`MakeSymbol(position, name)`、`MakeLiteral`、`MakeParameterLookup`、`MakeBind(input, sym, expr)`、`MakeIdentifier(sym)`、`MakeOutput(input, named_outputs)`、`MakeNamedOutput(name, sym, expr)`、`MakeFunction(name, args, is_pure)`、`MakeUnwind(input, sym, list_expr)`、`MakeSubquery(outer_input, inner_root, exposed_syms)`，以及用宏 `MG_DECL_MAKE_BINARY` / `MG_DECL_MAKE_UNARY` 批量声明的算术与比较节点。

这里的关键抽象是 `pimpl_`：头文件只有 `struct impl;` 的前向声明，实现在 `egraph.cpp` 里。`egraph.cpp` 一开始就把 `EGraph` 声明为 `planner::core::EGraph<symbol, analysis>`，并解释公开 API 的职责是「在边界处把 eclass 转成 core::EClassId，再委托给继承来的 `TypedEGraph::Make<S>()`」。也就是说 `src/query/plan_v2/egraph` 是面向 Cypher 的类型化门面，底层通用等价图在 `src/planner` 的 C++ 模块（`egraph.cppm`、`typed_egraph.cppm`、`union_find.cppm`）里。

重写层的入口集中在 `src/query/plan_v2/rewrite/rewrites.hpp`：`ApplyInlineRewrite(egraph &eg)` 把每个 `Bind(input, sym, expr)` 绑定变量的 `Identifier(sym)` 等价类合并到 `expr` 的等价类里，注释称「共享绑定表达式」并返回合并次数；`ApplyAllRewrites(egraph &eg, RewriteConfig const &config = RewriteConfig::Default())` 把所有规则跑到不动点或配置上限，返回 `RewriteResult`（含统计和停止原因）。`RewriteConfig` / `RewriteResult` 是从 `planner::core::rewrite` 导入的类型，说明重写框架也是通用的。

## 怎么实现的

`MakeBind` 把「输入 → 符号 → 表达式」三元组建成一个节点，`MakeIdentifier(sym)` 引用已绑定符号，`ApplyInlineRewrite` 则把这两类节点合并——这是经典的 copy propagation。合并由底层 union-find 维护等价类代表元；`planner/union_find.cppm` 的存在印证了这一点。`MakeFunction` 的 `is_pure` 参数允许重写器区分纯函数与副作用函数，只有纯函数才安全地共享。

`MakeSubquery` 接受外层输入、内层根和暴露符号列表，把子查询当作另一种算子节点；`MakeOutput` / `MakeNamedOutput` 描述输出列。这样从表达式到计划形状都用同一套图结构表达，重写规则可以跨表达式层与算子层工作。`MG_DECL_MAKE_BINARY` / `MG_DECL_MAKE_UNARY` 宏批量生成的节点种类与 `op_ast_lists.hpp` 的 `EGRAPH_*_OPS` 子列表对应，代价模型按这些类别分组——这把「有哪些节点」与「怎么打分」解耦。

`egraph` 的移动构造/赋值用 `std::exchange` 与 `std::swap` 处理 `unique_ptr<impl>`，析构函数在 `.cpp` 里定义以满足 pimpl 的完整性要求。这类细节说明门面层刻意保持头文件轻薄，把编译时依赖挡在实现文件之外。

## 关键取舍

**源码事实：** `ApplyAllRewrites` 的签名带 `RewriteConfig`，注释明确「跑到不动点或配置的限制」；`MakeFunction` 显式要求 `is_pure` 布尔参数。

**架构推论：**

- 用等价图保留多个候选计划，而不是过早确定一种写法，让代价模型有选择空间。
- 用 pimpl 把通用 e-graph 的类型细节藏在实现文件里，Cypher 层只暴露稳定工厂接口。
- 用 `strong::type` 包装等价类 ID，避免把节点编号误当数组下标或算术值。
- 重写轮次有上限，防止规则爆炸；这是可终止性优先于「绝对最优」的取舍。
- 用 `is_pure` 标记控制共享边界，避免把有副作用的调用错误地合并。

**而有一处主核明显更强：** `engine/db/` 的 B-tree 索引与查询层之间没有「多候选计划再抽取」这一层，算子选择直接由代价估计驱动；结构更简单，但也少了对等价表达式的系统性探索——agent 若追求极致计划空间，Memgraph 的 e-graph 反而更丰富。

## 源码落点

- `src/query/plan_v2/egraph/egraph.hpp` / `.cpp`：类型化门面、`eclass` 强类型、全部 `Make*` 工厂与 pimpl 边界说明。
- `src/planner/egraph.cppm` / `typed_egraph.cppm` / `union_find.cppm`：通用等价图、并查集与重写基础设施。
- `src/query/plan_v2/rewrite/rewrites.hpp` / `.cpp`：`ApplyInlineRewrite`、`ApplyAllRewrites` 与规则配置。
- `src/query/plan_v2/egraph/op_ast_lists.hpp`：表达式算子按类别分组，供代价模型使用。

## 参考

- [egg: e-graph 重写论文与实现](https://github.com/egraphs-good/egg)
- [C++ 模块接口文档](https://en.cppreference.com/w/cpp/language/modules)

## 与主核 / AI 的关系

1. **保留候选而不是早绑定**：e-graph 先合并等价类再由代价模型抽取；agent 做任务规划时也应先生成多个候选步骤，再按成本选，而不是第一条可用方案就锁定。
2. **强类型 ID 防串用**：`eclass` 用 `strong::type` 与裸整数区分；agent 写工具调用参数时，也应把不同实体的 ID 包成不同类型，避免拼错参数位置。
3. **用 pimpl 切断编译依赖**：底层 `planner` 是 C++ 模块，门面只暴露工厂；agent 设计插件接口时应提供稳定薄层，把实现细节挡在边界后。
4. **可终止性写在配置里**：`RewriteConfig` 让重写轮次有上限；agent 的循环反思/改写流程同样需要硬性迭代上限，否则容易死循环烧预算。
5. **对照 `engine/db/`**：主核的分层靠编译期 include 规则（`check_deps.sh`）守住，Memgraph 靠 pimpl 与模块边界守住；两种手段都说明「先定边界再写功能」对多 agent 协作尤其重要。

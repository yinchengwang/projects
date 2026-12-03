---
project: arangodb
feature: aql-parse-plan
title: AQL 语法树到执行计划
page_type: feature
schema_version: 1
refs:
  - path: arangod/Aql/Parser/Parser.cpp
    symbols: [Parser, parseWithDetails, configureWriteQuery]
  - path: arangod/Aql/ExecutionPlan.cpp
    symbols: [instantiateFromAst, fromNode]
  - path: arangod/Aql/Ast.cpp
    symbols: [createNodeFunctionCall, addWriteCollection]
---
## 一句话职责

把 AQL 查询字符串经 flex/bison 解析成抽象语法树（Ast），再按节点类型逐级翻译成可优化的执行计划树（ExecutionPlan），为后续优化与执行提供统一的节点图。

## 机制是什么

**AQL 的解析分两阶段，且中间产物是一棵可查询的 AST。** `Parser::parse()` 在 `arangod/Aql/Parser/Parser.cpp` 中先初始化 flex 扫描器（`Aqllex_init`），把解析器与自身绑定（`Aqlset_extra(this, _scanner)`），再调用 `Aqlparse(this)`；失败时抛 `TRI_ERROR_QUERY_PARSE`。`parseWithDetails()` 在解析后把 AST 序列化进 `VPackBuilder`，并把集合名、绑定参数名一并返回。**「解析结果可序列化」是关键**：它让 AQL 查询能以 VelocyPack 形式在网络节点间传递（coordinator 把计划片段发给 DBserver）。

**语法树节点带语义副作用。** 解析器不只是建树，`configureWriteQuery()` 会调用 `_ast.addWriteCollection(collectionNode, isExclusiveAccess)` 登记将被修改的集合，并设置 `_ast.setContainsModificationNode()`；`Ast::createNodeFunctionCall` 负责函数调用节点，内部函数与用户自定义函数走不同入口（`allowInternalFunctions` 参数）。**「解析期就确定写集合」让事务能在执行前预加锁**——这是 AQL 与纯 SQL 解析器的重要差别。

**从 AST 到计划树是逐节点翻译。** `ExecutionPlan::instantiateFromAst`（`arangod/Aql/ExecutionPlan.cpp`）取 `ast->root()`（必须是 `NODE_TYPE_ROOT`），构造 `ExecutionPlan`，然后 `plan->_root = plan->fromNode(root)`。`fromNode` 是一张大的类型分派表：`fromNodeFor`、`fromNodeFilter`、`fromNodeLet`、`fromNodeSort`、`fromNodeCollect`、`fromNodeLimit`、`fromNodeReturn`、`fromNodeInsert` 等各自构造对应的 `ExecutionNode` 子类，并用 `increaseCounter` 统计节点类型数量。**计划树是 AST 的「执行语义投影」**：FROM 变 EnumerateCollection/Index 节点，FILTER 变 FilterNode，RETURN 变 ReturnNode。

**计划树携带大量派生信息。** `instantiateFromAst` 之后会处理 `fullCount` 标志（给最后一层 LIMIT 设置）、给 RETURN 节点设置 `count` 标志，并调用 `findVarUsage()` 做变量使用分析；`ExecutionPlan` 还维护 `_lastLimitNode`、`_asyncPrefetchNodes`、`_hasForcedIndexHints`、类型计数表。**这些派生信息不是注释，而是后续优化器的输入**——优化规则靠 `plan->contains(type)`、`getNodesById()` 等接口读它们。

**计划可反向反序列化。** `ExecutionPlan::instantiateFromVelocyPack` 与 `getCollectionsFromVelocyPack` 让 coordinator 能把序列化后的计划片段还原成 DBserver 上的执行计划；`ExecutionNode::fromSlice` 逐个节点重建。**「正向翻译 + 反向重建」是分布式查询的基础**：同一个计划既能本地执行，也能切片下发。

## 怎么实现的

**Parser 的生命周期由作用域栈管理。** `Parser::parse()` 开始时 `scopes->start(AQL_SCOPE_MAIN)`，解析完成后 `while (scopes->numActive() > 0) scopes->endCurrent()` 逐层退出；lexer 用 `scopeGuard` 保证异常时 `Aqllex_destroy` 一定执行。错误上报走 `registerParseError`，把 bison/flex 的「行从 1 起、列从 0 起」换算成用户可读的 `line:column+1`，并用 `queryString().extractRegion` 显示出错处的原文片段。**解析错误处理是「用户友好性」的第一现场**。

**词法与语法分工明确。** `arangod/Aql/Parser/grammar.y` 是 bison 语法文件，`tokens.ll` 是 flex 词法文件；`Parser.cpp` 只负责驱动与错误。`fillBuffer` 直接从 `_queryString` 的剩余区间拷贝字符给 lexer，不做整串复制——**大查询串的解析不在字符串拷贝上浪费内存**。

**写查询登记在解析期完成。** `configureWriteQuery` 读取 OPTIONS 里的 `exclusive` 选项（已在解析期校验为常量对象），调用 `ExecutionPlan::hasExclusiveAccessOption(optionNode)`，把集合与独占标记交给 AST。这使 `_writeCollections` 成为事务层获取锁集合的来源；`Ast::addWriteCollection` 还处理去重与系统集合检查。**「解析即收集写意图」让锁的获取早于任何数据读取**。

**`fromNode` 分派是计划构造的中枢。** 以 `fromNodeFilter` 为例：它取 AST 节点的条件表达式，创建 `FilterNode`，并把前一个节点接成它的依赖。嵌套子查询通过 `walkSubqueriesFirst` 或递归构造子计划；收集、排序、限数等节点各自有 `create*` 辅助函数（`createCollectOptions`、`createModificationOptions`、`createAnonymousCollect`）。**节点构造是「局部决策」，全局结构由 `fromNode` 的递归定义**。

**计划树的遍历接口支撑后续阶段。** `flatWalk`、`walk`、`walkSubqueriesFirst` 让优化器与实例化器能以不同顺序访问节点；`ExecutionPlan::findVarUsage()` 计算每个变量在哪里被读/写，用于寄存器规划；`planRegisters()` 给每个执行节点分配 `RegisterId`。**「同一棵树，多种遍历」让优化、寄存器分配、分布式切片互不干扰**。

**细节上的取舍：** `instantiateFromAst(ast, trackMemoryUsage)` 的 `trackMemoryUsage` 参数控制是否统计计划内存；`ExecutionPlan::getCollectionsFromVelocyPack` 对 `collections` 缺失直接抛 `TRI_ERROR_INTERNAL`——**来自网络的计划片段必须严格校验，否则会在 DBserver 上变成难查的执行偏差**。

## 关键取舍

**源码事实：** `Parser::parse()` 在 `arangod/Aql/Parser/Parser.cpp` 中初始化 `Aqllex_init`、`Aqlparse`，用 `scopeGuard` 销毁扫描器；`parseWithDetails()` 调 `_ast.toVelocyPack(*builder, false)`；`configureWriteQuery()` 调 `_ast.addWriteCollection` 与 `setContainsModificationNode`。`ExecutionPlan::instantiateFromAst` 在 `arangod/Aql/ExecutionPlan.cpp` 中以 `plan->_root = plan->fromNode(root)` 构造计划，`fromNodeFor`/`fromNodeFilter`/`fromNodeCollect` 等是分派函数；`increaseCounter` 维护 `_typeCounts` 与 `_hasForcedIndexHints`；`instantiateFromVelocyPack` 与 `getCollectionsFromVelocyPack` 负责反向重建。

**架构推论：** 「解析期登记写集合」把锁决策提前到数据读取之前，减少运行时冲突窗口。

**架构推论：** 「AST 可序列化」让计划能跨节点传递，但也要求 VelocyPack 格式与 C++ 节点类型严格对应，格式演进成本高。

**架构推论：** 「逐节点翻译 + 类型计数」让优化器能以声明式规则匹配节点子图，而不是在字符串上做模式匹配。

**架构推论：** 「计划树多种遍历顺序」让优化、寄存器规划、分布式切片共用一棵树却互不耦合，是典型的多通道数据结构。

**而有一处主核明显更强：「从 SQL 文本到计划的可观测链路」。** 主核 `engine/db/` 的 `query/exec_scan.c` 里有 `open_scan` 与 `plan_push`，`query/exec_explain.c` 把「seq scan / index scan」的决策与代价打印出来，`EXPLAIN` 与真正执行共用同一份决策（`exec_internal.h` 明确写了这一点）。ArangoDB 也有 `ExecutionPlan::toVelocyPack` 与规则统计，但决策依据散落在 `Optimizer`、`Rule`、索引估算里；主核的「决策可解释」对 agent 的查询调优更有价值。**对 agent 工程而言，计划不只是「能跑」，还要能回答「为什么这样跑」**。

对 agent 工程的直接价值有五条：**其一，「解析期登记副作用」**——agent 的 DSL 解析应尽早收集将调用的工具与写操作，便于预授权；**其二，「中间表示可序列化」**——计划要能跨进程传递，VelocyPack 是范本；**其三，「逐节点翻译」**——把大表达式拆成可组合节点，便于重写；**其四，「类型计数驱动优化」**——优化规则靠节点类型而非字符串；**其五，「计划反向重建」**——缓存与下发共用一条反序列化路径，避免两套逻辑漂移。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `arangod/Aql/Parser/Parser.cpp` | `Parser / parseWithDetails / configureWriteQuery` | 解析驱动、AST 序列化与写集合登记 |
| `arangod/Aql/Parser/grammar.y` | `AQL 语法` | bison 语法规则 |
| `arangod/Aql/Parser/tokens.ll` | `AQL 词法` | flex 词法规则 |
| `arangod/Aql/ExecutionPlan.cpp` | `instantiateFromAst / fromNode / instantiateFromVelocyPack` | AST 到计划树及反向重建 |
| `arangod/Aql/Ast.cpp` | `createNodeFunctionCall / addWriteCollection` | AST 节点构造与写集合收集 |

## 参考

- [ArangoDB 源码仓库](https://github.com/arangodb/arangodb)
- [ArangoDB 官方文档](https://docs.arangodb.com)
- [AQL 文档](https://docs.arangodb.com/stable/aql/)
- [ArangoDB AQL 解析源码](https://github.com/arangodb/arangodb/tree/devel/arangod/Aql/Parser)

## 与主核 / AI 的关系

AQL 的「解析—计划—执行」三段式与主核 `engine/db/` 的 SQL 处理链同构但更模块化。

**其一，解析期收集写意图与主核 catalog 的写前校验。** 主核 `query/exec_write.c` 在写前经 `catalog_create_table` / `catalog_find_table` 校验对象，`Parser::configureWriteQuery` 在解析期登记写集合；两者都把写决策提前到数据读取之前。

**其二，计划树的主核对应是 `query/exec_scan.c` 的 `plan_push`。** 主核下推决策被 `exec_explain.c` 直接打印，ArangoDB 的 `ExecutionPlan::toVelocyPack` 也能序列化计划，但决策依据更分散。

**其三，变量使用分析对应主核的 SPI 层接口。** `findVarUsage` / `planRegisters` 与 `spi/registry.c` 的 AM 接口一样，都是「编译期决定运行期数据通道」。

**其四，计划反向重建对应主核 WAL 重放。** `instantiateFromVelocyPack` 与 `wal/recovery.c` 都把持久化表示还原成可执行结构。

**其五，可观测性差距。** 主核的 `EXPLAIN ANALYZE` 能给出决策与耗时，AQL 需组合 `ExecutionStats` 与优化器统计。

**对 agent 的启示：** agent 的任务规划应像 AQL 一样产出可序列化、可遍历、可反向重建的中间表示，并在解析期就登记所有写副作用，便于预授权与回滚。

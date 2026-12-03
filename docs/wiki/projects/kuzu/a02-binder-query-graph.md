---
project: kuzu
feature: binder-query-graph
title: Binder 与查询图：作用域、标签裁剪、位集表示
page_type: feature
schema_version: 1
refs:
  - path: src/include/binder/binder.h
    symbols: [Binder, bind, bindMatchClause, lastExpressionId]
  - path: src/include/binder/binder_scope.h
    symbols: [BinderScope, getExpression, addExpression, memorizedNodeNameToEntries]
  - path: src/include/binder/query/query_graph.h
    symbols: [QueryGraph, SubqueryGraph, MAX_NUM_QUERY_VARIABLES, QueryGraphCollection]
  - path: src/include/binder/query/query_graph_label_analyzer.h
    symbols: [QueryGraphLabelAnalyzer, pruneLabel]
---
## 一句话职责

把解析出的语句对象绑定到具体目录条目与类型，并把 MATCH 模式规范成供连接顺序搜索使用的位集查询图。

## 机制是什么

Binder 是解析与计划之间的语义闸门。它不只做「变量 → 表达式」的名字解析，还要决定 MATCH 里的节点/关系对应哪些表、把逗号分隔的模式合并成连通分量、在插入前裁掉不可能的标签。仓内 `binder/` 有 83 文件、约 7229 行，`include/binder/` 另有大量头文件，是仅次于处理器的语义层。

`Binder` 的构造参数里有 `ClientContext*` 与 `BinderExtension*` 向量；内部持有 `lastExpressionId`、`BinderScope scope`、`ExpressionBinder expressionBinder`、`ClientContext* clientContext`、`binderExtensions`。类注释明确说 `BinderScope tracks of expressions in scope and their aliases`，而且表达式在 scope 中**保持顺序**——这对后续按位置编码计划至关重要。

`BinderScope` 不只维护 `nameToExprIdx` 与 `expressions`，还保留两类额外记忆：`memorizedNodeNameToEntries`（节点名到候选表条目）与 `nodeReplacement`（节点替换）。注释解释：「A node might be popped out of scope. But we may need to retain its table ID information.」——这是为 pattern 重写与变量裁剪留的后路。

`QueryGraph` 是 MATCH 里**单个连通模式**，`QueryGraphCollection` 是一组连通分量。真正精妙的是 `SubqueryGraph`：它用两个 `std::bitset<MAX_NUM_QUERY_VARIABLES>`（节点选择器和关系选择器）表示子图，`MAX_NUM_QUERY_VARIABLES = 64`。注释里解释了为什么无关系的子图只对节点位集做哈希——这就是后续 DP 枚举的键。

## 怎么实现的

`Binder::bind` 是对外入口，内部按语句类型分派：`bindQuery` / `bindSingleQuery` / `bindQueryPart` 处理查询，`bindReadingClause` 再分到 `bindMatchClause`、`bindUnwindClause`、`bindInQueryCall`、`bindLoadFrom`。`bindMatchClause` 产出 `BoundGraphPattern`，里面是 `QueryGraphCollection` 加一个 where 表达式。

模式元素如何进入查询图：`bindGraphPattern` 遍历 `PatternElement`，对每个元素调用 `bindPatternElement` 得到 `QueryGraph`；`QueryGraphCollection::addAndMergeQueryGraphIfConnected` 会判断新子图是否与已有子图连通，连通就 `merge`，否则成为新的连通分量。`QueryGraph::merge` 通过名字到位置的映射表合并 `queryNodes`/`queryRels` 向量。

`bindQueryRel` / `bindQueryNode` 负责把解析期的节点/关系模式绑定到目录条目：`bindNodeTableEntries`/`bindRelGroupEntries` 查 `Catalog`，`createNonRecursiveQueryRel`/`createRecursiveQueryRel` 按可变长度语义造表达式。`QueryGraphLabelAnalyzer::pruneLabel` 在 `pruneNode`/`pruneRel` 里按目录过滤标签——`throwOnViolate` 决定标签冲突时是抛错还是静默裁剪。

`SubqueryGraph` 的方法直接为 DP 服务：`getNumQueryRels`、`getTotalNumVariables`、`isSingleRel`、`getNbrSubgraphs(size)`、`getConnectedNodePos(nbr)`。注释里专门提醒：`getNodePositionsIgnoringNodeSelector` 即使节点不在选择器里也返回两端节点，因为 `join_order_enumerator.cpp` 的 `needPruneJoin` 要用它判断连接是否可剪枝。

## 关键取舍

**源码事实：** `MAX_NUM_QUERY_VARIABLES` 是 64，`SubqueryGraph` 用两个 `bitset<64>` 表示节点/关系选择器；`BinderScope` 注释写明保留被弹出作用域节点的表 ID；`QueryGraphLabelAnalyzer` 构造参数是 `throwOnViolate` 布尔量，决定裁剪还是抛错。

**架构推论：** 用位集而非指针集合表示子图，让 DP 的子图相等性、哈希与并集变成常数时间的位运算，64 变量上限是为此付出的明确边界；超过后需要分片或改写。

**架构推论：** 作用域保留「已弹出但仍有表 ID 信息」的节点，是为了让重写器能在不重新查目录的情况下做标签裁剪——这是以少量内存换绑定阶段的确定性。

**架构推论：** `BinderExtension` 向量与解析层的 `TransformerExtension` 对称，使得语法扩展与语义扩展可以成对发布；但扩展钩子是 C++ 虚接口，运行时无法动态装卸。

**而有一处主核明显更强：`engine/db/` 的 binder 与 SPI 目录共享 `pg_type`-风格的类型映射，绑定错误有可查询的 category/位置；Kùzu 的 `Binder` 通过 `BinderException` 文本报错，agent 想做「表不存在 → 自动建表」这类结构化恢复只能靠字符串匹配。** Kùzu 的增益是查询图位集化，主核的增益是绑定错误可分类。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `src/include/binder/binder.h` | `Binder` | 语句绑定入口 |
| `src/include/binder/binder_scope.h` | `BinderScope` | 作用域与别名 |
| `src/include/binder/query/query_graph.h` | `QueryGraph` / `SubqueryGraph` | 位集查询图 |
| `src/include/binder/query/query_graph_label_analyzer.h` | `QueryGraphLabelAnalyzer` | 标签裁剪 |

## 参考

- [Kùzu 源码：binder](https://github.com/kuzudb/kuzu/tree/master/src/include/binder)
- [Kùzu 架构论文](https://arxiv.org/abs/2202.01296)
- [Cypher 图模式语义](https://opencypher.org/resources/)

## 与主核 / AI 的关系

对照 `engine/db/`：主核的 `query/` 把名称解析、类型检查与目录查询放在同一层，绑定错误经 SPI 有结构化出口；Kùzu 用 `BinderScope` + `QueryGraph` 把作用域与图模式显式拆开，随后直接喂给 DP 连接枚举。主核有一处明显更强：**绑定错误的结构化与可查询性**——agent 可以按错误类别决定重试、改写或建表；Kùzu 的 `BinderException` 只给文本。

对 agent 工程的启示有五条。其一，**作用域要可保存/恢复**：`BinderScope` 的 save/restore 让子查询绑定可回滚。其二，**用位集表示集合关系**：子图相等、并集、邻接都变成位运算。其三，**保留已弹出但仍有元数据的对象**：重写器不必重查目录。其四，**裁剪要在绑定期完成**：`pruneLabel` 把不可能的标签挡在计划之前。其五，**错误要可分类**：主核的结构化错误出口提醒我们，agent 的恢复策略依赖可判别的错误类型，而不是文本匹配。

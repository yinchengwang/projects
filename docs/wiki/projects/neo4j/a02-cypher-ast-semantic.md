---
project: neo4j
feature: cypher-ast-semantic
title: Cypher 语法树到语义检查的编译链
page_type: feature
schema_version: 1
refs:
  - path: community/cypher/front-end/parser/common/parser-ast-common/src/main/java/org/neo4j/cypher/internal/parser/ast/AstParser.java
    symbols: [AstParser, statements, singleStatement, syntaxException]
  - path: community/cypher/front-end/parser/v25/parser/src/main/java/org/neo4j/cypher/internal/parser/v25/Cypher25Parser.java
    symbols: [Cypher25Parser, statement, singleQuery, match]
  - path: community/cypher/front-end/ast/src/main/scala/org/neo4j/cypher/internal/ast/semantics/SemanticCheck.scala
    symbols: [SemanticCheck, SemanticState, SemanticError]
  - path: community/cypher/cypher-logical-plans/src/main/scala/org/neo4j/cypher/internal/logical/plans/LogicalPlan.scala
    symbols: [LogicalPlan, NodeByLabelScan, AllNodesScan, Apply]
  - path: community/cypher/cypher-planner/src/main/scala/org/neo4j/cypher/internal/compiler/planner/logical/LogicalPlanningContext.scala
    symbols: [LogicalPlanningContext, metrics, semanticTable, planContext]
---
## 一句话职责

把 ANTLR 解析出的语法树经过语义检查、变量解析与重写，变成逻辑规划器可消费的输入，再由代价模型选出由 LogicalPlan 节点组成的执行树。

## 机制是什么

Cypher 的编译是一条多阶段流水线，而不是「解析完直接执行」。`AstParser` 是一个 Java 接口，它的 Javadoc 只有一句 `Parses neo4j AST`，方法却把流水线的入口暴露得很清楚：`statements()` 返回 `Statements`，`expression()` 返回单个表达式，`singleStatement()` 是 default 方法——它调用 `statements()` 后检查 `if (statements.size() != 1)`，不满足就抛 `syntaxException`，消息是 `Expected exactly one statement per query but got: %s`。**「单条语句」不是解析器的默认假设，而是调用方主动加的约束**，这让批量查询与单条查询共用同一个接口。

`AstParser.syntaxException` 接受 `ErrorGqlStatusObject`——这是 Neo4j 新引入的 GQL 状态错误码对象。私有重载 `syntaxException(gqlStatusObject, message)` 用 `InputPosition.NONE()` 作为默认位置。也就是说，**错误码与位置从 AST 层就开始绑定**，而不是等到执行时才补。

`Cypher25Parser` 是 ANTLR 生成的解析器，文件超过 130 万字节，包含 `statement`、`singleQuery`、`match` 等大量规则。它是「语法层」：只关心输入文本是否符合文法，产出未校验的 AST。真正的语义信息在 `SemanticCheck` 中：这是 Scala trait，配合 `SemanticState` 累积变量绑定、类型推断与 scope 信息，遇到未定义变量或类型不匹配时产出 `SemanticError`。**语法合法不等于语义合法**——`(n) RETURN m` 在文法上完全正确，但语义检查会拒绝未定义变量 `m`。

逻辑规划由 `LogicalPlanningContext` 驱动。它的构造参数注释极具信息量：`planContext can be used to ask about indexes and statistics`、`notificationLogger ... log notifications to the user`、`metrics the cost and cardinality models, based on database statistics`、`semanticTable the semantic table`。**规划不是拍脑袋选算子，而是把统计信息、基数估算、代价模型与语义表四样东西放在一起做决策**。产物是 `LogicalPlan`——`cypher-logical-plans` 模块中的 Scala 类，典型节点有 `AllNodesScan`、`NodeByLabelScan`、`Apply` 等。

## 怎么实现的

流水线从文本到可执行计划有五个可辨识的交接点。第一，`PreparserCypherLexer` 把输入变成 token 流并附带偏移表。第二，`Cypher25Parser` / `Cypher5Parser` 按文法产 AST，`AstParser.statements()` 是这个产出的门面，`singleStatement()` 在上面加单条约束。第三，语义阶段用 `SemanticCheck` + `SemanticState` 遍历 AST，把变量、类型、标签信息填进 `SemanticTable`，错误以 `SemanticError` 形式汇总。第四，重写阶段按规则改写 AST（如谓词下推前的规范化）。第五，逻辑规划阶段以 `LogicalPlanningContext` 为上下文，用 `metrics.cardinality` 与 `metrics.cost` 枚举候选计划，选择最低代价者，产出由 `LogicalPlan` 节点组成的树。

`LogicalPlanningContext` 提供几个派生方法：`withUpdatedSemanticTable(semanticTable)` 用 `copy(staticComponents.copy(semanticTable = semanticTable))` 生成新上下文；`statistics` 直接读 `staticComponents.planContext.statistics`；`cost` 与 `cardinality` 分别从 `staticComponents.metrics` 取。**把静态组件打包进 `staticComponents` 再用 copy 派生，是 Scala case class 在规划器中保持不可变性的惯用做法**——每个候选计划看到的是同一份统计快照，不会因为规划过程中修改上下文而产生不一致。

`LogicalPlan` 节点本身是代数数据类型：`AllNodesScan` 表示全表扫描，`NodeByLabelScan` 表示按标签扫描，`Apply` 表示笛卡尔积/嵌套循环的应用。规划器在枚举候选时，会把 `NodeByLabelScan` 与 `AllNodesScan` 按基数估算排序——这正是 `planContext.statistics` 与 `metrics.cardinality` 的用武之地。**统计信息决定了「有标签索引时是否值得用标签扫描」这个具体决策**。

`SemanticError` 与 `syntaxException` 分别承担两类错误：前者是语义层的类型/变量错误，后者是语法层的格式错误。两者都携带位置信息，最终汇总给客户端。

## 关键取舍

**源码事实：** `AstParser.singleStatement()` 检查 `statements.size() != 1` 并抛带 `GqlHelper.getGql42001_42I15` 的异常。`Cypher25Parser` 是 ANTLR 生成文件，`SemanticCheck` 是 Scala trait 并携带 `SemanticState`。`LogicalPlanningContext` 的字段注释明确区分 planContext（索引与统计）、metrics（代价与基数）、semanticTable（语义表）三项职责，`LogicalPlan` 节点包含 `AllNodesScan`、`NodeByLabelScan`、`Apply`。

**架构推论：** 「语法/语义/规划分离」让每层只处理一种关注点——**错误定位与优化决策不会互相污染**。

**架构推论：** 「语义表与统计表分开」说明变量信息与数据分布信息是两类独立输入——**规划器需要同时看到「查询在说什么」和「数据长什么样」**。

**架构推论：** 「不可变上下文 + copy 派生」让候选计划枚举没有共享可变状态——**规划过程可以并行且可回放**。

**架构推论：** 「错误码从 AST 层就绑定位置」让语法错误与语义错误能统一呈现——**错误信息是跨层的契约**。

**而有一处主核明显更强：** Neo4j 的规划器依赖 `planContext.statistics` 提供的索引与基数估算，而主核 `engine/db/` 的 `query/planner.c` 直接读 `catalog` 中的 schema 与 `index/btree.c` 的统计，二者在同一内核内、类型一致。Neo4j 的 Scala 规划器与 Java 存储层跨语言传递统计信息，多一层转换。**对 agent 工程而言，「优化器的输入与执行器的输入同源」比「优化器单独维护一份统计快照」更可靠**。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `community/cypher/front-end/parser/common/.../AstParser.java` | `AstParser` | AST 解析门面与单条语句约束 |
| `community/cypher/front-end/parser/v25/.../Cypher25Parser.java` | `Cypher25Parser` | ANTLR 生成的语法解析器 |
| `community/cypher/front-end/ast/.../SemanticCheck.scala` | `SemanticCheck` | 语义检查 trait，产出 `SemanticError` |
| `community/cypher/cypher-logical-plans/.../LogicalPlan.scala` | `LogicalPlan` | 逻辑计划算子树 |
| `community/cypher/cypher-planner/.../LogicalPlanningContext.scala` | `LogicalPlanningContext` | 规划上下文，绑定统计与代价模型 |

## 参考

- [Neo4j Cypher 手册：查询调优](https://neo4j.com/docs/cypher-manual/current/query-tuning/)
- [Neo4j 源码：cypher-planner 模块](https://github.com/neo4j/neo4j/tree/2026.10/community/cypher/cypher-planner)
- [ANTLR4 官方文档](https://www.antlr.org/documentation.html)

## 与主核 / AI 的关系

对照主核 `engine/db/` 的 `query/planner.c` 与 `catalog/catalog.c`，Cypher 编译链给 agent 工程五条启示。

**「多阶段编译链」对应主核的 parse/analyze/plan 分层。** 主核把 SQL 文本经词法、语法、语义分析后才进规划器；Neo4j 的 `AstParser → SemanticCheck → LogicalPlanningContext → LogicalPlan` 是同一分层。**agent 处理自然语言工具调用时，也要有「解析 → 校验 → 计划」三段，而不是让 LLM 输出直接执行。**

**「语义表与统计表分离」对应主核的 catalog 与 index 统计分离。** 主核 `catalog/catalog.c` 管 schema，`index/btree.c` 管数据分布；Neo4j 的 `semanticTable` 与 `planContext.statistics` 同理。**agent 应把「任务在说什么」与「工具/数据现状」作为两类独立输入。**

**「不可变上下文 + copy 派生」对应主核的 `latch_lock()` / `latch_unlock()` 纪律。** 两者都追求共享状态的最小化：前者用不可变性，后者用成对锁。**agent 的规划过程若并行枚举候选，必须保证输入快照一致。**

**「错误码跨层绑定位置」对应主核的 `E_*` → `DB_E_*` 映射。** 主核把内部错误码映射成公开错误码时保留上下文；Neo4j 的 `syntaxException` 与 `SemanticError` 都带位置。**agent 的多步工具链要把失败步骤的位置一路带到用户面前。**

**主核更强的一点：** 规划器与执行器共用同一份 catalog 类型和统计来源，而 Neo4j 的 Scala 规划器需跨语言边界读 Java 统计对象。**「优化输入与执行输入同源」能减少 agent 系统里常见的「规划时以为有工具、执行时工具已变」的错配。**

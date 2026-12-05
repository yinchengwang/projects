---
project: iotdb
feature: sql-plan
title: SQL 解析到分布式计划
page_type: feature
schema_version: 1
refs:
  - path: iotdb-core/datanode/src/main/java/org/apache/iotdb/db/queryengine/plan/relational/sql/parser/SqlParser.java
    symbols: [SqlParser]
  - path: iotdb-core/datanode/src/main/java/org/apache/iotdb/db/queryengine/plan/relational/sql/parser/AstBuilder.java
    symbols: [AstBuilder]
  - path: iotdb-core/datanode/src/main/java/org/apache/iotdb/db/queryengine/plan/relational/analyzer/StatementAnalyzer.java
    symbols: [StatementAnalyzer]
  - path: iotdb-core/datanode/src/main/java/org/apache/iotdb/db/queryengine/plan/relational/planner/TableLogicalPlanner.java
    symbols: [TableLogicalPlanner, planOptimizers]
  - path: iotdb-core/datanode/src/main/java/org/apache/iotdb/db/queryengine/plan/relational/planner/optimizations/LogicalOptimizeFactory.java
    symbols: [LogicalOptimizeFactory]
  - path: iotdb-core/datanode/src/main/java/org/apache/iotdb/db/queryengine/plan/relational/planner/optimizations/PushPredicateIntoTableScan.java
    symbols: [PushPredicateIntoTableScan]
  - path: iotdb-core/datanode/src/main/java/org/apache/iotdb/db/queryengine/plan/relational/planner/distribute/TableDistributedPlanGenerator.java
    symbols: [TableDistributedPlanGenerator]
---
## 一句话职责

查询计划这条链路负责把一个 SQL 字符串变成「可以在多节点上分片执行」的物理计划。五站依次是：`SqlParser`（ANTLR 语法树）→ `AstBuilder`（AST 对象）→ `StatementAnalyzer`（语义分析、字段解析）→ `TableLogicalPlanner`（逻辑计划 + 迭代优化）→ `TableDistributedPlanGenerator`（切成分布式子计划）。它不执行算子，也不维护节点路由表。

## 机制是什么

**`SqlParser` 是一层薄封装，但错误处理很严。** 它用 ANTLR 生成的 `RelationalSqlLexer` / `RelationalSqlParser`，字段里有 `DEFAULT_PARSER_INITIALIZER`（一个空 lambda）与 `LEXER_ERROR_LISTENER`：后者把 `syntaxError` 直接抛成带 `line` 与 `charPositionInLine + 1` 的 `ParsingException`。对外三个入口很清楚：`createStatement(sql, zoneId, clientSession)` 走 `RelationalSqlParser::singleStatement`、`createExpression` 走 `standaloneExpression`、`createType` 走 `standaloneType`；统一由 `invokeParser(name, sql, parseFunction, zoneId, clientSession)` 驱动，`name` 只用于错误消息。它还持有一个 `PERFORMANCE_OVERVIEW_METRICS` 打点。

**`AstBuilder` 极长（4438 行），承担全部 AST 构造。** 它继承 ANTLR 生成的 visitor，把每个语法上下文翻译成 `sql/ast/` 下的对象。`sql/ast/` 目录里有 130 个文件 —— `Select`、`Insert`、`CreateTable`、`CreatePipe`、`ShowTables` 等等一语句一类，另加 `AstVisitor`、`DefaultTraversalVisitor`、`StackableAstVisitor` 三个访问器骨架。

**`StatementAnalyzer` 更长（6697 行），是语义分析的全部。** 字段包括 `statementAnalyzerFactory`、`Analysis`、`MPPQueryContext`、`AccessControl`、`WarningCollector`、`SessionInfo`、`Metadata`、`CorrelationSupport`，以及两个状态位 `hasFillInParentScope` / `hasDiffFunctionInParentScope` —— 后者说明「父作用域里出现过差分函数」是会影响子查询分析的状态。

**逻辑计划的优化器是「工厂装配的规则集」。** `LogicalOptimizeFactory` 的构造函数里显式列出：`columnPruningRules` 是一张 30 个左右 `Prune*Columns` 规则的 `ImmutableSet`（`PruneAggregationColumns`、`PruneAggregationSourceColumns`、`PruneApplyColumns`、`PruneCorrelatedJoinColumns`、`PruneTableScanColumns(metadata)`、`PruneTopKColumns`、`PruneWindowColumns`、`PruneJoinColumns`…），再 `new IterativeOptimizer(plannerContext, ruleStats, columnPruningRules)`；接着是 `projectionPushdownRules`（当前只有 `PushProjectionThroughUnion`，而 `PushProjectionThroughExchange` 与四条 Dereference pushdown 规则被注释掉）。**被注释掉的规则是重要信号**：能力已规划但被关掉。

**下推分两层：把谓词推进 TableScan，以及把「推不进去的」留在 FilterNode。** `PushPredicateIntoTableScan` 的类注释列了三种归属：能下推进 `DeviceTableScanNode` 的表达式、能转成时间/值过滤的、以及推不进 scan 的会留在 scan 之上的 `FilterNode`。注释还留了一句时效性警告：一旦引入聚合、多表、join，这条优化规则就需要适配。它是 `PlanOptimizer` 的实现，`optimize` 里把工作委托给一个内部 `Rewriter`（`PlanVisitor<PlanNode, RewriteContext>`），初始 `RewriteContext` 是 `TRUE_LITERAL`。

**分布式计划生成器是一个 visitor。** `TableDistributedPlanGenerator` 实现 `PlanVisitor<List<PlanNode>, PlanContext>`，类注释一句话：为表模型生成分布式计划。它持有 `MPPQueryContext`、`QueryId`、`Analysis`、`SymbolAllocator`、`nodeOrderingMap` 与 `nonNullSymbols` 两张辅助映射、一个 `DataNodeLocationSupplier`，以及 `ClusterTopology topology = ClusterTopology.getInstance()`。`genResult(node, context)` 调 `node.accept(this, context)`，返回 `List<PlanNode>` —— 一个节点可以裂成多个子计划。

## 怎么实现的

**每一站的产物都是类型明确的对象，不靠字符串约定。** `createStatement` 的返回类型是 `Statement`（`sql/ast/` 下的基类），`createExpression` 返回 `Expression`，`createType` 返回 `DataType` —— 三个入口共用一个 `invokeParser`，但 `parseFunction` 不同，所以语法层面就区分了「语句 / 表达式 / 类型」三种入口，不需要先解析再判类型。

**逻辑计划阶段把优化器列表当成构造参数。** `TableLogicalPlanner` 的字段里就有 `List<PlanOptimizer> planOptimizers`，且有一个标了 `@TestOnly` 的三参构造：它默认 `new LogicalOptimizeFactory(new PlannerContext(metadata, new InternalTypeManager())).getPlanOptimizers()`。生产构造则允许外部注入 —— 这让「换一套优化器」成为测试友好的动作，而不是改工厂。

**规则集按家族分组、每组一个 `IterativeOptimizer`。** `columnPruningRules` 一组、`projectionPushdownRules` 一组，各自 `new IterativeOptimizer(plannerContext, ruleStats, <rules>)`，并共用一个 `RuleStatsRecorder`。也就是说规则执行次数、命中率是按「家族」统计的，不是按单条规则。

**下推规则用「重写上下文」传递已下推谓词。** `PushPredicateIntoTableScan.optimize` 以 `new RewriteContext(TRUE_LITERAL)` 起步，表示「目前下推下去的谓词是真」。`Rewriter` 逐层访问计划树，越往下走上下文里累积的谓词越具体 —— 这是一种把「已下推什么」显式携带的重写，而不是靠回读父节点。

**分布式切分依赖节点位置供应器与集群拓扑。** `TableDistributedPlanGenerator` 通过 `DataNodeLocationSupplierFactory.DataNodeLocationSupplier` 拿「某个 region 在哪些节点」，通过 `ClusterTopology` 拿集群形状；切分结果按 `List<PlanNode>` 返回，配合 `nodeOrderingMap` 与 `nonNullSymbols` 记录每个子计划需要的排序与空值约束。它同时维护 `nodeOrderingMap` / `nonNullSymbols` 两张 `Map<PlanNodeId, ...>`：说明「排序与空值」这两类语义在多节点切分后必须跟着子计划走，否则合并端会算错。

**注释里留着演进的痕迹。** `PushPredicateIntoTableScan` 的注释明确写了「引入聚合、多表、join 后这条规则需要适配」；`LogicalOptimizeFactory` 里 `PushProjectionThroughExchange` 与四条 dereference 规则被注释掉。这两处都是「当前能力边界」的一手证据。

## 关键取舍

**源码事实：** `SqlParser` 的 `LEXER_ERROR_LISTENER` 把语法错误直接抛异常并补 `+1` 的列号；`TableLogicalPlanner` 有一个标 `@TestOnly` 的构造默认装 `LogicalOptimizeFactory`；`columnPruningRules` 是 30 条左右的 `ImmutableSet`；`PushProjectionThroughExchange` 与四条 dereference pushdown 规则在源码里被注释掉；`PushPredicateIntoTableScan` 的注释声明「聚合/多表/join 引入后需适配」；`TableDistributedPlanGenerator` 实现 `PlanVisitor<List<PlanNode>, PlanContext>`。

**架构推论：**
- **优化器列表作为构造参数，是让「计划质量」可测的前提。** 若优化器写死在构造函数里，任何针对规则的单元测试都得走完整链路。注入让它能只装一条规则跑。
- **规则按家族分组而不是一个大列表。** 分组意味着「列裁剪」会迭代到不动点后才进「投影下推」，家族之间有明确的阶段边界；一个大列表会让列裁剪与投影下推互相来回触发。
- **被注释掉的规则是最便宜的架构文档。** 它告诉你作者知道这条规则存在、评估过、暂时关掉。读码时应把这些注释当技术债清单。
- **下推用显式上下文而不是回读。** `RewriteContext` 携带「已下推谓词」，让重写可以自顶向下单向推进；回读父节点会引入顺序依赖，容易在迭代优化里失效。

**而有一处主核明显更强：** 主核 `engine/db/` 的查询路径是「解析 → 绑定 → 生成计划 → 执行」四段，每段产物都是一个结构体，且**执行器与计划在同一进程、同一份内存里**，任何语义（排序、空值、可见性）只在计划里表达一次。IoTDB 的语义要跨三段传递：`Analysis` 里的作用域信息、`nodeOrderingMap` / `nonNullSymbols` 里的排序与空值、以及 `ExchangeNode` 上的分片契约。一条 SQL 的排序语义出错时，主核只需看计划节点，IoTDB 还要确认它在分布式切分时有没有被 `List<PlanNode>` 的拆分丢掉。这是 MPP 架构的固有成本。

## 源码落点

- `iotdb-core/datanode/src/main/java/org/apache/iotdb/db/queryengine/plan/relational/sql/parser/SqlParser.java` —— 三个入口（`createStatement` / `createExpression` / `createType`）、`LEXER_ERROR_LISTENER` 的 `line` 与 `charPositionInLine + 1`、`DEFAULT_PARSER_INITIALIZER`、`PERFORMANCE_OVERVIEW_METRICS`。
- `iotdb-core/datanode/src/main/java/org/apache/iotdb/db/queryengine/plan/relational/sql/parser/AstBuilder.java` —— 4438 行的 AST 构造主体。
- `iotdb-core/datanode/src/main/java/org/apache/iotdb/db/queryengine/plan/relational/analyzer/StatementAnalyzer.java` —— `hasFillInParentScope` / `hasDiffFunctionInParentScope` 两个作用域状态位、`AccessControl` 与 `Metadata` 的注入。
- `iotdb-core/datanode/src/main/java/org/apache/iotdb/db/queryengine/plan/relational/planner/TableLogicalPlanner.java` —— `planOptimizers` 字段与 `@TestOnly` 构造的默认装配。
- `iotdb-core/datanode/src/main/java/org/apache/iotdb/db/queryengine/plan/relational/planner/optimizations/LogicalOptimizeFactory.java` —— `columnPruningRules` 的 30 条清单、`IterativeOptimizer` 的家族装配、被注释掉的 `PushProjectionThroughExchange`。
- `iotdb-core/datanode/src/main/java/org/apache/iotdb/db/queryengine/plan/relational/planner/optimizations/PushPredicateIntoTableScan.java` —— 类注释的三类谓词归属与「聚合/多表/join 需适配」警告、`Rewriter` 与 `RewriteContext(TRUE_LITERAL)`。
- `iotdb-core/datanode/src/main/java/org/apache/iotdb/db/queryengine/plan/relational/planner/distribute/TableDistributedPlanGenerator.java` —— `PlanVisitor<List<PlanNode>, PlanContext>`、`nodeOrderingMap` / `nonNullSymbols`、`ClusterTopology` 与 `DataNodeLocationSupplier`。

## 参考

- [Apache IoTDB 官方文档：查询引擎](https://iotdb.apache.org/UserGuide/latest/Technical-Insider/Query-Engine.html)
- [Apache IoTDB GitHub 仓库](https://github.com/apache/iotdb)
- [ANTLR 官网](https://www.antlr.org/)

## 与主核 / AI 的关系

主核 `engine/db/` 的计划与执行同进程同内存，IoTDB 的计划要跨解析/分析/逻辑/分布式四站。对照两者，给 agent 五条启示：

1. **优化器列表做成注入参数。** `TableLogicalPlanner` 的 `planOptimizers` 字段让规则可单测。主核若要加计划优化，先把优化器抽成列表再谈具体规则。
2. **规则按家族分组并共用一个统计器。** `IterativeOptimizer(plannerContext, ruleStats, rules)` 的形态让命中率按家族可观测。主核里所有「反复尝试的改写」都该有同样的计数器，否则无法判断某条规则是否在空转。
3. **被注释掉的规则要写清原因。** IoTDB 直接把规则留在源码里注释掉，读者一眼能看到演进方向。主核的 TODO 应写成「为什么现在不能启用」。
4. **语义信息跟着子计划走。** `nodeOrderingMap` 与 `nonNullSymbols` 是这条的物证。主核若要做并行执行，排序与空值语义必须在拆分时显式携带，不能指望合并端重新推导。
5. **语法入口按「语句/表达式/类型」分开。** `createStatement` / `createExpression` / `createType` 三分比「一个 parse 再判类型」更早失败。主核的 SQL 适配层应同样提供分入口 API。

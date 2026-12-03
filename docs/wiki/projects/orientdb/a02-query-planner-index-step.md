---
project: orientdb
feature: query-planner-index-step
title: SELECT 查询计划与索引读取步骤
page_type: feature
schema_version: 1
refs:
  - path: core/src/main/java/com/orientechnologies/orient/core/sql/executor/OSelectExecutionPlanner.java
    symbols: [OSelectExecutionPlanner, QueryPlanningInfo, createExecutionPlan, optimizeQuery, handleIndexAsTarget, handleClassAsTarget, handleFetchFromTarger, calculateShardingStrategy, OIndexCandidate, OClassIndexFinder]
  - path: core/src/main/java/com/orientechnologies/orient/core/sql/executor/FetchFromIndexStep.java
    symbols: [FetchFromIndexStep, updateIndexStats, getIndexName, canBeCached, OIndexStream, internalStart, OExecutionStream]
  - path: core/src/main/java/com/orientechnologies/orient/core/sql/parser/OExecutionPlanCache.java
    symbols: [OExecutionPlanCache, onSchemaUpdate, onIndexManagerUpdate, getLastInvalidation, getInternal, putInternal]
---
## 一句话职责

把 `OSelectStatement` 语法树编译成由 `OExecutionStep` 串起来的 `OInternalExecutionPlan`：先复制并优化 `QueryPlanningInfo`，再挑选索引候选、决定扫描来源，最后拼出 `FetchFromIndexStep` 等执行步骤；不负责 SQL 词法解析、页级 IO 与 WAL。

## 机制是什么

`OSelectExecutionPlanner` 是「逻辑树到物理步骤」的编译器。它持有 `statement` 与 `info` 两个字段：`info` 是 `QueryPlanningInfo`，承载 projection、target、whereClause、let、groupBy、orderBy、unwind、skip、limit、timeout 等可改写副本。`init` 的第一行注释写明「copying the content, so that it can be manipulated and optimized」——规划器从不直接改语法树，而是先 copy 再改写。

`createExecutionPlan` 的骨架是：复制语法树 → `optimizeQuery(info, ctx)` → `handleHardwiredOptimizations` → `handleGlobalLet` → `calculateShardingStrategy` → `handleFetchFromTarger` → 后续按 where、projection、groupBy、orderBy、skip/limit 等逐层加步骤。这条流水线说明 OrientDB 的规划是**阶段式装配**：每个 handle 方法往 `OSelectExecutionPlan` 里追加一个步骤，而不是生成一个独立的逻辑算子树再翻译。

索引选择由 `OClassIndexFinder` 与 `OIndexCandidate` 支撑：`handleIndexAsTarget` 处理 `INDEX:` 前缀的直接索引查询，`handleClassAsTarget` 从 WHERE 条件里找可用索引候选，`calculateShardingStrategy` 把分布式分片的路由算进计划。`FetchFromIndexStep` 则是索引读取的执行端：它持有索引名、`OIndexStream` 游标，在 `internalStart` 中打开流并迭代，结束时 `updateIndexStats` 更新统计；`canBeCached` 决定该步骤是否允许计划缓存复用。

`OExecutionPlanCache` 是计划层的失效中心。它提供 `get`/`put`/`getInternal`/`putInternal` 与 `onSchemaUpdate`、`onIndexManagerUpdate`、`onFunctionLibraryUpdate`、`onSequenceLibraryUpdate`、`onStorageConfigurationUpdate` 五类钩子，并用 `getLastInvalidation` 记录最后一次失效时间。只要 schema 或索引发生变化，所有旧计划都被作废。

## 怎么实现的

`init` 里能看到若干真实改写：`translateDistinct(info.projection)` 把 DISTINCT 先翻译成聚合，`translateLucene(info.whereClause)` 把全文条件改写为 Lucene 专用算子；`info.projection.setDistinct(false)` 把 DISTINCT 标志从投影里摘掉交给后续步骤处理。超时也有兜底：若语句没有显式 timeout 且 `commandTimeout()` 大于 0，就 `new OTimeout(-1)` 并写入配置值。

`createExecutionPlan` 在 `info.expand && info.distinct` 时直接抛 `OCommandExecutionException`，提示「Cannot execute a statement with DISTINCT expand(), please use a subquery」——这类显式拒绝说明规划器会主动拦截无法正确翻译的组合，而不是生成错误计划。

`FetchFromIndexStep` 的关键字段是 `indexName` 与 `OIndexStream`。`getIndexName` 暴露索引名，`prettyPrint` 让执行计划可读，`serializeToResult`/`deserialize` 支持计划跨请求传递，`canBeCached` 控制是否能进 `OExecutionPlanCache`。`updateIndexStats` 在迭代完成后把命中数写回索引统计，这让索引选择具备运行时反馈。

计划缓存的失效钩子对应数据库元数据变更：建索引、改 schema、注册函数、改序列、改存储配置都会让旧计划不再安全。`getLastInvalidation` 给上层一个单调时间戳，用来判断缓存是否过期，而无需遍历所有计划。

## 关键取舍

**源码事实：** `OSelectExecutionPlanner.createExecutionPlan` 依次调用 `init`、`optimizeQuery`、`handleHardwiredOptimizations`、`handleGlobalLet`、`calculateShardingStrategy`、`handleFetchFromTarger`；`init` 先 copy projection/where/groupBy/orderBy 到 `QueryPlanningInfo` 并做 `translateDistinct`/`translateLucene` 改写；`createExecutionPlan` 对 `expand && distinct` 直接抛异常。`FetchFromIndexStep` 有 `getIndexName`、`updateIndexStats`、`canBeCached`；`OExecutionPlanCache` 有五类 on*Update 失效钩子。

**架构推论：** 先 copy 再改写让规划器可以大胆做转换而不污染语法树，同一个 `OStatement` 能在不同上下文里生成不同计划。

**架构推论：** 阶段式 handle 流水线把「选择扫描源」与「加过滤/排序/投影」解耦，新增一种扫描源只需加一个 handle 方法。

**架构推论：** 五类失效钩子把计划正确性绑定到元数据版本，而不是依赖 TTL 猜测。

**而有一处主核明显更强：** 主核 `engine/db/` 的 query 层与 catalog 同源，能直接把 schema 版本纳入计划缓存键；OrientDB 的计划缓存靠显式 invalidate 钩子，若某类元数据变更漏掉钩子，就可能留下陈旧计划。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `core/src/main/java/com/orientechnologies/orient/core/sql/executor/OSelectExecutionPlanner.java` | `OSelectExecutionPlanner` | SELECT 规划器主类 |
| `core/src/main/java/com/orientechnologies/orient/core/sql/executor/OSelectExecutionPlanner.java` | `QueryPlanningInfo` / `optimizeQuery` | 可改写副本与优化阶段 |
| `core/src/main/java/com/orientechnologies/orient/core/sql/executor/OSelectExecutionPlanner.java` | `handleIndexAsTarget` / `handleClassAsTarget` / `handleFetchFromTarger` | 扫描来源选择 |
| `core/src/main/java/com/orientechnologies/orient/core/sql/executor/OSelectExecutionPlanner.java` | `OIndexCandidate` / `OClassIndexFinder` | 索引候选发现 |
| `core/src/main/java/com/orientechnologies/orient/core/sql/executor/OSelectExecutionPlanner.java` | `calculateShardingStrategy` | 分布式分片路由 |
| `core/src/main/java/com/orientechnologies/orient/core/sql/executor/FetchFromIndexStep.java` | `FetchFromIndexStep` | 索引读取执行步骤 |
| `core/src/main/java/com/orientechnologies/orient/core/sql/executor/FetchFromIndexStep.java` | `internalStart` / `updateIndexStats` / `canBeCached` | 迭代、统计与缓存开关 |
| `core/src/main/java/com/orientechnologies/orient/core/sql/parser/OExecutionPlanCache.java` | `OExecutionPlanCache` | 计划缓存与失效中心 |
| `core/src/main/java/com/orientechnologies/orient/core/sql/parser/OExecutionPlanCache.java` | `onSchemaUpdate` / `onIndexManagerUpdate` | 元数据变更失效钩子 |

## 参考

- [OrientDB 查询执行计划文档](https://orientdb.com/docs/3.2/sql/Execution-Plans)
- [OrientDB SELECT 文档](https://orientdb.com/docs/3.2/sql/SQL-SELECT)
- [PostgreSQL EXPLAIN 文档](https://www.postgresql.org/docs/current/sql-explain.html)
- [SQLite 查询规划器文档](https://www.sqlite.org/queryplanner.html)

## 与主核 / AI 的关系

对照主核 `engine/db/` 的 query/catalog 分层，本机制给出五条 agent 工程启示。

**其一，先复制再改写。** `QueryPlanningInfo` 是 statement 的可写副本，规划器可以安全做 `translateDistinct`/`translateLucene`；agent 的规划器也不应直接改原始用户请求对象。

**其二，阶段式装配优于大函数。** 每个 handle 方法只负责一种扫描来源或一种步骤叠加，新增能力就是新增方法；agent 的工具编排同样适合分阶段拼装。

**其三，主动拦截无解组合。** `expand && distinct` 直接抛异常而不是生成错误计划；agent 遇到不可满足的约束组合也应尽早拒绝。

**其四，计划缓存要有元数据失效钩子。** 五类 on*Update 把 plan 与 schema/index/function/sequence/config 绑定；agent 缓存工具选择策略时同样要绑定能力注册表的版本。

**其五，运行时统计喂回选择。** `updateIndexStats` 让索引命中被记录；agent 的工具选择策略也应记录成功率并反馈给路由器。

**而有一处主核明显更强：** 主核把 catalog 版本直接纳入计划键，失效是结构性的；OrientDB 依赖显式钩子，漏一个钩子就可能执行陈旧计划——agent 系统应优先用不可变版本号而非事件通知来保证缓存正确性。

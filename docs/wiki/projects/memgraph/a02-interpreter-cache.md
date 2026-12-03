---
project: memgraph
feature: interpreter-cache
title: 查询解释器与双层缓存
page_type: feature
schema_version: 1
refs:
  - path: src/query/cypher_query_interpreter.hpp
    symbols: [ParseQuery, AstCache, PlanCache_t, PlanWrapper, LogicalPlanResult]
  - path: src/query/interpreter.hpp
    symbols: [Interpreter, InterpreterContext, QueryAllocator, PreparedQuery]
---
## 一句话职责

把「文本 → 语法树 → AST → 逻辑计划 → 执行」串成一条带两层 LRU 缓存的流水线，并用 `Interpreter` 持有每个会话的事务、数据库选择与内存跟踪上下文。

## 机制是什么

`src/query/cypher_query_interpreter.hpp` 里有两层缓存。第一层是 `AstCache`，定义为 `utils::Synchronized<utils::LRUCache<frontend::HashedString, std::shared_ptr<const CachedQuery>>, utils::RWSpinLock>`；第二层是 `PlanCache_t`，定义为 `utils::LRUCache<frontend::HashedString, std::shared_ptr<query::PlanWrapper>>`，再用 `PlanCacheLRU` 包上读写自旋锁。注释明确了两个关键设计：缓存键是文本而不是哈希，这样哈希碰撞不会返回别的查询的 AST；条目用 `shared_ptr`，因此 LRU 淘汰不会在克隆过程中释放 AST。

`CachedQuery` 保存 `AstStorage`、`Query *`、所需权限列表、两个布尔标志（`is_cypher_read`、`using_schema_assert`）以及模块代号。值得注意的是 `module_generation`：查询模块重载后代号会变，旧缓存条目通过比对代号失效。`PlanWrapper` 也带 `module_generation`，并额外缓存 `required_indices_`——注释说它是「a pure function of the plan」，构造时算一次，之后每次准备就绪检查直接复用。

`ParseQuery` 是这条流水线的入口，接收查询串、用户参数、缓存、查询配置、数据库 UUID 与服务器参数，产出 `ParsedQuery`。`ParsedQuery` 同时保留原文、`StrippedQuery`、`AstStorage`、`Query *`、权限、以及最终 `Parameters`，等于把后续阶段需要的全部上下文打成一个包。`MakeLogicalPlan` 则接受 AST、参数、`DbAccessor`、预定义标识符和 `plan::v2::QueryPlannerContext`，返回 `LogicalPlanResult`，其中 `is_cacheable` 决定这条计划能否进 LRU。

## 怎么实现的

`src/query/interpreter.hpp` 的 `Interpreter` 是会话级执行器：构造函数接收 `InterpreterContext *` 与可选的 `memgraph::dbms::DatabaseAccess`。`InterpreterContext` 持有 `dbms_handler` 与全局解释器集合，负责 `TerminateAllTransactions` / `TerminateSessions` 之类的跨会话操作；`Interpreter` 自己则维护 `current_transaction_`、`current_db_`、`cached_fga_` 等状态。实现文件 `src/query/interpreter.cpp` 里的 `Interpreter::BeginTransaction`、`CommitTransaction`、`RollbackTransaction`、`Parse`、`Route`、`SetCurrentDB` 展示了「解析与事务分离」的调用顺序。

`QueryAllocator` 把 `utils::MemoryTracker *` 接到 `tracked_memory_` 与上游 `upstream_`，让每条查询的内存消耗能挂到数据库级别 tracker 上。头文件里有一段重要注释：Bolt 工作池保证同一会话不会并发跑两条消息，因此独占线程里的读可以被序列化；涉及 `use DB` 的元数据时要检查显式数据库选择是否真的被查询需要。这段注释把协议层的并发假设写进了执行层契约。

缓存淘汰策略是 LRU，两个缓存由 `RWSpinLock` 保护；`PlanWrapper` 里 `required_indices()` 返回 `storage::IndicesCollection const &`，让「索引是否就绪」的检查不重复扫描计划。整条路径的设计意图很清楚：解析与计划的成本只付一次，后续相同文本直接复用 AST 与计划，但权限、参数与模块代号仍然每次校验。

## 关键取舍

**源码事实：** `AstCache` 用 `HashedString` 作为键，而 `HashedString` 的相等比较是 `std::tie(hash_, str_)`——即使哈希相同也要比字符串；`CachedQuery` 与 `PlanWrapper` 都记录 `module_generation`。

**架构推论：**

- 用文本兜底哈希碰撞，牺牲少量比较成本换正确性，对安全敏感的查询缓存是合理取舍。
- `shared_ptr` 条目让淘汰与并发克隆安全共存，避免「缓存命中但 AST 正在被析构」的竞态。
- 把 `required_indices` 预先从计划里抽出来，把「每次检查扫树」改成「构造时算一次」。
- 模块代号进入缓存键语义，使热重载后旧计划自然失效，不必主动清空整个缓存。
- 会话级 `Interpreter` 与全局 `InterpreterContext` 分工，使事务状态与跨会话管理互不污染。

**而有一处主核明显更强：** `engine/db/` 的 `spi` 层把 prepared statement 与 catalog 版本绑定，任何 DDL 都通过显式 version 而非分散的 generation 字段失效；Memgraph 的 `module_generation` 只覆盖查询模块，schema 变更对 AST/计划缓存的影响要靠调用方另行处理，主核在「一处版本号失效所有派生缓存」上更统一。

## 源码落点

- `src/query/cypher_query_interpreter.hpp`：`ParseQuery`、`AstCache`、`PlanCache_t`、`PlanWrapper`、`LogicalPlanResult` 及两段缓存设计注释。
- `src/query/interpreter.hpp` / `.cpp`：`Interpreter`、`InterpreterContext`、`QueryAllocator`、`PreparedQuery` 与事务/数据库选择方法。
- `src/query/frontend/stripped.hpp`：`StrippedQuery` 与 `HashedString`，解释为何缓存键同时含哈希和原文。
- `src/query/plan/operator.hpp`：算子树节点类（`ScanAllByLabel`、`Expand`、`Aggregate` 等），是计划的执行形态。

## 参考

- [Memgraph 查询执行文档](https://memgraph.com/docs/querying)
- [SQLite prepared statement 文档](https://www.sqlite.org/c3ref/prepare.html)

## 与主核 / AI 的关系

1. **缓存键必须比哈希更宽**：agent 设计任何 KV 缓存时，`HashedString` 的 `tie(hash_, str_)` 提醒我们哈希碰撞在现实系统中必须兜底。
2. **派生数据构造时算一次**：`PlanWrapper::required_indices()` 示范把纯函数结果固化到对象里，agent 应避免每次请求重复推导同一结果。
3. **代际编号优于暴力清空**：模块代号变化自然淘汰旧计划；主核的 catalog 版本也是同类思路，agent 做热重载应优先引入 generation 字段。
4. **会话状态与全局状态分层**：`Interpreter` / `InterpreterContext` 的划分可直接套用到 agent 的「会话记忆 vs 全局配置」。
5. **内存跟踪挂到查询**：`QueryAllocator` 让每条查询的内存成本可归因；agent 跑长任务时也应把 token/内存预算绑定到任务而非进程，便于限额与取消。

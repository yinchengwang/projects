---
project: questdb
feature: pgwire-http-protocol
title: pgwire 与 HTTP 协议接入
page_type: feature
schema_version: 1
refs:
  - path: core/src/main/java/io/questdb/cutlass/pgwire/PGConnectionContext.java
    symbols: [PGConnectionContext, PGPipelineEntry, tasCache, namedPortals]
  - path: core/src/main/java/io/questdb/cutlass/pgwire/PGPipelineEntry.java
    symbols: [PGPipelineEntry, outCursor]
  - path: core/src/main/java/io/questdb/cutlass/pgwire/PGServer.java
    symbols: [PGServer, PGConnectionContextFactory, dispatchers]
  - path: core/src/main/java/io/questdb/cutlass/http/HttpConnectionContext.java
    symbols: [HttpConnectionContext, handleClientOperation]
  - path: core/src/main/java/io/questdb/cutlass/http/HttpServer.java
    symbols: [HttpServer, selectCache]
  - path: core/src/main/java/io/questdb/cutlass/http/processors/JsonQueryProcessor.java
    symbols: [JsonQueryProcessor, execute0, queryExecutors]
---
## 一句话职责

`cutlass` 是 QuestDB 的网络层，两套主协议并列：pgwire（PostgreSQL 线协议，`PGServer` + `PGConnectionContext` + `PGPipelineEntry`）与 HTTP/JSON（`HttpServer` + `HttpConnectionContext` + `JsonQueryProcessor`）。共同点是**都要把「网络上的 SQL 文本」接到同一个执行层（`SqlCompiler` + `RecordCursor`），并把结果游标写回 socket**；不同点是 pgwire 要严格实现 Postgres 的 Parse/Bind/Execute 流水线与二进制编码，HTTP 只需解析 query string 并把 JSON 流式写出。它不解析 SQL，也不碰存储层。它回答的问题是：**「一个字节流怎么变成一次编译、一次游标读取、一帧帧写回」。**

## 机制是什么

**pgwire 的状态机以「管道条目」为单位，而不是以「连接」为单位。** `PGConnectionContext` 持有三样关键状态：`pipeline: ArrayDeque<PGPipelineEntry>`（当前在飞的条目）、`namedStatements` 与 `namedPortals`（两个 `Utf8SequenceObjHashMap<PGPipelineEntry>`，按名字索引）、以及 `entryPool: ObjectStackPool<PGPipelineEntry>`。也就是说 **Parse 一次就产出一个 `PGPipelineEntry`，后续的 Bind/Execute 都在这个条目上继续**，命名语句与命名 portal 只是把这个条目挂进哈希表。

**编译结果被缓存成 `TypesAndSelect`。** `PGConnectionContext` 里 `tasCache: AssociativeCache<TypesAndSelect>` 与 `taiCache: SimpleAssociativeCache<TypesAndInsert>` 并列，`taiPool: WeakSelfReturningObjectPool<TypesAndInsert>`。`TypesAndSelect` 携带「SQL 类型 + 结果列类型 + 工厂」，于是**同一条 SQL 文本的第二次执行不用重新编译**。这个缓存在 `PGServer` 构造时按 `configuration.isSelectCacheEnabled()` 决定用真的 `ConcurrentAssociativeCache` 还是 `NO_OP_CACHE`。

**PG 消息类型是字符常量。** `MESSAGE_TYPE_PARSE_COMPLETE = '1'`、`MESSAGE_TYPE_BIND_COMPLETE = '2'`、`MESSAGE_TYPE_CLOSE_COMPLETE = '3'`、`MESSAGE_TYPE_COMMAND_COMPLETE = 'C'`、`MESSAGE_TYPE_DATA_ROW = 'D'`、`MESSAGE_TYPE_ERROR_RESPONSE = 'E'`、`MESSAGE_TYPE_EMPTY_QUERY = 'I'`、`MESSAGE_TYPE_NO_DATA = 'n'`、`MESSAGE_TYPE_PARAMETER_DESCRIPTION = 't'`；另有 `IN_TRANSACTION = 1` 与 `INT_NULL_X = Numbers.bswap(-1)` 这种「直接是线上字节序」的常量。`INT_BYTES_X = Numbers.bswap(Integer.BYTES)` 说明写缓冲时连长度前缀的字节序都在常量里预先算好。

**条目自己的状态机在 `PGPipelineEntry` 里。** `stateSync` 的取值包括 `SYNC_COMPUTE_CURSOR_SIZE`、`SYNC_DATA`、`SYNC_DATA_EXHAUSTED`、`SYNC_DATA_SUSPENDED`、`SYNC_DONE`，`stateExec` 记录「是否已执行」，`sqlType` 是 `CompiledQuery.SELECT` / `INSERT` / `INSERT_AS_SELECT` / `EXPLAIN` / `PSEUDO_SELECT` 等。**关键在于出数据也要能被打断再续上**：`outCursor` 的注释写「This is a long response (data set) and because of this we are entering the interruptible state machine here. In that, this call may end up in an exception and the code will have to be re-entered at some point」。

**HTTP 侧是「一个连接上下文的 operation 分派」。** `HttpConnectionContext.handleClientOperation(int operation, HttpRequestProcessorSelector selector, RescheduleContext rescheduleContext)` 就是一个 switch：`IOOperation.READ → handleClientRecv`、`WRITE → handleClientSend`、`HEARTBEAT → registerDispatcherHeartBeat`、其他 → `registerDispatcherDisconnect(DISCONNECT_REASON_UNKNOWN_OPERATION)`；返回 true 时再 `serveNextRequests(...)` 处理流水线里下一个请求。

**处理器（processor）是按请求动态选的，不是固定的。** `currentHandlerId` 初值是 `HttpRequestProcessorSelector.REJECT_PROCESSOR_ID`——**在没选定处理器之前，连接处于「拒绝模式」**，这防止了未认证或未知路径的请求被任意处理。

**`JsonQueryProcessor` 把「执行结果」再按类型分派一次。** 它有 `queryExecutors` 这张函数表：`CompiledQuery.SELECT → executeNewSelect`、`INSERT → executeInsert`、`ALTER → executeAlterTable`、`DROP → executeDdl`、`PSEUDO_SELECT → executePseudoSelect`、`CompiledQuery.EMPTY → sendEmptyQueryNotice`。`execute0(JsonQueryProcessorState state)` 从 state 里取 `getOperationFuture()` 与 `getHttpConnectionContext()`，然后 `state.startExecutionTimer()`——**异步操作的 future 是 HTTP 侧的一等公民**。

## 怎么实现的

**pgwire 的命名对象有两个容量上限。** `namedStatements` 与 `namedPortals` 都用 `configuration.getNamedStatementCacheCapacity()` 初始化，另有 `namedStatementLimit = configuration.getNamedStatementLimit()` 与之配合，超限时的清理走 `freePipelineEntriesFrom(namedStatements, true)` 与 `preparedStatementDeallocator`（`this::deallocateNamedStatement`）。也就是说**这是 LRU 式的资源回收**，不是无界缓存。

**条目可以「已准备但未执行」，也可以「已关闭」。** `lookupPipelineEntryForNamedStatement` 里对 `pe.isStateExec() || pe.isStateClosed()` 有明确分支，关掉的条目会回一条「statement or portal does not exist [name=...]」的错误——这条错误文本是 Postgres 客户端能识别的报错形态。

**执行路径分「编译」与「执行」两段，且都从缓存取。** `preCompile` / `postCompile` 两个方法名点出了阶段边界；`PGPipelineEntry` 里 `engine.execute(sqlText, sqlExecutionContext)` 出现在「路由拒绝的类型」分支（注释点名 TRUNCATE、RENAME_TABLE 等），而 `future = operation.execute(sqlExecutionContext, tempSequence)` 是异步操作那条路。**同步 DDL 与异步操作在条目内共存**，靠 `sqlType` 与是否有 `OperationFuture` 区分。

**出数据时记录三个执行上下文组件。** `outCursor(sqlExecutionContext, utf8Sink, columnCount)` 一开头就 `setCancelledFlag(queryCancellation)`、`setMemoryTracker(queryMemoryTracker)`、`setExecutionResources(queryExecutionResources)`，并在 breaker 未设计时器时 `resetTimer()`。原因是**一次游标读取可能跨多次网络写**，每次续传都要把这些「属于这条查询的上下文」重新装回线程。

**写回是按缓冲区指针推进的。** `outCursor` 里 `long recordStartAddress = utf8Sink.getSendBufferPtr()` 记录起点，配合 `utf8Sink.bookmark()`，一旦 socket 写不下就保留状态退出，下次从 bookmark 续写。这是「零拷贝直接写 socket 缓冲」的典型形态。

**HTTP 侧的重试约定被显式表达。** `HttpConnectionContext` 里 `retryRescheduleContext = _ -> { LOG.info()...; throw RetryOperationException.INSTANCE; }`，配套 `pendingRetry` 标志与 `clear()` 里的「reused context with retry pending」告警。也就是说**一个连接上下文被复用时若还挂着 pendingRetry，是必须记 error 的异常状态**。

**`JsonQueryProcessorState` 是每请求的状态载体。** `execute0` 从 state 拿 future、拿连接上下文、启动执行计时器；`sendEmptyQueryNotice` 是 `CompiledQuery.EMPTY` 的处理函数。**HTTP 不需要 pgwire 那种「编译缓存 + 命名语句」，但同样需要一台「按结果类型分派」的表。**

## 关键取舍

**源码事实：** `PGConnectionContext` 用 `ArrayDeque<PGPipelineEntry>` 承载在飞条目、用两个 `Utf8SequenceObjHashMap` 承载命名语句/portal、用 `ObjectStackPool` 复用条目对象；`tasCache` 是编译结果缓存且可被 `isSelectCacheEnabled()` 关掉；`PGPipelineEntry` 有 `SYNC_COMPUTE_CURSOR_SIZE` / `SYNC_DATA` / `SYNC_DATA_EXHAUSTED` / `SYNC_DATA_SUSPENDED` / `SYNC_DONE` 五个同步状态；`HttpConnectionContext.handleClientOperation` 是四分支 switch 且默认分支走 `DISCONNECT_REASON_UNKNOWN_OPERATION`；`currentHandlerId` 初值是 `REJECT_PROCESSOR_ID`。

**架构推论：**
- **「条目」而不是「连接」作为状态单位，是流水线协议的必要抽象。** Postgres 客户端可以一次发 Parse+Bind+Execute+Sync 四条消息，条目让这四条各自有状态而不互相污染；命名语句/portal 则把它变成可复用的资源。
- **编译缓存按「SQL 文本 → 类型 + 工厂」建，是最省的一层缓存。** 它避免了重复解析与优化，同时因为携带了列类型，Bind 阶段的参数校验也能复用。关掉这个缓存的开关（`isSelectCacheEnabled`）是为了让「元数据变了但 SQL 没变」的场景能立刻生效。
- **「可中断的游标输出」是这套设计里最难的部分。** 一个 `SYNC_DATA_SUSPENDED` 状态意味着写了一半的 `DataRow` 必须能跨多次事件循环继续——所以才有 `bookmark`、`recordStartAddress` 与「三个执行上下文组件重新装回」。
- **HTTP 侧用「请求处理器」而不是「连接状态机」。** 这让 HTTP 能承载完全不同的入口（JSON 查询、导入、Web 控制台、Prometheus 抓取）而不互相耦合；代价是每个处理器自己管状态，重试语义要靠 `RetryOperationException` 这种异常来统一。
- **默认处理器是「拒绝」而不是「放行」。** 这是一个安全默认：任何没被显式路由的请求都进不了一个已知处理器。

**而有一处主核明显更强：** 主核 `engine/db/src/spi/` 与 `db_stmt.c` 走的是**显式语句句柄 + 参数绑定**：`db_stmt_prepare` / `db_stmt_bind` / `db_stmt_step` 是明确的三段 API，语句的生命周期由句柄管理，参数绑定是显式的类型化操作（`storage/value.c` 定义值表示）。QuestDB 的 pgwire 把「编译」与「绑定」压进了 `PGPipelineEntry` 的状态机里，外部无法看到独立的「已准备语句」抽象——**同一个概念在协议层是状态，在主核是对象**。主核还有 `common/latch.c` 与 `common/rwlock.c` 保证并发安全，而 QuestDB 的网络层靠「一个连接同时只被一个 worker 处理」这一约定（`HttpRequestProcessor` 的 javadoc 明确写了这条），并发正确性依赖调度而非锁。此外主核的 `repl_*.c` 系列给每种模态都提供了复制协议，QuestDB 的协议层只服务 SQL，没有模态区分。

## 源码落点

- `core/src/main/java/io/questdb/cutlass/pgwire/PGConnectionContext.java` —— `pipeline` / `namedStatements` / `namedPortals` / `entryPool` 四个字段、`namedStatementLimit` 与 `getNamedStatementCacheCapacity()`、`deallocateNamedStatement` / `freePipelineEntriesFrom` / `lookupPipelineEntryForNamedStatement`、`preCompile` / `postCompile`、`processBind`、`msgExecute`、`MESSAGE_TYPE_*` 九个字符常量、`INT_BYTES_X` / `INT_NULL_X` / `IN_TRANSACTION`、`tasCache` / `taiCache` / `taiPool`。
- `core/src/main/java/io/questdb/cutlass/pgwire/PGPipelineEntry.java` —— `stateSync` 的 `SYNC_PARSE` / `SYNC_BIND` / `SYNC_DESCRIBE` / `SYNC_COMPUTE_CURSOR_SIZE` / `SYNC_DATA` / `SYNC_DATA_EXHAUSTED` / `SYNC_DATA_SUSPENDED` / `SYNC_DONE`、`outCursor` 的可中断注释与「三组件重新装回」、`engine.execute(sqlText, sqlExecutionContext)` 的同步 DDL 分支、`operation.execute(sqlExecutionContext, tempSequence)` 的异步分支。
- `core/src/main/java/io/questdb/cutlass/pgwire/PGServer.java` —— `dispatchers`、`typesAndSelectCache`、`isSelectCacheEnabled()` 时建 `ConcurrentAssociativeCache` 否则 `NO_OP_CACHE`、`PGConnectionContextFactory` 的组装、`PGCircuitBreakerRegistry` 与 `WorkerPool sharedPoolNetwork`。
- `core/src/main/java/io/questdb/cutlass/http/HttpConnectionContext.java` —— `handleClientOperation` 的四分支 switch 与 `serveNextRequests`、`currentHandlerId` 初值 `REJECT_PROCESSOR_ID`、`retryRescheduleContext` 与 `pendingRetry`、`clear()` 里的资源释放与「reused context with retry pending」告警、`multipartParserState`。
- `core/src/main/java/io/questdb/cutlass/http/HttpServer.java` —— `dispatchers: ObjList<IODispatcher<HttpConnectionContext>>`、`selectCache`、`selectorFactory`、`waitProcessors`。
- `core/src/main/java/io/questdb/cutlass/http/HttpRequestProcessor.java` —— javadoc 里「每个 worker 线程有自己的处理器实例、同一时刻只有一个 worker 处理给定连接、但一个请求可由多个 worker 依次服务」这条并发约定。
- `core/src/main/java/io/questdb/cutlass/http/processors/JsonQueryProcessor.java` —— `queryExecutors` 函数表（`CompiledQuery.EMPTY` / `SELECT` / `INSERT` / `ALTER` / `DROP` / `PSEUDO_SELECT` 各自的 handler）、`execute0` 取 `getOperationFuture()` 与 `getHttpConnectionContext()`、`state.startExecutionTimer()`。

## 参考

- [QuestDB 官方文档：PostgreSQL 线协议与连接](https://questdb.com/docs/connect/pgwire/)
- [GitHub：questdb/questdb](https://github.com/questdb/questdb)
- [QuestDB 官方文档：HTTP REST API](https://questdb.com/docs/reference/api/rest/)
- [PostgreSQL 前端/后端协议规范](https://www.postgresql.org/docs/current/protocol.html)

## 与主核 / AI 的关系

主核把「已准备语句」做成独立对象，QuestDB 把它做成协议层状态机的一部分。这个对照给 agent 五条工程启示：

1. **状态单位的选择决定协议实现的可维护性。** QuestDB 用 `PGPipelineEntry` 作为「一次 Parse 的生命周期」，于是命名语句/portal 只需把条目挂进哈希表；主核用 `db_stmt` 句柄，更适合「一次 prepare 多次 execute」。做 agent 侧协议扩展时，先决定状态挂在「连接」还是「请求/语句」上——挂错层级会导致要么无法流水线，要么资源无法回收。
2. **编译缓存要带上「结果类型」而不只是「执行计划」。** `TypesAndSelect` 同时携带 SQL 类型与结果列类型，于是 Bind 阶段能复用校验。主核若加语句缓存，同样应把「结果元数据」一起缓存，否则每次都要重新推导列类型。
3. **长响应必须能被打断并续写，且续写要重新装载上下文。** `outCursor` 里的 `setCancelledFlag` / `setMemoryTracker` / `setExecutionResources` 三项是「这条查询的上下文」——它们在每次续传时重装，因为线程可能换了。任何「一次请求跨多次事件循环」的服务端都需要这套「上下文重装」模式。
4. **默认拒绝比默认放行安全。** `currentHandlerId` 初值是 `REJECT_PROCESSOR_ID`，路由没命中就拒绝。主核的 `spi/registry.c` 若做能力分发，同样应当以「未注册即拒绝」为默认。
5. **并发约定要么写进锁，要么写进注释并被调度保证。** `HttpRequestProcessor` 的 javadoc 明确「同一时刻只有一个 worker 处理给定连接」，这是用调度保证互斥；主核 `common/latch.c` 是用锁保证。两种都可以，但**必须有一处权威说明**，否则新加的路径会同时假设两种都不需要。

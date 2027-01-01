---
project: postgres
feature: utility-command-execution
page_type: feature
schema_version: 2
refs:
  - path: src/backend/tcop/utility.c
    symbols: [ProcessUtility, standard_ProcessUtility]
  - path: src/backend/tcop/pquery.c
    symbols: [PortalRun, CreateQueryDesc]
---

# utility 命令执行

<figure class="wiki-viz" data-viz="postgres-j03-utility-command-execution" data-kind="flow-chart" data-title="utility 命令执行"></figure>

## 一句话职责


utility 命令执行负责把“不是普通 SELECT/DML”的 SQL 语句（事务控制、DDL、维护命令、SET 等）在正确的上下文与事务边界里分派到具体实现，并让 portal 层既能跑执行器查询也能跑这类命令。

讲 utility 命令的执行路径：ProcessUtility 的薄分派与 hook、standard_ProcessUtility 的直接处理/ProcessUtilitySlow 划分与只读/并行/恢复检查、event trigger 接入、以及 PortalRun 与事务边界处理。

## 先讲个场景


SQL 里并不是每条语句都要经过「规划器 → 计划树 → 执行器」这条路的。`CREATE TABLE`、`SET search_path`、`BEGIN`、`COPY`、`VACUUM`、`PREPARE`、`LISTEN` 这些通常被称为 **utility 语句**（工具类命令）：它们由 `tcop` 里的 `ProcessUtility` 直接分派到各自的实现函数（`DefineRelation`、`BeginTransactionBlock`、`DoCopy`……），而不会变成计划节点交给执行器去跑。在解析/分析之后，它们得到的 `PlannedStmt` 有着 `commandType = CMD_UTILITY`，并挂着一个 `utilityStmt` 子节点 —— 这个节点里才是具体是哪种语句。

本页讲的是这条分派链与它周边的边界机制：`ProcessUtility`（薄分派 + `ProcessUtility_hook` 挂点）如何转到 `standard_ProcessUtility`，后者怎样把「不需要 event trigger 的语句」自己处理掉、把「有 event trigger 支持的语句」交给 `ProcessUtilitySlow`，以及它如何做只读事务/并行/恢复的检查。还有两件事需要说清楚：utility 语句执行时的事务边界（会话层 `exec_simple_query` 的 `start_xact_command`/`finish_xact_command`，以及 portal 层 `PortalRun` 对全局指针的替换与对「内部会开启/提交事务的 utility（如 VACUUM）」的特别处理）。各 DDL 命令具体怎么做（对象 DDL 页）、COPY 的读写循环、执行器内部的计划执行，都不在本页。

## 数据结构长什么样



### utility 的 `PlannedStmt` 与 `QueryCompletion`

utility 语句经过分析后产生的 `PlannedStmt` 有 `commandType = CMD_UTILITY`、`utilityStmt`（一个 `Node *`，其 `nodeTag` 指明是哪种语句，例如 `T_CreateStmt`、`T_SetVariableStmt`、`T_TransactionStmt`、`T_CopyStmt`、`T_VariableShowStmt`…）、以及 `stmt_location`/`stmt_len`（当前语句在原始 `queryString` 中的起始字节位置与长度，用于从一整串 SQL 里定位这一条）、`queryId`、等。`QueryCompletion` 是一个小结构，用来回填「命令标签」（如 `"CREATE TABLE"`）与「受影响行数」等，最终变成发给客户端的 `CommandComplete`。

### `ProcessUtilityContext` 与 `Portal`／`QueryEnvironment`

`ProcessUtility` 的调用上下文是一个枚举 `ProcessUtilityContext`：`PROCESS_UTILITY_TOPLEVEL`（顶层语句）、`PROCESS_UTILITY_QUERY`（在查询里？）、`PROCESS_UTILITY_SUBCOMMAND`（子命令，如 `CREATE SCHEMA` 内嵌的语句）、`PROCESS_UTILITY_QUERY_NONATOMIC` 等，用来判断 `isTopLevel` 与 `isAtomicContext`。`ParamListInfo` 携带参数（扩展协议绑定的参数值），`QueryEnvironment` 携带查询环境（临时表、参数等）。在 portal 执行路径上，`Portal` 结构里记录了该命令的 `PlannedStmt`、`portal->strategy`（`PORTAL_ONE_SELECT`、`PORTAL_MULTI_QUERY`、`PORTAL_ONE_RETURNING`、`PORTAL_UTIL_SELECT`、`PORTAL_ONE_MOD_WITH` 等）、目标接收器、结果 tuplestore、以及 `portal->portalContext`（一个内存上下文）。`PortalRun` 在执行前会把 `ActivePortal`、`CurrentResourceOwner`、`PortalContext`、`CurrentMemoryContext` 这些全局变量替换成当前 portal 对应的值。

### 只读属性标志：`ClassifyUtilityCommandAsReadOnly` 的位

这个函数返回一个位掩码，用来回答「这条 utility 语句在只读事务里能不能执行」「在并行 worker 里能不能执行」「在恢复（recovery）期间能不能执行」这些问题。常见的常量有 `COMMAND_IS_STRICTLY_READ_ONLY`（严格只读，如 `SELECT` 之类的读取）、`COMMAND_OK_IN_READ_ONLY_TXN`（在只读事务中允许，如纯读取的语句）、`COMMAND_OK_IN_PARALLEL_MODE`（并行 worker 中允许）、`COMMAND_OK_IN_RECOVERY`（恢复期间允许，如某些只读或安全操作）。`standard_ProcessUtility` 的检查逻辑是：只要不是「严格只读」，且当前处于 `XactReadOnly`、并行模式、或 recovery 之一，就按位检查对应标志，不满足就调用相应的 `PreventCommand*` 函数抛错。这让各条命令不用各自重复这些检查。

### `Portal` 的几个关键字段

`Portal` 是「一次已准备语句的执行实例」。对 utility 来说特别相关的字段包括：`portal->queryDesc`（如果是查询型 portal，它有 `QueryDesc`）、`portal->stmts`（一份 `PlannedStmt` 列表 —— 多查询 portal 里就是多个语句）、`portal->strategy`（执行策略：`PORTAL_ONE_SELECT`、`PORTAL_ONE_RETURNING`、`PORTAL_ONE_MOD_WITH`、`PORTAL_UTIL_SELECT`、`PORTAL_MULTI_QUERY`）、`portal->portalContext`（portal 自己的内存上下文，portal 销毁时删除）、`portal->resowner`（资源所有者，portal 结束时释放其资源）、`portal->cleanup`（清理钩子）、`portal->status`（`PORTAL_NEW`/`PORTAL_DEFINED`/`PORTAL_READY`/`PORTAL_ACTIVE`/`PORTAL_DONE`/`PORTAL_FAILED`）、`portal->cursorOptions`（游标选项：是否可滚动、是否 WITH HOLD 等）、`portal->portalSnapshot`、`portal->holdStore`（WITH HOLD 游标保住结果用的 tuplestore）、`portal->atStart`/`atEnd`/`portalPos`（游标位置）等。`PortalRun` 在执行时切换全局的 `ActivePortal` 为它、并设置 `CurrentResourceOwner` 为 `portal->resowner` —— 这样 portal 执行期间分配的资源都归它所有。

### 保存/恢复全局指针的清单

`PortalRun` 在进入时会保存一批全局变量并在退出（正常或异常）时恢复：`ActivePortal`、`CurrentResourceOwner`、`PortalContext`、`CurrentMemoryContext`（以及其它执行相关的上下文）。之所以要保存恢复，是因为 portal 的执行可能是嵌套的（例如一个函数在查询里执行另一条 utility 语句，或触发器递归）。而其中 `CurrentResourceOwner` 与 `TopTransactionResourceOwner`/`TopTransactionContext` 的恢复有特殊处理：若被保存的指针恰好等于进入时的「顶层」对象，而它现在已经因为 utility（如 VACUUM）提交事务而被替换成了新的对象，恢复时就把指针改指向新的那个。

## 机制是什么



`ProcessUtility` 是一个薄分派层：所有 utility 语句的 `PlannedStmt` 都带着 `commandType = CMD_UTILITY` 和 `utilityStmt` 子节点，调用方（simple 协议的 `exec_simple_query` 或 extended 协议的 portal 执行）只负责把上下文信息（`ProcessUtilityContext`、参数、`QueryEnvironment`、输出 `DestReceiver`、`QueryCompletion`）传下来。该层唯一的结构性工作是提供 `ProcessUtility_hook` 挂点，让扩展能接管或包住整个分派，然后默认落到 `standard_ProcessUtility`。

`standard_ProcessUtility` 再做第二次划分：它能处理不需要 event trigger 基础设的语句（事务控制、游标、PREPARE/EXECUTE/DEALLOCATE、SET/RESET、COPY、LOCK、LISTEN/NOTIFY、CHECKPOINT 等），而把有 event trigger 支持的语句整体交给 `ProcessUtilitySlow`。这个划分不只是性能考虑：源码指出必须避免在处理 `START TRANSACTION` 时触发 event trigger 代码，因为刷新 event trigger cache 需要处于有效事务中。

事务边界的协调分两层实现：会话层（`exec_simple_query`）在每条语句前后 `start_xact_command`/`finish_xact_command` 并按语句类型决定是否提交；portal 层（`PortalRun`）则在 `PG_TRY` 里临时替换 `ActivePortal`、`CurrentResourceOwner`、`PortalContext`，并专门处理“utility 命令内部自己开关事务”（如 VACUUM/CLUSTER）会把 `TopTransactionResourceOwner` 换掉的情况。本页只讲这条分派与边界机制，不讲各 DDL 命令的实现（对象 DDL 页）、不讲 COPY 的具体读写循环、也不讲执行器内部的计划执行。

为什么 utility 要单独一个分派层，而不让执行器统一处理？因为这些语句绝大多数都没有「计划树」：`SET` 只是改个 GUC、`BEGIN` 只是改事务状态、`LISTEN` 只是登记一个频道、`CREATE TABLE` 是改一堆目录。把它们塞进计划节点的模型里既没有意义也妨碍各自的实现。所以 PostgreSQL 在「分析后、执行前」分了一条岔路：`PlannedStmt` 的 `commandType` 如果是 `CMD_UTILITY`，就走 `ProcessUtility`。这一层本身很薄 —— 它提供 hook、做参数检查、然后交给 `standard_ProcessUtility`。后者做两件事：一是**直接处理**那些不需要 event trigger 基础设施的语句（事务控制、游标、`PREPARE`、`SET`、`COPY`、`LOCK` 等），二是把有 event trigger 支持的语句交给 `ProcessUtilitySlow`。为什么要这样分？除了「没有 event trigger 的语句不必启动那套基础设施」，还有一个正确性上的原因：`START TRANSACTION` 之类的语句不能去触发 event trigger 的代码，因为 event trigger 的缓存刷新需要在有效事务中。

为什么 utility 要单独一个分派层，而不让执行器统一处理？因为这些语句绝大多数都没有「计划树」：`SET` 只是改个 GUC、`BEGIN` 只是改事务状态、`LISTEN` 只是登记一个频道、`CREATE TABLE` 是改一堆目录。把它们塞进计划节点的模型里既没有意义也妨碍各自的实现。所以 PostgreSQL 在「分析后、执行前」分了一条岔路：`PlannedStmt` 的 `commandType` 如果是 `CMD_UTILITY`，就走 `ProcessUtility`。这一层本身很薄 —— 它提供 hook、做参数检查、然后交给 `standard_ProcessUtility`。后者做两件事：一是**直接处理**那些不需要 event trigger 基础设施的语句（事务控制、游标、`PREPARE`、`SET`、`COPY`、`LOCK` 等），二是把有 event trigger 支持的语句交给 `ProcessUtilitySlow`。为什么要这样分？除了「没有 event trigger 的语句不必启动那套基础设施」，还有一个正确性上的原因：`START TRANSACTION` 之类的语句不能去触发 event trigger 的代码，因为 event trigger 的缓存刷新需要在有效事务中。

### 一个值得单独提的边界：`ProcessUtility` 的 `queryString`

源码特别提示：如果一条 `Query` 消息里写了多个以分号分隔的语句，调用者（如 `exec_simple_query`）会依次为每条语句调用 `ProcessUtility`，但传给它的 `queryString` 可能仍是**整串** SQL，而不是只有当前这一条。因此 `ProcessUtility` 的调用者要利用 `PlannedStmt` 的 `stmt_location` 与 `stmt_len` 来定位当前语句在字符串里的位置（有些实现正是这么做来报错或取当前语句文本）。而 `CREATE SCHEMA` 这类语句会在内部再递归调用 `ProcessUtility` 处理其子语句，这时传的 `queryString` 就是同一个字符串、上下文是 `PROCESS_UTILITY_SUBCOMMAND`。

## 怎么实现的


1. `ProcessUtility` 先断言 `pstmt` 是 `PlannedStmt`、`commandType` 为 `CMD_UTILITY`、`queryString` 非空、`qc` 尚未填充；有 `ProcessUtility_hook` 时交给它（插件通常自行回调 `standard_ProcessUtility`），否则直接调用。源码特别提示：一条含多个分号语句的查询串会让同一个 `queryString` 被多次传入，调用者要用 `pstmt->stmt_location`/`stmt_len` 定位当前子串；某些 utility 语句（如 `CREATE SCHEMA`）还会递归调用本函数处理子语句。
2. `standard_ProcessUtility` 先计算 `isTopLevel`（上下文为 `PROCESS_UTILITY_TOPLEVEL`）与 `isAtomicContext`（顶层或非原子查询之外，或已在事务块内）。`readOnlyTree` 为真时先 `copyObject(pstmt)`，防止 parse 变换破坏调用方持有的（可能来自 plancache 的）树。
3. 再用 `ClassifyUtilityCommandAsReadOnly` 得到只读属性标志，若非“严格只读”且当前 `XactReadOnly` 或处于并行模式，则按位检查：不满足 `COMMAND_OK_IN_READ_ONLY_TXN` 就 `PreventCommandIfReadOnly`；不满足 `COMMAND_OK_IN_PARALLEL_MODE` 就 `PreventCommandIfParallelMode`；不满足 `COMMAND_OK_IN_RECOVERY` 就 `PreventCommandDuringRecovery`。这样同一张标志表同时约束只读事务、并行 worker 与 recovery 三种禁止环境。
4. 建立 `ParseState`（`p_sourcetext` 设成 `queryString`、`p_queryEnv` 设成调用方环境）后按 `nodeTag(parsetree)` 大分派。事务控制分支直接调 `BeginTransactionBlock`/`EndTransactionBlock`/`RollbackTransactionBlock` 等，并处理 `COMMIT` 返回假时把“未成功提交”写进 `qc`；游标、`PREPARE`、`EXECUTE`、`DEALLOCATE`、`SET`/`RESET`、`COPY`、`LOCK` 等各自调用对应实现。
5. 一批语句（`CommentStmt`、`SecLabelStmt` 等）会按 `EventTriggerSupportsObjectType` 判断：支持 event trigger 就转 `ProcessUtilitySlow`，否则直接调简单实现。`T_WaitStmt` 走 `ExecWaitStmt` 并显式传入 `isTopLevel`。其余默认分支统一交给 `ProcessUtilitySlow`。
6. `standard_ProcessUtility` 结束时 `free_parsestate(pstate)` 并 `CommandCounterIncrement()`，使命令效果对后续步骤（如 `PreCommit_on_commit_actions`）可见；源码以 bug #15631 为例说明这一步的必要性。
7. `ProcessUtilitySlow` 只接收有 event trigger 支持的语句：`isCompleteQuery`（非 `PROCESS_UTILITY_SUBCOMMAND`）为真时 `EventTriggerBeginCompleteQuery()` 并在 `PG_TRY` 中先发 `EventTriggerDDLCommandStart(parsetree)`，退出时保证 `EventTriggerEndCompleteQuery()` 被调用。
8. 大分派内部按语句类型调用 DDL 主流程：`CreateSchemaCommand`、`DefineRelation`（`CREATE TABLE`/`CREATE FOREIGN TABLE`）、`TransformCreateStmt` 展开出的多语句逐条执行并在子语句之间 `CommandCounterIncrement`，`LIKE` 子句通过 `expandTableLikeClause` 插入更多子语句到 `stmts` 头部；无法直接处理的子语句用 `makeNode(PlannedStmt)` 包一层并递归 `ProcessUtility(..., PROCESS_UTILITY_SUBCOMMAND, ..., None_Receiver, NULL)`。
9. 每个成功执行的命令对象交给 `EventTriggerCollectSimpleCommand`（或由被调实现内部收集），以便 `EventTriggerDDLCommandEnd` 阶段拿到完整对象列表；`commandCollected` 用于标记已由被调函数自行收集、避免重复。注意递归子命令走 `canSetTag = false`。
10. portal 侧：`PortalRun` 先 `MarkPortalActive`，保存并替换 `ActivePortal`、`CurrentResourceOwner`、`PortalContext`、`CurrentMemoryContext` 等全局指针，`PG_TRY` 内按 `portal->strategy` 分派：`PORTAL_ONE_SELECT`/`PORTAL_ONE_RETURNING`/`PORTAL_ONE_MOD_WITH`/`PORTAL_UTIL_SELECT` 走 `FillPortalStore`（非 ONE_SELECT 时）再 `PortalRunSelect`；`PORTAL_MULTI_QUERY` 走 `PortalRunMulti` 并 `MarkPortalDone`。`PG_CATCH` 里 `MarkPortalFailed` 并恢复全局指针后重抛。
11. `PortalRun` 保存/恢复逻辑有两处特殊处理，源码明确点出原因：VACUUM、CLUSTER 这类 utility 命令会**内部启动并提交事务**，导致 `TopTransactionResourceOwner`/`TopTransactionContext` 被销毁并替换，所以恢复时必须比较“保存值是否等于当时的顶层对象”，相等就改指向新的 `TopTransactionResourceOwner`/`TopTransactionContext`。
12. `PortalRunMulti` 遍历 `portal->stmts`：可计划语句需要快照时首次 `GetTransactionSnapshot()` 并 `PushCopiedSnapshot`（若 `setHoldSnapshot` 则另注册一份存 `portal->holdSnapshot`，因为同一份不能既是活跃快照又是 hold 快照），后续语句只 `UpdateActiveSnapshotCommandId()`；`canSetTag` 为真用主 `dest` 与 `qc`，假则用 `altdest` 且不写 tag。utility 语句不在此设快照，交给 `PortalRunUtility` 按 `PlannedStmtRequiresSnapshot` 自行 `PushActiveSnapshotWithLevel` 并在返回后 `PopActiveSnapshot`（源码提示 VACUUM/WAIT FOR 可能把整个快照栈弹空，因此允许栈为空）。
13. `PortalRunUtility` 调 `ProcessUtility` 时把 `readOnlyTree` 设为 `(portal->cplan != NULL)`：树若在 plancache 里就不可修改；上下文取 `isTopLevel ? PROCESS_UTILITY_TOPLEVEL : PROCESS_UTILITY_QUERY`。
14. `FillPortalStore`/`PortalStart` 路径创建执行器描述符：`CreateQueryDesc` 用 `plannedstmt->commandType` 作 `operation`，把 plan、源文本、参数、`queryEnv`、输出目标和 instrument 选项装进 `QueryDesc`，并 `RegisterSnapshot` 主快照与 crosscheck 快照，同时把 `tupDesc`/`estate`/`planstate`/`query_instr` 置空、`already_executed = false`，等 `ExecutorStart` 填好；`FreeQueryDesc` 反注册两个快照并释放 extension state 与结构本身。

实现上去看几个关键点：**只读/并行/恢复的统一检查**：`ClassifyUtilityCommandAsReadOnly` 返回一组「这条命令能否在只读事务 / 并行模式 / 恢复中执行」的标志位；`standard_ProcessUtility` 根据这些标志与当前状态决定调用 `PreventCommandIfReadOnly` 等拒绝。一把标志表同时约束三种环境，避免在每个命令实现里各自写检查。**readOnlyTree 与 copyObject**：当调用方提供的计划树可能是 plancache 缓存的（不希望被 parse 变换修改）时，`readOnlyTree` 为真会先复制一份再处理。**递归与子命令**：`CREATE TABLE` 带 `LIKE`、`CREATE SCHEMA` 内嵌语句等会展开成多条；它们要么循环执行、要么递归调用 `ProcessUtility(..., PROCESS_UTILITY_SUBCOMMAND, ...)` 并传 `canSetTag = false`（不计入命令标签/行数）。**event trigger 的 begin/end**：`ProcessUtilitySlow` 对完整查询用 `EventTriggerBeginCompleteQuery`/`EventTriggerEndCompleteQuery` 包住，并在 PG_TRY 里开始 DDL 事件；命令对象被收集起来供 `ddl_command_end` 使用。**PortalRun 的指针替换**：因为 utility 可能内部提交事务（VACUUM/CLUSTER），`PortalRun` 在恢复 `CurrentResourceOwner` 时要比对是否是当时的顶层对象，若顶层已换（被销毁重建），要改指向新的对象。

## 一次操作里数据怎么变



以执行一条 `CREATE TABLE t (a int)` 为例，看它在 utility 层里走的路。

客户端发来的 SQL 被分析后，得到一个 `PlannedStmt`（`commandType = CMD_UTILITY`，`utilityStmt` 是一个 `T_CreateStmt` 节点）。`exec_simple_query` 先 `start_xact_command()` 开启（或加入）一个事务命令上下文，然后调用 `ProcessUtility(pstmt, queryString, ...)`。`ProcessUtility` 检查参数（`pstmt` 是 `CMD_UTILITY`、`queryString` 非空、`qc` 未填充），如果有 `ProcessUtility_hook`（例如某个扩展设置过）就交给它，否则调用 `standard_ProcessUtility`。

`standard_ProcessUtility` 先算 `isTopLevel`（这是顶层上下文）与 `isAtomicContext`，然后通过 `ClassifyUtilityCommandAsReadOnly` 判断只读属性 —— `CREATE TABLE` 不是只读命令，如果当前事务是只读的（`XactReadOnly`）就会被 `PreventCommandIfReadOnly` 拒绝；若在并行 worker 或 recovery 中同样会按标志表被拒绝。检查通过后，它建一个 `ParseState`（源文本是整条 `queryString`），然后按 `nodeTag` 进入大分派：`CREATE TABLE` 不在「直接处理」的清单里，于是落到 `ProcessUtilitySlow`。

`ProcessUtilitySlow` 里（因为这是一个完整查询）会 `EventTriggerBeginCompleteQuery()` 并在 `PG_TRY` 里先触发事件触发器的 `ddl_command_start` 事件。然后分派到 `CreateStmt` 的处理：`DefineRelation` 建立表（这中间会写 `pg_class`、`pg_attribute` 等目录，并处理继承、约束等）。如果 `CREATE TABLE` 带了 `LIKE` 或约束被展开成多条子语句，`TransformCreateStmt` 生成的子语句列表会被逐条执行（每条之间 `CommandCounterIncrement`），必要时递归调用 `ProcessUtility(..., PROCESS_UTILITY_SUBCOMMAND, ...)`。成功之后，命令对象被收集进 event trigger 的列表，等事件触发器的 `ddl_command_end` 使用。最终 `standard_ProcessUtility` 退出时 `free_parsestate` 并 `CommandCounterIncrement()`。回到 `exec_simple_query`：它不是显式事务块，于是 `finish_xact_command()` 提交这个事务（如果是显式事务块里则不提交），并把 `qc` 里的命令标签与行数通过 `CommandComplete` 发给客户端，再发 `ReadyForQuery`。

### 再举一个：`SET search_path = foo`

这条 SQL 走 utility 路径，但比 DDL 简单得多。`SET` 在 `standard_ProcessUtility` 的大分派里直接处理（不经过 `ProcessUtilitySlow`、不触发 event trigger）：它对应 `VariableSetStmt`，由 `SetVariable`/`ExecSetVariableStmt` 一类函数修改 GUC 的值（并把新值记下来，等下一次 `ReportChangedGUCOptions` 或事务提交时生效/发给客户端）。它的只读属性通常是「允许在只读事务里执行」（因为改 GUC 不写数据）；在并行 worker 或 recovery 里则按标志表判断是否允许。执行完同样 `free_parsestate` 并 `CommandCounterIncrement`，然后 `exec_simple_query` 结束命令事务、发 `CommandComplete`。

### 一个 `PREPARE`/`EXECUTE` 的例子

`PREPARE p(int) AS SELECT $1 + 1` 是 utility 语句（`PrepareStmt`）：`standard_ProcessUtility` 直接处理它，调用 `PrepareQuery` 把语句解析、分析、重写成 `CachedPlanSource` 并存入会话的 prepared statement 表（不在此时执行）。随后 `EXECUTE p(41)` 也是 utility（`ExecuteStmt`）：它取到 `CachedPlanSource`、带着参数 `41` 通过 plancache 得到 `CachedPlan`（可以按参数生成一个通用的计划或自定义计划）、建一个 portal 再执行。也就是说，`EXECUTE` 这条 utility 语句本身并不「执行 SQL」——它是把 prepared statement 交给 portal/执行器去跑，自己只是做参数绑定与调度的那一层。

## 边界与常见误解


- **误解：utility 命令也走计划器/执行器那一套。** 不走。它们由 `ProcessUtility` 分派到各自的实现函数（`DefineRelation`、`DoCopy`、`BeginTransactionBlock` 等）；`CMD_UTILITY` 的 `PlannedStmt` 只是一个承载 `utilityStmt` 子节点的壳。
- **误解：所有 utility 语句都经过 `ProcessUtilitySlow`。** 不是。`standard_ProcessUtility` 直接处理事务控制、游标、`PREPARE`/`EXECUTE`、`SET`、`COPY`、`LOCK`、`LISTEN`/`NOTIFY`、`CHECKPOINT` 等不需要 event trigger 基础设施的语句；只有有 event trigger 支持的语句才走 `ProcessUtilitySlow`。而且这个划分有正确性原因：处理 `START TRANSACTION` 时不能触发 event trigger 代码（刷新 event trigger cache 需要一个有效事务）。
- **误解：utility 语句里 `queryString` 就只是当前这一条。** 如果一条 `Query` 消息里写了多条以分号分隔的语句，它们共享同一个 `queryString`，因此每条 `PlannedStmt` 要用 `stmt_location`/`stmt_len` 来定位自己的子串；有些 utility（如 `CREATE SCHEMA`）还会递归调用 `ProcessUtility` 处理子语句。
- **误解：utility 语句不会影响事务边界。** 像 `VACUUM`、`CLUSTER`、`CREATE DATABASE` 这类 utility 内部会开始/提交事务，因此 `PortalRun` 在恢复全局指针（`CurrentResourceOwner`、`TopTransactionResourceOwner` 等）时要做特别比较 —— 因为这些对象可能在 utility 内部被销毁并替换。
- **误解：`ProcessUtility` 是唯一的挂点。** 它是 utility 分派层的 hook；具体 DDL 还有自己的 hook（例如 `DefineRelation` 之类的），事件触发器则是另一套（在 `ProcessUtilitySlow` 里 begin/end）。
- **边界**：本页只讲 utility 的分派、event trigger 接入、只读/并行/恢复检查以及事务边界机制。各 DDL 命令的实现（对象 DDL 页）、COPY 的读写循环、执行器的计划执行都不在本页。

## 关键取舍

- 源码事实：`ProcessUtility` 与 `standard_ProcessUtility` 被拆成两层，后者又把语句分成“无需 event trigger 支持”和“交给 `ProcessUtilitySlow`”两类，源码明确说明这一划分使 `START TRANSACTION` 不会触发 event trigger 缓存刷新。架构推论：把 event trigger 的启动前置条件（必须在有效事务中）编码进分派结构，而不是在每个处理函数里各自检查；若全部语句都走慢路径，事务控制语句就会在无事务状态下尝试刷新缓存而失败。
- 源码事实：`standard_ProcessUtility` 在 `readOnlyTree` 时整棵 `pstmt` 做 `copyObject`，并承认“昂贵语句正是需要拷贝的语句”，因此只能省下边际成本。架构推论：以可预期的不变性保护换取可能的整树拷贝开销；若假定调用方不会改树，plancache 中的计划会被 parse 变换改坏，之后再执行同一 prepared statement 会得到错误结果。
- 源码事实：`PortalRun` 专门比较“保存的 `CurrentResourceOwner` 是否等于保存的 `TopTransactionResourceOwner`”来决定恢复到新还是旧顶层对象。架构推论：这是为少数会自行开关事务的 utility 命令（VACUUM、CLUSTER）做的显式例外；若统一按普通语句恢复旧指针，就会指向已被内部提交销毁的 ResourceOwner，导致资源泄漏或崩溃。
- 源码事实：`PortalRunMulti` 对 `setHoldSnapshot` 的路径额外再复制一份快照，因为“hold 快照不能被同时当作活跃快照”。架构推论：用一次多余拷贝换取 `UpdateActiveSnapshotCommandId` 可正常工作；若复用同一对象，命令 ID 更新会与 hold 快照语义冲突。
- 源码事实：递归子命令通过新包一层 `PlannedStmt` 并显式传 `PROCESS_UTILITY_SUBCOMMAND`、`None_Receiver`、`qc = NULL`。架构推论：进程内递归分派让 `CREATE TABLE ... LIKE` 这类展开语句复用同一套语义与 event trigger 收集，代价是子命令不能设置命令标签、也不能输出结果，外层必须自行决定标签。

## 源码落点


| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `src/backend/tcop/utility.c` | `ProcessUtility` | utility 分派的插件挂点：断言调用约定后交给 `ProcessUtility_hook` 或 `standard_ProcessUtility`。 |
| `src/backend/tcop/utility.c` | `standard_ProcessUtility` | 第二次分派：算顶层/原子上下文、按只读分类禁命令、处理事务与其它无 event trigger 语句，其余转 `ProcessUtilitySlow`，收尾推进命令计数器。 |
| `src/backend/tcop/pquery.c` | `PortalRun` | portal 执行入口：标记 portal 状态、保存/替换全局 Owner 与 Context，按 strategy 分派到 select 或多语句路径，并在异常时标记失败后恢复环境重抛。 |
| `src/backend/tcop/pquery.c` | `CreateQueryDesc` | 组装执行器描述符：绑定计划、源文本、注册快照与 crosscheck 快照、输出目标与 instrument 选项，其余执行状态留给 `ExecutorStart`。 |

- `src/backend/tcop/utility.c`：`ProcessUtility`、`standard_ProcessUtility`、`ProcessUtilitySlow`、`ClassifyUtilityCommandAsReadOnly`。
- `src/backend/tcop/pquery.c`：`PortalRun`、`PortalRunSelect`、`PortalRunMulti`、`FillPortalStore`、`CreateQueryDesc`。
- `src/backend/commands/`：各 DDL 命令的实现（如 `tablecmds.c` 的 `DefineRelation`、`schemacmds.c` 的 `CreateSchemaCommand`）。
- `src/backend/commands/event_trigger.c`：`EventTriggerBeginCompleteQuery`、`EventTriggerDDLCommandStart`、`EventTriggerDDLCommandEnd`、`EventTriggerCollectSimpleCommand`。
- `src/include/tcop/utility.h`：`ProcessUtilityContext` 与 `ProcessUtility_hook`。

## 与主核 / AI 的关系


主核的命令执行不采用 `ProcessUtility`/`standard_ProcessUtility` 这种按 statement 节点类型做两段分派、并以 `ProcessUtilityContext` 表达“顶层/子命令/非原子”的结构。可借鉴的是把“事务边界敏感的命令”与“需要 DDL 触发钩子的命令”在分派层显式隔开；不要把 PostgreSQL 的 `PROCESS_UTILITY_SUBCOMMAND` 或 portal strategy 当作主核已有的命令语义。

utility 命令的执行路径告诉我们：一门外语（SQL）里有些语句是「查询」（交给计划器/执行器），有些是「命令」（直接调用实现函数），而把一个统一的前端（解析后的 PlannedStmt）分派到两类不同去处的机制，就是一个「utility 分派层」。对自研数据库的启发是：把 DDL/事务控制/运维命令与查询执行分开走不同的路径，同时在分派层留出 hook（扩展点）、统一做权限与状态检查（只读/并行/恢复），并注意命令内部的事务/资源所有者变化（像 VACUUM 这类会提交事务的命令）。

## 参考


- [PostgreSQL 文档：SQL 语法与命令分类](https://www.postgresql.org/docs/current/sql-syntax.html) —— 说明 utility 命令与普通查询语句在语法层面的区别。
- [PostgreSQL 文档：事件触发器](https://www.postgresql.org/docs/current/event-triggers.html) —— 说明 DDL 命令的 event trigger 支持范围。
- [PostgreSQL 官方源码：utility 分派实现](https://github.com/postgres/postgres/blob/master/src/backend/tcop/utility.c) —— 支撑两段分派与只读/恢复限制的实现事实。

- [PostgreSQL 源码：utility.c](https://github.com/postgres/postgres/blob/master/src/backend/tcop/utility.c)
- [PostgreSQL 文档：同一查询中的多条语句](https://www.postgresql.org/docs/current/protocol-flow.html)
- [PostgreSQL 源码：pquery.c](https://github.com/postgres/postgres/blob/master/src/backend/tcop/pquery.c)


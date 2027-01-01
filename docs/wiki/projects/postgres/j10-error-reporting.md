---
project: postgres
feature: error-reporting
page_type: feature
schema_version: 2
refs:
  - path: src/backend/utils/error/elog.c
    symbols: [errstart, errfinish, EmitErrorReport, in_error_recursion_trouble]
---

# 错误上报

<figure class="wiki-viz" data-viz="postgres-j10-error-reporting" data-kind="flow-chart" data-title="错误上报 ereport"></figure>

## 一句话职责


错误上报把一次 `ereport`/`elog` 调用收集到的分级消息组织成一条错误记录，决定它是否落服务器日志、是否发给客户端，并按级别执行相应控制流（返回、长跳到事务错误处理、退出进程或 abort）。

讲 ereport 的错误上报机制：errstart 的分级/升级/输出判定/递归保护、ErrorData 栈帧与字段、errfinish 的打印或长跳、FATAL/PANIC 的退出，以及 EmitErrorReport 的两个出口。

## 先讲个场景

数据库出错的场合很多：一条 SQL 除数为零、一个约束被违反、读文件失败、内存耗尽、共享内存发现损坏……PostgreSQL 的内部代码到处都用 `ereport(ERROR, ...)` 或 `elog` 来报告这些情况。`ereport` 这个宏展开成三步：`errstart`（决定这个错误要不要报、报给谁、什么级别）、一组字段设置函数（`errmsg`、`errdetail`、`errcode`、`errhint`……把这条错误的细节填进一个「栈帧」）、以及 `errfinish`（收尾：根据级别决定是当场打印、还是长跳交给外层处理器）。

这套机制的细节比看上去多。级别并不只是「严重程度」的数字：`LOG` 的数值夹在 `ERROR` 与 `FATAL` 之间，`*_CLIENT_ONLY` 的级别永不写进日志，`PANIC` 会让进程 `abort()` 让 postmaster 重启集簇。错误细节不是每次调用都写日志，而是先积累在一个错误栈的栈帧里；`errfinish` 之后对于不同级别处理方式完全不同 —— `ERROR` 不在这里打印，而是把控制权长跳给事务错误处理器（由它来发消息给客户端、中止事务）；非致命级别则在这里就通过 `EmitErrorReport` 发出去。这里还有一个递归保护：如果错误处理过程中又出了错，要重置 `ErrorContext`、在极深递归时甚至清掉上下文回溯回调，以免无限递归。

本页讲的就是这个错误对象：它怎样被分级、收集（栈帧与字段）、`errstart`/`errfinish` 的流程、递归保护与两个上报出口。至于日志最终写到哪个目的地（stderr/syslog/csvlog/jsonlog）、日志行前缀怎么拼装，属于日志目的地的实现；而会话层面的错误恢复（`PG_exception_stack`、`AbortCurrentTransaction`）只在必要处点名。

## 数据结构长什么样


### 错误栈与 `ErrorData`

错误信息在 `elog.c` 里由一个数组 `errordata[ERRORDATA_STACK_SIZE]`（栈大小 5）与 `errordata_stack_depth` 表示。栈上的每一帧是一个 `ErrorData`：`elevel`（级别）、`output_to_server`、`output_to_client`（两个出口是否要输出）、`domain`（错误域）、`sqlerrcode`（SQLSTATE）、`message`、`detail`、`hint`、`context`（上下文行列表）、`filename`/`lineno`/`funcname`（出错位置）、`backtrace`、`assoc_context`（用于分配这些字符串的内存上下文，通常是 `ErrorContext`）等。`errmsg`/`errdetail`/`errcode` 等函数就是把字符串/值填进当前栈帧。另有 `recursion_depth`（错误处理中的嵌套层数，用来做递归保护）、`errordata_complete[]`、`error_context_stack`（上下文回调链，提供每条错误里的 `CONTEXT:` 行）、`debug_query_string`（当前查询文本，递归过深时会被清掉）、`backtrace_functions`（要收集栈回溯的函数名）等全局量。级别是宏定义的常量（`DEBUG5`=10 到 `PANIC`=24 等），`is_log_level_output` 处理「LOG 数值位置特殊」的问题。

### `ErrorContext`

`ErrorContext` 是一个专门的内存上下文（在 `MemoryContextInit` 时建立），错误信息就分配在这里。`errstart` 在 `ErrorContext` 为 NULL 时会直接 `write_stderr` 报「error occurred before error message processing is available」并 `exit(2)`；而每次最外层错误处理结束后会 `MemoryContextReset(ErrorContext)` 一次性回收这个上下文的全部内容 —— 因为错误信息（尤其是上下文回调产生的字符串）不应该泄漏。

### 字段不只是字符串：位置、回溯与上下文

一个 `ErrorData` 帧除了 `message`/`detail`/`hint` 这些给用户看的文本外，还有几类辅助字段。**位置信息**：`filename`、`lineno`、`funcname` 由 `errfinish` 传入（通常在 `ereport` 宏里自动填入所在文件与行号，供内部日志定位）。**SQLSTATE**：`sqlerrcode` 是一个 5 字符的错误码（如 `22012` 表示 division by zero），既用于客户端按码处理，也用于 `errcode` 函数覆盖默认值。**回溯**：`backtrace`（一个字符串列表）只在 `backtrace_functions` GUC 里列出了当前函数名时才由 `set_backtrace` 收集。**上下文行**：`context` 是一个由 `error_context_stack` 上各回调依次加入的字符串数组 —— 每个回调可以 `append` 一条「我在做什么」的描述（如「在 PL/pgSQL 函数 foo 的第 3 行」「在表达式求值中」），最终拼成发送给客户端与日志的 `CONTEXT:` 部分。**消息_id 与分类**：`message_id`、`file`、`routine` 等用于结构化日志（jsonlog）的字段。

### 级别常量与 `is_log_level_output`

`elog.h` 把级别定义成一组整数：`DEBUG5=10`、`DEBUG4=11`、`DEBUG3=12`、`DEBUG2=13`、`DEBUG1=14`、`LOG=15`、`LOG_SERVER_ONLY=16`、`INFO=17`、`NOTICE=18`、`WARNING=19`、`WARNING_CLIENT_ONLY=20`、`ERROR=21`、`FATAL=22`、`FATAL_CLIENT_ONLY=23`、`PANIC=24`。其中 `LOG`/`LOG_SERVER_ONLY` 是「只写服务器日志、不发给客户端」，`*_CLIENT_ONLY` 是「只发给客户端、不写日志」。但判断一条消息是否达到 `log_min_messages` 门槛时不能直接比整数（`LOG` 的特殊位置、`*_CLIENT_ONLY` 的处理都需要考虑），所以源码用 `is_log_level_output(elevel, log_min_messages)` 这个函数做这一判定。

### 两个全局的「报告开关」

`whereToSendOutput` 决定当前进程的输出目的地（`DestRemote` = 通过 `Port` 发给客户端，`DestNone` = 丢弃，`DestDebug` 等），`ClientAuthInProgress` 表示是否还在认证阶段（这期间只有 `ERROR` 及以上才发给客户端，避免把内部提示泄漏给尚未认证的会话）。`log_min_messages` 是一个按 `BackendType` 索引的数组（普通后端、autovacuum、walsender… 各有门槛）。这些量共同构成 `errstart` 里 `should_output_to_server`/`should_output_to_client` 两个布尔值。

## 机制是什么



`ereport(elevel, ...)` 展开成 `errstart` → 若干字段设置函数（`errmsg`/`errdetail`/`errhint`/`errcode` 等）→ `errfinish` 三步，字段在**错误栈帧**里累积而不是逐次写日志。栈是 `errordata[ERRORDATA_STACK_SIZE]`（源码定义为 5 项），`errordata_stack_depth` 指向当前帧，`recursion_depth` 独立记录“错误处理过程中又出错误”的真实递归层数。

级别是一组数值常量：`DEBUG5`=10 到 `DEBUG1`=14、`LOG`=15、`LOG_SERVER_ONLY`=16、`INFO`=17、`NOTICE`=18、`WARNING`=19、`WARNING_CLIENT_ONLY`=20、`ERROR`=21、`FATAL`=22、`FATAL_CLIENT_ONLY`=23、`PANIC`=24。数值顺序不等于“严重程度单调”：源码专门提供 `is_log_level_output` 处理 `LOG` 夹在 `ERROR` 与 `FATAL` 之间这种乱序关系，并让 `*_CLIENT_ONLY` 级别永不进日志。

本页只讲错误对象的分级、收集、递归保护与两个上报出口；“日志写到哪个目的地、`log_line_prefix` 如何拼装、syslog/csvlog/jsonlog 各格式细节”属于日志目的地实现，“事务中止后如何恢复”（`AbortCurrentTransaction`、`PG_exception_stack` 的设立）属于会话错误恢复，两者本页只在必要处点名，不展开。

`ereport` 的设计可以概括成「**先在 \(errstart\) 里决定这条消息的命运，再收集字段，最后统一处理**」。命运包括三件事：**级别**（`DEBUG`…`ERROR`/`FATAL`/`PANIC`，以及某些情况下的自动升级，比如临界区里的 ERROR 升为 PANIC、没有处理器时的 ERROR 升为 FATAL）、**要不要输出**（`output_to_server` 看 `log_min_messages`；`output_to_client` 看输出目标与认证状态）、**输出给谁**（两者可独立为真）。这三件事由 `errstart` 决定并记进 `ErrorData` 栈帧；随后 `errmsg` 等函数只是往这个帧里填字段；`errfinish` 根据级别决定是当场（非 ERROR 时）调 `EmitErrorReport` 输出、还是（ERROR 时）清理并长跳到外层处理器。这个过程还有递归保护：错误处理中又报错时重置 `ErrorContext`，深度过深时清掉可能引发递归的东西（上下文回调、查询文本）。

### 为什么「错误对象」要分层：报告 vs 致命

把级别分成两族的理由是控制流不同。**可报告族**（DEBUG…WARNING，以及 INFO/NOTICE）只是一条消息：`errfinish` 里当场调 `EmitErrorReport` 输出，调用方接着往下跑。**错误族**（ERROR 及以上）要改变控制流：`ERROR` 是「可恢复的失败」，靠 `PG_RE_THROW()` 长跳到最近的 `PG_exception_stack`，由外层处理器中止事务并把消息发给客户端，之后会话还能继续；`FATAL` 是「本连接内已无法恢复」，`proc_exit(1)` 结束本进程（postmaster 看到子进程以 FATAL 退出，按非崩溃处理，其他会话不受影响）；`PANIC` 是「整个实例状态可疑」，用 `abort()` 让 postmaster 发现异常退出并重启集簇。这样同一套接口既能报信息，又能统一触发三种不同粒度的后果。

### 递归保护：错误处理本身也可能出错

错误处理要调回调（`error_context_stack`）、要分配内存（`ErrorContext`）、要格式化时间与字符串 —— 这些都可能在极端情况下再触发一个错误（例如内存耗尽、回调里的 bug）。如果不管它，就会无限递归直到栈溢出。`recursion_depth` 记录当前是在第几层错误处理里：`errstart` 看到已经在错误处理中又来了一个 `ERROR` 级别的错误，就先 `MemoryContextReset(ErrorContext)` 把上一轮分配的字段清掉，腾出空间；当 `in_error_recursion_trouble()`（深度 > 2）时，还会把 `error_context_stack` 置空（因为回调本身可能就是递归源）并清掉 `debug_query_string`（一条非常长的查询文本也可能在格式化时反复触发问题）。

## 怎么实现的


1. `errstart(elevel, domain)` 先做**升级判定**（仅 `elevel >= ERROR` 时）：`CritSectionCount > 0` 时一律升为 `PANIC`；`ERROR` 在“`PG_exception_stack == NULL`（没有处理器，如 postmaster 或后端启动早期）”、“`ExitOnAnyError`（initdb 用）”、“`proc_exit_inprogress`”三种情形下升为 `FATAL`。随后遍历栈上已有帧取级别最大值，防止正在上报 `PANIC` 时被一个低级别错误覆盖成 `ERROR`。
2. 然后按两个独立策略判是否“值得处理”：`should_output_to_server` 用 `is_log_level_output(elevel, log_min_messages[MyBackendType])`；`should_output_to_client` 要求 `whereToSendOutput == DestRemote` 且级别不是 `LOG_SERVER_ONLY`，认证尚未完成时（`ClientAuthInProgress`）只有 `>= ERROR` 才发给客户端。两者都为假且级别低于 `ERROR` 时直接返回 false，调用方据此短路整个上报（`message_level_is_interesting` 是给调用方预算前置开销用的同一判据）。
3. 真正开始前若 `ErrorContext` 还是 NULL，只能用 `write_stderr` 写一句“error occurred before error message processing is available”并 `exit(2)`；这说明该路径假定内存上下文早已初始化。
4. 递归保护在这一步做：`recursion_depth++ > 0 && elevel >= ERROR` 表示在错误处理中又报错，此时 `MemoryContextReset(ErrorContext)`；若 `in_error_recursion_trouble()`（即 `recursion_depth > 2`）为真，还会清掉 `error_context_stack` 与 `debug_query_string`——源码解释：无限递归可能正是上下文回溯例程本身坏了，长错误语句也可能是递归源。
5. 取一个栈帧 `get_error_stack_entry()`，写入 `elevel`、`output_to_server`、`output_to_client`、domain，并按级别给默认 `sqlerrcode`：`>= ERROR` 用 `ERRCODE_INTERNAL_ERROR`，`>= WARNING` 用 `ERRCODE_WARNING`，其余用 `ERRCODE_SUCCESSFUL_COMPLETION`；`assoc_context` 设为 `ErrorContext`，随后 `recursion_depth--` 并返回 true。
6. `errfinish(filename, lineno, funcname)` 继续 `recursion_depth++` 并 `CHECK_STACK_DEPTH()`（若栈已空则报“errstart was not called”），记录位置信息，切到 `ErrorContext`。若 `backtrace_functions` 匹配本函数名且尚未收集，则 `set_backtrace(edata, 2)`；随后倒序调用 `error_context_stack` 上的所有 `callback`（每条错误记录里的 `CONTEXT:` 行由此产生，源码注明这些回调中报错会被当作递归错误处理）。收齐后置 `errordata_complete[depth] = true`。
7. `elevel == ERROR` 时**不打印**：先做最小清理再长跳。清理包括把 `InterruptHoldoffCount`、`QueryCancelHoldoffCount`、`CritSectionCount` 归零（注释强调“假设处理器自己不在 holdoff 段里”），并故意让 `CurrentMemoryContext` 停在 `ErrorContext`，然后 `PG_RE_THROW()`。打印与弹栈由外层处理器负责（`PostgresMain` 的 `PG_CATCH` 调 `EmitErrorReport`）。
8. 非 `ERROR` 级别才真正上报：调 `EmitErrorReport()`。之后按嵌套层级决定清理方式——若 `errordata_stack_depth == 0 && recursion_depth == 1`（最外层）则 `MemoryContextReset(ErrorContext)` 一次性回收，否则只 `FreeErrorDataContents(edata)` 释放当前帧的子数据；再 `errordata_stack_depth--`、恢复原 `MemoryContext`、`recursion_depth--`。
9. `FATAL`/`FATAL_CLIENT_ONLY` 走 `proc_exit(1)`：若 `PG_exception_stack == NULL` 且仍在向远端输出，先把 `whereToSendOutput` 设为 `DestNone`（启动失败时客户端会断开，别再发）；`fflush(NULL)` 只为“万一 `proc_exit` 也崩了还能看到消息”；若 `pgStatSessionEndCause == DISCONNECT_NORMAL` 则标记为 `DISCONNECT_FATAL`。
10. `elevel >= PANIC` 走 `fflush(NULL)` + `abort()`：源码注释说明 postmaster 会观察到 SIGABRT 退出状态并连带杀掉其它后端，同时承认“如果就在 postmaster 里，`abort()` 杀不掉子进程”是已知缺陷。非致命级别最后统一 `CHECK_FOR_INTERRUPTS()`，让用户可以中断一个疯狂刷 NOTICE/WARNING 的循环。
11. `EmitErrorReport()` 是真正的两个出口：切到 `edata->assoc_context`，先重置格式化时间戳缓存（`saved_timeval_set = false`、`formatted_log_time[0] = '\0'`），再在 `output_to_server` 为真且注册了 `emit_log_hook` 时调用 hook —— hook **只允许关掉** `output_to_server`，不允许打开，因为 `errstart` 阶段判为“不值得处理”的消息根本走不到这里；之后按标记分别 `send_message_to_server_log(edata)` 与 `send_message_to_frontend(edata)`。它自己对 `recursion_depth` 增减，使 hook 或目的地内部的报错也进入递归保护。
12. `FlushErrorState()` 是错误处理器退出错误子系统的收口：把 `errordata_stack_depth` 归 -1、`recursion_depth` 归 0、`MemoryContextReset(ErrorContext)`。源码注释强调“在调用它之前你还没离开错误子系统”，因此 `CopyErrorData()` 必须把数据拷到调用者上下文（`assoc_context = CurrentMemoryContext`），否则 reset 后就失效；`CopyErrorData` 还会把 `filename`/`funcname` 这类看似常量的字符串也 `pstrdup`，因为可能指向 JIT 生成的代码段。

实现上几个值得注意的点：**栈帧的深度与嵌套**：`errordata_stack_depth` 指向当前栈帧、`recursion_depth` 独立记录「处理错误时又出错」的层数 —— 两者不同（栈帧可能在一个错误与另一个之间被弹出，但递归深度反映的是处理上下文）。**升级规则**：`errstart` 在 `elevel >= ERROR` 时才会判断升级（临界区、没有处理器、`ExitOnAnyError`、`proc_exit_inprogress`），并且会遍历栈上已有帧取最大级别，这样正在报 `PANIC` 时任何更低级别的错误都不会「盖掉」它。**两个输出标记**：`output_to_server` 与 `output_to_client` 各自决定 `EmitErrorReport` 里是否调 `send_message_to_server_log` 与 `send_message_to_frontend`；`emit_log_hook` 只能把 `output_to_server` 从真改为假。**ERROR 的长跳**：`PG_RE_THROW()` 是 `siglongjmp` 到保存的 `PG_exception_stack`；清理是把几个 holdoff 计数归零并让 `CurrentMemoryContext` 保持 `ErrorContext`，由外层的 `PG_CATCH` 完成打印与事务中止。**致命级别**：`FATAL`/`FATAL_CLIENT_ONLY` 走 `proc_exit(1)`（会先 `fflush` 等），`PANIC` 走 `fflush` + `abort()`。

## 一次操作里数据怎么变


看一次 `SELECT 1 / 0` 的错误全过程。

执行器在求值除法时发现除数为 0，于是 `ereport(ERROR, (errcode(ERRCODE_DIVISION_BY_ZERO), errmsg("division by zero")))`。宏展开后先调 `errstart(ERROR, domain)`：它检查当前不在临界区（`CritSectionCount` 为 0）、且当前进程有一个有效的 `PG_exception_stack`（`PostgresMain` 已经设立了），所以 `ERROR` 不升级。它接着判断这个错误要不要输出：`should_output_to_server`（看 `log_min_messages` 是否允许 ERROR 这一级别）与 `should_output_to_client`（`whereToSendOutput == DestRemote`，且不是只输出到日志的级别）—— 通常都为真。然后它从栈里取一个 `ErrorData` 帧，填入 `elevel = ERROR`、`output_to_server`、`output_to_client`，`sqlerrcode` 先给一个默认值（`ERRCODE_INTERNAL_ERROR`），`assoc_context = ErrorContext`，返回真。

接下来 `errcode(ERRCODE_DIVISION_BY_ZERO)` 把 SQLSTATE 改为具体的错误码，`errmsg("division by zero")` 把消息填进帧里。然后 `errfinish(__FILE__, __LINE__, __func__)` 被调用：它记录位置信息、切到 `ErrorContext`、倒序调用 `error_context_stack` 上的每个回调（执行器提供的回调会往 `context` 里加入例如「while executing SQL function …」这样的上下文行，最终显示为错误里的 `CONTEXT:` 行）。然后置 `errordata_complete[depth] = true`。

因为级别是 `ERROR`，`errfinish` **不**在这里打印：它先做最小清理（把 `InterruptHoldoffCount`、`QueryCancelHoldoffCount`、`CritSectionCount` 归零），故意让 `CurrentMemoryContext` 留在 `ErrorContext`，然后 `PG_RE_THROW()`。这个长跳把控制权交给 `PostgresMain` 里 `PG_TRY`/`PG_CATCH` 的错误处理器。处理器调用 `EmitErrorReport()`：它按刚才那个 `ErrorData` 的两个输出标记分别调用 `send_message_to_frontend`（把 `ErrorResponse` 消息发给客户端，包含 SQLSTATE、消息、上下文等）和 `send_message_to_server_log`（写服务器日志）。之后处理器做事务级的清理：`AbortCurrentTransaction()` 中止当前事务、`PortalErrorCleanup()` 清理 portal、复位读/写状态与 `pq_comm_reset()`，然后回到主循环顶部，准备发一个 `ReadyForQuery`（状态 `'E'` 表示事务已中止）。

如果这条 `ERROR` 发生在一个 `PG_exception_stack == NULL` 的场合（例如 postmaster 进程、或后端初始化早期），`errstart` 会把它升级成 `FATAL`，那么 `errfinish` 就走 `proc_exit(1)` 直接结束进程 —— 因为没有能捕获并恢复它的处理器。

### 对照：一条 WARNING 的处理路径

把级别换成 `WARNING`，流程在前半段相同：`errstart(WARNING)` 取帧、算 `output_to_server` 与 `output_to_client`、`errmsg` 填字段，`errfinish` 记录位置并调用上下文回调。区别出现在收尾：`WARNING` 不是 `ERROR`，所以 `errfinish` **不**长跳，而是直接调 `EmitErrorReport()` —— 此时 `send_message_to_server_log` 把这条警告写进服务器日志，`send_message_to_frontend` 则发一个 `NoticeResponse` 消息（协议里 WARNING 与 NOTICE 都用 NoticeResponse 发给客户端）。随后 `EmitErrorReport` 返回，`errfinish` 根据嵌套层级清理（最外层则 `MemoryContextReset(ErrorContext)`，否则只释放当前帧），弹出栈帧，回到调用代码——**事务不受影响，调用方继续执行**。这就是为什么 `NOTICE`/`WARNING` 在 `psql` 里显示为一行消息而查询照常返回结果，而 `ERROR` 会让 `psql` 打印错误并给出 `ERROR:` 前缀、查询失败。

### 嵌套错误：一个错误处理过程中又报错

设想 `errfinish` 正在倒序调用 `error_context_stack` 的回调，而某个回调里又触发了 `ereport(ERROR, ...)`。第二次 `errstart` 时 `recursion_depth` 已经大于 0，于是它先重置 `ErrorContext`（第一次错误的字段都在那里，会被清掉 —— 这正是「以新错误为准」的取舍），再取一个新的栈帧。由于 `elevel >= ERROR`，第二次 `errfinish` 也会长跳，跳到的是同一层的 `PG_exception_stack`（因为第一次的 `PG_TRY` 还没从长跳返回），所以最终发给客户端的是第二个错误。如果递归继续加深到 `recursion_depth > 2`，`in_error_recursion_trouble()` 会清掉 `error_context_stack` 与 `debug_query_string`，让后续不再触发可能的递归源 —— 这是一个「宁可少一些上下文，也要保证能把错误报出来」的兜底。

## 边界与常见误解

- **误解：`ERROR` 和 `FATAL` 只是严重程度不同。** 机制完全不同：`ERROR` 可以被外层的 `PG_exception_stack` 捕获并恢复（长跳回错误处理器，事务中止但会话继续）；`FATAL` 则直接退出进程；`PANIC` 更进一步 `abort()`，让 postmaster 观察到 `SIGABRT` 并重启整个集簇。
- **误解：级别数值越大越严重。** 数值顺序里 `LOG`（15）夹在 `ERROR`（21）与 `FATAL`（22）之间并不是单调的；`*_CLIENT_ONLY` 这几个级别也不按数值顺序。源码自带 `is_log_level_output` 专门处理这种关系，并规定 `*_CLIENT_ONLY` 永不写入日志。
- **误解：`ereport` 的每个字段函数都会写一次日志。** 不会。`errmsg`/`errdetail`/`errcode` 只是往当前 `ErrorData` 栈帧里填字段；真正的输出统一发生在 `errfinish` 或外层的 `EmitErrorReport`。
- **误解：递归报错会无限递归。** `recursion_depth` 记录嵌套层数：在错误处理中又报 `ERROR` 时会 `MemoryContextReset(ErrorContext)`；深度 > 2 时还会清掉 `error_context_stack` 与 `debug_query_string`（它们可能是递归的源头）。
- **误解：`emit_log_hook` 可以把一条消息「打开」。** 它只允许关掉 `output_to_server`，不允许打开 —— 因为 `errstart` 就已经按级别决定「不值得处理」的消息根本走不到 `EmitErrorReport`。
- **误解：`ERROR` 在 `errfinish` 里就被打印给客户端。** 不。它在 `errfinish` 里只做清理并长跳；打印由外层错误处理器（`PostgresMain` 的 `PG_CATCH` 调 `EmitErrorReport`）完成，然后还要中止事务。
- **边界**：本页讲 `elog.c` 的错误对象、分级、栈帧收集、递归保护与两个上报出口。日志目的地（写到哪个文件/系统日志、各种格式、行前缀）属于日志目的地实现；会话级错误恢复（`AbortCurrentTransaction`、`PG_exception_stack` 的设立与恢复）属于会话错误恢复，本页只在必要处点名。

## 关键取舍

- 源码事实：`ERROR` 级别在 `errfinish` 里**不调用 `EmitErrorReport`**，只做计数器复位后 `PG_RE_THROW()`；打印由外层 `PG_CATCH` 负责（`PostgresMain` 的恢复块即如此）。架构推论：把“上报”与“控制转移”分开，让处理器在事务仍处于半完成状态时先做必要清理、再在相对安全的位置输出；若在 `errfinish` 里直接打印，处理器必须先输出再清理，输出过程中的再次报错会叠加在未清理状态上。代价是所有 `PG_TRY` 使用方都必须自己调 `EmitErrorReport`，漏掉就静默吞掉错误。
- 源码事实：`in_error_recursion_trouble()` 的判据是 `recursion_depth > 2`，触发时不仅重置 `ErrorContext`，还丢弃 `error_context_stack` 与 `debug_query_string`；同样地 `err_gettext` 在递归麻烦时跳过 `gettext`。架构推论：递归往往由例程本身引起，因此“少做点事”比“再努力一次”更安全，宁可丢掉 context 行和翻译文本也要先打破递归；代价是在真正需要 context 的深层错误场景下，输出会退化为不完整信息。
- 源码事实：级别数值中 `LOG`=15 落在 `ERROR`=21 之前，所以日志侧判定用 `is_log_level_output` 而非简单 `>=`，并让 `LOG_SERVER_ONLY`/`WARNING_CLIENT_ONLY`/`FATAL_CLIENT_ONLY` 各自绕过正常路径。架构推论：同一套 `elevel` 要同时表达“服务器日志的严重度”和“客户端的可见性”，两者排序关系不同，只能靠额外层级做映射；代价是判定逻辑分散在 `is_log_level_output` 与 `should_output_to_client` 两处，且必须与 `errstart` 的短路判断保持一致（`message_level_is_interesting` 的注释明确要求如此）。
- 源码事实：`errstart` 里 `ERROR` 会在 `PG_exception_stack == NULL`、`ExitOnAnyError`、`proc_exit_inprogress` 三种情形下被升为 `FATAL`，并遍历栈取最大级别。架构推论：没有处理器时抛 `ERROR` 只会 unwind 到未定义位置，因此必须升级为可控的进程退出；同时防止“正在上报 FATAL/PANIC 时被内层低级别错误降级”。代价是同一份 `ereport(ERROR, ...)` 代码在不同上下文里可能变成进程终止，调用方不能假设 `ERROR` 一定能被捕获。
- 源码事实：`EmitErrorReport` 允许 `emit_log_hook` 只关不开 `output_to_server`，并在发送前重置格式化时间缓存。架构推论：hook 定位为“过滤/转发”，不是“制造新日志”；若允许打开，则等于绕开 `errstart` 的级别短路，导致配置为不记录的消息也被记录。代价是扩展无法通过该 hook 实现“额外记录某些消息”。

## 源码落点


| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `src/backend/utils/error/elog.c` | `errstart` | 一次上报的起点：级别升级（临界段→PANIC、无处理器 ERROR→FATAL）、按两个输出策略判定是否值得处理、递归时重置 ErrorContext、初始化栈帧的级别/输出标记/默认 errcode。 |
| `src/backend/utils/error/elog.c` | `errfinish` | 一次上报的终点：收集位置与 backtrace、跑 `error_context_stack` 回调、`ERROR` 直接长跳、其它级别调 `EmitErrorReport` 并按 FATAL/PANIC 执行退出或 abort，最后弹栈并检查中断。 |
| `src/backend/utils/error/elog.c` | `EmitErrorReport` | 两个实际出口：先给 `emit_log_hook` 机会（只能关日志输出），再按标记分别送服务器日志与客户端；自身也计入 `recursion_depth`。 |
| `src/backend/utils/error/elog.c` | `in_error_recursion_trouble` | 递归保护的统一判据（`recursion_depth > 2`），供 `errstart` 放弃错误上下文与调试语句、供 `err_gettext` 跳过本地化。 |

- `src/backend/utils/error/elog.c`：`errstart`、`errfinish`、`errmsg`/`errmsg_internal`、`errdetail`、`errcode`、`EmitErrorReport`、`send_message_to_server_log`、`send_message_to_frontend`、`in_error_recursion_trouble`、`is_log_level_output`、`set_backtrace`。
- `src/include/utils/elog.h`：`ErrorData`、级别常量、`ereport` 宏与各字段设置函数声明。
- `src/backend/utils/init/miscinit.c` 或 `src/backend/utils/error/`：`ErrorContext` 的初始化与 `MemoryContextReset`。

## 与主核 / AI 的关系


主核的错误上报没有 PostgreSQL `errstart`/`errfinish` 宏协议、`ERROR`/`FATAL`/`PANIC` 语义分级与 `PG_exception_stack` 长跳机制的直接对应物。可借鉴的是把“错误收集（栈帧累积字段）”与“错误上报（服务器日志/客户端/控制流）”分层，并把递归保护做成单一判据函数；不要把 `ereport` 的 `elevel` 数值或 `PG_RE_THROW` 直接套用到主核现有错误码体系。

错误上报机制是任何数据库内核都绕不开的部分。PostgreSQL 的设计有几点值得借鉴：把「错误对象」做成可积累的栈帧（字段可以分多次填）、把「是否输出与输出到哪」与「怎么输出」分开、按级别决定「可恢复（长跳）」还是「进程级致命（退出/abort）」、以及在错误处理自身也可能出错的递归场景下做保护（重置错误上下文、清掉可能的递归源）。对自研内核的启发是：错误不只是打印一行日志，它还驱动控制流（长跳、事务中止、进程退出），必须有一套清晰的级别与处理器模型。

## 参考

- [PostgreSQL 文档：运行时错误报告](https://www.postgresql.org/docs/current/runtime-config-logging.html) —— 说明 `log_min_messages`、`client_min_messages` 等控制消息去向的配置。
- [PostgreSQL 文档：错误消息与严重级别](https://www.postgresql.org/docs/current/error-message-reporting.html) —— 说明 `ereport` 的级别分类与字段构成。
- [PostgreSQL 官方源码：elog 实现](https://github.com/postgres/postgres/blob/master/src/backend/utils/error/elog.c) —— 支撑级别升级、递归保护与上报出口的实现事实。

---
project: postgres
feature: copy-commands
page_type: feature
schema_version: 2
refs:
  - path: src/backend/commands/copy.c
    symbols: [DoCopy]
  - path: src/backend/commands/copyfrom.c
    symbols: [BeginCopyFrom, CopyFrom]
  - path: src/backend/commands/copyto.c
    symbols: [BeginCopyTo, DoCopyTo]
---

# COPY 命令

<figure class="wiki-viz" data-viz="postgres-j05-copy-commands" data-kind="flow-chart" data-title="COPY 命令"></figure>

## 一句话职责


COPY 命令提供表与外部数据源之间的高吞吐批量搬运通道，负责选模式、选格式、做行级解析与类型转换，并把结果按目标类型（表、查询结果、文件、程序或前端连接）落出去。

讲 COPY 命令的执行骨架：DoCopy 的决策与权限/锁/WHERE 准备、copyfrom/copyto 的状态与格式例程、批量插入与退回单行的条件、FREEZE 与 ON_ERROR 限制。

## 先讲个场景




把一张表的数据导出成 CSV，或者把一个文本文件里的数据批量灌进表 —— 这就是 `COPY`。它可能是日常运维里最常用的命令之一，因为它比逐条 `INSERT` 快得多：省去了每条语句都要解析、规划、执行的开销，改为直接按一种格式把行流式地读/写。PostgreSQL 的 `COPY` 代码在 `commands/copy.c`（入口 `DoCopy`）、`copyfrom.c`（读入）与 `copyto.c`（导出）中。

COPY 是 utility 命令（所以 `ProcessUtility` 分派到 `DoCopy`），但它有自己的执行骨架：`DoCopy` 只做「决策」—— 数据从哪来、到哪去、什么格式、要不要按 `WHERE` 过滤、有没有行级安全要考虑；真正搬运数据的是 `BeginCopyFrom`/`CopyFrom`（把文本/CSV/二进制解析成行再插入表）与 `BeginCopyTo`/`DoCopyTo`（把表的行或一个查询的结果格式化写出）。有三个互相正交的维度组合出各种用法：数据来源/去向（服务器文件或程序、客户端管道、回调函数）、数据格式（text、CSV、binary；导出另有 JSON）和方向（FROM 读入、TO 导出）。

这一页讲 COPY 的执行骨架与其中的关键取舍。它**不**讲 COPY 的语法/选项如何解析、ACL 判定算法本身、以及 COPY FROM 之后的并发可见性（写进去的行仍然受普通事务与 MVCC 规则约束）。COPY 与执行器的关系也值得一提：`COPY (SELECT ...) TO` 会构造一个 `DestReceiver` 并驱动 `ExecutorRun`；`COPY FROM` 则借用执行器的索引维护与约束检查，但不经过计划树。

## 数据结构长什么样





### 状态对象与格式例程

`CopyFromState`（在 `copyfrom_internal.h` 中定义、`copyfrom.c` 维护）和 `CopyToState` 各自保存一个方向上的全部状态：源/目标（文件、管道、回调）、格式选项（`CopyFormatOptions`：分隔符、引号、转义、NULL 字符串、字符集、表头、binary 标志、ON_ERROR 模式等）、要处理的列清单（`attnumlist`）、每列的类型与 I/O 函数（输入函数、输出函数、元素类型）、`TupleDesc`、目标关系与 `ResultRelInfo`、以及进度计数与内存上下文。格式例程由 `CopyFromRoutine`/`CopyToRoutine` 函数表表示 —— 每个格式（text、CSV、binary、JSON）有一组函数（如 `NextCopyFrom` 的文本解析、`CopyOneRowTo` 的输出格式化等）。`BeginCopyFrom`/`BeginCopyTo` 根据 `ProcessCopyOptions` 得到的格式选择对应例程，之后的解析/输出都走这些函数指针。

### 关键选项与枚举

`CopyFormatOptions` 涵盖：`format`（text/csv/binary）、`freeze`、`delim_char`、`null_print`、`quote_char`、`escape_char`、`header_line`、`force_quote`、`force_not_null`、`force_null`、`binary`、`on_error`（stop/ignore）、`log_verbosity`、`encoding`、`default` 等。`CopySource`/`CopyDest` 枚举区分『来自/去向哪里』：文件/程序、前端管道、回调。`CopyInsertMethod` 枚举区分批量插入的方式（`CIM_SINGLE`、`CIM_MULTI`、`CIM_MULTI_CONDITIONAL` 等）。还有进度上报用的回调（`progress_callback`），按行/按字节报告进度。

### `CopyFromStateData` 与 `CopyToStateData` 的字段

`CopyFromState` 是「读」方向的状态对象，字段分成几组：来源（`copy_file` 的 `FILE *` / 管道程序 / 前端管道，以及读入缓冲 `input_buf`、`raw_buf`、`line_buf` 等）；格式选项（`opts`，即 `CopyFormatOptions`）；列相关（`attnumlist`、`attnamelist`、`attnums`/`attinmetadata`：每列的输入函数、类型 OID、元素类型等）；目标（`rel`、`rel_desc`、`ResultRelInfo`、`rte`、`proute` 等）；默认值（`defaults` 一个 `ExprState` 数组，用于未在列清单里的列，以及 `defmap`）；过滤（`whereClause` 即 `ExprState` 及其相关的 `where_attrs`）；软错误相关（`escontext` 一个 `ErrorSaveContext`、`domain_with_constraint` 数组）；以及进度与计数（`processed`、`excluded`、`rejected`、`num_defaults` 等）和内存（`copycontext`、`tmpcontext`）。`CopyToState` 是「写」方向的状态：输出的目标（文件句柄/管道/前端管道）、输出缓冲（`fe_msgbuf` 或 `out` 的 StringInfo）、格式选项、列相关（`attnumlist`、每列的输出函数）、以及源：若为表形式则有 `rel`/`RelOptInfo` 相关的扫描信息，若为查询形式则有 `QueryDesc`（交给 `ExecutorRun` 产生行）。

### 批量插入用的「槽位数组」与 `MultiInsertState`

当 `CopyInsertMethod` 选择批量方式时，`CopyFrom` 会建立 `MultiInsertState`（`CIM_MULTI`）或逐分区的 `MultiInsertState` 数组（`CIM_MULTI_CONDITIONAL`）：里面有一个槽位数组（`slots[]`，每个分区或每个条件一个）、一个 `MultiInsertBuffer`（攒批的缓冲）、以及该分区/表的 `ResultRelInfo`。每读一行就把它填进对应槽位（`ExecClearTuple`、写 `tts_values`/`tts_isnull`、`ExecStoreVirtualTuple`）；攒够一批（`MAX_BUFFERED_TUPLES` 之类的阈值）就调 `table_multi_insert` 一次性插入，然后清空缓冲继续。这种「攒一批再一次插入」就是 COPY 比逐行 INSERT 快的主要原因之一 —— 单行插入每次都要走一遍执行器的插入流程与索引维护，而批量插入可以按表 AM 的接口优化。

### `WHERE` 过滤与分区路由在哪里发生

`COPY FROM ... WHERE` 的过滤发生在「行已从文本解析成元组之后、插入之前」：`CopyFrom` 用 `ExecQual` 对 `whereClause` 求值，不通过就计入 `excluded` 并跳过。若目标是分区表，`ExecFindPartition` 在此之前或之后（取决于实现顺序）确定这一行应该去哪个分区；若 `CIM_MULTI_CONDITIONAL`，每行先经过分区路由，再进入对应分区的缓冲。这一连串的顺序（解析 → 默认值/约束 → WHERE → 路由 → 批量缓冲 → 插入）决定了 COPY 中各类错误的报告时机与行号计算。

## 机制是什么


COPY 是一条 utility 命令（分派见 j03），但它有自己的一套执行骨架：入口 `DoCopy` 只做**决策**——源是表还是查询、去向是文件/程序/前端管道、要什么格式、要不要过滤；真正的搬运分别落在 `copyfrom.c`（读）与 `copyto.c`（写）两个方向上。

模式维度有三条互相正交的轴。**数据来源/去向**有三种：`CopySource`/`CopyDest` 枚举里的 `COPY_FILE`（服务器本地文件，或用 `popen` 拉起的外部程序）、`COPY_FRONTEND`（走前后端协议管道，客户端与应用服务器之间传数据）、`COPY_CALLBACK`（由调用方提供的回调函数供数据，扩展与并行场景用）。**数据格式**有三种：`CopyFromGetRoutine`/`CopyToGetRoutine` 在 text、CSV、binary 之间选一套例程，COPY TO 另有 JSON。**方向**是 FROM（读入表）与 TO（导出）。三个轴的正交性体现在：`DoCopy` 先定方向与源，再由 `BeginCopyFrom`/`BeginCopyTo` 依据选项定格式例程，最后由例程把具体字节解析/生成。

本域**不负责**：COPY 语句的语法与选项解析成语法树（解析阶段完成）、权限判定算法本身（ACL 在 G 组）、以及 `COPY FROM` 之后的并发可见性语义——写进去的行仍受普通事务与 MVCC 规则约束，COPY 没有额外的可见性保证。它与执行器的关系是：COPY TO 查询形式会构造一个 `DestReceiver` 并驱动 `ExecutorRun`，COPY FROM 则借用执行器的索引维护与约束检查机制但不经过计划树。

COPY 的架构是「入口做决策，例程做搬运」。`DoCopy` 是决策者：根据 `CopyStmt` 判断方向（`is_from`）、源/目标（文件、程序、前端管道、回调）、格式（text/CSV/binary/JSON）、是否有列清单、是否有 `WHERE`、是否有 `FREEZE` 或 `ON_ERROR` 等选项；同时完成权限检查、打开目标关系与加锁、准备权限位与 `WHERE` 表达式、处理行级安全的岔路。之后它把工作交给两个方向各自的实现：`copyfrom.c` 的 `BeginCopyFrom` + `CopyFrom`（读取与插入）或 `copyto.c` 的 `BeginCopyTo` + `DoCopyTo`（读取与输出）。格式的差异被抽象为一组函数表（例程），由 `CopyFromGetRoutine`/`CopyToGetRoutine` 依据格式选择。COPY 还与执行器有联系：`COPY (SELECT ...) TO` 走执行器来产生结果行，`COPY FROM` 则复用执行器的 `EState`/`ResultRelInfo`/索引维护/约束检查来完成插入，但不走计划树。

## 怎么实现的


1. `DoCopy` 的第一件事是**权限闸门**：只要目标不是管道（`filename == NULL`），就要求对应角色——`is_program` 时要 `pg_execute_server_program`，COPY FROM 文件要 `pg_read_server_files`，COPY TO 文件要 `pg_write_server_files`；走 stdin/stdout 管道则不需要额外角色，提示信息里也明说「任何人可以 COPY 到 stdout 或从 stdin 读」。
2. 表形式时 `DoCopy` 用 `table_openrv` 打开并加锁，锁模式按方向取：FROM 用 `RowExclusiveLock`，TO 用 `AccessShareLock`。它把关系挂到 `ParseNamespaceItem` 上，填 `perminfo->requiredPerms`（FROM 是 `ACL_INSERT`，TO 是 `ACL_SELECT`），再用 `CopyGetAttnums` 得到要处理的列号，把它们并入 `insertedCols`/`selectedCols` 后交给 `ExecCheckPermissions`。
3. `COPY ... WHERE` 的处理在 `DoCopy` 内完成语义准备：`transformExpr` 配 `EXPR_KIND_COPY_WHERE` 做表达式变换，再 `coerce_to_boolean` 强制布尔语义、`assign_expr_collations` 定排序规则、`pull_varattnos` 收集引用到的列。系统列被显式拒绝（`attno < 0`），生成列也被拒绝，因为筛选发生时这两类列还没算出来。最后 `eval_const_expressions` → `canonicalize_qual` → `make_ands_implicit` → `fix_opfuncids` 把条件规整成标准的 AND 列表。
4. 行级安全走岔路：`check_enable_rls` 返回 `RLS_ENABLED` 时，COPY FROM 直接报错（提示改用 INSERT）；COPY TO 则被改写成一条 `SELECT`——构造 `SelectStmt` + `RangeVar`，其中 `inh` 标志只在源是分区表时置真（普通表要 `ONLY`，分区表要带上子表），并把关系关掉但保留锁，等查询式 COPY 时再打开。
5. `BeginCopyFrom` 建立 `CopyFromState`：`palloc0_object(CopyFromStateData)` 后切进一个新的 `AllocSetContextCreate(CurrentMemoryContext, "COPY")`，源码注释说明这是为了避免一条查询里反复 COPY 造成内存泄漏。`ProcessCopyOptions` 把语法树上的选项解析成 `CopyFormatOptions`，`CopyFromGetRoutine` 选出 text/CSV/binary 例程，`CopyGetAttnums` 生成列清单。`FORCE_NOT_NULL`/`FORCE_NULL` 的列名清单被转成按列的 bool 数组，并校验被点名的列确实在 COPY 的列清单里，否则报错。
6. `ON_ERROR` 不是 stop 时，`BeginCopyFrom` 建立 `ErrorSaveContext` 做**软错误捕获**；若取 `SET_NULL`，还要额外准备 `domain_with_constraint` 数组——因为 `ExecConstraints` 不检查 domain 约束，带约束的 domain 的空值检查必须提前到字符串转 datum 的阶段做。
7. `BeginCopyFrom` 再为每一列取输入函数与元素类型（`in_functions`/`typioparams`），并对不在列清单里的列取列默认值：`build_column_default` → `expression_planner` → `ExecInitExpr`，默认值表达式初始化在 copycontext 里。
8. `CopyFrom` 的准备工作先做目标合法性检查：目标必须是普通表、外表、分区表，或者带 `INSTEAD OF INSERT` 行触发器的对象；视图、物化视图、序列分别报专门的错误。`COPY FREEZE` 有三重限制——不能在分区表和外表上做（源码说分区表只是「还没打开各分区判断优化是否适用，开销可能不小」），要求表是在当前子事务里创建或 truncate 的，并且此前没有已注册快照或待决 portal，否则报「因为先前的事务活动」。
9. `CopyFrom` 复用执行器的插入机制：`CreateExecutorState` → `ExecInitRangeTable` → `ResultRelInfo` → `CheckValidResultRel` → `ExecOpenIndices`，再造一个 `ModifyTableState` 让 FDW 有地方初始化。批量插入方式由 `CopyInsertMethod` 决定，源码逐条列出了必须退回单行插入的情形：目标有 BEFORE 或 INSTEAD OF 行触发器（触发器可能查询正在插入的表，必须能看见已处理过的行）、FDW 不支持批处理、分区表上有语句级 INSERT 触发器、列默认值里含 volatile 表达式（同样可能回查目标表）、`WHERE` 子句里含 volatile 函数。分区表用中间档 `CIM_MULTI_CONDITIONAL`，等真正定位到某个分区后再按该分区的触发器与 FDW 能力决定。
10. `CopyFrom` 的主循环每轮先 `ResetPerTupleExprContext` 回收上一行的表达式内存，切到 per-tuple 上下文调 `NextCopyFrom` 取下一行；`ON_ERROR IGNORE` 时若本行出了软错误就跳过本行、累加错误计数并更新进度视图，超过 `REJECT_LIMIT` 则报错终止。行被存成虚拟元组后，先过 `WHERE` 过滤（被过滤的行计入 `PROGRESS_COPY_TUPLES_EXCLUDED`），再由 `ExecFindPartition` 决定落到哪个分区，最后按插入方式写入。错误定位靠挂在 `error_context_stack` 上的 `CopyFromErrorCallback`，它能报出当前行号、列名与列值。
11. `BeginCopyTo` 先校验源：`relkind` 必须是普通表，视图、物化视图、外表、序列分别报错并提示改用 `COPY (SELECT ...) TO`；分区表则用 `find_all_inheritors` 收集所有子表，逐个检查是否是外表、是否在恢复期不可访问，并剔除本身还带分区的中间节点。恢复期访问临时表或 unlogged 表直接报错。
12. `DoCopyTo` 的协议侧：只有「管道 + 输出目的地是远端」时才走前端协议，先 `SendCopyBegin` 发 `CopyOutResponse` 消息（整体格式 + 逐列格式；JSON 格式固定报告 1 列文本格式，因为每个 `CopyData` 消息装的是一整个 JSON 对象），结束时 `SendCopyEnd` 发 `CopyDone`。数据先攒进 `fe_msgbuf`，到行尾才真正写出或发出一条 `CopyData`。
13. `DoCopyTo` 的数据侧分两路：源是表时 `CopyRelationTo` 直接顺序扫描；源是查询时构造 `DestReceiver`（`CreateCopyDestReceiver`）并 `ExecutorRun`，元组由接收器回调送出。分区表逐分区扫描，并用 `build_attrmap_by_name_if_req` 把分区行转换成根表的行类型，因为分区列顺序可能与根表不同。每行在独立的 `rowcontext` 里求值后整体重置，源码说明这样比逐个 `pfree` 更快，也能兜住数据类型输出函数内部的泄漏。

实现上几个值得注意的地方：**内存上下文**：`BeginCopyFrom`/`BeginCopyTo` 都会创建一个名为 `"COPY"` 的 AllocSet 上下文，专门用于 COPY 期间的分配，注释说明这是为了避免一条查询里反复 COPY 造成内存泄漏。**批量插入的选择**：`CopyInsertMethod` 逐条列出了必须用单行插入的例外（触发器的可见性、FDW 的能力、分区表的语句触发器、volatile 默认值、volatile 的 WHERE），其他情况用表 AM 的 multi-insert；对分区表它用 `CIM_MULTI_CONDITIONAL`，等定位到某个分区后再看那个分区的情况。**WHERE 的语义准备**：在 `DoCopy` 里做表达式变换（`transformExpr`）+ 强制布尔 + collation 赋值 + 收集引用列 + 常量折叠 + 规范化为 AND 列表；并明确拒绝系统列与生成列（因为筛选发生在它们产生之前）。**错误的定位与软错误**：错误上下文回调 `CopyFromErrorCallback` 给出当前行号/列名/列值；`ON_ERROR` 非 stop 时用 `ErrorSaveContext` 捕获软错误并跳过行（`domain_with_constraint` 数组用于处理 `ExecConstraints` 不检查 domain 约束的细节）。**RLS 的岔路**：若表有行级安全，`COPY FROM` 直接报错（必须用 INSERT 走 RLS 的检查），`COPY TO` 则改写成一条 `SELECT`（这样 RLS 对 SELECT 的策略会生效）。

## 一次操作里数据怎么变




看一次 `COPY t FROM STDIN WITH (FORMAT csv, HEADER true)` 的完整流程。

客户端发出 `COPY` 命令（一条 Query 消息里的 SQL），解析后是一个 `CopyStmt`（`is_from = true`、`filename = NULL` 表示 stdin、`options` 里是 CSV 与 HEADER 等）。`DoCopy` 先过权限闸门：源是管道（不是服务器文件），因此不需要额外角色，只要对表 `t` 有 `INSERT` 权限。它 `table_openrv` 打开 `t`（`RowExclusiveLock`），把要插入的列收集进 `perminfo` 交给 `ExecCheckPermissions`。因为是从前端读数据，`copyfrom.c` 的 `BeginCopyFrom` 会设置好输入来源（从 `stdin` 的协议 CopyData 里读），并按格式选项建立 CSV 的解析例程、处理 HEADER（跳过第一行作为列名）等。

随后进入 `CopyFrom` 的准备：检查目标合法性（`t` 是普通表）、建立 `EState` 与 `ResultRelInfo`、打开索引（`ExecOpenIndices`），决定插入方式（假设没有触发器/volatile 默认值 → 批量 `CIM_MULTI`）。然后主循环开始：`NextCopyFrom` 从协议输入里读出一段文本（可能是从多个 CopyData 消息里拼出来的），CSV 例程按分隔符拆成字段、按列的类型输入函数（如 `int4in`、`textin`）把字符串转换成 Datum；组出一个虚拟元组（`ExecStoreVirtualTuple`）。如果有 `WHERE`，先求值过滤；如果 `t` 是分区表，`ExecFindPartition` 确定分区；然后按批量方式交给表 AM 的 multi-insert（或单行插入）。

循环期间，客户端持续发 `CopyData` 消息，`CopyFrom` 从协议缓冲里读取；服务端也可以发一些进度信息。当客户端发来 `CopyDone`，`CopyFrom` 结束，报告插入的行数。出错时（例如某行类型转换失败），如果 `ON_ERROR` 是 `stop`，则整个 COPY 失败、事务被中止；如果是 `ignore`，则跳过该行、记录错误数，继续处理后续行直到超过 `REJECT_LIMIT`。

### 另一种读法：`COPY (SELECT ...) TO` 的数据怎么流

如果是查询形式（`COPY (SELECT … FROM t WHERE …) TO STDOUT`），`BeginCopyTo` 做的不是「打开一张表按列取数」，而是先把这条查询（经分析、重写、规划）变成一个 `QueryDesc`，然后 `DoCopyTo` 里会 `ExecutorStart(qdesc)`、`ExecutorRun(qdesc, ForwardScanDirection, 0, ...)`，并让它的 `dest` 指向 `copyto` 提供的 `DestReceiver`。这个 `DestReceiver` 的 `receiveSlot` 收到执行器的每个结果元组，就把它按所选格式（text/CSV/binary）格式化后写进输出缓冲。这就是 `COPY (SELECT …) TO` 与 `COPY table TO` 的本质不同：前者数据来自执行器的计划执行（要走规划、可能用到索引、可以带 `WHERE`/`JOIN`/聚合），后者数据来自对表的直接取列（不走计划，只是按列清单把每一行格式化）。

## 边界与常见误解




- **误解：COPY 是一条「绕过事务与 MVCC」的高速通道。** 不是。COPY FROM 插入的行仍然遵循普通的事务与可见性规则：它在当前事务内写入，提交之前对别的会话不可见；失败则回滚。它的「快」只来自批量化（解析与插入的流水线化）以及省去计划执行。
- **误解：用 `COPY FROM` 读服务器文件、或 `COPY TO` 写服务器文件，普通用户也能做。** 需要相应的角色权限：读文件要 `pg_read_server_files`，写要 `pg_write_server_files`，执行程序要 `pg_execute_server_program`。只有走 stdin/stdout 的管道形式不需要这些角色 —— 因为数据是经过客户端连接的。
- **误解：COPY 可以往视图里写。** 只能往普通表、外表、分区表，或带 `INSTEAD OF INSERT` 行触发器的对象写；其它（视图、物化视图、序列）会报错。
- **误解：`COPY ... FREEZE` 随时可用。** 它有严格限制：不能用于分区表和外表；目标表必须是在当前子事务内创建或 truncate 的；并且此前不能有已注册的快照或待决的 portal。因为它把插入的行标为已冻结，前提是这些行所在的页对任何并发事务都不可见。
- **误解：COPY 总是批量插入。** `CopyInsertMethod` 会在以下情况退回单行插入：目标有 BEFORE/INSTEAD OF 行触发器（触发器可能查询正在插入的表，需要能看见已经处理过的行）、FDW 不支持批处理、分区表上有语句级 INSERT 触发器、列默认值含 volatile 表达式、`WHERE` 子句含 volatile 函数。
- **误解：`ON_ERROR IGNORE` 会无限地忽略错误。** 超过 `REJECT_LIMIT` 就会报错中止。
- **误解：`COPY (SELECT ...) TO` 也走 `COPY table TO` 的路径。** 不是。查询形式会构造一个 `DestReceiver`、驱动 `ExecutorRun` 来取结果；表形式则直接按列取数并格式化。
- **误解：对分区表 `COPY TO` 只导出父表本身的行。** 它用 `find_all_inheritors` 收集所有子表一起导出（并会剔除本身还带分区的中间节点）。
- **边界**：本页讲 COPY 的执行骨架（`DoCopy`、状态、格式例程、读写的循环）与它的取舍。语法与选项解析、ACL 判定算法、并发可见性语义、执行器内部计划执行都不在本页。

## 关键取舍

- 源码事实：`CopyFrom` 在多种情况下把批量插入降级为单行插入（`CIM_SINGLE`），每一条降级理由都写在源码注释里，核心是「触发器或 volatile 默认表达式可能查询正在插入的表」。架构推论：放弃批处理带来的吞吐，换取触发器语义正确；批量路径下已准备但未插入的行对触发器不可见，触发器据此做出的决定就会与逐行插入时不同。代价是带 BEFORE 触发器的表 COPY 速度显著下降。
- 源码事实：分区表使用中间档 `CIM_MULTI_CONDITIONAL`，源码注释解释各分区的 `ResultRelInfo` 只在真正要往该分区插第一行时才初始化，所以分区级判断只能推迟到那时。架构推论：把判断推迟换取不预先打开全部分区；替代方案（预先打开所有分区决定）会让小批量 COPY 也付出打开全部分区的开销。
- 源码事实：`COPY FREEZE` 在分区表上直接报错，源码给出的理由是「我们还没有打开各分区来判断这个优化是否适用，可能开销相当大；而且最终可能只路由到少数几个分区」。架构推论：放弃「小表批量导入免 freeze」的收益，换取实现简单与语义正确；替代方案（逐分区判断并施加 freeze）需要把冻结语义扩展到分区路由路径，风险更高。
- 源码事实：`COPY FROM` 不支持行级安全策略，直接报「COPY FROM not supported with row-level security」并提示改用 INSERT。架构推论：放弃 COPY 的批量吞吐换取策略语义正确；替代方案（把 COPY FROM 改写成 INSERT 循环）会丢掉 COPY 独有的批量插入优化，实际吞吐未必更好。
- 源码事实：COPY TO 的前端协议模式只在「管道且目的地是远端」时才发 `CopyOutResponse`/`CopyDone` 消息，写文件或写程序时不发。架构推论：协议消息只服务于前端管道这一条路径，让文件与程序路径不背协议负担；代价是同一条 COPY 语句在两种目的地下行为不同，错误处理也要分开。
- 源码事实：`DoCopy` 在 RLS 生效时把 COPY TO 改写成 `SELECT`，且对分区表把 `RangeVar` 的 `inh` 置真、对普通表用 `ONLY`。架构推论：用「改写成查询」复用现有查询路径的策略过滤与分区展开，换取 COPY 与普通查询在可见性上完全一致；代价是 COPY TO 失去直接顺序扫描表的简单路径，要多走一层计划与执行器。
- 源码事实：`BeginCopyFrom` 为每次 COPY 建独立的 `AllocSetContext`，`DoCopyTo` 为每一行建 `rowcontext` 并整体重置。架构推论：用上下文批量回收代替逐对象 `pfree`，换取输出/输入函数内部不可控分配的兜底能力与更好的速度；替代方案（逐个 `pfree`）一旦数据类型函数自己分配了内存就会泄漏或需要逐个追踪。

## 源码落点


| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `src/backend/commands/copy.c` | `DoCopy` | COPY 入口决策层：角色权限闸门、按方向选锁模式与所需 ACL、准备 `WHERE` 条件（拒绝系统列与生成列）、按 RLS 是否启用决定报错还是改写成 `SELECT`、最后分派到 `BeginCopyFrom`/`CopyFrom` 或 `BeginCopyTo`/`DoCopyTo`。 |
| `src/backend/commands/copyfrom.c` | `BeginCopyFrom` | 读方向的初始化：建立独立的 COPY 内存上下文、解析格式选项、选定 text/CSV/binary 例程、生成列清单并展开 `FORCE_NOT_NULL`/`FORCE_NULL` 标志、为 `ON_ERROR` 建软错误捕获上下文、取每列的输入函数与列默认值表达式。 |
| `src/backend/commands/copyfrom.c` | `CopyFrom` | 读方向的主循环：校验目标类型与 `COPY FREEZE` 前提、复用执行器的 `ResultRelInfo` 与索引维护、按触发器/FDW/volatile 表达式决定批量插入档位、逐行读取、过滤、分区路由与写入，并用 `CopyFromErrorCallback` 定位报错行。 |
| `src/backend/commands/copyto.c` | `BeginCopyTo` | 写方向的初始化：校验源关系种类、分区表收集子表并逐个检查、解析格式与编码选项、构造查询形式的 `DestReceiver` 与 `QueryDesc`、展开 `FORCE_QUOTE` 标志。 |
| `src/backend/commands/copyto.c` | `DoCopyTo` | 写方向的主循环：需要时发前端协议 `CopyOutResponse`/`CopyDone`、表源逐分区顺序扫描并转换行类型、查询源驱动 `ExecutorRun`、每行在独立上下文中求值后整体重置。 |

- `src/backend/commands/copy.c`：`DoCopy`、`CopyGetAttnums`、`ProcessCopyOptions`。
- `src/backend/commands/copyfrom.c` / `copyfrom_internal.h`：`BeginCopyFrom`、`CopyFrom`、`NextCopyFrom`、`CopyFromErrorCallback`、`CopyInsertMethod`。
- `src/backend/commands/copyto.c` / `copyto_internal.h`：`BeginCopyTo`、`DoCopyTo`。
- `src/backend/commands/copyfromparse.c`：文本/CSV 的解析例程（`NextCopyFrom` 的分格式实现）。
- `src/backend/commands/copyformat.c`：字段的转义/引用等格式化函数。
- `src/backend/executor/execReplication.c`：`ExecSimpleRelationInsert` 等「按行插入」的执行器侧支持。

## 与主核 / AI 的关系


主核 `engine/db` 有自己的批量导入路径，但形态与 COPY 不同：它是引擎内建的向量化导入与 blob 批量写入，不存在「三种来源 × 三种格式 × 两个方向」的选项矩阵，也没有前后端协议管道这一维。可借鉴的是 COPY 把「方向决策」与「格式例程」分层——用一张 `CopyFromRoutine`/`CopyToRoutine` 函数表把 text/CSV/binary 的差异关进例程里，外层流程只依赖例程签名；不要把 PostgreSQL 的 `CopyFormatOptions` 选项集、`COPY FREEZE` 前提或 `CopyInsertMethod` 降级判据当作主核已有的导入语义。

COPY 是「批量数据的格式化导入导出」：它把「数据格式的解析/生成」与「行的插入/读取」解耦，让同一套插入机制可以在批量（multi-insert）与逐行两种模式下工作，并处理了触发器、volatile、RLS、分区等会让批量失效的语义问题。对自研内核的启发是：批量导入要快，就不能每条都走「解析 → 规划 → 执行」；但「快」的前提是不能破坏用触发器/默认值/行级安全表达的语义 —— 遇到这些要么退回单行、要么显式拒绝。

## 参考


- [PostgreSQL 文档：COPY](https://www.postgresql.org/docs/current/sql-copy.html) —— 说明 COPY 的语法面与三种来源/去向形态，与 `DoCopy` 的决策项相对应。
- [PostgreSQL 文档：psql 的 \copy](https://www.postgresql.org/docs/current/app-psql.html) —— 说明 `\copy` 与服务端 COPY 的差别，对应「管道模式不需要额外角色」这一事实。
- [PostgreSQL 官方源码：COPY 命令入口](https://github.com/postgres/postgres/blob/master/src/backend/commands/copy.c) —— 支撑权限闸门、锁模式、RLS 分支的实现事实。
- [PostgreSQL 官方源码：COPY FROM 实现](https://github.com/postgres/postgres/blob/master/src/backend/commands/copyfrom.c) —— 支撑批量插入降级判据、软错误处理与 `COPY FREEZE` 前提的事实。
- [PostgreSQL 官方源码：COPY TO 实现](https://github.com/postgres/postgres/blob/master/src/backend/commands/copyto.c) —— 支撑前端协议消息与分区行类型转换的事实。

- [PostgreSQL 源码：copy.c](https://github.com/postgres/postgres/blob/master/src/backend/commands/copy.c)
- [PostgreSQL 文档：COPY](https://www.postgresql.org/docs/current/sql-copy.html)
- [PostgreSQL 源码：copyfrom.c](https://github.com/postgres/postgres/blob/master/src/backend/commands/copyfrom.c)


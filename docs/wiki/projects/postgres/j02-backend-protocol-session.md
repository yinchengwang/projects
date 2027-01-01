---
project: postgres
feature: backend-protocol-session
page_type: feature
schema_version: 2
refs:
  - path: src/backend/tcop/backend_startup.c
    symbols: [BackendMain, ProcessStartupPacket]
  - path: src/backend/tcop/postgres.c
    symbols: [PostgresMain, exec_simple_query]
---

# 后端协议与会话循环

<figure class="wiki-viz" data-viz="postgres-j02-backend-protocol-session" data-kind="flow-chart" data-title="后端协议与会话循环"></figure>

## 一句话职责


一个后端进程在握手阶段读出客户端的启动包并填充会话身份，之后进入消息循环，按 frontend 消息类型把 SQL 文本或 prepared-statement 指令送进相应的执行路径，并在每个消息边界维护错误恢复与 ReadyForQuery 语义。

讲后端会话的建立与驱动：启动包握手（协议版本/SSL/GSS/取消请求）、InitPostgres 前的准备、PostgresMain 的消息循环（simple 与 extended 协议）、以及每条 SQL 的事务与错误边界。

## 先讲个场景


客户端（`psql`、驱动、连接池）连到 PostgreSQL，第一步是发一个**启动包**：里面有协议版本、用户名、数据库名、一些运行时参数（`application_name`、`search_path`、`statement_timeout`…），有时还先发一个 SSL 请求问「能不能加密」。服务端在握手阶段要读出这些、决定是普通后端、walsender（复制连接）、还是仅仅来发一个取消请求（`pg_cancel_backend` 那种）。握手成功后，这个连接进入一个长循环：客户端每发一条消息（一条 SQL、或者「准备语句」「绑定参数」「执行」「同步」）服务端就读出它、处理它、把结果发回去。这个循环由 `PostgresMain` 驱动，是每个后端会话的主体。

这个循环里有两个层次值得分开看：**协议层**（消息格式与状态机：简单查询协议一整个 SQL 字符串；扩展查询协议把解析、绑定、执行拆成多步，支持参数、预备语句与多结果集）和**事务/错误边界**（消息之间的处理、出错时怎样中止事务并恢复到可以继续接收消息的状态）。本页讲这两件事，以及握手阶段：从 `BackendMain` 到 `ProcessStartupPacket`，到 `InitPostgres`，再到 `PostgresMain`。而一条 SQL 解析成什么、如何重写、如何规划、如何执行，以及 utility 命令（`CREATE TABLE`、`VACUUM` 等）内部怎么分派，都属于别的页。

## 数据结构长什么样



### `Port`：连接的协议状态

`Port` 是每个连接在服务端的数据结构，贯穿握手与会话：`sock`（客户端套接字）、`proto`（协商后的前端协议版本）、`user_name`/`database_name`（从启动包解析出）、`guc_options`（启动包里 `key=value` 的 GUC 列表）、`remote_host`/`remote_port`、`whereToSendOutput`（输出目标：远端客户端 `DestRemote`、普通文件、等等）、`sendReadyForQuery`/`doing_extended_query_message`/`ignore_till_sync` 这些协议状态、以及收发缓冲（`PqSendBuffer`、读消息用的 `PqCommMethods` 与缓冲）。`Port` 在整个连接期间存在，是「这个会话现在的协议状态」的全部载体。

### `MessageContext` 与 `PGPROC` 相关的会话状态

`MessageContext` 是一个专门的内存上下文：每读一条消息前它会清空（或在处理消息前重置），因此消息级分配（比如解析树）的生命周期与消息绑定，不会被带到下一条。会话还依赖 `PGPROC`（进程在共享内存里的登记：锁、事务 ID、等待 latch、`xmin` 等）与 `MyProcPort`（指向本连接 `Port`）。另外，协议的消息由首字节标识（`'Q'` = Query、`'P'` = Parse、`'B'` = Bind、`'E'` = Execute、`'D'` = Describe、`'C'` = Close、`'H'` = Flush、`'S'` = Sync、`'X'` = Terminate、`'d'`/`'c'`/`'f'` = CopyData/CopyDone/CopyFail…），每种消息的格式在 `protocol.h`/`pqformat.c` 里定义。

### 消息格式：类型字节、长度与内容

每个前端/后端消息都以一个「类型字节」开头（一个字符），后面跟一个 4 字节的长度（包含长度自身，不含类型字节），再后面是消息内容。`pq_getmessage` 按这个格式读取：先读类型字节，再读并校验长度（有最大上限，防止恶意包占满内存），然后读内容。简单查询消息 `'Q'` 的内容只是一个以 NUL 结尾的 SQL 字符串；扩展查询的 `Parse` 消息内容包含语句名、查询字符串、参数类型 OID 列表；`Bind` 包含 portal 名、语句名、参数格式、参数值数组、结果格式；`Execute` 包含 portal 名与「最多返回多少行」（0 表示不限，用于游标式分批取）；`Describe` 指明要描述的是 statement 还是 portal。后端的回复同样按类型分发：`'T'` RowDescription、`'D'` DataRow、`'C'` CommandComplete、`'Z'` ReadyForQuery、`'E'` ErrorResponse、`'N'` NoticeResponse、`'S'` ParameterStatus、`'K'` BackendKeyData（发送 cancel key）、`'1'` ParseComplete、`'2'` BindComplete、`'3'` CloseComplete、`'n'` NoData、`'I'` EmptyQueryResponse、`'A'` NotificationResponse、`'d'` CopyData 等。

### 会话级标志与 `BackendKeyData`

在握手成功、进入会话后，服务端会发一个 `BackendKeyData` 消息，里面有该后端的 PID 与一个随机生成的 **cancel key**。客户端要取消这个查询（`PQcancel`）时，会另开一个连接发送带 (PID, cancel key) 的 `CANCEL_REQUEST_CODE` 包；服务端（`BackendInitialize`/`ProcessCancelRequestPacket`）查到自己进程表里有匹配的 PID+key，就向那个后端发信号（`SIGINT`）。`cancel key` 是防伪造的凭据：只有拿到它的客户端才能取消对应后端的查询。会话里还有一组标志控制协议行为：`send_ready_for_query`（这一轮结束时是否要发 `ReadyForQuery`）、`doing_extended_query_message`（是否正在处理一批扩展协议消息）、`ignore_till_sync`（出错后丢弃消息直到 `Sync`）、`whereToSendOutput`（输出到哪）、`DoingCommandRead`（是否正在等命令/可被中断）。

### 会话里的 prepared statement 与 portal

扩展查询协议依赖两类会话级对象：**prepared statement**（由 `Parse` 建立，保存「解析分析后的语句」；`PreparedStatement` 结构里有语句名、源 SQL、分析树、查询树（`Query`）、以及该语句的参数类型列表）和 **portal**（由 `Bind` 建立，保存「某个 prepared statement 带着具体参数值的执行实例」；`Portal` 里有 plan、参数值、结果接收器、游标位置、状态等）。这里有一个容易混淆的点：`Execute` 执行的是 portal，一个 prepared statement 可以绑定出多个 portal（不同的参数、不同的结果格式），portal 的生命周期通常随它所在的事务结束或显式 `Close` 结束。会话里的 prepared statement 默认在会话结束前一直存在（除非被 `DEALLOCATE` 或重名覆盖），而 portal 除非是 WITH HOLD 游标，否则事务结束即销毁。

### 解析消息里的语句名与 portal 名

`Parse` 消息中的语句名可以为空字符串 —— 这表示「未命名语句」，每个会话只有一个，下一次未命名的 `Parse` 会覆盖它；`Bind` 的 portal 名同理。`Describe` 有一个类型字节来区分「描述 prepared statement」还是「描述 portal」。这些是协议层面的命名约定，直接决定了 `psql`、JDBC 驱动等如何组织自己的语句缓存。

## 机制是什么


会话建立分为两段：`BackendMain` 是 postmaster fork 出的子进程入口，它先做**不依赖共享内存**的初始化并收取启动包；成功后才 `InitProcess()` 建立 `PGPROC`，再交给 `PostgresMain` 完成数据库/角色认证后的正式会话。因此 `ProcessStartupPacket` 运行时的目标是填出一个完整的 `Port`：协议版本（`port->proto`）、用户名、数据库名、`options` 中的命令行 GUC、其它 GUC 键值（含 `application_name`）以及是否请求复制连接。

握手还负责协议层的选择：客户端可以在正式启动包之前插入 SSL 请求或 GSSENC 请求，服务端以单字节应答支持/不支持，接受后重新读包；取消请求是另一类特殊包，它不建立会话，而是把目标 PID 与 cancel key 交给 `BackendInitialize` 后续派发。所有这些“特殊码 vs 真协议版本”的分流都发生在**同一个长度前缀包里**，非法长度或非法布局直接终止连接。

`PostgresMain` 是会话期主循环。它在一份 `MessageContext` 里逐条读消息首字节并分派：`Query` 走 simple 协议（整串 SQL 一次交给 `exec_simple_query`），`Parse`/`Bind`/`Execute` 走 extended 协议（分别建立 prepared statement、portal 与执行），`Describe`/`Close`/`Flush`/`Sync` 处理元数据与批次边界，`Terminate`/EOF 结束进程。本页只讲“握手 + 消息循环 + 每条 SQL 串的事务/错误边界”；解析、重写、计划与执行器的内部结构属于各自机制页，utility 命令内部的分派属于命令执行页。

握手阶段与正式会话有一个明显的分界：`PostgresMain` 开始之前，这个进程已经完成了「读启动包、决定是哪个数据库/用户、是否 walsender、做认证、`InitPostgres`」；进入 `PostgresMain` 之后，它进入一个「读消息—处理—回复」的循环。协议层有两条路径：simple 协议（`Query` 消息，一条消息里可能包含多条 SQL，默认在一个隐式事务块里一起执行）与 extended 协议（`Parse` 准备语句、`Bind` 绑定参数到 portal、`Execute` 执行、`Sync` 结束一批、`Describe`/`Close` 查看/释放）。两条路径最终都落到同一个「解析 → 分析 → 重写 → 规划 → 执行」的管线，只是 extended 把准备与执行分开，让同一个已准备好的语句能带着不同参数执行多次。错误处理是循环里最需要小心的地方：要发错误、中止当前事务、清理资源，并保证协议状态恢复到客户端可以继续发消息的位置（否则就要断开连接）。

## 怎么实现的


1. `BackendMain` 断言收到 `BackendStartupData` 且 `MyClientSocket` 有效；在 `EXEC_BACKEND` 平台上重新初始化 SSL（失败只记日志并继续，以免所有连接都不可用）。随后 `BackendInitialize` 完成网络侧准备：`ReserveExternalFD`、`pq_init` 建立 `Port`、把 `whereToSendOutput = DestRemote`（此后才能 ereport 给客户端）、做反向名字解析并记录 `remote_host`/`remote_port`、按 `log_connections` 记录 receipt。
2. `BackendInitialize` 在**触碰共享内存之前**安装 `process_startup_packet_die`（SIGTERM）与超时机制，并切换 `StartupBlockSig`；其设计前提是此时进程尚无外部状态需清理，所以超时/关停可以直接 `_exit`。收包后它检查 `canAcceptConnections` 给定的降级状态（dead-end 子进程只回错误就退出），再做认证与 `InitPostgres`。
3. `ProcessStartupPacket` 先单独读长度字的第一个字节，用以区分“完全没有数据”（静默关闭，常见于监控/端口扫描/SSL 拒绝后放弃）与“不完整长度字”（`COMMERROR`）；再做长度合理性检查（不小于协议版本字段、不超过 `MAX_STARTUP_PACKET_LENGTH`）。随后一次性读入整包并多分配一个字节置零，保证包内任意字符串都有 NUL 结尾。
4. 包首 4 字节被解释为协议版本或特殊请求码：`CANCEL_REQUEST_CODE` 交给 `ProcessCancelRequestPacket` 记录 PID 与 cancel key 后不在本连接继续；`NEGOTIATE_SSL_CODE`/`NEGOTIATE_GSS_CODE` 在未协商过该层时回单字节 `S`/`N`、`G`/`N`，接受则调用相应 secure 层并 `goto retry` 重新读包；每种协商只允许一次，若接受加密后发现缓冲区里仍有未加密数据，按协议违规 FATAL 处理（明确提示中间人风险）。
5. 真协议版本先 `FrontendProtocol = Min(proto, PG_PROTOCOL_LATEST)`（使后续 ereport 知道该用什么格式），再校验主版本号范围；然后按 v3 布局扫描 `name`/`value` 字符串对，把 `database`、`user`、`options`、`replication` 填入 `Port` 专用字段，`_pq_.` 前缀的协议选项只记录为“未识别”，其余一律当作 GUC 键值对成对压入 `port->guc_options`，并在遇到 `application_name` 时预先清洗保存。扫描必须正好在包尾的终止字节结束，否则 FATAL。
6. 包尾收尾：缺用户名直接 FATAL；缺数据库名则默认取用户名；两者都按 `NAMEDATALEN` 截断；若请求了 replication 但值不是 `database`，则置 `am_walsender` 并把 `MyBackendType` 改成 `B_WAL_SENDER`；非“连库的 walsender”会清空数据库名（流复制不需要库，逻辑复制需要）。
7. `PostgresMain` 按是否 walsender 选信号集（walsender 走 `WalSndSignals()`，普通后端装 SIGHUP/SIGINT/SIGTERM/SIGQUIT/SIGUSR1/SIGUSR2 等），`BaseInit()` 后解除阻塞；若输出目标是远端则生成随机 cancel key（协议版本 ≥ 3.2 用长 key），再由 `InitPostgres` 完成数据库与角色初始化。
8. 主循环用 `PG_exception_stack` 捕获 `ERROR`：进入错误块先 `disable_all_timeouts(false)` 并清 `QueryCancelPending`、复位读写状态与 `pq_comm_reset()`，然后 `EmitErrorReport()`、`AbortCurrentTransaction()`、`PortalErrorCleanup()`、释放 replication slot 与临时 slot、`FlushErrorState()`，再回到 `MessageContext`。若错误发生在 extended 消息处理中则 `ignore_till_sync = true`（跳过后续消息直到 `Sync`，且不提前发 ReadyForQuery）；若错误发生在读消息途中则 `pq_is_reading_msg()` 为真，直接 FATAL“protocol synchronization was lost”，因为已无法可靠定位下一条消息边界。
9. 每轮循环开头复位 `doing_extended_query_message`、清空 `MessageContext`、`InvalidateCatalogSnapshotConditionally()`；当 `send_ready_for_query` 为真时先把上一批输出 flush 掉，按事务状态置 `idle`/`idle in transaction`/`idle in transaction (aborted)` 并启动对应 idle 超时，空闲且不在事务块时处理 `notifyInterruptPending`（保证通知先于 ReadyForQuery 送达）、按 `pgstat_report_stat` 的返回值安排统计刷新超时，`ReportChangedGUCOptions()` 上报已变更 GUC，最后发 ReadyForQuery。
10. 随后禁用 `DoingCommandRead` 并 `CHECK_FOR_INTERRUPTS()`，处理 `ConfigReloadPending`，再按首字节分派。`Query` 消息提取字符串后：walsender 先试 `exec_replication_command`，未识别则退回 `exec_simple_query`；普通后端直接 `exec_simple_query`。`Parse`/`Bind`/`Execute`/`Describe`/`Close`/`FunctionCall` 在 walsender 上被 `forbidden_in_wal_sender` 拒绝；`Flush` 只在远端输出时 `pq_flush`；`Sync` 先 `EndImplicitTransactionBlock()` 再 `finish_xact_command()` 并置 `send_ready_for_query`；`CopyData`/`CopyDone`/`CopyFail` 按协议规范接受但忽略。
11. `exec_simple_query` 是 simple 协议的语句边界实现：`start_xact_command()` 开事务命令，`drop_unnamed_stmt()` 复用未命名 statement 语义，`pg_parse_query` 得到 raw parsetree 列表；多于一条时 `use_implicit_block` 使它们共享一个隐式事务块（历史行为：一条 Query 消息里的多条语句是一起提交的，除非里面出现事务控制语句）。
12. 逐条 parsetree 处理：先取 `commandTag`、`BeginCommand`；若事务已 abort 且该语句不是事务退出语句则直接报“commands ignored until end of transaction block”（必须在 parse analysis 前判断，否则访问数据库会失败）；再 `start_xact_command()`、必要时 `BeginImplicitTransactionBlock()`，若分析需要快照则 `PushActiveSnapshot(GetTransactionSnapshot())` 并分析/重写/计划，然后 `PopActiveSnapshot()`——源码明确不复用该快照执行，因为它是在给表加锁之前取的。
13. 每条语句建未命名 portal（`CreatePortal("", true, true)` 且 `visible = false`）、`PortalDefineQuery`、`PortalStart`、选定输出格式（text 默认，`FETCH` 到 binary 游标时用 binary）、建 `DestReceiver`，再 `PortalRun(... FETCH_ALL, true ...)` 并销毁 receiver 与 portal。最后一条 parsetree 之前先 `EndImplicitTransactionBlock()` 并 `finish_xact_command()`，使事务结束错误先于 command-complete 上报；中途遇事务控制语句也 `finish_xact_command()`；其余语句改用 `CommandCounterIncrement()` 并 `disable_statement_timeout()` 让超时按每条语句独立计时。
14. 每条 parsetree 发一次 `EndCommand`；空 parsetree 列表时发 `NullCommand`；按 `check_log_duration` 做时长日志。`PostgresMain` 在 `EOF`/`Terminate` 时把 `whereToSendOutput` 改成 `DestNone`（防止 ereport 再写客户端）后 `proc_exit(0)`，其余清理一律交给 `on_proc_exit`/`on_shmem_exit` 回调，源码注释明确禁止在该分支里堆叠逻辑，否则其它关停路径会漏调用。

实现上的要点：**启动包的读取**。`ProcessStartupPacket` 先单独读长度字的第一个字节，以区分「客户端静默关闭」与「只发了半截长度字」；长度做了上下界检查；读入后用多分配的一个字节保证字符串有 NUL 终止。包首的 4 字节是协议版本或特殊码（SSL/GSS/CANCEL），特殊码的处理是回复一个字节（同意/拒绝），同意加密时 `goto retry` 重新读。**GUC 选项**：除了 `database`/`user`/`options`/`replication` 这些专用字段，其余键值对被成对地存入 `port->guc_options`，会话初始化时会应用为 GUC 设置。**取消请求**：`CANCEL_REQUEST_CODE` 的包带上目标 PID 与 cancel key，`BackendInitialize` 会检查它是否与某个正在运行后端的 key 匹配，再给那个后端发信号。**消息循环的协议状态**：`doing_extended_query_message`、`ignore_till_sync`、`send_ready_for_query` 这些标志控制「是否处于扩展协议的一批中」「是否要丢弃到 Sync」「是否在下一轮开始时发 ReadyForQuery」。**错误处理**：`PG_exception_stack` 的长跳转回到循环顶部；错误块做清理并可能设置 `ignore_till_sync`；读消息途中出错则 FATAL。

## 一次操作里数据怎么变


看一次 `psql` 里执行 `SELECT 1;` 的协议层流程。

连接建立时客户端发回起点：如果服务端配置了 SSL，客户端先发 `SSLRequest`（一个长度前缀为 8、后跟特殊码的包）。`ProcessStartupPacket` 读到这个特殊码，回复一个字节 `'S'`（支持），于是客户端进行 TLS 握手，之后重新发送真正的启动包 —— 这一次 `ProcessStartupPacket` 再次运行（`goto retry`），读到的是协议版本 3 的包，于是解析其中的 `user`、`database` 与 GUC 键值对。包解析完，服务端进入认证（如 password 认证），成功后 `InitPostgres` 初始化数据库与角色，进入 `PostgresMain`。

在 `PostgresMain` 的循环里，首先它可能发一个 `ReadyForQuery`（告诉客户端「可以发消息了」）。`psql` 发出 `Query` 消息（首字节 `'Q'`），内容就是字符串 `SELECT 1;`。`PostgresMain` 读出消息后分派：普通后端调 `exec_simple_query`。它开始一个命令事务（`start_xact_command`）、解析 `SELECT 1;` 得到 raw parse tree、做分析（`parse_analyze`）、重写、生成计划、创建 portal 并执行（`PortalStart`/`PortalRun`），结果通过 `RowDescription`（列描述）、`DataRow`（一行数据）、`CommandComplete`（「SELECT 1」）发回客户端。因为这次没有显式的事务控制语句，语句结束时会 `finish_xact_command` 提交或结束这个（隐式的）事务，随后发一个 `ReadyForQuery`（状态 `'I'` = idle）。`psql` 显示结果并等待下一条输入。

若这条 SQL 执行时出了错（比如 `SELECT 1/0;`），`exec_simple_query` 里抛出的 `ERROR` 被 `PostgresMain` 的 `PG_exception_stack` 捕获：它发出一条 `ErrorResponse`，然后 `AbortCurrentTransaction()` 把当前事务中止、清理 portal、释放资源，最后回到循环顶部并再发一个 `ReadyForQuery`（这次是 `'E'`，表示事务已中止，直到收到 ROLLBACK 或新的事务控制语句）。如果是 extended 查询协议，出错后要等到 `Sync` 才恢复（`ignore_till_sync`），因为客户端在一条 `Sync` 之前发送的一组消息本是一个批次。

### 换一种方式：extended 协议的执行顺序

如果客户端走扩展协议，同样的 `SELECT $1::int + 1` 会被拆成几条消息。它先发 `Parse`（语句名、带 `$1` 的 SQL、参数类型），服务端在 `exec_parse_message` 里解析分析成 prepared statement（存进会话的 prepared statements 表）并回 `ParseComplete`；再发 `Bind`（portal 名、语句名、参数值 `"41"`、结果格式），`exec_bind_message` 把参数绑定进一个 portal 并回 `BindComplete`；再发 `Describe`（portal）得到 `RowDescription`；随后 `Execute` 让 portal 运行，服务端执行计划、回 `DataRow` 与 `CommandComplete`；最后发 `Sync`，服务端结束这一批、提交/结束隐式事务并发 `ReadyForQuery`。在这一批消息中间如果某步出错，服务端回 `ErrorResponse` 并置 `ignore_till_sync`，把后面直到 `Sync` 的消息都丢掉，等 `Sync` 之后才恢复发 `ReadyForQuery` —— 这样客户端不会把一个出错的批次里的剩余操作继续发下去。

## 边界与常见误解


- **误解：握手与认证期间，服务端可以随便向客户端发消息。** 不是。`BackendInitialize` 在做网络准备时（`pq_init`、设置输出目标）之后才设置 `whereToSendOutput = DestRemote`，并只有在 `pg_comm` 初始化好之后才能 `ereport` 给客户端。启动包阶段的控制流也刻意简单（超时直接 `_exit`）。
- **误解：一条 `Query` 消息里的多条语句各自提交。** 不是。如果一条 `Query` 消息包含多条语句（`SELECT 1; SELECT 2;`），它们默认共享一个**隐式事务块**一起提交，除非中间出现 `BEGIN`/`COMMIT`/`ROLLBACK` 等事务控制语句。
- **误解：SSL/GSS 协商可以反复进行。** 每种协商只允许一次；而且如果接受加密之后发现缓冲区里还有未加密的数据，会按协议违规上报（提示中间人风险）。
- **误解：出错之后直接继续下一条消息就行。** 并不总是。若错误发生在消息处理中途（例如 extended 协议里），后续消息要丢弃到 `Sync` 才算恢复；若错误发生在读消息的途中（消息边界已经被破坏），连接只能以 FATAL 终止。
- **误解：复制连接也是普通会话。** walsender 在握手时被识别出来（`replication` 参数），它的信号集、允许的消息都不同；很多普通后端的消息（Parse/Bind/Execute…）对它是被禁止的。
- **误解：`Port` 只是一个 socket。** 它保存了协议版本、用户名、数据库、GUC 选项、输出目标以及收发/状态等一整套连接级状态。
- **边界**：本页讲握手、消息循环与事务/错误边界。SQL 的解析、重写、规划、执行，以及 utility 命令内部如何分派，都在各自的页里。

## 关键取舍

- 源码事实：`BackendInitialize` 刻意在 `InitProcess()`（共享内存）之前完成收包，并只为该阶段安装 `_exit` 式 SIGTERM/超时处理。架构推论：让卡在启动包上的连接能被立即杀掉而无需回滚任何共享状态，代价是这段代码不能依赖共享内存、也不能复用常规后端清理路径；若先建 `PGPROC` 再收包，关停一个恶意/卡死握手就要走完整退出流程。
- 源码事实：`ProcessStartupPacket` 接受 SSL/GSS 协商后 `goto retry` 重读包，并显式检查协商后缓冲区残留数据；两种协商各只允许一次。架构推论：把“加密层协商”与“正式启动包”串在同一连接状态机上，可支持两种加密的任意尝试顺序，代价是重读逻辑与“接受后仍收到明文”必须作为协议违规处理，否则会掩盖中间人注入。
- 源码事实：extended 协议出错后置 `ignore_till_sync` 并抑制 ReadyForQuery，直到客户端发 `Sync`；若错误发生在读消息过程中则直接 FATAL。架构推论：批次语义要求客户端明确知道“这一批已被放弃”，跳过到 Sync 才能与客户端认知对齐；而读消息中途出错意味着消息边界已不可信，继续读可能把残片当新消息，因此只能断连。
- 源码事实：`exec_simple_query` 用 `use_implicit_block` 让一条 Query 消息里的多条语句共享隐式事务块，并在分析/计划后主动 `PopActiveSnapshot()`，不复用该快照执行。架构推论：前者维持历史语义（一条消息一个事务，除非显式事务控制），后者避免“先取快照后加锁”导致的可见性异常；两者都以放弃更细粒度的并发优化换取行为可预期。
- 源码事实：`Query` 消息在 walsender 上先走 `exec_replication_command`，失败才回落到 `exec_simple_query`；而 extended 消息在 walsender 上一律被拒。架构推论：复制连接复用同一消息循环可以少一套协议，但必须显式限制可用消息集合，否则客户端可能把普通 SQL 语义带进复制连接。

## 源码落点


| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `src/backend/tcop/backend_startup.c` | `BackendMain` | 后端子进程入口：先做不依赖共享内存的初始化与启动包收取，再建 `PGPROC` 并转交 `PostgresMain`。 |
| `src/backend/tcop/backend_startup.c` | `ProcessStartupPacket` | 解析长度前缀启动包，分流取消请求与 SSL/GSS 协商，并把协议版本、用户/库名、GUC 与复制标志填入 `Port`。 |
| `src/backend/tcop/postgres.c` | `PostgresMain` | 会话主循环：信号设置、`ERROR` 恢复块、ReadyForQuery/idle 状态维护，以及按 frontend 消息首字节分派。 |
| `src/backend/tcop/postgres.c` | `exec_simple_query` | simple 协议的语句边界实现：事务命令增删、隐式事务块、逐条 parsetree 走分析/计划/portal 执行并上报 command 完成。 |

- `src/backend/tcop/backend_startup.c`：`BackendMain`、`BackendInitialize`、`ProcessStartupPacket`、`ProcessCancelRequestPacket`。
- `src/backend/tcop/postgres.c`：`PostgresMain`、`exec_simple_query`、`exec_parse_message`、`exec_bind_message`、`exec_execute_message`、`exec_describe_statement_message`、`exec_sync_message`。
- `src/backend/tcop/pqcomm.c` / `src/backend/libpq/pqformat.c`：`Port` 与协议消息的读写（`pq_getmessage`、`pq_putmessage` 等）。
- `src/backend/utils/init/postinit.c`：`InitPostgres`（数据库与角色初始化）。

## 与主核 / AI 的关系


主核的对外接入协议与会话循环不采用 PostgreSQL 的 startup packet + SSL/GSS 协商 + simple/extended 消息状态机。可借鉴的是把“握手阶段（无共享状态）”与“会话阶段”硬性分开、以及把未完成批次的错误恢复表现为显式跳过到同步点；不要把 `ReadyForQuery` 或 `ignore_till_sync` 当作主核已有的会话语义。

后端协议是一个典型的「前/后端对话」协议：每个消息有类型字节与长度，服务端维护一个会话状态机。它解决的是「在不可靠的网络连接上，如何可靠地完成握手、客户端的身份认证、SQL 执行、结果返回与错误恢复」。其中几个设计值得借鉴：把握手与认证放在「还不能依赖共享内存」的早期阶段；用特殊码区分 SSL/GSS/取消请求，并在同意加密后要求客户端重发启动包；扩展查询协议把「准备」与「执行」分开以支持参数化与多次执行；出错时对 simple 与 extended 协议采取不同的恢复策略（后者要 Sync）。

## 参考


- [PostgreSQL 文档：前端/后端协议](https://www.postgresql.org/docs/current/protocol.html) —— 说明启动包、消息格式与简单/扩展查询流程。
- [PostgreSQL 文档：协议流与消息类型](https://www.postgresql.org/docs/current/protocol-flow.html) —— 说明 simple query 与 extended query 的消息顺序及 Sync 边界。
- [PostgreSQL 官方源码：会话主循环](https://github.com/postgres/postgres/blob/master/src/backend/tcop/postgres.c) —— 支撑消息分派、错误恢复与事务命令边界的实现事实。

- [PostgreSQL 源码：backend_startup.c](https://github.com/postgres/postgres/blob/master/src/backend/tcop/backend_startup.c)
- [PostgreSQL 文档：前端/后端协议](https://www.postgresql.org/docs/current/protocol.html)
- [PostgreSQL 文档：消息格式](https://www.postgresql.org/docs/current/protocol-message-formats.html)


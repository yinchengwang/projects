---
project: postgres
feature: physical-streaming
page_type: feature
schema_version: 2
refs:
  - path: src/backend/replication/walsender.c
    symbols: [StartReplication, XLogSendPhysical, WalSndLoop]
  - path: src/backend/replication/walreceiver.c
    symbols: [WalReceiverMain, XLogWalRcvProcessMsg]
---

# 物理流复制

<figure class="wiki-viz" data-viz="postgres-i01-physical-streaming" data-kind="flow-chart" data-title="物理流复制"></figure>

## 一句话职责


物理流复制把上游已 fsync 的 WAL 字节按 LSN 连续搬给下游，下游边收边写并回送 write/flush/apply 三个进度，形成一条可测量延迟的单向字节流。

讲物理流复制：walsender 如何协商起点并切片发送 WAL 字节，walreceiver 如何接收写盘并反馈 write/flush/apply 进度，以及超时与 keepalive。

## 先讲个场景


主库上跑着事务，WAL（预写日志）不断产生。备库要怎样才能「几乎实时」地跟上主库，并在主库突然断电时接管？PostgreSQL 的答案是**物理流复制**（streaming replication）：主库上的一个后端进程 `walsender` 把 WAL 字节流通过网络持续发给备库上的 `walreceiver`；后者把这些字节写到本地 `pg_wal` 目录的 WAL 段文件里，fsync 落盘之后回报进度。备库的恢复进程再从已经落盘的 WAL 里重做（redo）这些变更。

这里要分清两件事：物理流复制只负责**搬运原始 WAL 字节**，不解释 WAL 的内容。字节流里是主库写入的 WAL 记录，备库把它们写到自己的 WAL 文件里；至于这些记录怎么重放成数据页的变更，是恢复（recovery）模块的事。另一个要分清的是三个「位置」：上游的 `sentPtr` 表示已经发出到哪；下游的写入位置表示已写进本地文件；下游的 flush 位置表示已 fsync —— 只有 flush 的位置才是下游真正持有的数据，主库的同步复制要等的也正是它。

本页讲物理流复制的链路：起点怎么协商（包括 timeline 的处理）、WAL 怎样切片发送、备库怎样接收并按段写盘、进度反馈与延迟计算、超时的 keepalive。逻辑解码、同步复制的等待队列、恢复期的 redo、复制槽的持久化，都不在本页范围内。

## 数据结构长什么样



### 上游侧的 `WalSnd` 与相关状态

walsender 在共享内存里有一个 `WalSnd` 结构，记录这个发送者当前的状态：`pid`、`state`（`WALSNDSTATE_STARTUP`、`WALSNDSTATE_CATCHUP`、`WALSNDSTATE_STREAMING`、`WALSNDSTATE_BACKUP` 等）、`sentPtr`（已发送位置）、`write`/`flush`/`apply`（下游反馈的进度）、`sendTime`、`replyTime`、`last_reply_timestamp`、`receiveBufferHead`/`receiveBufferTail`（是否收到下游数据）、以及当前使用的复制槽相关信息等。另有若干进程私有状态：`sentPtr`（进程内维护）、`SendRqstPtr`、`XLogSendPhysical` 里的 `MAX_SEND_SIZE` 限制、`streamingDoneSending` 等。`WalSndLoop` 就是围绕这些状态循环：收反馈更新它们，按需发送、检查超时。

### 下游侧的 `WalRcv` 与 `LogstreamResult`

walreceiver 的共享内存状态是 `WalRcv`：`pid`、`walrcv_state`（启动/连接/流式/等待…）、`node`（连接的 WAL 来源）、`receivedTLI`、`receiveStart`、`receiveStartTLI`、以及 `writtenUpto`（已写盘位置，供等待 standby-write 的进程观察）。进程内则有 `LogstreamResult`（含 `Write` 与 `Flush` 两个 `XLogRecPtr`）、`receiveBuffer`（从网络读进来的字节缓冲）、`XLogWalRcvWrite` 里按段处理的缓冲与文件句柄。`XLogWalRcvSendReply` 用 `LogstreamResult.Write`/`Flush` 以及已应用的 `GetXLogReplayRecPtr` 构造反馈消息。此外还有 `walrcv` 库句柄（`libpqwalreceiver` 的函数表）与连接信息（`conninfo`、`primary_sysid`、`primary_tli`）。

### 协议消息的格式

**上游发往下游**的消息（在复制协议里是 CopyData 的子类型，第一个字节是消息类型）：`'d'` 是 WAL 数据（WALData），内容以三个 int64 开头 —— `dataStart`（这段数据的起始 LSN）、`walEnd`（上游已写到哪的 LSN）、`sendTime`（发送时间戳），后面紧跟原始 WAL 字节；`'k'` 是 Keepalive，内容是两个 int64（`walEnd` 与 `sendTime`）加一个字节（是否要求下游立即回复）；`'c'` 是 CopyDone（历史时间线发送到分叉点时的结束）。**下游发往上游**的反馈（也是 CopyData 的子类型）：`'r'` 是 standby status update，里面有 write/flush/apply 三个 LSN 与 replyTime 等；`'h'` 是 hot standby feedback（用于反馈备库上运行查询所需的最小 xmin，防止主库清理旧版本）。此外还有 IdentifiedSystem 等用于握手阶段的消息。

### 复制的起点与 timeline 字段

`cmd->startpoint`、`cmd->timeline` 是 `START_REPLICATION` 命令里客户端（备库）给的参数：从哪个 LSN 开始、希望哪条时间线。`StartReplication` 用它们与本地状态比对。与时间线相关的字段有 `sendTimeLine`（要发送的 timeline）、`sendTimeLineIsHistoric`（是否在发送历史时间线 —— 此时只能发到 `sendTimeLineValidUpto` 为止）、`sendTimeLineValidUpto`（分叉点）、`sendTimeLineNextTLI`。下游侧对应有 `receiveStartTLI`、`receivedTLI`（已接收数据所属的 timeline），以及 `primary_tli`（上游 `IDENTIFY_SYSTEM` 返回的 timeline）。这些字段一起决定了「从哪条时间线的哪个位置开始发」。

### 下游读写段的缓冲与文件句柄

walreceiver 写盘时按 WAL 段（通常 16MB）切块。它维护「当前打开的段号」`recvSegNo`/`wroteSegNo` 与对应文件句柄：写入一段数据时，如果这段数据的 LSN 跨过了当前段的末尾，它就关闭当前段文件（并把该段已完整，可归档/清理），再用 `XLogFileInit` 打开或创建下一个段（同时确保该段存在、必要时用零填充新建）。写入用 `pg_pwrite` 直接定位到「LSN 在段内的偏移」处，不依赖文件的顺序写位置 —— 这使写可以重试且顺序无关。失败时（例如 ENOSPC）会 `ereport(PANIC)` 让备库停止，避免带着不完整的 WAL 继续。此外 `walreceiver` 还有一个接收缓冲 `receiveBuffer`（网络读入的字节先到这里，再按消息边界切分），以及 `walrcv` 句柄（通过 `libpqwalreceiver` 加载，是函数表，不同版本的 libpq 协议适配都在其内）。

### 需要等待/通知的状态

`WalRcv->writtenUpto` 是用原子方式发布给其它进程的「已写盘位置」：等待 `standby-write` LSN 的进程会查看它并休眠，写完的 walreceiver 醒来时用条件变量/信号唤醒它们。类似的还有 `WalRcv` 状态字段 `walrcv_state`，它被管理进程与 `pg_stat_replication` 观察。上游 `WalSnd` 里的 `sentPtr` 则在自旋锁保护下写入共享内存，供监控查询（如 `sent_lsn`、`write_lsn`、`flush_lsn`、`replay_lsn`）读取。

## 机制是什么



它是**原始 WAL 字节的搬运**，不是另一种日志格式：上游 `walsender` 读 WAL 文件与 WAL buffer，把一段连续字节封成 CopyData 消息；下游 `walreceiver` 连上游、协商起点与 timeline、把字节写进本地 `pg_wal`、fsync 后回送进度。因为传的是同一个字节流，两侧必须同源——`WalReceiverMain` 用 `IDENTIFY_SYSTEM` 拿到的 sysid 与自己不符就报错，不允许跨库复制。

三个位置贯穿整条链路：`sentPtr`（上游已发出）、`LogstreamResult.Write`（下游已写盘）、`LogstreamResult.Flush`（下游已 fsync）。只有 flush 位置才算下游真正持有该段 WAL。

本页边界：只讲物理字节流的起点协商、分片发送、接收写盘、进度反馈、超时与 keepalive。**不负责**逻辑解码（WAL→事务变更，属「逻辑解码」页）、同步复制的等待队列语义（属「同步复制」页）、恢复期 redo 重放（属「WAL 恢复与归档取回」页）、复制槽的持久化与保留策略（属「复制槽」页）。时间线切换本身由 WAL 基础设施提供，本页只负责把它接入复制会话。

「流式」的关键在于发送是**持续的、由事件驱动的**：`WalSndLoop` 在无数据时用 latch 等待，WAL 一有新增（或下游发来反馈、或超时到点）就被唤醒，调用 `send_data` 把新产生的 WAL 发出去；下游 `walreceiver` 则是一直在 socket 上读，收到就写盘。整个过程没有一个「查询」或「事务」概念，纯粹是字节流的搬运与进度的回报。因此它和 SQL 层的复制（逻辑复制）是两条完全不同的路：物理复制保持的是「同一集簇的逐字节副本」，备库与主库的物理布局一致；逻辑复制则是把变更解码成可重放的逻辑操作（INSERT/UPDATE/…），两端可以有不同的表结构或只复制部分表。

「流式」的关键在于发送是**持续的、由事件驱动的**：`WalSndLoop` 在无数据时用 latch 等待，WAL 一有新增（或下游发来反馈、或超时到点）就被唤醒，调用 `send_data` 把新产生的 WAL 发出去；下游 `walreceiver` 则是一直在 socket 上读，收到就写盘。整个过程没有一个「查询」或「事务」概念，纯粹是字节流的搬运与进度的回报。因此它和 SQL 层的复制（逻辑复制）是两条完全不同的路：物理复制保持的是「同一集簇的逐字节副本」，备库与主库的物理布局一致；逻辑复制则是把变更解码成可重放的逻辑操作（INSERT/UPDATE/…），两端可以有不同的表结构或只复制部分表。

还有一条值得单独说的链路是**延迟统计**：上游用 `LagTrackerWrite` 在发送某段 WAL 时记下「大约什么时候写出的」，下游的反馈带回 write/flush/apply 三个位置与它们的时间，上游的 `LagTrackerRead` 就能把「当前时间 - 那段 WAL 写出时的时间」当作延迟。这个延迟不是用「位置差 × 速率」估算的，而是跟踪了每个位置最初被写出的时刻。延迟按 write、flush、apply 三个级别分别统计，还有 `pg_stat_replication` 上的 `write_lag`/`flush_lag`/`replay_lag` 等。

## 怎么实现的


1. **walsender 起点协商**。`StartReplication` 先为物理复制分配一个 WAL reader（`XLogReaderAllocate`，段开闭回调指向 `WalSndSegmentOpen` / `wal_segment_close`），再按命令里的 slot 名 `ReplicationSlotAcquire`；若是逻辑槽直接拒绝。flush 位置按角色取：级联备库用 `GetStandbyFlushRecPtr`，主库用 `GetFlushRecPtr`。客户端显式给了 timeline 且与当前 flush timeline 不同时，读 `readTimeLineHistory` 并用 `tliSwitchPoint` 定位分叉点，置 `sendTimeLineIsHistoric`。起点若是未来位置（`FlushPtr < cmd->startpoint`）直接报错，不允许请求尚未 fsync 的 WAL。通过后设 `sentPtr`、`SyncRepInitConfig()`、`replication_active = true`，进入 `WalSndLoop(XLogSendPhysical)`。

2. **walsender 主循环**。`WalSndLoop` 是 `for (;;)`：`ResetLatch` → `CHECK_FOR_INTERRUPTS` → 配置重载 → `ProcessRepliesIfAny` 收下游反馈。收齐 CopyDone（自己已发也收到）且输出缓冲空则退出。输出缓冲空时调 `send_data()`，否则把 `WalSndCaughtUp` 置 false。随后 `pq_flush_if_writable` 非 0 就直接 `WalSndShutdown`。若已追平且无待发数据：CATCHUP 状态切到 STREAMING（源码注释说明这一状态变更对用户与同步复制都重要），收到 SIGUSR2 则走 `WalSndDone`。之后检查 `wal_sender_timeout`、shutdown 超时、按需发 keepalive，最后 `WalSndWait` 阻塞——仅在未收齐 CopyDone 时订阅 socket 可读，有待发数据再加可写。

3. **发送切片**。`XLogSendPhysical` 先按角色算 `SendRqstPtr`：historic timeline 只能发到分叉点；级联备库取 `GetStandbyFlushRecPtr`，并在期间检测"已被提升"或"timeline 已变"——若变成 historic，读新 timeline 历史得出 `sendTimeLineValidUpto` 并只发到那里；主库取 `GetFlushRecPtr`。接着 `LagTrackerWrite` 记下本 LSN 的近似写出时刻。historic 且已到分叉点则关段、发 CopyDone、置 `streamingDoneSending`、返回。`SendRqstPtr <= sentPtr` 说明无活可干，置 `WalSndCaughtUp` 返回。切片上限是常量 `MAX_SEND_SIZE`（定义在 `walsender.c` 顶部，值为 `XLOG_BLCKSZ * 16`）；超出时**向下回退到页边界**。消息头三个 int64 是 dataStart / walEnd / sendtime（sendtime 留到最后才填），接着先从 WAL buffer 读（`WALReadFromBuffers`），剩余再走 `WALRead` 读文件，`CheckXLogRemoved` 校验段未被删。级联场景下若共享内存标记了 needreload，关段后跳到 retry 重读。最后填 sendtime、`pq_putmessage_noblock(PqMsg_CopyData)`、推进 `sentPtr` 并在自旋锁下写入 `MyWalSnd->sentPtr`。

4. **walsender 收反馈**。`ProcessRepliesIfAny` 用非阻塞读字节：EOF 视为协议违例并 `proc_exit(0)`，无数据就返回；消息类型只接受 CopyData（大包上限）/ CopyDone / Terminate（小包上限），其它一律 FATAL。CopyData 里解出的 write/flush/apply/replyTime/replyRequested 由 `ProcessStandbyReplyMessage` 处理：三个位置各自用 `LagTrackerRead` 算延迟；当 apply、flush 都已追平 `sentPtr` 且三者连续两条消息都不变时清掉延迟采样（源码注释说明这避免空闲期显示陈旧延迟）；下游要求回执就 `WalSndKeepalive`；写回共享内存（自旋锁下更新 write/flush/apply/lag/replyTime）。非级联 walsender 调 `SyncRepReleaseWaiters` 放行同步复制的等待者；若持有槽且 flush 位置有效，物理槽走 `PhysicalConfirmReceivedLocation` 推进 xmin 地平线。

5. **walreceiver 启动与协商**。`WalReceiverMain` 先在共享内存里把 `WalRcv` 状态从 STARTING 转成 CONNECTING（若已是 STOPPING/STOPPED 则广播条件变量后退出；若显示仍在跑则 PANIC），登记 pid，从共享结构拷出 conninfo、slotname、是否临时槽、`receiveStart` 与 `receiveStartTLI`，注册 `WalRcvDie` 退出清理，按需装载 `libpqwalreceiver`，并在连上之前把 conninfo/host/port 清空、把 `ready_to_display` 置真（源码注释说明这是为了不在连接前泄露连接串）。真正连接成功后写回真实连接信息。主循环每轮先 `IDENTIFY_SYSTEM` 校验 sysid 与 timeline（上游 timeline 落后于本地恢复 timeline 就报错），再看请求起点是否超过上游 flush 位置：只在同 timeline 且缺口不超过一个 WAL 段时等待，等待用 `wal_retrieve_retry_interval` 打盹、用 `wal_receiver_timeout` 兜底，超时报错让启动进程换别的 WAL 来源；否则补 timeline 历史文件、按需建临时槽，再发 `START_REPLICATION`。

6. **接收与写盘**。`XLogWalRcvProcessMsg` 按类型分派：WALData 包头是三个 int64（dataStart / walEnd / sendTime），先 `ProcessWalSndrMessage` 更新"上游已到哪"，再把剩余字节交给 `XLogWalRcvWrite`；Keepalive 包头是两个 int64 加一个字节，长度必须精确相等，下游被要求回执时立刻 `XLogWalRcvSendReply`；其它类型一律协议违例。写盘按 WAL 段循环切块：跨段先关旧段，用 `XLogFileInit` 建/取新段，`pg_pwrite` 写到段内偏移，失败时按"写不出就当磁盘满"补 errno 后 `ereport(PANIC)`。写完推进 `LogstreamResult.Write`、用带内存屏障的原子写发布 `WalRcv->writtenUpto`、唤醒等待 standby-write LSN 的进程，并在恰好跨段时立刻关闭该段以便尽早起归档。

7. **fsync 与回送**。`XLogWalRcvFlush` 在 `Flush < Write` 时做 `issue_xlog_fsync`，成功后才把 `LogstreamResult.Flush` 抬到 Write，并在自旋锁下更新共享状态——下游只有在 fsync 之后才会把 flush 位置报给上游，所以上游的"已确认"语义确有落盘支撑。

实现上贯穿整条链路的是「三个位置」与「反馈」的配合。上游 `sentPtr` 决定下次从哪里发；`SendRqstPtr` 决定最多能发到哪（受限于 flush 位置或历史时间线的分叉点），并还有 `MAX_SEND_SIZE` 的切片上限（超出时回退到页边界，保证读整页）。下游的 `LogstreamResult.Write` 与 `Flush` 是分开的两个进度：写进文件缓冲不一定已落盘，fsync 才推进 `Flush`。反馈消息周期性地把 write/flush/apply 三个位置带回主库，主库据此算延迟、放行同步等待者、推进复制槽的 xmin 地平线。时间线处理是另一个细节：如果请求的 timeline 不是当前最新，walsender 会读时间线历史找分叉点，只发送到分叉点为止（`sendTimeLineIsHistoric`），然后发 CopyDone 结束。

## 一次操作里数据怎么变


看一段 WAL 从主库产生到备库落盘的完整路径。

主库上事务提交产生 WAL，写到 WAL buffer，再刷到当前 WAL 段文件（LSN 前进）。当备库发来 `START_REPLICATION` 时，walsender 的 `StartReplication` 已完成起点协商：它取得 flush 位置、根据客户端给的 timeline 判断是否需要走历史时间线、设置 `sentPtr`，然后进入 `WalSndLoop`。循环里若已追平（`WalSndCaughtUp`）且没有新数据，它会阻塞等待 latch/socket；一旦 WAL 有新增，`send_data`（`XLogSendPhysical`）被调用：它确定本次能发到哪（`SendRqstPtr`），把 `[sentPtr, SendRqstPtr)` 之间的一段（不超过 `MAX_SEND_SIZE`，按页边界回退）先从 WAL buffer 读、不够再读 WAL 文件，然后发出 `CopyData` 消息 —— 消息开头是 `dataStart`、`walEnd`、`sendTime` 三个 int64，随后是 WAL 字节。发送后 `sentPtr` 推进到这段的末尾。

备库的 `walreceiver` 在连接建立后处于流式接收：它从 socket 读到 `CopyData` 消息，按消息开头的类型分派。若是 WAL 数据，它先解析头部的三个 int64，通过 `ProcessWalSndrMessage` 更新「上游已经到哪」（并记录发送时间用于延迟计算），再把后面的字节交给 `XLogWalRcvWrite`。写盘时按 WAL 段循环切块：如果这段数据跨过段边界，先关掉旧段文件，用 `XLogFileInit` 打开或新建下一个段，然后 `pg_pwrite` 写到该段内的偏移。写成功后，`LogstreamResult.Write` 推进，原子地更新共享内存里的 `WalRcv->writtenUpto` 并唤醒等待它的进程。稍后 `walreceiver` 可能 fsync 一个段（`XLogWalRcvFlush`），于是 `LogstreamResult.Flush` 也前进，并在需要时向上游发反馈（`XLogWalRcvSendReply`）：一条 `CopyData` 里带着 write/flush/apply 三个位置与时间。

上游 `ProcessRepliesIfAny` 收到这条反馈后，`ProcessStandbyReplyMessage` 把三个位置写进 `WalSnd`，用 `LagTracker` 计算各段的延迟，并触发同步复制等待者的放行（如果有人正在等这个 flush）—— 于是主库上等待同步复制的提交得以返回。整条链路里，`sentPtr`、写入位置、flush 位置、apply 位置构成一条前进的进度线，它们之间的差距就是各种意义上的复制延迟。

最后一个环节也能看出「流式」的实时性：下游 `XLogWalRcvProcessMsg` 每解析到一段 WALData，就会调用 `ProcessWalSndrMessage` 记录上游的 `walEnd` 与 `sendTime`（供延迟计算），然后写盘；写盘完成后它并不一定立刻 fsync —— 通常按段或按一定时机调用 `XLogWalRcvFlush` 来推进 `Flush` 位置并发送反馈。也就是说，**写入位置比 flush 位置更早前进**，下游写了几段但尚未落盘时，上游看到的 flush 位置仍是旧的。当主库有同步提交在等这个备库时，正是等这个 `Flush` 位置到达提交的 LSN —— 这解释了为什么「同步复制」的延迟等于「网络传输 + 备库写盘 + fsync」的时间。

## 边界与常见误解


- **误解：物理复制是把 SQL 语句传给备库重放。** 不是。它传的是原始 WAL 字节；备库只是把它们写进自己的 WAL 文件，由恢复进程做 redo 重放。反映到监控上，物理复制没有「逻辑订阅」那套表/订阅的概念。
- **误解：备库收到字节就算已经持久了。** 不算。上游知道的是下游回报的 `write`、`flush`、`apply` 位置，其中只有 `flush`（fsync 落盘）才表示下游真正持有，主库的同步复制也必须等 flush 位置追上。
- **误解：可以跨数据库集簇复制。** `WalReceiverMain` 会用 `IDENTIFY_SYSTEM` 拿到的 sysid 校验，不匹配就报错退出。
- **误解：可以请求上游尚未 fsync 的 WAL。** 不行。起点若超过上游的 flush 位置（未来位置），`StartReplication` 直接报错；备库侧对不超过一个 WAL 段的缺口会等待重试。
- **边界**：本页只讲 WAL 字节的传递（起点协商、切片发送、接收写盘、进度反馈、超时与 keepalive）。逻辑解码（把 WAL 变成事务变更）、同步复制的等待队列语义、恢复期的 redo 重放、复制槽的持久化与保留策略，都是别的页的事；时间线切换由 WAL 基础设施提供，本页只把它接入复制会话。

## 关键取舍


- **分片切点回退到 WAL 页边界（源码事实）**。`MAX_SEND_SIZE` 只是一个上限，超出时 `endptr` 要向下取整到 `XLOG_BLCKSZ` 的整数倍。源码注释给出的理由不是性能而是正确性：walreceiver 依赖"一条 WAL record 不会被拆进两条消息"，而超长 record 本来就在页边界被拆成 continuation record，所以页边界永远是安全切点。代价是单条消息可能明显小于上限，吞吐只能靠循环补回来。
- **可发送的上界取"已 fsync 的 flush 位置"，而不是"已写入位置"（源码事实）**。源码注释直说：发未落盘的 WAL 是不安全的——主库崩溃重启后不能有备库已经应用过主库丢失的 WAL。代价是复制多等一次 fsync 的延迟，换来崩溃后不会分叉。
- **等待用 latch + socket 事件而不是轮询（源码事实）**。`WalSndWait` 的订阅集合按状态最小化：未收齐 CopyDone 才订阅可读，输出缓冲有积压才加可写；超时由 `WalSndComputeSleeptime` 结合 `wal_sender_timeout` 算。若改成固定轮询，空闲期也要持续占用 CPU 唤醒。
- **下游写盘失败按 PANIC 而不是 ERROR 处理（源码事实）**。`XLogWalRcvWrite` 写不进段文件时 `ereport(PANIC)`，而本页其它协议问题多为 ERROR。原因是下游在逻辑上已经"承诺"接收这条流，继续运行意味着本地 WAL 出现静默空洞；宁可拉倒重启进程，让启动进程重新从可用来源取 WAL。
- **（架构推论，非源码论断）跨库复制在协议层被彻底排他**。sysid 校验把这条通道限定在同一簇血脉内，所以物理流的语义天然与逻辑复制不同：它不需要理解表结构，也无法跨不同实例搬运数据。

- **源码事实：**发送切片有上限（`MAX_SEND_SIZE`）且超出时回退到页边界。**架构推论：**每个 CopyData 消息不能无限大（否则会占用过多内存与网络单包），按页对齐则让读取与页的边界一致；代价是一次发送不一定用满上限。
- **源码事实：**下游把 write 与 flush 位置分开回报，上游同步复制等的是 flush。**架构推论：**把「写进文件缓冲」与「fsync 落盘」分开，让同步复制可以选择等哪一级（`synchronous_commit` 对应的不同含义），但代价是主库必须维护两级进度并区分它们的语义。
- **源码事实：**请求的起点若超过上游 flush 位置直接报错；备库对「同 timeline 且缺口不超过一个 WAL 段」的起点会等待。**架构推论：**上游不能发还没落盘的数据；下游对短暂缺口宽容（可能只是还没写出来）。

## 源码落点


| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `src/backend/replication/walsender.c` | `StartReplication` | 起点协商：分配 WAL reader、取槽、定 flush 位置与 timeline、拒绝超前起点，进主循环 |
| `src/backend/replication/walsender.c` | `WalSndLoop` | 主循环：收反馈、调发送回调、刷输出缓冲、状态迁移、超时与 keepalive、阻塞等待 |
| `src/backend/replication/walsender.c` | `XLogSendPhysical` | 按角色定发送上界、按页边界切片、读 WAL buffer 与文件、发 CopyData、推进 sentPtr |
| `src/backend/replication/walreceiver.c` | `WalReceiverMain` | 下游主进程：状态登记、连接上游、sysid/timeline 校验、起点等待、建临时槽、循环取流 |
| `src/backend/replication/walreceiver.c` | `XLogWalRcvProcessMsg` | 收包分派：WALData 解头后交写盘，Keepalive 校验精确长度并按需回执 |

- `src/backend/replication/walsender.c`：`StartReplication`、`WalSndLoop`、`XLogSendPhysical`、`ProcessRepliesIfAny`、`ProcessStandbyReplyMessage`、`WalSndKeepalive`、`WalSndWait`、`WalSndDone`。
- `src/backend/replication/walreceiver.c`：`WalReceiverMain`、`XLogWalRcvProcessMsg`、`XLogWalRcvWrite`、`XLogWalRcvFlush`、`XLogWalRcvSendReply`、`ProcessWalSndrMessage`、`WalRcvDie`。
- `src/backend/replication/walreceiverfuncs.c`：`WalRcvShmemInit`、`GetWalRcvWriteRecPtr` 等共享状态接口。
- `src/include/replication/walsender.h` 与 `walreceiver.h`：`WalSnd`、`WalRcv` 结构。

## 与主核 / AI 的关系


暂无直接对应。主核若要做"日志流复制"，可借鉴两点协议设计：发送上界必须绑在**持久化确认**之后，以及进度反馈要分成 write / flush / apply 三层而不是一个位置——这直接决定下游能提供多强的持久性承诺。不能据此推断主核采用 CopyData 子协议、latch 等待或页边界切片；也不能把本页的 `sentPtr` 语义搬成主核的 LSN 语义。

物理流复制是 PostgreSQL 高可用的基础：备库通过实时接收 WAL 字节保持与主库同步，可以在主库故障时被提升（promote）接管。它也是「WAL 不只是崩溃恢复用的日志，还可以作为复制的载体」这一思想的直接体现。对自研内核的启发是：一份追加写的日志既支撑崩溃恢复，也能支撑流式复制与 PITR；关键在于把「日志产生」「日志传输」「日志重放」三件事解耦 —— 传输层只需要字节流与进度反馈。

## 参考


- [PostgreSQL 文档：流复制协议（CopyBoth / START_REPLICATION）](https://www.postgresql.org/docs/current/protocol-replication.html) —— 支撑消息类型、CopyData 载荷字段与反馈消息格式。
- [PostgreSQL 文档：预写日志与流复制的可靠性](https://www.postgresql.org/docs/current/warm-standby.html) —— 支撑"只发送已落盘 WAL"与下游三级进度（write/flush/apply）的语义。
- [PostgreSQL 文档：复制相关参数（wal_sender_timeout / wal_receiver_timeout / wal_retrieve_retry_interval）](https://www.postgresql.org/docs/current/runtime-config-replication.html) —— 支撑本页的超时、重试与 keepalive 行为。

- [PostgreSQL 源码：walsender.c](https://github.com/postgres/postgres/blob/master/src/backend/replication/walsender.c)
- [PostgreSQL 源码：walreceiver.c](https://github.com/postgres/postgres/blob/master/src/backend/replication/walreceiver.c)
- [PostgreSQL 文档：流复制协议](https://www.postgresql.org/docs/current/protocol-replication.html)

